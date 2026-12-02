"""What a plugin's installation needs asked on the web before it starts (a license)."""
import os

import pytest

from app.backend.api.services import plugin_requirements


def test_TheAnswersBecomeTheInstallersVariables():
    assert plugin_requirements.answersEnvironment("scipion-em-relion") == {}
    with pytest.raises(plugin_requirements.AnswersMissing):
        plugin_requirements.answersEnvironment("scipion-em-chimera")
    assert plugin_requirements.answersEnvironment("scipion-em-chimera", acceptLicense=True) == {
        "CHIMERA_INSTALL_SCOPE": "user", "CHIMERA_LICENSE_ACCEPTED": "1"}


def test_MissingProgramsAreTold():
    told = plugin_requirements.describe("scipion-em-chimera", which=lambda program: None)
    assert told["needsLicense"] and told["missingPrograms"] == ["flatpak"]
    assert plugin_requirements.describe("scipion-em-chimera", which=lambda program: "/usr/bin/" + program)[
        "missingPrograms"] == []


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
