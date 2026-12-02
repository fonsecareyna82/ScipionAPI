"""The help of every installed protocol, for the help chat: its label, its description and its parameters (label,
help and section), as each protocol's form gives them.

It is read once in a separate process (importing every plugin there, as the protocols tree does: ~2 s for ~400
protocols) and kept until the plugins change (their revision).
"""
import logging
import threading
from typing import Any, Dict, List, Optional

from app.backend.api.services.json_subprocess_runner import JsonSubprocessRunner
from app.backend.api.services.plugins_revision import getPluginsRevision

logger = logging.getLogger(__name__)

_lock = threading.Lock()
_cache: Dict[str, Any] = {"revision": None, "protocols": None}

_READ_HELP_CODE = """
import contextlib
import sys

with contextlib.redirect_stdout(sys.stderr):
    from pyworkflow import Config
    from pyworkflow.protocol.params import (BooleanParam, ElementGroup, EnumParam, FloatParam, IntParam,
                                            MultiPointerParam, PointerParam, RelationParam)

    Config.setDomain("pwem")
    _protocols = Config.getDomain().getProtocols()


def _text(value):
    try:
        value = value.get() if hasattr(value, "get") else value
    except Exception:
        return ""
    return str(value or "").strip()


def _typedDefault(param):
    try:
        value = param.default.get() if getattr(param, "default", None) is not None else None
    except Exception:
        value = None
    try:
        if isinstance(param, BooleanParam):
            return str(value).strip().lower() in ("true", "1", "yes")
        if isinstance(param, (EnumParam, IntParam)):
            return int(float(value)) if value not in (None, "") else 0
        if isinstance(param, FloatParam):
            return float(value) if value not in (None, "") else 0.0
    except (TypeError, ValueError):
        return None
    return "" if value is None else str(value)


def _params(definition):
    found = []

    def walk(group, section, groupLabel):
        for name, param in group.iterParams():
            if param is None:
                continue
            if isinstance(param, ElementGroup):
                walk(param, section, _text(param.label) or groupLabel)
                continue
            label = _text(param.label)
            # Hidden params (the ones conditions use) have no label
            if not label:
                continue
            # Inputs (pointers to other protocols' outputs) are told apart: the assistant never changes them
            entry = {"name": name, "label": label, "help": _text(param.help),
                     "section": section, "group": groupLabel or "",
                     "pointer": isinstance(param, (PointerParam, MultiPointerParam, RelationParam))}
            if entry["pointer"]:
                # What it takes (e.g. "SetOfParticles", or several separated by commas), to link an output to it
                entry["pointerClass"] = _text(getattr(param, "pointerClass", None))
                entry["multiple"] = isinstance(param, MultiPointerParam)
            else:
                # Its value in a new protocol, typed as the param is: the type a value asked for must have
                entry["default"] = _typedDefault(param)
            # A list of options keeps the position of the one chosen: their texts say what it is
            choices = getattr(param, "choices", None)
            if choices:
                entry["choices"] = [str(choice) for choice in choices]
            found.append(entry)

    for section in definition.iterSections():
        walk(section, _text(section.label), "")
    return found


_scipionPayload = []
for _className, _cls in sorted(_protocols.items()):
    try:
        if _cls.isDisabled() or _cls.isBase():
            continue
    except Exception:
        pass
    try:
        _label = _cls.__dict__.get("_label") or _className
        _doc = _cls.getDoc() or ""
        try:
            with contextlib.redirect_stdout(sys.stderr):
                _definition = _cls()._definition
            _found = _params(_definition)
        except Exception:
            _found = []
        _scipionPayload.append({"className": _className, "label": str(_label), "doc": str(_doc).strip(),
                                "params": _found, "package": str(_cls.__module__ or "").split(".")[0]})
    except Exception:
        continue
"""


def _read() -> List[Dict[str, Any]]:
    payload = JsonSubprocessRunner().run(code=_READ_HELP_CODE, operationName="Read protocols help")
    return payload if isinstance(payload, list) else []


def protocolsHelp(read=_read) -> List[Dict[str, Any]]:
    """[{className, label, doc, params: [{name, label, help, section, group, pointer, choices?, pointerClass?,
    multiple?, default?}], package}] of the installed protocols (package: the module the plugin's code is in)."""
    revision = int(getPluginsRevision() or 0)
    with _lock:
        if _cache["protocols"] is not None and _cache["revision"] == revision:
            return _cache["protocols"]
        protocols = read()
        _cache["protocols"], _cache["revision"] = protocols, revision
        return protocols


def protocolHelp(className: Optional[str], read=_read) -> Optional[Dict[str, Any]]:
    for protocol in protocolsHelp(read):
        if protocol["className"] == className:
            return protocol
    return None
