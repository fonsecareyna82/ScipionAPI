"""The next protocol prepared from the chat: added to the project with its input linked to an output and the values
the user asked for, saved and not launched, so its form opens filled in for the user to check and launch.

"After the subset of 31, a 3D refinement with a mask of 180 Å and symmetry C2": the new protocol's input takes the
subset's particles, and its mask diameter and symmetry the values asked; everything else keeps its default.
"""
from typing import Any, Callable, Dict, List, Optional

from app.backend.api.services.assistant_actions import ProposalError, parameterChanges

MAX_LINKS = 4


def defaults(help_: Dict[str, Any]) -> Dict[str, Any]:
    """{name: value} of a new protocol's parameters (not its inputs), as its form starts."""
    return {param["name"]: param["default"] for param in help_.get("params") or []
            if not param.get("pointer") and param.get("default") is not None}


def _kinds(param: Dict[str, Any]) -> List[str]:
    return [kind.strip() for kind in str(param.get("pointerClass") or "").split(",") if kind.strip()]


def takes(param: Dict[str, Any], outputType: str) -> bool:
    """Whether an input takes an output of that kind: its own kind, or one named after it (SetOfParticlesFlex is
    particles too)."""
    kind = str(outputType or "")
    return any(kind == wanted or (kind.startswith(wanted) and wanted.startswith("SetOf")) for wanted in _kinds(param))


def _outputsOf(protocolId: str, outputsOf: Callable[[str], List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    return [{"output": str(row.get("outputName") or ""), "type": str(row.get("setClassName") or ""),
             "size": row.get("size")} for row in outputsOf(protocolId) or [] if row.get("outputName")]


def links(help_: Dict[str, Any], asked: Any, sourceId: Optional[str],
          protocolOf: Callable[[str], Optional[Dict[str, Any]]],
          outputsOf: Callable[[str], List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    """[{param, label, protocolId, output, type}] of the new protocol's inputs: the ones asked ({param?, protocolId,
    output?}), checked, or else the first input that takes an output of sourceId."""
    inputs = {param["name"]: param for param in help_.get("params") or [] if param.get("pointer")}
    if asked not in (None, "", []) and not isinstance(asked, list):
        raise ProposalError("The inputs must be a list")
    if len(asked or []) > MAX_LINKS:
        raise ProposalError("At most %d inputs at once" % MAX_LINKS)
    checked: List[Dict[str, Any]] = []
    for item in asked or []:
        item = item if isinstance(item, dict) else {}
        protocolId = str(item.get("protocolId") or sourceId or "").strip()
        if not protocolId or protocolOf(protocolId) is None:
            raise ProposalError("There is no protocol %s in that project" % (protocolId or "given for an input"))
        outputs = _outputsOf(protocolId, outputsOf)
        name = str(item.get("param") or "").strip()
        if name and name not in inputs:
            raise ProposalError("%s has no input called %s (its inputs: %s)"
                                % (help_.get("label") or help_.get("className"), name, ", ".join(inputs) or "none"))
        wantedOutput = str(item.get("output") or "").strip()
        candidates = [output for output in outputs if not wantedOutput or output["output"] == wantedOutput]
        if not candidates:
            raise ProposalError("Protocol %s has no output %s (its outputs: %s)" % (
                protocolId, wantedOutput, ", ".join(output["output"] for output in outputs) or "none yet"))
        params = [inputs[name]] if name else list(inputs.values())
        found = next(((param, output) for param in params for output in candidates if takes(param, output["type"])),
                     None)
        if found is None:
            raise ProposalError("No input of %s takes %s (it takes: %s)" % (
                help_.get("label") or help_.get("className"),
                ", ".join("%s %s" % (output["output"], output["type"]) for output in candidates),
                "; ".join("%s: %s" % (param["label"], param.get("pointerClass") or "?") for param in params)))
        param, output = found
        if any(link["param"] == param["name"] for link in checked):
            raise ProposalError("%s is given twice" % param["label"])
        checked.append({"param": param["name"], "label": param["label"], "protocolId": protocolId,
                        "output": output["output"], "type": output["type"], "multiple": bool(param.get("multiple"))})
    if checked or not sourceId:
        return checked
    # Nothing asked: the first input that takes one of the source's outputs
    outputs = _outputsOf(str(sourceId), outputsOf)
    for param in inputs.values():
        for output in outputs:
            if takes(param, output["type"]):
                return [{"param": param["name"], "label": param["label"], "protocolId": str(sourceId),
                         "output": output["output"], "type": output["type"],
                         "multiple": bool(param.get("multiple"))}]
    return []


def values(help_: Dict[str, Any], changes: Any) -> List[Dict[str, Any]]:
    """[{name, label, from, to}]: the values asked, checked against the new protocol's form (its defaults)."""
    known = defaults(help_)
    inputs = {param["name"]: param["label"] for param in help_.get("params") or [] if param.get("pointer")}
    for name in (changes or {}) if isinstance(changes, dict) else []:
        if name in inputs:
            raise ProposalError("%s is an input: link it with inputs, not as a value" % inputs[name])
    unknown = [name for name in (changes or {}) if name not in known] if isinstance(changes, dict) else []
    if unknown:
        # The model only guessed the names: it gets them all, with their labels, to ask again
        listed = ["%s (%s)" % (param["name"], param["label"]) for param in help_.get("params") or []
                  if param["name"] in known]
        raise ProposalError("%s has no parameter %s; its parameters: %s" % (
            help_.get("label") or help_["className"], ", ".join(unknown), "; ".join(listed)[:3000]))
    checked = parameterChanges(known, help_, changes or {})
    choices = {param["name"]: param.get("choices") or [] for param in help_.get("params") or []}
    for change in checked:
        # An option is kept by its position: the card shows its text
        options = choices.get(change["name"]) or []
        for key in ("from", "to"):
            value = change[key]
            if options and isinstance(value, int) and not isinstance(value, bool) and 0 <= value < len(options):
                change[key + "Text"] = options[value]
    return checked


def card(projectId: int, source: Optional[Dict[str, Any]], help_: Dict[str, Any], checkedLinks: List[Dict[str, Any]],
         checkedValues: List[Dict[str, Any]], reason: str = "") -> Dict[str, Any]:
    return {"kind": "action", "action": "next", "projectId": int(projectId),
            "protocolId": str(source["protocolId"]) if source else "", "label": (source or {}).get("label") or "",
            "nextClassName": help_["className"], "nextLabel": help_.get("label") or help_["className"],
            "links": checkedLinks, "changes": checkedValues,
            # Added and saved with them when applied; with neither, only its empty form opens
            "prepare": bool(checkedLinks or checkedValues), "reason": str(reason or "")[:500]}


def workflowProtocol(help_: Dict[str, Any], checkedLinks: List[Dict[str, Any]], checkedValues: List[Dict[str, Any]],
                     newId: int) -> Dict[str, Any]:
    """The new protocol as a one-protocol workflow: its inputs pointing to the outputs, its values set."""
    protocol: Dict[str, Any] = {"object.className": help_["className"], "object.id": str(newId),
                                "object.label": help_.get("label") or help_["className"]}
    for change in checkedValues:
        protocol[change["name"]] = change["to"]
    for link in checkedLinks:
        ref = "%s.%s" % (link["protocolId"], link["output"])
        protocol[link["param"]] = [ref] if link.get("multiple") else ref
    return protocol
