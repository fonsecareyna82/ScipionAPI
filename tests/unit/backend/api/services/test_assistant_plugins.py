"""Installing plugins from the chat: which plugins of the catalog match what the user asked."""
import json

import pytest

from app.backend.api.services import assistant_plugins
from app.backend.api.services.assistant_actions import ProposalError
from app.backend.api.services.assistant_agent import AssistantTools

CATALOG = [{"pipName": "scipion-em-relion", "name": "relion", "summary": "Relion programs", "installed": True,
            "pipVersion": "5.1.0", "latestRelease": "5.1.0"},
           {"pipName": "scipion-em-reliontomo", "name": "reliontomo", "summary": "Relion for tomography",
            "installed": False, "latestRelease": "4.0.0"},
           {"pipName": "scipion-em-sphire", "name": "sphire", "summary": "crYOLO particle picking",
            "installed": False, "latestRelease": "3.2.0"},
           {"pipName": "scipion-em-topaz", "name": "topaz", "summary": "Topaz picking and denoising",
            "installed": False, "latestRelease": "3.2.0"},
           {"pipName": "scipion-em-cryosparc2", "name": "cryosparc2", "summary": "cryoSPARC wrapper",
            "installed": False, "latestRelease": "4.3.0"}]


def names(found):
    return {item["asked"]: [match["pipName"] for match in item["matches"]] for item in found}


def test_NamesFindTheCatalogsPlugins():
    found = assistant_plugins.find(["Relion", "scipion-em-topaz", "crYOLO", "cryosparc", "rel", "nothing"], CATALOG)
    assert names(found) == {
        # Its own name beats a name only starting with it
        "Relion": ["scipion-em-relion"], "scipion-em-topaz": ["scipion-em-topaz"],
        # A program named only in a plugin's summary
        "crYOLO": ["scipion-em-sphire"],
        "cryosparc": ["scipion-em-cryosparc2"], "rel": ["scipion-em-relion", "scipion-em-reliontomo"],
        "nothing": []}
    relion = found[0]["matches"][0]
    assert relion == {"pipName": "scipion-em-relion", "name": "relion", "summary": "Relion programs",
                      "version": "5.1.0", "installed": True}


def test_TheCardNeedsSomethingFound():
    with pytest.raises(ProposalError):
        assistant_plugins.find([], CATALOG)
    with pytest.raises(ProposalError):
        assistant_plugins.card(assistant_plugins.find(["nothing"], CATALOG))
    card = assistant_plugins.card(assistant_plugins.find(["topaz"], CATALOG), "to pick")
    assert card["action"] == "installplugin" and card["projectId"] == 0 and card["reason"] == "to pick"


def test_OnlyPluginsOfTheCatalogNotInstalledArePicked():
    assert assistant_plugins.chosen(["scipion-em-topaz", "scipion-em-topaz", "scipion-em-sphire"], CATALOG) == [
        "scipion-em-topaz", "scipion-em-sphire"]
    with pytest.raises(ProposalError, match="Already installed"):
        assistant_plugins.chosen(["scipion-em-relion"], CATALOG)
    with pytest.raises(ProposalError, match="Not in the catalog"):
        assistant_plugins.chosen(["scipion-em-evil"], CATALOG)
    with pytest.raises(ProposalError):
        assistant_plugins.chosen([], CATALOG)


def _tools(proposeInstallPlugin):
    nothing = lambda *args, **kwargs: {}
    return AssistantTools(lambda: [], lambda p: [], lambda p, q: None, lambda p, q, c: "", lambda p, q: {},
                          lambda q: [], nothing, nothing, nothing, proposeInstallPlugin=proposeInstallPlugin)


