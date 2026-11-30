"""Telling a user when protocols end: the card the assistant proposes, and the notice when a run ends."""
import pytest

from app.backend.api.services import notify_events
from app.backend.api.services.assistant_actions import ProposalError
from app.backend.api.services.assistant_alerts import alertCard

RUNNING = {"protocolId": "137", "label": "3D H", "status": "running"}
WAITING = {"protocolId": "140", "label": "refine", "status": "scheduled"}
DONE = {"protocolId": "111", "label": "3D H", "status": "finished"}


def test_AnAlertIsForProtocolsStillToEnd():
    card = alertCard(7, [RUNNING, WAITING], ["137", "140"], [], "you asked")
    assert card["action"] == "alert" and card["protocolId"] == "137"
    assert [item["protocolId"] for item in card["protocols"]] == ["137", "140"]
    with pytest.raises(ProposalError, match="finished"):
        alertCard(7, [DONE], ["111"], [])
    with pytest.raises(ProposalError, match="no protocol 9"):
        alertCard(7, [None], ["9"], [])
    with pytest.raises(ProposalError, match="already told"):
        alertCard(7, [RUNNING], ["137"], ["137"])
    # One already asked for among others: kept, and said
    assert alertCard(7, [RUNNING, WAITING], ["137", "140"], ["137"])["protocols"][0]["already"] is True


def test_NoLongerToldOnlyOfWhatWasAsked():
    card = alertCard(7, [DONE], ["111"], ["111"], stop=True)
    assert card["action"] == "unalert"
    with pytest.raises(ProposalError, match="not waiting"):
        alertCard(7, [RUNNING], ["137"], [], stop=True)


def test_HowARunEndedIsToldToWhoAsked(monkeypatch):
    run = {"id": 5, "projectId": 7, "projectPath": "/data/Workflow_2D", "protocolId": "137",
           "protocolClassName": "ProtCryoSparc3DClassification", "protocolLabel": "3D H", "userId": 3,
           "ownerId": 4, "startedAt": None, "endedAt": None}
    ended = []
    notices = []
    monkeypatch.setattr(notify_events.NotificationsPostgresqlMapper, "runOf", lambda self, runId: run)
    mapper = __import__("app.backend.mapper.assistant_mapper", fromlist=["x"]).AssistantPostgresqlMapper
    monkeypatch.setattr(mapper, "endAlerts", lambda self, projectId, protocolId, status: ended.append(
        (projectId, protocolId, status)) or [9])
    monkeypatch.setattr(notify_events, "_notify", lambda db, userIds, kind, title, body="", link="": notices.append(
        (sorted(userIds), kind, title)) or [len(notices)])
    assert notify_events.runEnded(None, 5, "aborted") == [1]
    assert ended == [(7, "137", "aborted")]
    assert notices == [([9], "protocol.ended", "#137 3D H was stopped in Workflow_2D")]
    # A run still going on is not an end
    assert notify_events.runEnded(None, 5, "running") == [] and len(ended) == 1


def test_ANumberTakenFromAnOutputGoesAsTheFormSendsIt():
    from app.backend.mapper.assistant_mapper import AssistantPostgresqlMapper

    class Db:
        def fetchAll(self, sql, values):
            return [{"inputName": "boxSize", "parentProtocolId": "11", "parentOutputName": "boxSizeEven",
                     "objectClassName": "Integer"},
                    {"inputName": "inputMicrographs", "parentProtocolId": "20",
                     "parentOutputName": "outputMicrographs", "objectClassName": "SetOfMicrographs"}]

    mapper = AssistantPostgresqlMapper(Db())
    assert mapper.pointerParams(7, "199") == {"boxSize": "11.boxSizeEven", "inputMicrographs": "20.outputMicrographs"}
    assert mapper.pointerParams(7, "199", forForm=True) == {
        "boxSize": {"pointerMode": True, "value": "11.boxSizeEven"}, "inputMicrographs": "20.outputMicrographs"}
