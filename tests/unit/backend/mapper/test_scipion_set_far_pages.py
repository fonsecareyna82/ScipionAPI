"""Pages far down a big Set: the item at that position is found from the index alone, and the rows are read from
it, never every row before it (the metadata viewer scrolled to row 341,261 of 500,000 particles)."""
from app.backend.mapper.scipion_set_mapper import ScipionSetPostgresqlMapper


class Db:
    def __init__(self, rootSetId=None, firstAt=None, count=0):
        self.rootSetId, self.firstAt, self.count = rootSetId, firstAt, count
        self.queries = []

    def fetchOne(self, sql, params=None):
        self.queries.append((" ".join(sql.split()), params))
        if "FROM scipion_set_tables" in sql:
            return {"setId": self.rootSetId} if self.rootSetId else None
        if "OFFSET" in sql:
            return {"scipionItemId": self.firstAt} if self.firstAt else None
        if "COUNT(*)" in sql:
            return {"count": self.count}
        raise AssertionError(sql)

    def fetchAll(self, sql, params=None):
        self.queries.append((" ".join(sql.split()), params))
        return [{"scipionItemId": 1}]


def test_ARootTableReadsTheSetsItemsAndJumpsByTheIndex():
    db = Db(rootSetId=240, firstAt=341300)
    mapper = ScipionSetPostgresqlMapper(db=db)
    assert mapper.getStoredSetTableItems(tableId=77, limit=60, offset=341261) == [{"scipionItemId": 1}]
    at, rows = db.queries[1], db.queries[2]
    assert at == ('SELECT "scipionItemId" FROM scipion_set_items WHERE "setId" = %s ORDER BY "scipionItemId" ASC '
                  'LIMIT 1 OFFSET %s', (240, 341261))
    # The rows: from that item on, never through the logical tables nor an offset over whole rows
    assert "FROM scipion_set_items" in rows[0] and '"scipionItemId" >= %s' in rows[0] and "OFFSET" not in rows[0]
    assert "child_item" not in rows[0] and rows[1] == (77, 240, 341300, 60)


def test_TheFirstPageNeedsNoJumpAndPastTheEndIsEmpty():
    db = Db(rootSetId=240)
    mapper = ScipionSetPostgresqlMapper(db=db)
    mapper.getStoredSetTableItems(tableId=77, limit=60, offset=0)
    assert [query for query, _ in db.queries if "OFFSET" in query] == []
    assert mapper.getStoredSetTableItems(tableId=77, limit=60, offset=900000) == []


def test_AnotherTableKeepsItsOwnRowsAndCounts():
    db = Db(rootSetId=None, count=12)
    mapper = ScipionSetPostgresqlMapper(db=db)
    mapper.getStoredSetTableItems(tableId=78, limit=10, offset=20)
    assert "scipion_set_table_items" in db.queries[-1][0]
    assert mapper.countStoredSetTableItems(78) == 12
    assert "FROM scipion_set_table_items" in db.queries[-1][0]
    root = Db(rootSetId=240, count=523524)
    assert ScipionSetPostgresqlMapper(db=root).countStoredSetTableItems(77) == 523524
    assert root.queries[-1] == ('SELECT COUNT(*) AS count FROM scipion_set_items WHERE "setId" = %s', (240,))


def test_APlainSetPageJumpsTheSameWay():
    db = Db(firstAt=5001)
    mapper = ScipionSetPostgresqlMapper(db=db)
    mapper.getStoredSetItems(setId=12, limit=100, offset=5000)
    assert db.queries[0][1] == (12, 5000) and db.queries[1][1] == (12, 5001, 100)
