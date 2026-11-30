"""Telling a user when protocols end, asked to the AI assistant ("tell me when 137 ends"): a card the user applies,
then a notice in the bell when each protocol finishes, fails or is stopped (notify_events.runEnded)."""
from typing import Any, Dict, List, Optional

from app.backend.api.services.assistant_actions import ACTIVE_STATUSES, ProposalError

MAX_PROTOCOLS = 10


def alertCard(projectId: int, protocols: List[Optional[Dict[str, Any]]], asked: List[str], active: List[str],
              reason: str = "", stop: bool = False) -> Dict[str, Any]:
    """protocols: the ones asked for, as the project has them (None when it has no such protocol); asked: their ids
    as given; active: the ones the user already waits for. stop: no longer to be told of them."""
    if not asked:
        raise ProposalError("Say which protocols")
    if len(asked) > MAX_PROTOCOLS:
        raise ProposalError("At most %d protocols at once" % MAX_PROTOCOLS)
    items = []
    for protocolId, protocol in zip(asked, protocols):
        if protocol is None:
            raise ProposalError("There is no protocol %s in that project" % protocolId)
        status = str(protocol.get("status") or "").lower()
        if stop:
            if str(protocol["protocolId"]) not in active:
                raise ProposalError("The user was not waiting to be told of protocol %s" % protocolId)
        elif status not in ACTIVE_STATUSES:
            raise ProposalError("Protocol %s is %s, not running nor waiting to run: it will not end by itself" % (
                protocolId, status or "new"))
        items.append({"protocolId": str(protocol["protocolId"]), "label": protocol.get("label") or "",
                      "status": status, "already": str(protocol["protocolId"]) in active})
    if not stop and all(item["already"] for item in items):
        raise ProposalError("The user is already told when %s end%s" % (
            ", ".join(item["protocolId"] for item in items), "" if len(items) > 1 else "s"))
    return {"kind": "action", "action": "unalert" if stop else "alert", "projectId": int(projectId),
            "protocolId": items[0]["protocolId"], "label": items[0]["label"], "protocols": items,
            "reason": str(reason or "")[:500]}
