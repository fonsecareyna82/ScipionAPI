"""Plugin installers find Scipion's own pip and python first in the PATH."""
import os

from app.backend.api.services import plugin_environment


def test_TheEnvironmentGoesFirstOnce(monkeypatch):
    monkeypatch.setattr(plugin_environment.sys, "prefix", "/envs/scipion")
    first = os.path.join("/envs/scipion", "bin")
    result = plugin_environment.withEnvironmentPath({"PATH": os.pathsep.join(["/usr/bin", first, "/bin"]),
                                                     "OTHER": "kept"}, software=lambda: None)
    assert result["PATH"] == os.pathsep.join([first, "/usr/bin", "/bin"]) and result["OTHER"] == "kept"
    assert plugin_environment.withEnvironmentPath({}, software=lambda: None)["PATH"] == first


def test_ThisProcessGetsItToo(monkeypatch):
    monkeypatch.setattr(plugin_environment.sys, "prefix", "/envs/scipion")
    monkeypatch.setenv("PATH", "/usr/bin")
    plugin_environment.putEnvironmentFirst(software=lambda: None)
    assert os.environ["PATH"] == os.pathsep.join([os.path.join("/envs/scipion", "bin"), "/usr/bin"])


def test_BuildsKnowScipionsSoftwareFolder(monkeypatch):
    """Xmipp links itself into Scipion only when SCIPION_SOFTWARE is set: it is given when missing, kept if set."""
    given = plugin_environment.withEnvironmentPath({"PATH": "/usr/bin"}, software=lambda: "/scipion/software")
    assert given["SCIPION_SOFTWARE"] == "/scipion/software"
    kept = plugin_environment.withEnvironmentPath({"SCIPION_SOFTWARE": "/mine"}, software=lambda: "/scipion/software")
    assert kept["SCIPION_SOFTWARE"] == "/mine"
    monkeypatch.delenv("SCIPION_SOFTWARE", raising=False)
    plugin_environment.putEnvironmentFirst(software=lambda: "/scipion/software")
    assert os.environ["SCIPION_SOFTWARE"] == "/scipion/software"
