"""Sending a protocol to a queue from the assistant: the server's queues and the queue a relaunch takes."""
import pytest

from app.backend.api.services import assistant_queues as queues
from app.backend.api.services.assistant_actions import ProposalError

HOST = {"mandatory": False, "defaultQueueName": "cpu", "queues": [
    {"name": "cpu", "params": [{"variableName": "JOB_MEMORY", "value": "8000", "label": "Memory (MB)", "help": ""}]},
    {"name": "gpu", "params": [{"variableName": "JOB_MEMORY", "value": "16000", "label": "Memory (MB)", "help": ""},
                               {"variableName": "JOB_TIME", "value": "24", "label": "Time (hours)", "help": ""}]}]}
AVAILABLE = queues.queuesOf(HOST)


def test_TheServersQueuesWithTheirValues():
    assert AVAILABLE["defaultQueue"] == "cpu" and AVAILABLE["mandatory"] is False
    assert AVAILABLE["queues"][1] == {"name": "gpu", "values": [
        {"name": "JOB_MEMORY", "label": "Memory (MB)", "default": "16000", "help": ""},
        {"name": "JOB_TIME", "label": "Time (hours)", "default": "24", "help": ""}]}
    assert queues.queuesOf(None) == {"queues": [], "mandatory": False, "defaultQueue": None}


def test_AQueueTakesItsDefaultsAndTheValuesAsked():
    choice = queues.queueChoice({"name": "GPU", "values": [{"name": "Time (hours)", "value": "12"}]}, AVAILABLE, {})
    assert choice == {"name": "gpu", "values": [{"name": "JOB_MEMORY", "label": "Memory (MB)", "value": "16000"},
                                                {"name": "JOB_TIME", "label": "Time (hours)", "value": "12"}]}
    assert queues.formParams(choice) == {"JOB_MEMORY": "16000", "JOB_TIME": "12", "_useQueue": True,
                                         "_queueName": "gpu",
                                         "_queueParams": {"JOB_MEMORY": "16000", "JOB_TIME": "12"}}
    # It ran in that queue already: its own values stay unless asked
    stored = {"_useQueue": True, "_queueParams": '["gpu", {"JOB_MEMORY": "64000", "JOB_TIME": "48"}]'}
    assert [item["value"] for item in queues.queueChoice({"name": "gpu"}, AVAILABLE, stored)["values"]] == \
        ["64000", "48"]
    assert queues.queueChoice(None, AVAILABLE, {}) is None and queues.formParams(None) == {}


def test_WithoutAQueueOrAWrongOne():
    assert queues.formParams(queues.queueChoice({"name": "none"}, AVAILABLE, {})) == {"_useQueue": False}
    with pytest.raises(ProposalError, match="the queues are: cpu, gpu"):
        queues.queueChoice({"name": "fast"}, AVAILABLE, {})
    with pytest.raises(ProposalError, match="has no value JOB_GPUS"):
        queues.queueChoice({"name": "cpu", "values": [{"name": "JOB_GPUS", "value": "2"}]}, AVAILABLE, {})
    with pytest.raises(ProposalError, match="every protocol through a queue"):
        queues.queueChoice("none", queues.queuesOf(dict(HOST, mandatory=True)), {})
    with pytest.raises(ProposalError, match="no queues"):
        queues.queueChoice("gpu", queues.queuesOf({}), {})


def test_ARelaunchCardCanOnlyChangeItsQueue():
    from app.backend.api.services.assistant_actions import relaunchCard

    protocol = {"protocolId": "37", "label": "2D", "className": "Prot2D", "status": "failed", "params": {}}
    choice = queues.queueChoice("gpu", AVAILABLE, {})
    card = relaunchCard(7, protocol, {"params": []}, {}, {}, "more memory", choice)
    assert card["queue"]["name"] == "gpu" and card["changes"] == []
    assert "queue" not in relaunchCard(7, protocol, {"params": []}, {}, {}, "as it is")
