"""Installing plugins from the chat ("install what I need to pick with crYOLO"): a card with the plugins of the
catalog that match what the user asked, installed by the user's click through the same installation as the Plugins
page (a task of the plugins worker). Only for who may manage plugins, and only plugins of the catalog: a local
checkout (devel) is installed by an administrator.
"""
import re
import unicodedata
from typing import Any, Dict, List

from app.backend.api.services.assistant_actions import ProposalError

MAX_NAMES = 6
MAX_MATCHES = 6
MAX_PICKED = 10
PREFIXES = ("scipion-em-", "scipion-chem-", "scipion-")


def _plain(text: Any) -> str:
    text = unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode()
    return " ".join(text.lower().split())


def _words(text: Any) -> List[str]:
    return [word for word in re.split(r"[^a-z0-9]+", _plain(text)) if word]


def _short(pipName: Any) -> str:
    name = _plain(pipName)
    for prefix in PREFIXES:
        if name.startswith(prefix):
            return name[len(prefix):]
    return name


def _score(asked: str, plugin: Dict[str, Any]) -> int:
    """How well a plugin matches what was asked: 3 its name, 2 every word starts a word of its name, 1 every word
    is in its summary; 0 none."""
    askedPlain = _plain(asked)
    askedShort = _short(askedPlain).replace(" ", "")
    short = _short(plugin.get("pipName"))
    if askedShort and askedShort in (short.replace("-", ""), _plain(plugin.get("name")).replace(" ", "")):
        return 3
    words = _words(_short(askedPlain))
    if not words:
        return 0
    nameWords = _words(short) + _words(plugin.get("name"))
    if all(any(part.startswith(word) for part in nameWords) for word in words):
        return 2
    summary = set(_words(plugin.get("summary")))
    return 1 if all(word in summary for word in words) else 0


def _plugin(plugin: Dict[str, Any]) -> Dict[str, Any]:
    return {"pipName": str(plugin["pipName"]), "name": str(plugin.get("name") or plugin["pipName"]),
            "summary": str(plugin.get("summary") or "")[:300],
            "version": str(plugin.get("pipVersion") or plugin.get("latestRelease") or ""),
            "installed": bool(plugin.get("installed"))}


