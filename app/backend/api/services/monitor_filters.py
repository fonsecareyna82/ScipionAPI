# ******************************************************************************
# *
# * Authors:     Yunior C. Fonseca Reyna
# *
# * Unidad de  Bioinformatica of Centro Nacional de Biotecnologia , CSIC
# *
# * This program is free software; you can redistribute it and/or modify
# * it under the terms of the GNU General Public License as published by
# * the Free Software Foundation; either version 3 of the License, or
# * (at your option) any later version.
# *
# * This program is distributed in the hope that it will be useful,
# * but WITHOUT ANY WARRANTY; without even the implied warranty of
# * MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# * GNU General Public License for more details.
# *
# ******************************************************************************
"""The monitor's thresholds applied by the filters of a running workflow.

The monitor only shows its thresholds; the filters of the workflow decide what goes on to the next step: the
CTF consensus (defocus, astigmatism, resolution) and the movie max shift filter (drift). To change what they
let through while they run, their folder gets ``extra/monitor_limits.json`` with the new limits; the filter
takes them on its next round, as its own parameters, for what it judges from then on, and writes
``extra/monitor_limits_applied.json`` (see xmipp3.protocols.monitor_limits). What it judged before keeps
its verdict, and what it rejects goes to its discarded output, where it can be looked at.

``monitor_limits.json`` also keeps the history of the changes: who asked for which limits, when, and what the
filter had before.
"""
import json
import logging
import math
import os
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from app.backend.api.services import streaming_monitor

logger = logging.getLogger(__name__)

LIMITS_FILE = "monitor_limits.json"
APPLIED_FILE = "monitor_limits_applied.json"
HISTORY_KEPT = 50
# Values a filter uses as "no limit" on one side
OPEN_LIMIT = 1000000.0

CTF_FILTER = "XmippProtCTFConsensus"
DRIFT_FILTER = "XmippProtMovieMaxShift"
# The thresholds each filter applies
FILTERS: Dict[str, Dict[str, Any]] = {
    CTF_FILTER: {"kind": "ctf", "name": "CTF consensus",
                 "thresholds": ("minDefocus", "maxDefocus", "maxAstigmatism", "maxResolution")},
    DRIFT_FILTER: {"kind": "drift", "name": "Movie max shift", "thresholds": ("maxFrameShift", "maxTotalDrift")},
}
# Xmipp's movie max shift rejection types
REJ_FRAME, REJ_MOVIE, REJ_AND, REJ_OR = 0, 1, 2, 3


