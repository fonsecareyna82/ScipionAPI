"""Joining outputs into one set: what the card checks and the protocol it adds."""
import pytest

from app.backend.api.services import assistant_union as union
from app.backend.api.services.assistant_actions import ProposalError

PROTOCOLS = {"45": {"protocolId": "45", "label": "extract", "status": "finished"},
             "52": {"protocolId": "52", "label": "extract 2", "status": "finished"},
             "60": {"protocolId": "60", "label": "ctf", "status": "finished"},
             "70": {"protocolId": "70", "label": "refine", "status": "running"},
             "80": {"protocolId": "80", "label": "map", "status": "finished"},
             "81": {"protocolId": "81", "label": "fsc", "status": "finished"},
             "82": {"protocolId": "82", "label": "fsc 2", "status": "finished"}}
OUTPUTS = {"45": [{"outputName": "outputParticles", "setClassName": "SetOfParticles", "size": 1000}],
           "52": [{"outputName": "outputParticles", "setClassName": "SetOfParticles", "size": 500}],
           "60": [{"outputName": "outputCTF", "setClassName": "SetOfCTF", "size": 30}],
           "70": [{"outputName": "outputParticles", "setClassName": "SetOfParticles", "size": 5}],
           "80": [{"outputName": "outputVolume", "setClassName": "Volume", "size": None}],
           "81": [{"outputName": "outputFSC", "setClassName": "FSC", "size": None}],
           "82": [{"outputName": "outputFSC", "setClassName": "FSC", "size": None}]}


def _plan(inputs, removeDuplicates=None):
    return union.plan(inputs, removeDuplicates, "", PROTOCOLS.get, lambda pid: OUTPUTS.get(pid, []))


def test_SetsOfTheSameKindAreJoined():
    data = _plan([{"protocolId": "45"}, {"protocolId": "#52", "output": "outputParticles"}], True)
    assert data["total"] == 1500 and data["kind"] == "SetOfParticles" and data["removeDuplicates"] is True
    protocol = union.workflowProtocol(data, 1070)
    assert protocol["object.className"] == "ProtUnionSet" and protocol["object.id"] == "1070"
    assert protocol["inputSets"] == ["45.outputParticles", "52.outputParticles"]
    assert protocol["ignoreDuplicates"] is True and protocol["inputType"] == union.ANY_TYPE
    card = union.card(7, data, "you asked")
    assert card["action"] == "union" and card["total"] == 1500 and card["type"] == "SetOfParticles"


def test_WhatCannotBeJoined():
    with pytest.raises(ProposalError, match="two or more"):
        _plan([{"protocolId": "45"}])
    with pytest.raises(ProposalError, match="same kind"):
        _plan([{"protocolId": "45"}, {"protocolId": "60"}])
    with pytest.raises(ProposalError, match="twice"):
        _plan([{"protocolId": "45"}, {"protocolId": "45"}])
    with pytest.raises(ProposalError, match="not finished"):
        _plan([{"protocolId": "45"}, {"protocolId": "70"}])
    with pytest.raises(ProposalError, match="same kind"):
        _plan([{"protocolId": "80"}, {"protocolId": "45"}])
    with pytest.raises(ProposalError, match="Only sets"):
        _plan([{"protocolId": "81"}, {"protocolId": "82"}])
