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
import json

import pytest

import scipionapi_cli.rollback as rollbackModule
import scipionapi_cli.update as updateModule

CORE = [
    "scipion-pyworkflow @ git+https://example.org/scipion-pyworkflow.git@devel",
    "scipion-em @ git+https://example.org/scipion-em.git@devel",
    "scipion-app @ git+https://example.org/scipion-app.git@devel",
]


def _pyproject(root):
    lines = ["[project]", 'name = "scipionapi"', "dependencies = ["]
    lines += [f'  "{item}",' for item in CORE] + ['  "fastapi==0.116.1",', "]", ""]
    (root / "pyproject.toml").write_text("\n".join(lines), encoding="utf-8")


def _backup(scipionHome, name, api=True, web=True, corePackages=None):
    path = scipionHome / "updates" / "backups" / name
    if api:
        (path / "api" / "app").mkdir(parents=True)
        (path / "api" / "app" / "main.py").write_text("old api", encoding="utf-8")
        (path / "api" / "pyproject.toml").write_text(
            "\n".join(["[project]", "dependencies = ["] + [f'  "{item}",' for item in CORE] + ["]"]),
            encoding="utf-8")
    if web:
        (path / "web" / "dist").mkdir(parents=True)
        (path / "web" / "dist" / "index.html").write_text("old web", encoding="utf-8")
    path.mkdir(parents=True, exist_ok=True)
    (path / "metadata.json").write_text(json.dumps({"corePackages": corePackages or []}), encoding="utf-8")
    return path


def test_TheBackupsAreListedNewestFirstAndEmptyOnesLeftOut(tmp_path):
    _backup(tmp_path, "20261201T100000Z")
    _backup(tmp_path, "20261203T100000Z", web=False)
    _backup(tmp_path, "20261202T100000Z-rollback", api=False)
    (tmp_path / "updates" / "backups" / "20261204T100000Z").mkdir()

    backups = rollbackModule.listBackups(tmp_path)

    assert [backup.name for backup in backups] == [
        "20261203T100000Z", "20261202T100000Z-rollback", "20261201T100000Z"]
    assert backups[0].contents == "API" and backups[1].madeBy == "rollback"
    assert backups[2].when == "2026-12-01 10:00 UTC"


def test_ABackupIsChosenByTheStartOfItsName(tmp_path):
    _backup(tmp_path, "20261201T100000Z")
    _backup(tmp_path, "20261203T100000Z")
    backups = rollbackModule.listBackups(tmp_path)

    assert rollbackModule.chooseBackup(backups, None).name == "20261203T100000Z"
    assert rollbackModule.chooseBackup(backups, "20261201").name == "20261201T100000Z"
    # A rollback's own backup (its undo) is never the default
    _backup(tmp_path, "20261205T100000Z-rollback")
    backups = rollbackModule.listBackups(tmp_path)
    assert rollbackModule.chooseBackup(backups, None).name == "20261203T100000Z"
    assert rollbackModule.chooseBackup(backups, "20261205").name == "20261205T100000Z-rollback"
    with pytest.raises(RuntimeError, match="No single backup"):
        rollbackModule.chooseBackup(backups, "202612")
    with pytest.raises(RuntimeError, match="no backup"):
        rollbackModule.chooseBackup([], None)


def test_TheInstalledCoreIsReadAtItsExactCommits(monkeypatch):
    from importlib import metadata

    class _Dist:
        def __init__(self, name):
            self.name = name

        def read_text(self, fileName):
            if self.name == "scipion-app":  # installed from a folder: left out
                return json.dumps({"url": "file:///src/scipion-app", "dir_info": {"editable": True}})
            return json.dumps({"url": f"https://example.org/{self.name}.git",
                               "vcs_info": {"vcs": "git", "commit_id": "abc123", "requested_revision": "devel"}})

    monkeypatch.setattr(metadata, "distribution", _Dist)

    assert updateModule.installedCoreRequirements() == [
        "scipion-pyworkflow @ git+https://example.org/scipion-pyworkflow.git@abc123",
        "scipion-em @ git+https://example.org/scipion-em.git@abc123",
    ]


def test_ARollbackPutsBackTheFilesTheCoreCommitsAndTheWeb(tmp_path, monkeypatch):
    repoRoot = tmp_path / "repo"
    scipionHome = repoRoot / "scipion_home"
    (repoRoot / "app").mkdir(parents=True)
    (repoRoot / "app" / "main.py").write_text("new api", encoding="utf-8")
    _pyproject(repoRoot)
    webDist = scipionHome / "web" / "dist"
    webDist.mkdir(parents=True)
    (webDist / "index.html").write_text("new web", encoding="utf-8")
    envPath = scipionHome / ".env"
    envPath.write_text("API_PORT=8080\nSERVE_WEB=1\n", encoding="utf-8")
    pinned = [CORE[0].replace("@devel", "@aaa111"), CORE[1].replace("@devel", "@bbb222"),
              CORE[2].replace("@devel", "@ccc333")]
    backupPath = _backup(scipionHome, "20261201T100000Z", corePackages=pinned)

    calls = []
    monkeypatch.setattr(rollbackModule, "stopCommand", lambda: calls.append("stop"))
    monkeypatch.setattr(rollbackModule, "startCommand", lambda: calls.append("start"))
    monkeypatch.setattr(updateModule, "_installUpdatedApi",
                        lambda root, requirements=None: calls.append(("install", list(requirements))))
    monkeypatch.setattr(updateModule, "installedCoreRequirements", lambda: [])
    monkeypatch.setattr(rollbackModule, "machineUrl", lambda port: f"http://server:{port}/")

    backup = rollbackModule.Backup(backupPath)
    rollbackModule._rollback(repoRoot=repoRoot, scipionHome=scipionHome, envPath=envPath,
                             env={"WEB_DIST_PATH": str(webDist)}, backup=backup, noRestart=False)

    assert (repoRoot / "app" / "main.py").read_text() == "old api"
    assert (webDist / "index.html").read_text() == "old web"
    assert calls == ["stop", ("install", pinned), "start"]
    # The state before it was kept, to undo the rollback
    undo = [path for path in (scipionHome / "updates" / "backups").iterdir() if path.name.endswith("-rollback")]
    assert len(undo) == 1
    assert (undo[0] / "api" / "app" / "main.py").read_text() == "new api"
    assert (undo[0] / "web" / "dist" / "index.html").read_text() == "new web"
    assert "SCIPIONAPI_LAST_ROLLBACK_TO=20261201T100000Z" in envPath.read_text()


def test_WithoutTheCommitsTheCoreComesFromTheRestoredFiles(tmp_path):
    repoRoot = tmp_path
    _pyproject(repoRoot)
    backup = rollbackModule.Backup(_backup(tmp_path / "home", "20261201T100000Z",
                                           corePackages=[CORE[0].replace("@devel", "@aaa111")]))

    requirements, exact = rollbackModule._coreRequirements(repoRoot, backup)

    assert requirements == [CORE[0].replace("@devel", "@aaa111"), CORE[1], CORE[2]]
    assert exact is False
