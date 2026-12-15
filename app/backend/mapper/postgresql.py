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
# postgresql.py
import functools
import io
import json
import logging
import os
import threading
import time
from datetime import date, datetime
from itertools import repeat
from uuid import uuid4

import psycopg2
import psycopg2.extras
from contextlib import contextmanager
from typing import Optional, List, Dict, Any, Iterator, Tuple
from pyworkflow.mapper.mapper import Mapper  # Base class from Scipion

from app.backend.mapper.connection_options import KEEPALIVE_OPTIONS, RECONNECT_WAITS

logger = logging.getLogger(__name__)

POSTGRESQL_PROTOCOL_ID_START = 2
POSTGRESQL_RUNTIME_OBJECT_ID_START = 1_000_000
PROTOCOL_EXECUTION_USER_LOCK_NAMESPACE = 21335

PROTOCOL_STEP_EFFECTIVE_ELAPSED_SQL = """
    CASE
        WHEN LOWER(COALESCE(status, '')) = 'running' AND "initTime" IS NOT NULL
        THEN GREATEST(
            COALESCE("elapsedSeconds", 0.0),
            GREATEST(0.0, EXTRACT(EPOCH FROM (CURRENT_TIMESTAMP - "initTime"))::double precision)
        )

        WHEN LOWER(COALESCE(status, '')) IN ('finished', 'failed', 'aborted', 'interactive', 'done') AND "initTime" IS NOT NULL
        THEN GREATEST(
            COALESCE("elapsedSeconds", 0.0),
            GREATEST(0.0, EXTRACT(EPOCH FROM (COALESCE("endTime", "updatedAt") - "initTime"))::double precision)
        )

        ELSE COALESCE("elapsedSeconds", 0.0)
    END
"""


def _toCopyText(value: Any) -> str:
    """Encode one value for the COPY text format (callers pass plain values)."""
    if value is None:
        return "\\N"
    if value is True:
        return "t"
    if value is False:
        return "f"
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return (str(value).replace("\\", "\\\\").replace("\t", "\\t")
            .replace("\n", "\\n").replace("\r", "\\r"))


_COPY_TEXT_TYPES = frozenset((type(None), bool, int, str, datetime, date))


def canStageCopyRows(rows) -> bool:
    """Whether COPY text encodes every value exactly as a bound parameter."""
    for row in rows:
        for value in row:
            kind = type(value)
            if kind not in _COPY_TEXT_TYPES:
                return False
            if kind is str and "\x00" in value:
                return False
    return True


class ProtocolTagConflict(Exception):
    """The tag id is in use, or the project already has a tag with that title."""


def _toJsonParam(value: Any) -> Any:
    # toJsonParam
    if isinstance(value, (dict, list)):
        return psycopg2.extras.Json(value, dumps=json.dumps)
    return value


class _PostgresqlRowIterator:
    """Own an independent client cursor until exhaustion or explicit close."""

    def __init__(self, db, cursor, batchSize, stats, querySeconds, serverSide=False):
        self.db = db
        self.cursor = cursor
        self.batchSize = batchSize
        self.stats = stats
        self.querySeconds = querySeconds
        self.rows = iter(())
        self.serverSide = serverSide

    def __iter__(self):
        return self

    def __next__(self):
        if self.cursor is None:
            raise StopIteration
        try:
            return next(self.rows)
        except StopIteration:
            pass

        startedAt = time.perf_counter()
        if self.serverSide:
            self.stats["queryCount"] += 1
        try:
            batch = self.cursor.fetchmany(self.batchSize)
        except Exception:
            self.stats["failedQueryCount"] += 1
            try:
                if not self.db._isTransactionActive():
                    self.cursor.connection.rollback()
            finally:
                self.close()
            raise
        finally:
            elapsed = time.perf_counter() - startedAt
            self.querySeconds += elapsed
            self.stats["querySeconds"] += elapsed
            self.stats["maxQuerySeconds"] = max(
                self.stats["maxQuerySeconds"], self.querySeconds,
            )

        if not batch:
            self.close()
            raise StopIteration
        if type(batch[0]) is tuple:
            # Plain rows are paired with their column names in C, which is
            # cheaper than building each dictionary key by key.
            names = tuple(column[0] for column in self.cursor.description)
            batch = list(map(dict, map(zip, repeat(names), batch)))
        self.rows = iter(batch)
        return next(self.rows)

    def close(self):
        cursor, self.cursor = self.cursor, None
        self.rows = iter(())
        if cursor is not None:
            try:
                if not cursor.closed:
                    self.db._closeRowCursor(cursor)
            finally:
                with self.db._resourcesLock:
                    self.db._cursors = [
                        registered for registered in self.db._cursors
                        if registered is not cursor
                    ]

    def __del__(self):
        try:
            self.close()
        except Exception:
            # Explicit close and database shutdown report cleanup errors.
            pass


def _redoneOnLostConnection(method):
    """Run the call again on a new connection when the server dropped this one (it restarted, the network was cut),
    for about half a minute. Only when nothing is lost by doing so: outside a transaction, with no writes of this
    thread waiting for their commit, and when the drop came before the call's own commit (whether that commit took
    place is not known)."""

    @functools.wraps(method)
    def redone(self, *args, **kwargs):
        for wait in RECONNECT_WAITS + (None,):
            redoable = self._canRedoAfterLostConnection()
            self._threadLocal.committing = False
            try:
                return method(self, *args, **kwargs)
            except (psycopg2.OperationalError, psycopg2.InterfaceError) as error:
                if (wait is None or not redoable or getattr(self._threadLocal, "committing", False)
                        or not self._threadConnectionLost()):
                    raise
                said = (str(error).strip().splitlines() or [type(error).__name__])[0]
                logger.warning("Lost the connection to the database (%s): trying again in %s s", said, wait)
                time.sleep(wait)

    return redone


class PostgresqlDb:
    """Handle PostgreSQL connections and basic operations."""

    def __init__(
            self,
            dbName: str,
            user: str,
            password: str,
            host: str = "localhost",
            port: int = 5432,
    ):
        self._connectionParams = {
            "dbname": dbName,
            "user": user,
            "password": password,
            "host": host,
            "port": port,
            **KEEPALIVE_OPTIONS,
        }

        self._threadLocal = threading.local()
        self._resourcesLock = threading.RLock()
        self._connections = []
        self._cursors = []
        self._closed = False

        # Preserve the previous fail-fast behavior: creating the
        # mapper validates the main-thread connection immediately.
        _ = self.cursor

    @classmethod
    def fromEnvironment(cls) -> "PostgresqlDb":
        """The installation's database, as its .env (exported to the process) names it.

        The server is POSTGRES_HOST:POSTGRES_PORT (this machine by default): on a node of a multi-node
        installation it is the main node's, not the node's own.
        """
        return cls(
            dbName=os.environ["DATABASE_NAME"],
            user=os.environ["DATABASE_USER"],
            password=os.environ["DATABASE_PASS"],
            host=(os.environ.get("POSTGRES_HOST") or "").strip() or "localhost",
            port=int((os.environ.get("POSTGRES_PORT") or "").strip() or 5432),
        )

    @property
    def conn(self):
        return self._getThreadConnection()

    @property
    def isClosed(self) -> bool:
        with self._resourcesLock:
            return bool(self._closed)

    @property
    def cursor(self):
        with self._resourcesLock:
            if self._closed:
                raise psycopg2.InterfaceError(
                    "PostgreSQL database is closed."
                )

            connection = self._getThreadConnection()
            cursor = getattr(self._threadLocal, "cursor", None)

            if cursor is None or bool(getattr(cursor, "closed", False)):
                cursor = connection.cursor(
                    cursor_factory=psycopg2.extras.RealDictCursor
                )

                self._threadLocal.cursor = cursor
                self._cursors.append(cursor)

            return cursor

    def _getThreadConnection(self):
        with self._resourcesLock:
            if self._closed:
                raise psycopg2.InterfaceError(
                    "PostgreSQL database is closed."
                )

            connection = getattr(
                self._threadLocal,
                "connection",
                None,
            )

            if connection is not None and not bool(
                    getattr(connection, "closed", False)
            ):
                return connection

            connection = psycopg2.connect(
                **self._connectionParams
            )

            self._threadLocal.connection = connection
            self._threadLocal.cursor = None
            # Writes left uncommitted on a connection that was lost went with it
            self._threadLocal.pendingWrites = False
            self._connections.append(connection)

            return connection

    def closeCurrentThreadResources(self):
        with self._resourcesLock:
            if self._closed:
                return {
                    "cursorClosed": False,
                    "connectionClosed": False,
                }

            cursor = getattr(self._threadLocal, "cursor", None)
            connection = getattr(self._threadLocal, "connection", None)
            cursors = [registered for registered in self._cursors
                       if registered is cursor or (
                           connection is not None
                           and registered.connection is connection
                       )]

            self._threadLocal.cursor = None
            self._threadLocal.connection = None
            self._threadLocal.transactionDepth = 0

        firstError = None
        cursorClosed = False
        connectionClosed = False

        closedCursors = []
        for cursor in cursors:
            try:
                if not bool(getattr(cursor, "closed", False)):
                    self._closeRowCursor(cursor)

                cursorClosed = True
                closedCursors.append(cursor)

            except Exception as error:
                if firstError is None:
                    firstError = error

        if connection is not None:
            try:
                if not bool(getattr(connection, "closed", False)):
                    connection.close()

                connectionClosed = True

            except Exception as error:
                if firstError is None:
                    firstError = error

        with self._resourcesLock:
            if cursorClosed:
                self._cursors = [
                    registeredCursor
                    for registeredCursor in self._cursors
                    if registeredCursor not in closedCursors
                ]

            if connectionClosed:
                self._connections = [
                    registeredConnection
                    for registeredConnection in self._connections
                    if registeredConnection is not connection
                ]

        if firstError is not None:
            raise firstError

        return {
            "cursorClosed": cursorClosed,
            "connectionClosed": connectionClosed,
        }

    def _isTransactionActive(self) -> bool:
        return int(
            getattr(
                self._threadLocal,
                "transactionDepth",
                0,
            )
            or 0
        ) > 0

    def _getQueryStatsState(self):
        stats = getattr(
            self._threadLocal,
            "queryStats",
            None,
        )

        if stats is None:
            stats = {
                "queryCount": 0,
                "failedQueryCount": 0,
                "querySeconds": 0.0,
                "maxQuerySeconds": 0.0,
                "batchQueryCount": 0,
                "batchRowsCount": 0,
            }

            self._threadLocal.queryStats = stats

        return stats

    def _recordQueryMeasurement(self, startedAt, succeeded, batchRowsCount=0):
        elapsedSeconds = max(
            0.0,
            time.perf_counter() - startedAt,
        )

        stats = self._getQueryStatsState()

        stats["queryCount"] += 1
        stats["querySeconds"] += elapsedSeconds
        stats["maxQuerySeconds"] = max(
            stats["maxQuerySeconds"],
            elapsedSeconds,
        )

        batchRowsCount = max(
            0,
            int(batchRowsCount or 0),
        )

        if batchRowsCount:
            stats["batchQueryCount"] += 1
            stats["batchRowsCount"] += batchRowsCount

        if not succeeded:
            stats["failedQueryCount"] += 1

    def getQueryStats(self):
        return dict(
            self._getQueryStatsState()
        )

    def resetQueryStats(self):
        self._threadLocal.queryStats = {
            "queryCount": 0,
            "failedQueryCount": 0,
            "querySeconds": 0.0,
            "maxQuerySeconds": 0.0,
            "batchQueryCount": 0,
            "batchRowsCount": 0,
        }

        return self.getQueryStats()

    @_redoneOnLostConnection
    def execute(
            self,
            query: str,
            params: Optional[tuple] = None,
            commit: bool = True,
    ) -> Any:
        """Execute a SQL command."""
        cursor = self.cursor
        connection = self.conn
        transactionActive = self._isTransactionActive()

        startedAt = time.perf_counter()
        succeeded = False

        try:
            cursor.execute(query, params)

            self._commitOrKeepPending(connection, commit and not transactionActive)

            succeeded = True

            return cursor

        except Exception:
            self._rollbackAfterError(connection, transactionActive)

            raise

        finally:
            self._recordQueryMeasurement(
                startedAt,
                succeeded,
            )

    @_redoneOnLostConnection
    def executeValues(
            self,
            query: str,
            values,
            template: Optional[str] = None,
            commit: bool = True,
    ):
        rows = list(
            values or []
        )

        if not rows:
            return self.cursor

        cursor = self.cursor
        connection = self.conn
        transactionActive = self._isTransactionActive()

        startedAt = time.perf_counter()
        succeeded = False

        try:
            psycopg2.extras.execute_values(
                cursor,
                query,
                rows,
                template=template,
                page_size=len(rows),
            )

            self._commitOrKeepPending(connection, commit and not transactionActive)

            succeeded = True

            return cursor

        except Exception:
            self._rollbackAfterError(connection, transactionActive)

            raise

        finally:
            self._recordQueryMeasurement(
                startedAt,
                succeeded,
                batchRowsCount=len(rows),
            )

    @_redoneOnLostConnection
    def executeFromStagedRows(
            self,
            query: str,
            rows,
            stageTable: str,
            stageColumns: str,
            commit: bool = True,
    ):
        """Bulk-load rows into a session temporary table, then run query.

        The query reads ``stageTable``; it holds only this call's rows and
        the same transaction rules as executeValues() apply. The table is
        emptied before use rather than on commit, which would cost a
        truncation at every later commit of the session.
        """
        rows = list(rows or [])
        if not rows:
            return self.cursor

        cursor = self.cursor
        connection = self.conn
        transactionActive = self._isTransactionActive()

        startedAt = time.perf_counter()
        succeeded = False

        try:
            cursor.execute(
                "CREATE TEMP TABLE IF NOT EXISTS %s (%s)"
                % (stageTable, stageColumns)
            )
            cursor.execute("TRUNCATE %s" % stageTable)
            text = io.StringIO()
            text.write("".join(
                "\t".join(map(_toCopyText, row)) + "\n" for row in rows
            ))
            text.seek(0)
            cursor.copy_expert("COPY %s FROM STDIN" % stageTable, text)
            cursor.execute(query)

            self._commitOrKeepPending(connection, commit and not transactionActive)

            succeeded = True

            return cursor

        except Exception:
            self._rollbackAfterError(connection, transactionActive)

            raise

        finally:
            self._recordQueryMeasurement(
                startedAt,
                succeeded,
                batchRowsCount=len(rows),
            )

    @_redoneOnLostConnection
    def executeReturningOne(
            self,
            query: str,
            params: Optional[tuple] = None,
    ) -> Optional[Dict]:
        """
        Execute a write statement with RETURNING.

        Outside an explicit transaction the statement is committed
        immediately. Inside one, commit ownership belongs to the
        outer transaction boundary.
        """
        cursor = self.cursor
        connection = self.conn
        transactionActive = self._isTransactionActive()

        startedAt = time.perf_counter()
        succeeded = False

        try:
            cursor.execute(query, params)
            row = cursor.fetchone()

            self._commitOrKeepPending(connection, not transactionActive)

            succeeded = True

            return row

        except Exception:
            self._rollbackAfterError(connection, transactionActive)

            raise

        finally:
            self._recordQueryMeasurement(
                startedAt,
                succeeded,
            )

    @contextmanager
    def transaction(self) -> Iterator["PostgresqlDb"]:
        connection = self.conn

        transactionDepth = int(
            getattr(
                self._threadLocal,
                "transactionDepth",
                0,
            )
            or 0
        )

        outermostTransaction = transactionDepth == 0

        self._threadLocal.transactionDepth = transactionDepth + 1

        try:
            yield self

            if outermostTransaction:
                self._commit(connection)

        except Exception:
            if outermostTransaction:
                self._rollbackAfterError(connection, False)

            raise

        finally:
            self._threadLocal.transactionDepth = transactionDepth

    def rollback(self) -> None:
        """
        Roll back the active transaction owned by the current thread.
        """
        self.conn.rollback()
        self._threadLocal.pendingWrites = False

    def commit(self) -> None:
        """Commit what this thread wrote outside a transaction."""
        self._commit(self.conn)

    def _commit(self, connection) -> None:
        # A commit cut short may or may not have taken place: the call is then never run again
        self._threadLocal.committing = True
        connection.commit()
        self._threadLocal.committing = False
        self._threadLocal.pendingWrites = False

    def _commitOrKeepPending(self, connection, commitNow: bool) -> None:
        if commitNow:
            self._commit(connection)
        else:
            self._threadLocal.pendingWrites = True

    def _rollbackAfterError(self, connection, transactionActive: bool) -> None:
        if transactionActive:
            return
        if not bool(getattr(connection, "closed", False)):
            connection.rollback()
        self._threadLocal.pendingWrites = False

    def _canRedoAfterLostConnection(self) -> bool:
        return (not self._closed and not self._isTransactionActive()
                and not getattr(self._threadLocal, "pendingWrites", False))

    def _threadConnectionLost(self) -> bool:
        connection = getattr(self._threadLocal, "connection", None)
        return connection is not None and bool(getattr(connection, "closed", False))

    @_redoneOnLostConnection
    def fetchOne(
            self,
            query: str,
            params: Optional[tuple] = None,
    ) -> Optional[Dict]:
        """Fetch a single row."""
        cursor = self.cursor
        connection = self.conn
        transactionActive = self._isTransactionActive()

        startedAt = time.perf_counter()
        succeeded = False

        try:
            cursor.execute(query, params)

            row = cursor.fetchone()

            succeeded = True

            return row

        except Exception:
            self._rollbackAfterError(connection, transactionActive)

            raise

        finally:
            self._recordQueryMeasurement(
                startedAt,
                succeeded,
            )

    @_redoneOnLostConnection
    def fetchAll(
            self,
            query: str,
            params: Optional[tuple] = None,
    ) -> List[Dict]:
        """Fetch all rows."""
        cursor = self.cursor
        connection = self.conn
        transactionActive = self._isTransactionActive()

        startedAt = time.perf_counter()
        succeeded = False

        try:
            cursor.execute(query, params)

            rows = cursor.fetchall()

            succeeded = True

            return rows

        except Exception:
            self._rollbackAfterError(connection, transactionActive)

            raise

        finally:
            self._recordQueryMeasurement(
                startedAt,
                succeeded,
            )

    @_redoneOnLostConnection
    def iterRows(self, query: str, params: Optional[tuple] = None,
                 batchSize: int = 256, serverSide: bool = False) -> Iterator[Dict]:
        """Execute now and decode rows in bounded batches on a private cursor.

        An unnamed client cursor preserves the query's snapshot across other
        reads, writes and commits on this connection. libpq still buffers the
        raw SQL result; Python row dictionaries and native objects are lazy.
        """
        batchSize = int(batchSize)
        if batchSize < 1:
            raise ValueError("PostgreSQL row batch size must be positive.")
        with self._resourcesLock:
            connection = self.conn
            options = {}
            if serverSide:
                options.update(name="scipion_rows_" + uuid4().hex, withhold=True)
            cursor = connection.cursor(**options)
            self._cursors.append(cursor)

        startedAt = time.perf_counter()
        succeeded = False
        try:
            cursor.execute(query, params)
            succeeded = True
        except Exception:
            try:
                self._rollbackAfterError(connection, self._isTransactionActive())
            finally:
                self._closeRowCursor(cursor)
                with self._resourcesLock:
                    self._cursors = [registered for registered in self._cursors
                                     if registered is not cursor]
            raise
        finally:
            self._recordQueryMeasurement(startedAt, succeeded)

        return _PostgresqlRowIterator(
            self, cursor, batchSize, self._getQueryStatsState(),
            time.perf_counter() - startedAt, serverSide=serverSide,
        )

    def iterSetRows(self, query: str, params: Optional[tuple] = None) -> Iterator[Dict]:
        """Bound client memory and preserve the declared result across commits.

        WITH HOLD moves remaining rows into a server-side spool at commit;
        source-row snapshots never depend on subsequent metadata writes.
        """
        return self.iterRows(query, params, batchSize=1000, serverSide=True)

    @staticmethod
    def _closeRowCursor(cursor):
        try:
            cursor.close()
        except psycopg2.errors.InvalidCursorName:
            # Rollback discards a newly declared server cursor. psycopg2's
            # CLOSE on an idle connection reports that without aborting a
            # transaction; retain the original read/rollback exception.
            if cursor.connection.get_transaction_status() != psycopg2.extensions.TRANSACTION_STATUS_IDLE:
                raise

    def close(self):
        with self._resourcesLock:
            if self._closed:
                return

            self._closed = True

            cursors = list(self._cursors)
            connections = list(self._connections)

            self._cursors.clear()
            self._connections.clear()
            self._threadLocal = threading.local()

        firstError = None

        for cursor in cursors:
            try:
                if not bool(getattr(cursor, "closed", False)):
                    self._closeRowCursor(cursor)

            except Exception as error:
                if firstError is None:
                    firstError = error

        for connection in connections:
            try:
                if not bool(getattr(connection, "closed", False)):
                    connection.close()

            except Exception as error:
                if firstError is None:
                    firstError = error

        if firstError is not None:
            raise firstError


