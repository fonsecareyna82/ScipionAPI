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

import importlib
import numpy as np

import pytest


class FakeDb:
    def __init__(self, countsByTableId=None):
        self.countsByTableId = countsByTableId or {}
        self.fetchOneCalls = []

    def fetchOne(self, sql, params=None):
        self.fetchOneCalls.append(
            {
                "sql": sql,
                "params": params,
            }
        )

        tableId = None
        if params:
            try:
                tableId = int(params[0])
            except Exception:
                tableId = None

        return {"count": self.countsByTableId.get(tableId, 0)}


class FakeSetMapper:
    def __init__(
        self,
        storedSet,
        logicalTables=None,
        columnsByTableId=None,
        itemsByTableId=None,
    ):
        self.storedSet = storedSet
        self.logicalTables = logicalTables or []
        self.columnsByTableId = columnsByTableId or {}
        self.itemsByTableId = itemsByTableId or {}
        self.getStoredSetCalls = []
        self.listStoredSetTablesCalls = []
        self.getStoredSetTableColumnsCalls = []
        self.getStoredSetTableItemsCalls = []

    def getStoredSet(self, projectId, protocolDbId, outputName, limit=None, offset=0):
        self.getStoredSetCalls.append(
            {
                "projectId": projectId,
                "protocolDbId": protocolDbId,
                "outputName": outputName,
                "limit": limit,
                "offset": offset,
            }
        )

        storedSet = dict(self.storedSet)
        items = list(storedSet.get("items") or [])
        start = max(0, int(offset or 0))

        if limit is None:
            storedSet["items"] = items[start:]
        else:
            storedSet["items"] = items[start:start + int(limit)]

        return storedSet

    def listStoredSetTables(self, setId):
        self.listStoredSetTablesCalls.append(setId)
        return list(self.logicalTables)

    def getStoredSetTableColumns(self, tableId):
        self.getStoredSetTableColumnsCalls.append(tableId)
        return list(self.columnsByTableId.get(int(tableId), []))

    def getStoredSetTableItems(self, tableId, limit=None, offset=0):
        self.getStoredSetTableItemsCalls.append(
            {
                "tableId": tableId,
                "limit": limit,
                "offset": offset,
            }
        )

        items = list(self.itemsByTableId.get(int(tableId), []))
        start = max(0, int(offset or 0))

        if limit is None:
            return items[start:]

        return items[start:start + int(limit)]


class FakeObjectManager:
    def __init__(self, hiddenLabels=None):
        self.hiddenLabels = set(hiddenLabels or [])

    def isLabelVisible(self, label):
        return label not in self.hiddenLabels


@pytest.fixture
def postgresqlDaoModule(authTestEnv):
    return importlib.import_module("app.backend.viewers.postgresql_dao")


def _makeStoredSet(setClassName="SetOfClasses3D", itemClassName="Class3D"):
    return {
        "id": 100,
        "setClassName": setClassName,
        "itemClassName": itemClassName,
        "columns": [
            {
                "labelProperty": "score",
                "position": 0,
                "className": "Float",
            },
        ],
        "items": [
            {
                "id": 1,
                "scipionItemId": 1,
                "enabled": True,
                "values": {
                    "score": 0.5,
                },
            },
            {
                "id": 2,
                "scipionItemId": 2,
                "enabled": True,
                "values": {
                    "score": 0.7,
                },
            },
        ],
        "properties": {
            "boxSize": 128,
            "itemsCount": 2,
        },
        "setProperties": [
            {
                "key": "samplingRate",
                "value": 1.25,
            },
        ],
    }


def _makeLogicalTables(rootItemClassName="Class3D", childItemClassName="Particle"):
    return [
        {
            "id": 1001,
            "name": "objects",
            "alias": "Root objects",
            "itemClassName": rootItemClassName,
        },
        {
            "id": 1002,
            "name": "Class001_Objects",
            "alias": "Class001 objects",
            "itemClassName": childItemClassName,
        },
    ]


