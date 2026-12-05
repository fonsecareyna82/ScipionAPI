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
"""`scipionapi rollback`: puts back what an update replaced, from the backup it made.

The API files, the Scipion core at the commits it had (when the backup knows them) and the web go back;
the database is left as it is (its changes only add, and undoing them could lose data). The state before
the rollback is backed up first, so a rollback can be undone the same way.
"""
from __future__ import annotations

from scipionapi_cli import progress as _progress

import json
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from scipionapi_cli import update as _update
from scipionapi_cli.envfile import writeEnvFile
from scipionapi_cli.runtime import startCommand, stopCommand
from scipionapi_cli.shell import machineUrl, resolveRepoRoot

ROLLBACK_SUFFIX = "-rollback"


class Backup:
    def __init__(self, path: Path) -> None:
        self.path = path
        try:
            self.metadata: Dict[str, Any] = json.loads((path / "metadata.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.metadata = {}

    @property
    def name(self) -> str:
        return self.path.name

    @property
    def hasApi(self) -> bool:
        return (self.path / "api").is_dir()

    @property
    def hasWeb(self) -> bool:
        return (self.path / "web" / "dist").is_dir()

    @property
    def madeBy(self) -> str:
        return "rollback" if self.name.endswith(ROLLBACK_SUFFIX) else "update"

    @property
    def when(self) -> str:
        stamp = self.name[:len("20261204T125358Z")]
        try:
            return datetime.strptime(stamp, "%Y%m%dT%H%M%SZ").strftime("%Y-%m-%d %H:%M UTC")
        except ValueError:
            return self.name

    @property
    def contents(self) -> str:
        return " + ".join(part for part, there in (("API", self.hasApi), ("Web", self.hasWeb)) if there) or "nothing"


def listBackups(scipionHome: Path) -> List[Backup]:
    """The backups, newest first (only those holding something to put back)."""
    backupsDir = scipionHome / "updates" / "backups"
    if not backupsDir.is_dir():
        return []
    backups = [Backup(path) for path in backupsDir.iterdir() if path.is_dir()]
    return sorted((backup for backup in backups if backup.hasApi or backup.hasWeb),
                  key=lambda backup: backup.name, reverse=True)


def chooseBackup(backups: List[Backup], wanted: Optional[str]) -> Backup:
    if not backups:
        raise RuntimeError("There is no backup to go back to: an update makes one before changing anything.")
    if not wanted:
        # What the last update replaced: a rollback's own backup (its undo) only when asked by name
        made = [backup for backup in backups if backup.madeBy == "update"]
        if not made:
            raise RuntimeError("There is no backup of an update to go back to. To undo a rollback, name its "
                               "backup with --backup (see --list).")
        return made[0]
    matches = [backup for backup in backups if backup.name == wanted or backup.name.startswith(wanted)]
    if len(matches) != 1:
        names = ", ".join(backup.name for backup in backups)
        raise RuntimeError(f"No single backup matches '{wanted}'. The backups: {names}")
    return matches[0]


def _coreRequirements(repoRoot: Path, backup: Backup) -> Tuple[List[str], bool]:
    """The core to install: the backup's commits, completed from the restored pyproject; True when exact."""
    recorded = [str(item) for item in backup.metadata.get("corePackages") or []]
    fromProject = _update._loadScipionCoreRequirements(repoRoot)
    byName = {item.split(" @", 1)[0].strip(): item for item in recorded}
    requirements = [byName.get(item.split(" @", 1)[0].strip(), item) for item in fromProject]
    return requirements, len(byName) == len(fromProject)


def _restoreWeb(backup: Backup, scipionHome: Path, env: Dict[str, str]) -> Path:
    target = Path(backup.metadata.get("webDistPath") or env.get("WEB_DIST_PATH")
                  or (scipionHome / "web" / "dist")).expanduser()
    _update._replacePath(backup.path / "web" / "dist", target)
    return target


def _printList(backups: List[Backup]) -> None:
    if not backups:
        print("No backups yet: an update makes one before changing anything.")
        return
    try:
        from rich.console import Console
        from rich.table import Table
    except ImportError:
        for backup in backups:
            print(f"{backup.name}  {backup.when}  before a {backup.madeBy}  {backup.contents}")
        return
    table = Table(title="Backups, newest first", title_justify="left", header_style="bold cyan")
    table.add_column("Backup", no_wrap=True)
    table.add_column("When", no_wrap=True)
    table.add_column("Made before")
    table.add_column("Holds")
    default = next((backup for backup in backups if backup.madeBy == "update"), None)
    for backup in backups:
        table.add_row(backup.name + ("  (default)" if backup is default else ""), backup.when,
                      "an update" if backup.madeBy == "update" else "a rollback (its undo)", backup.contents)
    Console().print(table)
    print("Go back to one with: scipionapi rollback --backup <Backup>")


def rollbackCommand(backupName: Optional[str] = None, listOnly: bool = False, yes: bool = False,
                    noRestart: bool = False, verbose: bool = False) -> None:
    repoRoot = resolveRepoRoot()
    scipionHome, envPath, env = _update._loadCurrentEnv(repoRoot)
    backups = listBackups(scipionHome)
    if listOnly:
        _printList(backups)
        return
    backup = chooseBackup(backups, backupName)
    if not yes:
        import typer

        print(f"\nGo back to the backup of {backup.when} ({backup.name}): {backup.contents}.")
        print("The services stop for a moment; the database stays as it is. "
              "The current state is backed up first, so this can be undone.")
        if not typer.confirm("Go back?", default=False):
            print("Nothing changed.")
            return
    arguments = dict(repoRoot=repoRoot, scipionHome=scipionHome, envPath=envPath, env=env, backup=backup,
                     noRestart=noRestart)
    if verbose:
        _rollback(**arguments)
        return
    logPath = scipionHome / "logs" / f"rollback-{datetime.now().strftime('%Y%m%d-%H%M%S')}.log"
    with _progress.session("ScipionWeb rollback", logPath, ["scipionapi_cli.rollback", "scipionapi_cli.update"],
                           doneTitle="Rollback completed", failedTitle="Rollback failed",
                           statusPath=_update.statusPath(scipionHome)):
        _rollback(**arguments)


def _rollback(repoRoot: Path, scipionHome: Path, envPath: Path, env: Dict[str, str], backup: Backup,
              noRestart: bool) -> None:
    _update.preflight.useEnvironmentTools()
    _update._printStep("Backing up the current state")
    timestamp = datetime.utcnow().strftime("%Y%m%dT%H%M%SZ")
    current = _update._backupCurrentInstall(repoRoot=repoRoot, scipionHome=scipionHome, env=env,
                                            timestamp=timestamp + ROLLBACK_SUFFIX,
                                            includeApi=backup.hasApi, includeWeb=backup.hasWeb)
    _update._printSuccess(f"Current state backed up: {current}")

    _update._printStep("Stopping services")
    stopCommand()

    exact = True
    if backup.hasApi:
        _update._printStep("Putting back the API files", backup.name)
        _update._restoreApiBackup(repoRoot, backup.path)
        requirements, exact = _coreRequirements(repoRoot, backup)
        if not exact:
            _update._printWarning("This backup does not say which core commits were installed: the core comes "
                                  "from what its files ask for.")
        _update._installUpdatedApi(repoRoot, requirements)

    if backup.hasWeb:
        _update._printStep("Putting back the web", backup.name)
        target = _restoreWeb(backup, scipionHome, env)
        _update._printSuccess(f"Web put back in {target}")

    if noRestart:
        _update._printWarning("Services were left stopped because --no-restart was used.")
    else:
        _update._printStep("Starting services")
        startCommand()

    writeEnvFile(envPath, {"SCIPIONAPI_LAST_ROLLBACK_AT": timestamp,
                           "SCIPIONAPI_LAST_ROLLBACK_TO": backup.name})

    rows: List[Tuple[str, Any]] = [("Back to", f"{backup.when} ({backup.contents})")]
    finalEnv = _update.readEnvFile(envPath)
    apiPort = (finalEnv.get("API_PORT") or "").strip()
    if apiPort and (finalEnv.get("SERVE_WEB") or "").strip() == "1":
        rows.append(("Web", machineUrl(apiPort)))
    rows += [
        ("Services", "stopped (start them with: scipionapi start)" if noRestart else "running"),
        ("Database", "kept as it is"),
        ("Undo", f"scipionapi rollback --backup {current.name}"),
    ]
    if backup.hasApi and not exact:
        rows.append(("Core", "from the files' versions (exact commits unknown)"))
    if _progress.handle("result", rows, source=__name__):
        return
    _update._printKeyValueTable("Rollback summary", rows)
    _update._printPanel("Rollback completed", "The installation is back to the chosen backup.")