# What the project graph shows of each protocol: identity, class, status,
# label and relations. It changes when protocols are added, deleted, renamed,
# relaunched or rewired from another tab or by another user; it does not change
# while protocols only run (their progress is refreshed on its own).
PROJECT_REVISION_SQL = """
    SELECT COUNT(*) AS protocols,
           md5(COALESCE(string_agg(
               "protocolId" || '|' || "protocolClassName" || '|' || COALESCE(status, '') || '|'
               || COALESCE(params->>'runName', '') || '|' || array_to_string("parentIds", ',')
               || '|' || array_to_string("childIds", ','),
               ';' ORDER BY "protocolId"), '')) AS revision
      FROM protocols
     WHERE "projectId" = %s
"""


# What a user may do in a project: the most of being its owner (manage), its shares with the user or
# their groups (view, work or manage), and their roles (projects.manageAll or the system role: manage;
# projects.viewAll: view). Projects the user cannot reach are left out.
PROJECT_ACCESS_SQL = """
    WITH held AS (
        SELECT "roleId" FROM user_access_roles WHERE "userId" = %%(userId)s
        UNION
        SELECT gr."roleId"
          FROM user_group_members m
          JOIN user_group_roles gr ON gr."groupId" = m."groupId"
         WHERE m."userId" = %%(userId)s
    ),
    byRole AS (
        SELECT CASE
                   WHEN EXISTS (SELECT 1 FROM held JOIN access_roles r ON r.id = held."roleId"
                                 WHERE r."isSystem")
                     OR EXISTS (SELECT 1 FROM held JOIN access_role_permissions rp ON rp."roleId" = held."roleId"
                                 WHERE rp.permission = 'projects.manageAll') THEN 3
                   WHEN EXISTS (SELECT 1 FROM held JOIN access_role_permissions rp ON rp."roleId" = held."roleId"
                                 WHERE rp.permission = 'projects.viewAll') THEN 1
                   ELSE 0
               END AS rank
    ),
    -- The groups the user is a PI of, with what their PIs may do in their members' projects
    supervising AS (
        SELECT m."groupId",
               CASE g."piAccess" WHEN 'manage' THEN 3 WHEN 'work' THEN 2 WHEN 'view' THEN 1 ELSE 0 END AS rank
          FROM user_group_members m
          JOIN user_groups g ON g.id = m."groupId"
         WHERE m."userId" = %%(userId)s AND m."groupRole" = 'pi' AND g."piAccess" <> 'none'
    ),
    sourced AS (
        SELECT p.*,
               (p."ownerId" = %%(userId)s) AS "isOwner",
               COALESCE(shared.rank, 0) AS "shareRank",
               COALESCE(supervised.rank, 0) AS "piRank",
               (SELECT rank FROM byRole) AS "roleRank"
          FROM projects p
          LEFT JOIN LATERAL (
              SELECT MAX(CASE s.permission WHEN 'manage' THEN 3 WHEN 'work' THEN 2 ELSE 1 END) AS rank
                FROM project_shares s
               WHERE s."projectId" = p.id
                 AND (s."userId" = %%(userId)s
                      OR s."groupId" IN (SELECT "groupId" FROM user_group_members WHERE "userId" = %%(userId)s))
          ) shared ON TRUE
          LEFT JOIN LATERAL (
              SELECT MAX(sv.rank) AS rank
                FROM supervising sv
                JOIN user_group_members owner ON owner."groupId" = sv."groupId" AND owner."userId" = p."ownerId"
          ) supervised ON TRUE
         WHERE p.status IS DISTINCT FROM 'deleting'
           %(projectFilter)s
    ),
    ranked AS (
        SELECT p.*,
               p."shareRank" > 0 AS "isShared",
               GREATEST(CASE WHEN p."isOwner" THEN 3 ELSE 0 END, p."shareRank", p."piRank", p."roleRank") AS rank
          FROM sourced p
    )
    SELECT p.*,
           -- Where the access comes from: owner, share, group (the user is a PI of the owner's group) or role
           CASE WHEN p."isOwner" THEN 'owner'
                WHEN p."shareRank" = p.rank THEN 'share'
                WHEN p."piRank" = p.rank THEN 'group'
                ELSE 'role' END AS "accessVia",
           (ARRAY['view', 'work', 'manage'])[p.rank] AS access,
           CASE WHEN p."isOwner" THEN 'owner' ELSE (ARRAY['view', 'work', 'manage'])[p.rank] END AS permission
      FROM ranked p
     WHERE p.rank > 0
     %(orderBy)s
"""


