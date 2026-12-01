"""What the AI assistant may propose (phase 2) and how a proposal is applied once the user confirms it.

A proposal does nothing by itself: it becomes a card in the chat with what would happen, and only the user's
[Apply] runs it, through the same services as the web's own buttons, with the user's permissions checked again.

Relaunch follows the protocol form's rules:
- changed parameters always restart (continuing with other values would mix results);
- without changes, a failed or aborted protocol continues (restart is offered too); a finished one restarts;
- with protocols depending on it, the user chooses "only this one" (they are reset and lose their outputs) or
  "the whole workflow" (they run again); nothing is chosen for them.
Only parameters the user sees in the form can change, never an input (a pointer to another protocol's output).

Duplicate makes a copy with the changes asked, launched only when the user ticks it on the card.

On a protocol and everything depending on it (its subworkflow), the card lists every protocol it touches and the
apply refuses when that list changed since (nothing the user did not see is touched):
- copy the subworkflow (the copies linked among themselves, as the graph's copy does), optionally launched;
- reset it: its results are cleared, nothing may be running;
- delete it (with the delete switch only): nothing may be running, the card lists every result lost and the user
  confirms by writing how many protocols go.

A protocol is renamed or its comment changed (the graph's own rename).

Schedule: a protocol waits and starts by itself when the protocols chosen finish (besides its own inputs); never
one already running or finished (copy it instead), never waiting for a protocol that failed or that depends on it.

A tag is added by its name to one or more protocols (a tag the project does not have yet is created), or taken
off them (the tag stays in the project).

Delete (only when the administrator allows it besides proposing) is the one that cannot be undone, so: protocols
only (never projects), never a running one, never one whose depending protocols run or have results (as the web's
own delete refuses), the card lists everything that is lost, and the user confirms by writing its number.
"""
from typing import Any, Dict, List, Optional, Tuple

ACTIVE_STATUSES = ("running", "launched", "scheduled")
CONTINUABLE_STATUSES = ("failed", "aborted", "interrupted")
NEVER_RUN_STATUSES = ("new", "saved", "")
MAX_CHANGES = 12
MAX_SUBWORKFLOW = 60
MAX_TAGGED = 50
MAX_TAG_CHARS = 60
MAX_NAME_CHARS = 200
MAX_COMMENT_CHARS = 4000
MAX_WAIT_FOR = 10
MAX_MANY = 20
SCHEDULABLE_STATUSES = ("new", "saved", "", "failed", "aborted", "interrupted")


class ProposalError(ValueError):
    """Why a proposal cannot be made or applied, in words for the model and the user."""


def _sameType(current: Any, value: Any, label: str) -> Any:
    """The new value in the type of the current one."""
    if isinstance(current, bool):
        if isinstance(value, bool):
            return value
        text = str(value).strip().lower()
        if text in ("true", "yes", "1", "sí", "si", "on"):
            return True
        if text in ("false", "no", "0", "off"):
            return False
        raise ProposalError("%s takes yes or no, not %r" % (label, value))
    if isinstance(current, int):
        try:
            number = float(value)
        except (TypeError, ValueError):
            raise ProposalError("%s takes a whole number, not %r" % (label, value))
        if number != int(number):
            raise ProposalError("%s takes a whole number, not %r" % (label, value))
        return int(number)
    if isinstance(current, float):
        try:
            return float(value)
        except (TypeError, ValueError):
            raise ProposalError("%s takes a number, not %r" % (label, value))
    if isinstance(current, (dict, list)):
        raise ProposalError("%s cannot be changed from the chat; open the protocol's form" % label)
    return str(value)


def _choiceIndex(param: Dict[str, Any], current: Any, value: Any) -> Any:
    """A list of options keeps the position of the one chosen: an option given by its text is its position."""
    choices = param.get("choices") or []
    if not choices or isinstance(current, bool) or not isinstance(current, int) or not isinstance(value, str):
        return value
    text = value.strip()
    try:
        float(text)
        return value
    except ValueError:
        pass
    for position, choice in enumerate(choices):
        if choice.strip().lower() == text.lower():
            return position
    raise ProposalError("%s takes one of: %s" % (param["label"], ", ".join(choices)))