def _makeColumnsByTableId():
    return {
        1001: [
            {
                "labelProperty": "score",
                "position": 0,
                "className": "Float",
            },
        ],
        1002: [
            {
                "labelProperty": "particleId",
                "position": 0,
                "className": "Integer",
            },
        ],
    }


def _makeItemsByTableId():
    return {
        1001: [
            {
                "id": 1,
                "scipionItemId": 1,
                "enabled": True,
                "values": {
                    "score": 0.5,
                },
            },
        ],
        1002: [
            {
                "id": 11,
                "scipionItemId": 11,
                "enabled": True,
                "values": {
                    "particleId": 101,
                },
            },
        ],
    }


def _buildDao(postgresqlDaoModule, monkeypatch, setMapper, db=None):
    db = db or FakeDb(countsByTableId={1001: 1, 1002: 1})
    monkeypatch.setattr(
        postgresqlDaoModule,
        "ScipionSetPostgresqlMapper",
        lambda dbConnection: setMapper,
    )

    return postgresqlDaoModule.PostgresqlDAO(
        db=db,
        projectId=1,
        protocolId=10,
        outputName="outputClasses",
    )


def _buildLogicalDao(
    postgresqlDaoModule,
    monkeypatch,
    setClassName="SetOfClasses3D",
    rootItemClassName="Class3D",
    childItemClassName="Particle",
):
    storedSet = _makeStoredSet(
        setClassName=setClassName,
        itemClassName=rootItemClassName,
    )
    logicalTables = _makeLogicalTables(
        rootItemClassName=rootItemClassName,
        childItemClassName=childItemClassName,
    )
    setMapper = FakeSetMapper(
        storedSet=storedSet,
        logicalTables=logicalTables,
        columnsByTableId=_makeColumnsByTableId(),
        itemsByTableId=_makeItemsByTableId(),
    )
    dao = _buildDao(postgresqlDaoModule, monkeypatch, setMapper)

    return dao, setMapper


def _getActionNames(table):
    return [
        action.getName()
        for action in table.getActions()
    ]


def test_GetTablesAddsPropertiesTable(postgresqlDaoModule, monkeypatch):
    dao, _setMapper = _buildLogicalDao(postgresqlDaoModule, monkeypatch)

    tables = dao.getTables()

    assert set(tables.keys()) == {"objects", "Class001_Objects", "Properties"}
    assert tables["Properties"].getAlias() == "Properties"
    assert dao._useLogicalTables is True
    assert dao._objectsType["Class3D"] == "SetOfClasses3D"
    assert dao._objectsType["Particle"] == "SetOfParticles"


def test_GetPropertiesTableRowsIncludesSelfAndSize(postgresqlDaoModule, monkeypatch):
    dao, _setMapper = _buildLogicalDao(postgresqlDaoModule, monkeypatch)
    dao.getTables()

    rowsByKey = {
        row["key"]: row["value"]
        for row in dao._getPropertiesRows()
    }

    assert rowsByKey["self"] == "SetOfClasses3D"
    assert rowsByKey["_size"] == "2"
    assert rowsByKey["samplingRate"] == "1.25"
    assert rowsByKey["boxSize"] == "128"


def test_GetPropertiesTableHasNoActions(postgresqlDaoModule, monkeypatch):
    dao, _setMapper = _buildLogicalDao(postgresqlDaoModule, monkeypatch)
    table = dao.getTables()["Properties"]

    dao.fillTable(table, FakeObjectManager())

    assert _getActionNames(table) == []


def test_GenerateTableActionsAddsParticleAction(postgresqlDaoModule, monkeypatch):
    dao, _setMapper = _buildLogicalDao(postgresqlDaoModule, monkeypatch)
    table = dao.getTables()["Class001_Objects"]

    dao.fillTable(table, FakeObjectManager())

    assert _getActionNames(table) == ["Particle"]


