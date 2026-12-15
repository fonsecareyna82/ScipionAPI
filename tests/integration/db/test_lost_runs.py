"""The queries of the watch for protocols left running after their process ended, against the migrated database."""
import json
import time
from uuid import uuid4

import pytest

from app.backend.api.services.lost_runs_watch import REASON, LostRunsWatch
from app.backend.mapper.compute_usage_mapper import ComputeUsagePostgresqlMapper
from app.backend.mapper.lost_runs_mapper import LostRunsPostgresqlMapper
from app.backend.mapper.postgresql import PostgresqlFlatMapper


@pytest.fixture
def lab(postgresqlIntegrationDb, postgresqlMigratedEnv):
    db = postgresqlIntegrationDb
    flat = PostgresqlFlatMapper(db)
    userId = flat.insertUser(email="lost-%s@example.com" % uuid4().hex, hashedPassword="test", firstName="Ana",
                             lastName="Test", institution=None, role="user", isActive=True, isVerified=True,
                             verificationCode="")
    projectId = flat.insertProject(ownerId=userId, name="/tmp/lost-%s/PHP_Apo" % uuid4().hex, description="",
                                   status="active")

    def protocol(protocolId, status, runtime):
        db.execute('INSERT INTO protocols ("protocolId", "projectId", "protocolClassName", params, status) '
                   "VALUES (%s, %s, %s, %s::jsonb, %s)",
                   (str(protocolId), projectId, "ProtGctf", json.dumps({"_scipionWebRuntime": runtime}), status))

    try:
        yield db, flat, userId, projectId, protocol
    finally:
        db.execute('DELETE FROM protocol_runs WHERE "projectId" = %s', (projectId,))
        db.execute('DELETE FROM projects WHERE id = %s', (projectId,))
        db.execute('DELETE FROM users WHERE id = %s', (userId,))


def _runtime(heartbeatAgo, runId="run-1", pid=999999):
    return {"coordinatorRunId": runId, "coordinatorHeartbeatAt": time.time() - heartbeatAgo, "hostname": "here",
            "pid": pid}


def test_OnlyRunningProtocolsWhoseHeartbeatStoppedAreSilent(lab):
    db, _, _, projectId, protocol = lab
    protocol(13, "running", _runtime(600))
    protocol(14, "running", _runtime(30))
    protocol(15, "failed", _runtime(600))
    protocol(16, "scheduled", _runtime(600))
    protocol(17, "running", {"coordinatorRunId": "run-1"})

    silent = [row for row in LostRunsPostgresqlMapper(db).silentRuns(300) if row["projectId"] == projectId]

    assert [row["protocolId"] for row in silent] == ["13"]
    assert 590 < silent[0]["silentSeconds"] < 700
    assert silent[0]["runtime"]["coordinatorRunId"] == "run-1"


def test_AProtocolLeftRunningEndsFailedWithItsStepsAndRun(lab):
    db, flat, userId, projectId, protocol = lab
    protocol(13, "running", _runtime(600))
    row = flat.getProjectProtocolByProtocolId(projectId=projectId, protocolId=13)
    db.execute('INSERT INTO protocol_steps ("projectId", "protocolDbId", "protocolId", "stepIndex", name, status) '
               "VALUES (%s, %s, %s, %s, %s, %s)", (projectId, row["id"], "13", 1, "ctfStep", "running"))
    runs = ComputeUsagePostgresqlMapper(db)
    computeRunId = runs.startRun({"projectId": projectId, "projectPath": "/x", "protocolId": "13",
                                  "protocolClassName": "ProtGctf", "protocolLabel": None, "userId": userId,
                                  "executionId": None, "coordinatorRunId": "run-1", "host": "here", "queueName": None,
                                  "queueJobId": None, "gpus": 1, "gpuIds": "0", "threads": 1, "mpi": 1,
                                  "streaming": True, "pid": 999999})
    watch = LostRunsWatch(hostname="here", isAlive=lambda pid: False)

    watch.checkOnce(flat)
    marked = [item for item in watch.checkOnce(flat) if item["projectId"] == projectId]

    assert marked == [{"projectId": projectId, "protocolId": "13", "host": "here"}]
    assert flat.getProjectProtocolByProtocolId(projectId=projectId, protocolId=13)["status"] == "failed"
    step = db.fetchOne('SELECT status, error FROM protocol_steps WHERE "protocolDbId" = %s', (row["id"],))
    assert (step["status"], step["error"]) == ("failed", REASON)
    ended = db.fetchOne('SELECT status, "endedAt" FROM protocol_runs WHERE id = %s', (computeRunId,))
    assert ended["status"] == "failed" and ended["endedAt"] is not None