def parameterChanges(storedParams: Dict[str, Any], help_: Optional[Dict[str, Any]],
                     changes: Dict[str, Any]) -> List[Dict[str, Any]]:
    """[{name, label, from, to}] of the changes asked, checked: only visible, non-input params of the form."""
    if not isinstance(changes, dict):
        raise ProposalError("The changes must be parameter names with their new values")
    if len(changes) > MAX_CHANGES:
        raise ProposalError("Too many changes at once")
    visible = {param["name"]: param for param in (help_ or {}).get("params") or []}
    checked = []
    for name, value in changes.items():
        param = visible.get(name)
        if param is None or name not in storedParams:
            raise ProposalError("The protocol has no parameter called %s in its form (protocol_details, or "
                                "search_help for one not added yet, gives their names)" % name)
        if param.get("pointer"):
            raise ProposalError("%s is an input; inputs cannot be changed from the chat" % param["label"])
        current = storedParams[name]
        value = _choiceIndex(param, current, value)
        new = _sameType(current, value, param["label"])
        if new != current:
            checked.append({"name": name, "label": param["label"], "from": current, "to": new})
    return checked


# The protocol's name and comment: changed with a rename, never with a relaunch
NAME_PARAMS = {"runName", "_objComment", "comment"}


def relaunchModes(status: str, changed: bool) -> Tuple[str, List[str]]:
    """(the mode proposed, the modes the user may pick)."""
    status = (status or "").lower()
    if status in ACTIVE_STATUSES:
        raise ProposalError("The protocol is %s; it has to be stopped first" % status)
    if changed or status in NEVER_RUN_STATUSES:
        return "restart", ["restart"]
    if status in CONTINUABLE_STATUSES:
        return "continue", ["continue", "restart"]
    return "restart", ["restart"]


