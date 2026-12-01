"""What takes the most disk in a project, asked to the AI assistant ("what takes the most space here?").

It reads the last measure of the background measurer (what each protocol folder of Runs takes), so nothing is
walked while the user waits; when that measure is missing or older than the project's last change, a new one is
asked for and the answer says so.

Each protocol says whether it leads to a final result (it is one, or a final result comes from it) and how many
protocols use its outputs: what does not lead to any final result and nothing uses is what may go, by deleting it
with its usual confirmation, or only its temporary files.
"""
import re
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

TOP = 15
# A protocol folder of Runs: "000031_ProtCryo2D"
RUN_FOLDER = re.compile(r"^0*(\d+)_")


def protocolOfFolder(name: str) -> Optional[str]:
    match = RUN_FOLDER.match(str(name or ""))
    return match.group(1) if match else None


def ancestorsOf(protocolIds: Iterable[str], edges: List[Tuple[str, str]]) -> Set[str]:
    """The protocols these come from, at any distance, and themselves. edges: (protocol, the one it takes from)."""
    parents: Dict[str, Set[str]] = {}
    for child, parent in edges:
        parents.setdefault(str(child), set()).add(str(parent))
    found: Set[str] = set()
    pending = [str(protocolId) for protocolId in protocolIds]
    while pending:
        current = pending.pop()
        if current in found:
            continue
        found.add(current)
        pending.extend(parents.get(current, ()))
    return found


def sizeText(value: Optional[int]) -> str:
    if value is None:
        return "?"
    size = float(value)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return ("%d %s" % (size, unit)) if unit == "B" else ("%.1f %s" % (size, unit))
        size /= 1024
    return "%d B" % value


def usage(measure: Optional[Dict[str, Any]], protocols: List[Dict[str, Any]], edges: List[Tuple[str, str]],
          finalResults: List[Dict[str, Any]]) -> Dict[str, Any]:
    """The answer for the model: the protocols that take the most, with what may go; or why there is no measure."""
    if not measure or measure.get("measuredAt") is None or measure.get("runs") is None:
        return {"measured": False, "note": "This project has not been measured yet (or not since what each protocol "
                                           "takes is kept): a measure is under way; ask again in a few minutes."}
    if measure.get("error"):
        return {"measured": False, "note": "The project could not be measured: %s" % measure["error"]}
    byId = {str(protocol["protocolId"]): protocol for protocol in protocols}
    resultIds = {str(result.get("protocolId")) for result in finalResults or []}
    leading = ancestorsOf(resultIds, edges) if resultIds else set()
    usedBy: Dict[str, int] = {}
    for child, parent in set((str(child), str(parent)) for child, parent in edges):
        usedBy[parent] = usedBy.get(parent, 0) + 1
    rows = []
    for folder, size in (measure.get("runs") or {}).items():
        protocolId = protocolOfFolder(folder)
        protocol = byId.get(protocolId or "")
        if protocol is None:
            # A folder of a protocol no longer in the project: left over, it goes with the project's cleaning
            rows.append({"protocolId": None, "folder": folder, "bytes": int(size or 0), "size": sizeText(size),
                         "inProject": False})
            continue
        rows.append({"protocolId": protocolId, "label": protocol.get("label") or "",
                     "status": protocol.get("status") or "", "bytes": int(size or 0), "size": sizeText(size),
                     "leadsToFinalResult": protocolId in leading if resultIds else None,
                     "usedBy": usedBy.get(protocolId, 0)})
    rows.sort(key=lambda row: -row["bytes"])
    top = rows[:TOP]
    rest = sum(row["bytes"] for row in rows[TOP:])
    answer: Dict[str, Any] = {
        "measured": True, "measuredAt": str(measure.get("measuredAt")),
        "total": sizeText(measure.get("totalBytes")), "protocolsTotal": sizeText(measure.get("runsBytes")),
        "protocols": top, "others": {"count": len(rows) - len(top), "size": sizeText(rest)}}
    lastActivity = measure.get("lastActivity")
    if lastActivity is not None and measure.get("measuredAt") is not None and lastActivity > measure["measuredAt"]:
        answer["note"] = "The project changed after this measure: a new one is under way; the sizes may be old."
    if not resultIds:
        answer["finalResults"] = "None marked: which protocols lead to the results cannot be told (the user can " \
                                 "mark them as final results)."
    return answer


def stale(measure: Optional[Dict[str, Any]]) -> bool:
    """Whether a new measure is wanted: none, none with each protocol's size, or older than the last change."""
    if not measure or measure.get("measuredAt") is None or measure.get("runs") is None:
        return True
    lastActivity = measure.get("lastActivity")
    return lastActivity is not None and lastActivity > measure["measuredAt"]
