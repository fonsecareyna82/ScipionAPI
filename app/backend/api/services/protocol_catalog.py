"""The protocols of every plugin of the catalog, installed or not, so that the assistant can propose one whose plugin
is not installed yet (installing the plugin first).

The list is made from each plugin's code on GitHub (the address PyPI gives for it), reading only its text: nothing
downloaded is installed or run. ~15 s for ~90 plugins and ~750 protocols. It gives each protocol's label, description
and the parameters written plainly in its class (about half of them: inherited ones are missing), enough to know that
it exists, what it does and which plugin brings it.

A copy ships with ScipionWeb (resources/protocol_catalog.json, made again by every release) and each server makes its
own again in the background when its copy is a week old. It is only used for plugins that are not installed: the help
of an installed protocol always comes from the protocol itself.
"""
from __future__ import annotations

import ast
import io
import json
import logging
import re
import shutil
import tarfile
import tempfile
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from app.backend.api.services import plugin_catalog

logger = logging.getLogger(__name__)

SHIPPED = Path(__file__).resolve().parents[2] / "resources" / "protocol_catalog.json"
REFRESH_SECONDS = 7 * 24 * 3600.0
DOWNLOAD_SECONDS = 120.0
DOWNLOAD_WORKERS = 16
READ_WORKERS = 6
ARCHIVE_URL = "https://github.com/%s/archive/HEAD.tar.gz"
DOC_CHARS = 1500  # what the help shows of a description: the catalog stays small
HELP_CHARS = 400
NOT_PACKAGES = {"tests", "test", "docs", "doc", "scripts", "build", "dist", "examples"}
GITHUB = re.compile(r"https?://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)")

_lock = threading.Lock()
_cache: Dict[str, Any] = {"key": None, "data": None}
_refreshing = threading.Event()


# Where each plugin's code is --------------------------------------------------------------------------------------
def repositoryOf(pypiInfo: Any) -> Optional[str]:
    """"owner/name" of the plugin's GitHub repository, from what PyPI says of it (home page, project links)."""
    match = GITHUB.search(json.dumps(pypiInfo or {}))
    if not match:
        return None
    name = match.group(2)
    if name.endswith(".git"):
        name = name[:-4]
    return "%s/%s" % (match.group(1), name)


def candidates(pipName: str, repository: str) -> List[str]:
    """The repositories to try for a plugin: PyPI's address is sometimes copied from another plugin (Appion's says
    Warp's), so when its name is not the plugin's, the plugin's own name under the same owner is tried first."""
    owner, name = repository.split("/", 1)
    if name.lower() == pipName.lower():
        return [repository]
    return ["%s/%s" % (owner, pipName), repository]


def repositories(saved: Optional[Dict[str, Any]]) -> Dict[str, List[str]]:
    """{pipName: ["owner/name", ...]} (the ones to try, in order) for the plugins of a saved plugin catalog."""
    found = {}
    for pipName in sorted(((saved or {}).get("catalog") or {}).keys()):
        repository = repositoryOf(((saved or {}).get("pypi") or {}).get(pipName))
        if repository:
            found[pipName] = candidates(pipName, repository)
    return found


def pluginRepositories() -> Dict[str, List[str]]:
    """The plugins of the catalog and their repository: the live catalog when it answers (saving it), else the last
    one read well, else the one shipped."""
    try:
        plugin_catalog.PluginCatalog().getPlugins()
    except Exception:
        logger.warning("The plugin catalog could not be read now; using the saved one", exc_info=True)
    saved = plugin_catalog.readSaved(plugin_catalog.savedCatalogPath()) or plugin_catalog.readSaved(
        plugin_catalog.SHIPPED_CATALOG)
    return repositories(saved)


# Downloading ------------------------------------------------------------------------------------------------------
def download(repository: str, folder: Path, timeout: float = DOWNLOAD_SECONDS) -> Path:
    """The code of the repository's main branch, unpacked in folder (a new, empty one); its top folder."""
    with urllib.request.urlopen(ARCHIVE_URL % repository, timeout=timeout) as answer:
        data = answer.read()
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
        archive.extractall(folder, filter="data")
    tops = [path for path in folder.iterdir() if path.is_dir()]
    if len(tops) != 1:
        raise ValueError("unexpected archive of %s" % repository)
    return tops[0]


def packageOf(source: Path) -> Optional[str]:
    """The plugin's Python package in its code: the folder with an __init__.py that has its protocols."""
    candidates = [path for path in sorted(source.iterdir())
                  if path.is_dir() and (path / "__init__.py").is_file() and path.name.lower() not in NOT_PACKAGES
                  and not path.name.startswith(".")]
    withProtocols = [path for path in candidates
                     if (path / "protocols").is_dir() or (path / "protocols.py").is_file()
                     or (path / "protocols.conf").is_file()]
    chosen = withProtocols or candidates
    return chosen[0].name if chosen else None


