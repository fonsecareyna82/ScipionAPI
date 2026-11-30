"""Joining outputs into one set, asked to the AI assistant ("join the particles of 45 and 52"): Scipion's own
join-sets protocol (ProtUnionSet) added to the project with those outputs and launched when the user applies it."""
from typing import Any, Callable, Dict, List, Optional

from app.backend.api.services.assistant_actions import ProposalError
from app.backend.api.services.assistant_custom import _input

CLASS_NAME = "ProtUnionSet"
LABEL = "join sets"
MAX_INPUTS = 10
# Its "All" input type: any kind of set
ANY_TYPE = 5
# Single volumes join a set of volumes
VOLUMES = {"Volume", "SetOfVolumes"}


def plan(inputs: Any, removeDuplicates: Any, title: Any,
         protocolOf: Callable[[str], Optional[Dict[str, Any]]],
         outputsOf: Callable[[str], List[Dict[str, Any]]]) -> Dict[str, Any]:
    """The join checked as the project is now, or ProposalError saying what is wrong."""
    if not isinstance(inputs, list) or len(inputs) < 2:
        raise ProposalError("Give two or more outputs to join")
    if len(inputs) > MAX_INPUTS:
        raise ProposalError("At most %d outputs at once" % MAX_INPUTS)
    checked = [_input(item if isinstance(item, dict) else {}, protocolOf, outputsOf) for item in inputs]
    refs = ["%s.%s" % (item["protocolId"], item["output"]) for item in checked]
    if len(set(refs)) != len(refs):
        raise ProposalError("The same output is given twice")
    kinds = {item["type"] for item in checked}
    if len(kinds) > 1 and not kinds <= VOLUMES:
        raise ProposalError("Only outputs of the same kind can be joined; these are %s" % ", ".join(
            "#%s %s (%s)" % (item["protocolId"], item["output"], item["type"]) for item in checked))
    if any(item["size"] is None for item in checked) and not kinds <= VOLUMES:
        raise ProposalError("Only sets can be joined")
    name = " ".join(str(title or "").split())[:80] or LABEL
    total = sum(int(item["size"] if item["size"] is not None else 1) for item in checked)
    return {"title": name, "inputs": checked, "removeDuplicates": removeDuplicates is True, "total": total,
            "kind": sorted(kinds)[-1]}


def card(projectId: int, data: Dict[str, Any], reason: str) -> Dict[str, Any]:
    return {"kind": "action", "action": "union", "projectId": int(projectId), "protocolId": "",
            "label": data["title"], "title": data["title"], "inputs": data["inputs"], "type": data["kind"],
            "total": data["total"], "removeDuplicates": data["removeDuplicates"], "reason": str(reason or "")[:500]}


def workflowProtocol(data: Dict[str, Any], newId: int) -> Dict[str, Any]:
    """The join as a one-protocol workflow, its inputs pointing to the project's outputs."""
    return {"object.className": CLASS_NAME, "object.id": str(newId), "object.label": data["title"],
            "inputType": ANY_TYPE, "ignoreDuplicates": bool(data["removeDuplicates"]),
            "inputSets": ["%s.%s" % (item["protocolId"], item["output"]) for item in data["inputs"]]}