def relaunchCard(projectId: int, protocol: Dict[str, Any], help_: Optional[Dict[str, Any]], changes: Dict[str, Any],
                 preflight: Dict[str, Any], reason: str = "", queue: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """queue: the queue it goes to, checked (assistant_queues.queueChoice); None leaves it as it is."""
    if any(name in NAME_PARAMS for name in changes or {}):
        raise ProposalError("A relaunch does not rename: use propose_rename for the name or the comment; it "
                            "changes them without launching anything")
    checked = parameterChanges(protocol.get("params") or {}, help_, changes or {})
    if changes and not checked and queue is None:
        raise ProposalError("Those are already the protocol's values; nothing would change")
    mode, modes = relaunchModes(protocol.get("status"), bool(checked))
    rootId = str(protocol["protocolId"])
    children = [{"protocolId": str(item.get("protocolId")), "label": item.get("runName") or "",
                 "status": item.get("status") or "", "active": bool(item.get("active"))}
                for item in (preflight or {}).get("affectedProtocols") or []
                if str(item.get("protocolId")) != rootId]
    return {"kind": "action", "action": "relaunch", "projectId": int(projectId), "protocolId": rootId,
            "label": protocol.get("label") or "", "className": protocol.get("className") or "",
            "status": protocol.get("status") or "", "mode": mode, "modes": modes, "changes": checked,
            "children": children, "reason": str(reason or "")[:500],
            **({"queue": queue} if queue is not None else {})}


def stopCard(projectId: int, protocol: Dict[str, Any], reason: str = "") -> Dict[str, Any]:
    status = (protocol.get("status") or "").lower()
    if status not in ACTIVE_STATUSES:
        raise ProposalError("The protocol is %s, not running or waiting: there is nothing to stop" % (status or "new"))
    return {"kind": "action", "action": "stop", "projectId": int(projectId),
            "protocolId": str(protocol["protocolId"]), "label": protocol.get("label") or "",
            "className": protocol.get("className") or "", "status": status, "reason": str(reason or "")[:500]}


def nextStepCard(projectId: int, source: Optional[Dict[str, Any]], help_: Optional[Dict[str, Any]],
                 reason: str = "") -> Dict[str, Any]:
    """source: the protocol it goes after; None for one on its own (e.g. a mask made from its geometry)."""
    if help_ is None:
        raise ProposalError("That protocol is not installed (use search_help to find one that is)")
    return {"kind": "action", "action": "next", "projectId": int(projectId),
            "protocolId": str(source["protocolId"]) if source else "", "label": (source or {}).get("label") or "",
            "nextClassName": help_["className"], "nextLabel": help_.get("label") or help_["className"],
            "reason": str(reason or "")[:500]}


def duplicateCard(projectId: int, protocol: Dict[str, Any], help_: Optional[Dict[str, Any]],
                  changes: Dict[str, Any], reason: str = "", launch: bool = False) -> Dict[str, Any]:
    checked = parameterChanges(protocol.get("params") or {}, help_, changes or {})
    return {"kind": "action", "action": "duplicate", "projectId": int(projectId),
            "protocolId": str(protocol["protocolId"]), "label": protocol.get("label") or "",
            "className": protocol.get("className") or "", "status": protocol.get("status") or "",
            "changes": checked, "launch": bool(launch), "reason": str(reason or "")[:500]}


def _listed(items: List[Dict[str, Any]], withOutputs: bool = False) -> List[Dict[str, Any]]:
    listed = []
    for item in items:
        entry = {"protocolId": str(item["protocolId"]), "label": item.get("label") or "",
                 "status": item.get("status") or ""}
        if withOutputs:
            entry["outputs"] = [{"name": output.get("outputName") or "", "type": output.get("setClassName") or "",
                                 "size": output.get("size")} for output in item.get("outputs") or []]
        listed.append(entry)
    return listed


def _checkedSize(items: List[Dict[str, Any]]) -> None:
    if not items:
        raise ProposalError("The protocol is not in the project any more")
    if len(items) > MAX_SUBWORKFLOW:
        raise ProposalError("That is %d protocols; from the chat at most %d at once (use the project's graph)"
                            % (len(items), MAX_SUBWORKFLOW))


def _nothingRunning(items: List[Dict[str, Any]], doing: str) -> None:
    running = [item for item in items if item.get("active") or (item.get("status") or "").lower() in ACTIVE_STATUSES]
    if running:
        raise ProposalError("%s while protocols in it run (%s): stop them first" % (
            doing, ", ".join("#%s" % item["protocolId"] for item in running)))


def subworkflowCard(action: str, projectId: int, items: List[Dict[str, Any]], reason: str = "",
                    launch: bool = False) -> Dict[str, Any]:
    """A card for a protocol and everything depending on it (items: the root first, each with its outputs for a
    reset or a delete)."""
    _checkedSize(items)
    root = items[0]
    card = {"kind": "action", "action": action, "projectId": int(projectId), "protocolId": str(root["protocolId"]),
            "label": root.get("label") or "", "className": root.get("className") or "",
            "status": root.get("status") or "", "reason": str(reason or "")[:500]}
    if action == "copyworkflow":
        card.update(protocols=_listed(items), launch=bool(launch))
    elif action == "reset":
        _nothingRunning(items, "It cannot be reset")
        if not any(item.get("outputs") for item in items) and all(
                (item.get("status") or "").lower() in NEVER_RUN_STATUSES for item in items):
            raise ProposalError("Nothing there has run yet: there is nothing to reset")
        card.update(protocols=_listed(items, True))
    elif action == "deletefrom":
        _nothingRunning(items, "It cannot be deleted")
        card.update(protocols=_listed(items, True))
    else:
        raise ProposalError("Unknown action: %s" % action)
    return card


def sameProtocols(expected: Optional[List[str]], items: List[Dict[str, Any]]) -> None:
    """The protocols the user saw on the card are still the ones it would touch."""
    now = sorted(str(item["protocolId"]) for item in items)
    if sorted(str(item) for item in expected or []) != now:
        raise ProposalError("The protocols depending on it changed since the card was made; ask again")


def deleteFromChecks(items: List[Dict[str, Any]], expected: Optional[List[str]], confirm: Optional[str]) -> None:
    _checkedSize(items)
    sameProtocols(expected, items)
    _nothingRunning(items, "It cannot be deleted")
    if str(confirm or "").strip() != str(len(items)):
        raise ProposalError("Write how many protocols are deleted (%d) to confirm" % len(items))


def tagTitle(title: Any) -> str:
    text = " ".join(str(title or "").split())
    if not text:
        raise ProposalError("Say the tag's name")
    if len(text) > MAX_TAG_CHARS:
        raise ProposalError("A tag's name has at most %d characters" % MAX_TAG_CHARS)
    return text


def tagToRemove(tagged: Dict[str, List[str]], projectTags: List[Dict[str, Any]]) -> str:
    """The tag to take off when the user did not name it: the only one those protocols have."""
    names = {str(tag.get("id")): str(tag.get("title") or "") for tag in projectTags or []}
    found = list(dict.fromkeys(names[tagId] for ids in tagged.values() for tagId in ids if tagId in names))
    if not found:
        raise ProposalError("Those protocols have no tags")
    if len(found) > 1:
        raise ProposalError("They have the tags %s: ask the user which one to take off" % ", ".join(found))
    return found[0]


def tagCard(projectId: int, protocols: List[Dict[str, Any]], title: str, existing: Optional[Dict[str, Any]],
            tagged: Dict[str, List[str]], reason: str = "", remove: bool = False) -> Dict[str, Any]:
    """protocols: the ones to tag (or untag, with remove); existing: the project's tag with that name, if any;
    tagged: each protocol's tag ids now. "already": the protocol has the tag now."""
    if not protocols:
        raise ProposalError("Say which protocols")
    if len(protocols) > MAX_TAGGED:
        raise ProposalError("At most %d protocols at once" % MAX_TAGGED)
    title = tagTitle(title)
    already = [str(item["protocolId"]) for item in protocols
               if existing and existing["id"] in tagged.get(str(item["protocolId"]), [])]
    if remove:
        if existing is None:
            raise ProposalError("The project has no tag called %s" % title)
        if not already:
            raise ProposalError("None of those protocols has the tag %s" % existing["title"])
    elif len(already) == len(protocols):
        raise ProposalError("Those protocols already have the tag %s" % title)
    return {"kind": "action", "action": "untag" if remove else "tag", "projectId": int(projectId),
            "protocolId": str(protocols[0]["protocolId"]), "label": protocols[0].get("label") or "",
            "tag": existing["title"] if existing else title, "newTag": existing is None,
            "color": (existing or {}).get("color"),
            "protocols": [dict(entry, already=entry["protocolId"] in already) for entry in _listed(protocols)],
            "reason": str(reason or "")[:500]}


def blockingChildren(children: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The depending protocols that stop a delete: running ones and ones with results."""
    return [child for child in children if child.get("active") or child.get("hasOutputs")]


def deleteCard(projectId: int, protocol: Dict[str, Any], outputs: List[Dict[str, Any]],
               children: List[Dict[str, Any]], reason: str = "") -> Dict[str, Any]:
    status = (protocol.get("status") or "").lower()
    if status in ACTIVE_STATUSES:
        raise ProposalError("The protocol is %s; it cannot be deleted while it runs" % status)
    blocking = blockingChildren(children)
    if blocking:
        raise ProposalError("Protocols depending on it are running or have results (%s); they would have to be "
                            "deleted first, from the project's graph" % ", ".join("#%s" % child["protocolId"]
                                                                                  for child in blocking))
    return {"kind": "action", "action": "delete", "projectId": int(projectId),
            "protocolId": str(protocol["protocolId"]), "label": protocol.get("label") or "",
            "className": protocol.get("className") or "", "status": status,
            "outputs": [{"name": item.get("outputName") or "", "type": item.get("setClassName") or "",
                         "size": item.get("size")} for item in outputs or []],
            "children": [{"protocolId": str(child["protocolId"]), "label": child.get("label") or "",
                          "status": child.get("status") or ""} for child in children],
            "reason": str(reason or "")[:500]}


def applyChecks(protocol: Optional[Dict[str, Any]], help_: Optional[Dict[str, Any]], action: str, mode: str,
                scope: Optional[str], changes: Dict[str, Any], hasChildren: bool,
                confirm: Optional[str] = None, children: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    """Check again, as things are now, what the user confirmed; the params to send for a relaunch or a copy."""
    if protocol is None:
        raise ProposalError("The protocol is not in the project any more")
    if action == "stop":
        stopCard(0, protocol)
        return {}
    if action == "duplicate":
        checked = parameterChanges(protocol.get("params") or {}, help_, changes or {})
        return {"params": {item["name"]: item["to"] for item in checked}}
    if action == "delete":
        if str(confirm or "").strip().lstrip("#") != str(protocol["protocolId"]):
            raise ProposalError("Write the protocol's number (%s) to confirm the delete" % protocol["protocolId"])
        deleteCard(0, protocol, [], children or [])
        return {}
    if action != "relaunch":
        raise ProposalError("Unknown action: %s" % action)
    checked = parameterChanges(protocol.get("params") or {}, help_, changes or {})
    _, modes = relaunchModes(protocol.get("status"), bool(checked))
    if mode not in modes:
        raise ProposalError("The protocol cannot %s now (it is %s)" % (mode, protocol.get("status") or "new"))
    if scope not in ("single", "all"):
        if hasChildren:
            raise ProposalError("Choose whether to relaunch only this protocol or its whole workflow")
        scope = "single"
    return {"params": {item["name"]: item["to"] for item in checked}, "mode": mode, "scope": scope}


def renameCard(projectId: int, protocol: Dict[str, Any], currentComment: str, name: Optional[str],
               comment: Optional[str], reason: str = "", addToComment: bool = False) -> Dict[str, Any]:
    """name / comment: the new ones (None keeps them); addToComment: the comment goes after the current one."""
    changes = []
    if comment is not None and addToComment and (currentComment or "").strip():
        comment = (currentComment or "").rstrip() + "\n" + str(comment).strip()
    if name is not None:
        name = " ".join(str(name).split())
        if not name:
            raise ProposalError("A protocol's name cannot be empty")
        if len(name) > MAX_NAME_CHARS:
            raise ProposalError("A name has at most %d characters" % MAX_NAME_CHARS)
        if name != (protocol.get("label") or ""):
            changes.append({"field": "name", "from": protocol.get("label") or "", "to": name})
    if comment is not None:
        comment = str(comment).strip()
        if len(comment) > MAX_COMMENT_CHARS:
            raise ProposalError("A comment has at most %d characters" % MAX_COMMENT_CHARS)
        if comment != (currentComment or "").strip():
            changes.append({"field": "comment", "from": currentComment or "", "to": comment})
    if not changes:
        raise ProposalError("Nothing would change: say the new name or the new comment")
    return {"kind": "action", "action": "rename", "projectId": int(projectId),
            "protocolId": str(protocol["protocolId"]), "label": protocol.get("label") or "",
            "className": protocol.get("className") or "", "status": protocol.get("status") or "",
            "changes": changes, "reason": str(reason or "")[:500]}


def renamed(protocol: Dict[str, Any], currentComment: str, changes: List[Dict[str, Any]]) -> Tuple[str, str]:
    """(name, comment) to store: the card's changes on top of what the protocol has now."""
    values = {"name": protocol.get("label") or "", "comment": currentComment or ""}
    for change in changes or []:
        if change.get("field") in values:
            values[change["field"]] = str(change.get("to") or "")
    if not values["name"].strip():
        raise ProposalError("A protocol's name cannot be empty")
    return values["name"], values["comment"]


def scheduleCard(projectId: int, protocol: Dict[str, Any], waitFor: List[Dict[str, Any]],
                 dependingIds: List[str], reason: str = "") -> Dict[str, Any]:
    """protocol: the one to start later; waitFor: the protocols it waits for (each with its status);
    dependingIds: the protocols depending on it (it cannot wait for them: it would wait forever)."""
    status = (protocol.get("status") or "").lower()
    rootId = str(protocol["protocolId"])
    if status in ACTIVE_STATUSES:
        raise ProposalError("Protocol #%s is %s already" % (rootId, status))
    if status not in SCHEDULABLE_STATUSES:
        raise ProposalError("Protocol #%s already finished; to run it again after another one, copy it "
                            "(propose_duplicate) and schedule the copy" % rootId)
    if not waitFor:
        raise ProposalError("Say which protocols it waits for")
    if len(waitFor) > MAX_WAIT_FOR:
        raise ProposalError("At most %d protocols to wait for" % MAX_WAIT_FOR)
    listed = []
    for item in waitFor:
        itemId = str(item["protocolId"])
        itemStatus = (item.get("status") or "").lower()
        if itemId == rootId:
            raise ProposalError("A protocol cannot wait for itself")
        if itemId in {str(other) for other in dependingIds}:
            raise ProposalError("#%s depends on #%s: #%s would wait forever" % (itemId, rootId, rootId))
        if itemStatus in ("failed", "aborted", "interrupted"):
            raise ProposalError("#%s %s: it would never finish; relaunch it first" % (itemId, itemStatus))
        listed.append({"protocolId": itemId, "label": item.get("label") or "", "status": itemStatus,
                       "done": itemStatus == "finished"})
    return {"kind": "action", "action": "schedule", "projectId": int(projectId), "protocolId": rootId,
            "label": protocol.get("label") or "", "className": protocol.get("className") or "", "status": status,
            "waitFor": listed, "reason": str(reason or "")[:500]}


def prerequisitesWith(current: Any, waitFor: List[str]) -> str:
    """The protocol's wait list (comma separated) with the new ones."""
    ids = [token for token in str(current or "").replace(";", ",").replace(" ", ",").split(",") if token.strip()]
    for item in waitFor:
        if str(item) not in ids:
            ids.append(str(item))
    return ",".join(ids)


def manyItems(action: str, protocols: List[Dict[str, Any]],
              depending: Dict[str, List[str]]) -> List[Dict[str, Any]]:
    """Several protocols stopped or relaunched at once, each as it would be alone. depending: each protocol's
    depending protocols. skip: why one is left out (stopped already, or running)."""
    if action not in ("stopmany", "relaunchmany"):
        raise ProposalError("Unknown action: %s" % action)
    if not protocols:
        raise ProposalError("Say which protocols")
    if len(protocols) > MAX_MANY:
        raise ProposalError("At most %d protocols at once" % MAX_MANY)
    ids = [str(item["protocolId"]) for item in protocols]
    items = []
    for protocol in protocols:
        protocolId = str(protocol["protocolId"])
        status = (protocol.get("status") or "").lower()
        item = {"protocolId": protocolId, "label": protocol.get("label") or "", "status": status, "skip": None}
        if action == "stopmany":
            if status not in ACTIVE_STATUSES:
                item["skip"] = "not running"
        elif status in ACTIVE_STATUSES:
            item["skip"] = "running: stop it first"
        else:
            inside = [other for other in ids if other != protocolId and other in (depending.get(protocolId) or [])]
            if inside:
                raise ProposalError("#%s depends on #%s: relaunch #%s with its whole workflow instead" % (
                    inside[0], protocolId, protocolId))
            item["mode"], item["modes"] = relaunchModes(status, False)
            item["children"] = list(depending.get(protocolId) or [])
        items.append(item)
    if not any(item["skip"] is None for item in items):
        raise ProposalError("None of them is running: there is nothing to stop" if action == "stopmany" else
                            "They are all running: stop them first")
    return items


def manyCard(projectId: int, action: str, protocols: List[Dict[str, Any]], depending: Dict[str, List[str]],
             reason: str = "") -> Dict[str, Any]:
    items = manyItems(action, protocols, depending)
    doing = [item for item in items if item["skip"] is None]
    return {"kind": "action", "action": action, "projectId": int(projectId), "protocolId": doing[0]["protocolId"],
            "label": doing[0]["label"], "items": items,
            # Relaunched: whether some go on where they stopped, and whether some have protocols after them
            "canContinue": any(item.get("mode") == "continue" for item in doing),
            "needsScope": any(item.get("children") for item in doing),
            "reason": str(reason or "")[:500]}


def manyChecks(action: str, protocols: List[Dict[str, Any]], depending: Dict[str, List[str]],
               listed: List[str], restartAll: bool, scope: Optional[str]) -> Dict[str, Any]:
    """Check again, as things are now, the protocols the card listed: {ids, modes, scope}."""
    items = manyItems(action, protocols, depending)
    doing = [item for item in items if item["skip"] is None]
    if sorted(item["protocolId"] for item in doing) != sorted(str(item) for item in listed or []):
        raise ProposalError("The protocols changed since the card (some started or stopped): ask again")
    if action == "stopmany":
        return {"ids": [item["protocolId"] for item in doing]}
    if scope not in ("single", "all"):
        if any(item.get("children") for item in doing):
            raise ProposalError("Choose whether to relaunch only these protocols or each with its whole workflow")
        scope = "single"
    return {"ids": [item["protocolId"] for item in doing], "scope": scope,
            "modes": {item["protocolId"]: "restart" if restartAll else item["mode"] for item in doing}}
