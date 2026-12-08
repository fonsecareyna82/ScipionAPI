"""What a plugin's installation needs from the person who installs it, asked on the web before it starts.

A few installers ask at a terminal (ChimeraX: accept UCSF's license in a window, choose who it is installed for). The
web has no terminal, so those answers are asked on the page first and given to the installer in the variables it
reads, and the installation is refused until they are given. Who accepted a license is kept in the audit log.

ScipionWeb always installs such programs for the user that runs it (the one every web user runs them as): a
system-wide installation needs a password no worker has. That choice is set for every web process, so that listing a
plugin's binaries never stops to ask.
"""
import os
import shutil
from typing import Any, Dict, List, Mapping, Optional

# pip name -> what its installation needs
REQUIREMENTS: Dict[str, Dict[str, Any]] = {
    "scipion-em-chimera": {
        "license": {"title": "UCSF ChimeraX license",
                    "url": "https://www.cgl.ucsf.edu/chimerax/docs/licensing.html",
                    "variable": "CHIMERA_LICENSE_ACCEPTED"},
        # No program asked for beforehand: ChimeraX comes from the package of the distribution, unpacked without
        # sudo; only where there is none it needs flatpak, and its installation says so when it is missing
        # Asked at a terminal; on the web always for the user that runs it
        "fixed": {"CHIMERA_INSTALL_SCOPE": "user"},
        # Installed already on this machine (for this user or for all, e.g. by an administrator): nothing is
        # downloaded, so its license is not asked again (whoever installed it accepted it)
        "installedWhen": ["flatpak", "info", "edu.ucsf.rbvi.ChimeraX"],
    },
}


class AnswersMissing(ValueError):
    """The installation needs an answer the request did not give."""


def requirementsFor(pipName: Optional[str]) -> Optional[Dict[str, Any]]:
    return REQUIREMENTS.get(str(pipName or "").strip())


def _runsOk(command: List[str]) -> bool:
    import subprocess

    try:
        return subprocess.run(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              timeout=20).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def programInstalled(pipName: Optional[str], runsOk=None) -> bool:
    """Whether the program a plugin downloads is installed already on this machine."""
    command = (requirementsFor(pipName) or {}).get("installedWhen")
    return bool(command) and (runsOk or _runsOk)(list(command))


def describe(pipName: str, which=shutil.which, runsOk=None) -> Dict[str, Any]:
    """{needsLicense, license: {title, url}, missingPrograms, alreadyInstalled} of a plugin, for the page to ask
    before installing."""
    found = requirementsFor(pipName)
    if not found:
        return {"needsLicense": False, "license": None, "missingPrograms": [], "alreadyInstalled": False}
    if programInstalled(pipName, runsOk):
        return {"needsLicense": False, "license": None, "missingPrograms": [], "alreadyInstalled": True}
    licence = found.get("license")
    return {"needsLicense": bool(licence),
            "license": {"title": licence["title"], "url": licence["url"]} if licence else None,
            "missingPrograms": [program for program in found.get("programs") or [] if which(program) is None],
            "alreadyInstalled": False}


def answersEnvironment(pipName: Optional[str], acceptLicense: bool = False, runsOk=None) -> Dict[str, str]:
    """The variables the installer reads, from the answers; raises AnswersMissing when one is missing."""
    found = requirementsFor(pipName)
    if not found:
        return {}
    environment = dict(found.get("fixed") or {})
    licence = found.get("license")
    if licence and not acceptLicense and programInstalled(pipName, runsOk):
        # Nothing to download: the installer only makes what Scipion needs to run the installed program
        return environment
    if licence:
        if not acceptLicense:
            raise AnswersMissing("Installing it needs its license accepted first: %s" % licence["title"])
        environment[licence["variable"]] = "1"
    return environment


def setUnattendedDefaults(environ=None) -> None:
    """The answers that are never asked on the web, for every web process (see the module's text)."""
    target = os.environ if environ is None else environ
    for found in REQUIREMENTS.values():
        for name, value in (found.get("fixed") or {}).items():
            target.setdefault(name, value)


class answered:
    """Within it, this process has the given variables (an installation run in it reads them); then as before."""

    def __init__(self, environment: Optional[Mapping[str, str]]):
        self.environment = dict(environment or {})
        self.previous: Dict[str, Optional[str]] = {}

    def __enter__(self):
        for name, value in self.environment.items():
            self.previous[name] = os.environ.get(name)
            os.environ[name] = str(value)
        return self

    def __exit__(self, *exc):
        for name, value in self.previous.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        return False


def names(environment: Mapping[str, str]) -> List[str]:
    return sorted(environment)
