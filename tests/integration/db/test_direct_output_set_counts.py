"""A protocol that builds its output Set itself appends to it on later steps through the output it holds: that
output counts what was appended before, so the Set is built only once and every item takes a free id."""
from uuid import uuid4

import tomo.objects as tomoobj
from pyworkflow.object import Set
from pyworkflow.protocol import STATUS_RUNNING
from pyworkflow.protocol.protocol import Protocol

from app.backend.mapper.postgresql import PostgresqlDb, PostgresqlFlatMapper
from app.backend.mapper.postgresql_runtime_mapper import PostgresqlRuntimeMapper
from app.backend.runtime.postgresql_output_set_adapter import RuntimePostgresqlOutputSetAdapter


class DirectOutputProtocolStub(Protocol):
    """Appends one tilt series per step as the tilt-series alignment assignment does."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.setsBuilt = 0

    def getOutTsSet(self):
        outTsSet = getattr(self, "tiltSeries", None)
        if outTsSet:
            outTsSet.enableAppend()
        else:
            outTsSet = tomoobj.SetOfTiltSeries.create(self._getPath(), template="tiltseries", suffix="assigned")
            outTsSet.setSamplingRate(1.0)
            outTsSet.setStreamState(Set.STREAM_OPEN)
            outTsSet.write()
            self._defineOutputs(tiltSeries=outTsSet)
            self.setsBuilt += 1
        return outTsSet

    def registerTiltSeries(self, tsId):
        outTsSet = self.getOutTsSet()
        newTs = tomoobj.TiltSeries(tsId=tsId)
        outTsSet.append(newTs)
        for index in range(3):
            image = tomoobj.TiltImage()
            image.setLocation(index + 1, "%s.mrcs" % tsId)
            newTs.append(image)
        newTs.setAlignment2D()
        newTs.write()
        outTsSet.update(newTs)
        outTsSet.write()
        self._store()
        return newTs.getObjId()


def test_AnOutputBuiltByTheProtocolCountsWhatWasAppendedToIt(
        postgresqlIntegrationDb, postgresqlMigratedEnv, tmp_path, monkeypatch):
    flat = PostgresqlFlatMapper(postgresqlIntegrationDb)
    suffix = uuid4().hex
    userId = flat.insertUser(email="direct-output-%s@example.com" % suffix, hashedPassword="test",
                             firstName="Direct", lastName="Output", institution=None, role="user",
                             isActive=True, isVerified=True, verificationCode="test")
    projectId = flat.insertProject(ownerId=userId, name=str(tmp_path / "project"), description="Direct output",
                                   status="active")
    runDb = PostgresqlDb(dbName=postgresqlMigratedEnv["databaseName"], user=postgresqlMigratedEnv["databaseUser"],
                         password=postgresqlMigratedEnv["databasePass"], host=postgresqlMigratedEnv["postgresHost"],
                         port=postgresqlMigratedEnv["postgresPort"])
    adapter = None
    try:
        flat.saveProtocol({"info": {"protocolId": 14, "projectId": projectId,
                                    "protocolClassName": "DirectOutputProtocolStub", "status": STATUS_RUNNING},
                           "values": {}, "parentIds": [], "childIds": []})
        monkeypatch.setattr(PostgresqlRuntimeMapper, "_resolveProtocolClass",
                            lambda self, name: DirectOutputProtocolStub)
        runtimeMapper = PostgresqlRuntimeMapper(flatMapper=PostgresqlFlatMapper(runDb), projectId=projectId,
                                                dictClasses={"DirectOutputProtocolStub": DirectOutputProtocolStub})
        protocol = runtimeMapper.selectRuntimeProtocolById(14)
        protocol.mapper = runtimeMapper
        workingDir = tmp_path / "project" / "Runs" / "000014_DirectOutputProtocolStub"
        workingDir.mkdir(parents=True)
        protocol.workingDir.set(str(workingDir))
        adapter = RuntimePostgresqlOutputSetAdapter(runtimeMapper=runtimeMapper, projectId=projectId,
                                                    protocol=protocol)
        adapter.install()

        ids = [protocol.registerTiltSeries(tsId) for tsId in ("TS_1", "TS_2", "TS_3")]

        assert ids == [1, 2, 3]
        assert protocol.setsBuilt == 1
        assert protocol.tiltSeries.getSize() == 3
        assert [ts.getTsId() for ts in protocol.tiltSeries] == ["TS_1", "TS_2", "TS_3"]
    finally:
        if adapter is not None:
            adapter.uninstall()
        runDb.close()
        flat.deleteProject(projectId=projectId, ownerId=userId)
        postgresqlIntegrationDb.execute("DELETE FROM users WHERE id = %s", (userId,))
