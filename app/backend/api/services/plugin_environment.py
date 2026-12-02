"""The environment a plugin's installation commands run in.

Plugin installers call "pip", "python3" or "conda" by name (e.g. cryoSPARC's removes an old pyem with "pip
uninstall", Xmipp's ./xmipp script runs "python3" and needs the xmipp3-installer package of Scipion's Python). Started
from a service, a worker or a shell where the environment was not activated, those names are other programs, or none,
and the installation fails. Scipion's own environment goes first in the PATH, as if it were activated.

Builds also read Scipion's folders from the environment: Xmipp links itself into software/em/xmipp (and its bindings
and libraries) only when SCIPION_SOFTWARE is set. The web workers export it; installations from the command line
did not, and Xmipp was left unlinked (its protocols then fail to import). It is exported here too.
"""
import os
import sys
from typing import Dict, Mapping, Optional


# Folders a process only uses when they exist: one that points nowhere breaks every temporary file of the programs
# it starts (GPG, flatpak, pip builds, protocols). Left over e.g. by an update that started the services with its
# own temporary folder and then removed it.
FOLDER_VARIABLES = ("TMPDIR", "TMP", "TEMP", "XDG_RUNTIME_DIR", "XDG_CACHE_HOME", "GNUPGHOME")


def withoutMissingFolders(environ: Mapping[str, str], isDir=os.path.isdir) -> Dict[str, str]:
    """A copy of environ without the FOLDER_VARIABLES that point to a folder that does not exist."""
    return {name: value for name, value in environ.items()
            if name not in FOLDER_VARIABLES or (value and isDir(value))}


def dropMissingFolders(isDir=os.path.isdir) -> list:
    """The same for this process (and Python's own temporary folder); the names dropped."""
    import tempfile

    dropped = [name for name in FOLDER_VARIABLES if name in os.environ and not (os.environ[name] and isDir(os.environ[name]))]
    for name in dropped:
        os.environ.pop(name, None)
    if tempfile.tempdir and not isDir(tempfile.tempdir):
        tempfile.tempdir = None
    return dropped


def environmentBin() -> str:
    return os.path.join(sys.prefix, "bin")


def scipionSoftware() -> Optional[str]:
    """Scipion's software folder (SCIPION_SOFTWARE), from the environment or from Scipion's configuration."""
    if os.environ.get("SCIPION_SOFTWARE"):
        return os.environ["SCIPION_SOFTWARE"]
    try:
        from pyworkflow import Config

        return str(Config.SCIPION_SOFTWARE) if getattr(Config, "SCIPION_SOFTWARE", None) else None
    except Exception:
        return None


def withEnvironmentPath(environ: Optional[Mapping[str, str]] = None, software=scipionSoftware) -> Dict[str, str]:
    """A copy of environ (os.environ by default) with Scipion's environment first in its PATH and SCIPION_SOFTWARE
    set."""
    result = withoutMissingFolders(os.environ if environ is None else environ)
    first = environmentBin()
    parts = [part for part in str(result.get("PATH") or "").split(os.pathsep) if part and part != first]
    result["PATH"] = os.pathsep.join([first] + parts)
    if not result.get("SCIPION_SOFTWARE"):
        folder = software()
        if folder:
            result["SCIPION_SOFTWARE"] = folder
    return result


def putEnvironmentFirst(software=scipionSoftware) -> None:
    """The same for this process, whose installation commands inherit its environment."""
    dropMissingFolders()
    prepared = withEnvironmentPath(software=software)
    os.environ["PATH"] = prepared["PATH"]
    if prepared.get("SCIPION_SOFTWARE"):
        os.environ["SCIPION_SOFTWARE"] = prepared["SCIPION_SOFTWARE"]


# Build jobs (-j) for plugin binaries: half of the machine's cores, at most MAX_INSTALL_JOBS (building in parallel
# also takes memory, and protocols may be running); SCIPIONWEB_INSTALL_JOBS sets it. Without -j, a devel installation
# compiled with one core (RELION or Xmipp on 1 of 128 cores).
MAX_INSTALL_JOBS = 16


def installJobs(environ: Optional[Mapping[str, str]] = None, cpuCount=os.cpu_count) -> int:
    value = str((os.environ if environ is None else environ).get("SCIPIONWEB_INSTALL_JOBS") or "").strip()
    if value:
        try:
            if int(value) >= 1:
                return int(value)
        except ValueError:
            pass
    return max(1, min(MAX_INSTALL_JOBS, (cpuCount() or 2) // 2))
