"""The monitor's thresholds sent to the filters of a running workflow."""
import json
import shutil
from pathlib import Path

import pytest

from app.backend.api.services import monitor_filters as filters
from app.backend.api.services import streaming_monitor as monitor


CTF_PARAMS = {"runName": "ctf consensus", "useDefocus": "true", "minDefocus": "4000.0", "maxDefocus": "40000.0",
              "useAstigmatism": "false", "astigmatism": "1000.0", "useAstigmatismPercentage": "true",
              "astigmatismPer": "0.1", "useResolution": "true", "resolution": "17.0"}
SHIFT_PARAMS = {"rejType": "3", "maxFrameShift": "10.0", "maxMovieShift": "45.0"}


class FakeQueries:
    def __init__(self, rows):
        self.rows = rows

    def listProtocolsOfClasses(self, projectId, classNames):
        return [row for row in self.rows if row["protocolClassName"] in classNames]


def row(protocolId, className, status, params):
    return {"protocolId": str(protocolId), "protocolClassName": className, "status": status,
            "label": params.get("runName") or className, "params": params}


@pytest.fixture
def project(tmp_path, monkeypatch):
    """A project with a running CTF consensus (5), a finished max shift filter (4) and the thresholds kept."""
    rows = [row(4, filters.DRIFT_FILTER, "finished", SHIFT_PARAMS), row(5, filters.CTF_FILTER, "running", CTF_PARAMS)]
    for item in rows:
        (tmp_path / "Runs" / ("%06d_%s" % (int(item["protocolId"]), item["protocolClassName"])) / "extra").mkdir(
            parents=True)
    kept = {"maxResolution": 6.0, "maxAstigmatism": 800.0}
    monkeypatch.setattr(monitor, "_store", lambda mapper: FakeQueries(rows))
    monkeypatch.setattr(monitor, "storedThresholds", lambda mapper, projectId: kept)
    return {"path": str(tmp_path), "rows": rows, "kept": kept}


def limitsFile(project, protocolId=5, className=filters.CTF_FILTER):
    folder = Path(project["path"]) / "Runs" / ("%06d_%s" % (protocolId, className))
    return json.loads((folder / "extra" / filters.LIMITS_FILE).read_text())


def test_what_a_ctf_consensus_judges_by_in_the_monitors_terms():
    assert filters.currentLimits(filters.CTF_FILTER, CTF_PARAMS) == {
        "minDefocus": 4000.0, "maxDefocus": 40000.0, "maxAstigmatism": None, "maxResolution": 17.0}
    off = dict(CTF_PARAMS, useDefocus="false", useResolution="false")
    assert filters.currentLimits(filters.CTF_FILTER, off)["minDefocus"] is None
    assert filters.currentLimits(filters.CTF_FILTER, off)["maxResolution"] is None
    # An open end is no limit
    assert filters.currentLimits(filters.CTF_FILTER, dict(CTF_PARAMS, minDefocus="0", maxDefocus="1000000"))[
        "maxDefocus"] is None


def test_what_a_max_shift_filter_judges_by_depends_on_how_it_rejects():
    assert filters.currentLimits(filters.DRIFT_FILTER, SHIFT_PARAMS) == {"maxFrameShift": 10.0, "maxTotalDrift": 45.0}
    assert filters.currentLimits(filters.DRIFT_FILTER, dict(SHIFT_PARAMS, rejType="0")) == {
        "maxFrameShift": 10.0, "maxTotalDrift": None}
    assert filters.currentLimits(filters.DRIFT_FILTER, dict(SHIFT_PARAMS, rejType="1")) == {
        "maxFrameShift": None, "maxTotalDrift": 45.0}
    assert filters.otherCriteria(filters.DRIFT_FILTER, dict(SHIFT_PARAMS, rejType="2"))


def test_the_ctf_consensus_says_what_else_it_rejects_by():
    assert filters.otherCriteria(filters.CTF_FILTER, CTF_PARAMS) == ["astigmatism above 10% of the defocus"]


