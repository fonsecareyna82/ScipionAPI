"""Sending a protocol to a queue of the cluster from the AI assistant ("relaunch it in the gpu queue with 64 GB and
12 h"): the server's queues as its host settings define them (hosts.conf, the ones the protocol form offers), and the
queue a relaunch card proposes, checked, with the values the form sends (_useQueue, _queueName, _queueParams)."""
import json
from typing import Any, Dict, List, Optional

from app.backend.api.services.assistant_actions import ProposalError

NO_QUEUE = ("", "none", "no", "no queue", "without queue", "local")


def queuesOf(hostSettings: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """The server's queues with their values (name, label, default, help), whether one is mandatory and which is
    the default; as the protocol form shows them."""
    host = hostSettings or {}
    queues = []
    for queue in host.get("queues") or []:
        name = str(queue.get("name") or "").strip()
        if not name:
            continue
        queues.append({"name": name, "values": [
            {"name": str(param.get("variableName") or ""), "label": str(param.get("label") or ""),
             "default": str(param.get("value") or ""), "help": str(param.get("help") or "")}
            for param in queue.get("params") or [] if param.get("variableName")]})
    return {"queues": queues, "mandatory": bool(host.get("mandatory")),
            "defaultQueue": str(host.get("defaultQueueName") or "") or None}


def _currentQueue(storedParams: Dict[str, Any]) -> Dict[str, Any]:
    """The queue the protocol ran in, if any: {name, values} from its stored _queueParams."""
    if not storedParams.get("_useQueue"):
        return {}
    raw = storedParams.get("_queueParams")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raw = None
    name = str(storedParams.get("_queueName") or "")
    values: Dict[str, Any] = {}
    if isinstance(raw, list) and len(raw) == 2 and isinstance(raw[1], dict):
        name, values = str(raw[0] or name), raw[1]
    elif isinstance(raw, dict):
        values = raw
    return {"name": name, "values": {str(key): str(value) for key, value in values.items()}}


def queueChoice(wanted: Any, available: Dict[str, Any], storedParams: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The queue a relaunch goes to, checked: None when it is not changed; {"name": ""} to run it without a queue;
    else {name, values: [{name, label, value}]}: the queue's defaults, the protocol's own values when it ran in
    it, and the ones asked."""
    if not wanted:
        return None
    if isinstance(wanted, str):
        wanted = {"name": wanted}
    if not isinstance(wanted, dict):
        raise ProposalError("The queue must be a name with its values")
    name = str(wanted.get("name") or "").strip()
    queues = {queue["name"]: queue for queue in available.get("queues") or []}
    if name.lower() in NO_QUEUE:
        if available.get("mandatory"):
            raise ProposalError("This server runs every protocol through a queue: choose one of %s" % (
                ", ".join(queues) or "its queues"))
        return {"name": "", "values": []}
    if not queues:
        raise ProposalError("This server has no queues: protocols run on its own machines")
    queue = queues.get(name) or next((item for key, item in queues.items() if key.lower() == name.lower()), None)
    if queue is None:
        raise ProposalError("There is no queue %s; the queues are: %s" % (name, ", ".join(queues)))
    values = {item["name"]: item["default"] for item in queue["values"]}
    current = _currentQueue(storedParams or {})
    if current.get("name") == queue["name"]:
        values.update({key: value for key, value in current["values"].items() if key in values})
    asked = wanted.get("values") or {}
    if isinstance(asked, list):
        asked = {str(item.get("name")): item.get("value") for item in asked if isinstance(item, dict)}
    labels = {item["name"]: item for item in queue["values"]}
    for key, value in asked.items():
        match = key if key in labels else next((item["name"] for item in queue["values"]
                                                if item["label"].lower() == str(key).lower()), None)
        if match is None:
            raise ProposalError("The queue %s has no value %s; it has: %s" % (queue["name"], key, ", ".join(
                "%s (%s)" % (item["name"], item["label"]) for item in queue["values"])))
        values[match] = str(value)
    return {"name": queue["name"], "values": [{"name": item["name"], "label": item["label"],
                                               "value": values[item["name"]]} for item in queue["values"]]}


def formParams(choice: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """What the protocol form sends for that queue choice."""
    if choice is None:
        return {}
    if not choice["name"]:
        return {"_useQueue": False}
    values = {item["name"]: item["value"] for item in choice["values"]}
    return dict(values, _useQueue=True, _queueName=choice["name"], _queueParams=values)
