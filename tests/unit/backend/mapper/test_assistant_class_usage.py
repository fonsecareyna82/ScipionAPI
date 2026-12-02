"""How many protocols of a plugin's classes there are in all the projects."""
from app.backend.mapper.assistant_mapper import CLASS_USAGE_SQL, AssistantPostgresqlMapper


class _Db:
    def __init__(self, row):
        self.row, self.calls = row, []

    def fetchOne(self, sql, values):
        self.calls.append((sql, values))
        return self.row


def test_ClassUsageCountsEveryProject():
    db = _Db({"protocols": 7, "projects": 2, "live": 1})
    assert AssistantPostgresqlMapper(db).classUsage(["ProtGctf", "ProtGctfTs"]) == {
        "protocols": 7, "projects": 2, "live": 1}
    assert db.calls == [(CLASS_USAGE_SQL, (["ProtGctf", "ProtGctfTs"],))]


def test_NoClassesAskNothing():
    db = _Db(None)
    assert AssistantPostgresqlMapper(db).classUsage([]) == {"protocols": 0, "projects": 0, "live": 0}
    assert db.calls == []
