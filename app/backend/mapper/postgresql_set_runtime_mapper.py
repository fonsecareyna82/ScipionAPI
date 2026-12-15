# ******************************************************************************
# *
# * Authors:     Yunior C. Fonseca Reyna
# *
# * Unidad de  Bioinformatica of Centro Nacional de Biotecnologia , CSIC
# *
# * This program is free software; you can redistribute it and/or modify
# * it under the terms of the GNU General Public License as published by
# * the Free Software Foundation; either version 3 of the License, or
# * (at your option) any later version.
# *
# * This program is distributed in the hope that it will be useful,
# * but WITHOUT ANY WARRANTY; without even the implied warranty of
# * MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# * GNU General Public License for more details.
# *
# * You should have received a copy of the GNU General Public License
# * along with this program; if not, write to the Free Software
# * Foundation, Inc., 59 Temple Place, Suite 330, Boston, MA
# * 02111-1307  USA
# *
# *  All comments concerning this program package may be sent to the
# *  e-mail address 'scipion@cnb.csic.es'
# *
# ******************************************************************************
import json
from contextlib import contextmanager
import re
from itertools import islice
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from app.backend.mapper.postgresql import canStageCopyRows
from app.backend.mapper.postgresql_append_buffer import EncodedAppendItem, PostgresqlAppendBuffer
from app.backend.mapper.set_item_sources import writesRootCopies


class _PostgresqlItemIterator:
    """Close the row reader even when the hydration generator never starts."""

    def __init__(self, items, rows):
        self._items = items
        self._rows = rows

    def __iter__(self):
        return self

    def __next__(self):
        if self._items is None:
            raise StopIteration
        try:
            return next(self._items)
        except BaseException:
            self.close()
            raise

    def close(self):
        items, self._items = self._items, None
        rows, self._rows = self._rows, None
        if items is None:
            return
        try:
            items.close()
        finally:
            close = getattr(rows, "close", None)
            if callable(close):
                close()

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass


# Session-temporary staging tables for bulk item writes.
STAGED_WRITE_MIN_ROWS = 500
_CANONICAL_STAGE_TABLE = "scipion_stage_set_items"
_CANONICAL_STAGE_COLUMNS = (
    '"setId" integer, "scipionItemId" integer, enabled boolean, label text, '
    'comment text, creation timestamptz, "values" jsonb'
)
_LOGICAL_STAGE_TABLE = "scipion_stage_table_items"
_LOGICAL_STAGE_COLUMNS = (
    '"tableId" integer, "scipionItemId" integer, "parentItemId" integer, enabled boolean, '
    'label text, comment text, creation timestamptz, "values" jsonb'
)