def find(names: Any, plugins: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """[{asked, matches: [plugin]}] for each name asked, the best matches first."""
    if isinstance(names, str):
        names = [names]
    if not isinstance(names, list) or not [name for name in names if str(name or "").strip()]:
        raise ProposalError("Say which plugin or program to install")
    if len(names) > MAX_NAMES:
        raise ProposalError("At most %d plugins at once" % MAX_NAMES)
    found = []
    for name in names:
        asked = " ".join(str(name or "").split())
        if not asked:
            continue
        scored = [(_score(asked, plugin), plugin) for plugin in plugins if plugin.get("pipName")]
        best = max([score for score, _ in scored] or [0])
        matches = [_plugin(plugin) for score, plugin in scored if score and score == best]
        found.append({"asked": asked, "matches": sorted(matches, key=lambda item: item["pipName"])[:MAX_MATCHES]})
    return found


def card(found: List[Dict[str, Any]], reason: str = "") -> Dict[str, Any]:
    if not any(item["matches"] for item in found):
        raise ProposalError("No plugin of the catalog matches %s" % ", ".join(item["asked"] for item in found))
    return {"kind": "action", "action": "installplugin", "projectId": 0, "protocolId": "", "found": found,
            "reason": str(reason or "")[:500]}


def summary(card: Dict[str, Any]) -> Dict[str, Any]:
    """What the model hears: which plugins were found for each name and whether they are installed already."""
    heard = {"action": "installplugin",
             "found": [{"asked": item["asked"],
                        "matches": [{"plugin": match["name"], "installed": match["installed"]}
                                    for match in item["matches"]]} for item in card.get("found") or []]}
    if card.get("then"):
        heard["then"] = ("%s comes with this plugin: once the user installs it, the chat asks you again to propose it"
                         % card["then"]["label"])
    return heard


def chosen(pipNames: Any, plugins: List[Dict[str, Any]]) -> List[str]:
    """The plugins the user picked on the card, checked to be in the catalog and not installed yet."""
    if not isinstance(pipNames, list) or not pipNames:
        raise ProposalError("Choose which plugins to install")
    picked = list(dict.fromkeys(str(item or "").strip() for item in pipNames if str(item or "").strip()))
    if len(picked) > MAX_PICKED:
        raise ProposalError("At most %d plugins at once" % MAX_PICKED)
    known = {str(plugin.get("pipName")): plugin for plugin in plugins if plugin.get("pipName")}
    missing = [name for name in picked if name not in known]
    if missing:
        raise ProposalError("Not in the catalog: %s" % ", ".join(missing))
    installed = [name for name in picked if known[name].get("installed")]
    if installed:
        raise ProposalError("Already installed: %s" % ", ".join(installed))
    return picked


# Uninstalling -------------------------------------------------------------------------------------------------------
def _package(plugin: Dict[str, Any]) -> str:
    """The module a plugin's code is in ("scipion-em-relion" is "relion")."""
    return str(plugin.get("dirName") or _short(plugin.get("pipName")).replace("-", "_"))


def _isDevel(plugin: Dict[str, Any]) -> bool:
    return bool(plugin.get("devel")) or plugin.get("installMode") == "devel"


def installedPlugin(name: Any, plugins: List[Dict[str, Any]]) -> Dict[str, Any]:
    """The one installed plugin the user named; refused when none or several match."""
    asked = " ".join(str(name or "").split())
    if not asked:
        raise ProposalError("Say which plugin to uninstall")
    installed = [plugin for plugin in plugins if plugin.get("pipName") and plugin.get("installed")]
    scored = [(_score(asked, plugin), plugin) for plugin in installed]
    best = max([score for score, _ in scored] or [0])
    matches = [plugin for score, plugin in scored if score and score == best]
    if not matches:
        raise ProposalError("No installed plugin matches %s" % asked)
    if len(matches) > 1:
        raise ProposalError("Several installed plugins match %s: %s. Ask the user which one"
                            % (asked, ", ".join(str(plugin.get("name") or plugin["pipName"]) for plugin in matches)))
    return matches[0]


def classesOf(plugin: Dict[str, Any], protocolsHelp: List[Dict[str, Any]]) -> List[str]:
    """The protocol classes of a plugin (from where their code is)."""
    package = _package(plugin)
    return sorted({str(item["className"]) for item in protocolsHelp if item.get("package") == package})


def uninstallCard(plugin: Dict[str, Any], usage: Dict[str, int], dependents: List[str],
                  reason: str = "") -> Dict[str, Any]:
    """usage: {protocols, projects, live} of its protocols in every project; dependents: the installed plugins
    that need it."""
    if _isDevel(plugin):
        raise ProposalError("%s is installed from a local folder (devel): an administrator uninstalls it"
                            % (plugin.get("name") or plugin["pipName"]))
    return {"kind": "action", "action": "uninstallplugin", "projectId": 0, "protocolId": "",
            "pipName": str(plugin["pipName"]), "name": str(plugin.get("name") or plugin["pipName"]),
            "version": str(plugin.get("pipVersion") or ""), "protocols": int(usage.get("protocols") or 0),
            "projects": int(usage.get("projects") or 0), "running": int(usage.get("live") or 0),
            "dependents": list(dependents), "reason": str(reason or "")[:500]}


def uninstallSummary(card: Dict[str, Any]) -> Dict[str, Any]:
    return {key: card[key] for key in ("action", "name", "protocols", "projects", "running", "dependents")}


def blocker(card: Dict[str, Any]) -> str:
    """Why it cannot be uninstalled now ("" when it can)."""
    if card["running"]:
        return "%d of its protocols are running or waiting to run" % card["running"]
    if card["dependents"]:
        return "these installed plugins need it: %s" % ", ".join(card["dependents"])
    return ""


def checkUninstall(pipName: Any, confirm: Any, plugins: List[Dict[str, Any]], usage: Dict[str, int],
                   dependents: List[str]) -> Dict[str, Any]:
    """Checked again when the user confirms: still installed, not devel, nothing running nor needing it, and its
    name written to confirm."""
    plugin = next((item for item in plugins if item.get("pipName") == str(pipName or "")), None)
    if plugin is None or not plugin.get("installed"):
        raise ProposalError("That plugin is not installed any more")
    card = uninstallCard(plugin, usage, dependents)
    reason = blocker(card)
    if reason:
        raise ProposalError("It cannot be uninstalled now: %s" % reason)
    if _plain(confirm) not in (_plain(card["name"]), _plain(card["pipName"])):
        raise ProposalError("Write the plugin's name (%s) to confirm" % card["name"])
    return card


def dependentsOf(pipName: str, distributions=None) -> List[str]:
    """The installed packages that require pipName."""
    import importlib.metadata as metadata

    from packaging.requirements import Requirement
    from packaging.utils import canonicalize_name

    wanted = canonicalize_name(pipName)
    found = set()
    for dist in distributions if distributions is not None else metadata.distributions():
        name = dist.metadata.get("Name") or ""
        if not name or canonicalize_name(name) == wanted:
            continue
        for line in dist.requires or []:
            try:
                requirement = Requirement(line)
                # Only what it always needs, not its optional extras
                if requirement.marker is not None and "extra" in str(requirement.marker):
                    continue
                if canonicalize_name(requirement.name) == wanted:
                    found.add(name)
                    break
            except Exception:
                continue
    return sorted(found)
