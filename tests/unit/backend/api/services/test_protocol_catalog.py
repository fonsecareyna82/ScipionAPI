"""The catalog of the protocols of every plugin, installed or not, read from the text of their code on GitHub."""
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.backend.api.services import protocol_catalog

PROTOCOL_CODE = '''
from pyworkflow.protocol import params
from pwem.protocols import ProtParticlePicking


class ProtCryoloPicking(ProtParticlePicking):
    """ Picks particles with crYOLO, a deep learning picker. """
    _label = 'cryolo picking'

    def _defineParams(self, form):
        form.addSection(label='Input')
        form.addParam('inputMicrographs', params.PointerParam, pointerClass='SetOfMicrographs',
                      label='Input micrographs', help='The micrographs ' 'to pick')
        form.addParam('threshold', params.FloatParam, default=0.3, label="Threshold",
                      help="Lower picks " + "more particles")
        form.addParam('extra', params.StringParam)  # hidden: no label


class _Helper:
    pass
'''


def plugin(tmp_path: Path, package: str = "sphire") -> Path:
    source = tmp_path / ("scipion-em-%s-abc123" % package)
    (source / package / "protocols").mkdir(parents=True)
    (source / package / "__init__.py").write_text("")
    (source / package / "protocols" / "__init__.py").write_text("")
    (source / package / "protocols" / "protocol_cryolo.py").write_text(PROTOCOL_CODE)
    (source / "tests").mkdir()
    (source / "tests" / "__init__.py").write_text("")
    return source


def test_TheRepositoryComesFromWhatPypiSays():
    assert protocol_catalog.repositoryOf({"info": {"home_page": "https://github.com/scipion-em/scipion-em-sphire.git",
                                                   "project_urls": {}}}) == "scipion-em/scipion-em-sphire"
    assert protocol_catalog.repositoryOf({"info": {"home_page": "https://example.org"}}) is None
    saved = {"catalog": {"scipion-em-a": {}, "scipion-em-b": {}},
             "pypi": {"scipion-em-a": {"info": {"project_urls": {"Homepage": "https://github.com/o/scipion-em-a"}}}}}
    assert protocol_catalog.repositories(saved) == {"scipion-em-a": ["o/scipion-em-a"]}
    # PyPI's address copied from another plugin: the plugin's own name is tried first
    assert protocol_catalog.candidates("scipion-em-appion", "scipion-em/scipion-em-warp") == [
        "scipion-em/scipion-em-appion", "scipion-em/scipion-em-warp"]


def test_TheNextRepositoryIsTriedWhenOneIsNotThere(tmp_path):
    tried = []

    def download(repository, folder):
        tried.append(repository)
        if repository == "o/scipion-em-sphire":
            raise OSError("HTTP Error 404: Not Found")
        return plugin(folder)

    catalog = protocol_catalog.build({"scipion-em-sphire": ["o/scipion-em-sphire", "o/sphire-plugin"]},
                                     downloadOne=download)
    assert tried == ["o/scipion-em-sphire", "o/sphire-plugin"]
    assert catalog["plugins"]["scipion-em-sphire"]["repository"] == "o/sphire-plugin"
    assert catalog["plugins"]["scipion-em-sphire"]["readBy"] == "code"


def test_TheProtocolsAreReadFromTheTextOfTheCode(tmp_path):
    source = plugin(tmp_path)
    assert protocol_catalog.packageOf(source) == "sphire"
    read = protocol_catalog.readPlugin(source, "sphire")
    assert read["readBy"] == "code" and read["errors"] == []
    [protocol] = read["protocols"]
    assert protocol["className"] == "ProtCryoloPicking" and protocol["label"] == "cryolo picking"
    assert protocol["doc"] == "Picks particles with crYOLO, a deep learning picker."
    assert protocol["package"] == "sphire" and protocol["module"] == "sphire.protocols.protocol_cryolo"
    assert protocol["params"] == [
        {"name": "inputMicrographs", "label": "Input micrographs", "help": "The micrographs to pick", "section": "",
         "group": "", "pointer": True, "pointerClass": "SetOfMicrographs", "multiple": False},
        {"name": "threshold", "label": "Threshold", "help": "Lower picks more particles", "section": "",
         "group": "", "pointer": False}]


def test_CodeThatDoesNotParseIsSaidNotRun(tmp_path):
    source = plugin(tmp_path)
    (source / "sphire" / "protocols" / "protocol_old.py").write_text('print "python 2"\n')
    read = protocol_catalog.readPlugin(source, "sphire")
    assert [item["className"] for item in read["protocols"]] == ["ProtCryoloPicking"]
    assert read["errors"] and read["errors"][0].startswith("protocol_old.py")


