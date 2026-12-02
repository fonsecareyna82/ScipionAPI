"""The scipionapi script finds the installation's conda without conda in the PATH (never activated in this shell)."""
import shutil
import subprocess
from pathlib import Path

WRAPPER = Path(__file__).resolve().parents[3] / "scripts" / "scipionapi"


def _installation(tmp_path):
    root = tmp_path / "scipionweb"
    (root / "scripts").mkdir(parents=True)
    (root / "scipion_home").mkdir()
    (root / "pyproject.toml").write_text("")
    (root / "alembic.ini").write_text("")
    shutil.copy(WRAPPER, root / "scripts" / "scipionapi")
    return root


def _conda(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('#!/bin/sh\necho "conda 26.9.4"\n')
    path.chmod(0o755)
    return path


def _help(root, home):
    return subprocess.run(["bash", str(root / "scripts" / "scipionapi"), "--help"], capture_output=True, text=True,
                          env={"HOME": str(home), "PATH": "/usr/bin:/bin"})


def test_TheCondaKeptInTheInstallationsEnvFile(tmp_path):
    root = _installation(tmp_path)
    conda = _conda(tmp_path / "elsewhere" / "bin" / "conda")
    (root / "scipion_home" / ".env").write_text('API_PORT=8080\nCONDA_EXE="%s"\n' % conda)
    result = _help(root, tmp_path / "home")
    assert result.returncode == 0, result.stderr
    assert str(conda) in result.stdout


def test_MiniforgeBesideTheInstallation(tmp_path):
    root = _installation(tmp_path)
    conda = _conda(tmp_path / "scipionweb-miniforge3" / "bin" / "conda")
    result = _help(root, tmp_path / "home")
    assert result.returncode == 0 and str(conda) in result.stdout


def test_NoCondaAnywhereIsTold(tmp_path):
    result = _help(_installation(tmp_path), tmp_path / "home")
    assert result.returncode != 0 and "conda is required" in result.stderr
