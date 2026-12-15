"""Protocols left running after their process ended are marked failed, never a live one nor a newer launch."""
import pytest

from app.backend.api.services import lost_runs_watch
from app.backend.api.services.lost_runs_watch import REASON, SILENT_SECONDS_ELSEWHERE, LostRunsWatch
from app.backend.runtime.protocol_status_sync_service import StaleCoordinatorRunError


class FakeDb:
    def __init__(self):
        self.silent = []
        self.openRuns = {}
        self.ended = []

    def close(self):
        pass


class FakeMapper:
    def __init__(self):
        self.db = FakeDb()
        self.abortedSteps = []

    def abortRunningProtocolSteps(self, projectId, protocolDbId, statusValue, errorMessage):
        self.abortedSteps.append((projectId, protocolDbId, statusValue, errorMessage))
        return 1


@pytest.fixture
def world(monkeypatch):
    mapper = FakeMapper()
    failed, told = [], []

    class Lost:
        def __init__(self, db):
            self.db = db

        def silentRuns(self, silentSeconds):
            return list(self.db.silent)

        def openRunsOf(self, projectId, protocolId):
            return self.db.openRuns.get((projectId, protocolId), [])

    class Status:
        def markProtocolPresumedFailed(self, mapper, projectId, protocolId, expectedCoordinatorRunId, reason):
            if expectedCoordinatorRunId == "relaunched":
                raise StaleCoordinatorRunError("owned by a newer launch")
            failed.append((projectId, protocolId, reason))

    class Usage:
        def __init__(self, db):
            self.db = db

        def endRun(self, runId, status):
            self.db.ended.append((runId, status))

    from app.backend.api.services import notify_events
    from app.backend.mapper import compute_usage_mapper, lost_runs_mapper
    from app.backend.runtime import protocol_status_sync_service

    monkeypatch.setattr(lost_runs_mapper, "LostRunsPostgresqlMapper", Lost)
    monkeypatch.setattr(protocol_status_sync_service, "RuntimeProtocolStatusSyncService", Status)
    monkeypatch.setattr(compute_usage_mapper, "ComputeUsagePostgresqlMapper", Usage)
    monkeypatch.setattr(notify_events, "runEnded", lambda db, runId, status: told.append((runId, status)))
    return mapper, failed, told


def _row(protocolId="13", host="here", pid=4321, heartbeat=1000.0, runId="run-1", silent=400.0):
    return {"protocolDbId": 90 + int(protocolId), "projectId": 7, "protocolId": protocolId, "silentSeconds": silent,
            "runtime": {"hostname": host, "pid": pid, "coordinatorRunId": runId, "coordinatorHeartbeatAt": heartbeat}}


def test_AProtocolWhoseProcessEndedIsMarkedFailedOnTheNextRound(world):
    mapper, failed, told = world
    mapper.db.silent = [_row()]
    mapper.db.openRuns = {(7, "13"): [55]}
    watch = LostRunsWatch(hostname="here", isAlive=lambda pid: False)

    # The first round only suspects it: the database or the API may just have come back
    assert watch.checkOnce(mapper) == []
    assert watch.checkOnce(mapper) == [{"projectId": 7, "protocolId": "13", "host": "here"}]
    assert failed == [(7, "13", REASON)]
    assert mapper.abortedSteps[0][1:] == (103, "failed", REASON)
    assert mapper.db.ended == [(55, "failed")] and told == [(55, "failed")]
    # Done with it
    mapper.db.silent = []
    assert watch.checkOnce(mapper) == []


def test_AProtocolWhoseHeartbeatCameBackIsLeftAlone(world):
    mapper, failed, _ = world
    watch = LostRunsWatch(hostname="here", isAlive=lambda pid: False)
    mapper.db.silent = [_row(heartbeat=1000.0)]
    watch.checkOnce(mapper)
    mapper.db.silent = [_row(heartbeat=1060.0)]

    assert watch.checkOnce(mapper) == []
    assert failed == []


def test_AProcessOfThisMachineThatStillRunsIsLeftAlone(world):
    mapper, failed, _ = world
    mapper.db.silent = [_row()]
    watch = LostRunsWatch(hostname="here", isAlive=lambda pid: pid == 4321)

    for _ in range(3):
        assert watch.checkOnce(mapper) == []
    assert failed == []


def test_AProcessOfAnotherMachineMustBeSilentLonger(world):
    mapper, failed, _ = world
    watch = LostRunsWatch(hostname="here", isAlive=lambda pid: pytest.fail("cannot be asked from here"))
    mapper.db.silent = [_row(host="node2", silent=400.0)]
    watch.checkOnce(mapper)
    assert watch.checkOnce(mapper) == []

    mapper.db.silent = [_row(host="node2", silent=SILENT_SECONDS_ELSEWHERE + 1)]
    assert watch.checkOnce(mapper) == [{"projectId": 7, "protocolId": "13", "host": "node2"}]


def test_ANewerLaunchIsNeverTouched(world):
    mapper, failed, _ = world
    mapper.db.silent = [_row(runId="relaunched")]
    watch = LostRunsWatch(hostname="here", isAlive=lambda pid: False)
    watch.checkOnce(mapper)

    assert watch.checkOnce(mapper) == []
    assert failed == [] and mapper.abortedSteps == []
    assert watch.suspects == {}


def test_ARunWithoutOwnerIsNotGuessedAt(world):
    mapper, failed, _ = world
    mapper.db.silent = [_row(runId="")]
    watch = LostRunsWatch(hostname="here", isAlive=lambda pid: False)
    watch.checkOnce(mapper)

    assert watch.checkOnce(mapper) == [] and failed == []


def test_TheProcessCheckKnowsAProcessThatEnded():
    import os
    import subprocess
    import sys

    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()

    assert lost_runs_watch.pidAlive(os.getpid())
    assert not lost_runs_watch.pidAlive(child.pid)
    assert not lost_runs_watch.pidAlive(None) and not lost_runs_watch.pidAlive("x")