def _flag(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("true", "1", "yes")


def _number(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _limit(value: Any) -> Optional[float]:
    """A filter's value as a monitor threshold: an open end is no limit."""
    number = _number(value)
    if number is None or number <= 0 or number >= OPEN_LIMIT:
        return None
    return number


def _rejType(params: Dict[str, Any]) -> int:
    """How the drift filter rejects; by either limit when it does not say (its default)."""
    number = _number(params.get("rejType"))
    return REJ_OR if number is None else int(number)


def _params(row: Dict[str, Any]) -> Dict[str, Any]:
    params = row.get("params")
    if isinstance(params, str):
        try:
            params = json.loads(params)
        except ValueError:
            params = None
    return params if isinstance(params, dict) else {}


def currentLimits(className: str, params: Dict[str, Any]) -> Dict[str, Optional[float]]:
    """What a filter judges with now, in the monitor's thresholds (None: it does not judge by it)."""
    if className == CTF_FILTER:
        useDefocus = _flag(params.get("useDefocus", True))
        return {
            "minDefocus": _limit(params.get("minDefocus")) if useDefocus else None,
            "maxDefocus": _limit(params.get("maxDefocus")) if useDefocus else None,
            "maxAstigmatism": _limit(params.get("astigmatism")) if _flag(params.get("useAstigmatism")) else None,
            "maxResolution": _limit(params.get("resolution")) if _flag(params.get("useResolution", True)) else None,
        }
    if className == DRIFT_FILTER:
        rejType = _rejType(params)
        return {
            "maxFrameShift": _limit(params.get("maxFrameShift")) if rejType != REJ_MOVIE else None,
            "maxTotalDrift": _limit(params.get("maxMovieShift")) if rejType != REJ_FRAME else None,
        }
    return {}


def otherCriteria(className: str, params: Dict[str, Any]) -> List[str]:
    """What else the filter rejects by, which the monitor's thresholds do not change."""
    others = []
    if className == CTF_FILTER:
        if _flag(params.get("useAstigmatismPercentage", True)):
            percentage = _number(params.get("astigmatismPer"))
            others.append("astigmatism above %g%% of the defocus" % round((percentage or 0.1) * 100, 2))
        if _flag(params.get("useCritXmipp")):
            others.append("the quality criteria of its own CTF estimation")
        if _flag(params.get("calculateConsensus")):
            others.append("the agreement with a second CTF estimation")
    if className == DRIFT_FILTER and _rejType(params) == REJ_AND:
        others.append("it rejects a movie only when it goes past both drift limits")
    return others


def _readJson(path: Path) -> Dict[str, Any]:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _writeJson(path: Path, data: Dict[str, Any]) -> None:
    """Written whole or not at all: the filter never reads half a file."""
    fd, tmpPath = tempfile.mkstemp(dir=str(path.parent), prefix="." + path.name, suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as handle:
            json.dump(data, handle, indent=2)
        os.replace(tmpPath, str(path))
    except BaseException:
        if os.path.exists(tmpPath):
            os.remove(tmpPath)
        raise


def _workingDir(projectPath: str, protocolId: Any, className: str) -> Optional[Path]:
    runs = Path(projectPath) / "Runs"
    try:
        number = int(str(protocolId))
    except (TypeError, ValueError):
        return None
    exact = runs / ("%06d_%s" % (number, className))
    return exact if exact.is_dir() else None


def _version(data: Dict[str, Any]) -> int:
    try:
        return int(data.get("version") or 0)
    except (TypeError, ValueError):
        return 0


def _describe(row: Dict[str, Any], projectPath: str) -> Dict[str, Any]:
    className = row.get("protocolClassName")
    params = _params(row)
    folder = _workingDir(projectPath, row.get("protocolId"), className)
    requested = _readJson(folder / "extra" / LIMITS_FILE) if folder else {}
    applied = _readJson(folder / "extra" / APPLIED_FILE) if folder else {}
    requestedVersion, appliedVersion = _version(requested), _version(applied)
    pending = requestedVersion > appliedVersion
    limits = currentLimits(className, params)
    if pending and isinstance(requested.get("limits"), dict):
        # Asked for and not taken yet: it will judge with these
        limits = {key: requested["limits"].get(key, value) for key, value in limits.items()}
    history = requested.get("history") if isinstance(requested.get("history"), list) else []
    return {
        "protocolId": str(row.get("protocolId")),
        # A protocol without a name of its own shows its kind, not its class
        "label": row.get("label") if row.get("label") not in (None, "", className) else FILTERS[className]["name"],
        "className": className,
        "kind": FILTERS[className]["kind"],
        "status": row.get("status") or "",
        "running": (row.get("status") or "") == "running" and folder is not None,
        # A filter says on its first round that it takes new limits while it runs; one started with older
        # code takes them only when it is continued
        "takesLimits": bool(folder) and (folder / "extra" / APPLIED_FILE).exists(),
        "thresholds": list(FILTERS[className]["thresholds"]),
        "limits": limits,
        "otherCriteria": otherCriteria(className, params),
        "pending": pending,
        "appliedAt": applied.get("appliedAt") if appliedVersion else None,
        "history": list(reversed(history))[:HISTORY_KEPT],
    }


def workflowFilters(mapper, projectId: int, projectPath: str) -> List[Dict[str, Any]]:
    """The filters of the workflow that can apply the monitor's thresholds, with what they judge by now."""
    rows = streaming_monitor._store(mapper).listProtocolsOfClasses(projectId, list(FILTERS))
    return [_describe(row, projectPath) for row in rows]


def _sameLimits(a: Dict[str, Optional[float]], b: Dict[str, Optional[float]]) -> bool:
    for key in set(a) | set(b):
        x, y = a.get(key), b.get(key)
        if (x is None) != (y is None) or (x is not None and abs(x - y) > 1e-9):
            return False
    return True


def applyToWorkflow(mapper, projectId: int, projectPath: str, requestedBy: str) -> List[Dict[str, Any]]:
    """Give each running filter the project's thresholds it applies. Each filter comes back with ``result``:
    ``sent`` (it takes them on its next round), ``unchanged`` (it already judges with them) or ``notRunning``
    (it does not judge anything new; its own form changes it)."""
    thresholds = streaming_monitor.thresholdsWith(streaming_monitor.storedThresholds(mapper, projectId))
    results = []
    for row in streaming_monitor._store(mapper).listProtocolsOfClasses(projectId, list(FILTERS)):
        className = row.get("protocolClassName")
        described = _describe(row, projectPath)
        if not described["running"]:
            results.append({**described, "result": "notRunning"})
            continue
        limits = {key: thresholds.get(key) for key in FILTERS[className]["thresholds"]}
        if _sameLimits(limits, described["limits"]):
            results.append({**described, "result": "unchanged"})
            continue
        folder = _workingDir(projectPath, row.get("protocolId"), className)
        path = folder / "extra" / LIMITS_FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        previous = _readJson(path)
        version = _version(previous) + 1
        now = datetime.now().isoformat(timespec="seconds")
        history = previous.get("history") if isinstance(previous.get("history"), list) else []
        history = (history + [{"version": version, "limits": limits, "before": described["limits"],
                               "requestedBy": requestedBy, "requestedAt": now}])[-HISTORY_KEPT:]
        _writeJson(path, {"version": version, "limits": limits, "requestedBy": requestedBy,
                          "requestedAt": now, "history": history})
        logger.info("Monitor limits v%s sent to protocol %s of project %s by %s: %s", version,
                    row.get("protocolId"), projectId, requestedBy, limits)
        results.append({**_describe(row, projectPath), "result": "sent"})
    return results
