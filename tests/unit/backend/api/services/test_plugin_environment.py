"""Plugin installers find Scipion's own pip and python first in the PATH."""
import os

from app.backend.api.services import plugin_environment


def test_TheEnvironmentGoesFirstOnce(monkeypatch):
    monkeypatch.setattr(plugin_environment.sys, "prefix", "/envs/scipion")
    first = os.path.join("/envs/scipion", "bin")
    result = plugin_environment.withEnvironmentPath({"PATH": os.pathsep.join(["/usr/bin", first, "/bin"]),
                                                     "OTHER": "kept"})
    assert result["PATH"] == os.pathsep.join([first, "/usr/bin", "/bin"]) and result["OTHER"] == "kept"
    assert plugin_environment.withEnvironmentPath({})["PATH"] == first


def test_ThisProcessGetsItToo(monkeypatch):
    monkeypatch.setattr(plugin_environment.sys, "prefix", "/envs/scipion")
    monkeypatch.setenv("PATH", "/usr/bin")
    plugin_environment.putEnvironmentFirst()
    assert os.environ["PATH"] == os.pathsep.join([os.path.join("/envs/scipion", "bin"), "/usr/bin"])
