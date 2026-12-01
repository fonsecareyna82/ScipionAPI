"""What takes the most disk in a project, for the AI assistant."""
from datetime import datetime, timedelta, timezone

from app.backend.api.services import assistant_disk

NOW = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)
PROTOCOLS = [{"protocolId": pid, "label": label, "status": "finished"} for pid, label in (
    ("2", "import movies"), ("5", "motion"), ("31", "2D classes"), ("40", "2D again"), ("60", "refine"))]
# 5 takes from 2, 31 and 40 from 5, 60 from 31
EDGES = [("5", "2"), ("31", "5"), ("40", "5"), ("60", "31")]
GB = 1024 ** 3


def measure(**extra):
    return dict({"measuredAt": NOW, "lastActivity": NOW - timedelta(hours=1), "totalBytes": 120 * GB,
                 "runsBytes": 110 * GB, "error": None,
                 "runs": {"000002_ProtImportMovies": 1 * GB, "000005_ProtMotion": 60 * GB,
                          "000031_ProtCryo2D": 30 * GB, "000040_ProtCryo2D": 19 * GB, "000060_ProtRefine": 2 ** 20,
                          "000099_ProtGone": 5}}, **extra)


def test_TheBiggestFirstWithWhatLeadsToTheFinalResult():
    answer = assistant_disk.usage(measure(), PROTOCOLS, EDGES, [{"protocolId": "60", "output": "outputVolume"}])
    rows = answer["protocols"]
    assert [row.get("protocolId") for row in rows] == ["5", "31", "40", "2", "60", None]
    byId = {row["protocolId"]: row for row in rows if row["protocolId"]}
    # 60 is the final result; 31, 5 and 2 lead to it; the second 2D does not and nothing uses it: it may go
    assert {pid for pid, row in byId.items() if row["leadsToFinalResult"]} == {"2", "5", "31", "60"}
    assert byId["40"]["leadsToFinalResult"] is False and byId["40"]["usedBy"] == 0
    assert byId["5"]["usedBy"] == 2 and byId["5"]["size"] == "60.0 GB"
    assert rows[-1]["inProject"] is False and rows[-1]["folder"] == "000099_ProtGone"
    assert answer["total"] == "120.0 GB" and "note" not in answer


def test_WithoutFinalResultsItSaysWhyItCannotTell():
    answer = assistant_disk.usage(measure(), PROTOCOLS, EDGES, [])
    assert all(row.get("leadsToFinalResult") is None for row in answer["protocols"] if row.get("protocolId"))
    assert "None marked" in answer["finalResults"]


def test_AMissingOrOldMeasureIsAskedFor():
    assert assistant_disk.stale(None) and assistant_disk.stale(measure(runs=None))
    assert assistant_disk.stale(measure(lastActivity=NOW + timedelta(minutes=5)))
    assert not assistant_disk.stale(measure())
    assert assistant_disk.usage(None, PROTOCOLS, EDGES, [])["measured"] is False
    assert "changed after" in assistant_disk.usage(measure(lastActivity=NOW + timedelta(minutes=5)), PROTOCOLS,
                                                   EDGES, [])["note"]
    assert "could not be measured" in assistant_disk.usage(measure(error="gone"), PROTOCOLS, EDGES, [])["note"]


def test_OnlyTheBiggestAreListed():
    runs = {"%06d_P" % number: number for number in range(1, 40)}
    protocols = [{"protocolId": str(number), "label": "p", "status": "finished"} for number in range(1, 40)]
    answer = assistant_disk.usage(measure(runs=runs), protocols, [], [])
    assert len(answer["protocols"]) == assistant_disk.TOP and answer["others"]["count"] == 39 - assistant_disk.TOP