def test_TheToolIsOnlyForWhoMayManagePlugins():
    assert "propose_install_plugin" not in [tool["function"]["name"] for tool in _tools(None).definitions()]
    tools = _tools(lambda names, reason: assistant_plugins.card(assistant_plugins.find(names, CATALOG), reason))
    assert "propose_install_plugin" in [tool["function"]["name"] for tool in tools.definitions()]
    result, step = tools.call("propose_install_plugin", json.dumps({"names": ["relion", "crYOLO"], "reason": "x"}))
    assert step == "Proposed installing plugins"
    assert json.loads(result)["shownToTheUser"] == {"action": "installplugin", "found": [
        {"asked": "relion", "matches": [{"plugin": "relion", "installed": True}]},
        {"asked": "crYOLO", "matches": [{"plugin": "sphire", "installed": False}]}]}
    assert tools.proposals[0]["found"][1]["matches"][0]["pipName"] == "scipion-em-sphire"


INSTALLED = [dict(CATALOG[0], dirName="relion"),
             {"pipName": "scipion-em-gctf", "name": "gctf", "installed": True, "pipVersion": "3.2.0",
              "dirName": "gctf"},
             {"pipName": "scipion-em-imod", "name": "imod", "installed": True, "devel": True, "dirName": "imod"}]
HELP = [{"className": "ProtRelionRefine3D", "package": "relion"}, {"className": "ProtRelion2D", "package": "relion"},
        {"className": "ProtGctf", "package": "gctf"}]


def test_TheUninstallCardSaysWhatUsesThePlugin():
    plugin = assistant_plugins.installedPlugin("Relion", INSTALLED)
    assert assistant_plugins.classesOf(plugin, HELP) == ["ProtRelion2D", "ProtRelionRefine3D"]
    card = assistant_plugins.uninstallCard(plugin, {"protocols": 12, "projects": 3, "live": 0},
                                           ["scipion-em-reliontomo"], "not used")
    assert assistant_plugins.uninstallSummary(card) == {
        "action": "uninstallplugin", "name": "relion", "protocols": 12, "projects": 3, "running": 0,
        "dependents": ["scipion-em-reliontomo"]}
    assert assistant_plugins.blocker(card) == "these installed plugins need it: scipion-em-reliontomo"
    # Not installed, or from a local folder: refused
    with pytest.raises(ProposalError, match="No installed plugin"):
        assistant_plugins.installedPlugin("topaz", CATALOG)
    with pytest.raises(ProposalError, match="administrator"):
        assistant_plugins.uninstallCard(assistant_plugins.installedPlugin("imod", INSTALLED), {}, [])


def test_TheUninstallIsCheckedAgainWhenConfirmed():
    free = {"protocols": 2, "projects": 1, "live": 0}
    card = assistant_plugins.checkUninstall("scipion-em-gctf", " GCTF ", INSTALLED, free, [])
    assert card["pipName"] == "scipion-em-gctf"
    with pytest.raises(ProposalError, match="Write the plugin's name"):
        assistant_plugins.checkUninstall("scipion-em-gctf", "yes", INSTALLED, free, [])
    with pytest.raises(ProposalError, match="running"):
        assistant_plugins.checkUninstall("scipion-em-gctf", "gctf", INSTALLED, dict(free, live=1), [])
    with pytest.raises(ProposalError, match="need it"):
        assistant_plugins.checkUninstall("scipion-em-gctf", "gctf", INSTALLED, free, ["scipion-em-x"])
    with pytest.raises(ProposalError, match="not installed"):
        assistant_plugins.checkUninstall("scipion-em-topaz", "topaz", CATALOG, free, [])


def test_DependentsAreThePackagesThatAlwaysNeedIt():
    class Dist:
        def __init__(self, name, requires):
            self.metadata, self.requires = {"Name": name}, requires

    dists = [Dist("scipion-em-reliontomo", ["scipion-em-relion", "emtable"]),
             Dist("scipion-em-warp", ["scipion-em-reliontomo>=4.0.2"]),
             Dist("scipion-em-other", ['scipion_em_relion ; extra == "test"']),
             Dist("scipion-em-relion", ["emtools"])]
    assert assistant_plugins.dependentsOf("scipion-em-relion", dists) == ["scipion-em-reliontomo"]
