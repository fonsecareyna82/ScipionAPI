"""What an uninstalled plugin leaves in site-packages is moved aside, never what an installed package owns."""
from pathlib import Path

from app.backend.api.services import plugin_leftovers


class _Dist:
    def __init__(self, name, files, topLevel="", root=None):
        self.metadata = {"Name": name}
        self.files = [Path(item) for item in files]
        self._topLevel, self._root = topLevel, root

    def read_text(self, name):
        return self._topLevel if name == "top_level.txt" else None

    def locate_file(self, item):
        return Path(self._root) / item


def _site(tmp_path):
    site = tmp_path / "site-packages"
    # What an older reliontomo left: only cached code, no record of it
    (site / "reliontomo" / "__pycache__").mkdir(parents=True)
    (site / "reliontomo" / "__pycache__" / "convert.cpython-311.pyc").write_bytes(b"x")
    # An installed package's folder
    (site / "tomo").mkdir()
    (site / "tomo" / "__init__.py").write_text("")
    # The editable hooks of a package no longer installed, and of one installed
    (site / "__editable__.scipion_em_reliontomo-4.0.2.pth").write_text("import x")
    (site / "__editable___scipion_em_reliontomo_4_0_2_finder.py").write_text("MAPPING = {}")
    (site / "__editable__.scipion_em_tomo-3.12.5.pth").write_text("import x")
    return site


INSTALLED = [_Dist("scipion-em-tomo", ["tomo/__init__.py", "__editable__.scipion_em_tomo-3.12.5.pth"])]


def test_TheLeftoversOfAnUninstalledPluginAreFound(tmp_path):
    site = _site(tmp_path)
    found = plugin_leftovers.find("scipion-em-reliontomo", ["reliontomo"], site, INSTALLED)
    assert {path.name for path in found} == {"__editable___scipion_em_reliontomo_4_0_2_finder.py",
                                             "__editable__.scipion_em_reliontomo-4.0.2.pth", "reliontomo"}
    # What an installed package owns is never a leftover
    assert plugin_leftovers.find("scipion-em-tomo", ["tomo"], site, INSTALLED) == []


def test_LeftoversAreMovedAsideNotDeleted(tmp_path):
    site = _site(tmp_path)
    told = []
    moved = plugin_leftovers.clean("scipion-em-reliontomo", ["reliontomo"], told.append, site,
                                   tmp_path / "kept", INSTALLED)
    assert len(moved) == 3 and len(told) == 3
    assert not (site / "reliontomo").exists() and (site / "tomo").exists()
    kept = Path(moved[0]["movedTo"]).parent
    assert (kept / "reliontomo" / "__pycache__" / "convert.cpython-311.pyc").exists()
    # Nothing left: nothing done
    assert plugin_leftovers.clean("scipion-em-reliontomo", ["reliontomo"], told.append, site,
                                  tmp_path / "kept", INSTALLED) == []


def test_AnInstalledPackagesModulesAreKnownBeforeUninstalling(tmp_path):
    finder = tmp_path / "__editable___scipion_em_xmipp_29_1_0_finder.py"
    finder.write_text("MAPPING: dict[str, str] = {'xmipp3': '/plugins/scipion-em-xmipp/xmipp3'}\n")
    dists = [_Dist("scipion-em-xmipp", ["scipion_em_xmipp-29.1.0.dist-info/RECORD", finder.name], root=tmp_path),
             _Dist("scipion-em-relion", ["relion/__init__.py", "relion/convert.py"], topLevel="relion\n")]
    assert plugin_leftovers.modulesOf("scipion-em-xmipp", dists) == ["xmipp3"]
    assert plugin_leftovers.modulesOf("scipion_em_relion", dists) == ["relion"]
    assert plugin_leftovers.modulesOf("scipion-em-none", dists) == []


def test_ACheckoutsPackagesAreItsFoldersWithInit(tmp_path):
    for name in ("xmipp3", "tests", "docs"):
        (tmp_path / name).mkdir()
    (tmp_path / "xmipp3" / "__init__.py").write_text("")
    (tmp_path / "tests" / "__init__.py").write_text("")
    assert plugin_leftovers.packagesIn(tmp_path) == ["xmipp3"]
