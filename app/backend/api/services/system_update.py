"""Updating ScipionWeb from the web (Settings > Updates), for whoever may change the settings.

An update stops the API itself, so it cannot run inside it: the API starts `scipionapi update` (or rollback) as
a process of its own session, which `scipionapi stop` does not reach, and the update keeps how it goes in
scipion_home/updates/status.json (scipionapi_cli.progress). The web reads that file through this API while it
runs, waits while the services are stopped, and reads the end once the API is back. Offered only when this API
was started by `scipionapi start` (a developer's API, started otherwise, would not come back on its own).
"""
import logging
import os
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

# A started update writes its first status a moment later: no second start meanwhile
START_GRACE_SECONDS = 60
_checkLock = threading.Lock()
_startLock = threading.Lock()
_lastCheck: Dict[str, Any] = {}
_startedAt = float("-inf")


def _repoRoot() -> Path:
    from scipionapi_cli.shell import resolveRepoRoot

    return resolveRepoRoot()


def _scipionHome(repoRoot: Path) -> Path:
    from scipionapi_cli.update import _resolveScipionHome
    from scipionapi_cli.envfile import readEnvFile

    return _resolveScipionHome(repoRoot, readEnvFile((repoRoot / "scipion_home" / ".env").resolve()))


def installedEnv() -> Dict[str, str]:
    """The installation's .env as it is now: an update writes what it installed after this API started."""
    from scipionapi_cli.envfile import readEnvFile

    return readEnvFile(_scipionHome(_repoRoot()) / ".env")


def _pidAlive(pid: Any) -> bool:
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, TypeError, ValueError):
        return False


def startedByTheCli(repoRoot: Path) -> bool:
    """Whether this API is the one `scipionapi start` keeps in its pid file (so a stop and start reach it)."""
    from scipionapi_cli.runtime import _pidDir, _readPidSafe

    try:
        pid = _readPidSafe(_pidDir(repoRoot) / "api.pid")
    except Exception:
        return False
    return pid is not None and pid in (os.getpid(), os.getppid())


def readStatus(scipionHome: Path) -> Optional[Dict[str, Any]]:
    """The running or last update/rollback; a 'running' one whose process is gone is 'interrupted'."""
    import json

    from scipionapi_cli.update import statusPath

    try:
        status = json.loads(statusPath(scipionHome).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if status.get("state") == "running" and not _pidAlive(status.get("pid")):
        status["state"] = "interrupted"
    return status


def currentStatus() -> Optional[Dict[str, Any]]:
    return readStatus(_scipionHome(_repoRoot()))


def running(scipionHome: Path) -> bool:
    status = readStatus(scipionHome)
    return bool(status and status.get("state") == "running")


def overview() -> Dict[str, Any]:
    from scipionapi_cli import release_check
    from scipionapi_cli.envfile import readEnvFile
    from scipionapi_cli.rollback import listBackups
    from scipionapi_cli.version import SCIPIONAPI_RELEASE_TAG

    repoRoot = _repoRoot()
    scipionHome = _scipionHome(repoRoot)
    env = readEnvFile(scipionHome / ".env")
    canRun = startedByTheCli(repoRoot)
    return {
        "installed": {
            "version": SCIPIONAPI_RELEASE_TAG,
            "lastUpdateAt": env.get(release_check.LAST_UPDATE_AT_KEY, ""),
            "lastUpdateVersion": env.get("SCIPIONAPI_LAST_UPDATE_VERSION", ""),
            "buildKnown": bool(env.get(release_check.INSTALLED_API_SHA_KEY)),
        },
        "published": dict(_lastCheck) or None,
        "canRun": canRun,
        "whyNot": "" if canRun else ("This API was not started with 'scipionapi start' (a development API?): "
                                     "update it on the server with 'scipionapi update'."),
        "status": readStatus(scipionHome),
        "backups": [{"name": backup.name, "when": backup.when, "madeBy": backup.madeBy,
                     "contents": backup.contents} for backup in listBackups(scipionHome)],
    }


def checkNow() -> Dict[str, Any]:
    """Ask the download servers now (a few seconds); kept for the next overview."""
    from scipionapi_cli import release_check
    from scipionapi_cli.envfile import readEnvFile

    repoRoot = _repoRoot()
    env = readEnvFile(_scipionHome(repoRoot) / ".env")
    with _checkLock:
        result = release_check.checkForUpdate(env)
        result["summary"] = release_check.describe(result)
        result["checkedAt"] = datetime.now().astimezone().isoformat(timespec="seconds")
        _lastCheck.clear()
        _lastCheck.update(result)
    return dict(result)


def _cliCommand() -> List[str]:
    script = Path(sys.executable).parent / "scipionapi"
    if script.exists():
        return [str(script)]
    return [sys.executable, "-c", "from scipionapi_cli.cli import app; app()"]


def start(action: str, force: bool = False, backup: Optional[str] = None) -> Dict[str, Any]:
    """Start an update or a rollback in a process of its own; answers its first status. Raises ValueError when
    it cannot start (not started by the CLI, one running already)."""
    global _startedAt
    repoRoot = _repoRoot()
    scipionHome = _scipionHome(repoRoot)
    if not startedByTheCli(repoRoot):
        raise ValueError("This API was not started with 'scipionapi start': update it on the server.")
    with _startLock:
        if running(scipionHome) or time.monotonic() - _startedAt < START_GRACE_SECONDS:
            raise ValueError("An update or rollback is running already.")
        _startedAt = time.monotonic()
        return _spawn(action, force, backup, repoRoot, scipionHome)


def _spawn(action: str, force: bool, backup: Optional[str], repoRoot: Path, scipionHome: Path) -> Dict[str, Any]:
    if action == "update":
        arguments = ["update"] + (["--force"] if force else [])
    elif action == "rollback":
        arguments = ["rollback", "--yes"] + (["--backup", str(backup)] if backup else [])
    else:
        raise ValueError("Unknown action: %s" % action)
    logsDir = scipionHome / "logs"
    logsDir.mkdir(parents=True, exist_ok=True)
    outputPath = logsDir / ("web-%s-%s.out" % (action, datetime.now().strftime("%Y%m%d-%H%M%S")))
    environment = dict(os.environ)
    # This API's import path holds the installation folder, whose alembic/ (the migrations) would hide the
    # alembic program from the update's commands
    for name in ("PYTHONPATH", "PYTHONHOME"):
        environment.pop(name, None)
    environment["SCIPION_HOME"] = str(scipionHome)
    environment["PATH"] = os.pathsep.join([str(Path(sys.executable).parent), environment.get("PATH", "")])
    with open(outputPath, "ab") as output:
        process = subprocess.Popen(_cliCommand() + arguments, cwd=str(repoRoot), env=environment,
                                   stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
                                   start_new_session=True, close_fds=True)
    logger.info("Started '%s' from the web (pid %s), output in %s", " ".join(arguments), process.pid, outputPath)
    # Its process is not waited for here: it outlives this API, which it stops and starts again
    threading.Thread(target=process.wait, name="web-%s-reaper" % action, daemon=True).start()
    return {"pid": process.pid, "output": str(outputPath)}