def test_the_filters_are_listed_with_what_they_judge_by(project):
    found = filters.workflowFilters(None, 7, project["path"])
    assert [(item["protocolId"], item["kind"], item["running"]) for item in found] == [
        ("4", "drift", False), ("5", "ctf", True)]
    assert found[1]["limits"]["maxResolution"] == 17.0
    assert found[1]["pending"] is False
    # Named by the user, or by its kind
    assert [item["label"] for item in found] == ["Movie max shift", "ctf consensus"]


def test_applying_sends_the_kept_thresholds_to_the_running_filters_only(project):
    results = filters.applyToWorkflow(None, 7, project["path"], "Ana")
    assert {item["protocolId"]: item["result"] for item in results} == {"4": "notRunning", "5": "sent"}

    sent = limitsFile(project)
    assert sent["version"] == 1
    # Its own thresholds only, with the defaults for those the project did not change
    assert sent["limits"] == {"minDefocus": 1000.0, "maxDefocus": 40000.0, "maxAstigmatism": 800.0,
                              "maxResolution": 6.0}
    assert sent["requestedBy"] == "Ana"
    assert sent["history"][0]["before"]["maxResolution"] == 17.0
    # Not taken yet: it is pending, and shows what it will judge with
    ctf = results[1]
    assert ctf["pending"] is True
    assert ctf["limits"]["maxResolution"] == 6.0
    assert not (Path(project["path"]) / "Runs" / "000004_XmippProtMovieMaxShift" / "extra" /
                filters.LIMITS_FILE).exists()


def test_applying_the_same_thresholds_again_sends_nothing(project):
    filters.applyToWorkflow(None, 7, project["path"], "Ana")
    again = filters.applyToWorkflow(None, 7, project["path"], "Ana")
    assert {item["protocolId"]: item["result"] for item in again}["5"] == "unchanged"
    assert limitsFile(project)["version"] == 1


def test_a_change_once_taken_is_the_next_version_and_the_history_grows(project):
    filters.applyToWorkflow(None, 7, project["path"], "Ana")
    extra = Path(project["path"]) / "Runs" / "000005_XmippProtCTFConsensus" / "extra"
    (extra / filters.APPLIED_FILE).write_text(json.dumps({"version": 1, "appliedAt": "2026-12-10T17:00:00"}))
    project["rows"][1]["params"] = dict(CTF_PARAMS, useAstigmatism="true", astigmatism="800.0", resolution="6.0",
                                        minDefocus="1000.0")
    project["kept"]["maxResolution"] = 5.0

    results = filters.applyToWorkflow(None, 7, project["path"], "Luis")
    assert {item["protocolId"]: item["result"] for item in results}["5"] == "sent"
    sent = limitsFile(project)
    assert sent["version"] == 2
    assert [entry["requestedBy"] for entry in sent["history"]] == ["Ana", "Luis"]
    assert sent["history"][1]["before"]["maxResolution"] == 6.0
    listed = filters.workflowFilters(None, 7, project["path"])[1]
    # Newest first
    assert [entry["version"] for entry in listed["history"]] == [2, 1]


def test_a_running_filter_without_its_folder_is_not_written(project, tmp_path):
    shutil.rmtree(tmp_path / "Runs" / "000005_XmippProtCTFConsensus")
    results = filters.applyToWorkflow(None, 7, project["path"], "Ana")
    assert {item["protocolId"]: item["result"] for item in results}["5"] == "notRunning"


def test_a_filter_says_whether_it_takes_limits_while_it_runs(project, tmp_path):
    assert filters.workflowFilters(None, 7, project["path"])[1]["takesLimits"] is False
    (tmp_path / "Runs" / "000005_XmippProtCTFConsensus" / "extra" / filters.APPLIED_FILE).write_text('{"version": 0}')
    listed = filters.workflowFilters(None, 7, project["path"])[1]
    assert listed["takesLimits"] is True
    assert listed["pending"] is False
