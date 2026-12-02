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


def test_FoldersThatNoLongerExistAreDropped(monkeypatch, tmp_path):
    """An update once started the services with its own TMPDIR and removed it: GPG, flatpak and every temporary
    file of the workers failed ("No such file or directory")."""
    import tempfile

    gone = str(tmp_path / "removed")
    kept = str(tmp_path)
    environ = {"TMPDIR": gone, "XDG_RUNTIME_DIR": kept, "GNUPGHOME": "", "PATH": "/usr/bin", "OTHER": gone}
    clean = plugin_environment.withoutMissingFolders(environ)
    # Only folder variables are looked at
    assert clean == {"XDG_RUNTIME_DIR": kept, "PATH": "/usr/bin", "OTHER": gone}

    monkeypatch.setenv("TMPDIR", gone)
    monkeypatch.setenv("XDG_CACHE_HOME", kept)
    monkeypatch.setattr(tempfile, "tempdir", gone)
    assert plugin_environment.dropMissingFolders() == ["TMPDIR"]
    assert "TMPDIR" not in os.environ and os.environ["XDG_CACHE_HOME"] == kept and tempfile.tempdir is None
    # The installers' environment is cleaned too
    monkeypatch.setenv("TMPDIR", gone)
    assert "TMPDIR" not in plugin_environment.withEnvironmentPath(software=lambda: None)


def test_InstallJobsFollowTheMachine():
    """Half of the cores, at most 16, at least 1; SCIPIONWEB_INSTALL_JOBS sets it."""
    assert plugin_environment.installJobs({}, cpuCount=lambda: 128) == 16
    assert plugin_environment.installJobs({}, cpuCount=lambda: 8) == 4
    assert plugin_environment.installJobs({}, cpuCount=lambda: 1) == 1
    assert plugin_environment.installJobs({}, cpuCount=lambda: None) == 1
    assert plugin_environment.installJobs({"SCIPIONWEB_INSTALL_JOBS": "32"}, cpuCount=lambda: 128) == 32
    assert plugin_environment.installJobs({"SCIPIONWEB_INSTALL_JOBS": "x"}, cpuCount=lambda: 8) == 4
    assert plugin_environment.installJobs({"SCIPIONWEB_INSTALL_JOBS": "0"}, cpuCount=lambda: 8) == 4
