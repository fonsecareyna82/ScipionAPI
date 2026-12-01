"""How far a project import has gone, for the import window to show while it waits: its step (counting, copying,
reading the protocols, finishing) and how much of it is done. Kept in a small file per import, so any API process
reads what the one importing wrote."""
import json
import os
import re
import tempfile
import time
from typing import Any, Dict, Optional

FOLDER = os.path.join(tempfile.gettempdir(), "scipionweb-imports")
# What an id may be (the web makes one per import)
ID = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
# Written at most this often while a step goes on (each write is a small file)
EVERY_SECONDS = 0.5
# Forgotten after this long
KEEP_SECONDS = 24 * 3600


def _path(userId: int, importId: str) -> Optional[str]:
    if not importId or not ID.match(str(importId)):
        return None
    return os.path.join(FOLDER, "%s_%s.json" % (int(userId), importId))


class ImportStopped(Exception):
    """The user stopped the import: what it did is undone."""


def requestStop(userId: int, importId: str) -> bool:
    """Ask that import of that user to stop; False when there is no such import going on."""
    path = _path(userId, importId)
    state = read(userId, importId)
    if not path or state is None or state.get("step") in ("done", "failed", "stopped"):
        return False
    with open(path + ".stop", "w") as handle:
        handle.write("stop")
    return True


class ImportProgress:
    """The progress of one import; does nothing without an id (an import asked without one)."""

    def __init__(self, userId: int, importId: Optional[str]):
        self.path = _path(userId, importId) if importId else None
        self.state: Dict[str, Any] = {"step": "starting", "done": 0, "total": 0, "startedAt": time.time()}
        self._written = 0.0
        if self.path:
            os.makedirs(FOLDER, exist_ok=True)
            _forgetOld()
            self._write(force=True)

    def step(self, name: str, total: int = 0, unit: str = "") -> None:
        self.state.update(step=name, done=0, total=int(total or 0), unit=unit, stepStartedAt=time.time())
        self._write(force=True)

    def advance(self, amount: int = 1) -> None:
        self.state["done"] = int(self.state.get("done") or 0) + int(amount)
        self._write()

    def checkStop(self) -> None:
        """ImportStopped when the user asked to stop (checked between files and between protocols)."""
        if self.path and os.path.exists(self.path + ".stop"):
            raise ImportStopped("The import was stopped")

    def finish(self, error: Optional[str] = None, stopped: bool = False) -> None:
        self.state.update(step="stopped" if stopped else "failed" if error else "done", error=error,
                          endedAt=time.time())
        self._write(force=True)
        if self.path:
            try:
                os.remove(self.path + ".stop")
            except OSError:
                pass

    def _write(self, force: bool = False) -> None:
        if not self.path:
            return
        now = time.time()
        if not force and now - self._written < EVERY_SECONDS:
            return
        self._written = now
        self.state["updatedAt"] = now
        partial = self.path + ".part"
        try:
            with open(partial, "w") as handle:
                json.dump(self.state, handle)
            os.replace(partial, self.path)
        except OSError:
            pass


def read(userId: int, importId: str) -> Optional[Dict[str, Any]]:
    """The progress of that import of that user; None when there is none (yet)."""
    path = _path(userId, importId)
    if not path or not os.path.exists(path):
        return None
    try:
        with open(path) as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return None


def _forgetOld() -> None:
    limit = time.time() - KEEP_SECONDS
    try:
        for name in os.listdir(FOLDER):
            path = os.path.join(FOLDER, name)
            if os.path.getmtime(path) < limit:
                os.remove(path)
    except OSError:
        pass


def treeSize(path: str) -> Dict[str, int]:
    """{bytes, files} a copy of the folder writes (its links copied as links, not followed)."""
    total = files = 0
    for folder, _, names in os.walk(path, followlinks=False):
        for name in names:
            try:
                info = os.lstat(os.path.join(folder, name))
            except OSError:
                continue
            files += 1
            if not os.path.islink(os.path.join(folder, name)):
                total += info.st_size
    return {"bytes": total, "files": files}