def test_TheCatalogHasEveryPluginAndWhatWentWrong(tmp_path):
    def download(repository, folder):
        if repository == "o/gone":
            raise OSError("HTTP Error 404: Not Found")
        if repository == "o/empty":
            (folder / "x").mkdir()
            return folder / "x"
        return plugin(folder)

    messages = []
    catalog = protocol_catalog.build({"scipion-em-sphire": "o/sphire", "scipion-em-gone": "o/gone",
                                      "scipion-em-empty": "o/empty"}, downloadOne=download, report=messages.append)
    plugins = catalog["plugins"]
    assert plugins["scipion-em-sphire"]["readBy"] == "code"
    assert plugins["scipion-em-sphire"]["package"] == "sphire"
    assert [item["className"] for item in plugins["scipion-em-sphire"]["protocols"]] == ["ProtCryoloPicking"]
    assert plugins["scipion-em-gone"] == {"repository": "o/gone", "package": "", "readBy": "none", "protocols": [],
                                          "errors": ["download: HTTP Error 404: Not Found"]}
    assert plugins["scipion-em-empty"]["errors"] == ["no Python package in its code"]
    assert catalog["builtAt"] and len(messages) == 2


def catalogData(days: float = 0):
    builtAt = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
    return {"builtAt": builtAt, "plugins": {
        "scipion-em-sphire": {"package": "sphire", "protocols": [{"className": "ProtCryoloPicking", "label": "cryolo"}]},
        "scipion-em-xmipp": {"package": "xmipp3", "protocols": [{"className": "XmippProtCTF", "label": "ctf"}]},
        "scipion-em-relion": {"package": "relion", "protocols": [{"className": "ProtRelionNew", "label": "new"},
                                                                 {"className": "ProtRelionOld", "label": "old"}]}}}


def test_OnlyThePluginsNotInstalledAreOffered():
    found = protocol_catalog.notInstalled(["ProtRelionOld"], ["xmipp3"], catalogData())
    # xmipp is installed (its package); relion is installed but older: its new protocol is not offered either
    assert [(item["className"], item["plugin"]) for item in found] == [
        ("ProtRelionNew", "scipion-em-relion"), ("ProtCryoloPicking", "scipion-em-sphire")]


def test_TheNewestCopyIsUsed(tmp_path):
    saved, shipped = tmp_path / "saved.json", tmp_path / "shipped.json"
    protocol_catalog.write(catalogData(days=10), saved)
    newer = catalogData(days=1)
    newer["plugins"]["scipion-em-new"] = {"package": "new", "protocols": []}
    protocol_catalog.write(newer, shipped)
    assert "scipion-em-new" in protocol_catalog.load(saved, shipped)["plugins"]
    assert protocol_catalog.load(tmp_path / "none.json", tmp_path / "none2.json") is None


def test_ACopyAWeekOldIsMadeAgainInTheBackground(tmp_path, monkeypatch):
    saved = tmp_path / "cache" / "protocol_catalog.json"
    monkeypatch.setattr(protocol_catalog, "SHIPPED", tmp_path / "shipped.json")
    monkeypatch.setattr(protocol_catalog, "load", lambda path=None, shipped=None: protocol_catalog._readFile(path))
    started = []
    fresh = catalogData()

    # Recent enough: nothing done
    protocol_catalog.write(catalogData(days=2), saved)
    assert not protocol_catalog.refreshInBackground(saved, start=started.append, builder=lambda: fresh)
    # A week old: made again in the background
    protocol_catalog.write(catalogData(days=8), saved)
    assert protocol_catalog.refreshInBackground(saved, start=started.append, builder=lambda: fresh)
    # Only one at a time
    assert not protocol_catalog.refreshInBackground(saved, start=started.append, builder=lambda: fresh)
    started[0]()
    assert json.loads(saved.read_text())["builtAt"] == fresh["builtAt"]

    # GitHub does not answer: the copy kept is dated now, so it is not tried again until a week later
    protocol_catalog.write(catalogData(days=8), saved)

    def fails():
        raise OSError("no network")

    assert protocol_catalog.refreshInBackground(saved, start=lambda run: run(), builder=fails)
    kept = json.loads(saved.read_text())
    assert "scipion-em-sphire" in kept["plugins"]
    assert not protocol_catalog.refreshInBackground(saved, start=started.append, builder=lambda: fresh)