# Reading ------------------------------------------------------------------------------------------------------------
def _constant(node: Any) -> Optional[str]:
    """The text of a string written plainly (also "a" "b" and "a" + "b")."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _constant(node.left), _constant(node.right)
        return left + right if left is not None and right is not None else None
    if isinstance(node, ast.JoinedStr):
        return "".join(part.value for part in node.values if isinstance(part, ast.Constant)) or None
    return None


def _keyword(call: ast.Call, name: str) -> Optional[str]:
    for keyword in call.keywords:
        if keyword.arg == name:
            return _constant(keyword.value)
    return None


def _paramsOf(cls: ast.ClassDef) -> List[Dict[str, Any]]:
    """The parameters added with form.addParam("name", params.SomeParam, label="...", help="...") in the class."""
    found, seen = [], set()
    for node in ast.walk(cls):
        if not (isinstance(node, ast.Call) and getattr(node.func, "attr", None) == "addParam" and node.args):
            continue
        name = _constant(node.args[0])
        param = node.args[1] if len(node.args) > 1 else None
        # The keywords go with addParam; an older way calls the param class with them
        call = param if isinstance(param, ast.Call) else node
        kindNode = param.func if isinstance(param, ast.Call) else param
        label = _keyword(call, "label")
        if not name or name in seen or not label:
            continue
        seen.add(name)
        kind = getattr(kindNode, "id", None) or getattr(kindNode, "attr", None) or ""
        entry = {"name": name, "label": label.strip(), "help": (_keyword(call, "help") or "").strip()[:HELP_CHARS],
                 "section": "", "group": "", "pointer": "Pointer" in kind or "Relation" in kind}
        if entry["pointer"]:
            entry["pointerClass"] = _keyword(call, "pointerClass") or ""
            entry["multiple"] = "Multi" in kind
        found.append(entry)
    return found


def readByCode(source: Path, package: str) -> Dict[str, Any]:
    """{"protocols", "errors"} from the text of the plugin's code, without running it: the classes with a _label,
    their description and the parameters written plainly in them."""
    root = source / package
    files = sorted((root / "protocols").rglob("*.py")) if (root / "protocols").is_dir() else []
    if (root / "protocols.py").is_file():
        files.append(root / "protocols.py")
    protocols, errors, seen = [], [], set()
    for path in files:
        try:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
        except Exception as error:
            errors.append("%s: %s" % (path.name, error))
            continue
        module = ".".join(path.relative_to(source).with_suffix("").parts)
        for node in tree.body:
            if not isinstance(node, ast.ClassDef) or node.name in seen:
                continue
            label = next((_constant(item.value) for item in node.body if isinstance(item, ast.Assign)
                          and any(getattr(target, "id", None) == "_label" for target in item.targets)), None)
            if not label:
                continue
            seen.add(node.name)
            protocols.append({"className": node.name, "label": label,
                              "doc": (ast.get_docstring(node) or "").strip()[:DOC_CHARS],
                              "params": _paramsOf(node), "package": package, "module": module})
    return {"protocols": protocols, "errors": errors}


def readPlugin(source: Path, package: str) -> Dict[str, Any]:
    read = readByCode(source, package)
    return {"readBy": "code" if read["protocols"] else "none", "protocols": read["protocols"],
            "errors": read["errors"]}


# Making the catalog -------------------------------------------------------------------------------------------------
def build(repositoriesOf: Optional[Dict[str, Any]] = None,
          downloadOne: Callable[[str, Path], Path] = download,
          readOne: Callable[[Path, str], Dict[str, Any]] = readPlugin,
          report: Callable[[str], None] = lambda message: None) -> Dict[str, Any]:
    """{"builtAt", "plugins": {pipName: {"repository", "package", "readBy", "protocols", "errors"}}}."""
    repositoriesOf = pluginRepositories() if repositoriesOf is None else repositoriesOf
    started = time.time()
    work = Path(tempfile.mkdtemp(prefix="protocol-catalog-"))
    plugins: Dict[str, Dict[str, Any]] = {}
    try:
        def fetch(item: Tuple[int, Tuple[str, Any]]):
            index, (pipName, tried) = item
            tried = [tried] if isinstance(tried, str) else list(tried)
            error = "no repository"
            for number, repository in enumerate(tried):
                folder = work / ("%03d-%d" % (index, number))  # each one in a new, empty folder
                folder.mkdir()
                try:
                    source = downloadOne(repository, folder)
                    return pipName, repository, source, packageOf(source), None
                except Exception as failed:
                    error = str(failed)[:300]
            return pipName, tried[-1], None, None, error

        with ThreadPoolExecutor(max_workers=DOWNLOAD_WORKERS) as pool:
            fetched = list(pool.map(fetch, enumerate(sorted(repositoriesOf.items()))))
        report("Downloaded %d plugins in %.0f s" % (len([item for item in fetched if item[2]]), time.time() - started))

        def read(item):
            pipName, repository, source, package, error = item
            entry = {"repository": repository, "package": package or "", "readBy": "none",
                     "protocols": [], "errors": []}
            if error:
                entry["errors"] = ["download: " + error]
            elif not package:
                entry["errors"] = ["no Python package in its code"]
            else:
                entry.update(readOne(source, package))
            return pipName, entry

        with ThreadPoolExecutor(max_workers=READ_WORKERS) as pool:
            for pipName, entry in pool.map(read, fetched):
                plugins[pipName] = entry
    finally:
        shutil.rmtree(work, ignore_errors=True)
    total = sum(len(entry["protocols"]) for entry in plugins.values())
    report("Read %d protocols of %d plugins in %.0f s" % (total, len(plugins), time.time() - started))
    return {"builtAt": datetime.now(timezone.utc).isoformat(timespec="seconds"), "plugins": plugins}


def write(catalog: Dict[str, Any], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(catalog, separators=(",", ":"), sort_keys=True), encoding="utf-8")
    temporary.replace(path)


# Using it ---------------------------------------------------------------------------------------------------------
def savedPath() -> Optional[Path]:
    saved = plugin_catalog.savedCatalogPath()
    return saved.parent / "protocol_catalog.json" if saved else None


def _readFile(path: Optional[Path]) -> Optional[Dict[str, Any]]:
    try:
        if path and path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data.get("plugins"), dict) and data["plugins"]:
                return data
    except Exception:
        logger.warning("The protocol catalog %s could not be read", path, exc_info=True)
    return None


def _age(data: Optional[Dict[str, Any]], now: float) -> float:
    try:
        return now - datetime.fromisoformat(str(data["builtAt"])).timestamp()
    except Exception:
        return float("inf")


def load(saved: Optional[Path] = None, shipped: Path = SHIPPED) -> Optional[Dict[str, Any]]:
    """The newest of this server's copy and the one shipped (kept in memory until one of them changes)."""
    saved = savedPath() if saved is None else saved
    key = tuple((str(path), path.stat().st_mtime) for path in (saved, shipped) if path and path.is_file())
    with _lock:
        if _cache["key"] == key and key:
            return _cache["data"]
    now = time.time()
    candidates = [data for data in (_readFile(saved), _readFile(shipped)) if data]
    data = min(candidates, key=lambda item: _age(item, now)) if candidates else None
    with _lock:
        _cache["key"], _cache["data"] = key, data
    return data


