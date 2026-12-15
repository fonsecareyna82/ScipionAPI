"""Protocols left marked running after their process ended without saying how (it lost its connection to the
database, it was killed): they are marked failed, so their users see it and can continue them, instead of staying
running for ever.

While a protocol runs, its process writes a heartbeat every minute (runtime/postgresql_protocol_worker.py). A
protocol whose heartbeat stopped is only a suspect on the round that finds it; it is marked failed on a later round
if the heartbeat did not move in between (after the database or this API were down, the heartbeats of the live
processes come back first) and its process is gone: on this machine the system is asked; a process on another
machine cannot be looked at from here, so its silence must last longer.
"""
import json
import logging
import socket
import threading
from typing import Any, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

CHECK_SECONDS = 120
# A heartbeat a minute: five missed
SILENT_SECONDS = 300
SILENT_SECONDS_ELSEWHERE = 900
REASON = ("Its process ended without recording how it ended: most likely it lost its connection to the database, "
          "or something outside it stopped it.")

_thread: Optional[threading.Thread] = None
_startLock = threading.Lock()


def pidAlive(pid: Any) -> bool:
    """Whether a process of this machine still runs (one that ended but was not reaped is not running)."""
    import psutil

    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    try:
        return psutil.Process(pid).status() not in (psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD)
    except psutil.NoSuchProcess:
        return False
    except psutil.AccessDenied:
        return True


def _runtime(value: Any) -> Dict[str, Any]:
    if isinstance(value, dict):
        return value
    try:
        loaded = json.loads(value) if value else {}
        return loaded if isinstance(loaded, dict) else {}
    except (TypeError, ValueError):
        return {}


class LostRunsWatch:
    def __init__(self, hostname: Optional[str] = None, isAlive: Callable[[Any], bool] = pidAlive):
        self.hostname = hostname or socket.gethostname()
        self.isAlive = isAlive
        # (projectId, protocolId) -> the heartbeat it had when the watch first found it silent
        self.suspects: Dict[Tuple[int, str], Any] = {}

    def checkOnce(self, mapper) -> List[Dict[str, Any]]:
        """One round: the protocols marked failed in it."""
        from app.backend.mapper.lost_runs_mapper import LostRunsPostgresqlMapper

        rows = LostRunsPostgresqlMapper(mapper.db).silentRuns(SILENT_SECONDS)
        suspects: Dict[Tuple[int, str], Any] = {}
        marked = []
        for row in rows:
            runtime = _runtime(row.get("runtime"))
            runId = str(runtime.get("coordinatorRunId") or "").strip()
            if not runId:
                continue
            key = (int(row["projectId"]), str(row["protocolId"]))
            heartbeat = runtime.get("coordinatorHeartbeatAt")
            if key not in self.suspects or self.suspects[key] != heartbeat:
                suspects[key] = heartbeat
                continue
            host = str(runtime.get("hostname") or "").strip()
            if not host or host == self.hostname:
                stillRuns = self.isAlive(runtime.get("pid"))
            else:
                stillRuns = float(row.get("silentSeconds") or 0) < SILENT_SECONDS_ELSEWHERE
            if stillRuns:
                suspects[key] = heartbeat
                continue
            try:
                self._markFailed(mapper, row, runId)
                marked.append({"projectId": key[0], "protocolId": key[1], "host": host})
            except Exception as error:
                from app.backend.runtime.protocol_status_sync_service import StaleCoordinatorRunError

                if not isinstance(error, StaleCoordinatorRunError):
                    # Tried again on the next round
                    logger.warning("Could not mark protocol %s of project %s failed", key[1], key[0], exc_info=True)
                    suspects[key] = heartbeat
                # Otherwise it was launched again meanwhile: the new run is not this one
        self.suspects = suspects
        return marked

    @staticmethod
    def _markFailed(mapper, row: Dict[str, Any], runId: str) -> None:
        from pyworkflow.protocol import STATUS_FAILED

        from app.backend.api.services import notify_events
        from app.backend.mapper.compute_usage_mapper import ComputeUsagePostgresqlMapper
        from app.backend.mapper.lost_runs_mapper import LostRunsPostgresqlMapper
        from app.backend.runtime.protocol_status_sync_service import RuntimeProtocolStatusSyncService

        projectId, protocolId = int(row["projectId"]), str(row["protocolId"])
        # Only while that run still owns the protocol: a launch made meanwhile is never touched
        RuntimeProtocolStatusSyncService().markProtocolPresumedFailed(
            mapper=mapper, projectId=projectId, protocolId=protocolId, expectedCoordinatorRunId=runId, reason=REASON)
        logger.warning("Protocol %s of project %s was left running after its process ended: marked failed",
                       protocolId, projectId)
        try:
            mapper.abortRunningProtocolSteps(projectId=projectId, protocolDbId=int(row["protocolDbId"]),
                                             statusValue=STATUS_FAILED, errorMessage=REASON)
        except Exception:
            logger.warning("Could not close the running steps of protocol %s", protocolId, exc_info=True)
        db = mapper.db
        for computeRunId in LostRunsPostgresqlMapper(db).openRunsOf(projectId, protocolId):
            try:
                ComputeUsagePostgresqlMapper(db).endRun(computeRunId, "failed")
                notify_events.runEnded(db, computeRunId, "failed")
            except Exception:
                logger.warning("Could not close the record of run %s", computeRunId, exc_info=True)


def startLostRunsWatch(openMapper: Callable[[], Any]) -> None:
    """Start this API process' watch, once."""
    global _thread
    with _startLock:
        if _thread is not None:
            return
        _thread = threading.Thread(target=_run, args=(openMapper,), name="lost-runs-watch", daemon=True)
        _thread.start()


def _run(openMapper: Callable[[], Any]) -> None:
    stop = threading.Event()
    watch = LostRunsWatch()
    while not stop.wait(CHECK_SECONDS):
        mapper = None
        try:
            mapper = openMapper()
            watch.checkOnce(mapper)
        except Exception as error:
            # The database down: the next round looks again
            logger.info("Could not look for protocols left running: %s", error)
        finally:
            try:
                if mapper is not None:
                    mapper.db.close()
            except Exception:
                pass
