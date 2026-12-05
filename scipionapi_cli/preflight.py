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
"""What an update needs, checked before it stops anything: a failure there would leave the services down.

Each check returns the problems it found, in words for the person updating (never a password or a
database address); the update stops when there is any and lists them all.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Callable, Iterable, List, Optional

from scipionapi_cli.shell import runCmd

GIT_TIMEOUT_SECONDS = 30
PIP_TIMEOUT_SECONDS = 180
DATABASE_TIMEOUT_SECONDS = 10


def useEnvironmentTools() -> None:
    """The commands an update runs (alembic, pip, celery…) are those of this Python's environment, even when
    the shell's PATH does not start with it."""
    binDir = str(Path(sys.executable).parent)
    parts = [part for part in os.environ.get("PATH", "").split(os.pathsep) if part]
    if not parts or parts[0] != binDir:
        os.environ["PATH"] = os.pathsep.join([binDir] + [part for part in parts if part != binDir])


def checkCommands(cwd: Optional[Path] = None) -> List[str]:
    """The commands run once the services are stopped work from where they will run (alembic is tried, not
    only looked for: a folder named alembic on the import path hides it)."""
    if shutil.which("alembic") is None:
        return [f"The 'alembic' command is not in {Path(sys.executable).parent}: the database "
                "migrations could not run. Reinstall the Python packages (scipionapi bootstrap)."]
    try:
        proc = subprocess.run(["alembic", "--help"], cwd=str(cwd) if cwd else None, capture_output=True,
                              text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return [f"The 'alembic' command does not run: {exc}"]
    if proc.returncode != 0:
        lines = [line for line in (proc.stderr or proc.stdout or "").splitlines() if line.strip()]
        hint = " (PYTHONPATH is set: run the update without it)" if os.environ.get("PYTHONPATH") else ""
        return ["The 'alembic' command does not run%s: %s" % (hint, lines[-1] if lines else "no output")]
    return []


def checkWritable(paths: Iterable[Path]) -> List[str]:
    problems = []
    for path in paths:
        existing = Path(path)
        while not existing.exists() and existing != existing.parent:
            existing = existing.parent
        if not os.access(existing, os.W_OK):
            problems.append(f"This user cannot write in {existing}.")
    return problems


def checkDatabase(databaseUrl: Optional[str],
                  connect: Optional[Callable[[str], None]] = None) -> List[str]:
    if not databaseUrl:
        return ["DATABASE_URL is not set in scipion_home/.env: the database migrations could not run."]
    try:
        (connect or _connect)(databaseUrl)
    except Exception as exc:
        # Only the first line: the rest of a driver's message may repeat connection details
        reason = (str(exc).strip().splitlines() or [type(exc).__name__])[0][:200]
        return [f"The database does not answer ({reason}). Start PostgreSQL or check DATABASE_URL in "
                "scipion_home/.env."]
    return []


def _connect(databaseUrl: str) -> None:
    from sqlalchemy import create_engine, text

    engine = create_engine(databaseUrl, connect_args={"connect_timeout": DATABASE_TIMEOUT_SECONDS},
                           pool_pre_ping=False)
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
    finally:
        engine.dispose()


def gitSource(requirement: str) -> Optional[tuple]:
    """('https://…/repo.git', 'devel') of a 'name @ git+https://…/repo.git@devel' requirement."""
    if " @ " not in requirement:
        return None
    url = requirement.split(" @ ", 1)[1].strip()
    if not url.startswith("git+"):
        return None
    url = url[len("git+"):]
    base, _, ref = url.rpartition("@")
    if not base or "/" in ref:
        return url, ""
    return base, ref


def checkGitSources(requirements: Iterable[str]) -> List[str]:
    sources = [source for source in (gitSource(item) for item in requirements) if source]
    if not sources:
        return []
    if shutil.which("git") is None:
        return ["The 'git' command is missing: the Scipion core is installed from its git repositories."]
    problems = []
    for url, ref in sources:
        proc = runCmd(["git", "ls-remote", "--exit-code", url] + ([ref] if ref else []), capture=True,
                      timeout=GIT_TIMEOUT_SECONDS, env={"GIT_TERMINAL_PROMPT": "0"})
        if proc.returncode == 2 and ref:
            problems.append(f"{url} has no '{ref}' (branch, tag or commit): the Scipion core could not be "
                            "installed.")
        elif proc.returncode != 0:
            problems.append(f"{url} cannot be reached (git ls-remote failed): the Scipion core could not be "
                            "installed. Check this machine's internet access.")
    return problems


def checkPythonPackages(requirements: List[str], cwd: Path) -> List[str]:
    """Whether pip can get what the new version needs (a dry run: nothing is installed)."""
    if not requirements:
        return []
    proc = runCmd([sys.executable, "-m", "pip", "install", "--dry-run", "--quiet", *requirements], cwd=cwd,
                  capture=True, timeout=PIP_TIMEOUT_SECONDS)
    if proc.returncode == 0:
        return []
    output = ((proc.stderr or "") + "\n" + (proc.stdout or "")).strip().splitlines()
    errors = [line.strip() for line in output if line.strip().startswith("ERROR")] or output[-3:]
    return ["pip could not get the Python packages of the new version: " + " | ".join(errors[:3])[:400]]
