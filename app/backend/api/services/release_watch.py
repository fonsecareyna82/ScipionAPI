"""Tell the administrators when a newer build of ScipionWeb is published than the one installed here.

Every few hours the published release is compared with this installation (scipionapi_cli.release_check: by the
checksums an update or the installer keeps in .env, else by dates). A newer build is told once, as a notice of
kind system.update to whoever may change the settings; the next newer build is told again. Off with
SCIPIONAPI_UPDATE_CHECK=0 (a machine without internet, or a facility that updates on its own schedule).
"""
import json
import logging
import os
import threading
from pathlib import Path
from typing import Callable, Dict, Optional

logger = logging.getLogger(__name__)

FIRST_CHECK_SECONDS = 10 * 60
CHECK_SECONDS = 12 * 3600
NOTIFIED_FILE = "notified-build.json"

_thread: Optional[threading.Thread] = None
_startLock = threading.Lock()


def enabled() -> bool:
    return (os.environ.get("SCIPIONAPI_UPDATE_CHECK") or "1").strip().lower() not in ("0", "false", "no", "off")


def _scipionHome() -> Optional[Path]:
    value = os.environ.get("SCIPION_HOME")
    return Path(value) if value else None


def _installed(scipionHome: Path) -> Dict[str, str]:
    from scipionapi_cli.envfile import readEnvFile

    return readEnvFile(scipionHome / ".env")


def _buildKey(result: Dict[str, str]) -> str:
    return "|".join(str(result.get(key) or "") for key in ("version", "apiSha256", "webSha256", "publishedAt"))


def _alreadyTold(scipionHome: Path, key: str) -> bool:
    try:
        return json.loads((scipionHome / "updates" / NOTIFIED_FILE).read_text(encoding="utf-8")).get("key") == key
    except (OSError, ValueError):
        return False


def _remember(scipionHome: Path, key: str) -> None:
    path = scipionHome / "updates" / NOTIFIED_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"key": key}), encoding="utf-8")


def checkOnce(db, check: Optional[Callable] = None, scipionHome: Optional[Path] = None) -> bool:
    """Look once; True when the administrators were told of a newer build."""
    from app.backend.api.services import notify_events
    from scipionapi_cli import release_check

    scipionHome = scipionHome or _scipionHome()
    if scipionHome is None:
        return False
    result = (check or release_check.checkForUpdate)(_installed(scipionHome))
    if result.get("state") != "newer":
        return False
    key = _buildKey(result)
    if _alreadyTold(scipionHome, key):
        return False
    notify_events.newBuildPublished(db, release_check.describe(result))
    _remember(scipionHome, key)
    return True


def startReleaseWatch(openDb: Callable[[], object]) -> None:
    """Start this API process' watch, once (nothing when SCIPIONAPI_UPDATE_CHECK is off)."""
    global _thread
    if not enabled():
        return
    with _startLock:
        if _thread is not None:
            return
        _thread = threading.Thread(target=_run, args=(openDb,), name="release-watch", daemon=True)
        _thread.start()


def _run(openDb: Callable[[], object]) -> None:
    stop = threading.Event()
    stop.wait(FIRST_CHECK_SECONDS)
    while True:
        db = None
        try:
            db = openDb()
            checkOnce(db)
        except Exception as exc:
            # No internet, GitHub or the CNB server down: said once per check, never a traceback
            logger.info("Could not check for a newer ScipionWeb build: %s", exc)
        finally:
            try:
                if db is not None:
                    db.close()
            except Exception:
                pass
        stop.wait(CHECK_SECONDS)
