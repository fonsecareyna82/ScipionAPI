"""A project's final results: the card that marks an output (or no longer)."""
import pytest

from app.backend.api.services.assistant_actions import ProposalError
from app.backend.api.services.project_results import resultCard

PROTOCOLS = {"145": {"protocolId": "145", "label": "refine", "status": "finished"},
             "150": {"protocolId": "150", "label": "refine 2", "status": "running"}}
OUTPUTS = {"145": [{"outputName": "outputVolume", "setClassName": "Volume", "size": None},
                   {"outputName": "outputParticles", "setClassName": "SetOfParticles", "size": 900}]}


def _card(protocolId, output=None, note="", remove=False, marked=()):
    return resultCard(7, protocolId, output, note, remove, PROTOCOLS.get, lambda pid: OUTPUTS.get(pid, []),
                      list(marked))


def test_AnOutputOfAFinishedProtocolIsMarked():
    card = _card("#145", "outputVolume", "  final map,  3.2 Å ")
    assert card["action"] == "markresult" and card["protocolId"] == "145" and card["output"] == "outputVolume"
    assert card["note"] == "final map, 3.2 Å" and card["type"] == "Volume" and card["already"] is False
    with pytest.raises(ProposalError, match="Which output"):
        _card("145")
    with pytest.raises(ProposalError, match="not finished"):
        _card("150", "outputVolume")
    marked = [{"protocolId": "145", "outputName": "outputVolume", "label": "refine", "note": "final"}]
    assert _card("145", "outputVolume", marked=marked)["already"] is True


def test_OnlyAMarkedOutputIsUnmarked():
    marked = [{"protocolId": "145", "outputName": "outputVolume", "label": "refine", "note": "final"}]
    card = _card("145", remove=True, marked=marked)
    assert card["action"] == "unmarkresult" and card["output"] == "outputVolume" and card["note"] == "final"
    with pytest.raises(ProposalError, match="no output marked"):
        _card("150", remove=True, marked=marked)


def test_TheReportTakesWhatLedToSeveralProtocols(monkeypatch):
    from app.backend.api.services import workflow_report

    rows = [{"protocolId": pid} for pid in ("1", "2", "3", "4", "5")]
    parents = {"4": ["1", "2"], "5": ["3"]}
    monkeypatch.setattr(workflow_report.HelpChatPostgresqlMapper, "projectProtocols", lambda self, projectId: rows)
    monkeypatch.setattr(workflow_report.AssistantPostgresqlMapper, "ancestors", lambda self, projectId, pid: [
        {"protocolId": parent} for parent in parents.get(str(pid), [])])

    class Mapper:
        db = None

    assert workflow_report.protocolIdsOf(Mapper(), 7, ["4", "5"]) == ["1", "2", "3", "4", "5"]
    assert workflow_report.protocolIdsOf(Mapper(), 7, "5") == ["3", "5"]
    with pytest.raises(ValueError, match="no protocol 9"):
        workflow_report.protocolIdsOf(Mapper(), 7, ["4", "9"])


def test_AFileIsKeptOnlyUnderTheBrowsersRoot(tmp_path, monkeypatch):
    from fastapi import HTTPException

    from app.backend.api.services.project_service import ProjectService

    service = ProjectService.__new__(ProjectService)
    monkeypatch.setattr(ProjectService, "_resolveFsRootForWrite", lambda self, pid, mapper=None, projectId=None:
                        tmp_path.resolve())
    answer = service.saveToBrowserFolder(None, 7, str(tmp_path / "reports"), "sub/../final", b"%PDF", ".pdf")
    assert answer["filename"] == "final.pdf" and (tmp_path / "reports" / "final.pdf").read_bytes() == b"%PDF"
    with pytest.raises(HTTPException):
        service.saveToBrowserFolder(None, 7, "/etc", "x.pdf", b"x", ".pdf")
