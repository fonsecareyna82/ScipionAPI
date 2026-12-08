"""What a plugin's installation needs asked on the web before it starts (a license)."""
import os

import pytest

from app.backend.api.services import plugin_requirements


@pytest.fixture(autouse=True)
def notInstalled(monkeypatch):
    """ChimeraX not installed on the machine, unless a test says so."""
    monkeypatch.setattr(plugin_requirements, "_runsOk", lambda command: False)


def test_TheAnswersBecomeTheInstallersVariables():
    assert plugin_requirements.answersEnvironment("scipion-em-relion") == {}
    with pytest.raises(plugin_requirements.AnswersMissing):
        plugin_requirements.answersEnvironment("scipion-em-chimera")
    assert plugin_requirements.answersEnvironment("scipion-em-chimera", acceptLicense=True) == {
        "CHIMERA_INSTALL_SCOPE": "user", "CHIMERA_LICENSE_ACCEPTED": "1"}


def test_MissingProgramsAreTold(monkeypatch):
    monkeypatch.setitem(plugin_requirements.REQUIREMENTS, "scipion-em-example", {"programs": ["example-tool"]})
    told = plugin_requirements.describe("scipion-em-example", which=lambda program: None)
    assert told["missingPrograms"] == ["example-tool"]
    assert plugin_requirements.describe("scipion-em-example", which=lambda program: "/usr/bin/" + program)[
        "missingPrograms"] == []


def test_ChimeraNeedsNoFlatpakBeforehand():
    """ChimeraX comes from the package of the distribution when there is one: flatpak is not asked for first."""
    told = plugin_requirements.describe("scipion-em-chimera", which=lambda program: None)
    assert told["needsLicense"] and told["missingPrograms"] == []


def test_WebProcessesNeverAskWhoItIsFor():
    environ = {"CHIMERA_INSTALL_SCOPE": "system"}
    plugin_requirements.setUnattendedDefaults(environ)
    # What an administrator set is kept
    assert environ == {"CHIMERA_INSTALL_SCOPE": "system"}
    environ = {}
    plugin_requirements.setUnattendedDefaults(environ)
    assert environ == {"CHIMERA_INSTALL_SCOPE": "user"}


def test_TheVariablesLastOnlyForTheInstallation(monkeypatch):
    monkeypatch.delenv("CHIMERA_LICENSE_ACCEPTED", raising=False)
    monkeypatch.setenv("CHIMERA_INSTALL_SCOPE", "user")
    with plugin_requirements.answered({"CHIMERA_LICENSE_ACCEPTED": "1", "CHIMERA_INSTALL_SCOPE": "user"}):
        assert os.environ["CHIMERA_LICENSE_ACCEPTED"] == "1"
    assert "CHIMERA_LICENSE_ACCEPTED" not in os.environ and os.environ["CHIMERA_INSTALL_SCOPE"] == "user"


def test_AProgramInstalledAlreadyIsNotAskedAgain(monkeypatch):
    """ChimeraX installed already (for this user or for all, by an administrator): no license asked, nothing to
    download; the installer only makes Scipion's launcher."""
    asked = []
    installed = lambda command: asked.append(command) or True
    told = plugin_requirements.describe("scipion-em-chimera", runsOk=installed)
    assert told == {"needsLicense": False, "license": None, "missingPrograms": [], "alreadyInstalled": True}
    assert asked == [["flatpak", "info", "edu.ucsf.rbvi.ChimeraX"]]
    assert plugin_requirements.answersEnvironment("scipion-em-chimera", runsOk=installed) == {
        "CHIMERA_INSTALL_SCOPE": "user"}
    # Accepted anyway: given as it is
    assert plugin_requirements.answersEnvironment("scipion-em-chimera", acceptLicense=True, runsOk=installed)[
        "CHIMERA_LICENSE_ACCEPTED"] == "1"
    assert plugin_requirements.describe("scipion-em-relion")["alreadyInstalled"] is False
