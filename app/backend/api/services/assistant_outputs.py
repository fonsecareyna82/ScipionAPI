"""The AI assistant opening an output in the web's own viewer (the one "Analyze output" opens): volumes, atomic
models, particles, classes, CTFs, coordinates, tilt series... Every output that is not a plain value has one."""
from typing import Any, Dict, List

from app.backend.api.services.assistant_actions import ProposalError

# Outputs that are a plain value: said in words, there is nothing to look at
PLAIN_VALUES = ("Integer", "Float", "String", "Boolean")


def viewerFor(projectId: int, protocol: Dict[str, Any], outputs: List[Dict[str, Any]], outputName: str) -> Dict[str, Any]:
    """What the chat needs to open the output named (any case) of the protocol; the only one when none is named."""
    viewable = [output for output in outputs if output.get("setClassName") not in PLAIN_VALUES]
    names = [str(output.get("outputName")) for output in viewable]
    wanted = str(outputName or "").strip()
    found = None
    if wanted:
        found = next((output for output in viewable if str(output.get("outputName")) == wanted), None) or next(
            (output for output in viewable if str(output.get("outputName")).lower() == wanted.lower()), None)
        if found is None and any(str(output.get("outputName")).lower() == wanted.lower() for output in outputs):
            raise ProposalError("%s is a plain value: say it in words, there is nothing to open" % wanted)
    elif len(viewable) == 1:
        found = viewable[0]
    if found is None:
        if not viewable:
            raise ProposalError("Protocol %s has no output to look at yet" % protocol.get("protocolId"))
        raise ProposalError("Say which output to open: %s" % ", ".join(names))
    return {"projectId": int(projectId), "protocolId": str(protocol["protocolId"]), "label": protocol.get("label") or "",
            "outputName": str(found["outputName"]), "className": str(found.get("setClassName") or ""),
            "itemClassName": found.get("itemClassName") or None}
