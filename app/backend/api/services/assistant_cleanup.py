"""Freeing the disk that protocols that did not finish well left in their temporary folders, asked to the AI
assistant ("clean the temporary files of the failed protocols"): a card with what each one holds, applied by the user.

Only a protocol's tmp/ folder (Runs/<id>_<class>/tmp, or its folder on the scratch when tmp/ is a link there) goes,
never its results; never of a protocol running, launched or waiting to run."""
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

from app.backend.api.services.assistant_actions import ACTIVE_STATUSES, ProposalError

# The protocols a clean takes when the user names none: the ones that did not finish well
UNFINISHED = ("failed", "aborted", "interrupted")
MAX_PROTOCOLS = 300


def tmpFolder(projectPath: Any, protocolId: Any, className: Any) -> Optional[Path]:
    """The protocol's temporary folder, as Scipion names it; None for a protocol without a number."""
    try:
        number = int(str(protocolId))
    except (TypeError, ValueError):
        return None
    if not projectPath or not className:
        return None
    return Path(str(projectPath)) / "Runs" / ("%06d_%s" % (number, className)) / "tmp"


def folderBytes(path: Path) -> int:
    """What the folder holds (through its link when it is one); 0 when there is none."""
    target = Path(os.path.realpath(path)) if path.is_symlink() else path
    if not target.is_dir():
        return 0
    total = 0
    for folder, _, files in os.walk(target):
        for name in files:
            try:
                total += os.lstat(os.path.join(folder, name)).st_size
            except OSError:
                pass
    return total


def cleanCard(projectId: int, projectName: str, protocols: List[Dict[str, Any]], named: bool,
              reason: str = "") -> Dict[str, Any]:
    """protocols: the candidates ({protocolId, label, className, status, bytes, onScratch}); named: the user named
    them (any not running), or not (only the ones that did not finish well)."""
    items = []
    for protocol in protocols:
        status = str(protocol.get("status") or "").lower()
        if status in ACTIVE_STATUSES:
            if named:
                raise ProposalError("Protocol %s is %s: its temporary files are in use" % (
                    protocol["protocolId"], status))
            continue
        if not named and status not in UNFINISHED:
            continue
        if int(protocol.get("bytes") or 0) > 0:
            items.append({key: protocol.get(key) for key in ("protocolId", "label", "status", "bytes", "onScratch")})
    if not items:
        raise ProposalError("There is nothing to free: %s no temporary files" % (
            "those protocols have" if named else "the protocols that did not finish well have"))
    return {"kind": "action", "action": "cleantmp", "projectId": int(projectId), "protocolId": items[0]["protocolId"],
            "label": projectName, "protocols": items, "bytes": sum(int(item["bytes"]) for item in items),
            "reason": str(reason or "")[:500]}


def clean(projectPath: Any, protocols: List[Dict[str, Any]]) -> List[str]:
    """Remove the temporary folders of those protocols ({protocolId, className}); the ones removed."""
    from app.backend.utils.background_delete import deleteInBackground

    runs = Path(str(projectPath)) / "Runs"
    removed = []
    for protocol in protocols:
        folder = tmpFolder(projectPath, protocol.get("protocolId"), protocol.get("className"))
        # Only a tmp folder right under one of the project's runs
        if folder is None or folder.parent.parent != runs or not os.path.lexists(folder):
            continue
        if folder.is_symlink():
            target = Path(os.path.realpath(folder))
            if target.is_dir() and target != folder:
                deleteInBackground(target)
            os.remove(folder)
        elif folder.is_dir():
            deleteInBackground(folder, trashIn=projectPath)
        else:
            continue
        removed.append(str(protocol.get("protocolId")))
    return removed