def refreshInBackground(saved: Optional[Path] = None, now: Optional[float] = None,
                        start: Callable[[Callable[[], None]], None] = lambda run: threading.Thread(
                            target=run, name="protocol-catalog", daemon=True).start(),
                        builder: Callable[[], Dict[str, Any]] = build) -> bool:
    """Makes this server's copy again, in the background, when the newest one is a week old; True when it started."""
    saved = savedPath() if saved is None else saved
    if saved is None or _refreshing.is_set():
        return False
    if _age(load(saved), now or time.time()) < REFRESH_SECONDS:
        return False
    _refreshing.set()

    def run():
        try:
            write(builder(), saved)
        except Exception:
            logger.warning("The protocol catalog could not be made again (GitHub may not answer)", exc_info=True)
            # Not again until a week later: the copy kept is good enough meanwhile
            try:
                current = _readFile(saved) or _readFile(SHIPPED) or {"plugins": {}}
                if current.get("plugins"):
                    write(dict(current, builtAt=datetime.now(timezone.utc).isoformat(timespec="seconds")), saved)
            except Exception:
                pass
        finally:
            _refreshing.clear()

    start(run)
    return True


def notInstalled(installedClasses: Iterable[str], installedPackages: Iterable[str],
                 data: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """The protocols of the plugins that are not installed, as the help gives the installed ones, each with the
    plugin it comes in ("plugin": its pip name)."""
    data = load() if data is None else data
    classes, packages = set(installedClasses), set(installedPackages)
    found = []
    for pipName, entry in sorted(((data or {}).get("plugins") or {}).items()):
        if entry.get("package") in packages:
            continue
        for protocol in entry.get("protocols") or []:
            if protocol.get("className") and protocol["className"] not in classes:
                found.append(dict(protocol, plugin=pipName))
    return found
