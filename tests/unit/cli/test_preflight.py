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
import os
import subprocess
import sys
from pathlib import Path

import pytest

import scipionapi_cli.preflight as preflight
import scipionapi_cli.update as updateModule

CORE = "scipion-em @ git+https://example.org/scipion-em.git@devel"


def test_TheEnvironmentsCommandsComeFirstInThePath(monkeypatch):
    binDir = str(Path(sys.executable).parent)
    monkeypatch.setenv("PATH", os.pathsep.join(["/usr/bin", binDir, "/bin"]))

    preflight.useEnvironmentTools()

    assert os.environ["PATH"].split(os.pathsep) == [binDir, "/usr/bin", "/bin"]


def test_AFolderThatCannotBeWrittenIsSaid(tmp_path):
    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(0o500)
    try:
        if os.access(locked, os.W_OK):
            pytest.skip("running as a user who writes anywhere")
        problems = preflight.checkWritable([tmp_path / "fine", locked / "not" / "yet"])
    finally:
        locked.chmod(0o700)
    assert problems == [f"This user cannot write in {locked}."]


def test_ADatabaseThatDoesNotAnswerIsSaidWithoutItsDetails():
    def refuse(url):
        raise RuntimeError("connection refused\nDETAIL: postgresql://user:secret@host/db")

    problems = preflight.checkDatabase("postgresql://user:secret@host/db", connect=refuse)

    assert len(problems) == 1 and "connection refused" in problems[0]
    assert "secret" not in problems[0]
    assert preflight.checkDatabase("postgresql://x", connect=lambda url: None) == []
    assert "DATABASE_URL is not set" in preflight.checkDatabase("")[0]


def test_TheGitAddressAndBranchOfARequirementAreRead():
    assert preflight.gitSource(CORE) == ("https://example.org/scipion-em.git", "devel")
    assert preflight.gitSource("fastapi==0.116.1") is None


def test_AnUnreachableRepositoryOrAMissingBranchIsSaid(monkeypatch):
    codes = {"https://example.org/a.git": 0, "https://example.org/b.git": 2, "https://example.org/c.git": 128}
    calls = []

    def fakeRun(args, **kwargs):
        calls.append((args, kwargs.get("env")))
        return subprocess.CompletedProcess(args, codes[args[3]], "", "")

    monkeypatch.setattr(preflight, "runCmd", fakeRun)
    monkeypatch.setattr(preflight.shutil, "which", lambda name: "/usr/bin/" + name)

    problems = preflight.checkGitSources([
        "a @ git+https://example.org/a.git@devel", "b @ git+https://example.org/b.git@devel",
        "c @ git+https://example.org/c.git@devel", "fastapi==0.116.1"])

    assert len(problems) == 2
    assert "has no 'devel'" in problems[0] and "cannot be reached" in problems[1]
    assert calls[0][0][:4] == ["git", "ls-remote", "--exit-code", "https://example.org/a.git"]
    assert calls[0][1] == {"GIT_TERMINAL_PROMPT": "0"}


def test_PipErrorsAreSaidShort(monkeypatch):
    def fakeRun(args, **kwargs):
        assert "--dry-run" in args
        return subprocess.CompletedProcess(args, 1, "", "Looking in indexes\nERROR: No matching distribution "
                                                        "found for foo==9\n")

    monkeypatch.setattr(preflight, "runCmd", fakeRun)

    problems = preflight.checkPythonPackages(["foo==9"], Path("."))

    assert problems == ["pip could not get the Python packages of the new version: ERROR: No matching "
                        "distribution found for foo==9"]


def test_AnAlembicThatDoesNotRunIsSaid(monkeypatch, tmp_path):
    # A folder named alembic on the import path hides the program: found, but it does not run
    monkeypatch.setattr(preflight.shutil, "which", lambda name: "/env/bin/" + name)
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    seen = {}

    def fakeRun(args, **kwargs):
        seen["cwd"] = kwargs.get("cwd")
        return subprocess.CompletedProcess(args, 1, "", "Traceback…\nModuleNotFoundError: No module named "
                                                        "'alembic.config'\n")

    monkeypatch.setattr(preflight.subprocess, "run", fakeRun)

    problems = preflight.checkCommands(tmp_path)

    assert seen["cwd"] == str(tmp_path)
    assert problems == ["The 'alembic' command does not run (PYTHONPATH is set: run the update without it): "
                        "ModuleNotFoundError: No module named 'alembic.config'"]


def test_TheUpdateStopsBeforeChangingAnythingWhenSomethingIsNotReady(tmp_path, monkeypatch):
    apiSource = tmp_path / "new"
    apiSource.mkdir()
    (apiSource / "pyproject.toml").write_text(
        "\n".join(["[project]", "dependencies = [", f'  "{CORE}",', '  "fastapi==0.116.1",', "]"]),
        encoding="utf-8")
    seen = {}
    monkeypatch.setattr(updateModule.preflight, "checkWritable", lambda paths: [])
    monkeypatch.setattr(updateModule.preflight, "checkCommands", lambda cwd=None: [])
    monkeypatch.setattr(updateModule.preflight, "checkDatabase", lambda url: ["The database does not answer."])
    monkeypatch.setattr(updateModule.preflight, "checkGitSources",
                        lambda requirements: seen.setdefault("git", list(requirements)) and [])
    monkeypatch.setattr(updateModule.preflight, "checkPythonPackages",
                        lambda requirements, cwd: seen.setdefault("pip", list(requirements)) and [])

    with pytest.raises(RuntimeError) as error:
        updateModule._checkReady(tmp_path, tmp_path / "home", {"DATABASE_URL": "x"}, apiSource, True)

    assert "the services still run" in str(error.value) and "The database does not answer." in str(error.value)
    assert seen == {"git": [CORE], "pip": ["fastapi==0.116.1"]}
