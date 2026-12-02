"""Whether an input's output exists is known without counting its rows: on a big Set (523,000 particles) the
counts took ~10 s each time a protocol's form was opened."""
from app.backend.runtime.protocol_graph_repository import ProtocolGraphRepository


class _Db:
    def __init__(self):
        self.sqls = []

    def fetchOne(self, sql, values=None):
        self.sqls.append(sql)
        if "UNION ALL" in sql:
            return {"kind": "set", "setId": 40, "objectId": "7", "runtimeObjectId": "123", "outputName": "outputParticles",
                    "className": "SetOfParticles", "itemClassName": "Particle", "value": None,
                    "properties": {"_size": 523520}}
        return {"count": 523520}


class _Mapper:
    def __init__(self):
        self.db = _Db()


def test_ExistsWithoutCounting():
    mapper = _Mapper()
    info = ProtocolGraphRepository().getPostgresqlRuntimeOutputInfo(mapper, 3, 54, "outputParticles", countItems=False)
    assert info["exists"] and info["runtimeObjectId"] == "123" and info["itemsCount"] == 523520
    assert not any("COUNT(" in sql for sql in mapper.db.sqls)


def test_CountedByDefault():
    mapper = _Mapper()
    info = ProtocolGraphRepository().getPostgresqlRuntimeOutputInfo(mapper, 3, 54, "outputParticles")
    assert info["exists"] and sum("COUNT(" in sql for sql in mapper.db.sqls) == 3
