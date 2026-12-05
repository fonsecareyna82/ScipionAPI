import io
import json
import os
import subprocess
import sys

import pytest
from rich.console import Console

import app.backend.api.services.system_update as systemUpdate
import scipionapi_cli.progress as progress


def _console():
    return Console(file=io.StringIO(), force_terminal=False, width=100, color_system=None)


def test_AnUpdateKeepsHowItGoesForTheWeb(tmp_path):
    statusPath = tmp_path / "updates" / "status.json"
    with progress.session("ScipionWeb update", tmp_path / "u.log", ["m"], doneTitle="Update completed",
                          failedTitle="Update failed", console=_console(), statusPath=statusPath) as session:
        assert json.loads(statusPath.read_text())["state"] == "running"
        progress.handle("step", "Downloading", source="m")
        current = json.loads(statusPath.read_text())["current"]
        assert current["title"] == "Downloading" and current["number"] == 1
        progress.handle("result", [("Version", "v4.0.0")], source="m")
        assert session.statusPath == statusPath

    status = json.loads(statusPath.read_text())
    assert status["state"] == "done" and status["outcome"] == "Update completed"
    assert [step["title"] for step in status["steps"]] == ["Downloading"] and status["current"] is None
    assert status["results"] == [["Version", "v4.0.0"]] and status["pid"] == os.getpid()


def test_AFailedUpdateKeepsItsErrorAndLastLines(tmp_path):
    statusPath = tmp_path / "status.json"
    with pytest.raises(RuntimeError):
        with progress.session("ScipionWeb update", tmp_path / "u.log", ["m"], doneTitle="Done",
                              failedTitle="Update failed", console=_console(), statusPath=statusPath):
            progress.handle("step", "Installing", source="m")
            progress.outputLine("ERROR: no such package")
            raise RuntimeError("pip install failed")

    status = json.loads(statusPath.read_text())
    assert status["state"] == "failed" and status["error"] == "pip install failed"
    assert status["tail"] == ["ERROR: no such package"] and status["steps"][0]["failed"] is True


def test_ARunningStatusWhoseProcessIsGoneIsInterrupted(tmp_path):
    (tmp_path / "updates").mkdir()
    (tmp_path / "updates" / "status.json").write_text(json.dumps({"state": "running", "pid": 99999999}))
    assert systemUpdate.readStatus(tmp_path)["state"] == "interrupted"
    (tmp_path / "updates" / "status.json").write_text(json.dumps({"state": "running", "pid": os.getpid()}))
    assert systemUpdate.readStatus(tmp_path)["state"] == "running"
    assert systemUpdate.running(tmp_path) is True


def test_OnlyAnApiStartedByTheCliUpdatesItself(tmp_path, monkeypatch):
    import scipionapi_cli.runtime as runtime

    monkeypatch.setattr(runtime, "_pidDir", lambda repoRoot: tmp_path)
    assert systemUpdate.startedByTheCli(tmp_path) is False
    (tmp_path / "api.pid").write_text(str(os.getpid()))
    assert systemUpdate.startedByTheCli(tmp_path) is True
    (tmp_path / "api.pid").write_text("12345678")
    assert systemUpdate.startedByTheCli(tmp_path) is False


def test_AnUpdateRunsInASessionOfItsOwnAndNeverTwice(tmp_path, monkeypatch):
    launched = []

    class _Process:
        pid = 4242

        def wait(self):
            return 0

    def fakePopen(args, **kwargs):
        launched.append((args, kwargs))
        return _Process()

    monkeypatch.setattr(systemUpdate, "_repoRoot", lambda: tmp_path)
    monkeypatch.setattr(systemUpdate, "_scipionHome", lambda repoRoot: tmp_path / "home")
    monkeypatch.setattr(systemUpdate, "startedByTheCli", lambda repoRoot: True)
    monkeypatch.setattr(systemUpdate.subprocess, "Popen", fakePopen)
    monkeypatch.setattr(systemUpdate, "_startedAt", float("-inf"))
    # The API's import path holds the installation folder: its alembic/ would hide the alembic program
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))

    started = systemUpdate.start("rollback", backup="20261204T154629Z")

    args, kwargs = launched[0]
    assert args[-4:] == ["rollback", "--yes", "--backup", "20261204T154629Z"]
    assert kwargs["start_new_session"] is True and kwargs["stdin"] == subprocess.DEVNULL
    assert kwargs["env"]["SCIPION_HOME"] == str(tmp_path / "home")
    assert kwargs["env"]["PATH"].startswith(os.path.dirname(sys.executable))
    assert "PYTHONPATH" not in kwargs["env"]
    assert started["pid"] == 4242
    with pytest.raises(ValueError, match="running already"):
        systemUpdate.start("update")


def test_ADevelopmentApiDoesNotUpdateItself(tmp_path, monkeypatch):
    monkeypatch.setattr(systemUpdate, "_repoRoot", lambda: tmp_path)
    monkeypatch.setattr(systemUpdate, "_scipionHome", lambda repoRoot: tmp_path)
    monkeypatch.setattr(systemUpdate, "startedByTheCli", lambda repoRoot: False)
    with pytest.raises(ValueError, match="scipionapi start"):
        systemUpdate.start("update")
