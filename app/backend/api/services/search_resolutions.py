"""The resolutions reached in every project a user can see, for the AI assistant ("in which project did I get
below 3 Å?"): each FSC curve of the projects, read at the 0.143 threshold (or the resolution its program stored),
the best first.

A curve set may hold several curves (e.g. unmasked, masked, corrected): each one is listed with its own resolution
and the best of them leads.
"""
from typing import Any, Callable, Dict, List, Optional

THRESHOLD = 0.143
# How many FSC outputs are read at most (the newest), and how many are listed
MAX_READ = 200
MAX_LISTED = 20


def _name(path: Any) -> str:
    return str(path or "").rstrip("/").split("/")[-1]


def _when(value: Any) -> Optional[str]:
    return value.isoformat() if hasattr(value, "isoformat") else (str(value) if value else None)


def _number(value: Any, name: str) -> Optional[float]:
    if value in (None, ""):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError("%s must be a number of Å" % name)
    if number <= 0:
        raise ValueError("%s must be more than 0 Å" % name)
    return number


def search(outputs: List[Dict[str, Any]], readCurves: Callable[[Dict[str, Any]], Optional[Dict[str, Any]]],
           finalResults: Callable[[int], List[Dict[str, Any]]], betterThan: Any = None,
           worseThan: Any = None) -> Dict[str, Any]:
    """outputs: the FSC outputs to read (fscOutputs rows); readCurves: an output's curves ({rows: [{label,
    resolution}]}); finalResults: a project's final results. Only the ones better than betterThan Å (and worse than
    worseThan) are kept."""
    best = _number(betterThan, "betterThan")
    worst = _number(worseThan, "worseThan")
    found = []
    marked: Dict[int, set] = {}
    for output in outputs[:MAX_READ]:
        try:
            curves = readCurves(output) or {}
        except Exception:
            continue
        rows = [{"label": str(row.get("label") or ""), "resolution": round(float(row["resolution"]), 2)}
                for row in curves.get("rows") or [] if isinstance(row.get("resolution"), (int, float))
                and row["resolution"] > 0]
        if not rows:
            continue
        top = min(row["resolution"] for row in rows)
        if best is not None and top >= best:
            continue
        if worst is not None and top <= worst:
            continue
        projectId = int(output["projectId"])
        if projectId not in marked:
            marked[projectId] = {str(result.get("protocolId")) for result in finalResults(projectId) or []}
        found.append({"projectId": projectId, "project": _name(output.get("projectPath")),
                      "protocolId": str(output["protocolId"]), "label": output.get("label") or "",
                      "status": output.get("status") or "", "output": output["outputName"],
                      "resolution": top, "curves": rows, "when": _when(output.get("when")),
                      "finalResult": str(output["protocolId"]) in marked[projectId]})
    found.sort(key=lambda item: item["resolution"])
    return {"threshold": THRESHOLD, "unit": "Å", "results": found[:MAX_LISTED],
            "more": len(found) > MAX_LISTED, "read": min(len(outputs), MAX_READ),
            "note": "Resolutions of the FSC curves at the 0.143 threshold (or as the program stored them); a map "
                    "without an FSC curve in the project is not here."}