class PostgresqlFlatMapper(Mapper):
    """Flat mapper to handle Users, Projects and Protocols in PostgreSQL."""

    def __init__(self, db: PostgresqlDb):
        super().__init__()
        self.db = db
        # self.initTables()

    def initTables(self):
        """Create tables if they do not exist (protocols kept as legacy schema)."""

        # CreateUsersTableFirst because projects and project_shares reference users(id)
        self.db.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                id SERIAL PRIMARY KEY,
                email TEXT UNIQUE NOT NULL,
                "hashedPassword" TEXT NOT NULL,
                "isActive" BOOLEAN NOT NULL DEFAULT TRUE,
                role TEXT NOT NULL DEFAULT 'user',

                "firstName" TEXT,
                "lastName" TEXT,
                institution TEXT,
                phone TEXT,
                position TEXT,
                country TEXT,
                city TEXT,
                "postalCode" TEXT,

                "isVerified" BOOLEAN NOT NULL DEFAULT FALSE,
                "verificationCode" TEXT,

                "createdAt" TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                "updatedAt" TIMESTAMPTZ
            );
            """
        )

        # CreateProjectsTable with mandatory ownerId
        self.db.execute(
            """
            CREATE TABLE IF NOT EXISTS projects (
                id SERIAL PRIMARY KEY,
                "ownerId" INTEGER NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
                name TEXT NOT NULL,
                description TEXT,
                status TEXT DEFAULT 'active',
                createdAt TIMESTAMP DEFAULT NOW(),
                updatedAt TIMESTAMP
            );
            """
        )

        self.db.execute(
            """
            CREATE TABLE IF NOT EXISTS project_object_id_counters (
                "projectId" INTEGER PRIMARY KEY
                    REFERENCES projects(id)
                    ON DELETE CASCADE,

                "nextObjectId" INTEGER NOT NULL
                    DEFAULT 1000000,

                "nextProtocolId" INTEGER NOT NULL
                    DEFAULT 2,

                "createdAt" TIMESTAMPTZ NOT NULL
                    DEFAULT NOW(),

                "updatedAt" TIMESTAMPTZ NOT NULL
                    DEFAULT NOW()
            );

            ALTER TABLE project_object_id_counters
                ADD COLUMN IF NOT EXISTS "nextProtocolId"
                INTEGER NOT NULL DEFAULT 2;

            ALTER TABLE project_object_id_counters
                ALTER COLUMN "nextObjectId"
                SET DEFAULT 1000000;
            """
        )

        # CreateProtocolsTableLegacy
        self.db.execute(
            """
            CREATE TABLE IF NOT EXISTS protocols (
                id SERIAL PRIMARY KEY,
                "projectId" INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                "protocolId" TEXT NOT NULL,
                "protocolClassName" TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                params JSONB,
                "parentIds" INTEGER[] NOT NULL DEFAULT ARRAY[]::INTEGER[],
                "childIds" INTEGER[] NOT NULL DEFAULT ARRAY[]::INTEGER[],
                "relationsSynchronized" BOOLEAN NOT NULL DEFAULT FALSE,
                "createdAt" TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                "updatedAt" TIMESTAMPTZ
            );

            CREATE UNIQUE INDEX IF NOT EXISTS protocols_project_protocol_ux
              ON protocols("projectId", "protocolId");

            CREATE UNIQUE INDEX IF NOT EXISTS protocols_project_dbid_ux
              ON protocols("projectId", id);
              
            ALTER TABLE protocols
                ADD COLUMN IF NOT EXISTS "relationsSynchronized"
                BOOLEAN NOT NULL DEFAULT FALSE;
            """
        )

        # CreateProtocolDependenciesTable
        self.db.execute(
            """
            CREATE TABLE IF NOT EXISTS protocol_dependencies (
                "projectId" INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                "parentProtocolDbId" INTEGER NOT NULL,
                "childProtocolDbId" INTEGER NOT NULL,
                "createdAt" TIMESTAMPTZ NOT NULL DEFAULT NOW(),

                PRIMARY KEY ("projectId", "parentProtocolDbId", "childProtocolDbId"),

                FOREIGN KEY ("projectId", "parentProtocolDbId")
                  REFERENCES protocols("projectId", id)
                  ON DELETE CASCADE,

                FOREIGN KEY ("projectId", "childProtocolDbId")
                  REFERENCES protocols("projectId", id)
                  ON DELETE CASCADE,

                CHECK ("parentProtocolDbId" <> "childProtocolDbId")
            );

            CREATE INDEX IF NOT EXISTS protocol_dependencies_by_parent
              ON protocol_dependencies("projectId", "parentProtocolDbId");

            CREATE INDEX IF NOT EXISTS protocol_dependencies_by_child
              ON protocol_dependencies("projectId", "childProtocolDbId");
            """
        )

        self.db.execute(
            """
            CREATE TABLE IF NOT EXISTS protocol_input_refs (
                "projectId" INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                "protocolDbId" INTEGER NOT NULL,
                "protocolId" TEXT NOT NULL,
                "inputName" TEXT NOT NULL,
                "itemIndex" INTEGER NOT NULL DEFAULT 0,
                "parentProtocolDbId" INTEGER,
                "parentProtocolId" TEXT,
                "parentOutputName" TEXT,
                "objectClassName" TEXT,
                "objectId" TEXT,
                "createdAt" TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                "updatedAt" TIMESTAMPTZ NOT NULL DEFAULT NOW(),

                PRIMARY KEY ("projectId", "protocolDbId", "inputName", "itemIndex"),

                FOREIGN KEY ("projectId", "protocolDbId")
                  REFERENCES protocols("projectId", id)
                  ON DELETE CASCADE,

                FOREIGN KEY ("projectId", "parentProtocolDbId")
                  REFERENCES protocols("projectId", id)
                  ON DELETE CASCADE
            );

            CREATE INDEX IF NOT EXISTS idx_protocol_input_refs_protocol
              ON protocol_input_refs("projectId", "protocolDbId");

            CREATE INDEX IF NOT EXISTS idx_protocol_input_refs_parent
              ON protocol_input_refs("projectId", "parentProtocolDbId", "parentOutputName");

            CREATE INDEX IF NOT EXISTS idx_protocol_input_refs_parent_protocol_id
              ON protocol_input_refs("projectId", "parentProtocolId", "parentOutputName");
            """
        )

        self.db.execute("""
            CREATE TABLE IF NOT EXISTS protocol_steps (
                id SERIAL PRIMARY KEY,
                "projectId" INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                "protocolDbId" INTEGER NOT NULL REFERENCES protocols(id) ON DELETE CASCADE,
                "protocolId" TEXT NOT NULL,
                "stepIndex" INTEGER NOT NULL,
                name TEXT NOT NULL,
                status TEXT NOT NULL,
                prerequisites JSONB NOT NULL DEFAULT '[]'::jsonb,
                args JSONB,
                "initTime" TIMESTAMPTZ,
                "endTime" TIMESTAMPTZ,
                "elapsedSeconds" DOUBLE PRECISION,
                error TEXT,
                interactive BOOLEAN NOT NULL DEFAULT FALSE,
                "needsGpu" BOOLEAN NOT NULL DEFAULT TRUE,
                event TEXT,
                "createdAt" TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                "updatedAt" TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                UNIQUE ("projectId", "protocolDbId", "stepIndex")
            );

            CREATE INDEX IF NOT EXISTS protocol_steps_by_protocol
              ON protocol_steps("projectId", "protocolDbId", "stepIndex");
        """)

        # CreateProjectSharesTable (requires users and projects)
        self.db.execute(
            """
            CREATE TABLE IF NOT EXISTS project_shares (
                id SERIAL PRIMARY KEY,
                "projectId" INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                "userId" INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                "permission" TEXT NOT NULL DEFAULT 'full',
                "createdAt" TIMESTAMP DEFAULT NOW(),
                "updatedAt" TIMESTAMP,
                UNIQUE ("projectId", "userId")
            );
            """
        )

        # Create ProjectTags (the same schema as the alembic migrations)
        self.db.execute("""
            CREATE TABLE IF NOT EXISTS protocol_tags (
                id TEXT PRIMARY KEY,
                "projectId" INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                title TEXT NOT NULL,
                description TEXT,
                color TEXT,
                "createdAt" TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                "updatedAt" TIMESTAMPTZ
            );

            CREATE INDEX IF NOT EXISTS idx_protocol_tags_projectid
              ON protocol_tags ("projectId");

            CREATE UNIQUE INDEX IF NOT EXISTS ux_protocol_tags_project_lower_title
              ON protocol_tags ("projectId", lower(title));
            """)

        self.db.execute("""
            CREATE TABLE IF NOT EXISTS protocol_tag_assignments (
                "protocolDbId" INTEGER NOT NULL REFERENCES protocols(id) ON DELETE CASCADE,
                "tagId" TEXT NOT NULL REFERENCES protocol_tags(id) ON DELETE CASCADE,
                "createdAt" TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                CONSTRAINT pk_protocol_tag_assignments PRIMARY KEY ("protocolDbId", "tagId")
            );

            CREATE INDEX IF NOT EXISTS "idx_protocol_tag_assignments_tagId"
              ON protocol_tag_assignments ("tagId");

            CREATE INDEX IF NOT EXISTS "idx_protocol_tag_assignments_protocolDbId"
              ON protocol_tag_assignments ("protocolDbId");
            """)
        # CreateUserSettingsTable
        self.db.execute(
            """
            CREATE TABLE IF NOT EXISTS user_settings (
                "userId" INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
                settings JSONB NOT NULL DEFAULT '{}'::jsonb,
                "updatedAt" TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            """
        )

        # CreateInstanceSettingsTable (singleton row id=1)
        self.db.execute(
            """
            CREATE TABLE IF NOT EXISTS instance_settings (
                id SMALLINT PRIMARY KEY,
                settings JSONB NOT NULL DEFAULT '{}'::jsonb,
                "updatedAt" TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                CONSTRAINT instance_settings_singleton CHECK (id = 1)
            );
            """
        )

        # EnsureSingletonRow
        self.db.execute(
            """
            INSERT INTO instance_settings (id, settings)
            VALUES (1, '{}'::jsonb)
            ON CONFLICT (id) DO NOTHING;
            """
        )

        # JsonbIndexes (optional but recommended)
        self.db.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_user_settings_settings_gin
              ON user_settings USING GIN (settings);
            """
        )
        self.db.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_instance_settings_settings_gin
              ON instance_settings USING GIN (settings);
            """
        )

    # -----------------------------
    # Tags Methods
    # -----------------------------

    TAG_COLUMNS = 'id, "projectId", title, description, color, "createdAt", "updatedAt"'

    def listProtocolTags(self, projectId: int) -> List[Dict[str, Any]]:
        # listProtocolTags
        return self.db.fetchAll(
            "SELECT " + self.TAG_COLUMNS + """
              FROM protocol_tags
             WHERE "projectId" = %s
             ORDER BY lower(title) ASC
            """,
            (projectId,),
        )

    def getProtocolTag(self, projectId: int, tagId: str) -> Optional[Dict[str, Any]]:
        return self.db.fetchOne(
            "SELECT " + self.TAG_COLUMNS + ' FROM protocol_tags WHERE id = %s AND "projectId" = %s',
            (str(tagId), projectId),
        )

    def insertProtocolTag(self, projectId: int, tag: Dict[str, Any]) -> Dict[str, Any]:
        """Create a tag; TagConflict when its id is taken (in any project) or its title is in use here."""
        # insertProtocolTag
        tagId = str((tag or {}).get("id") or "").strip()
        title = str((tag or {}).get("title") or "").strip()
        if not tagId or not title:
            raise ValueError("A tag needs an id and a title")
        row = self.db.execute(
            """
            INSERT INTO protocol_tags (id, "projectId", title, description, color)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT DO NOTHING
            RETURNING """ + self.TAG_COLUMNS,
            (tagId, projectId, title, tag.get("description"), tag.get("color")),
        ).fetchone()
        if row is None:
            raise ProtocolTagConflict(tagId)
        return row

    def updateProtocolTag(self, projectId: int, tagId: str, fields: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Change the given fields of a tag of the project; None when it is not there."""
        # updateProtocolTag
        allowed = [name for name in ("title", "description", "color") if name in (fields or {})]
        if not allowed:
            return self.getProtocolTag(projectId, tagId)
        assignments = ", ".join("%s = %%s" % name for name in allowed)
        try:
            cur = self.db.execute(
                "UPDATE protocol_tags SET " + assignments + ', "updatedAt" = NOW()'
                ' WHERE id = %s AND "projectId" = %s RETURNING ' + self.TAG_COLUMNS,
                tuple(fields[name] for name in allowed) + (str(tagId), projectId),
            )
        except psycopg2.errors.UniqueViolation as error:
            raise ProtocolTagConflict(tagId) from error
        return cur.fetchone()

    def deleteProtocolTag(self, projectId: int, tagId: str) -> bool:
        # deleteProtocolTag
        cur = self.db.execute(
            """
            DELETE FROM protocol_tags
             WHERE id = %s
               AND "projectId" = %s
            """,
            (str(tagId), projectId),
        )
        return cur.rowcount > 0

    def getProtocolTagIds(self, projectId: int, protocolDbId: int) -> List[str]:
        # getProtocolTagIds
        rows = self.db.fetchAll(
            """
            SELECT pta."tagId"
              FROM protocol_tag_assignments pta
              JOIN protocols p ON p.id = pta."protocolDbId"
              JOIN protocol_tags pt ON pt.id = pta."tagId" AND pt."projectId" = p."projectId"
             WHERE p."projectId" = %s
               AND pta."protocolDbId" = %s
             ORDER BY pta."tagId" ASC
            """,
            (projectId, protocolDbId),
        )
        return [r["tagId"] for r in rows if r.get("tagId")]

    def setProtocolTagIdsByProtocolDbId(self, projectId: int, protocolDbId: int, tagIds: List[str]) -> dict:
        """Replace the tags of a protocol, in one transaction.

        Only tags of the same project are kept (one deleted meanwhile, or of
        another project, is left out), and the protocol row is locked so
        concurrent changes of the same protocol apply one after the other.
        """
        # setProtocolTagIdsByProtocolDbId
        requested = sorted({str(t).strip() for t in (tagIds or []) if str(t).strip()})

        with self.db.transaction():
            row = self.db.fetchOne(
                """
                SELECT id, "protocolId"
                  FROM protocols
                 WHERE id = %s
                   AND "projectId" = %s
                   FOR UPDATE
                """,
                (int(protocolDbId), projectId),
            )
            if not row:
                raise LookupError("Protocol not found in project")

            clean: List[str] = []
            if requested:
                clean = sorted(
                    r["id"] for r in (self.db.fetchAll(
                        'SELECT id FROM protocol_tags WHERE "projectId" = %s AND id = ANY(%s)',
                        (projectId, requested),
                    ) or [])
                )

            self.db.execute(
                'DELETE FROM protocol_tag_assignments WHERE "protocolDbId" = %s',
                (int(protocolDbId),),
            )

            if clean:
                self.db.execute(
                    """
                    INSERT INTO protocol_tag_assignments ("protocolDbId", "tagId")
                    SELECT %s, x
                      FROM unnest(%s::text[]) AS x
                    ON CONFLICT ("protocolDbId", "tagId") DO NOTHING
                    """,
                    (int(protocolDbId), clean),
                )

        return {
            "protocolId": str(row["protocolId"]),
            "tagIds": clean,
            "ignoredTagIds": [t for t in requested if t not in clean],
        }

    def copyProtocolTagAssignments(self, projectId: int, sourceProtocolDbId: int, targetProtocolDbId: int) -> int:
        """Give a protocol the tags of another protocol of the same project (a duplicate)."""
        cur = self.db.execute(
            """
            INSERT INTO protocol_tag_assignments ("protocolDbId", "tagId")
            SELECT %s, pta."tagId"
              FROM protocol_tag_assignments pta
              JOIN protocol_tags pt ON pt.id = pta."tagId" AND pt."projectId" = %s
             WHERE pta."protocolDbId" = %s
            ON CONFLICT ("protocolDbId", "tagId") DO NOTHING
            """,
            (int(targetProtocolDbId), projectId, int(sourceProtocolDbId)),
        )
        return cur.rowcount

    def getProtocolTagsByProtocolId(self, projectId: int, protocolIds: List[str]) -> Dict[str, List[Dict[str, Any]]]:
        """The tags (title, description, colour) of some protocols of a project, by protocol id."""
        rows = self.db.fetchAll(
            """
            SELECT p."protocolId", pt.id, pt.title, pt.description, pt.color
              FROM protocols p
              JOIN protocol_tag_assignments pta ON pta."protocolDbId" = p.id
              JOIN protocol_tags pt ON pt.id = pta."tagId" AND pt."projectId" = p."projectId"
             WHERE p."projectId" = %s
               AND p."protocolId" = ANY(%s)
             ORDER BY p."protocolId", lower(pt.title)
            """,
            (projectId, [str(p) for p in protocolIds or []]),
        ) or []
        result: Dict[str, List[Dict[str, Any]]] = {}
        for r in rows:
            result.setdefault(str(r["protocolId"]), []).append(
                {"id": r["id"], "title": r["title"], "description": r.get("description"), "color": r.get("color")}
            )
        return result

    def ensureProtocolTag(self, projectId: int, title: str, description=None, color=None) -> str:
        """The id of the project's tag with this title (any case), created when there is none."""
        title = str(title or "").strip()
        if not title:
            raise ValueError("A tag needs a title")
        for _attempt in range(2):
            row = self.db.fetchOne(
                'SELECT id FROM protocol_tags WHERE "projectId" = %s AND lower(title) = lower(%s)',
                (projectId, title),
            )
            if row:
                return str(row["id"])
            created = self.db.execute(
                """
                INSERT INTO protocol_tags (id, "projectId", title, description, color)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT DO NOTHING
                RETURNING id
                """,
                (str(uuid4()), projectId, title, description, color),
            ).fetchone()
            if created:
                return str(created["id"])
        raise ProtocolTagConflict(title)

    def addProtocolTagAssignments(self, projectId: int, protocolDbId: int, tagIds: List[str]) -> int:
        """Add tags of the project to a protocol, keeping the ones it has."""
        clean = sorted({str(t).strip() for t in (tagIds or []) if str(t).strip()})
        if not clean:
            return 0
        cur = self.db.execute(
            """
            INSERT INTO protocol_tag_assignments ("protocolDbId", "tagId")
            SELECT p.id, pt.id
              FROM protocols p
              JOIN protocol_tags pt ON pt."projectId" = p."projectId" AND pt.id = ANY(%s)
             WHERE p.id = %s AND p."projectId" = %s
            ON CONFLICT ("protocolDbId", "tagId") DO NOTHING
            """,
            (clean, int(protocolDbId), projectId),
        )
        return cur.rowcount

    def getProjectProtocolTagIdsByProtocolId(self, projectId: int, includeEmpty: bool = False) -> Dict[str, List[str]]:
        """The tag ids of every protocol of a project (only tags of that project)."""
        # getProjectProtocolTagIdsByProtocolId
        rows = self.db.fetchAll(
            """
            SELECT
                p."protocolId" AS "protocolId",
                COALESCE(
                    array_agg(pt.id ORDER BY pt.id) FILTER (WHERE pt.id IS NOT NULL),
                    ARRAY[]::text[]
                ) AS "tagIds"
            FROM protocols p
            LEFT JOIN protocol_tag_assignments pta
              ON pta."protocolDbId" = p.id
            LEFT JOIN protocol_tags pt
              ON pt.id = pta."tagId"
             AND pt."projectId" = p."projectId"
            WHERE p."projectId" = %s
            GROUP BY p."protocolId"
            ORDER BY MIN(p.id)
            """,
            (projectId,),
        )

        result: Dict[str, List[str]] = {}
        for r in rows:
            # buildResultMap
            protocolId = str(r["protocolId"])
            tagIds = list(r.get("tagIds") or [])
            if (not includeEmpty) and (not tagIds):
                continue
            result[protocolId] = tagIds

        return result

    # -----------------------------
    # Auth Methods
    # -----------------------------
    def getUserByEmail(self, email: str) -> Optional[Dict[str, Any]]:
        """
        Returns a dict with the user's columns or None if it does not exist.
          - email
          - hashedPassword
          - isVerified
        """
        return self.db.fetchOne(
            """
            SELECT *
              FROM users
             WHERE email = %s
            """,
            (email,),
        )

    def insertUser(
        self,
        email: str,
        hashedPassword: str,
        firstName: str,
        lastName: str,
        institution: Optional[str],
        role: str,
        isActive: bool,
        isVerified: bool,
        verificationCode: str,
    ) -> int:
        """
        Insert a new user and return its id.
        """
        cur = self.db.execute(
            """
            INSERT INTO users (
              email,
              "hashedPassword",
              "firstName",
              "lastName",
              institution,
              role,
              "isActive",
              "isVerified",
              "verificationCode"
            )
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
            RETURNING id
            """,
            (
                email,
                hashedPassword,
                firstName,
                lastName,
                institution,
                role,
                isActive,
                isVerified,
                verificationCode,
            ),
        )
        return cur.fetchone()["id"]

    def getUserByVerificationCode(self, verificationCode: str) -> Optional[Dict[str, Any]]:
        """
        Return a user row matching the given verification code,
        or None if no such user exists.
        Expects columns: id, email, hashedPassword, isVerified, verificationCode.
        """
        return self.db.fetchOne(
            """
            SELECT
              id,
              email,
              "hashedPassword"   AS hashedPassword,
              "isVerified"      AS isVerified,
              "verificationCode" AS verificationCode
            FROM users
            WHERE "verificationCode" = %s
            """,
            (verificationCode,),
        )

    def verifyUser(self, userId: int) -> None:
        """
        Mark the user as verified and clear their verification code.
        """
        self.db.execute(
            """
            UPDATE users
               SET "isVerified" = TRUE,
                   "verificationCode" = NULL
             WHERE id = %s
            """,
            (userId,),
        )

    def updateUserVerificationCode(self, userId: int, verificationCode: str) -> None:
        """
        Update the verificationCode column for the given user ID.
        """
        self.db.execute(
            """
            UPDATE users
               SET "verificationCode" = %s
             WHERE id = %s
            """,
            (verificationCode, userId),
        )

    def getUserById(self, userId: int) -> Optional[Dict[str, Any]]:
        """
        Fetch a user profile by its ID.
        Returns a dict containing only public fields, or None if not found.
        """
        return self.db.fetchOne(
            """
            SELECT  *
            FROM users
            WHERE id = %s
            """,
            (userId,),
        )

    def updateUserFields(self, userId: int, fields: dict) -> None:
        """
        Update the given fields on the users table for the specified userId.
        `fields` is a dict mapping column names (camelCase) to new values.
        """
        if not fields:
            return

        setClauses = []
        params = []
        for col, val in fields.items():
            setClauses.append(f'"{col}" = %s')
            params.append(val)

        sql = f"""
            UPDATE users
               SET {", ".join(setClauses)}
             WHERE id = %s
        """
        params.append(userId)
        self.db.execute(sql, tuple(params))

    def updateUserPassword(self, userId: int, hashedPassword: str) -> None:
        """Update the password hash for the specified user."""
        self.db.execute(
            """
            UPDATE users
               SET "hashedPassword" = %s
             WHERE id = %s
            """,
            (hashedPassword, userId),
        )

    def listUsers(self, excludeUserId: Optional[int] = None) -> List[Dict[str, Any]]:
        """
        Return a list of users for selection in the UI.
        If excludeUserId is provided, that user will be filtered out.
        """
        if excludeUserId is None:
            return self.db.fetchAll(
                """
                SELECT
                  id,
                  email,
                  "firstName",
                  "lastName",
                  institution,
                  role
                FROM users
                WHERE "deletingAt" IS NULL
                ORDER BY "firstName", "lastName", email
                """
            )

        return self.db.fetchAll(
            """
            SELECT
              id,
              email,
              "firstName",
              "lastName",
              institution,
              role
            FROM users
            WHERE id <> %s AND "deletingAt" IS NULL
            ORDER BY "firstName", "lastName", email
            """,
            (excludeUserId,),
        )

    def listUsersForAdmin(self) -> List[Dict[str, Any]]:
        """Return users with account administration fields."""
        return self.db.fetchAll(
            """
            SELECT
              id,
              email,
              "firstName",
              "lastName",
              institution,
              role,
              "isActive",
              "isVerified"
            FROM users
            WHERE "deletingAt" IS NULL
            ORDER BY "firstName", "lastName", email
            """
        )

    # -----------------------------
    # Project Methods
    # -----------------------------
    def insertProject(self, ownerId: int, name: str, description: Optional[str] = None, status: str = "active") -> int:
        """Insert a new project and return its id."""
        cur = self.db.execute(
            'INSERT INTO projects ("ownerId", name, description, status) VALUES (%s, %s, %s, %s) RETURNING id',
            (ownerId, name, description, status),
        )
        return cur.fetchone()["id"]

    def getProject(self, projectId: int, userId: int) -> Optional[Dict]:
        """
        A project the user can access, annotated with how (see PROJECT_ACCESS_SQL):
          - access: view, work or manage;
          - isOwner, isShared (shared with the user or one of their groups);
          - accessVia: owner, share, group (a PI of a group the owner is in) or role;
          - permission: "owner" for the owner, else the access.
        """
        return self.db.fetchOne(
            PROJECT_ACCESS_SQL % {"projectFilter": "AND p.id = %(projectId)s", "orderBy": ""},
            {"userId": int(userId), "projectId": int(projectId)},
        )

    def getProjectRuntimeMetadata(
            self,
            projectId: int,
    ) -> Optional[Dict[str, Any]]:
        """
        Return project metadata required by the Scipion runtime mapper.

        Older databases may expose unquoted PostgreSQL columns as
        createdat/updatedat, while migrated schemas may preserve camelCase.
        Normalize both representations here.
        """
        row = self.db.fetchOne(
            """
            SELECT *
              FROM projects
             WHERE id = %s
            """,
            (int(projectId),),
        )

        if row is None:
            return None

        result = dict(row)

        if result.get("createdAt") is None:
            result["createdAt"] = result.get("createdat")

        if result.get("updatedAt") is None:
            result["updatedAt"] = result.get("updatedat")

        return result

    def updateProjectProtocolStatus(
            self,
            projectId: int,
            protocolId: int,
            statusValue,
    ) -> bool:
        cur = self.db.execute(
            """
            UPDATE protocols
               SET status = %s,
                   "updatedAt" = NOW()
             WHERE "projectId" = %s
               AND "protocolId" = %s
            """,
            (
                str(statusValue),
                int(projectId),
                str(protocolId),
            ),
        )
        return cur.rowcount > 0

    def upsertProjectProtocolStatus(
            self,
            projectId: int,
            protocolId: int,
            protocolClassName: str,
            statusValue,
    ) -> int:
        cur = self.db.execute(
            """
            INSERT INTO protocols (
                "projectId",
                "protocolId",
                "protocolClassName",
                status,
                params,
                "parentIds",
                "childIds",
                "updatedAt"
            )
            VALUES (%s, %s, %s, %s, '{}'::jsonb, %s, %s, NOW())
            ON CONFLICT ("projectId", "protocolId")
            DO UPDATE SET
                status = EXCLUDED.status,
                "updatedAt" = NOW()
            RETURNING id
            """,
            (
                int(projectId),
                str(protocolId),
                str(protocolClassName),
                str(statusValue),
                [],
                [],
            ),
        )
        return int(cur.fetchone()["id"])

    # -----------------------------
    # Project share methods
    # -----------------------------
    def shareProjectWithUser(self, projectId: int, targetUserId: int, permission: str = "work") -> Dict[str, Any]:
        """Create or update the share of projectId with targetUserId at an access level."""
        cur = self.db.execute(
            """
            INSERT INTO project_shares ("projectId", "userId", "permission")
            VALUES (%s, %s, %s)
            ON CONFLICT ("projectId", "userId")
            DO UPDATE SET
                "permission" = EXCLUDED."permission",
                "updatedAt" = NOW()
            RETURNING id, "projectId", "userId", "groupId", "permission", "createdAt", "updatedAt"
            """,
            (projectId, targetUserId, permission),
        )
        return cur.fetchone()

    def shareProjectWithGroup(self, projectId: int, groupId: int, permission: str = "work") -> Dict[str, Any]:
        """Create or update the share of projectId with every member of groupId at an access level."""
        cur = self.db.execute(
            """
            INSERT INTO project_shares ("projectId", "groupId", "permission")
            VALUES (%s, %s, %s)
            ON CONFLICT ("projectId", "groupId") WHERE "groupId" IS NOT NULL
            DO UPDATE SET
                "permission" = EXCLUDED."permission",
                "updatedAt" = NOW()
            RETURNING id, "projectId", "userId", "groupId", "permission", "createdAt", "updatedAt"
            """,
            (projectId, groupId, permission),
        )
        return cur.fetchone()

    def revokeProjectShare(self, projectId: int, userId: int) -> bool:
        """Remove the share of projectId with userId."""
        cursor = self.db.execute(
            """
            DELETE FROM project_shares
             WHERE "projectId" = %s
               AND "userId" = %s
            """,
            (projectId, userId),
        )
        return cursor.rowcount > 0

    def revokeProjectGroupShare(self, projectId: int, groupId: int) -> bool:
        """Remove the share of projectId with groupId."""
        cursor = self.db.execute(
            'DELETE FROM project_shares WHERE "projectId" = %s AND "groupId" = %s',
            (projectId, groupId),
        )
        return cursor.rowcount > 0

    def listProjectShares(self, projectId: int) -> List[Dict[str, Any]]:
        """The shares of a project, with the user's or the group's name."""
        return self.db.fetchAll(
            """
            SELECT s.id,
                   s."projectId",
                   s."userId",
                   s."groupId",
                   s."permission",
                   s."createdAt",
                   s."updatedAt",
                   u.email,
                   u."firstName",
                   u."lastName",
                   g.name AS "groupName"
              FROM project_shares s
              LEFT JOIN users u ON u.id = s."userId"
              LEFT JOIN user_groups g ON g.id = s."groupId"
             WHERE s."projectId" = %s
             ORDER BY s."createdAt" ASC
            """,
            (projectId,),
        )

    def listProjects(self, ownerId: int) -> List[Dict]:
        """
        Every project the user (ownerId) can access: owned, shared with them or their groups, or
        visible through their roles; annotated as getProject() annotates one.
        """
        return self.db.fetchAll(
            PROJECT_ACCESS_SQL % {
                "projectFilter": "",
                "orderBy": 'ORDER BY COALESCE(p."updatedAt", p."createdAt") DESC NULLS LAST, p.id DESC',
            },
            {"userId": int(ownerId)},
        )

    def touchProject(self, projectId: int) -> bool:
        cursor = self.db.execute(
            """
            UPDATE projects
               SET "updatedAt" = NOW()
             WHERE id = %s
            """,
            (int(projectId),),
        )

        return cursor.rowcount > 0

    def updateProject(
        self,
        projectId: int,
        ownerId: int,
        name: Optional[str] = None,
        description: Optional[str] = None,
        status: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Update the given fields on a project owned by ownerId."""
        setClauses = []
        params: list[Any] = []

        if name is not None:
            setClauses.append('"name" = %s')
            params.append(name)

        if description is not None:
            setClauses.append('"description" = %s')
            params.append(description)

        if status is not None:
            setClauses.append('"status" = %s')
            params.append(status)

        if not setClauses:
            return self.getProject(projectId, ownerId)

        setClauses.append('"updatedAt" = NOW()')

        sql = f"""
            UPDATE "projects"
               SET {", ".join(setClauses)}
             WHERE "id" = %s
               AND "ownerId" = %s
        """
        params.extend([projectId, ownerId])
        self.db.execute(sql, tuple(params))
        return self.getProject(projectId, ownerId)

    def updateProjectModificationTime(
        self,
        projectId: int,
        ownerId: int,
        updateAt: datetime,
    ) -> Optional[Dict[str, Any]]:
        """Update the given fields on a project owned by ownerId."""
        setClauses = []
        params = []

        setClauses.append('"updatedAt" = %s')
        params.append(updateAt)

        sql = f"""
            UPDATE "projects"
               SET {", ".join(setClauses)}
             WHERE "id" = %s
               AND "ownerId" = %s
        """
        params.extend([projectId, ownerId])
        self.db.execute(sql, tuple(params))
        return self.getProject(projectId, ownerId)

    # A project being deleted is hidden at once (status 'deleting') while its
    # rows are removed in the background; its name is changed so a new project
    # can take the same one meanwhile.
    DELETING_STATUS = "deleting"

    def markProjectDeleting(self, projectId: int, ownerId: int) -> bool:
        cursor = self.db.execute(
            """
            UPDATE projects
               SET status = %s,
                   name = name || '#deleting-' || id
             WHERE id = %s
               AND "ownerId" = %s
               AND status IS DISTINCT FROM %s
            """,
            (self.DELETING_STATUS, int(projectId), int(ownerId), self.DELETING_STATUS),
        )
        return cursor.rowcount > 0

    def getProjectRevision(self, projectId: int) -> Dict[str, Any]:
        """A fingerprint of what the project graph shows (see PROJECT_REVISION_SQL)."""
        row = self.db.fetchOne(PROJECT_REVISION_SQL, (int(projectId),)) or {}
        return {"revision": str(row.get("revision") or ""), "protocols": int(row.get("protocols") or 0)}

    def listDeletingProjectIds(self) -> List[int]:
        rows = self.db.fetchAll(
            "SELECT id FROM projects WHERE status = %s ORDER BY id",
            (self.DELETING_STATUS,),
        ) or []
        return [int(row["id"]) for row in rows]

    def deleteDeletingProject(self, projectId: int) -> bool:
        """Remove a project marked as being deleted, with everything that depends on it."""
        cursor = self.db.execute(
            "DELETE FROM projects WHERE id = %s AND status = %s",
            (int(projectId), self.DELETING_STATUS),
        )
        return cursor.rowcount > 0

    def deleteProject(self, projectId: int, ownerId: int) -> bool:
        """Delete the project for a given owner."""
        cursor = self.db.execute(
            'DELETE FROM "projects" WHERE "id" = %s AND "ownerId" = %s',
            (projectId, ownerId),
        )
        return cursor.rowcount > 0

    def deleteProjectRuntimeData(
            self,
            projectId: int,
    ) -> Dict[str, int]:
        """
        Delete every runtime Mapper object owned by one project.

        The project row, shares, protocol tag definitions and global object
        type schemas are deliberately preserved.
        """
        projectId = int(projectId)

        with self.db.transaction():
            projectRow = self.db.fetchOne(
                """
                SELECT id
                  FROM projects
                 WHERE id = %s
                 FOR UPDATE
                """,
                (
                    projectId,
                ),
            )

            if projectRow is None:
                raise RuntimeError(
                    "Cannot delete runtime data because "
                    "PostgreSQL project %s does not exist."
                    % projectId
                )

            relationsCursor = self.db.execute(
                """
                DELETE FROM scipion_relations
                 WHERE "projectId" = %s
                """,
                (
                    projectId,
                ),
                commit=False,
            )

            deletedRelationsCount = int(
                getattr(
                    relationsCursor,
                    "rowcount",
                    0,
                )
                or 0
            )

            setsCursor = self.db.execute(
                """
                DELETE FROM scipion_sets
                 WHERE "projectId" = %s
                """,
                (
                    projectId,
                ),
                commit=False,
            )

            deletedSetsCount = int(
                getattr(
                    setsCursor,
                    "rowcount",
                    0,
                )
                or 0
            )

            objectsCursor = self.db.execute(
                """
                DELETE FROM scipion_objects
                 WHERE "projectId" = %s
                """,
                (
                    projectId,
                ),
                commit=False,
            )

            deletedObjectsCount = int(
                getattr(
                    objectsCursor,
                    "rowcount",
                    0,
                )
                or 0
            )

            protocolsCursor = self.db.execute(
                """
                DELETE FROM protocols
                 WHERE "projectId" = %s
                """,
                (
                    projectId,
                ),
                commit=False,
            )

            deletedProtocolsCount = int(
                getattr(
                    protocolsCursor,
                    "rowcount",
                    0,
                )
                or 0
            )

            self.db.execute(
                """
                INSERT INTO project_object_id_counters (
                    "projectId",
                    "nextObjectId",
                    "nextProtocolId"
                )
                VALUES (%s, %s, %s)
                ON CONFLICT ("projectId")
                DO UPDATE SET
                    "nextObjectId" = EXCLUDED."nextObjectId",
                    "nextProtocolId" = EXCLUDED."nextProtocolId",
                    "updatedAt" = NOW()
                """,
                (
                    projectId,
                    POSTGRESQL_RUNTIME_OBJECT_ID_START,
                    POSTGRESQL_PROTOCOL_ID_START,
                ),
                commit=False,
            )

        return {
            "deletedRelationsCount": (
                deletedRelationsCount
            ),
            "deletedSetsCount": (
                deletedSetsCount
            ),
            "deletedObjectsCount": (
                deletedObjectsCount
            ),
            "deletedProtocolsCount": (
                deletedProtocolsCount
            ),
        }

    def getProjectSharedUsers(self, projectId: int) -> List[int]:
        """Return the list of userIds with whom the given project is shared."""
        rows = self.db.fetchAll(
            """
            SELECT "userId"
              FROM project_shares
             WHERE "projectId" = %s
             ORDER BY "userId"
            """,
            (projectId,),
        )
        return [row["userId"] for row in rows]

    def setProjectSharedUsers(self, projectId: int, ownerId: int, userIds: List[int]) -> None:
        """Replace the share list of a project with the given userIds."""
        project = self.getProject(projectId, ownerId)
        if not project:
            raise ValueError("Project does not exist or is not owned by this user")

        cleanedUserIds: List[int] = []
        for rawId in userIds or []:
            try:
                uid = int(rawId)
            except (TypeError, ValueError):
                continue
            if uid not in cleanedUserIds:
                cleanedUserIds.append(uid)

        self.db.execute(
            """
            DELETE FROM project_shares
             WHERE "projectId" = %s
            """,
            (projectId,),
        )

        if not cleanedUserIds:
            return

        valuesSql = ",".join(["(%s, %s)"] * len(cleanedUserIds))
        params: List[Any] = []
        for uid in cleanedUserIds:
            params.extend([projectId, uid])

        self.db.execute(
            f"""
            INSERT INTO project_shares ("projectId", "userId")
            VALUES {valuesSql}
            """,
            tuple(params),
        )

    def ensureProjectProtocolIdFloor(
            self,
            projectId: int,
            nextProtocolId: int,
    ) -> int:
        """
        Ensure that future PostgreSQL protocol ids start above the
        protocol identities imported from a legacy project.
        """
        projectId = int(projectId)

        nextProtocolId = max(
            int(nextProtocolId),
            POSTGRESQL_PROTOCOL_ID_START,
        )

        with self.db.transaction():
            cursor = self.db.execute(
                """
                INSERT INTO project_object_id_counters (
                    "projectId",
                    "nextObjectId",
                    "nextProtocolId"
                )
                VALUES (%s, %s, %s)
                ON CONFLICT ("projectId")
                DO UPDATE SET
                    "nextProtocolId" = GREATEST(
                        project_object_id_counters."nextProtocolId",
                        EXCLUDED."nextProtocolId"
                    ),
                    "updatedAt" = NOW()
                RETURNING "nextProtocolId"
                """,
                (
                    projectId,
                    POSTGRESQL_RUNTIME_OBJECT_ID_START,
                    nextProtocolId,
                ),
                commit=False,
            )

            row = cursor.fetchone()

        if (
                not row
                or row.get("nextProtocolId") is None
        ):
            raise RuntimeError(
                "Could not initialize protocol id floor "
                "for project %s"
                % projectId
            )

        return int(
            row["nextProtocolId"]
        )

    def allocateProjectProtocolId(
            self,
            projectId: int,
    ) -> int:
        """
        Allocate one compact PostgreSQL-owned protocol id.

        Protocol ids remain below the PostgreSQL runtime-object
        namespace. A legacy imported counter that was initialized from
        MAX(project.sqlite.Objects.id) is automatically rebased.
        The import flow initializes this counter above the maximum
        imported protocol id before PostgreSQL runtime allocation begins.
        """
        projectId = int(
            projectId
        )

        with self.db.transaction():
            self.db.execute(
                """
                INSERT INTO project_object_id_counters (
                    "projectId",
                    "nextObjectId",
                    "nextProtocolId"
                )
                VALUES (%s, %s, %s)
                ON CONFLICT ("projectId")
                DO NOTHING
                """,
                (
                    projectId,
                    POSTGRESQL_RUNTIME_OBJECT_ID_START,
                    POSTGRESQL_PROTOCOL_ID_START,
                ),
                commit=False,
            )

            counterRow = self.db.fetchOne(
                """
                SELECT "nextProtocolId"
                  FROM project_object_id_counters
                 WHERE "projectId" = %s
                   FOR UPDATE
                """,
                (
                    projectId,
                ),
            )

            if (
                    not counterRow
                    or counterRow.get(
                "nextProtocolId"
            ) is None
            ):
                raise RuntimeError(
                    "Could not lock protocol id counter "
                    "for project %s."
                    % projectId
                )

            maxRow = self.db.fetchOne(
                """
                SELECT COALESCE(
                           MAX(
                               CASE
                                   WHEN "protocolId"
                                        ~ '^[0-9]+$'
                                   THEN
                                       CASE
                                           WHEN
                                               ("protocolId")::numeric
                                               < %s
                                           THEN
                                               ("protocolId")::integer
                                           ELSE NULL
                                       END
                                   ELSE NULL
                               END
                           ),
                           1
                       ) AS value
                  FROM protocols
                 WHERE "projectId" = %s
                """,
                (
                    POSTGRESQL_RUNTIME_OBJECT_ID_START,
                    projectId,
                ),
            )

            existingCompactMax = int(
                (maxRow or {}).get(
                    "value"
                )
                or 1
            )

            minimumCandidate = max(
                existingCompactMax + 1,
                POSTGRESQL_PROTOCOL_ID_START,
            )

            storedCandidate = int(
                counterRow.get(
                    "nextProtocolId"
                )
                or POSTGRESQL_PROTOCOL_ID_START
            )

            # Previous imports initialized this counter using
            # MAX(project.sqlite.Objects.id), which could put protocol
            # ids inside the runtime-object namespace.
            if (
                    storedCandidate
                    >= POSTGRESQL_RUNTIME_OBJECT_ID_START
            ):
                protocolId = (
                    minimumCandidate
                )
            else:
                protocolId = max(
                    storedCandidate,
                    minimumCandidate,
                )

            if (
                    protocolId
                    >= POSTGRESQL_RUNTIME_OBJECT_ID_START
            ):
                raise RuntimeError(
                    "Compact protocol id namespace exhausted "
                    "for project %s. candidate=%s limit=%s"
                    % (
                        projectId,
                        protocolId,
                        POSTGRESQL_RUNTIME_OBJECT_ID_START,
                    )
                )

            self.db.execute(
                """
                UPDATE project_object_id_counters
                   SET "nextProtocolId" = %s,
                       "updatedAt" = NOW()
                 WHERE "projectId" = %s
                """,
                (
                    protocolId + 1,
                    projectId,
                ),
                commit=False,
            )

        return int(
            protocolId
        )

    def allocateProjectObjectId(
            self,
            projectId: int,
    ) -> int:
        """
        Allocate an id for a non-protocol Scipion runtime object.

        Runtime objects intentionally use a namespace separate from
        protocol ids.
        """
        projectId = int(projectId)

        with self.db.transaction():
            maxRow = self.db.fetchOne(
                """
                SELECT COALESCE(
                           MAX("scipionObjId"),
                           0
                       )::integer AS value
                  FROM scipion_objects
                 WHERE "projectId" = %s
                   AND "scipionObjId" IS NOT NULL
                """,
                (
                    projectId,
                ),
            )

            existingMax = int(
                (maxRow or {}).get("value")
                or 0
            )

            nextCandidate = max(
                existingMax + 1,
                POSTGRESQL_RUNTIME_OBJECT_ID_START,
            )

            self.db.execute(
                """
                INSERT INTO project_object_id_counters (
                    "projectId",
                    "nextObjectId",
                    "nextProtocolId"
                )
                VALUES (%s, %s, %s)
                ON CONFLICT ("projectId")
                DO UPDATE SET
                    "nextObjectId" = GREATEST(
                        project_object_id_counters."nextObjectId",
                        EXCLUDED."nextObjectId"
                    ),
                    "updatedAt" = NOW()
                """,
                (
                    projectId,
                    nextCandidate,
                    POSTGRESQL_PROTOCOL_ID_START,
                ),
                commit=False,
            )

            row = self.db.fetchOne(
                """
                UPDATE project_object_id_counters
                   SET "nextObjectId" =
                           "nextObjectId" + 1,
                       "updatedAt" = NOW()
                 WHERE "projectId" = %s
                 RETURNING
                       "nextObjectId" - 1
                       AS "objectId"
                """,
                (
                    projectId,
                ),
            )

        if not row or row.get("objectId") is None:
            raise RuntimeError(
                "Could not allocate Scipion object id "
                "for project %s."
                % projectId
            )

        return int(
            row["objectId"]
        )

    # -----------------------------
    # Protocol Methods
    # -----------------------------
    def saveProtocol(
            self,
            protocol: Dict[str, Any],
            commit: bool = True,
    ) -> int:
        """Insert a new protocol row or update it if it already exists, then return its database id."""
        protocolId = protocol["info"].get("protocolId")
        projectId = protocol["info"].get("projectId")
        protocolClassName = protocol["info"].get("protocolClassName")

        if not protocolId:
            raise ValueError("Missing required field: protocolId")
        if not projectId:
            raise ValueError("Missing required field: projectId")
        if not protocolClassName:
            raise ValueError("Missing required field: protocolClassName")

        status = protocol["info"].get("status", "pending")
        params = protocol.get("values")
        parentIds = protocol.get("parentIds", []) or []
        childIds = protocol.get("childIds", []) or []

        # serializeParamsToJson
        paramsJson = None
        if params is not None:
            paramsJson = json.dumps(params, ensure_ascii=False)

        cur = self.db.execute(
            """
            INSERT INTO protocols (
                "projectId",
                "protocolId",
                "protocolClassName",
                "status",
                "params",
                "parentIds",
                "childIds"
            )
            VALUES (%s, %s, %s, %s, %s::jsonb, %s, %s)
            ON CONFLICT ("projectId", "protocolId")
            DO UPDATE SET
                "status" = EXCLUDED."status",
                "params" = CASE
                    WHEN protocols."params" -> '_scipionWebRuntime' IS NOT NULL
                    THEN
                        COALESCE(
                            EXCLUDED."params"::jsonb,
                            '{}'::jsonb
                        )
                        || jsonb_build_object(
                            '_scipionWebRuntime',
                            COALESCE(
                                protocols."params"::jsonb
                                    -> '_scipionWebRuntime',
                                '{}'::jsonb
                            )
                            ||
                            COALESCE(
                                EXCLUDED."params"::jsonb
                                    -> '_scipionWebRuntime',
                                '{}'::jsonb
                            )
                        )
                    ELSE
                        EXCLUDED."params"::jsonb
                END,
                "parentIds" = EXCLUDED."parentIds",
                "childIds" = EXCLUDED."childIds"
            RETURNING id
            """,
            (
                projectId,
                str(protocolId),
                protocolClassName,
                status,
                paramsJson,
                parentIds,
                childIds,
            ),
            commit=commit,
        )
        return cur.fetchone()["id"]

    def getProjectProtocolDbIdMap(self, projectId: int) -> Dict[str, int]:
        rows = self.db.fetchAll(
            """
            SELECT id, "protocolId"
              FROM protocols
             WHERE "projectId" = %s
            """,
            (projectId,),
        )

        return {
            str(row["protocolId"]): int(row["id"])
            for row in rows
            if row.get("protocolId") is not None and row.get("id") is not None
        }

    def replaceProjectProtocolInputRefs(
            self,
            projectId: int,
            refs: List[Dict[str, Any]],
    ) -> int:
        def toOptionalInt(value: Any) -> Optional[int]:
            if value is None or value == "":
                return None

            try:
                return int(value)
            except Exception:
                try:
                    return int(float(value))
                except Exception:
                    return None

        self.db.execute(
            """
            DELETE FROM protocol_input_refs
             WHERE "projectId" = %s
            """,
            (projectId,),
        )

        cleanRefs: List[Dict[str, Any]] = []
        seen = set()

        for ref in refs or []:
            protocolDbId = toOptionalInt(ref.get("protocolDbId"))
            if protocolDbId is None or protocolDbId <= 0:
                continue

            inputName = str(ref.get("inputName") or "").strip()
            if not inputName:
                continue

            itemIndex = toOptionalInt(ref.get("itemIndex"))
            if itemIndex is None or itemIndex < 0:
                itemIndex = 0

            protocolId = str(ref.get("protocolId") or "").strip()
            if not protocolId:
                continue

            key = (protocolDbId, inputName, itemIndex)
            if key in seen:
                continue

            seen.add(key)

            parentProtocolDbId = toOptionalInt(ref.get("parentProtocolDbId"))
            if parentProtocolDbId is not None and parentProtocolDbId <= 0:
                parentProtocolDbId = None

            cleanRefs.append({
                "projectId": int(projectId),
                "protocolDbId": protocolDbId,
                "protocolId": protocolId,
                "inputName": inputName,
                "itemIndex": itemIndex,
                "parentProtocolDbId": parentProtocolDbId,
                "parentProtocolId": str(ref.get("parentProtocolId")).strip()
                if ref.get("parentProtocolId") not in (None, "") else None,
                "parentOutputName": str(ref.get("parentOutputName")).strip()
                if ref.get("parentOutputName") not in (None, "") else None,
                "objectClassName": str(ref.get("objectClassName")).strip()
                if ref.get("objectClassName") not in (None, "") else None,
                "objectId": str(ref.get("objectId")).strip()
                if ref.get("objectId") not in (None, "") else None,
            })

        if not cleanRefs:
            return 0

        valuesSql = ",".join(["(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"] * len(cleanRefs))
        params: List[Any] = []

        for ref in cleanRefs:
            params.extend([
                ref["projectId"],
                ref["protocolDbId"],
                ref["protocolId"],
                ref["inputName"],
                ref["itemIndex"],
                ref["parentProtocolDbId"],
                ref["parentProtocolId"],
                ref["parentOutputName"],
                ref["objectClassName"],
                ref["objectId"],
            ])

        self.db.execute(
            f"""
            INSERT INTO protocol_input_refs (
                "projectId",
                "protocolDbId",
                "protocolId",
                "inputName",
                "itemIndex",
                "parentProtocolDbId",
                "parentProtocolId",
                "parentOutputName",
                "objectClassName",
                "objectId"
            )
            VALUES {valuesSql}
            ON CONFLICT ("projectId", "protocolDbId", "inputName", "itemIndex")
            DO UPDATE SET
                "protocolId" = EXCLUDED."protocolId",
                "parentProtocolDbId" = EXCLUDED."parentProtocolDbId",
                "parentProtocolId" = EXCLUDED."parentProtocolId",
                "parentOutputName" = EXCLUDED."parentOutputName",
                "objectClassName" = EXCLUDED."objectClassName",
                "objectId" = EXCLUDED."objectId",
                "updatedAt" = NOW()
            """,
            tuple(params),
        )

        return len(cleanRefs)

    def listProtocolInputRefs(
            self,
            projectId: int,
            protocolDbId: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        if protocolDbId is None:
            return self.db.fetchAll(
                """
                SELECT *
                  FROM protocol_input_refs
                 WHERE "projectId" = %s
                 ORDER BY "protocolDbId", "inputName", "itemIndex"
                """,
                (projectId,),
            )

        return self.db.fetchAll(
            """
            SELECT *
              FROM protocol_input_refs
             WHERE "projectId" = %s
               AND "protocolDbId" = %s
             ORDER BY "inputName", "itemIndex"
            """,
            (projectId, protocolDbId),
        )

    def replaceProjectProtocolDependencies(
            self,
            projectId: int,
            edges: List[Tuple[int, int]],
    ) -> int:
        self.db.execute(
            """
            DELETE FROM protocol_dependencies
             WHERE "projectId" = %s
            """,
            (projectId,),
        )

        cleanEdges: List[Tuple[int, int]] = []
        seen = set()

        for parentDbId, childDbId in edges or []:
            try:
                parentDbId = int(parentDbId)
                childDbId = int(childDbId)
            except Exception:
                continue

            if parentDbId <= 0 or childDbId <= 0:
                continue
            if parentDbId == childDbId:
                continue

            key = (parentDbId, childDbId)
            if key in seen:
                continue

            seen.add(key)
            cleanEdges.append(key)

        if not cleanEdges:
            return 0

        valuesSql = ",".join(["(%s, %s, %s)"] * len(cleanEdges))
        params: List[Any] = []

        for parentDbId, childDbId in cleanEdges:
            params.extend([projectId, parentDbId, childDbId])

        self.db.execute(
            f"""
            INSERT INTO protocol_dependencies (
                "projectId",
                "parentProtocolDbId",
                "childProtocolDbId"
            )
            VALUES {valuesSql}
            """,
            tuple(params),
        )

        return len(cleanEdges)

    def listProjectProtocolDependencies(self, projectId: int) -> List[Dict[str, Any]]:
        return self.db.fetchAll(
            """
            SELECT
                "projectId",
                "parentProtocolDbId",
                "childProtocolDbId",
                "createdAt"
              FROM protocol_dependencies
             WHERE "projectId" = %s
             ORDER BY "parentProtocolDbId", "childProtocolDbId"
            """,
            (projectId,),
        )

    def getProjectProtocolAdjacencyMap(self, projectId: int) -> Dict[str, Dict[str, List[str]]]:
        rows = self.db.fetchAll(
            """
            SELECT
                parent."protocolId" AS "parentProtocolId",
                child."protocolId" AS "childProtocolId"
            FROM protocol_dependencies d
            JOIN protocols parent
              ON parent.id = d."parentProtocolDbId"
             AND parent."projectId" = d."projectId"
            JOIN protocols child
              ON child.id = d."childProtocolDbId"
             AND child."projectId" = d."projectId"
            WHERE d."projectId" = %s
            ORDER BY child.id, parent.id
            """,
            (projectId,),
        )

        adjacency: Dict[str, Dict[str, List[str]]] = {}

        for row in rows:
            parentProtocolId = row.get("parentProtocolId")
            childProtocolId = row.get("childProtocolId")

            if parentProtocolId is None or childProtocolId is None:
                continue

            parentProtocolId = str(parentProtocolId)
            childProtocolId = str(childProtocolId)

            adjacency.setdefault(parentProtocolId, {"parents": [], "children": []})
            adjacency.setdefault(childProtocolId, {"parents": [], "children": []})

            if childProtocolId not in adjacency[parentProtocolId]["children"]:
                adjacency[parentProtocolId]["children"].append(childProtocolId)

            if parentProtocolId not in adjacency[childProtocolId]["parents"]:
                adjacency[childProtocolId]["parents"].append(parentProtocolId)

        return adjacency

    def getProtocolByProtocolId(self, protocolId: int, projectId: int) -> Optional[Dict]:
        """Retrieve a protocol by id."""
        return self.db.fetchOne(
            'SELECT * FROM protocols WHERE "protocolId" = %s AND "projectId" = %s',
            (str(protocolId), projectId),
        )

    def getProtocols(self, projectId: Optional[int] = None) -> List[Dict]:
        """List all protocols, optionally filtered by projectId."""
        if projectId is None:
            return self.db.fetchAll('SELECT * FROM protocols ORDER BY "createdAt" DESC')
        return self.db.fetchAll(
            'SELECT * FROM protocols WHERE "projectId"=%s ORDER BY "createdAt" DESC',
            (projectId,),
        )

    def listRecentProtocolExecutions(
            self,
            limit: int = 25,
    ) -> List[Dict[str, Any]]:
        limit = max(
            1,
            min(
                int(limit or 25),
                100,
            ),
        )

        return self.db.fetchAll(
            """
            SELECT
                p."projectId" AS "projectId",
                pr.name AS "projectName",
                p."protocolId" AS "protocolId",
                p."protocolClassName" AS "protocolClassName",
                p.status AS status,
                p."createdAt" AS "createdAt",
                p."updatedAt" AS "updatedAt",
                COALESCE(
                    p.params::jsonb -> '_scipionWebRuntime',
                    '{}'::jsonb
                ) AS "runtimeMetadata"
              FROM protocols p
              JOIN projects pr
                ON pr.id = p."projectId"
             WHERE LOWER(COALESCE(p.status, '')) IN (
                 'scheduled',
                 'launched',
                 'running',
                 'finished',
                 'failed',
                 'aborted',
                 'interactive'
             )
             ORDER BY COALESCE(
                 p."updatedAt",
                 p."createdAt"
             ) DESC
             LIMIT %s
            """,
            (
                limit,
            ),
        )

    def getRunningExecutionSlotUsageForUser(
            self,
            userId: int,
            executionId=None,
    ) -> Dict[str, Any]:
        executionId = str(
            executionId
            or ""
        ).strip()

        row = self.db.fetchOne(
            """
            SELECT
                COUNT(
                    DISTINCT COALESCE(
                        NULLIF(
                            params::jsonb
                                -> '_scipionWebRuntime'
                                ->> 'executionId',
                            ''
                        ),
                        'protocol:' || id::text
                    )
                )::integer AS count,
                COALESCE(
                    BOOL_OR(
                        (
                            params::jsonb
                                -> '_scipionWebRuntime'
                                ->> 'executionId'
                        ) = NULLIF(%s, '')
                    ),
                    FALSE
                ) AS "executionRunning"
              FROM protocols
             WHERE LOWER(
                 COALESCE(
                     status,
                     ''
                 )
             ) = 'running'
               AND (
                   params::jsonb
                       -> '_scipionWebRuntime'
                       ->> 'launchedByUserId'
               ) = %s
               -- Streaming runs (fed while they run) and runs started with no limit take no slot
               AND COALESCE(params::jsonb -> '_scipionWebRuntime' ->> 'slotExempt', 'false') <> 'true'
            """,
            (
                executionId,
                str(
                    int(userId)
                ),
            ),
        )

        if not row:
            return {
                "count": 0,
                "executionRunning": False,
            }

        return {
            "count": int(
                row.get("count")
                or 0
            ),
            "executionRunning": bool(
                row.get(
                    "executionRunning"
                )
            ),
        }

    @contextmanager
    def protocolExecutionUserLock(
            self,
            userId: int,
    ):
        userId = int(userId)

        self.db.execute(
            """
            SELECT pg_advisory_lock(
                %s,
                %s
            )
            """,
            (
                PROTOCOL_EXECUTION_USER_LOCK_NAMESPACE,
                userId,
            ),
        )

        try:
            yield

        finally:
            self.db.execute(
                """
                SELECT pg_advisory_unlock(
                    %s,
                    %s
                )
                """,
                (
                    PROTOCOL_EXECUTION_USER_LOCK_NAMESPACE,
                    userId,
                ),
            )

    def listActiveProtocolExecutions(
            self,
    ) -> List[Dict[str, Any]]:
        return self.db.fetchAll(
            """
            SELECT
                p."projectId" AS "projectId",
                pr.name AS "projectName",
                p."protocolId" AS "protocolId",
                p."protocolClassName" AS "protocolClassName",
                p.status AS status,
                p."createdAt" AS "createdAt",
                p."updatedAt" AS "updatedAt",
                COALESCE(
                    p.params::jsonb -> '_scipionWebRuntime',
                    '{}'::jsonb
                ) AS "runtimeMetadata"
              FROM protocols p
              JOIN projects pr
                ON pr.id = p."projectId"
             WHERE LOWER(COALESCE(p.status, '')) IN (
                 'scheduled',
                 'launched',
                 'running'
             )
             ORDER BY COALESCE(
                 p."updatedAt",
                 p."createdAt"
             ) DESC
            """
        )

    def getProjectProtocolByProtocolId(
            self,
            projectId: int,
            protocolId: int,
    ) -> Optional[Dict[str, Any]]:
        return self.db.fetchOne(
            """
            SELECT
                id,
                "projectId",
                "protocolId",
                "protocolClassName",
                status,
                params,
                "parentIds",
                "childIds",
                "relationsSynchronized",
                "createdAt",
                "updatedAt"
              FROM protocols
             WHERE "projectId" = %s
               AND "protocolId" = %s
             LIMIT 1
            """,
            (int(projectId), str(protocolId)),
        )

    def getProjectProtocolByDbId(
            self,
            projectId: int,
            protocolDbId: int,
    ) -> Optional[Dict[str, Any]]:
        return self.db.fetchOne(
            """
            SELECT
                id,
                "projectId",
                "protocolId",
                "protocolClassName",
                status,
                params,
                "parentIds",
                "childIds",
                "relationsSynchronized",
                "createdAt",
                "updatedAt"
              FROM protocols
             WHERE "projectId" = %s
               AND id = %s
             LIMIT 1
            """,
            (
                int(projectId),
                int(protocolDbId),
            ),
        )

    def countProjectProtocols(self, projectId: int) -> int:
        row = self.db.fetchOne(
            """
            SELECT COUNT(*) AS count
              FROM protocols
             WHERE "projectId" = %s
            """,
            (projectId,),
        )

        if not row:
            return 0

        value = row.get("count") if isinstance(row, dict) else row[0]
        return int(value or 0)

    def countProjectProtocolsByStatus(self, projectId: int) -> Dict[str, int]:
        """How many protocols the project has in each status."""
        rows = self.db.fetchAll(
            """
            SELECT LOWER(COALESCE(status, '')) AS status, COUNT(*) AS count
              FROM protocols
             WHERE "projectId" = %s
             GROUP BY LOWER(COALESCE(status, ''))
            """,
            (projectId,),
        ) or []
        counts: Dict[str, int] = {}
        for row in rows:
            status = row.get("status") if isinstance(row, dict) else row[0]
            value = row.get("count") if isinstance(row, dict) else row[1]
            counts[str(status or "unknown")] = int(value or 0)
        return counts

    def setProtocolRuntimeValue(self, projectId: int, protocolId, key: str, value: Any) -> None:
        """Set one value of a protocol's runtime metadata, leaving the rest as it is (None removes it)."""
        if value is None:
            self.db.execute(
                """
                UPDATE protocols
                   SET params = jsonb_set(COALESCE(params::jsonb, '{}'::jsonb), '{_scipionWebRuntime}',
                                          COALESCE(params::jsonb -> '_scipionWebRuntime', '{}'::jsonb) - %s)
                 WHERE "projectId" = %s AND "protocolId" = %s
                """,
                (key, int(projectId), str(protocolId)),
            )
            return
        self.db.execute(
            """
            UPDATE protocols
               SET params = jsonb_set(COALESCE(params::jsonb, '{}'::jsonb), '{_scipionWebRuntime}',
                                      COALESCE(params::jsonb -> '_scipionWebRuntime', '{}'::jsonb)
                                      || jsonb_build_object(%s::text, %s::jsonb))
             WHERE "projectId" = %s AND "protocolId" = %s
            """,
            (key, json.dumps(value), int(projectId), str(protocolId)),
        )

    def updateProtocolParamsIfCoordinatorRunId(
            self, protocolDbId: int, expectedRunId: str, params: str,
    ) -> bool:
        """Write identity only while this launch still owns the protocol row."""
        cursor = self.db.execute(
            """
            UPDATE protocols
               SET params = %s,
                   "updatedAt" = NOW()
             WHERE id = %s
               AND params->'_scipionWebRuntime'->>'coordinatorRunId' = %s
            """,
            (params, int(protocolDbId), str(expectedRunId)),
        )
        return cursor.rowcount == 1

    def updateProtocolStatusIfCoordinatorRunId(
            self, protocolDbId: int, expectedRunId: str, status: str,
    ) -> bool:
        """Write status only while this launch still owns the protocol row.

        Mirrors updateProtocolParamsIfCoordinatorRunId's compare-and-swap:
        a Stop (or any other terminal status write) that reads ownership
        and writes the new status as two separate steps leaves a race
        window where a newer relaunch could take over the row in between.
        This makes the write itself conditional on ownership, closing that
        window instead of just detecting it after the fact.
        """
        cursor = self.db.execute(
            """
            UPDATE protocols
               SET status = %s,
                   "updatedAt" = NOW()
             WHERE id = %s
               AND params->'_scipionWebRuntime'->>'coordinatorRunId' = %s
            """,
            (status, int(protocolDbId), str(expectedRunId)),
        )
        return cursor.rowcount == 1

    def updateProtocolStatusAndParamsIfCoordinatorRunId(
            self, protocolDbId: int, expectedRunId: str, status: str, params: str,
    ) -> bool:
        """Write status and params together, atomically, while still owner.

        Used when a status change also needs to record something in the
        runtime metadata (e.g. why it changed) -- writing both columns in
        one statement avoids the window a separate params-then-status (or
        status-then-params) pair of calls would leave between them.
        """
        cursor = self.db.execute(
            """
            UPDATE protocols
               SET status = %s,
                   params = %s,
                   "updatedAt" = NOW()
             WHERE id = %s
               AND params->'_scipionWebRuntime'->>'coordinatorRunId' = %s
            """,
            (status, params, int(protocolDbId), str(expectedRunId)),
        )
        return cursor.rowcount == 1

    def updateProtocol(self, protocol: Dict[str, Any]) -> None:
        """Update protocol fields dynamically."""
        updates = []
        params = []

        if "protocolClassName" in protocol and protocol["protocolClassName"] is not None:
            updates.append('"protocolClassName"=%s')
            params.append(protocol["protocolClassName"])

        if "params" in protocol and protocol["params"] is not None:
            updates.append("params=%s")
            params.append(protocol["params"])

        if "status" in protocol and protocol["status"] is not None:
            updates.append("status=%s")
            params.append(protocol["status"])

        if not updates:
            return

        params.append(protocol["id"])
        sql = f"""
            UPDATE protocols
               SET {", ".join(updates)},
                   "updatedAt" = NOW()
             WHERE "id"=%s
        """
        self.db.execute(sql, tuple(params))

    def deleteProtocol(self, projectId, protocolList: Any) -> bool:
        """Delete protocols"""
        for prot in protocolList:
            protId = prot.getObjId()
            self.db.execute(
                'DELETE FROM protocols  WHERE "protocolId" = %s AND "projectId" = %s',
                (str(protId), projectId),
            )
        return True

    def updateProtocolDependencies(self, protocolId: str, parentIds: list, childIds: list):
        query = 'UPDATE protocols SET "parentIds" = %s, "childIds" = %s, "updatedAt" = NOW() WHERE "protocolId" = %s'
        self.db.execute(query, (parentIds, childIds, protocolId))

    def deleteProjectProtocolsNotInProtocolIds(
        self,
        projectId: int,
        protocolIdsToKeep: List[str],
    ) -> int:
        keepSet = {
            str(protocolId).strip()
            for protocolId in (protocolIdsToKeep or [])
            if str(protocolId).strip()
        }

        rows = self.db.fetchAll(
            """
            SELECT id, "protocolId"
              FROM protocols
             WHERE "projectId" = %s
            """,
            (projectId,),
        )

        staleDbIds = [
            int(row["id"])
            for row in rows
            if str(row.get("protocolId", "")).strip() not in keepSet
        ]

        if not staleDbIds:
            return 0

        self.db.execute(
            """
            DELETE FROM protocols
             WHERE "projectId" = %s
               AND id = ANY(%s)
            """,
            (projectId, staleDbIds),
        )

        return len(staleDbIds)

    def resolveProtocolStepTarget(self, projectPath: str, protocolId: int) -> Optional[Dict[str, Any]]:
        return self.db.fetchOne(
            """
            SELECT p."projectId", p.id AS "protocolDbId", p."protocolId"
              FROM protocols p
              JOIN projects pr ON pr.id = p."projectId"
             WHERE p."protocolId" = %s
               AND pr.name = %s
             LIMIT 1
            """,
            (str(protocolId), str(projectPath)),
        )

    def deleteProtocolSteps(
            self,
            projectId: int,
            protocolId: int,
    ) -> int:
        cursor = self.db.execute(
            """
            DELETE FROM protocol_steps
             WHERE "projectId" = %s
               AND "protocolId" = %s
            """,
            (
                int(projectId),
                str(protocolId),
            ),
        )

        return int(
            cursor.rowcount
            or 0
        )

    def prepareProtocolStepsForContinue(
            self,
            projectId: int,
            protocolId: int,
            statusValue,
            event: str = "continue_resume",
    ) -> int:
        cursor = self.db.execute(
            """
            UPDATE protocol_steps
               SET status = %s,
                   "initTime" = NULL,
                   "endTime" = NULL,
                   "elapsedSeconds" = 0,
                   error = NULL,
                   event = %s,
                   "updatedAt" = NOW()
             WHERE "projectId" = %s
               AND "protocolId" = %s
            """,
            (
                str(statusValue),
                str(event),
                int(projectId),
                str(protocolId),
            ),
        )

        return int(cursor.rowcount or 0)

    def abortRunningProtocolSteps(
            self,
            projectId: int,
            protocolDbId: int,
            statusValue,
            errorMessage: str,
    ) -> int:
        cursor = self.db.execute(
            """
            UPDATE protocol_steps
               SET status = %s,
                   "endTime" = COALESCE(
                       "endTime",
                       NOW()
                   ),
                   error = CASE
                       WHEN error IS NULL
                            OR BTRIM(error) = ''
                       THEN %s
                       ELSE error
                   END,
                   "updatedAt" = NOW()
             WHERE "projectId" = %s
               AND "protocolDbId" = %s
               AND LOWER(status) = 'running'
            """,
            (
                str(statusValue),
                str(errorMessage),
                int(projectId),
                int(protocolDbId),
            ),
        )

        return int(cursor.rowcount or 0)

    def replaceProtocolSteps(
            self,
            projectId: int,
            protocolDbId: int,
            protocolId: int,
            steps: List[Dict[str, Any]],
            commit: bool = True,
    ) -> None:
        steps = list(steps or [])
        stepIndexes = [int(step["index"]) for step in steps]

        def replaceSteps():
            for step in steps:
                self.upsertProtocolStep(
                    projectId=projectId,
                    protocolDbId=protocolDbId,
                    protocolId=protocolId,
                    step=step,
                    commit=False,
                )

            if stepIndexes:
                self.db.execute(
                    """
                    DELETE FROM protocol_steps
                     WHERE "projectId" = %s
                       AND "protocolDbId" = %s
                       AND NOT ("stepIndex" = ANY(%s))
                    """,
                    (
                        projectId,
                        protocolDbId,
                        stepIndexes,
                    ),
                    commit=False,
                )
            else:
                self.db.execute(
                    'DELETE FROM protocol_steps WHERE "projectId" = %s AND "protocolDbId" = %s',
                    (
                        projectId,
                        protocolDbId,
                    ),
                    commit=False,
                )

        if commit:
            with self.db.transaction():
                replaceSteps()
        else:
            replaceSteps()

    def upsertProtocolStep(
            self,
            projectId: int,
            protocolDbId: int,
            protocolId: int,
            step: Dict[str, Any],
            commit: bool = True,
    ) -> None:
        statusText = str(step.get("status") or "").strip().lower()
        terminalStep = statusText in {"finished", "failed", "aborted", "interactive", "done"}
        self.db.execute(
            """
            INSERT INTO protocol_steps (
                "projectId",
                "protocolDbId",
                "protocolId",
                "stepIndex",
                "stepClassName",
                name,
                status,
                prerequisites,
                args,
                "argsText",
                "resultFiles",
                "initTime",
                "endTime",
                "elapsedSeconds",
                error,
                interactive,
                "needsGpu",
                event,
                "schemaVersion"
            )
            VALUES (
                %s, %s, %s, %s, %s,
                %s, %s, %s::jsonb,
                %s::jsonb, %s, %s::jsonb,
                %s, %s, %s, %s,
                %s, %s, %s, %s
            )
            ON CONFLICT (
                "projectId",
                "protocolDbId",
                "stepIndex"
            )
            DO UPDATE SET
                "stepClassName" =
                    EXCLUDED."stepClassName",
                name = EXCLUDED.name,
                status = EXCLUDED.status,
                prerequisites =
                    EXCLUDED.prerequisites,
                args = EXCLUDED.args,
                "argsText" =
                    EXCLUDED."argsText",
                "resultFiles" =
                    EXCLUDED."resultFiles",
                "initTime" = EXCLUDED."initTime",
                "endTime" = EXCLUDED."endTime",
                "elapsedSeconds" = COALESCE(
                    EXCLUDED."elapsedSeconds",
                    protocol_steps."elapsedSeconds"
                ),
                error = EXCLUDED.error,
                interactive =
                    EXCLUDED.interactive,
                "needsGpu" =
                    EXCLUDED."needsGpu",
                event = EXCLUDED.event,
                "schemaVersion" =
                    EXCLUDED."schemaVersion",
                "updatedAt" = NOW()
            """,
            (
                projectId,
                protocolDbId,
                str(protocolId),
                step["index"],
                step.get(
                    "stepClassName"
                ),
                step["name"],
                step["status"],
                json.dumps(
                    step.get(
                        "prerequisites"
                    )
                    or []
                ),
                json.dumps(
                    step.get("args")
                ),
                step.get(
                    "argsText"
                ),
                json.dumps(
                    step.get(
                        "resultFiles"
                    )
                ),
                step.get(
                    "initTime"
                ),
                step.get(
                    "endTime"
                ),
                step.get(
                    "elapsedSeconds"
                ),
                step.get(
                    "error"
                ),
                bool(
                    step.get(
                        "interactive"
                    )
                ),
                bool(
                    step.get(
                        "needsGpu",
                        True,
                    )
                ),
                step.get(
                    "event"
                ),
                int(
                    step.get(
                        "schemaVersion",
                        2,
                    )
                ),
            ),
            commit=commit,
        )
        if terminalStep:
            self.db.execute(
                """
                UPDATE protocol_steps
                   SET "endTime" = CASE
                           WHEN "initTime" IS NULL THEN "endTime"
                           ELSE COALESCE("endTime", CURRENT_TIMESTAMP)
                       END,
                       "elapsedSeconds" = GREATEST(
                           COALESCE("elapsedSeconds", 0.0),
                           CASE
                               WHEN "initTime" IS NULL THEN 0.0
                               ELSE GREATEST(
                                   0.0,
                                   EXTRACT(EPOCH FROM (COALESCE("endTime", CURRENT_TIMESTAMP) - "initTime"))::double precision
                               )
                           END
                       ),
                       "updatedAt" = CURRENT_TIMESTAMP
                 WHERE "projectId" = %s
                   AND "protocolDbId" = %s
                   AND "stepIndex" = %s
                """,
                (projectId, protocolDbId, step["index"]),
                commit=commit,
            )

    def getProjectProtocolRuntimeRows(
            self,
            projectId: int,
            protocolIds,
    ) -> List[Dict[str, Any]]:
        normalizedProtocolIds = []

        seen = set()

        for protocolId in (
                protocolIds
                or []
        ):
            value = str(
                protocolId
                or ""
            ).strip()

            if (
                    not value
                    or value in seen
            ):
                continue

            seen.add(
                value
            )

            normalizedProtocolIds.append(
                value
            )

        if not normalizedProtocolIds:
            return []

        return self.db.fetchAll(
            """
            SELECT
                "protocolId",
                status,
                params,
                "updatedAt"
            FROM protocols
            WHERE "projectId" = %s
              AND "protocolId" = ANY(
                  %s::text[]
              )
            ORDER BY "protocolId" ASC
            """,
            (
                projectId,
                normalizedProtocolIds,
            ),
        )

    def listProtocolSteps(
            self,
            projectId: int,
            protocolId: int,
    ) -> List[Dict[str, Any]]:
        return self.db.fetchAll(
            f"""
            SELECT
                "stepIndex" AS index,
                "stepClassName",
                name,
                status,
                prerequisites,
                args,
                "argsText",
                "resultFiles",
                "initTime",
                "endTime",
                {
                    PROTOCOL_STEP_EFFECTIVE_ELAPSED_SQL
                } AS "elapsedSeconds",
                error,
                interactive,
                "needsGpu",
                event,
                "schemaVersion",
                "updatedAt"
            FROM protocol_steps
            WHERE "projectId" = %s
              AND "protocolId" = %s
            ORDER BY "stepIndex" ASC
            """,
            (
                projectId,
                str(protocolId),
            ),
        )

    def updateProtocolStepStatus(
            self,
            projectId: int,
            protocolId: int,
            stepIndex: int,
            stepStatus: str,
    ) -> Optional[Dict[str, Any]]:
        return self.db.executeReturningOne(
            """
            UPDATE protocol_steps
               SET status = %s,
                   event = 'manual-status-update',
                   "updatedAt" = NOW()
             WHERE "projectId" = %s
               AND "protocolId" = %s
               AND "stepIndex" = %s
            RETURNING
                "stepIndex" AS index,
                "stepClassName",
                name,
                status,
                prerequisites,
                args,
                "argsText",
                "resultFiles",
                "initTime",
                "endTime",
                "elapsedSeconds",
                error,
                interactive,
                "needsGpu",
                event,
                "schemaVersion",
                "updatedAt"
            """,
            (
                stepStatus,
                projectId,
                str(protocolId),
                stepIndex,
            ),
        )

    def getProjectProtocolStepsByProtocolId(
            self,
            projectId: int,
    ) -> Dict[str, List[Dict[str, Any]]]:
        rows = self.db.fetchAll(
            f"""
            SELECT
                "protocolId",
                "stepIndex" AS "index",
                name,
                status,
                prerequisites,
                args,
                "initTime",
                "endTime",
                {
                    PROTOCOL_STEP_EFFECTIVE_ELAPSED_SQL
                } AS "elapsedSeconds",
                error,
                interactive,
                "needsGpu",
                event,
                "updatedAt"
            FROM protocol_steps
            WHERE "projectId" = %s
            ORDER BY
                "protocolId",
                "stepIndex" ASC
            """,
            (
                projectId,
            ),
        )

        result: Dict[str,  List[Dict[str, Any]],] = {}

        for row in rows:
            protocolId = str(row["protocolId"])
            step = dict(row)

            step.pop("protocolId", None,)

            result.setdefault(protocolId,  [],).append(step)

        return result

    def getProjectProtocolStepSummaryByProtocolId(
            self,
            projectId: int,
            protocolIds: Optional[List[Any]] = None,
    ) -> Dict[str, Dict[str, Any]]:
        """The steps' summary of every protocol of a project, or only of these protocols (the live ones a page
        polls: the rest of the project is not read every few seconds)."""
        onlyThese = protocolIds is not None
        rows = self.db.fetchAll(
            f"""
            WITH effective_steps AS (
                SELECT
                    "protocolId",
                    status,
                    interactive,
                    "needsGpu",
                    "updatedAt",
                    {
                        PROTOCOL_STEP_EFFECTIVE_ELAPSED_SQL
                    } AS "effectiveElapsedSeconds"
                FROM protocol_steps
                WHERE "projectId" = %s{' AND "protocolId" = ANY(%s::text[])' if onlyThese else ''}
            )
            SELECT
                "protocolId",

                COUNT(*)::int
                    AS "numberOfSteps",

                COUNT(*) FILTER (
                    WHERE LOWER(
                        COALESCE(
                            status,
                            ''
                        )
                    ) IN (
                        'finished',
                        'done'
                    )
                )::int
                    AS "stepsDone",

                COALESCE(
                    SUM(
                        "effectiveElapsedSeconds"
                    ),
                    0.0
                )::double precision
                    AS "elapsedSeconds",

                BOOL_OR(
                    interactive
                ) AS "isInteractive",

                BOOL_OR(
                    "needsGpu" AND LOWER(COALESCE(status, '')) = 'running'
                ) AS "hasRunningGpuStep",

                MAX(
                    "updatedAt"
                ) AS "updatedAt"

            FROM effective_steps
            GROUP BY "protocolId"
            ORDER BY "protocolId"
            """,
            (
                (projectId, [str(item) for item in protocolIds]) if onlyThese else (projectId,)
            ),
        )

        result: Dict[
            str,
            Dict[str, Any],
        ] = {}

        for row in rows or []:
            protocolId = str(
                row.get(
                    "protocolId"
                )
                or ""
            ).strip()

            if not protocolId:
                continue

            result[
                protocolId
            ] = {
                "numberOfSteps": int(
                    row.get(
                        "numberOfSteps"
                    )
                    or 0
                ),
                "stepsDone": int(
                    row.get(
                        "stepsDone"
                    )
                    or 0
                ),
                "elapsedSeconds": (
                    row.get(
                        "elapsedSeconds"
                    )
                ),
                "isInteractive": bool(
                    row.get(
                        "isInteractive"
                    )
                ),
                "hasRunningGpuStep": bool(row.get("hasRunningGpuStep")),
                "updatedAt": row.get(
                    "updatedAt"
                ),
            }

        return result

    # -----------------------------
    # Settings Methods
    # -----------------------------
    def getUserSettings(self, userId: int) -> Dict[str, Any]:
        # getUserSettings
        row = self.db.fetchOne(
            """
            SELECT settings
              FROM user_settings
             WHERE "userId" = %s
            """,
            (userId,),
        )
        if not row or row.get("settings") is None:
            return {}
        return row["settings"]

    def upsertUserSettings(self, userId: int, settings: Dict[str, Any]) -> Dict[str, Any]:
        # upsertUserSettings
        cur = self.db.execute(
            """
            INSERT INTO user_settings ("userId", settings, "updatedAt")
            VALUES (%s, %s::jsonb, NOW())
            ON CONFLICT ("userId")
            DO UPDATE SET
                settings = EXCLUDED.settings,
                "updatedAt" = NOW()
            RETURNING settings
            """,
            (userId, _toJsonParam(settings)),
        )
        row = cur.fetchone()
        return row["settings"] if row and row.get("settings") is not None else {}

    def getInstanceSettings(self) -> Dict[str, Any]:
        # getInstanceSettings
        row = self.db.fetchOne(
            """
            SELECT settings
              FROM instance_settings
             WHERE id = 1
            """
        )
        if not row or row.get("settings") is None:
            return {}
        return row["settings"]

    def upsertInstanceSettings(self, settings: Dict[str, Any]) -> Dict[str, Any]:
        # upsertInstanceSettings
        cur = self.db.execute(
            """
            INSERT INTO instance_settings (id, settings, "updatedAt")
            VALUES (1, %s::jsonb, NOW())
            ON CONFLICT (id)
            DO UPDATE SET
                settings = EXCLUDED.settings,
                "updatedAt" = NOW()
            RETURNING settings
            """,
            (_toJsonParam(settings),),
        )
        row = cur.fetchone()
        return row["settings"] if row and row.get("settings") is not None else {}