def test_GenerateTableActionsAddsRelionPseudoSubtomogramAction(
    postgresqlDaoModule,
    monkeypatch,
):
    storedSet = _makeStoredSet(
        setClassName="RelionSetOfPseudoSubtomograms",
        itemClassName="RelionPSubtomogram",
    )
    setMapper = FakeSetMapper(storedSet=storedSet)
    dao = _buildDao(postgresqlDaoModule, monkeypatch, setMapper)

    table = dao.getTables()["objects"]
    dao.fillTable(table, FakeObjectManager())

    assert dao._objectsType["RelionPSubtomogram"] == "RelionSetOfPseudoSubtomograms"
    assert _getActionNames(table) == ["RelionPSubtomogram"]


def test_GenerateTableActionsAddsVolumesForClass3D(postgresqlDaoModule, monkeypatch):
    dao, _setMapper = _buildLogicalDao(
        postgresqlDaoModule,
        monkeypatch,
        setClassName="SetOfClasses3D",
        rootItemClassName="Class3D",
        childItemClassName="Particle",
    )
    table = dao.getTables()["objects"]

    dao.fillTable(table, FakeObjectManager())

    actionNames = _getActionNames(table)
    assert "Class3D" in actionNames
    assert "Particle" in actionNames
    assert "Volumes" in actionNames


def test_GenerateTableActionsAddsAveragesForClass2D(postgresqlDaoModule, monkeypatch):
    dao, _setMapper = _buildLogicalDao(
        postgresqlDaoModule,
        monkeypatch,
        setClassName="SetOfClasses2D",
        rootItemClassName="Class2D",
        childItemClassName="Particle",
    )
    table = dao.getTables()["objects"]

    dao.fillTable(table, FakeObjectManager())

    actionNames = _getActionNames(table)
    assert "Class2D" in actionNames
    assert "Particle" in actionNames
    assert "Averages" in actionNames


def test_GetTableWithAdditionalInfoReturnsCompatibilityTuple(postgresqlDaoModule, monkeypatch):
    dao, _setMapper = _buildLogicalDao(postgresqlDaoModule, monkeypatch)

    table, displayColumns = dao.getTableWithAdditionalInfo()

    assert table is None
    assert displayColumns == postgresqlDaoModule.ADITIONAL_INFO_DISPLAY_COLUMN_LIST
    assert displayColumns == ["_size", "id"]


def test_PostgresqlDaoNormalizesTypedStringsFromDatabase(postgresqlDaoModule):
    dao = object.__new__(postgresqlDaoModule.PostgresqlDAO)

    matrixText = (
        "[[    1.       0.       0.   -2275.2 ]\n"
        " [    0.       1.       0.   -1616.34]\n"
        " [    0.       0.       1.       0.  ]\n"
        " [    0.       0.       0.       1.  ]]"
    )

    item = {
        "id": 1,
        "enabled": "False",
        "values": {
            "flag": "False",
            "score": "3.5",
            "count": "7",
            "transform_matrix": matrixText,
        },
    }

    columns = [
        {
            "labelProperty": "flag",
            "position": 0,
            "className": "Boolean",
        },
        {
            "labelProperty": "score",
            "position": 1,
            "className": "Float",
        },
        {
            "labelProperty": "count",
            "position": 2,
            "className": "Integer",
        },
        {
            "labelProperty": "transform_matrix",
            "position": 3,
            "className": "Matrix",
        },
    ]

    row = dao._itemToRow(item, columns)

    assert row["enabled"] is False
    assert row["flag"] is False
    assert row["score"] == pytest.approx(3.5)
    assert row["count"] == 7

    assert isinstance(row["transform_matrix"], np.ndarray)
    assert row["transform_matrix"].shape == (4, 4)
    assert row["transform_matrix"][0, 3] == pytest.approx(-2275.2)
    assert row["transform_matrix"][1, 3] == pytest.approx(-1616.34)


def test_PostgresqlDaoParsesJsonMatrixString(postgresqlDaoModule):
    dao = object.__new__(postgresqlDaoModule.PostgresqlDAO)

    matrix = dao._normalizeValue(
        "transform_matrix",
        "[[1, 0, 0, -1.5], [0, 1, 0, 2.5], [0, 0, 1, 0], [0, 0, 0, 1]]",
        {"className": "Matrix"},
    )

    assert isinstance(matrix, np.ndarray)
    assert matrix.shape == (4, 4)
    assert matrix[0, 3] == pytest.approx(-1.5)
    assert matrix[1, 3] == pytest.approx(2.5)


