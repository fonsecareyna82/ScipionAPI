"""Sharing a project from the chat ("share this project with Ana, only to look at it"): a card with the people or
groups found and the access level, applied by the user through the same sharing as the project's Share dialog.

Who the people are never goes to the model: it gives the names as the user wrote them, they are looked for here
among the users and groups, and the card (seen only by the user) shows who was found; when a name matches several,
the user picks on the card. The model only hears how many were found for each name.
"""
import re
import unicodedata
from typing import Any, Dict, List, Optional

from app.backend.api.services.assistant_actions import ProposalError

LEVELS = ("view", "work", "manage")
LEVEL_WORDS = {"view": "view", "look": "view", "read": "view", "readonly": "view", "read-only": "view",
               "ver": "view", "lectura": "view", "work": "work", "edit": "work", "trabajar": "work",
               "manage": "manage", "gestionar": "manage", "admin": "manage"}
MAX_NAMES = 6
MAX_MATCHES = 8


def _plain(text: Any) -> str:
    """Lower case without accents: "Ána" and "ana" are the same name."""
    text = unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode()
    return " ".join(text.lower().split())


def level(value: Any) -> str:
    word = _plain(value).replace(" ", "") or "work"
    found = LEVEL_WORDS.get(word)
    if found is None:
        raise ProposalError("The access must be one of: view (only look), work, manage")
    return found


def _startsWords(asked: str, name: Any) -> bool:
    """Every word asked starts a word of the name ("cryo fac" is "Cryo-EM facility", "yo" is not)."""
    words = re.split(r"[^a-z0-9]+", _plain(asked))
    parts = [part for part in re.split(r"[^a-z0-9]+", _plain(name)) if part]
    words = [word for word in words if word]
    return bool(words) and all(any(part.startswith(word) for part in parts) for word in words)


def _personText(user: Dict[str, Any]) -> str:
    return " ".join(str(user.get(key) or "") for key in ("firstName", "lastName")).strip()


def _personMatches(name: str, user: Dict[str, Any]) -> bool:
    asked = _plain(name)
    email = _plain(user.get("email"))
    if "@" in asked:
        return asked == email
    # Every word asked starts a word of the full name ("ana", "ana gar", "garcia"), or it is the email's start
    return _startsWords(asked, _personText(user)) or email.split("@")[0] == asked.replace(" ", ".")


def _person(user: Dict[str, Any]) -> Dict[str, Any]:
    return {"kind": "user", "id": int(user["id"]), "name": _personText(user) or str(user.get("email") or ""),
            "email": str(user.get("email") or ""), "institution": str(user.get("institution") or "")}


def find(names: Any, users: List[Dict[str, Any]], groups: List[Dict[str, Any]],
         currentUserId: int) -> List[Dict[str, Any]]:
    """[{asked, matches: [{kind, id, name, ...}]}] for each name the user said (a person or a group)."""
    if isinstance(names, str):
        names = [names]
    if not isinstance(names, list) or not [name for name in names if str(name or "").strip()]:
        raise ProposalError("Say who to share it with: a person's name or email, or a group")
    if len(names) > MAX_NAMES:
        raise ProposalError("At most %d names at once" % MAX_NAMES)
    found = []
    for name in names:
        asked = " ".join(str(name or "").split())
        if not asked:
            continue
        matches = [_person(user) for user in users
                   if int(user["id"]) != int(currentUserId) and _personMatches(asked, user)]
        matches += [{"kind": "group", "id": int(group["id"]), "name": str(group["name"])} for group in groups
                    if _startsWords(asked, group.get("name"))]
        found.append({"asked": asked, "matches": matches[:MAX_MATCHES]})
    return found


def card(projectId: int, projectName: str, found: List[Dict[str, Any]], access: str,
         reason: str = "") -> Dict[str, Any]:
    if not any(item["matches"] for item in found):
        raise ProposalError("No user or group matches %s" % ", ".join(item["asked"] for item in found))
    return {"kind": "action", "action": "share", "projectId": int(projectId), "protocolId": "",
            "label": projectName, "project": projectName, "level": access, "found": found,
            "reason": str(reason or "")[:500]}


def chosen(userIds: Any, groupIds: Any, users: List[Dict[str, Any]], groups: List[Dict[str, Any]],
           currentUserId: int) -> Dict[str, List[int]]:
    """The people and groups the user picked, checked to exist."""
    known = {int(user["id"]) for user in users}
    knownGroups = {int(group["id"]) for group in groups}
    try:
        people = sorted({int(item) for item in userIds or []})
        teams = sorted({int(item) for item in groupIds or []})
    except (TypeError, ValueError):
        raise ProposalError("Who to share it with must be users' and groups' numbers")
    if int(currentUserId) in people:
        raise ProposalError("You cannot share a project with yourself")
    if not people and not teams:
        raise ProposalError("Choose who to share it with")
    missing = [str(item) for item in people if item not in known] + \
        ["group %s" % item for item in teams if item not in knownGroups]
    if missing:
        raise ProposalError("Not found any more: %s" % ", ".join(missing))
    return {"userIds": people, "groupIds": teams}


def accessText(access: Optional[str]) -> str:
    return {"view": "only look at it", "work": "work in it", "manage": "manage it"}.get(access or "", access or "")
