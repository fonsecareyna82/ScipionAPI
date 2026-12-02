"""The environment a plugin's installation commands run in.

Plugin installers call "pip", "python3" or "conda" by name (e.g. cryoSPARC's removes an old pyem with "pip
uninstall", Xmipp's ./xmipp script runs "python3" and needs the xmipp3-installer package of Scipion's Python). Started
from a service, a worker or a shell where the environment was not activated, those names are other programs, or none,
and the installation fails. Scipion's own environment goes first in the PATH, as if it were activated.
"""
import os
import sys
from typing import Dict, Mapping, Optional


def environmentBin() -> str:
    return os.path.join(sys.prefix, "bin")


def withEnvironmentPath(environ: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    """A copy of environ (os.environ by default) with Scipion's environment first in its PATH."""
    result = dict(os.environ if environ is None else environ)
    first = environmentBin()
    parts = [part for part in str(result.get("PATH") or "").split(os.pathsep) if part and part != first]
    result["PATH"] = os.pathsep.join([first] + parts)
    return result


def putEnvironmentFirst() -> None:
    """The same for this process, whose installation commands inherit its environment."""
    os.environ["PATH"] = withEnvironmentPath()["PATH"]
