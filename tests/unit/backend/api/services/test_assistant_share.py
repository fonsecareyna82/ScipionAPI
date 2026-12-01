"""Sharing a project from the chat: who is found for each name, never told to the model."""
import json

import pytest

from app.backend.api.services import assistant_share
from app.backend.api.services.assistant_actions import ProposalError

USERS = [{"id": 1, "email": "me@lab.org", "firstName": "Yo", "lastName": "Mismo"},
         {"id": 2, "email": "ana.garcia@lab.org", "firstName": "Ána", "lastName": "García", "institution": "CNB"},
         {"id": 3, "email": "ana.lopez@lab.org", "firstName": "Ana", "lastName": "López"},
         {"id": 4, "email": "pedro@lab.org", "firstName": "Pedro", "lastName": "Ruiz"}]
GROUPS = [{"id": 10, "name": "Cryo-EM facility"}]


def names(found):
    return {item["asked"]: [(match["kind"], match["id"]) for match in item["matches"]] for item in found}


def test_NamesFindPeopleAndGroups():
    found = assistant_share.find(["ana", "Ana Garcia", "pedro@lab.org", "facility", "nobody"], USERS, GROUPS, 1)
    assert names(found) == {"ana": [("user", 2), ("user", 3)], "Ana Garcia": [("user", 2)],
                            "pedro@lab.org": [("user", 4)], "facility": [("group", 10)], "nobody": []}
    # The one who asks is never offered
    assert names(assistant_share.find(["yo"], USERS, GROUPS, 1)) == {"yo": []}
    # A group by the start of its words, not by any piece of them
    assert names(assistant_share.find(["cryo fac", "em"], USERS, GROUPS, 1)) == {"cryo fac": [("group", 10)],
                                                                               "em": [("group", 10)]}


def test_LevelsInWordsAndTheCard():
    assert [assistant_share.level(word) for word in ("view", "read only", "lectura", "", "manage")] == [
        "view", "view", "view", "work", "manage"]
    with pytest.raises(ProposalError, match="view"):
        assistant_share.level("owner")
    with pytest.raises(ProposalError, match="No user or group matches nobody"):
        assistant_share.card(7, "SPA", assistant_share.find(["nobody"], USERS, GROUPS, 1), "view")


def test_WhatIsAppliedIsChecked():
    assert assistant_share.chosen(["3", 2, 2], [10], USERS, GROUPS, 1) == {"userIds": [2, 3], "groupIds": [10]}
    with pytest.raises(ProposalError, match="yourself"):
        assistant_share.chosen([1], [], USERS, GROUPS, 1)
    with pytest.raises(ProposalError, match="Choose who"):
        assistant_share.chosen([], [], USERS, GROUPS, 1)
    with pytest.raises(ProposalError, match="Not found any more: 99"):
        assistant_share.chosen([99], [], USERS, GROUPS, 1)


def test_TheModelHearsHowManyNeverWho():
    from tests.unit.backend.api.services.test_assistant import tools

    card = assistant_share.card(7, "SPA", assistant_share.find(["ana"], USERS, GROUPS, 1), "view", "asked")
    propose = dict(proposeRelaunch=lambda *a: {}, proposeStop=lambda *a: {}, proposeNextStep=lambda *a: {})
    agentTools = tools(proposeShare=lambda *args: card, **propose)
    result, _ = agentTools.call("propose_share", json.dumps({"projectId": 7, "names": ["ana"], "reason": "r"}))
    assert json.loads(result)["shownToTheUser"] == {"action": "share", "level": "view",
                                                    "found": [{"asked": "ana", "matches": 2}]}
    assert "garcia" not in result.lower() and "lab.org" not in result
