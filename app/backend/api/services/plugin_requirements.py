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
        "programs": ["flatpak"],
        # Asked at a terminal; on the web always for the user that runs it
        "fixed": {"CHIMERA_INSTALL_SCOPE": "user"},
    },
}


class AnswersMissing(ValueError):
    """The installation needs an answer the request did not give."""


def requirementsFor(pipName: Optional[str]) -> Optional[Dict[str, Any]]:
    return REQUIREMENTS.get(str(pipName or "").strip())


def describe(pipName: str, which=shutil.which) -> Dict[str, Any]:
    """{needsLicense, license: {title, url}, missingPrograms} of a plugin, for the page to ask before installing."""
    found = requirementsFor(pipName)
    if not found:
        return {"needsLicense": False, "license": None, "missingPrograms": []}
    licence = found.get("license")
    return {"needsLicense": bool(licence),
            "license": {"title": licence["title"], "url": licence["url"]} if licence else None,
            "missingPrograms": [program for program in found.get("programs") or [] if which(program) is None]}


def answersEnvironment(pipName: Optional[str], acceptLicense: bool = False) -> Dict[str, str]:
    """The variables the installer reads, from the answers; raises AnswersMissing when one is missing."""
    found = requirementsFor(pipName)
    if not found:
        return {}
    environment = dict(found.get("fixed") or {})
    licence = found.get("license")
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