def test_PostgresqlDaoDoesNotUseEvalForMatrixStrings(postgresqlDaoModule):
    dao = object.__new__(postgresqlDaoModule.PostgresqlDAO)

    matrix = dao._toNumpyMatrix("__import__('os').system('echo unsafe')")

    assert isinstance(matrix, np.ndarray)
    assert matrix.size == 0

@pytest.mark.parametrize("logical", [False, True])
@pytest.mark.parametrize("orderBy,asc", [("score", True), ("score", False), ("id", False), ("enabled", True)])
def test_ScalarSortingSortsOnceAndReadsOnlyTheRowsOfEachWindow(postgresqlDaoModule, monkeypatch, logical, orderBy, asc):
    postgresqlDaoModule._SORTED_ORDER_CACHE.clear()
    if logical:
        dao, mapper = _buildLogicalDao(postgresqlDaoModule, monkeypatch)
    else:
        mapper = FakeSetMapper(_makeStoredSet())
        dao = _buildDao(postgresqlDaoModule, monkeypatch, mapper)
    dao.getTables()
    calls = []
    # The order PostgreSQL gives: item 1000 first, then 999...
    order = list(range(1000, 800, -1))

    def fetchAll(sql, params):
        calls.append((sql, params))
        if "ORDER BY" in sql:
            return [{"scipionItemId": itemId} for itemId in order]
        return [{"scipionItemId": itemId, "enabled": True, "values": {"score": str(itemId / 10)}}
                for itemId in reversed(params[-1])]
    monkeypatch.setattr(dao.db, "fetchAll", fetchAll, raising=False)

    result = dao._getRows("objects", 120, 60, orderBy, asc)
    again = dao._getRows("objects", 180, 10, orderBy, asc)

    # The window in the order sorted, whatever order its rows come back in
    assert [row["id"] for row in result] == order[120:180]
    assert [row["id"] for row in again] == order[180:190]
    sorted_ = [sql for sql, _ in calls if "ORDER BY" in sql]
    assert len(sorted_) == 1 and "NULLS LAST" in sorted_[0] and "LIMIT" not in sorted_[0]
    assert ('"tableId" = %s' if logical else '"setId" = %s') in sorted_[0]
    windows = [params for sql, params in calls if "ANY(%s)" in sql]
    assert [list(params[-1]) for params in windows] == [order[120:180], order[180:190]]
    assert all(call["limit"] == 0 for call in mapper.getStoredSetCalls)
    assert not mapper.getStoredSetTableItemsCalls
    postgresqlDaoModule._SORTED_ORDER_CACHE.clear()


def test_ASortedOrderIsSortedAgainOnceTheSetIsWrittenAgain(postgresqlDaoModule, monkeypatch):
    postgresqlDaoModule._SORTED_ORDER_CACHE.clear()
    mapper = FakeSetMapper(_makeStoredSet())
    dao = _buildDao(postgresqlDaoModule, monkeypatch, mapper)
    dao.getTables()
    sorts = []

    def fetchAll(sql, params):
        if "ORDER BY" in sql:
            sorts.append(sql)
            return [{"scipionItemId": 1}]
        return [{"scipionItemId": 1, "enabled": True, "values": {"score": "1"}}]
    monkeypatch.setattr(dao.db, "fetchAll", fetchAll, raising=False)

    dao._getRows("objects", 0, 10, "score", True)
    dao._getRows("objects", 0, 10, "score", True)
    dao._getStoredSetHeader()["updatedAt"] = "written again"
    dao._getRows("objects", 0, 10, "score", True)

    assert len(sorts) == 2
    postgresqlDaoModule._SORTED_ORDER_CACHE.clear()


