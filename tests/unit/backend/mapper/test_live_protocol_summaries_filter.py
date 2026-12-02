"""Polled every few seconds while protocols run: the steps and outputs read are only those of the protocols asked
about, not the whole project's."""
from app.backend.mapper.postgresql import PostgresqlFlatMapper
from app.backend.mapper.scipion_object_mapper import ScipionObjectPostgresqlMapper
from app.backend.mapper.scipion_set_mapper import ScipionSetPostgresqlMapper


class _Db:
    def __init__(self):
        self.calls = []

    def fetchAll(self, sql, values=None):
        self.calls.append((sql, values))
        return []


def _flat(db):
    mapper = PostgresqlFlatMapper.__new__(PostgresqlFlatMapper)
    mapper.db = db
    return mapper


def test_StepSummariesOfSomeProtocols():
    db = _Db()
    _flat(db).getProjectProtocolStepSummaryByProtocolId(3, protocolIds=[60, "61"])
    sql, values = db.calls[-1]
    assert '"protocolId" = ANY(%s::text[])' in sql and values == (3, ["60", "61"])
    # Without them, the whole project as before
    _flat(db).getProjectProtocolStepSummaryByProtocolId(3)
    sql, values = db.calls[-1]
    assert "ANY(" not in sql and values == (3,)


def test_OutputSummariesOfSomeProtocols():
    db = _Db()
    ScipionSetPostgresqlMapper(db).listProjectSetOutputSummaryRows(3, protocolIds=["60"])
    ScipionObjectPostgresqlMapper(db).listProjectTreeOutputRows(3, protocolIds=["60"])
    for sql, values in db.calls:
        assert '"protocolId" = ANY(%s::text[])' in sql and values == (3, ["60"])
        assert sql.index("ANY(") < sql.index("ORDER BY")
    db.calls.clear()
    ScipionSetPostgresqlMapper(db).listProjectSetOutputSummaryRows(3)
    ScipionObjectPostgresqlMapper(db).listProjectTreeOutputRows(3)
    assert all("ANY(" not in sql and values == (3,) for sql, values in db.calls)