class PostgresqlSetRuntimeMapper:
    """
    Read-only mapper exposing the subset of the SqliteFlatMapper API used by
    pyworkflow.object.Set.

    The mapper supports both:

    - Root set items stored in scipion_set_items/scipion_set_columns.
    - Nested logical-table items stored in
      scipion_set_table_items/scipion_set_table_columns.

    Rows are converted into native Scipion objects by itemBuilder. Runtime
    reads never write into the original Scipion output set; PostgreSQL
    snapshots are persisted by ScipionSetPostgresqlMapper.
    """

    ROOT_ITEMS_TABLE = "scipion_set_items"
    ROOT_COLUMNS_TABLE = "scipion_set_columns"

    LOGICAL_ITEMS_TABLE = "scipion_set_table_items"
    LOGICAL_COLUMNS_TABLE = "scipion_set_table_columns"

    BULK_APPEND_SIZE = 1000
    COMPACT_APPEND_MAX_ROWS = 10000
    COMPACT_APPEND_MAX_BYTES = 2 * 1024 * 1024

    STREAMING_CREATION_EXPRESSION = (
        "("
        "TIMESTAMP '2000-01-01 00:00:00' "
        '+ "scipionItemId" '
        "* INTERVAL '1 microsecond'"
        ")"
    )

    ID_FIELDS = {
        "id",
        "_objId",
        "objId",
        "scipionItemId",
    }

    DIRECT_FIELDS = {
        "enabled": "enabled",
        "label": "label",
        "comment": "comment",
    }

    # field IN (v1, v2, ...): how streaming consumers load the items behind a batch of ids
    WHERE_IN_PATTERN = re.compile(
        r"^\s*(?P<field>[A-Za-z_][A-Za-z0-9_.]*)\s+IN\s*\((?P<values>[^()]*)\)\s*$",
        re.IGNORECASE,
    )

    WHERE_PART_PATTERN = re.compile(
        r"""^\s*
            (?P<field>[A-Za-z_][A-Za-z0-9_.]*)
            \s*(?P<operator><=|>=|!=|<>|==|=|<|>)\s*
            (?P<value>.+?)
            \s*$
        """,
        re.VERBOSE,
    )

    def __init__(
            self,
            db,
            setId: Optional[int] = None,
            rootTableId: Optional[int] = None,
            itemBuilder: Optional[
                Callable[[Dict[str, Any]], Any]
            ] = None,
            tableId: Optional[int] = None,
            tableIdResolver: Optional[
                Callable[[], Optional[int]]
            ] = None,
            parentItemId: Optional[int] = None,
            itemSerializer: Optional[
                Callable[[Any], Dict[str, Any]]
            ] = None,
            itemSchemaSynchronizer: Optional[
                Callable[[Any], Dict[str, Any]]
            ] = None,
            itemColumnsUpdater: Optional[
                Callable[
                    [List[Dict[str, Any]]],
                    None,
                ]
            ] = None,
            nestedItemSynchronizer: Optional[
                Callable[
                    [Any, int],
                    Optional[Dict[str, Any]],
                ]
            ] = None,
            itemRefiller: Optional[Callable[[Any, Dict[str, Any]], Any]] = None,
            writable: bool = False,
            normalizedAppendValues: bool = False,
            deferQueuedScopeValidation: bool = False,
            queuedSchemaSynchronizer: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
    ):
        if db is None:
            raise ValueError("db is required")

        if not callable(itemBuilder):
            raise ValueError("itemBuilder must be callable")

        if (
                tableIdResolver is not None
                and not callable(tableIdResolver)
        ):
            raise ValueError(
                "tableIdResolver must be callable or None"
            )

        if (
                itemSchemaSynchronizer
                is not None
                and not callable(
            itemSchemaSynchronizer
        )
        ):
            raise ValueError(
                "itemSchemaSynchronizer must "
                "be callable or None."
            )

        if (
                itemColumnsUpdater
                is not None
                and not callable(
            itemColumnsUpdater
        )
        ):
            raise ValueError(
                "itemColumnsUpdater must "
                "be callable or None."
            )

        if (
                nestedItemSynchronizer
                is not None
                and not callable(
            nestedItemSynchronizer
        )
        ):
            raise ValueError(
                "nestedItemSynchronizer must "
                "be callable or None."
            )

        hasSetId = setId is not None
        hasTableId = tableId is not None

        if (
                nestedItemSynchronizer
                is not None
                and not hasSetId
        ):
            raise ValueError(
                "nestedItemSynchronizer is only "
                "supported for root PostgreSQL Sets."
            )

        if (
                rootTableId is not None
                and not hasSetId
        ):
            raise ValueError(
                "rootTableId is only supported "
                "for root PostgreSQL Sets."
            )

        if (
                writable
                and hasSetId
                and rootTableId is None
        ):
            raise ValueError(
                "rootTableId is required for "
                "writable PostgreSQL root Sets."
            )

        if (
                parentItemId is not None
                and not hasTableId
        ):
            raise ValueError(
                "parentItemId is only supported for "
                "PostgreSQL logical-table Sets."
            )

        if (
                writable
                and hasTableId
                and parentItemId is None
        ):
            raise ValueError(
                "parentItemId is required for writable "
                "PostgreSQL logical-table Sets."
            )

        if (
                writable
                and not callable(
            itemSerializer
        )
        ):
            raise ValueError(
                "itemSerializer is required for "
                "writable PostgreSQL Sets."
            )

        if hasSetId == hasTableId:
            raise ValueError(
                "Exactly one of setId or tableId is required"
            )

        if (
                hasSetId
                and tableIdResolver is not None
        ):
            raise ValueError(
                "tableIdResolver is only supported "
                "for logical-table mappers"
            )

        self.tableIdResolver = (
            tableIdResolver
        )

        self.db = db

        self.setId = (
            int(setId)
            if hasSetId
            else None
        )

        self.rootTableId = (
            int(rootTableId)
            if rootTableId is not None
            else None
        )

        self.tableId = (
            int(tableId)
            if hasTableId
            else None
        )

        self.parentItemId = (
            int(parentItemId)
            if parentItemId is not None
            else None
        )

        self.itemBuilder = itemBuilder

        self.itemSerializer = (
            itemSerializer
        )
        self.itemSchemaSynchronizer = (
            itemSchemaSynchronizer
        )
        self.itemColumnsUpdater = (
            itemColumnsUpdater
        )
        self.nestedItemSynchronizer = (
            nestedItemSynchronizer
        )
        # Optional (previousItem, row) -> item | None. Lets iterate=True reuse
        # one item per row, matching native Scipion template iteration.
        self.itemRefiller = itemRefiller if callable(itemRefiller) else None
        self.writable = bool(
            writable
        )
        self.deferQueuedScopeValidation = bool(deferQueuedScopeValidation)
        self.queuedSchemaSynchronizer = queuedSchemaSynchronizer
        if self.deferQueuedScopeValidation and not (
                hasTableId and writable and normalizedAppendValues
                and callable(tableIdResolver)
                and callable(itemSchemaSynchronizer)
                and callable(queuedSchemaSynchronizer)
        ):
            raise ValueError(
                "Deferred queued scope validation requires a writable "
                "normalized logical-table mapper with a table resolver "
                "and schema synchronizers."
            )
        self._pendingAppendScopeId = None
        self._pendingSerializedSchema = {}

        if self.setId is not None:
            self._scopeId = self.setId
            self._scopeColumn = "setId"
            self._itemsTable = self.ROOT_ITEMS_TABLE
            self._columnsTable = self.ROOT_COLUMNS_TABLE
            self._parentItemExpression = (
                'NULL AS "parentItemId"'
            )
            self._tableProperties = {}
        else:
            self._scopeId = self.tableId
            self._scopeColumn = "tableId"
            # Only child tables are opened by table: a Set's root rows are read through its setId
            self._itemsTable = self.LOGICAL_ITEMS_TABLE
            self._columnsTable = self.LOGICAL_COLUMNS_TABLE
            self._parentItemExpression = '"parentItemId"'
            self._tableProperties = (
                self._loadLogicalTableProperties()
            )

        self._columns = self._loadColumns()
        self._itemSchemaReady = bool(self._columns)
        # (schema keys, required paths) of the last item known to be covered.
        self._coveredSchema = None
        self._dynamicFieldValueTypes = {}
        self._pendingAppendItems = (PostgresqlAppendBuffer() if normalizedAppendValues else [])
        if normalizedAppendValues:
            self.BULK_APPEND_SIZE = self.COMPACT_APPEND_MAX_ROWS

    def _refreshLogicalTableScope(
            self,
    ) -> bool:
        if (
                self.tableId is None
                or not callable(
                    self.tableIdResolver
                )
        ):
            return False

        currentTableId = (
            self.tableIdResolver()
        )

        if currentTableId in (
                None,
                "",
        ):
            return False

        currentTableId = int(
            currentTableId
        )

        if currentTableId == int(
                self.tableId
        ):
            return False

        self.tableId = currentTableId
        self._scopeId = currentTableId

        # The recreated logical table can have new
        # properties and column rows as well.
        self._tableProperties = (
            self._loadLogicalTableProperties()
        )

        self._replaceColumns(
            self._loadColumns()
        )

        return True

    def _synchronizePendingAppends(
            self,
    ) -> bool:
        # Preserve Scipion Set operation ordering while keeping
        # identified appends buffered for bulk persistence.
        #
        # Refresh the logical-table scope first so pending rows
        # are never flushed into a replaced nested table.
        self._refreshLogicalTableScope()
        return self._flushPendingAppends()

    # ------------------------------------------------------------------
    # pyworkflow.object.Set read contract
    # ------------------------------------------------------------------

    def selectAll(
            self,
            iterate=True,
            objectFilter=None,
            orderBy="id",
            direction="ASC",
            where="1",
            limit=None,
            rowFilter=None,
    ):
        self._refreshReadSchema()

        whereSql, whereParams = self._buildWhere(
            where
        )

        orderSql, orderParams = self._buildOrderBy(
            orderBy,
            direction,
        )

        query = self._buildItemsSelectQuery()

        params: List[Any] = [
            self._scopeId,
        ]

        if whereSql:
            query += "\n AND " + whereSql
            params.extend(
                whereParams
            )

        if orderSql:
            query += "\n ORDER BY " + orderSql
            params.extend(
                orderParams
            )

        if limit is not None:
            skipRows = None

            if isinstance(
                    limit,
                    tuple,
            ):
                if len(limit) != 2:
                    raise ValueError(
                        "PostgreSQL Set limit tuple must be "
                        "(limit, skipRows)."
                    )

                limit, skipRows = limit

            query += "\n LIMIT %s"
            params.append(
                int(limit)
            )

            if skipRows:
                query += "\n OFFSET %s"
                params.append(
                    int(skipRows)
                )

        readRows = None
        if iterate:
            readRows = getattr(self.db, "iterSetRows", None)
            if not callable(readRows):
                readRows = getattr(self.db, "iterRows", None)
        rows = (readRows if callable(readRows) else self.db.fetchAll)(
            query,
            tuple(params),
        )

        items = self._iterItems(
            rows,
            rowFilter=rowFilter,
            objectFilter=objectFilter,
            reuseItems=bool(iterate),
        )

        if iterate:
            return items

        return list(items)


    def selectFirst(self):
        items = self.selectAll(
            orderBy="id",
            direction="ASC",
            limit=1,
            iterate=False,
        )

        return (
            items[0]
            if items
            else None
        )

    def selectById(self, itemId):
        self._refreshReadSchema()

        query = (
            self._buildItemsSelectQuery()
            + """
               AND "scipionItemId" = %s
             LIMIT 1
            """
        )

        row = self.db.fetchOne(
            query,
            (
                self._scopeId,
                int(itemId),
            ),
        )

        return (
            self.itemBuilder(
                dict(row)
            )
            if row
            else None
        )

    def selectBy(
            self,
            iterate=False,
            objectFilter=None,
            **conditions,
    ):
        self._refreshReadSchema()

        if not conditions:
            return self.selectAll(
                iterate=iterate,
                objectFilter=objectFilter,
            )

        clauses = []

        params: List[Any] = [
            self._scopeId,
        ]

        for field, value in conditions.items():
            expression, expressionParams = (
                self._fieldExpression(
                    field
                )
            )

            clauses.append(
                "%s = %%s"
                % expression
            )

            params.extend(
                expressionParams
            )

            params.append(
                self._normalizeFieldValue(
                    field,
                    value,
                )
            )

        query = self._buildItemsSelectQuery()

        query += (
            "\n AND "
            + " AND ".join(clauses)
            + '\n ORDER BY "scipionItemId" ASC'
        )

        rows = self.db.fetchAll(
            query,
            tuple(params),
        )

        items = self._buildItems(
            rows,
            objectFilter=objectFilter,
        )

        if iterate:
            return iter(items)

        return items


    def exists(self, itemId):
        self._synchronizePendingAppends()
        query = """
            SELECT 1
              FROM {itemsTable}
             WHERE "{scopeColumn}" = %s
               AND "scipionItemId" = %s
             LIMIT 1
        """.format(
            itemsTable=self._itemsTable,
            scopeColumn=self._scopeColumn,
        )

        row = self.db.fetchOne(
            query,
            (
                self._scopeId,
                int(itemId),
            ),
        )

        return row is not None

    def count(self):
        self._synchronizePendingAppends()
        query = """
            SELECT COUNT(*) AS count
              FROM {itemsTable}
             WHERE "{scopeColumn}" = %s
        """.format(
            itemsTable=self._itemsTable,
            scopeColumn=self._scopeColumn,
        )

        row = self.db.fetchOne(
            query,
            (self._scopeId,),
        )

        return (
            int(row.get("count") or 0)
            if row
            else 0
        )

    def maxId(self):
        self._synchronizePendingAppends()
        query = """
            SELECT MAX("scipionItemId") AS "maxItemId"
              FROM {itemsTable}
             WHERE "{scopeColumn}" = %s
        """.format(
            itemsTable=self._itemsTable,
            scopeColumn=self._scopeColumn,
        )

        row = self.db.fetchOne(
            query,
            (self._scopeId,),
        )

        if (
                not row
                or row.get("maxItemId") is None
        ):
            return 0

        return int(
            row["maxItemId"]
        )

    def getRevisionToken(self):
        """
        Return a token that changes whenever the current
        PostgreSQL Set scope changes.

        For root Sets this also includes nested logical tables,
        so changes inside Classes, TiltSeries, CTF series, etc.
        invalidate the compatibility snapshot.
        """
        self._synchronizePendingAppends()

        if self.setId is not None:
            row = self.db.fetchOne(
                """
                SELECT
                    s."updatedAt"
                        AS "scopeUpdatedAt",

                    COALESCE(
                        (
                            SELECT COUNT(*)
                              FROM scipion_set_items i
                             WHERE i."setId" = s.id
                        ),
                        0
                    ) AS "itemsCount",

                    COALESCE(
                        (
                            SELECT MAX(
                                i."scipionItemId"
                            )
                              FROM scipion_set_items i
                             WHERE i."setId" = s.id
                        ),
                        0
                    ) AS "maxItemId",

                    (
                        SELECT MAX(
                            i."updatedAt"
                        )
                          FROM scipion_set_items i
                         WHERE i."setId" = s.id
                    ) AS "itemsUpdatedAt",

                    (
                        SELECT MAX(
                            t."updatedAt"
                        )
                          FROM scipion_set_tables t
                         WHERE t."setId" = s.id
                    ) AS "tablesUpdatedAt",

                    (
                        SELECT MAX(
                            ti."updatedAt"
                        )
                          FROM scipion_set_table_items ti
                          JOIN scipion_set_tables t
                            ON t.id = ti."tableId"
                         WHERE t."setId" = s.id
                    ) AS "tableItemsUpdatedAt"

                  FROM scipion_sets s
                 WHERE s.id = %s
                """,
                (
                    int(self.setId),
                ),
            ) or {}

            return (
                "root",
                int(self.setId),
                int(
                    row.get(
                        "itemsCount"
                    )
                    or 0
                ),
                int(
                    row.get(
                        "maxItemId"
                    )
                    or 0
                ),
                str(
                    row.get(
                        "scopeUpdatedAt"
                    )
                    or ""
                ),
                str(
                    row.get(
                        "itemsUpdatedAt"
                    )
                    or ""
                ),
                str(
                    row.get(
                        "tablesUpdatedAt"
                    )
                    or ""
                ),
                str(
                    row.get(
                        "tableItemsUpdatedAt"
                    )
                    or ""
                ),
            )

        row = self.db.fetchOne(
            """
            SELECT
                t."updatedAt"
                    AS "scopeUpdatedAt",

                COALESCE(
                    (
                        SELECT COUNT(*)
                          FROM scipion_set_table_items i
                         WHERE i."tableId" = t.id
                    ),
                    0
                ) AS "itemsCount",

                COALESCE(
                    (
                        SELECT MAX(
                            i."scipionItemId"
                        )
                          FROM scipion_set_table_items i
                         WHERE i."tableId" = t.id
                    ),
                    0
                ) AS "maxItemId",

                (
                    SELECT MAX(
                        i."updatedAt"
                    )
                      FROM scipion_set_table_items i
                     WHERE i."tableId" = t.id
                ) AS "itemsUpdatedAt"

              FROM scipion_set_tables t
             WHERE t.id = %s
            """,
            (
                int(self.tableId),
            ),
        ) or {}

        return (
            "logical",
            int(self.tableId),
            int(
                row.get(
                    "itemsCount"
                )
                or 0
            ),
            int(
                row.get(
                    "maxItemId"
                )
                or 0
            ),
            str(
                row.get(
                    "scopeUpdatedAt"
                )
                or ""
            ),
            str(
                row.get(
                    "itemsUpdatedAt"
                )
                or ""
            ),
        )

    # ------------------------------------------------------------------
    # PostgreSQL write contract
    # ------------------------------------------------------------------

    def isWritable(self) -> bool:
        return self.writable

    def enableAppend(self) -> None:
        self._requireWritable()

    def appendItem(
            self,
            item,
    ) -> int:
        """
        Atomically allocate an item id and persist the item
        inside the current PostgreSQL storage scope.

        Root Sets allocate ids inside scipion_set_items.
        Nested Sets allocate ids inside their logical table.
        """
        self._requireWritable()

        with self.db.transaction():
            self._synchronizePendingAppends()
            self.db.fetchOne(
                """
                SELECT pg_advisory_xact_lock(
                    %s
                ) AS locked
                """,
                (
                    self._getAdvisoryLockKey(),
                ),
            )

            itemId = self._getItemId(
                item
            )

            if itemId is None:
                query = """
                    SELECT
                        COALESCE(
                            MAX("scipionItemId"),
                            0
                        ) + 1 AS "nextItemId"
                      FROM {itemsTable}
                     WHERE "{scopeColumn}" = %s
                """.format(
                    itemsTable=self._itemsTable,
                    scopeColumn=self._scopeColumn,
                )

                row = self.db.fetchOne(
                    query,
                    (
                        int(self._scopeId),
                    ),
                )

                itemId = int(
                    row["nextItemId"]
                )

                self._setItemId(
                    item,
                    itemId,
                )

            self._upsertItem(
                item
            )

            self._refreshSetCounters()

        return int(
            itemId
        )

    def queueAppendItem(
            self,
            item,
    ):
        """Queue an already identified item for the next commit."""
        self._requireWritable(
            refreshScope=not self.deferQueuedScopeValidation
        )

        if self.nestedItemSynchronizer is not None:
            return None

        itemId = self._getItemId(
            item
        )

        if itemId is None:
            return None

        serialized = self._serializeItem(
            item
        )

        if self.deferQueuedScopeValidation and not isinstance(
                serialized.get("_schema"), dict
        ):
            raise RuntimeError(
                "Deferred logical-table appends require a serialized schema."
            )

        self._ensureItemSchema(
            item=item,
            serialized=serialized,
        )

        # Schema has been synchronized already. Retaining a per-item copy
        # until write() wastes memory without contributing to persistence.
        serializedSchema = serialized.pop("_schema", None)
        self._pendingAppendItems.append(
            serialized
        )

        if self.deferQueuedScopeValidation:
            if self._pendingAppendScopeId is None:
                self._pendingAppendScopeId = self.tableId
            newPaths = serializedSchema.keys() - self._pendingSerializedSchema.keys()
            for path in newPaths:
                value = serializedSchema[path]
                if isinstance(value, (tuple, list)):
                    className = value[0] if value else None
                elif isinstance(value, dict):
                    className = value.get("className") or value.get("class_name")
                else:
                    className = None
                self._pendingSerializedSchema[str(path)] = {
                    "className": str(className) if className else None
                }

        return int(
            itemId
        )

    def _flushPendingAppends(
            self,
    ) -> bool:
        if not self._pendingAppendItems:
            return False

        pendingCount = len(self._pendingAppendItems)
        buffer = self._pendingAppendItems
        pendingItems = (buffer.iterPrefix(pendingCount) if isinstance(buffer, PostgresqlAppendBuffer)
                        else iter(buffer[:pendingCount]))

        replacedScope = (self.deferQueuedScopeValidation
                         and self._pendingAppendScopeId != self.tableId)
        try:
            with self.db.transaction():
                if replacedScope:
                    schemaInfo = dict(self.queuedSchemaSynchronizer(
                        dict(self._pendingSerializedSchema)
                    ) or {})
                    columns = schemaInfo.get("columns")
                    if columns is None:
                        raise RuntimeError(
                            "Replacement logical-table schema was not synchronized."
                        )
                    self._replaceColumns(columns)
                    missing = set(self._pendingSerializedSchema) - {"self"} - set(self._columns)
                    if missing:
                        raise RuntimeError(
                            "Replacement logical-table schema is missing paths: %s"
                            % sorted(missing)
                        )
                if isinstance(buffer, PostgresqlAppendBuffer):
                    chunks = self._iterCompactAppendChunks(pendingItems)
                else:
                    chunks = (list(islice(pendingItems, self.BULK_APPEND_SIZE))
                              for _ in range(0, pendingCount, self.BULK_APPEND_SIZE))
                for chunk in chunks:
                    self._bulkUpsertSerializedItems(chunk)

                self._refreshSetCounters()
        except Exception:
            if replacedScope:
                # The transaction may have rolled back the replacement
                # schema. A retry must never trust its in-memory columns.
                self._columns = {}
                self._itemSchemaReady = False
            raise

        if isinstance(buffer, PostgresqlAppendBuffer):
            buffer.discardPrefix(pendingCount)
        else:
            del buffer[:pendingCount]
        if self.deferQueuedScopeValidation:
            self._pendingAppendScopeId = None
            self._pendingSerializedSchema.clear()

        return True

    def _iterCompactAppendChunks(self, items):
        chunk, byteCount = [], 0
        # Honor a smaller explicit/test chunk limit. Native compact rows can
        # fill larger batches, while large JSON bodies remain byte-bounded.
        rowLimit = min(self.COMPACT_APPEND_MAX_ROWS, self.BULK_APPEND_SIZE)
        for item in items:
            encoded = isinstance(item, EncodedAppendItem)
            size = item.encodedSize if encoded else 0
            limit = rowLimit if encoded else min(rowLimit, 1000)
            if chunk and (len(chunk) >= limit or byteCount + size > self.COMPACT_APPEND_MAX_BYTES):
                yield chunk
                chunk, byteCount = [], 0
            chunk.append(item)
            byteCount += size
        if chunk:
            yield chunk

    def _bulkUpsertSerializedItems(
            self,
            serializedItems,
    ) -> None:
        if not serializedItems:
            return

        canonicalRows = []
        logicalRows = []

        for serialized in serializedItems:
            itemId = int(serialized["scipionItemId"])
            enabled = bool(serialized.get("enabled", True))
            label = serialized.get("label")
            comment = serialized.get("comment")
            creation = serialized.get("creation")
            jsonValues = (serialized.jsonValues if isinstance(serialized, EncodedAppendItem)
                          else json.dumps(serialized.get("values") or {}, default=str))

            if self.setId is not None:
                canonicalRows.append((int(self.setId), itemId, enabled, label, comment, creation, jsonValues))
            else:
                logicalRows.append((int(self.tableId), itemId, int(self.parentItemId), enabled, label, comment, creation, jsonValues))

        stageRows = getattr(self.db, "executeFromStagedRows", None)
        stagedRows = canonicalRows or logicalRows
        # Staging has a fixed per-batch cost that only large batches repay.
        if (not callable(stageRows) or len(stagedRows) < STAGED_WRITE_MIN_ROWS
                or not canStageCopyRows(stagedRows)):
            stageRows = None

        if canonicalRows:
            canonicalSql = """
                WITH canonical AS (
                INSERT INTO scipion_set_items (
                    "setId", "scipionItemId", enabled, label, comment, creation, "values"
                )
                {source}
                ON CONFLICT ON CONSTRAINT ux_scipion_set_items_set_item
                DO UPDATE SET
                    enabled = EXCLUDED.enabled,
                    label = EXCLUDED.label,
                    comment = EXCLUDED.comment,
                    creation = EXCLUDED.creation,
                    "values" = EXCLUDED."values",
                    "updatedAt" = NOW()
                RETURNING "scipionItemId", enabled, label, comment, creation, "values"
                )
                INSERT INTO scipion_set_table_items (
                    "tableId", "scipionItemId", "parentItemId", enabled,
                    label, comment, creation, "values"
                )
                SELECT {rootTableId}, "scipionItemId", NULL, enabled,
                       label, comment, creation, "values"
                  FROM canonical
                ON CONFLICT ON CONSTRAINT ux_scipion_set_table_items_table_item
                DO UPDATE SET
                    "parentItemId" = EXCLUDED."parentItemId",
                    enabled = EXCLUDED.enabled,
                    label = EXCLUDED.label,
                    comment = EXCLUDED.comment,
                    creation = EXCLUDED.creation,
                    "values" = EXCLUDED."values",
                    "updatedAt" = NOW()
                """
            rootTableId = int(self.rootTableId)
            if not writesRootCopies():
                # The items only: the root logical table reads them from the Set
                canonicalSql = canonicalSql[:canonicalSql.index("RETURNING")].replace(
                    "WITH canonical AS (", "", 1)
            if stageRows is not None:
                stageRows(
                    canonicalSql.format(
                        source='SELECT "setId", "scipionItemId", enabled, label, comment, creation, '
                               '"values" FROM %s' % _CANONICAL_STAGE_TABLE,
                        rootTableId=rootTableId,
                    ),
                    canonicalRows,
                    stageTable=_CANONICAL_STAGE_TABLE,
                    stageColumns=_CANONICAL_STAGE_COLUMNS,
                    commit=False,
                )
                return
            self.db.executeValues(
                canonicalSql.format(source="VALUES %s", rootTableId=rootTableId),
                canonicalRows,
                template="(%s, %s, %s, %s, %s, %s, %s::jsonb)",
                commit=False,
            )
            return

        logicalSql = """
            INSERT INTO scipion_set_table_items (
                "tableId", "scipionItemId", "parentItemId", enabled,
                label, comment, creation, "values"
            )
            {source}
            ON CONFLICT ON CONSTRAINT ux_scipion_set_table_items_table_item
            DO UPDATE SET
                "parentItemId" = EXCLUDED."parentItemId",
                enabled = EXCLUDED.enabled,
                label = EXCLUDED.label,
                comment = EXCLUDED.comment,
                creation = EXCLUDED.creation,
                "values" = EXCLUDED."values",
                "updatedAt" = NOW()
            """
        if stageRows is not None:
            stageRows(
                logicalSql.format(
                    source='SELECT "tableId", "scipionItemId", "parentItemId", enabled, label, comment, '
                           'creation, "values" FROM %s' % _LOGICAL_STAGE_TABLE,
                ),
                logicalRows,
                stageTable=_LOGICAL_STAGE_TABLE,
                stageColumns=_LOGICAL_STAGE_COLUMNS,
                commit=False,
            )
            return
        self.db.executeValues(
            logicalSql.format(source="VALUES %s"),
            logicalRows,
            template="(%s, %s, %s, %s, %s, %s, %s, %s::jsonb)",
            commit=False,
        )

    # ------------------------------------------------------------------
    # Whole-Set copies
    # ------------------------------------------------------------------

    @classmethod
    def _copiedItemsSql(cls, selectSql, logicalSources=False):
        """Source rows of a whole-Set copy, numbered like one-by-one appends.

        Sources are root Sets or logical tables (e.g. classes), optionally
        restricted to some item ids and to enabled items. Items come in
        source order, then ascending item id. A later item whose id was
        already seen can be dropped; ids can be renumbered 1..N, or kept for
        the first source and continued after its highest id.
        """
        itemsTable, scopeColumn = (
            (cls.LOGICAL_ITEMS_TABLE, "tableId") if logicalSources
            else (cls.ROOT_ITEMS_TABLE, "setId")
        )
        return """
            WITH source AS (
                -- One scan with "= ANY" (no join), whatever the statistics say.
                -- Numbering keeps rows narrow so windows never spill to disk.
                SELECT array_position(%(sourceIds)s::int[], i."{scopeColumn}") AS ord,
                       i."scipionItemId" AS "sourceId", i.id AS "rowId"
                  FROM {itemsTable} i
                 WHERE i."{scopeColumn}" = ANY(%(sourceIds)s::int[])
                   AND (%(itemIds)s::int[] IS NULL OR i."scipionItemId" = ANY(%(itemIds)s::int[]))
                   AND (NOT %(enabledOnly)s OR i.enabled)
            ),
            kept AS (
                SELECT ord, "sourceId", "rowId"
                  FROM (SELECT source.*,
                               row_number() OVER (PARTITION BY "sourceId" ORDER BY ord) AS occurrence
                          FROM source) seen
                 WHERE NOT %(skipDuplicateIds)s OR occurrence = 1
            ),
            numbered AS (
                SELECT ord, "sourceId", "rowId",
                       CASE
                           WHEN %(renumberAll)s
                               THEN row_number() OVER (ORDER BY ord, "sourceId")
                           WHEN %(renumberAfterFirst)s AND ord > 1
                               -- Uncorrelated, so computed once whatever the plan.
                               THEN (SELECT COALESCE(MAX("sourceId") FILTER (WHERE ord = 1), 0)
                                       FROM kept)
                                    + row_number() OVER (PARTITION BY ord = 1 ORDER BY ord, "sourceId")
                           ELSE "sourceId"
                       END AS "itemId"
                  FROM kept
            ),
            copied AS (
                SELECT n.ord, n."sourceId", n."itemId", i.enabled, i.label, i.comment,
                       {creation} AS creation, i."values"
                  FROM numbered n
                  -- The scope filter keeps the hash join on the copied rows only.
                  JOIN {itemsTable} i ON i.id = n."rowId"
                                     AND i."{scopeColumn}" = ANY(%(sourceIds)s::int[])
            )
        """.format(
            itemsTable=itemsTable,
            scopeColumn=scopeColumn,
            creation=cls.STREAMING_CREATION_EXPRESSION.replace('"scipionItemId"', 'i."scipionItemId"'),
        ) + selectSql

    @contextmanager
    def _withoutNestedLoops(self):
        """Run whole-Set copy statements with hash or merge joins only.

        They join every copied row. Right after bulk writes the statistics
        can still describe tiny tables, and a nested loop then rescans the
        item table once per row. The previous setting is restored after.
        """
        with self.db.transaction():
            previous = (self.db.fetchOne("SELECT current_setting('enable_nestloop') AS value")
                        or {}).get("value", "on")
            self.db.execute("SET LOCAL enable_nestloop = off", commit=False)
            try:
                yield
            finally:
                try:
                    self.db.execute("SELECT set_config('enable_nestloop', %s, true)",
                                    (previous,), commit=False)
                except Exception:
                    # A failed statement already aborted the transaction,
                    # whose rollback discards the local setting anyway.
                    pass

    def _fetchCopyRow(self, sql, params):
        with self._withoutNestedLoops():
            return self.db.fetchOne(sql, params)

    def firstCopiedItem(self, sourceIds, logicalSources=False, itemIds=None, enabledOnly=False):
        """First copied row in append order, with its stored metadata and values."""
        return self._fetchCopyRow(self._copiedItemsSql(
            'SELECT ord, "sourceId", enabled, label, comment, creation, "values" '
            'FROM copied ORDER BY ord, "sourceId" LIMIT 1', logicalSources,
        ), self._copyParams(sourceIds, itemIds=itemIds, enabledOnly=enabledOnly))

    def countItemsWithOtherPaths(self, sourceIds, paths, logicalSources=False, itemIds=None,
                                 enabledOnly=False) -> int:
        """Copied items whose stored paths differ from paths."""
        row = self._fetchCopyRow(self._copiedItemsSql("""
            SELECT COUNT(*) AS count FROM copied
             WHERE NOT ("values" ?& %(paths)s::text[]
                        AND (SELECT COUNT(*) FROM jsonb_object_keys("values")) = %(pathCount)s)
        """, logicalSources), self._copyParams(sourceIds, itemIds=itemIds, enabledOnly=enabledOnly,
                                                paths=list(paths), pathCount=len(paths))) or {}
        return int(row.get("count") or 0)

    def countCopiedItems(self, sourceIds, logicalSources=False, itemIds=None, enabledOnly=False,
                         skipDuplicateIds=False, where="TRUE") -> int:
        """Copied items (after duplicate skipping) matching a condition on their values."""
        row = self._fetchCopyRow(self._copiedItemsSql(
            "SELECT COUNT(*) AS count FROM copied WHERE " + where, logicalSources,
        ), self._copyParams(sourceIds, itemIds=itemIds, enabledOnly=enabledOnly,
                            skipDuplicateIds=skipDuplicateIds)) or {}
        return int(row.get("count") or 0)

    def countDuplicateCopiedIds(self, sourceIds, logicalSources=False, itemIds=None,
                                enabledOnly=False) -> int:
        row = self._fetchCopyRow(self._copiedItemsSql(
            'SELECT COUNT(*) AS count FROM (SELECT COUNT(*) OVER (PARTITION BY "sourceId") AS seen '
            'FROM source) counted WHERE seen > 1',
            logicalSources,
        ), self._copyParams(sourceIds, itemIds=itemIds, enabledOnly=enabledOnly)) or {}
        return int(row.get("count") or 0)

    def countItemsWithNonIntegralPaths(self, sourceIds, integerPaths, logicalSources=False,
                                       itemIds=None, enabledOnly=False) -> int:
        """Copied items with a value at integerPaths that int() would not turn
        into the same 64-bit integer the copy writes (not a number or null)."""
        if not integerPaths:
            return 0
        row = self._fetchCopyRow(self._copiedItemsSql("""
            SELECT COUNT(*) AS count FROM copied
             WHERE EXISTS (
                 SELECT 1 FROM unnest(%(integerPaths)s::text[]) path
                  WHERE jsonb_typeof("values"->path) NOT IN ('number', 'null')
                     OR (jsonb_typeof("values"->path) = 'number'
                         AND abs(("values"->>path)::numeric) >= 9e18))
        """, logicalSources), self._copyParams(sourceIds, itemIds=itemIds, enabledOnly=enabledOnly,
                                                integerPaths=list(integerPaths))) or {}
        return int(row.get("count") or 0)

    @staticmethod
    def _copyParams(sourceIds, itemIds=None, enabledOnly=False, skipDuplicateIds=False,
                    renumberAll=False, renumberAfterFirst=False, **extra):
        params = {
            "sourceIds": [int(i) for i in sourceIds],
            "itemIds": None if itemIds is None else [int(i) for i in itemIds],
            "enabledOnly": bool(enabledOnly),
            "skipDuplicateIds": bool(skipDuplicateIds),
            "renumberAll": bool(renumberAll),
            "renumberAfterFirst": bool(renumberAfterFirst),
        }
        params.update(extra)
        return params

    def copyItemsFromSets(
            self,
            sourceIds,
            itemMetadata=None,
            logicalSources=False,
            itemIds=None,
            enabledOnly=False,
            renumberAll=False,
            renumberAfterFirst=False,
            skipDuplicateIds=False,
            integerPaths=(),
    ):
        """Copy the stored items of other Sets into this root Set.

        Values are copied unchanged except for numbers at integerPaths, which
        are truncated toward zero as Integer attributes store them. Callers
        must check every item would be stored the same way item by item.
        itemMetadata gives the enabled, label, comment and creation written
        for every item, except the keys of itemMetadata["copied"], which each
        item keeps from its source (creation as one-by-one reads expose it).
        Without itemMetadata every item keeps all of its own.
        Returns the id of the last item in append order, or None when
        nothing was copied.
        """
        self._requireWritable()
        if self.setId is None:
            raise RuntimeError("Whole-Set copies need a root Set.")
        self._synchronizePendingAppends()

        metadata = dict(itemMetadata or {})
        params = self._copyParams(
            sourceIds, itemIds=itemIds, enabledOnly=enabledOnly,
            skipDuplicateIds=skipDuplicateIds, renumberAll=renumberAll,
            renumberAfterFirst=renumberAfterFirst,
            setId=int(self.setId), rootTableId=int(self.rootTableId),
            enabled=bool(metadata.get("enabled", True)), label=metadata.get("label"),
            comment=metadata.get("comment"), creation=metadata.get("creation"),
            integerPaths=list(integerPaths or ()),
        )
        copied = (("enabled", "label", "comment", "creation") if itemMetadata is None
                  else tuple(metadata.get("copied") or ()))
        with self._withoutNestedLoops():
            return self._copyItems(params, logicalSources, copied)

    def _copyItems(self, params, logicalSources, copiedMetadata):
        last = self.db.fetchOne(self._copiedItemsSql(
            'SELECT "itemId" FROM numbered ORDER BY ord DESC, "sourceId" DESC LIMIT 1',
            logicalSources,
        ), params)
        if not last:
            return None

        columns = ", ".join(key if key in copiedMetadata else "%%(%s)s" % key
                            for key in ("enabled", "label", "comment", "creation"))
        insertSql = """
            , canonical AS (
                INSERT INTO scipion_set_items (
                    "setId", "scipionItemId", enabled, label, comment, creation, "values"
                )
                SELECT %(setId)s, "itemId", {columns},
                       CASE WHEN cardinality(%(integerPaths)s::text[]) = 0 THEN "values"
                            ELSE "values" || COALESCE((
                                SELECT jsonb_object_agg(path, to_jsonb(trunc(("values"->>path)::numeric)::bigint))
                                  FROM unnest(%(integerPaths)s::text[]) path
                                 WHERE jsonb_typeof("values"->path) = 'number'), '{{}}'::jsonb)
                       END
                  FROM copied
                RETURNING "scipionItemId", enabled, label, comment, creation, "values"
            )
            INSERT INTO scipion_set_table_items (
                "tableId", "scipionItemId", "parentItemId", enabled,
                label, comment, creation, "values"
            )
            SELECT %(rootTableId)s, "scipionItemId", NULL, enabled,
                   label, comment, creation, "values"
              FROM canonical
        """.format(columns=columns)
        if not writesRootCopies():
            # The items only: the root logical table reads them from the Set
            insertSql = insertSql[:insertSql.index("RETURNING")].replace(", canonical AS (", "", 1)
        self.db.execute(self._copiedItemsSql(insertSql, logicalSources), params, commit=False)
        self._refreshSetCounters()
        return int(last["itemId"])

    def insert(
            self,
            item,
    ) -> None:
        """
        Insert an item whose id has already been assigned.

        Normal PostgreSQL appends should use appendItem()
        so id allocation remains concurrency-safe.
        """
        self._requireWritable()

        if self._getItemId(item) is None:
            raise ValueError(
                "PostgreSQL Set insert requires "
                "an existing item id. Use appendItem()."
            )

        with self.db.transaction():
            self._synchronizePendingAppends()
            self._upsertItem(
                item
            )
            self._refreshSetCounters()

    def update(
            self,
            item,
    ) -> None:
        self._requireWritable()

        if self._getItemId(item) is None:
            raise ValueError(
                "PostgreSQL Set update requires "
                "an existing item id."
            )

        with self.db.transaction():
            self._synchronizePendingAppends()
            self._upsertItem(
                item
            )
            self._refreshSetCounters()

    def delete(
            self,
            item,
    ) -> None:
        self._requireWritable()

        itemId = self._getItemId(
            item
        )

        if itemId is None:
            raise ValueError(
                "PostgreSQL Set delete requires "
                "an existing item id."
            )

        with self.db.transaction():
            self._synchronizePendingAppends()
            if self.setId is not None:
                self.db.execute(
                    """
                    DELETE FROM scipion_set_tables
                     WHERE "setId" = %s
                       AND "parentTableId" = %s
                       AND "parentItemId" = %s
                       AND "tableKind" = 'child'
                    """,
                    (
                        int(self.setId),
                        int(self.rootTableId),
                        int(itemId),
                    ),
                    commit=False,
                )
                self.db.execute(
                    """
                    DELETE FROM scipion_set_table_items
                     WHERE "tableId" = %s
                       AND "scipionItemId" = %s
                    """,
                    (
                        int(self.rootTableId),
                        int(itemId),
                    ),
                    commit=False,
                )

                self.db.execute(
                    """
                    DELETE FROM scipion_set_items
                     WHERE "setId" = %s
                       AND "scipionItemId" = %s
                    """,
                    (
                        int(self.setId),
                        int(itemId),
                    ),
                    commit=False,
                )

            else:
                self.db.execute(
                    """
                    DELETE FROM scipion_set_table_items
                     WHERE "tableId" = %s
                       AND "scipionItemId" = %s
                    """,
                    (
                        int(self.tableId),
                        int(itemId),
                    ),
                    commit=False,
                )

            self._refreshSetCounters()

    def clear(self) -> None:
        self._requireWritable()

        with self.db.transaction():
            self._synchronizePendingAppends()
            if self.setId is not None:
                self.db.execute(
                    """
                    DELETE FROM scipion_set_tables
                     WHERE "setId" = %s
                       AND "parentTableId" = %s
                       AND "tableKind" = 'child'
                    """,
                    (
                        int(self.setId),
                        int(self.rootTableId),
                    ),
                    commit=False,
                )
                self.db.execute(
                    """
                    DELETE FROM scipion_set_table_items
                     WHERE "tableId" = %s
                    """,
                    (
                        int(self.rootTableId),
                    ),
                    commit=False,
                )

                self.db.execute(
                    """
                    DELETE FROM scipion_set_items
                     WHERE "setId" = %s
                    """,
                    (
                        int(self.setId),
                    ),
                    commit=False,
                )

            else:
                self.db.execute(
                    """
                    DELETE FROM scipion_set_table_items
                     WHERE "tableId" = %s
                    """,
                    (
                        int(self.tableId),
                    ),
                    commit=False,
                )

            self._refreshSetCounters()

    def setProperty(
            self,
            key,
            value,
    ) -> None:
        self._requireWritable()

        jsonValue = json.dumps(
            value,
            default=str,
        )

        propertyValue = (
            None
            if value is None
            else (
                jsonValue
                if isinstance(
                    value,
                    (
                        dict,
                        list,
                        tuple,
                    ),
                )
                else str(value)
            )
        )

        if self.tableId is not None:
            self.db.execute(
                """
                UPDATE scipion_set_tables
                   SET properties = (
                           COALESCE(
                               properties,
                               '{}'::jsonb
                           )
                           || jsonb_build_object(
                               %s,
                               %s::jsonb
                           )
                       ),
                       "updatedAt" = NOW()
                 WHERE id = %s
                """,
                (
                    str(key),
                    jsonValue,
                    int(self.tableId),
                ),
                commit=False,
            )

            self._tableProperties[
                str(key)
            ] = value

            return

        self.db.execute(
            """
            INSERT INTO scipion_set_properties (
                "setId",
                key,
                value
            )
            VALUES (
                %s,
                %s,
                %s
            )
            ON CONFLICT (
                "setId",
                key
            )
            DO UPDATE SET
                value = EXCLUDED.value
            """,
            (
                int(self.setId),
                str(key),
                propertyValue,
            ),
            commit=False,
        )

        self.db.execute(
            """
            UPDATE scipion_sets
               SET properties = (
                       COALESCE(
                           properties,
                           '{}'::jsonb
                       )
                       || jsonb_build_object(
                           %s,
                           %s::jsonb
                       )
                   ),
                   "updatedAt" = NOW()
             WHERE id = %s
            """,
            (
                str(key),
                jsonValue,
                int(self.setId),
            ),
            commit=False,
        )

    def deleteProperty(
            self,
            key,
    ) -> None:
        self._requireWritable()

        if self.tableId is not None:
            self.db.execute(
                """
                UPDATE scipion_set_tables
                   SET properties = (
                           COALESCE(
                               properties,
                               '{}'::jsonb
                           )
                           - %s
                       ),
                       "updatedAt" = NOW()
                 WHERE id = %s
                """,
                (
                    str(key),
                    int(self.tableId),
                ),
                commit=False,
            )

            self._tableProperties.pop(
                str(key),
                None,
            )

            return

        self.db.execute(
            """
            DELETE FROM scipion_set_properties
             WHERE "setId" = %s
               AND key = %s
            """,
            (
                int(self.setId),
                str(key),
            ),
            commit=False,
        )

        self.db.execute(
            """
            UPDATE scipion_sets
               SET properties = (
                       COALESCE(
                           properties,
                           '{}'::jsonb
                       )
                       - %s
                   ),
                   "updatedAt" = NOW()
             WHERE id = %s
            """,
            (
                str(key),
                int(self.setId),
            ),
            commit=False,
        )

    def commit(self) -> None:
        self._requireWritable()

        if self._synchronizePendingAppends():
            return

        # Through the helper, so it knows nothing of this thread waits for a commit any longer
        commit = getattr(self.db, "commit", None)
        commit() if callable(commit) else self.db.conn.commit()

    def close(self) -> None:
        """
        The PostgreSQL connection belongs to the project mapper.

        Closing one runtime Set must not close the shared
        project-level PostgreSQL connection.
        """
        if isinstance(self._pendingAppendItems, PostgresqlAppendBuffer):
            self._pendingAppendItems.clear()
        self._pendingAppendScopeId = None
        self._pendingSerializedSchema.clear()
        return None

    def _requireWritable(self, refreshScope=True) -> None:
        if not self.writable:
            raise RuntimeError(
                "PostgreSQL runtime Set is read-only."
            )

        if refreshScope and self.tableId is not None:
            self._refreshLogicalTableScope()

        if self._scopeId is None:
            raise RuntimeError(
                "Writable PostgreSQL Set does not "
                "have an active storage scope."
            )

        if (
                self.setId is not None
                and self.rootTableId is None
        ):
            raise RuntimeError(
                "Writable PostgreSQL root Set does not "
                "have a root logical table."
            )

        if (
                self.tableId is not None
                and self.parentItemId is None
        ):
            raise RuntimeError(
                "Writable PostgreSQL logical-table Set "
                "does not have a parent item id."
            )

    def _getAdvisoryLockKey(
            self,
    ) -> int:
        """
        Keep root and logical-table lock namespaces separate.

        PostgreSQL identifiers are positive, so negative table
        ids cannot collide with root Set ids.
        """
        if self.setId is not None:
            return int(
                self.setId
            )

        return -int(
            self.tableId
        )

    def _getItemId(
            self,
            item,
    ) -> Optional[int]:
        getter = getattr(
            item,
            "getObjId",
            None,
        )

        if not callable(getter):
            return None

        value = getter()

        if value in (
                None,
                "",
        ):
            return None

        return int(
            value
        )

    def _setItemId(
            self,
            item,
            itemId: int,
    ) -> None:
        setter = getattr(
            item,
            "setObjId",
            None,
        )

        if not callable(setter):
            raise TypeError(
                "Runtime Set item does not expose "
                "setObjId()."
            )

        setter(
            int(itemId)
        )

    def _ensureItemSchema(
            self,
            item,
            serialized: Dict[str, Any],
    ) -> None:
        serializedSchema = serialized.get(
            "_schema"
        )

        hasSerializedSchema = isinstance(
            serializedSchema,
            dict,
        )

        covered = getattr(self, "_coveredSchema", None)
        if (self._itemSchemaReady and hasSerializedSchema and covered is not None
                and type(self._columns) is dict and serializedSchema.keys() == covered[0]
                and covered[1] <= self._columns.keys()):
            # Items of one Set usually share their exact path set: reuse its
            # normalized paths, still checked against the live columns.
            return

        requiredPaths = {
            str(path)
            for path in (
                    serializedSchema or {}
            )
            if str(path) != "self"
        }

        if self._itemSchemaReady:
            # Third-party/custom serializers may not expose _schema.
            # Preserve the previous one-time synchronization contract
            # for those serializers.
            if not hasSerializedSchema:
                return

            # The existing Set schema already covers this item.
            # Compare with the live keys view instead of building a temporary
            # Set from the full column registry on every append.
            covered = (requiredPaths <= self._columns.keys()
                       if type(self._columns) is dict
                       else requiredPaths.issubset(self._columns))
            if covered:
                self._coveredSchema = (frozenset(serializedSchema), frozenset(requiredPaths))
                return

        if getattr(self, "deferQueuedScopeValidation", False):
            # Schema growth is a database write, so bind it to the current
            # child-table generation even though ordinary appends stay queued.
            self._refreshLogicalTableScope()
            if (self._itemSchemaReady and hasSerializedSchema
                    and requiredPaths <= self._columns.keys()):
                return

        synchronizer = (
            self.itemSchemaSynchronizer
        )

        if not callable(
                synchronizer
        ):
            raise RuntimeError(
                "Writable PostgreSQL Set does not "
                "have an item schema synchronizer."
            )

        schemaInfo = dict(
            synchronizer(
                item
            )
            or {}
        )

        columns = schemaInfo.get(
            "columns"
        )

        if columns is None:
            raise RuntimeError(
                "PostgreSQL item schema "
                "synchronizer did not return columns."
            )

        self._replaceColumns(
            columns
        )

        # Empty schemas are valid. This flag records that
        # synchronization completed successfully.
        self._itemSchemaReady = True

        missingPaths = (
                requiredPaths
                - set(
            self._columns
        )
        )

        if missingPaths:
            raise RuntimeError(
                "PostgreSQL item schema synchronization "
                "did not persist all Scipion paths. "
                "missingPaths=%s"
                % sorted(
                    missingPaths
                )
            )

    def _serializeItem(
            self,
            item,
    ) -> Dict[str, Any]:
        # All callers validate writability and the current logical-table
        # scope before reaching serialization. Repeating that check here
        # issues a second table-identity query for every queued child item.
        serialized = dict(
            self.itemSerializer(
                item
            )
            or {}
        )

        itemId = serialized.get(
            "scipionItemId"
        )

        if itemId in (
                None,
                "",
        ):
            raise ValueError(
                "Serialized PostgreSQL Set item "
                "does not contain scipionItemId."
            )

        serialized[
            "scipionItemId"
        ] = int(
            itemId
        )

        serialized[
            "values"
        ] = dict(
            serialized.get(
                "values"
            )
            or {}
        )

        return serialized

    def _upsertItem(
            self,
            item,
    ) -> None:
        serialized = self._serializeItem(
            item
        )

        self._ensureItemSchema(
            item=item,
            serialized=serialized,
        )

        self._upsertSerializedItem(
            serialized
        )

        if (
                self.setId is not None
                and self.nestedItemSynchronizer
                is not None
        ):
            self.nestedItemSynchronizer(
                item,
                int(
                    serialized[
                        "scipionItemId"
                    ]
                ),
            )

    def _upsertSerializedItem(
            self,
            serialized,
    ) -> None:
        itemId = int(
            serialized[
                "scipionItemId"
            ]
        )

        enabled = bool(
            serialized.get(
                "enabled",
                True,
            )
        )

        label = serialized.get(
            "label"
        )

        comment = serialized.get(
            "comment"
        )

        creation = serialized.get(
            "creation"
        )

        jsonValues = json.dumps(
            serialized.get(
                "values"
            )
            or {},
            default=str,
        )

        if self.setId is not None:
            self._upsertRootItem(
                itemId=itemId,
                enabled=enabled,
                label=label,
                comment=comment,
                creation=creation,
                jsonValues=jsonValues,
            )

        else:
            self._upsertLogicalItem(
                itemId=itemId,
                enabled=enabled,
                label=label,
                comment=comment,
                creation=creation,
                jsonValues=jsonValues,
            )

    def _upsertRootItem(
            self,
            *,
            itemId: int,
            enabled: bool,
            label,
            comment,
            creation,
            jsonValues: str,
    ) -> None:
        self.db.execute(
            """
            INSERT INTO scipion_set_items (
                "setId",
                "scipionItemId",
                enabled,
                label,
                comment,
                creation,
                "values"
            )
            VALUES (
                %s,
                %s,
                %s,
                %s,
                %s,
                %s,
                %s::jsonb
            )
            ON CONFLICT ON CONSTRAINT
                ux_scipion_set_items_set_item
            DO UPDATE SET
                enabled = EXCLUDED.enabled,
                label = EXCLUDED.label,
                comment = EXCLUDED.comment,
                creation = EXCLUDED.creation,
                "values" = EXCLUDED."values",
                "updatedAt" = NOW()
            """,
            (
                int(self.setId),
                int(itemId),
                enabled,
                label,
                comment,
                creation,
                jsonValues,
            ),
            commit=False,
        )
        if not writesRootCopies():
            return

        self.db.execute(
            """
            INSERT INTO scipion_set_table_items (
                "tableId",
                "scipionItemId",
                "parentItemId",
                enabled,
                label,
                comment,
                creation,
                "values"
            )
            VALUES (
                %s,
                %s,
                NULL,
                %s,
                %s,
                %s,
                %s,
                %s::jsonb
            )
            ON CONFLICT ON CONSTRAINT
                ux_scipion_set_table_items_table_item
            DO UPDATE SET
                "parentItemId" = NULL,
                enabled = EXCLUDED.enabled,
                label = EXCLUDED.label,
                comment = EXCLUDED.comment,
                creation = EXCLUDED.creation,
                "values" = EXCLUDED."values",
                "updatedAt" = NOW()
            """,
            (
                int(self.rootTableId),
                int(itemId),
                enabled,
                label,
                comment,
                creation,
                jsonValues,
            ),
            commit=False,
        )

    def _upsertLogicalItem(
            self,
            *,
            itemId: int,
            enabled: bool,
            label,
            comment,
            creation,
            jsonValues: str,
    ) -> None:
        self.db.execute(
            """
            INSERT INTO scipion_set_table_items (
                "tableId",
                "scipionItemId",
                "parentItemId",
                enabled,
                label,
                comment,
                creation,
                "values"
            )
            VALUES (
                %s,
                %s,
                %s,
                %s,
                %s,
                %s,
                %s,
                %s::jsonb
            )
            ON CONFLICT ON CONSTRAINT
                ux_scipion_set_table_items_table_item
            DO UPDATE SET
                "parentItemId" =
                    EXCLUDED."parentItemId",
                enabled = EXCLUDED.enabled,
                label = EXCLUDED.label,
                comment = EXCLUDED.comment,
                creation = EXCLUDED.creation,
                "values" = EXCLUDED."values",
                "updatedAt" = NOW()
            """,
            (
                int(self.tableId),
                int(itemId),
                int(self.parentItemId),
                enabled,
                label,
                comment,
                creation,
                jsonValues,
            ),
            commit=False,
        )

    def _refreshSetCounters(
            self,
    ) -> None:
        query = """
            SELECT
                COUNT(*) AS "itemsCount",
                MAX(
                    "scipionItemId"
                ) AS "maxItemId"
              FROM {itemsTable}
             WHERE "{scopeColumn}" = %s
        """.format(
            itemsTable=self._itemsTable,
            scopeColumn=self._scopeColumn,
        )

        row = self.db.fetchOne(
            query,
            (
                int(self._scopeId),
            ),
        ) or {}

        itemsCount = int(
            row.get(
                "itemsCount"
            )
            or 0
        )

        maxItemId = row.get(
            "maxItemId"
        )

        normalizedMaxItemId = (
            int(maxItemId)
            if maxItemId is not None
            else None
        )

        if self.setId is not None:
            self.db.execute(
                """
                UPDATE scipion_sets
                   SET properties = (
                           COALESCE(
                               properties,
                               '{}'::jsonb
                           )
                           || jsonb_build_object(
                               'itemsCount',
                               %s,
                               'maxItemId',
                               %s,
                               'incremental',
                               TRUE
                           )
                       ),
                       "updatedAt" = NOW()
                 WHERE id = %s
                """,
                (
                    itemsCount,
                    normalizedMaxItemId,
                    int(self.setId),
                ),
                commit=False,
            )

            self.db.execute(
                """
                UPDATE scipion_set_tables
                   SET properties = (
                           COALESCE(
                               properties,
                               '{}'::jsonb
                           )
                           || jsonb_build_object(
                               'itemsCount',
                               %s,
                               'maxItemId',
                               %s,
                               'incremental',
                               TRUE
                           )
                       ),
                       "updatedAt" = NOW()
                 WHERE id = %s
                   AND "setId" = %s
                   AND "tableKind" = 'root'
                """,
                (
                    itemsCount,
                    normalizedMaxItemId,
                    int(self.rootTableId),
                    int(self.setId),
                ),
                commit=False,
            )

            return

        self.db.execute(
            """
            UPDATE scipion_set_tables
               SET properties = (
                       COALESCE(
                           properties,
                           '{}'::jsonb
                       )
                       || jsonb_build_object(
                           'itemsCount',
                           %s,
                           'maxItemId',
                           %s,
                           'incremental',
                           TRUE
                       )
                   ),
                   "updatedAt" = NOW()
             WHERE id = %s
            """,
            (
                itemsCount,
                normalizedMaxItemId,
                int(self.tableId),
            ),
            commit=False,
        )

        self._tableProperties.update({
            "itemsCount": itemsCount,
            "maxItemId": normalizedMaxItemId,
            "incremental": True,
        })

    # ------------------------------------------------------------------
    # Set properties
    # ------------------------------------------------------------------

    def hasProperty(self, key):
        self._refreshLogicalTableScope()
        if self.tableId is not None:
            return (
                str(key)
                in self._tableProperties
            )

        row = self.db.fetchOne(
            """
            SELECT 1
              FROM scipion_set_properties
             WHERE "setId" = %s
               AND key = %s
             LIMIT 1
            """,
            (
                self.setId,
                str(key),
            ),
        )

        return row is not None

    def getProperty(
            self,
            key,
            defaultValue=None,
    ):
        self._refreshLogicalTableScope()
        if self.tableId is not None:
            return self._tableProperties.get(
                str(key),
                defaultValue,
            )

        row = self.db.fetchOne(
            """
            SELECT value
              FROM scipion_set_properties
             WHERE "setId" = %s
               AND key = %s
             LIMIT 1
            """,
            (
                self.setId,
                str(key),
            ),
        )

        return (
            row.get("value")
            if row
            else defaultValue
        )

    def getPropertyKeys(self):
        self._refreshLogicalTableScope()
        if self.tableId is not None:
            return sorted(
                self._tableProperties
            )

        rows = self.db.fetchAll(
            """
            SELECT key
              FROM scipion_set_properties
             WHERE "setId" = %s
             ORDER BY key ASC
            """,
            (self.setId,),
        )

        return [
            row["key"]
            for row in rows or []
        ]

    def getProperties(self):
        """All properties as getPropertyKeys() and getProperty() return them,
        validating the storage scope once instead of once per property."""
        self._refreshLogicalTableScope()
        if self.tableId is not None:
            return {
                str(key): self._tableProperties.get(str(key))
                for key in sorted(self._tableProperties)
            }
        rows = self.db.fetchAll(
            """
            SELECT key, value
              FROM scipion_set_properties
             WHERE "setId" = %s
             ORDER BY key ASC
            """,
            (self.setId,),
        )
        return {
            row["key"]: row["value"]
            for row in rows or []
        }

    def refreshProperties(self):
        """
        Refresh properties cached by logical-table mappers.

        Root Set properties are queried directly from PostgreSQL
        and therefore do not need a local refresh.
        """
        self._refreshLogicalTableScope()

        if self.tableId is not None:
            self._tableProperties = (
                self._loadLogicalTableProperties()
            )

    def getItemSchemaColumns(self):
        """Return the complete persisted schema without reading Set items."""
        self._refreshReadSchema()
        return [dict(column) for column in self._columns.values()]

    # ------------------------------------------------------------------
    # Pending mapper operations
    # ------------------------------------------------------------------

    def aggregate(
            self,
            operations,
            operationLabel,
            groupByLabels=None,
    ):
        """
        Execute read-only aggregate queries over PostgreSQL Set snapshots.

        The returned rows follow the SqliteFlatMapper contract used by
        pyworkflow.object.Set.aggregate().
        """
        self._refreshReadSchema()

        operations = self._normalizeAggregateArguments(
            operations
        )

        operationLabels = (
            self._normalizeAggregateArguments(
                operationLabel
            )
        )

        groupByLabels = (
            self._normalizeAggregateArguments(
                groupByLabels
            )
        )

        if not operations:
            raise ValueError(
                "At least one aggregate operation is required"
            )

        if not operationLabels:
            raise ValueError(
                "At least one aggregate operation label is required"
            )

        selectParts = []
        selectParams = []

        for labelIndex, label in enumerate(
                operationLabels
        ):
            label = str(label)

            expression, expressionParams = (
                self._fieldExpression(
                    label
                )
            )

            for operation in operations:
                operationText = str(
                    operation
                ).strip()

                normalizedOperation = (
                    operationText.lower()
                )

                aggregateExpression = (
                    self._buildAggregateExpression(
                        operation=normalizedOperation,
                        expression=expression,
                    )
                )

                if labelIndex == 0:
                    alias = operationText
                else:
                    alias = (
                            operationText
                            + label
                    )

                selectParts.append(
                    "%s AS %s"
                    % (
                        aggregateExpression,
                        self._quoteSqlIdentifier(
                            alias
                        ),
                    )
                )

                selectParams.extend(
                    expressionParams
                )

        aggregateColumnsCount = len(
            selectParts
        )

        groupByOrdinals = []

        for groupIndex, groupByLabel in enumerate(
                groupByLabels
        ):
            groupByLabel = str(
                groupByLabel
            )

            expression, expressionParams = (
                self._fieldExpression(
                    groupByLabel
                )
            )

            selectParts.append(
                "%s AS %s"
                % (
                    expression,
                    self._quoteSqlIdentifier(
                        groupByLabel
                    ),
                )
            )

            selectParams.extend(
                expressionParams
            )

            groupByOrdinals.append(
                aggregateColumnsCount
                + groupIndex
                + 1
            )

        query = """
            SELECT {selectParts}
              FROM {itemsTable}
             WHERE "{scopeColumn}" = %s
        """.format(
            selectParts=", ".join(
                selectParts
            ),
            itemsTable=self._itemsTable,
            scopeColumn=self._scopeColumn,
        )

        params = list(
            selectParams
        )

        params.append(
            self._scopeId
        )

        if groupByOrdinals:
            query += (
                    "\n GROUP BY "
                    + ", ".join(
                str(ordinal)
                for ordinal
                in groupByOrdinals
            )
            )

        rows = self.db.fetchAll(
            query,
            tuple(params),
        )

        return [
            dict(row)
            for row in rows or []
        ]

    @staticmethod
    def _normalizeAggregateArguments(
            value,
    ) -> List[Any]:
        if value is None:
            return []

        if isinstance(
                value,
                (list, tuple),
        ):
            return list(value)

        return [value]

    @staticmethod
    def _quoteSqlIdentifier(
            value,
    ) -> str:
        identifier = str(
            value
        ).replace(
            '"',
            '""',
        )

        return '"%s"' % identifier

    @staticmethod
    def _buildAggregateExpression(
            *,
            operation,
            expression,
    ) -> str:
        aggregateFunctions = {
            "count": "COUNT",
            "min": "MIN",
            "max": "MAX",
            "sum": "SUM",
        }

        functionName = aggregateFunctions.get(
            operation
        )

        if functionName is not None:
            return "%s(%s)" % (
                functionName,
                expression,
            )

        if operation == "avg":
            return (
                "AVG(%s)::DOUBLE PRECISION"
                % expression
            )

        if operation == "total":
            return (
                "COALESCE(SUM(%s), 0)"
                "::DOUBLE PRECISION"
                % expression
            )

        if operation == "group_concat":
            return (
                "STRING_AGG("
                "(%s)::TEXT, ','"
                ")"
                % expression
            )

        raise ValueError(
            "Unsupported PostgreSQL aggregate "
            "operation: %s"
            % operation
        )

    def unique(
            self,
            attributes,
            where=None,
    ):
        self._refreshReadSchema()
        if isinstance(
                attributes,
                str,
        ):
            labels = [
                attributes,
            ]
        else:
            labels = [
                str(attribute)
                for attribute
                in attributes or []
            ]

        if not labels:
            raise ValueError(
                "At least one attribute is required"
            )

        selectParts = []
        selectParams = []
        aliases = []

        for index, label in enumerate(
                labels
        ):
            expression, expressionParams = (
                self._fieldExpression(
                    label
                )
            )

            alias = (
                    "value_%d"
                    % index
            )

            selectParts.append(
                '%s AS "%s"'
                % (
                    expression,
                    alias,
                )
            )

            selectParams.extend(
                expressionParams
            )

            aliases.append(
                alias
            )

        whereSql, whereParams = (
            self._buildWhere(
                where
            )
        )

        query = """
            SELECT DISTINCT {selectParts}
              FROM {itemsTable}
             WHERE "{scopeColumn}" = %s
        """.format(
            selectParts=", ".join(
                selectParts
            ),
            itemsTable=self._itemsTable,
            scopeColumn=self._scopeColumn,
        )

        params = list(
            selectParams
        )

        params.append(
            self._scopeId
        )

        if whereSql:
            query += (
                    "\n AND "
                    + whereSql
            )

            params.extend(
                whereParams
            )

        rows = self.db.fetchAll(
            query,
            tuple(params),
        )

        result = {
            label: []
            for label in labels
        }

        for row in rows or []:
            for label, alias in zip(
                    labels,
                    aliases,
            ):
                result[label].append(
                    row.get(alias)
                )

        if len(labels) == 1:
            return result[
                labels[0]
            ]

        return result

    # ------------------------------------------------------------------
    # Storage-scope helpers
    # ------------------------------------------------------------------

    def _buildItemsSelectQuery(
            self,
    ) -> str:
        return """
            SELECT id,
                   "{scopeColumn}",
                   "scipionItemId",
                   {parentItemExpression},
                   enabled,
                   label,
                   comment,
                   {creationExpression}
                       AS creation,
                   "values",
                   "createdAt",
                   "updatedAt"
              FROM {itemsTable}
             WHERE "{scopeColumn}" = %s
        """.format(
            scopeColumn=(
                self._scopeColumn
            ),
            parentItemExpression=(
                self._parentItemExpression
            ),
            creationExpression=(
                self
                .STREAMING_CREATION_EXPRESSION
            ),
            itemsTable=(
                self._itemsTable
            ),
        )

    def _loadLogicalTableProperties(
            self,
    ) -> Dict[str, Any]:
        row = self.db.fetchOne(
            """
            SELECT properties
              FROM scipion_set_tables
             WHERE id = %s
             LIMIT 1
            """,
            (self.tableId,),
        )

        if not row:
            return {}

        properties = row.get(
            "properties"
        )

        if isinstance(
                properties,
                dict,
        ):
            return dict(
                properties
            )

        if isinstance(
                properties,
                str,
        ):
            try:
                parsed = json.loads(
                    properties
                )
            except Exception:
                return {}

            if isinstance(
                    parsed,
                    dict,
            ):
                return dict(
                    parsed
                )

        return {}

    # ------------------------------------------------------------------
    # Query construction
    # ------------------------------------------------------------------

    @staticmethod
    def _indexColumns(
            columns,
    ) -> Dict[str, Dict[str, Any]]:
        """
        Normalize PostgreSQL Set column metadata into the
        label-indexed representation used by query builders.
        """
        indexedColumns = {}

        for rawColumn in columns or []:
            column = dict(
                rawColumn or {}
            )

            labelProperty = column.get(
                "labelProperty"
            )

            if labelProperty in (
                    None,
                    "",
            ):
                raise ValueError(
                    "PostgreSQL Set column does not "
                    "define labelProperty."
                )

            indexedColumns[
                str(labelProperty)
            ] = column

        return indexedColumns

    def _replaceColumns(
            self,
            columns,
    ) -> bool:
        if isinstance(
                columns,
                dict,
        ):
            indexedColumns = {
                str(label): dict(
                    column or {}
                )
                for label, column
                in columns.items()
            }
        else:
            indexedColumns = (
                self._indexColumns(
                    columns
                )
            )

        if indexedColumns == self._columns:
            return False

        self._columns = indexedColumns
        self._itemSchemaReady = bool(
            self._columns
        )

        updater = self.itemColumnsUpdater

        if callable(
                updater
        ):
            updater([
                dict(column)
                for column in sorted(
                    self._columns.values(),
                    key=lambda column: (
                        int(
                            column.get(
                                "position"
                            )
                            or 0
                        ),
                        str(
                            column.get(
                                "labelProperty"
                            )
                            or ""
                        ),
                    ),
                )
            ])

        return True

    def _mergeColumns(
            self,
            columns,
    ) -> bool:
        """
        Merge newly persisted columns into the runtime Set schema.

        A PostgreSQL Set schema is cumulative while the storage scope
        remains active. A temporarily empty or stale database read must
        not discard columns already discovered by a successful runtime
        item-schema synchronization.
        """
        if isinstance(
                columns,
                dict,
        ):
            indexedColumns = {
                str(label): dict(
                    column or {}
                )
                for label, column
                in columns.items()
            }
        else:
            indexedColumns = (
                self._indexColumns(
                    columns
                )
            )

        if not indexedColumns:
            return False

        mergedColumns = dict(
            self._columns
        )

        mergedColumns.update(
            indexedColumns
        )

        return self._replaceColumns(
            mergedColumns
        )

    def _refreshColumns(
            self,
    ) -> bool:
        return self._mergeColumns(
            self._loadColumns()
        )

    def _refreshReadSchema(
            self,
    ) -> None:
        self._synchronizePendingAppends()
        self._dynamicFieldValueTypes.clear()

        scopeChanged = (
            self
            ._refreshLogicalTableScope()
        )

        if not scopeChanged:
            self._refreshColumns()

    def _loadColumns(
            self,
    ) -> Dict[str, Dict[str, Any]]:
        query = """
            SELECT "labelProperty",
                   "className",
                   "valueType",
                   position
              FROM {columnsTable}
             WHERE "{scopeColumn}" = %s
             ORDER BY position ASC
        """.format(
            columnsTable=self._columnsTable,
            scopeColumn=self._scopeColumn,
        )

        rows = self.db.fetchAll(
            query,
            (self._scopeId,),
        )

        return self._indexColumns(
            rows
        )

    def _buildItems(
            self,
            rows,
            rowFilter=None,
            objectFilter=None,
    ):
        return list(self._iterItems(rows, rowFilter, objectFilter))

    def _iterItems(self, rows, rowFilter=None, objectFilter=None, reuseItems=False):
        refill = self.itemRefiller if reuseItems else None

        def buildItems():
            previous = None
            for row in rows if rows is not None else ():
                if rowFilter is not None and not rowFilter(row):
                    continue
                item = None
                if refill is not None and previous is not None:
                    item = refill(previous, dict(row))
                if item is None:
                    item = self.itemBuilder(dict(row))
                previous = item
                if objectFilter is None or objectFilter(item):
                    yield item
        return _PostgresqlItemIterator(buildItems(), rows)


    @staticmethod
    def fmtDate(
            date,
    ):
        normalizedDate = date.replace(
            microsecond=0
        )

        return "'%s'" % normalizedDate

    def _buildWhere(
            self,
            where,
    ) -> Tuple[str, List[Any]]:
        if where is None:
            return "", []

        whereText = str(
            where
        ).strip()

        if whereText in (
                "",
                "1",
                "1=1",
        ):
            return "", []

        params: List[Any] = []
        orClauses = []

        orParts = re.split(
            r"\s+OR\s+",
            whereText,
            flags=re.IGNORECASE,
        )

        for orPart in orParts:
            andClauses = []

            andParts = re.split(
                r"\s+AND\s+",
                orPart,
                flags=re.IGNORECASE,
            )

            for part in andParts:
                inMatch = self.WHERE_IN_PATTERN.match(part)

                if inMatch is not None:
                    field = inMatch.group("field")
                    values = [self._normalizeFieldValue(field, self._parseWhereValue(value))
                              for value in inMatch.group("values").split(",") if value.strip()]
                    if not values:
                        andClauses.append("FALSE")
                        continue
                    expression, expressionParams = self._fieldExpression(field)
                    andClauses.append("%s = ANY(%%s)" % expression)
                    params.extend(expressionParams)
                    params.append(values)
                    continue

                match = self.WHERE_PART_PATTERN.match(
                    part
                )

                if match is None:
                    raise NotImplementedError(
                        "Unsupported PostgreSQL set where expression: %s"
                        % whereText
                    )

                field = match.group(
                    "field"
                )

                operator = match.group(
                    "operator"
                )

                if operator == "==":
                    operator = "="
                elif operator == "<>":
                    operator = "!="

                value = self._parseWhereValue(
                    match.group("value")
                )

                if (
                        field == "creation"
                        and operator == ">"
                        and str(value).strip() == "0"
                ):
                    andClauses.append(
                        '"scipionItemId" > 0'
                    )
                    continue

                expression, expressionParams = (
                    self._fieldExpression(
                        field
                    )
                )

                andClauses.append(
                    "%s %s %%s"
                    % (
                        expression,
                        operator,
                    )
                )

                params.extend(
                    expressionParams
                )

                params.append(
                    self._normalizeFieldValue(
                        field,
                        value,
                    )
                )

            groupSql = " AND ".join(
                andClauses
            )

            if len(andClauses) > 1:
                groupSql = "(%s)" % groupSql

            orClauses.append(
                groupSql
            )

        return (
            " OR ".join(orClauses),
            params,
        )


    def _buildOrderBy(
            self,
            orderBy,
            direction,
    ) -> Tuple[str, List[Any]]:
        if orderBy is None:
            return "", []

        fields: Sequence[Any]

        if isinstance(
                orderBy,
                (list, tuple),
        ):
            fields = orderBy
        else:
            fields = [
                orderBy,
            ]

        normalizedDirection = str(
            direction or "ASC"
        ).upper()

        if normalizedDirection not in (
                "ASC",
                "DESC",
        ):
            raise ValueError(
                "Invalid order direction: %s"
                % direction
            )

        expressions = []
        params: List[Any] = []

        for field in fields:
            expression, expressionParams = (
                self._fieldExpression(
                    str(field)
                )
            )

            expressions.append(
                "%s %s"
                % (
                    expression,
                    normalizedDirection,
                )
            )

            params.extend(
                expressionParams
            )

        return (
            ", ".join(expressions),
            params,
        )

    def _fieldExpression(
            self,
            field: str,
    ) -> Tuple[str, List[Any]]:
        field = str(
            field
        )

        if field in self.ID_FIELDS:
            return (
                '"scipionItemId"',
                [],
            )

        if field == "creation":
            return (
                self.STREAMING_CREATION_EXPRESSION,
                [],
            )

        directColumn = self.DIRECT_FIELDS.get(
            field
        )

        if directColumn is not None:
            return (
                '"%s"' % directColumn,
                [],
            )

        column = self._columns.get(
            field
        )

        if column is None:
            valueType = self._resolveDynamicFieldValueType(
                field
            )

            if valueType is None:
                valueType = "text"

                self._dynamicFieldValueTypes[
                    field
                ] = valueType

        else:
            valueType = self._getColumnQueryValueType(
                column
            )

        return self._jsonFieldExpression(
            field=field,
            valueType=valueType,
        )

    @staticmethod
    def _getColumnQueryValueType(
            column: Dict[str, Any],
    ) -> str:
        className = str(
            column.get("className")
            or ""
        )

        if className == "Boolean":
            return "boolean"

        return str(
            column.get("valueType")
            or ""
        ).lower()

    @staticmethod
    def _jsonFieldExpression(
            *,
            field: str,
            valueType: str,
    ) -> Tuple[str, List[Any]]:
        expression = '"values" ->> %s'

        if valueType == "integer":
            expression = (
                'NULLIF("values" ->> %s, \'\')::BIGINT'
            )

        elif valueType == "float":
            expression = (
                'NULLIF("values" ->> %s, \'\')::DOUBLE PRECISION'
            )

        elif valueType == "boolean":
            expression = (
                'NULLIF("values" ->> %s, \'\')::BOOLEAN'
            )

        return (
            expression,
            [
                field,
            ],
        )

    def _resolveDynamicFieldValueType(
            self,
            field: str,
    ) -> Optional[str]:
        field = str(
            field
        )

        cachedValueType = self._dynamicFieldValueTypes.get(
            field
        )

        if cachedValueType is not None:
            return cachedValueType

        # Logical tables hold nested rows and NULL-parent rows (logical roots,
        # legacy data). Read both disjoint populations of the table scope;
        # the ("tableId", "scipionItemId") index narrows each branch.
        sourceSql = self._itemsTable
        sourceParams = (self._scopeId, field)
        sourceWhere = 'WHERE "{scopeColumn}" = %s AND "values" ? %s'.format(
            scopeColumn=self._scopeColumn,
        )
        if self._itemsTable == self.LOGICAL_ITEMS_TABLE:
            sourceSql = """(
                SELECT "values" FROM {itemsTable}
                 WHERE "{scopeColumn}" = %s AND "parentItemId" IS NOT NULL
                   AND "values" ? %s
                UNION ALL
                SELECT "values" FROM {itemsTable}
                 WHERE "{scopeColumn}" = %s AND "parentItemId" IS NULL
                   AND "values" ? %s
            ) AS dynamic_items""".format(
                itemsTable=self._itemsTable, scopeColumn=self._scopeColumn,
            )
            sourceParams = (self._scopeId, field, self._scopeId, field)
            sourceWhere = "WHERE TRUE"

        rows = self.db.fetchAll(
            """
            SELECT jsonb_typeof(
                       "values" -> %s
                   ) AS json_type,
                   BOOL_OR(
                       CASE
                           WHEN jsonb_typeof(
                               "values" -> %s
                           ) = 'number'
                           THEN (
                               "values" ->> %s
                           ) ~ '[.eE]'
                           ELSE FALSE
                       END
                   ) AS has_floating_number
              FROM {sourceSql}
             {sourceWhere}
               AND jsonb_typeof(
                       "values" -> %s
                   ) <> 'null'
             GROUP BY jsonb_typeof(
                          "values" -> %s
                      )
            """.format(
                sourceSql=sourceSql,
                sourceWhere=sourceWhere,
            ),
            (field, field, field) + sourceParams + (field, field),
        ) or []

        jsonTypes = {
            str(
                row.get("json_type")
                or ""
            ).lower()
            for row in rows
            if row.get("json_type") not in (
                None,
                "",
            )
        }

        if not jsonTypes:
            return None

        unsupportedTypes = (
                jsonTypes
                - {
                    "string",
                    "number",
                    "boolean",
                }
        )

        if unsupportedTypes:
            raise ValueError(
                "Scipion set item field is not scalar: %s. "
                "jsonTypes=%s"
                % (
                    field,
                    sorted(jsonTypes),
                )
            )

        if len(jsonTypes) != 1:
            raise ValueError(
                "Inconsistent Scipion set item field types: %s. "
                "jsonTypes=%s"
                % (
                    field,
                    sorted(jsonTypes),
                )
            )

        jsonType = next(
            iter(jsonTypes)
        )

        if jsonType == "string":
            valueType = "text"

        elif jsonType == "boolean":
            valueType = "boolean"

        elif any(
                bool(
                    row.get(
                        "has_floating_number"
                    )
                )
                for row in rows
        ):
            valueType = "float"

        else:
            valueType = "integer"

        self._dynamicFieldValueTypes[
            field
        ] = valueType

        return valueType

    def _normalizeFieldValue(
            self,
            field,
            value,
    ):
        field = str(
            field
        )

        if field in self.ID_FIELDS:
            return int(
                value
            )

        if field == "enabled":
            return self._toBoolean(
                value
            )

        if (
                field in self.DIRECT_FIELDS
                or field == "creation"
        ):
            return value

        column = self._columns.get(
            field
        )

        if column is not None:
            valueType = self._getColumnQueryValueType(
                column
            )

        else:
            valueType = self._dynamicFieldValueTypes.get(
                field
            )

        if valueType == "integer":
            return int(
                value
            )

        if valueType == "float":
            return float(
                value
            )

        if valueType == "boolean":
            return self._toBoolean(
                value
            )

        return (
            str(value)
            if value is not None
            else None
        )

    def _parseWhereValue(
            self,
            valueText,
    ):
        valueText = str(
            valueText
        ).strip()

        if (
                len(valueText) >= 2
                and valueText[0] == valueText[-1]
                and valueText[0] in (
                    "'",
                    '"',
                )
        ):
            return valueText[1:-1]

        lowerValue = valueText.lower()

        if lowerValue == "true":
            return True

        if lowerValue == "false":
            return False

        if lowerValue in (
                "none",
                "null",
        ):
            return None

        try:
            return int(
                valueText
            )
        except ValueError:
            pass

        try:
            return float(
                valueText
            )
        except ValueError:
            return valueText

    def _toBoolean(
            self,
            value,
    ):
        if isinstance(
                value,
                bool,
        ):
            return value

        if isinstance(
                value,
                (int, float),
        ):
            return bool(
                value
            )

        return str(
            value
        ).strip().lower() in (
            "1",
            "true",
            "yes",
            "on",
            "enabled",
        )
