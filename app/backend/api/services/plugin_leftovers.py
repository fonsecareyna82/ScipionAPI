"""What an uninstalled plugin leaves in the environment's site-packages, cleaned so it does not break the plugin's
next installation.

Uninstalling removes only the files the package recorded when installed. What appeared later stays: a module's
cached .pyc, files the plugin wrote in its own folder, or the folder of an older install whose record is gone. Such a
folder (e.g. site-packages/reliontomo with only .pyc in it) is then imported instead of the plugin installed again
from its checkout (editable installs are found after the folders of site-packages), and the plugin fails. The
"editable" hooks of a package no longer installed (__editable__.<name>.pth and its finder) are left over too.

Only what belongs to the plugin asked about is looked at (its modules, its package name), and only what no installed
package owns: it is moved, not deleted, to a folder of the installation, so it can be put back.
"""
import logging
import os
import re
import shutil
import sysconfig
import time
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Set

logger = logging.getLogger(__name__)


def sitePackages() -> Path:
    return Path(sysconfig.get_paths()["purelib"])


def _normalized(name: str) -> str:
    """The name as pip writes it in file names: "scipion-em-xmipp" is "scipion_em_xmipp"."""
    return re.sub(r"[-_.]+", "_", str(name or "")).lower()


def ownedTopLevels(distributions=None) -> Set[str]:
    """The first part of every file the installed packages recorded (their folders and modules)."""
    from importlib import metadata

    owned: Set[str] = set()
    for dist in distributions if distributions is not None else metadata.distributions():
        for item in dist.files or []:
            parts = Path(str(item)).parts
            if parts and parts[0] not in ("..", "."):
                owned.add(parts[0])
    return owned


def installedNames(distributions=None) -> Set[str]:
    from importlib import metadata

    return {_normalized(dist.metadata.get("Name") or "")
            for dist in (distributions if distributions is not None else metadata.distributions())}


def modulesOf(pipName: str, distributions=None) -> List[str]:
    """The top-level modules an installed package brings (before uninstalling it): its recorded folders and, for an
    editable install, the ones its finder maps."""
    from importlib import metadata

    wanted = _normalized(pipName)
    for dist in distributions if distributions is not None else metadata.distributions():
        if _normalized(dist.metadata.get("Name") or "") != wanted:
            continue
        found: Set[str] = set()
        topLevel = dist.read_text("top_level.txt") or ""
        found.update(line.strip() for line in topLevel.splitlines() if line.strip())
        for item in dist.files or []:
            parts = Path(str(item)).parts
            if len(parts) > 1 and not parts[0].endswith((".dist-info", ".egg-info")) and parts[0] != "__pycache__":
                found.add(parts[0])
            name = Path(str(item)).name
            if name.startswith("__editable___") and name.endswith("_finder.py"):
                found.update(_finderModules(dist.locate_file(item)))
        return sorted(found)
    return []


def _finderModules(path) -> List[str]:
    """The modules an editable finder maps (its MAPPING = {'xmipp3': '/path/xmipp3'})."""
    try:
        text = Path(str(path)).read_text()
    except OSError:
        return []
    match = re.search(r"MAPPING[^=]*=\s*(\{[^}]*\})", text)
    return re.findall(r"'([A-Za-z_][A-Za-z0-9_]*)'\s*:", match.group(1)) if match else []


def packagesIn(folder: Path) -> List[str]:
    """The top-level packages of a plugin's checkout (its folders with an __init__.py)."""
    try:
        return sorted(child.name for child in Path(folder).iterdir()
                      if child.is_dir() and (child / "__init__.py").is_file() and child.name not in ("tests", "test"))
    except OSError:
        return []


def find(pipName: str, modules: Iterable[str], site: Optional[Path] = None, distributions=None) -> List[Path]:
    """The leftovers of this plugin in site-packages: its modules' folders no installed package owns, and the
    editable hooks of the package when it is not installed."""
    site = Path(site or sitePackages())
    owned = ownedTopLevels(distributions)
    found: List[Path] = []
    for module in sorted(set(modules)):
        if not module or "/" in module or module.startswith("."):
            continue
        for candidate in (site / module, site / ("%s.py" % module)):
            if candidate.exists() and candidate.name not in owned:
                found.append(candidate)
    name = _normalized(pipName)
    if name and name not in installedNames(distributions):
        for hook in sorted(site.glob("__editable__*")):
            # "__editable__.scipion_em_tomo-3.12.5.pth" and "__editable___scipion_em_tomo_3_12_5_finder.py"
            if re.match(r"_editable_%s_\d" % re.escape(name), _normalized(hook.name)):
                found.append(hook)
    return found


def leftoversFolder() -> Path:
    home = os.environ.get("SCIPION_HOME")
    if not home:
        raise RuntimeError("SCIPION_HOME is not set")
    return Path(home).expanduser() / "cache" / "site-packages-leftovers"


def clean(pipName: str, modules: Iterable[str], log: Callable[[str], None] = lambda message: None,
          site: Optional[Path] = None, keepIn: Optional[Path] = None, distributions=None) -> List[Dict[str, str]]:
    """Move this plugin's leftovers out of site-packages; [{path, movedTo}]. Never raises: a leftover that cannot
    be moved is only told."""
    try:
        found = find(pipName, modules, site, distributions)
    except Exception:
        logger.warning("Could not look for what %s left in site-packages", pipName, exc_info=True)
        return []
    if not found:
        return []
    moved = []
    try:
        target = Path(keepIn or leftoversFolder()) / ("%s-%s" % (_normalized(pipName), time.strftime("%Y%m%d-%H%M%S")))
        target.mkdir(parents=True, exist_ok=True)
    except Exception as error:
        log("Could not prepare a folder for what %s left in site-packages: %s" % (pipName, error))
        return []
    for path in found:
        try:
            destination = target / path.name
            shutil.move(str(path), str(destination))
            moved.append({"path": str(path), "movedTo": str(destination)})
            log("Moved what an earlier installation left: %s -> %s" % (path, destination))
        except Exception as error:
            log("Could not move %s: %s" % (path, error))
    return moved
