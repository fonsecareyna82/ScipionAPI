"""A project's final results: the outputs a user marked as the good ones ("this is my final map"). They show as a
star on the protocol in the graph and in the project's overview, and the AI assistant knows them."""
from typing import Any, Callable, Dict, List, Optional

from app.backend.api.services.assistant_actions import ProposalError
from app.backend.api.services.assistant_custom import _input

MAX_NOTE = 300


def resultCard(projectId: int, protocolId: Any, output: Any, note: Any, remove: bool,
               protocolOf: Callable[[str], Optional[Dict[str, Any]]],
               outputsOf: Callable[[str], List[Dict[str, Any]]], marked: List[Dict[str, Any]],
               reason: str = "") -> Dict[str, Any]:
    """The card for marking an output as a final result of the project (or no longer); marked: the ones there are."""
    pid = str(protocolId or "").strip().lstrip("#")
    if remove:
        wanted = str(output or "").strip()
        mine = [item for item in marked if str(item["protocolId"]) == pid
                and (not wanted or item["outputName"] == wanted)]
        if not mine:
            raise ProposalError("Protocol %s has no output marked as a final result" % (pid or "(none given)"))
        if len(mine) > 1:
            raise ProposalError("Which output of protocol %s? Marked: %s" % (
                pid, ", ".join(item["outputName"] for item in mine)))
        item = mine[0]
        return {"kind": "action", "action": "unmarkresult", "projectId": int(projectId), "protocolId": pid,
                "label": item.get("label") or "", "output": item["outputName"], "type": "",
                "note": item.get("note") or "", "reason": str(reason or "")[:500]}
    checked = _input({"protocolId": pid, "output": output}, protocolOf, outputsOf)
    already = any(str(item["protocolId"]) == checked["protocolId"] and item["outputName"] == checked["output"]
                  for item in marked)
    return {"kind": "action", "action": "markresult", "projectId": int(projectId),
            "protocolId": checked["protocolId"], "label": checked["protocolLabel"], "output": checked["output"],
            "type": checked["type"], "size": checked["size"], "note": " ".join(str(note or "").split())[:MAX_NOTE],
            "already": already, "reason": str(reason or "")[:500]}