def test_SortPropertyNamesAreBoundParameters(postgresqlDaoModule, monkeypatch):
    dao, _ = _buildLogicalDao(postgresqlDaoModule, monkeypatch)
    dao.getTables()
    label = "score'); DROP TABLE users; --"
    dao._tableColumns["objects"] = [{"labelProperty": label, "className": "Float"}]
    calls = []
    monkeypatch.setattr(dao.db, "fetchAll", lambda sql, params: calls.append((sql, params)) or [], raising=False)
    assert dao._getRows("objects", 0, 10, label, True) == []
    sql, params = calls[0]
    assert label not in sql
    assert params[0] == label


@pytest.mark.parametrize("tableName,scopeId", [("objects", 1001), ("Class001_Objects", 1002)])
def test_ImageLookupUsesSparseIdWithinItsLogicalTable(postgresqlDaoModule, monkeypatch, tableName, scopeId):
    dao, mapper = _buildLogicalDao(postgresqlDaoModule, monkeypatch)
    dao.getTables()
    calls = []
    def fetchOne(sql, params):
        calls.append((sql, params))
        return {"scipionItemId": 901, "values": {}}
    monkeypatch.setattr(dao.db, "fetchOne", fetchOne)
    assert dao.getTableRowById(tableName, 901)["id"] == 901
    assert calls[0][1] == (scopeId, 901)
    assert '"scipionItemId" = %s' in calls[0][0]
    assert not mapper.getStoredSetTableItemsCalls


@pytest.mark.parametrize(
    "orderBy,asc",
    [
        ("score", True),
        ("score", False),
        ("id", False),
        ("enabled", True),
    ],
)
def test_RowPositionUsesRequestedMetadataOrder(
        postgresqlDaoModule,
        monkeypatch,
        orderBy,
        asc,
):
    dao, _ = _buildLogicalDao(
        postgresqlDaoModule,
        monkeypatch,
    )

    dao.getTables()

    calls = []

    def fetchOne(sql, params):
        calls.append((sql, params))
        return {
            "row_index": 37,
        }

    monkeypatch.setattr(
        dao.db,
        "fetchOne",
        fetchOne,
    )

    result = dao.getTableRowPosition(
        "objects",
        901,
        orderBy,
        asc,
    )

    assert result == 37
    assert len(calls) == 1

    sql, params = calls[0]

    assert "ROW_NUMBER() OVER" in sql
    assert '"scipionItemId" = %s' in sql
    assert "NULLS LAST" in sql
    assert params[-1] == 901

    if orderBy == "score":
        assert params[0] == "score"


def test_RowPositionReturnsNoneWhenItemDoesNotExist(
        postgresqlDaoModule,
        monkeypatch,
):
    dao, _ = _buildLogicalDao(
        postgresqlDaoModule,
        monkeypatch,
    )

    dao.getTables()

    monkeypatch.setattr(
        dao.db,
        "fetchOne",
        lambda *_args, **_kwargs: None,
    )

    result = dao.getTableRowPosition(
        "objects",
        901,
        "id",
        True,
    )

    assert result is None




def test_TheOrderedRowIdsOfATableAreTheSortedOrderTheWindowsUse(postgresqlDaoModule, monkeypatch):
    postgresqlDaoModule._SORTED_ORDER_CACHE.clear()
    mapper = FakeSetMapper(_makeStoredSet())
    dao = _buildDao(postgresqlDaoModule, monkeypatch, mapper)
    dao.getTables()
    order = list(range(500, 0, -1))
    sorts = []

    def fetchAll(sql, params):
        if "ORDER BY" in sql:
            sorts.append(sql)
            return [{"scipionItemId": itemId} for itemId in order]
        return [{"scipionItemId": itemId, "enabled": True, "values": {"score": str(itemId)}} for itemId in params[-1]]
    monkeypatch.setattr(dao.db, "fetchAll", fetchAll, raising=False)

    # A selection's ids and a window of rows share one sort
    assert dao.getOrderedRowIds("objects", "score", False) == order
    assert [row["id"] for row in dao._getRows("objects", 10, 5, "score", False)] == order[10:15]
    assert len(sorts) == 1
    # By id (no column) as well; the properties table has no item ids
    assert dao.getOrderedRowIds("objects", None, True) == order
    assert dao.getOrderedRowIds(postgresqlDaoModule.PROPERTIES_TABLE, None, True) is None
    postgresqlDaoModule._SORTED_ORDER_CACHE.clear()


