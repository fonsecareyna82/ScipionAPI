# ******************************************************************************
# *
# * Authors:     Yunior C. Fonseca Reyna
# *
# * Unidad de  Bioinformatica of Centro Nacional de Biotecnologia , CSIC
# *
# * This program is free software; you can redistribute it and/or modify
# * it under the terms of the GNU General Public License as published by
# * the Free Software Foundation; either version 3 of the License, or
# * (at your option) any later version.
# *
# * This program is distributed in the hope that it will be useful,
# * but WITHOUT ANY WARRANTY; without even the implied warranty of
# * MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# * GNU General Public License for more details.
# *
# * You should have received a copy of the GNU General Public License
# * along with this program; if not, write to the Free Software
# * Foundation, Inc., 59 Temple Place, Suite 330, Boston, MA
# * 02111-1307  USA
# *
# *  All comments concerning this program package may be sent to the
# *  e-mail address 'scipion@cnb.csic.es'
# *
# ******************************************************************************
import io
import threading

import pytest
from rich.console import Console

import scipionapi_cli.progress as progress


def _console():
    # Not a terminal: plain lines, no living line
    return Console(file=io.StringIO(), force_terminal=False, width=120, color_system=None)


def _screen(console):
    return console.file.getvalue()


def test_NoSessionLeavesThePrintsAlone():
    assert progress.active() is None
    assert progress.handle("step", "Anything", source="scipionapi_cli.update") is False
    assert progress.outputLine("a line") is False


def test_AFinishedSessionShowsItsStepsAndResultAndLogsEverything(tmp_path):
    console = _console()
    logPath = tmp_path / "logs" / "update.log"
    with progress.session("ScipionWeb update", logPath, ["scipionapi_cli.update"],
                          doneTitle="Update completed", failedTitle="Update failed", console=console):
        assert progress.handle("step", "Downloading", "api.zip", source="scipionapi_cli.update")
        assert progress.outputLine("Collecting numpy")
        progress.handle("info", "Saved api.zip", source="scipionapi_cli.update")
        progress.handle("step", "Starting services", source="scipionapi_cli.update")
        progress.handle("panel", "A big banner", "Long text", source="scipionapi_cli.update")
        progress.handle("result", [("Version", "v4.0.0")], source="scipionapi_cli.update")

    screen = _screen(console)
    assert "✓ [1] Downloading" in screen
    assert "✓ [2] Starting services" in screen
    assert "Update completed" in screen and "v4.0.0" in screen and str(logPath) in screen
    assert "Collecting numpy" not in screen and "A big banner" not in screen
    log = logPath.read_text()
    assert "Collecting numpy" in log and "A big banner" in log and "Version: v4.0.0" in log
    assert progress.active() is None


def test_StepsOfOtherModulesAreWhatTheCurrentStepSays(tmp_path):
    console = _console()
    with progress.session("Update", tmp_path / "u.log", ["scipionapi_cli.update"],
                          doneTitle="Done", failedTitle="Failed", console=console) as session:
        progress.handle("step", "Deploying Web dist", source="scipionapi_cli.update")
        progress.handle("step", "Copying files", "dist", source="scipionapi_cli.provision")
        assert [step.title for step in session.steps] == ["Deploying Web dist"]
        assert session.current.lastLine == "Copying files dist"


def test_AFailedSessionShowsTheLastLinesTheErrorAndTheLog(tmp_path):
    console = _console()
    logPath = tmp_path / "u.log"
    with pytest.raises(RuntimeError):
        with progress.session("Update", logPath, ["scipionapi_cli.update"],
                              doneTitle="Update completed", failedTitle="Update failed", console=console):
            progress.handle("step", "Downloading", source="scipionapi_cli.update")
            progress.outputLine("api.zip: 10 MB")
            progress.handle("step", "Installing updated API", source="scipionapi_cli.update")
            progress.outputLine("ERROR: No matching distribution for foo")
            raise RuntimeError("pip install failed")

    screen = _screen(console)
    assert "✗ [2] Installing updated API" in screen
    assert "Update failed at [2] Installing updated API" in screen
    assert "api.zip: 10 MB" not in screen
    assert "No matching distribution for foo" in screen and "pip install failed" in screen
    assert str(logPath) in screen
    assert "Update completed" not in screen
    assert progress.active() is None


def test_ANestedSessionJoinsTheOpenOne(tmp_path):
    with progress.session("Install", tmp_path / "a.log", ["scipionapi_cli.install"],
                          doneTitle="Done", failedTitle="Failed", console=_console()) as outer:
        with progress.session("Other", tmp_path / "b.log", ["x"], doneTitle="Done", failedTitle="Failed",
                              console=_console()) as inner:
            assert inner is outer
    assert not (tmp_path / "b.log").exists()


def test_WithoutATerminalALongStepSaysItIsStillWorking(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(progress, "HEARTBEAT_SECONDS", 0.05)
    said = threading.Event()
    with progress.session("Install", tmp_path / "a.log", ["scipionapi_cli.install"],
                          doneTitle="Done", failedTitle="Failed", console=_console()):
        progress.handle("step", "Installing packages", source="scipionapi_cli.install")
        progress.outputLine("Building wheel for foo")
        for _ in range(100):
            if "still installing packages" in capsys.readouterr().out:
                said.set()
                break
            threading.Event().wait(0.02)
    assert said.is_set()


def test_TheWebAddressUsesTheMachineName(monkeypatch):
    import socket

    import scipionapi_cli.shell as shell

    class _Probe:
        def __init__(self, *args):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def connect(self, target):
            pass

        def getsockname(self):
            return ("10.1.2.3", 5000)

    monkeypatch.setattr(socket, "socket", _Probe)
    monkeypatch.setattr(socket, "getfqdn", lambda: "server")
    monkeypatch.setattr(socket, "gethostbyaddr", lambda ip: ("server.example.org", [], [ip]))
    assert shell.machineUrl(8080) == "http://server.example.org:8080/"

    def _noName(ip):
        raise OSError("no reverse name")

    monkeypatch.setattr(socket, "gethostbyaddr", _noName)
    assert shell.machineUrl("8080", "/api/docs") == "http://10.1.2.3:8080/api/docs"


def test_ABlankOrColouredLineIsCleanedBeforeShowing(tmp_path):
    with progress.session("Install", tmp_path / "a.log", ["m"], doneTitle="Done", failedTitle="Failed",
                          console=_console()) as session:
        progress.handle("step", "Step", source="m")
        progress.outputLine("\x1b[32mgreen text\x1b[0m\n")
        progress.outputLine("   \n")
        assert session.current.lastLine == "green text"
