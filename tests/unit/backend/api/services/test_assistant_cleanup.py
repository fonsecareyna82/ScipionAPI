"""Freeing the temporary folders of protocols: what the card offers and what is removed."""
import os

import pytest

from app.backend.api.services import assistant_cleanup as cleanup
from app.backend.api.services.assistant_actions import ProposalError


def _run(project, protocolId, className, size):
    tmp = project / "Runs" / ("%06d_%s" % (protocolId, className)) / "tmp"
    tmp.mkdir(parents=True)
    (tmp / "partial.mrcs").write_bytes(b"x" * size)
    (tmp.parent / "extra").mkdir()
    (tmp.parent / "extra" / "result.mrc").write_bytes(b"r")
    return tmp


def test_TheCardOffersWhatDidNotFinishWellUnlessNamed():
    rows = [{"protocolId": "5", "label": "2D", "status": "failed", "bytes": 100, "onScratch": False},
            {"protocolId": "6", "label": "3D", "status": "finished", "bytes": 50, "onScratch": False},
            {"protocolId": "7", "label": "refine", "status": "running", "bytes": 70, "onScratch": False},
            {"protocolId": "8", "label": "ctf", "status": "aborted", "bytes": 0, "onScratch": False}]
    card = cleanup.cleanCard(7, "Workflow_2D", rows, named=False)
    assert card["action"] == "cleantmp" and [item["protocolId"] for item in card["protocols"]] == ["5"]
    assert card["bytes"] == 100
    assert [item["protocolId"] for item in cleanup.cleanCard(7, "W", rows[:2], named=True)["protocols"]] == ["5", "6"]
    with pytest.raises(ProposalError, match="in use"):
        cleanup.cleanCard(7, "W", rows[2:3], named=True)
    with pytest.raises(ProposalError, match="nothing to free"):
        cleanup.cleanCard(7, "W", rows[3:], named=False)


def test_OnlyTheTemporaryFolderGoes(tmp_path, monkeypatch):
    background = __import__("app.backend.utils.background_delete", fromlist=["x"])
    monkeypatch.setattr(background, "removeInBackground", lambda path: __import__("shutil").rmtree(path))
    project = tmp_path / "Workflow_2D"
    local = _run(project, 5, "ProtRelion2D", 1000)
    assert cleanup.folderBytes(local) == 1000
    # A tmp folder on the scratch: a link in the run
    scratch = tmp_path / "scratch" / "Workflow_2D_000006_ProtRefine"
    scratch.mkdir(parents=True)
    (scratch / "big.mrcs").write_bytes(b"y" * 300)
    linked = project / "Runs" / "000006_ProtRefine" / "tmp"
    linked.parent.mkdir(parents=True)
    os.symlink(scratch, linked)
    assert cleanup.folderBytes(linked) == 300

    removed = cleanup.clean(project, [{"protocolId": "5", "className": "ProtRelion2D"},
                                      {"protocolId": "6", "className": "ProtRefine"},
                                      {"protocolId": "9", "className": "ProtNothing"},
                                      {"protocolId": "../../x", "className": "Bad"}])
    assert removed == ["5", "6"]
    assert not local.exists() and (local.parent / "extra" / "result.mrc").exists()
    assert not os.path.lexists(linked) and not scratch.exists()