def test_AMatrixOrAListIsNeverSorted(postgresqlDaoModule, monkeypatch):
    dao = object.__new__(postgresqlDaoModule.PostgresqlDAO)
    assert dao._isUnsortableColumn("_transform._matrix", None)
    assert dao._isUnsortableColumn("shifts", {"className": "CsvList"})
    assert dao._isUnsortableColumn("anything", {"className": "Matrix"})
    assert dao._isUnsortableColumn("value", None, np.eye(4))
    assert not dao._isUnsortableColumn("_defocusU", {"className": "Float"}, 12000.5)
    assert not dao._isUnsortableColumn("label", {"className": "String"}, "good")


def test_SortingByAMatrixKeepsTheSetsOrderWithoutReadingItAll(postgresqlDaoModule, monkeypatch):
    postgresqlDaoModule._SORTED_ORDER_CACHE.clear()
    mapper = FakeSetMapper(_makeStoredSet())
    dao = _buildDao(postgresqlDaoModule, monkeypatch, mapper)
    dao.getTables()
    monkeypatch.setattr(dao, "_getColumnsForTable", lambda tableName: [
        {"labelProperty": "_transform._matrix", "className": "Matrix"}])
    monkeypatch.setattr(dao.db, "fetchAll", lambda *args: (_ for _ in ()).throw(AssertionError("no sort")),
                        raising=False)
    mapper.getStoredSetCalls.clear()

    dao._getRows("objects", 120, 60, "_transform._matrix", False)

    # One page read in the Set's own order, never the whole Set
    assert mapper.getStoredSetCalls and all(call["limit"] == 60 for call in mapper.getStoredSetCalls)


def test_AMatrixColumnReachesTheViewerAsNotSortable(postgresqlDaoModule, monkeypatch):
    stored = _makeStoredSet()
    stored["columns"].append({"labelProperty": "_transform._matrix", "position": 1, "className": "Matrix"})
    for item in stored["items"]:
        item["values"]["_transform._matrix"] = "[[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0], [0, 0, 0, 1]]"
    dao = _buildDao(postgresqlDaoModule, monkeypatch, FakeSetMapper(stored))
    tables = dao.getTables()
    table = tables["objects"] if isinstance(tables, dict) else next(t for t in tables if t.getName() == "objects")
    dao.fillTable(table, FakeObjectManager())
    columns = {column.getName(): column for column in table.getColumns()}
    assert columns["score"].canSort() is True and columns["_transform._matrix"].canSort() is False
    # Still a stored column: the viewer's pages read its value from each row instead of calculating it (marking
    # it unsortable there broke every page with "1-dimensional array given")
    assert columns["_transform._matrix"].isSorteable() is True


def test_ATablesRowsAreCountedOnceWhileItsSetIsUnchanged(postgresqlDaoModule, monkeypatch):
    postgresqlDaoModule._ROW_COUNT_CACHE.clear()
    counted = []
    mapper = None

    def build():
        dao, setMapper = _buildLogicalDao(postgresqlDaoModule, monkeypatch)
        setMapper.countStoredSetTableItems = lambda tableId: counted.append(tableId) or 523524
        dao.getTables()
        return dao

    # Every page of the viewer opens the table again (a new reader each request): counted only once
    assert build().getTableRowCount("objects") == 523524
    assert build().getTableRowCount("objects") == 523524
    assert len(counted) == 1
    # Written again (a streaming protocol added items): counted again
    dao = build()
    dao._getStoredSetHeader()["updatedAt"] = "written again"
    assert dao.getTableRowCount("objects") == 523524 and len(counted) == 2
    postgresqlDaoModule._ROW_COUNT_CACHE.clear()
