"""The resolutions reached in every project, the best first."""
import pytest

from app.backend.api.services import search_resolutions


def output(projectId, protocolId, name="outputFSC"):
    return {"projectId": projectId, "projectPath": "/data/projects/P%d" % projectId, "protocolDbId": protocolId + 900,
            "protocolId": protocolId, "outputName": name, "label": "refine %d" % protocolId, "status": "finished",
            "when": None}


CURVES = {(7, 60): [{"label": "unmasked", "resolution": 3.8}, {"label": "masked", "resolution": 2.914}],
          (7, 70): [{"label": "FSC", "resolution": 4.2}],
          (9, 12): [{"label": "FSC", "resolution": 2.5}],
          (9, 13): [{"label": "FSC", "resolution": None}]}


def read(item):
    if item["protocolId"] == 99:
        raise RuntimeError("unreadable")
    return {"rows": CURVES.get((item["projectId"], item["protocolId"]), [])}


OUTPUTS = [output(7, 60), output(7, 70), output(9, 12), output(9, 13), output(9, 99)]


def test_TheBestFirstWithTheirCurvesAndFinalResults():
    found = search_resolutions.search(OUTPUTS, read, lambda projectId: [{"protocolId": "60"}] if projectId == 7
                                      else [])
    assert [(item["projectId"], item["protocolId"], item["resolution"]) for item in found["results"]] == [
        (9, "12", 2.5), (7, "60", 2.91), (7, "70", 4.2)]
    first = found["results"][1]
    assert first["finalResult"] is True and first["project"] == "P7"
    assert first["curves"] == [{"label": "unmasked", "resolution": 3.8}, {"label": "masked", "resolution": 2.91}]


def test_OnlyTheOnesBetterOrWorseThanAsked():
    found = search_resolutions.search(OUTPUTS, read, lambda projectId: [], betterThan=3)
    assert [item["protocolId"] for item in found["results"]] == ["12", "60"]
    found = search_resolutions.search(OUTPUTS, read, lambda projectId: [], betterThan="4", worseThan=2.6)
    assert [item["protocolId"] for item in found["results"]] == ["60"]
    with pytest.raises(ValueError, match="number of Å"):
        search_resolutions.search(OUTPUTS, read, lambda projectId: [], betterThan="three")
