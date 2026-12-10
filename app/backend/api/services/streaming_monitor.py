"""A live monitor of one streaming project: its processing chain, how fast each stage goes, and the quality
of what comes out.

The chain follows the outputs a CTF estimation was fed from: the micrographs it read, the movies they were
aligned from, and downstream the coordinates and particles picked or extracted from those micrographs.
With several CTF outputs the most recently updated one is followed unless the caller asks for another.

Counts come from the counters every Set keeps in its properties, so they cost nothing; the rates count the
items of each Set created in the last minutes. The quality series are read incrementally: the caller passes
the last item it has and gets the next ones, so a long session is never read again. A Set that was rebuilt
(another setId, or rows all written again) starts the series again.

The time of an item is when it was written to its Set, that is, when it was processed: Scipion keeps no
acquisition time for movies or micrographs.

Thresholds turn values into alerts per item; the caller decides how to show them. Each project keeps its
own in ``project_monitor_settings``; a project without them, or a database not migrated yet, uses the
defaults.
"""
from __future__ import annotations

import json
import logging
import math
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence

from app.backend.api.services import stream_branches, stream_flow
from app.backend.mapper.streaming_monitor_mapper import StreamingMonitorPostgresqlMapper

logger = logging.getLogger(__name__)


def _store(mapper) -> StreamingMonitorPostgresqlMapper:
    """The monitor's queries, over the database of the request's mapper."""
    return StreamingMonitorPostgresqlMapper(mapper.db)


STREAM_OPEN = 1
SERIES_BATCH = 2000
RATE_WINDOW_MINUTES = 10
# A rate that moves more than this from the previous window gets a trend arrow, as in the facilities report.
RATE_TREND_THRESHOLD = 0.1

# Defaults of the scipion-em-facilities monitors (CTF, Summary) and of Xmipp's movie max shift filter.
DEFAULT_THRESHOLDS: Dict[str, Optional[float]] = {
    "minDefocus": 1000.0,     # A
    "maxDefocus": 40000.0,    # A
    "maxAstigmatism": 1000.0,  # A, |defocusU - defocusV|
    "maxResolution": None,    # A, the CTF fit resolution; no default alert
    "maxFrameShift": 10.0,    # A, between two consecutive frames
    "maxTotalDrift": 45.0,    # A, the whole path of the movie
    "minParticles": None,     # coordinates picked on a micrograph; depends on the sample, no default alert
    "maxDoseDifference": 5.0,  # %, the dose of a movie against the median of the session (as Xmipp's dose analysis)
    # Tomography, per tilt series (see tomo_monitor)
    "minTilts": 30.0,         # enabled tilt images, as the exclude views filter of tomo
    "minAngleSpan": 50.0,     # degrees: the series should reach at least -50 and +50
    "maxFailedCtfTilts": None,  # tilts whose CTF estimation failed; no default alert
    "maxResidual": None,      # px, mean residual of the fiducial alignment (IMOD); no default alert
    # The flow of the stream (see stream_flow): minutes with no new movies while the import still waits for
    # them, and minutes a stage with items waiting gives nothing
    "maxMoviePauseMinutes": 10.0,
    "maxStageStallMinutes": 15.0,
    # Tomography: minutes with no new tilt while the import waits (between two tilt series there are only a
    # few), and minutes a stage with complete tilt series waiting gives nothing (a tilt series takes long)
    "maxTiltPauseMinutes": 10.0,
    "maxTiltSeriesStallMinutes": 30.0,
}

# alignedMicrographs: what the aligner wrote, when the micrographs the CTF reads come from a later protocol
STAGES = ("movies", "alignedMicrographs", "micrographs", "ctf", "coordinates", "particles", "classes2d")
MICROGRAPH_STAGES = ("alignedMicrographs", "micrographs", "ctf")


# Items of each Set created in the last window and in the one before. Only the newest items of each Set are
# looked at (through its (setId, scipionItemId) index), so a poll costs the same at the start of a session
# and after a million particles.
RATE_SAMPLE = 5000


def _stageOf(setClassName: str, itemClassName: str) -> Optional[str]:
    text = ("%s %s" % (setClassName or "", itemClassName or "")).replace("_", "").lower()
    if "tomo" in text or "tiltseries" in text or "coordinates3d" in text:
        return None  # The monitor follows single particle streams
    if "setofmovies" in text:
        return "movies"
    if "setofmicrographs" in text:
        return "micrographs"
    if "setofctf" in text:
        return "ctf"
    if "setofcoordinates" in text:
        return "coordinates"
    if "setofparticles" in text:
        return "particles"
    if "setofclasses2d" in text:
        return "classes2d"
    return None


def _aware(value):
    if value is not None and hasattr(value, "tzinfo") and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def _iso(value) -> Optional[str]:
    if value is None:
        return None
    if hasattr(value, "isoformat"):
        if getattr(value, "tzinfo", None) is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.isoformat()
    return str(value)


def _properties(row: Dict[str, Any]) -> Dict[str, Any]:
    properties = row.get("properties") or {}
    if isinstance(properties, str):
        try:
            properties = json.loads(properties)
        except ValueError:
            properties = {}
    return properties if isinstance(properties, dict) else {}


def _toInt(value) -> Optional[int]:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _outputs(mapper, projectId: int) -> List[Dict[str, Any]]:
    outputs = []
    for row in _store(mapper).listOutputSets(projectId):
        stage = _stageOf(row.get("setClassName"), row.get("itemClassName"))
        if stage is None:
            continue
        properties = _properties(row)
        streamState = _toInt(properties.get("streamState", properties.get("_streamState")))
        outputs.append({
            "stage": stage,
            "setId": int(row["setId"]),
            "protocolId": str(row["protocolId"]),
            "protocolClassName": str(row.get("protocolClassName") or ""),
            "label": str(row.get("label") or ""),
            "status": str(row.get("status") or ""),
            "outputName": str(row.get("outputName") or ""),
            "setClassName": str(row.get("setClassName") or ""),
            "items": _toInt(properties.get("itemsCount")) or 0,
            "maxItemId": _toInt(properties.get("maxItemId")),
            "streaming": streamState == STREAM_OPEN,
            "_updatedAt": row.get("updatedAt"),
            # Only coordinates have one: the side of the box drawn around each particle
            "_boxSize": _toInt(properties.get("_boxSize", properties.get("boxSize"))),
        })
    return outputs


def _inputsOf(mapper, projectId: int, outputs: Sequence[Dict[str, Any]] = ()) -> Dict[str, List[tuple]]:
    """protocolId -> the (protocolId, outputName) it reads.

    A protocol the graph says depends on another, with no input ref to it, reads every output of that one:
    without it the stream would stop there (refs are missing, for instance, for runs older than them)."""
    inputs: Dict[str, List[tuple]] = {}
    for row in _store(mapper).listInputRefs(projectId):
        inputs.setdefault(str(row["protocolId"]), []).append(
            (str(row["parentProtocolId"]), str(row.get("parentOutputName") or "")))
    if outputs:
        outputNames: Dict[str, List[str]] = {}
        for output in outputs:
            outputNames.setdefault(output["protocolId"], []).append(output["outputName"])
        try:
            edges = _store(mapper).listDependencies(projectId)
        except Exception:
            logger.warning("The protocol dependencies of project %s could not be read", projectId, exc_info=True)
            edges = []
        for row in edges:
            child, parent = str(row["protocolId"]), str(row["parentProtocolId"])
            refs = inputs.setdefault(child, [])
            if not any(ref[0] == parent for ref in refs):
                # A parent with no output the monitor shows still links the graph: what comes after it is
                # still made from what came before it
                refs.extend((parent, name) for name in outputNames.get(parent, [""]))
    return inputs


def _newest(outputs: Iterable[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """The output made last (Set ids grow as Sets are made). Not the one written last: in streaming, two
    protocols running side by side (two CTF estimations, two pickers) take turns at being written last, and
    the monitor would jump from one to the other at every poll."""
    candidates = list(outputs)
    if not candidates:
        return None
    return max(candidates, key=lambda output: output["setId"])


def _downstream(outputs: List[Dict[str, Any]], inputs: Dict[str, List[tuple]], sources: List[Dict[str, Any]],
                target: str, through: Optional[Sequence[str]] = None) -> List[tuple]:
    """Every ``target`` output made from these sources, with how many protocols away it is.

    Without ``through``, through any protocols in between, whatever they write: a filter, a consensus, a
    subset, or a protocol whose outputs the monitor does not show. With it, only through outputs of those
    stages (the tomography monitor's chain)."""
    if through is None:
        return _madeFromSources(outputs, inputs, sources, target)
    reached = {(output["protocolId"], output["outputName"]) for output in sources}
    level = list(reached)
    found: List[tuple] = []
    steps = 0
    while level:
        steps += 1
        readersOf = [candidate for candidate in outputs
                     if any(ref in level for ref in inputs.get(candidate["protocolId"], []))]
        found += [(candidate, steps) for candidate in readersOf if candidate["stage"] == target]
        level = [(candidate["protocolId"], candidate["outputName"]) for candidate in readersOf
                 if candidate["stage"] in through
                 and (candidate["protocolId"], candidate["outputName"]) not in reached]
        reached.update(level)
    return found


def _madeFromSources(outputs: List[Dict[str, Any]], inputs: Dict[str, List[tuple]],
                     sources: List[Dict[str, Any]], target: str) -> List[tuple]:
    """Every ``target`` output of the protocols that read one of the sources, or anything a protocol made
    from them wrote, with how many protocols away it is."""
    sourceKeys = {(output["protocolId"], output["outputName"]) for output in sources if output is not None}
    byProtocol: Dict[str, List[Dict[str, Any]]] = {}
    for output in outputs:
        byProtocol.setdefault(output["protocolId"], []).append(output)
    level = {child for child, refs in inputs.items() if any(tuple(ref) in sourceKeys for ref in refs)}
    reached: set = set()
    found: List[tuple] = []
    steps = 0
    while level:
        steps += 1
        reached |= level
        found += [(output, steps) for protocolId in sorted(level) for output in byProtocol.get(protocolId, [])
                  if output["stage"] == target]
        level = {child for child, refs in inputs.items()
                 if child not in reached and any(ref[0] in level for ref in refs)}
    return found


def _madeOf(outputs: List[Dict[str, Any]], inputs: Dict[str, List[tuple]], output: Dict[str, Any],
            stage: str) -> tuple:
    """The ``stage`` output ``output`` was made from: the nearest one up the graph, through any protocols in
    between, whatever they write (a consensus, a filter, a protocol whose outputs the monitor does not show),
    the newest when several are as near; and the protocol that read it. (None, None) when there is none."""
    byKey = {(candidate["protocolId"], candidate["outputName"]): candidate for candidate in outputs}
    seen = {output["protocolId"]}
    current = [output["protocolId"]]
    while current:
        found = [(byKey[tuple(ref)], reader) for reader in current for ref in inputs.get(reader, [])
                 if tuple(ref) in byKey and byKey[tuple(ref)]["stage"] == stage]
        if found:
            newest = _newest(item for item, _ in found)
            return newest, next(reader for item, reader in found if item is newest)
        parents = []
        for reader in current:
            for parentProtocolId, _name in inputs.get(reader, []):
                if parentProtocolId not in seen:
                    seen.add(parentProtocolId)
                    parents.append(parentProtocolId)
        current = parents
    return None, None


def _nearest(found: List[tuple]) -> Optional[Dict[str, Any]]:
    if not found:
        return None
    nearest = min(steps for _, steps in found)
    return _newest(output for output, steps in found if steps == nearest)


def _readInput(outputs: List[Dict[str, Any]], inputs: Dict[str, List[tuple]], output: Dict[str, Any],
               stage: str) -> Optional[Dict[str, Any]]:
    """The ``stage`` output the protocol of ``output`` reads."""
    byKey = {(candidate["protocolId"], candidate["outputName"]): candidate for candidate in outputs}
    read = [byKey[ref] for ref in inputs.get(output["protocolId"], []) if ref in byKey and byKey[ref]["stage"] == stage]
    return _newest(read)


def _pickings(outputs: List[Dict[str, Any]], inputs: Dict[str, List[tuple]],
              sources: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Every picking of the project, with what follows it: its extraction (the nearest particles made from its
    coordinates) and the 2D classes made from those particles, through whatever protocols lie in between.
    ``steps`` is how far it is from the followed CTF and micrographs; None when it is made from another
    branch."""
    fromStream: Dict[int, int] = {}
    for coordinates, steps in _downstream(outputs, inputs, sources, "coordinates"):
        fromStream[coordinates["setId"]] = min(steps, fromStream.get(coordinates["setId"], steps))
    pickings = []
    for coordinates in (output for output in outputs if output["stage"] == "coordinates"):
        madeParticles = _downstream(outputs, inputs, [coordinates], "particles")
        particles = _nearest(madeParticles)
        classified = _downstream(outputs, inputs, [particles], "classes2d") \
            if particles is not None else []
        pickings.append({"coordinates": coordinates, "steps": fromStream.get(coordinates["setId"]),
                         "particles": particles, "classes2d": _nearest(classified),
                         # Every particles made from it (its extraction, a screening, a subset) by how near
                         "allParticles": _byNearness(madeParticles),
                         "allClasses": {output["setId"]
                                        for output, _ in _downstream(outputs, inputs, [coordinates], "classes2d")}})
    return pickings


def _byNearness(found: List[tuple]) -> List[Dict[str, Any]]:
    """Each output found once, the nearest first, then the one made last."""
    nearest: Dict[int, tuple] = {}
    for output, steps in found:
        if output["setId"] not in nearest or steps < nearest[output["setId"]][1]:
            nearest[output["setId"]] = (output, steps)
    return [output for output, _ in sorted(nearest.values(), key=lambda item: (item[1], -item[0]["setId"]))]


def _followedPicking(pickings: List[Dict[str, Any]], coordinatesSetId: Optional[int],
                     classesSetId: Optional[int] = None) -> Optional[Dict[str, Any]]:
    """The picking asked for; else the one that leads to the 2D classes asked for; else the one that goes
    furthest (to 2D classes, then to particles), then the nearest, then the one made last."""
    asked = next((picking for picking in pickings if picking["coordinates"]["setId"] == coordinatesSetId), None)
    if asked is not None or not pickings:
        return asked

    def rank(picking):
        steps = picking["steps"]
        # Then the one made last, not the one written last (see _newest)
        return (classesSetId is not None and classesSetId in picking["allClasses"],
                picking["classes2d"] is not None, picking["particles"] is not None, steps is not None,
                -(steps or 0), picking["coordinates"]["setId"])

    return max(pickings, key=rank)


_DISCARDED_WORDS = ("discard", "reject", "fail", "bad", "outlier", "junk", "invalid")


def _isDiscarded(output: Dict[str, Any]) -> bool:
    """An output that holds what a protocol left out (a filter's discarded micrographs)."""
    name = str(output.get("outputName") or "").lower()
    return any(word in name for word in _DISCARDED_WORDS)


def _chain(outputs: List[Dict[str, Any]], inputs: Dict[str, List[tuple]],
           ctfSetId: Optional[int], coordinatesSetId: Optional[int] = None,
           classesSetId: Optional[int] = None, particlesSetId: Optional[int] = None,
           micrographsSetId: Optional[int] = None) -> Dict[str, Dict[str, Any]]:
    """The output of each stage of the followed stream. ``pickings`` lists the pickings it could follow;
    ``ctfChoices`` the CTFs it could follow (those made from the micrographs asked for, when asked)."""
    byKey = {(output["protocolId"], output["outputName"]): output for output in outputs}

    def read(protocolId: str, stage: str) -> List[Dict[str, Any]]:
        found = [byKey.get(ref) for ref in inputs.get(protocolId, [])]
        return [output for output in found if output is not None and output["stage"] == stage]

    def source(output: Dict[str, Any], stage: str) -> tuple:
        """The ``stage`` output this one was made from, through whatever protocols lie in between (a CTF
        consensus reads CTFs, a preprocessing reads micrographs), and the protocol that read it."""
        return _madeOf(outputs, inputs, output, stage)

    chain: Dict[str, Dict[str, Any]] = {}
    ctfs = [output for output in outputs if output["stage"] == "ctf"]
    # The micrographs asked for (the aligner's, or what a filter kept): only the CTFs made from them, or from
    # their siblings of the same kind (the CTF reads the micrographs without dose weighting, the user may
    # have chosen the dose-weighted ones)
    askedMicrographs = next((output for output in outputs if output["stage"] == "micrographs"
                             and output["setId"] == micrographsSetId), None)
    if askedMicrographs is not None:
        siblings = [output for output in outputs if output["stage"] == "micrographs"
                    and output["protocolId"] == askedMicrographs["protocolId"]
                    and _isDiscarded(output) == _isDiscarded(askedMicrographs)]
        madeFrom = {output["setId"] for output, _ in _downstream(outputs, inputs, siblings, "ctf")}
        ctfs = [output for output in ctfs if output["setId"] in madeFrom]
    chain["ctfChoices"] = ctfs
    # By default the estimation, which sees every micrograph; a consensus or a sampler only keeps some
    estimations = [output for output in ctfs if read(output["protocolId"], "micrographs")]
    ctf = next((output for output in ctfs if output["setId"] == ctfSetId), None) or _newest(estimations) \
        or _newest(ctfs)
    # The user chose where to look (the micrographs, or the CTF): below it, only what was made from it
    chosen = askedMicrographs is not None or (ctf is not None and ctf["setId"] == ctfSetId)
    if ctf is not None:
        chain["ctf"] = ctf
        micrographs, _ = source(ctf, "micrographs")
        if askedMicrographs is not None:
            micrographs = askedMicrographs
    elif askedMicrographs is not None:
        micrographs = askedMicrographs
    else:
        # No CTF yet: the micrographs of the aligner, the protocol that makes them from movies not aligned yet
        # (a max shift filter reads aligned movies; a categorization or a tilt analysis, with its discarded
        # micrographs, reads micrographs). The newest of any protocol would jump to each one that appears.
        produced = [output for output in outputs if output["stage"] == "micrographs"]
        alignerOf = {output["protocolId"] for output in produced}
        aligned = [output for output in produced
                   if any(movies["protocolId"] not in alignerOf for movies in read(output["protocolId"], "movies"))]
        micrographs = _newest(aligned) or _newest(produced)
    if micrographs is not None:
        chain["micrographs"] = micrographs
        movies, aligner = source(micrographs, "movies")
        if movies is not None:
            chain["movies"] = movies
        # The alignment shifts are on the movies the aligning protocol writes, not on the ones it read
        aligned = _newest(output for output in outputs if output["stage"] == "movies"
                          and output["protocolId"] == aligner)
        if aligned is not None:
            chain["alignedMovies"] = aligned
        alignedMicrographs = _newest(output for output in outputs if output["stage"] == "micrographs"
                                     and output["protocolId"] == aligner)
        if alignedMicrographs is not None and alignedMicrographs["setId"] != micrographs["setId"]:
            chain["alignedMicrographs"] = alignedMicrographs
        # The branch starts at the followed micrographs, their siblings from the same protocol (a CTF read the
        # micrographs without dose weighting, the picking the dose-weighted ones) and the CTF
        siblings = [output for output in outputs if output["stage"] == "micrographs"
                    and output["protocolId"] == micrographs["protocolId"]]
        sources = list({output["setId"]: output for output in [micrographs, *siblings, chain.get("ctf")]
                        if output is not None}.values())
        allPickings = _pickings(outputs, inputs, sources)
        # Only the pickings made from that branch: one asked for from another branch (chosen before the CTF
        # changed) is chosen again within this one. With none there, any of the acquisition, not an empty monitor.
        # When the user chose the micrographs or the CTF, only what was made from them, even if nothing is
        # there yet
        branchPickings = [picking for picking in allPickings if picking["steps"] is not None]
        pickings = branchPickings if chosen else (branchPickings or allPickings)
        chain["pickings"] = pickings
        picking = _followedPicking(pickings, coordinatesSetId, classesSetId)
        if picking is not None:
            coordinates = picking["coordinates"]
            chain["coordinates"] = coordinates
            # The backlogs are counted on what each protocol reads: the micrographs a consensus kept, the
            # particles a screening kept
            pickedFrom, _ = _madeOf(outputs, inputs, coordinates, "micrographs")
            if pickedFrom is not None:
                chain["pickedFrom"] = pickedFrom
            # The particles made from it: the one asked for; else the nearest that leads to the 2D classes asked
            # for; else its extraction
            choices = picking["allParticles"]
            chain["particlesChoices"] = choices
            asked = next((output for output in choices if output["setId"] == particlesSetId), None)
            leading = None
            askedClasses = next((output for output in outputs if output["stage"] == "classes2d"
                                 and output["setId"] == classesSetId), None)
            if asked is None and askedClasses is not None:
                # The particles those classes were made of, when they are this picking's
                madeOf, _ = _madeOf(outputs, inputs, askedClasses, "particles")
                leading = next((output for output in choices
                                if madeOf is not None and output["setId"] == madeOf["setId"]), None)
            particles = asked or leading or picking["particles"]
            if particles is not None:
                chain["particles"] = particles
        # The 2D classes made from the followed particles; when they have none, those no picking leads to
        # (particles imported, or from where the graph does not tell), never those of another branch
        allClasses = [output for output in outputs if output["stage"] == "classes2d"]
        ledTo = set().union(*(item["allClasses"] for item in allPickings)) if allPickings else set()
        classified = _downstream(outputs, inputs, [chain["particles"]], "classes2d") if "particles" in chain else []
        choices = _byNearness(classified) or ([] if chosen else
                                              [output for output in allClasses if output["setId"] not in ledTo])
        chain["classesChoices"] = choices
        asked = next((output for output in choices if output["setId"] == classesSetId), None)
        classes = asked or _nearest(classified) or _newest(choices)
        if classes is not None:
            chain["classes2d"] = classes
        if "classes2d" in chain:
            classifiedFrom, _ = _madeOf(outputs, inputs, chain["classes2d"], "particles")
            if classifiedFrom is not None:
                chain["classifiedFrom"] = classifiedFrom
    else:
        # Nothing aligned yet: the movies as they arrive, from an import rather than from an alignment
        movies = [output for output in outputs if output["stage"] == "movies"]
        imported = [output for output in movies if not read(output["protocolId"], "movies")]
        newest = _newest(imported) or _newest(movies)
        if newest is not None:
            chain["movies"] = newest
    return chain


def _rates(mapper, setIds: Sequence[int], now: datetime) -> Dict[int, Dict[str, Any]]:
    if not setIds:
        return {}
    window = timedelta(minutes=RATE_WINDOW_MINUTES)
    rows = _store(mapper).countRecentItems(setIds, now - window, now - 2 * window, now - window, RATE_SAMPLE)
    rates = {}
    for row in rows:
        last = int(row.get("lastWindow") or 0)
        previous = int(row.get("previousWindow") or 0)
        oldest = _aware(row.get("oldest"))
        # When the stage last gave something: whether it stopped (see stream_flow)
        lastItemAt = _iso(row.get("newest"))
        if int(row.get("sampled") or 0) >= RATE_SAMPLE and oldest is not None and oldest > now - 2 * window:
            # So many items came that the sample does not reach back two windows: the rate is the sample's
            # own, and there is nothing to compare it with.
            minutes = max((now - oldest).total_seconds() / 60.0, 1.0 / 60)
            rates[int(row["setId"])] = {"perMinute": RATE_SAMPLE / minutes, "trend": "steady", "lastItemAt": lastItemAt}
            continue
        trend = "steady"
        if previous == 0 and last > 0:
            trend = "up"
        elif previous > 0:
            change = (last - previous) / float(previous)
            trend = "up" if change > RATE_TREND_THRESHOLD else "down" if change < -RATE_TREND_THRESHOLD else "steady"
        rates[int(row["setId"])] = {"perMinute": last / float(RATE_WINDOW_MINUTES), "trend": trend,
                                    "lastItemAt": lastItemAt}
    return rates


def withEta(entry: Dict[str, Any]) -> Dict[str, Any]:
    """How long the backlog of a stage takes to clear at its rate of the last minutes (``etaMinutes``), or
    that it does not move (``stalled``). Coordinates and particles count their backlog in micrographs and
    their rate in items: the rate goes to micrographs with their items per micrograph."""
    behind, rate = entry.get("behind"), entry.get("perMinute")
    if not behind or rate is None:
        return entry
    if entry.get("micrographs") is not None:
        items, micrographs = entry.get("items") or 0, entry["micrographs"]
        rate = rate * micrographs / items if items and micrographs else None
    if rate is None:
        return entry
    if rate > 0:
        entry["etaMinutes"] = behind / rate
    else:
        entry["stalled"] = True
    return entry


def _stages(chain: Dict[str, Dict[str, Any]], rates: Dict[int, Dict[str, Any]],
            micCounts: Dict[str, Dict[str, Any]], classes: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """The stages and their backlog: what the stage before produced that this one has not yet. Coordinates
    and particles come many per micrograph, so theirs is in micrographs: the ones not picked yet (a
    micrograph where nothing was picked counts as waiting), and the picked ones not extracted yet."""
    stages = []
    previous = None
    previousMicrographs = None
    for stage in STAGES:
        output = chain.get(stage)
        if output is None:
            continue
        entry = {key: value for key, value in output.items() if not key.startswith("_")}
        # The stage of the stream, which for the aligned micrographs is not the kind of their Set
        entry["stage"] = stage
        entry.update(rates.get(output["setId"], {"perMinute": 0.0, "trend": "steady"}))
        counted = micCounts.get(stage)
        entry["behind"] = None
        if stage == "classes2d":
            # Classes are made in rounds: their rows are classes, and the particles waiting for the next round
            # are what was extracted and not classified (particles left out of every class stay waiting).
            entry.update({"perMinute": None, "trend": None})
            classified = (classes or {}).get("particles")
            entry["particles"] = classified
            source = chain.get("classifiedFrom") or (previous if previous is not None
                                                     and previous["stage"] == "particles" else None)
            if source is not None and source is not previous:
                entry["classifiedFrom"] = {"protocolId": source["protocolId"], "label": source["label"],
                                           "outputName": source["outputName"], "items": source["items"]}
            if classified is not None and source is not None:
                entry["behind"] = max(0, source["items"] - classified)
        elif stage in MICROGRAPH_STAGES and previous is not None:
            entry["behind"] = max(0, previous["items"] - output["items"])
        elif counted is not None:
            entry["micrographs"] = len(counted["counts"])
            entry["counting"] = not counted["complete"]
            # Picking waits on the micrographs it reads (those a consensus kept, if it reads them)
            source = chain.get("pickedFrom") if stage == "coordinates" else None
            if source is not None:
                entry["pickedFrom"] = {"protocolId": source["protocolId"], "label": source["label"],
                                       "outputName": source["outputName"], "items": source["items"]}
            waitingOn = source["items"] if source is not None else previousMicrographs
            if waitingOn is not None and counted["complete"]:
                entry["behind"] = max(0, waitingOn - len(counted["counts"]))
        stages.append(withEta(entry))
        previous = output
        if stage in MICROGRAPH_STAGES:
            previousMicrographs = output["items"]
        elif counted is not None:
            previousMicrographs = len(counted["counts"]) if counted["complete"] else None
    return stages


def _classes(mapper, chain: Dict[str, Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """The 2D classes of the stream, biggest first, and the particles classified so far. ``version`` changes
    when the classes do: their averages are rewritten in place every round, so it keys their images."""
    output = chain.get("classes2d")
    if output is None:
        return None
    rows = _store(mapper).listClasses(output["setId"])
    classes = sorted(({"id": int(row["classId"]), "particles": int(row.get("particles") or 0),
                       "enabled": row.get("enabled") is not False} for row in rows),
                     key=lambda item: (-item["particles"], item["id"]))
    return {
        "setId": output["setId"],
        "protocolId": output["protocolId"],
        "outputName": output["outputName"],
        "version": _iso(output["_updatedAt"]),
        "particles": sum(item["particles"] for item in classes),
        "classes": classes,
    }


# -- quality series -------------------------------------------------------------

def _ctfRowBuilder():
    from app.backend.viewers.postgresql_ctf_reader import PostgresqlCtfReader
    return PostgresqlCtfReader(None, 0, 0, "")


def _floatList(value) -> Optional[List[float]]:
    if value is None:
        return None
    if isinstance(value, (list, tuple)):
        items = value
    else:
        items = [part for part in str(value).replace("[", "").replace("]", "").split(",") if part.strip()]
    try:
        return [float(item) for item in items]
    except (TypeError, ValueError):
        return None


def driftFromShifts(xshifts, yshifts, samplingRate) -> Optional[Dict[str, float]]:
    """The whole path of a movie and its largest step between two frames, in A.

    As Xmipp's movie max shift filter: the frame-to-frame distances of the alignment shifts (in pixels) times
    the pixel size. Shifts that are all zero (aligned movies that were saved) say nothing.
    """
    xs, ys = _floatList(xshifts), _floatList(yshifts)
    try:
        sampling = float(samplingRate)
    except (TypeError, ValueError):
        return None
    if not xs or not ys or len(xs) != len(ys) or len(xs) < 2 or sampling <= 0:
        return None
    if not any(xs) and not any(ys):
        return None
    steps = [math.hypot(xs[i] - xs[i - 1], ys[i] - ys[i - 1]) * sampling for i in range(1, len(xs))]
    return {"totalDrift": sum(steps), "maxFrameShift": max(steps)}


def _valueBySuffix(values: Dict[str, Any], suffix: str):
    suffix = suffix.replace("_", "").replace(".", "").lower()
    for key, value in (values or {}).items():
        if str(key).replace("_", "").replace(".", "").lower().endswith(suffix):
            return value
    return None


def _values(item: Dict[str, Any]) -> Dict[str, Any]:
    values = item.get("values") or {}
    if isinstance(values, str):
        try:
            values = json.loads(values)
        except ValueError:
            values = {}
    return values if isinstance(values, dict) else {}


def _movieDrifts(mapper, movies: Optional[Dict[str, Any]], itemIds: List[int]) -> Dict[int, Dict[str, float]]:
    """The drift of the movies with these ids (a movie, its micrograph and its CTF share the id)."""
    if movies is None or not itemIds:
        return {}
    drifts = {}
    for row in _store(mapper).listItemsByIds(movies["setId"], itemIds):
        values = _values(row)
        drift = driftFromShifts(_valueBySuffix(values, "_alignment._xshifts"),
                                _valueBySuffix(values, "_alignment._yshifts"),
                                _valueBySuffix(values, "_samplingRate"))
        if drift is not None:
            drifts[int(row["scipionItemId"])] = drift
    return drifts


def thresholdsWith(overrides: Optional[Dict[str, Any]]) -> Dict[str, Optional[float]]:
    thresholds = dict(DEFAULT_THRESHOLDS)
    for key, value in (overrides or {}).items():
        if key in thresholds:
            thresholds[key] = None if value is None else float(value)
    return thresholds


class ThresholdsNotKept(RuntimeError):
    """The database could not keep the thresholds, e.g. it is not migrated yet."""


def validThresholds(thresholds: Dict[str, Any]) -> Dict[str, Optional[float]]:
    """The thresholds a caller sends, checked: known names, positive numbers or None (no alert)."""
    if not isinstance(thresholds, dict):
        raise ValueError("The thresholds must be an object")
    unknown = sorted(set(thresholds) - set(DEFAULT_THRESHOLDS))
    if unknown:
        raise ValueError("Unknown thresholds: %s" % ", ".join(unknown))
    checked: Dict[str, Optional[float]] = {}
    for key, value in thresholds.items():
        if value is None:
            checked[key] = None
            continue
        if isinstance(value, bool):
            raise ValueError("%s must be a number" % key)
        try:
            number = float(value)
        except (TypeError, ValueError):
            raise ValueError("%s must be a number" % key)
        if not math.isfinite(number) or number <= 0:
            raise ValueError("%s must be a positive number" % key)
        checked[key] = number
    limits = thresholdsWith(checked)
    if limits["minDefocus"] is not None and limits["maxDefocus"] is not None and \
            limits["minDefocus"] >= limits["maxDefocus"]:
        raise ValueError("The minimum defocus must be below the maximum one")
    return checked


def storedThresholds(mapper, projectId: int) -> Dict[str, Any]:
    """The thresholds a project changed; none if it has not, or the database is not migrated yet."""
    try:
        settings = _store(mapper).getSettings(projectId) or {}
    except Exception:
        logger.warning("The monitor thresholds of project %s could not be read", projectId, exc_info=True)
        return {}
    if isinstance(settings, str):
        try:
            settings = json.loads(settings)
        except ValueError:
            settings = {}
    thresholds = settings.get("thresholds") if isinstance(settings, dict) else None
    return thresholds if isinstance(thresholds, dict) else {}


def saveThresholds(mapper, projectId: int, userId: Optional[int], thresholds: Dict[str, Any]) -> Dict[str, Any]:
    """Keep the thresholds of a project (the ones sent replace the ones it had) and give back all of them."""
    checked = validThresholds(thresholds)
    try:
        _store(mapper).saveSettings(projectId, {"thresholds": checked}, userId)
    except Exception as error:
        logger.warning("The monitor thresholds of project %s were not kept", projectId, exc_info=True)
        raise ThresholdsNotKept("The thresholds could not be kept; if the database was not migrated after the "
                                "last update, run the migrations (alembic upgrade head)") from error
    return thresholdsWith(checked)


def alertsOf(point: Dict[str, Any], thresholds: Dict[str, Optional[float]]) -> List[str]:
    """The thresholds one item goes past."""
    if point.get("failed"):
        return []
    alerts = []

    def above(key, limit):
        value = point.get(key)
        return value is not None and limit is not None and value > limit

    defocusU, defocusV = point.get("defocusU"), point.get("defocusV")
    if defocusU is not None and thresholds["maxDefocus"] is not None and max(defocusU, defocusV or defocusU) > \
            thresholds["maxDefocus"]:
        alerts.append("maxDefocus")
    if defocusV is not None and thresholds["minDefocus"] is not None and min(defocusV, defocusU or defocusV) < \
            thresholds["minDefocus"]:
        alerts.append("minDefocus")
    if point.get("astigmatism") is not None and thresholds["maxAstigmatism"] is not None and \
            abs(point["astigmatism"]) > thresholds["maxAstigmatism"]:
        alerts.append("maxAstigmatism")
    if above("resolution", thresholds["maxResolution"]):
        alerts.append("maxResolution")
    if above("maxFrameShift", thresholds["maxFrameShift"]):
        alerts.append("maxFrameShift")
    if above("totalDrift", thresholds["maxTotalDrift"]):
        alerts.append("maxTotalDrift")
    particles = point.get("particles")
    if particles is not None and thresholds.get("minParticles") is not None and particles < thresholds["minParticles"]:
        alerts.append("minParticles")
    difference = point.get("doseDifference")
    if difference is not None and thresholds.get("maxDoseDifference") is not None and \
            abs(difference) > thresholds["maxDoseDifference"]:
        alerts.append("maxDoseDifference")
    return alerts


def _points(mapper, chain: Dict[str, Dict[str, Any]], base: Dict[str, Any], rows: List[Dict[str, Any]],
            thresholds: Dict[str, Optional[float]],
            picked: Optional[Dict[int, int]] = None) -> List[Dict[str, Any]]:
    """The CTF and drift of these rows of the followed output, and the thresholds each goes past. With the
    coordinates picked per micrograph, the micrographs already picked carry theirs."""
    drifts = _movieDrifts(mapper, chain.get("alignedMovies"), [int(row["scipionItemId"]) for row in rows])
    isCtf = base["stage"] == "ctf"
    builder = _ctfRowBuilder()
    points = []
    for position, row in enumerate(rows):
        itemId = int(row["scipionItemId"])
        if isCtf:
            ctfRow = builder._buildCtfRow(row, position)
            point = {key: ctfRow.get(key) for key in ("micrographName", "defocusU", "defocusV", "astigmatism",
                                                       "resolution", "fitQuality", "phaseShift", "failed")}
            enabled = ctfRow.get("excluded") is False
        else:
            point = {"micrographName": row.get("label") or _valueBySuffix(_values(row), "_micName")}
            enabled = row.get("enabled") is not False
        point.update({"id": itemId, "time": _iso(row.get("time")), "enabled": enabled})
        drift = drifts.get(itemId)
        if drift is None:
            # Motioncor and Relion keep the whole path on the micrograph when they dose weight
            total = _valueBySuffix(_values(row), "_rlnAccumMotionTotal")
            try:
                drift = {"totalDrift": float(total)} if total is not None else None
            except (TypeError, ValueError):
                drift = None
        point.update(drift or {})
        if picked is not None and itemId in picked:
            point["particles"] = picked[itemId]
        point["alerts"] = alertsOf(point, thresholds)
        points.append({key: value for key, value in point.items() if value is not None})
    return points


def _series(mapper, chain: Dict[str, Dict[str, Any]], afterSetId: Optional[int], afterRowId: Optional[int],
            thresholds: Dict[str, Optional[float]]) -> Dict[str, Any]:
    """The points of the CTF output; before there is one, of the micrographs, with their drift only."""
    base = chain.get("ctf") or chain.get("micrographs")
    if base is None:
        return {"setId": None, "kind": None, "reset": afterSetId is not None, "lastRowId": None, "more": False,
                "points": []}
    reset = afterSetId != base["setId"]
    if not reset and afterRowId is not None:
        first = _store(mapper).getFirstRowId(base["setId"])
        reset = first is not None and int(first) > int(afterRowId)
    after = 0 if reset or afterRowId is None else int(afterRowId)
    rows = _store(mapper).listItemsAfterRow(base["setId"], after, SERIES_BATCH)
    return {
        "setId": base["setId"],
        "kind": base["stage"],
        "reset": bool(reset and afterSetId is not None),
        "lastRowId": int(rows[-1]["rowId"]) if rows else (None if reset else afterRowId),
        "more": len(rows) >= SERIES_BATCH,
        "points": _points(mapper, chain, base, rows, thresholds),
    }



def _exposureWindow(mapper, chain, outputs, inputs, thresholds, micCounts, size):
    """Latest imported movies, in database import order, refreshed independently of the CTF cursor.

    The scoped processing chain preserves movie/micrograph/CTF item identities. Ambiguous movie
    merges cannot establish that identity, so leave the client on its micrograph-based overview.
    """
    if not size:
        return None
    if not isinstance(size, int) or not 1 <= size <= 5000:
        raise ValueError("The quality window must contain between 1 and 5000 movies")
    movieSet = chain.get("movies")
    byKey = {(output["protocolId"], output["outputName"]): output for output in outputs}
    seen = set()
    while movieSet is not None:
        if movieSet["setId"] in seen:
            return None
        seen.add(movieSet["setId"])
        parents = {parent["setId"]: parent for key in inputs.get(movieSet["protocolId"], [])
                   for parent in [byKey.get(key)] if parent is not None and parent["stage"] == "movies"}
        if not parents:
            break
        if len(parents) != 1:
            return None
        movieSet = next(iter(parents.values()))
    if movieSet is None:
        return None
    store = _store(mapper)
    movies = list(reversed(store.listLatestItems(movieSet["setId"], 2 * size)))
    ids = [int(row["scipionItemId"]) for row in movies]
    micrographs = chain.get("alignedMicrographs") or chain.get("micrographs")
    ctf = chain.get("ctf")
    def rowsOf(output):
        return store.listItemsByIds(output["setId"], ids) if output is not None and ids else []
    micRows, ctfRows = rowsOf(micrographs), rowsOf(ctf)
    coordinates = chain.get("coordinates")
    relatedPicking = coordinates is not None and any(
        picking["coordinates"]["setId"] == coordinates["setId"] and picking["steps"] is not None
        for picking in chain.get("pickings", []))
    counts = micCounts.get("coordinates", {}).get("counts", {}) if relatedPicking else {}
    micPoints = {point["id"]: point for point in _points(mapper, chain, micrographs, micRows, thresholds, counts)} if micrographs else {}
    ctfPoints = {point["id"]: point for point in _points(mapper, chain, ctf, ctfRows, thresholds, counts)} if ctf else {}
    points = []
    for row in movies:
        itemId = int(row["scipionItemId"])
        fileName = _valueBySuffix(_values(row), "_filename")
        points.append({"id": itemId, "importRowId": int(row["rowId"]),
                       "movieName": row.get("label") or (os.path.basename(str(fileName)) if fileName else str(itemId)),
                       "time": _iso(row.get("time")), "aligned": itemId in micPoints or itemId in ctfPoints,
                       "ctfReady": itemId in ctfPoints, "point": ctfPoints.get(itemId) or micPoints.get(itemId)})
    return {"setId": movieSet["setId"], "ctfSetId": ctf["setId"] if ctf else None, "windowSize": size,
            "points": points}

# What a dose analysis of the movies writes on each one (Xmipp's movie dose analysis): the mean dose per frame
# in e/A2, and how far it is from the median of the session in %
DOSE_MEAN = "_MEAN_DOSE_PER_ANGSTROM2"
DOSE_DIFFERENCE = "_DIFF_TO_DOSE_PER_ANGSTROM2"

# setId -> whether its first movie carries a measured dose; the first row of a Set does not change
_doseSets: Dict[int, bool] = {}


def _doseOutputs(mapper, outputs: List[Dict[str, Any]],
                 inputs: Optional[Dict[str, List[tuple]]] = None) -> List[Dict[str, Any]]:
    """The movies outputs of the dose analysis followed: every one of the newest protocol that measured a dose
    on its movies, its kept and its discarded movies alike (a movie whose analysis failed has no dose).

    The protocols after it copy the dose of the movies they read (motioncor writes it on its own movies): the
    one followed is one whose movies carry a dose that the movies it reads do not.
    """
    movies = [output for output in outputs if output["stage"] == "movies"]
    analysed = set()
    for output in movies:
        if not output["items"]:
            continue
        known = _doseSets.get(output["setId"])
        if known is None:
            known = _store(mapper).firstItemHasValue(output["setId"], DOSE_MEAN)
            _doseSets[output["setId"]] = known
        if known:
            analysed.add(output["protocolId"])
    byKey = {(output["protocolId"], output["outputName"]): output for output in movies}

    def copied(protocolId: str) -> bool:
        read = [byKey.get(tuple(ref)) for ref in (inputs or {}).get(protocolId, [])]
        return any(output is not None and output["protocolId"] in analysed for output in read)

    measuring = {protocolId for protocolId in analysed if not copied(protocolId)} or analysed
    newest = _newest(output for output in movies if output["protocolId"] in measuring)
    if newest is None:
        return []
    return sorted((output for output in movies if output["protocolId"] == newest["protocolId"]),
                  key=lambda output: output["setId"])


def _dosePoints(rows: List[tuple], thresholds: Dict[str, Optional[float]]) -> List[Dict[str, Any]]:
    """The dose of each movie of these (row, output) pairs that has one."""
    points = []
    for row, output in rows:
        values = _values(row)
        mean, difference = _valueBySuffix(values, DOSE_MEAN), _valueBySuffix(values, DOSE_DIFFERENCE)
        try:
            mean, difference = float(mean), float(difference)
        except (TypeError, ValueError):
            continue  # Its analysis failed
        fileName = _valueBySuffix(values, "_filename")
        point = {"id": int(row["scipionItemId"]), "time": _iso(row.get("time")),
                 "movieName": row.get("label") or (os.path.basename(str(fileName)) if fileName else None),
                 "meanDose": mean, "doseDifference": difference,
                 "discarded": "discard" in output["outputName"].lower()}
        point["alerts"] = alertsOf(point, thresholds)
        points.append({key: value for key, value in point.items() if value is not None})
    return points


def _doseSeries(mapper, doseOutputs: List[Dict[str, Any]], afterKey: Optional[str], afterRowId: Optional[int],
                thresholds: Dict[str, Optional[float]]) -> Dict[str, Any]:
    """The dose of the movies analysed after the caller's cursor, from the kept and the discarded ones."""
    if not doseOutputs:
        return {"key": None, "label": None, "reset": afterKey is not None, "lastRowId": None, "more": False,
                "points": []}
    key = doseOutputs[0]["protocolId"]
    reset = afterKey != key
    after = 0 if reset or afterRowId is None else int(afterRowId)
    rows, cut = [], None
    for output in doseOutputs:
        found = _store(mapper).listItemsAfterRow(output["setId"], after, SERIES_BATCH)
        rows += [(row, output) for row in found]
        if len(found) >= SERIES_BATCH:
            # Row ids are shared by every Set: the cursor cannot go past what an unfinished output gave
            last = int(found[-1]["rowId"])
            cut = last if cut is None else min(cut, last)
    if cut is not None:
        rows = [(row, output) for row, output in rows if int(row["rowId"]) <= cut]
    rows.sort(key=lambda pair: int(pair[0]["rowId"]))
    lastRowId = int(rows[-1][0]["rowId"]) if rows else (None if reset else afterRowId)
    return {
        "key": key,
        "label": doseOutputs[0]["label"],
        "reset": bool(reset and afterKey is not None),
        "lastRowId": lastRowId,
        "more": cut is not None,
        "points": _dosePoints(rows, thresholds),
    }


def alertRuns(points: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Runs of consecutive micrographs (by id) past the same threshold, oldest first, as the monitor page
    shows them: failed estimations neither start nor end a run."""
    runs: List[Dict[str, Any]] = []
    current: Dict[str, Dict[str, Any]] = {}
    for point in sorted(points, key=lambda item: item["id"]):
        if point.get("failed"):
            continue
        kinds = set(point.get("alerts") or [])
        for kind in [kind for kind in current if kind not in kinds]:
            current.pop(kind)["ongoing"] = False
        for kind in sorted(kinds):
            run = current.get(kind)
            if run is None:
                run = {"kind": kind, "first": point, "last": point, "count": 0, "ongoing": True}
                current[kind] = run
                runs.append(run)
            run["last"] = point
            run["count"] += 1
    return runs


def _acquisitionOutput(outputs: List[Dict[str, Any]], inputs: Dict[str, List[tuple]],
                       chain: Dict[str, Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """What the acquisition fills: the import the stream's movies come from (an output whose protocol reads
    no movies), up through any protocol writing movies again; else the stream's micrographs."""
    byKey = {(output["protocolId"], output["outputName"]): output for output in outputs}
    current = chain.get("movies")
    if current is None:
        return chain.get("micrographs")
    seen = set()
    while current["setId"] not in seen:
        seen.add(current["setId"])
        parents = [byKey.get(key) for key in inputs.get(current["protocolId"], [])]
        parents = [parent for parent in parents if parent is not None and parent["stage"] == "movies"]
        if not parents:
            break
        current = _newest(parents)
    return current


# What an import writes besides micrographs when it brings data already processed
PROCESSED_STAGES = ("coordinates", "particles", "classes2d")


def _acquisitions(outputs: List[Dict[str, Any]], inputs: Dict[str, List[tuple]]) -> List[Dict[str, Any]]:
    """The imports of the project (see stream_branches): movies or micrographs whose protocol reads none of
    the outputs followed (a CTF consensus writes micrographs too, but reads the CTFs)."""
    processed = {output["protocolId"] for output in outputs if output["stage"] in PROCESSED_STAGES}
    found = [output for output in outputs if output["stage"] in ("movies", "micrographs")
             and stream_branches.readsNone(outputs, inputs, output)]
    for output in found:
        # An import of particles that brings their micrographs is data already processed, not an acquisition
        # to follow by default
        output["processedImport"] = output["protocolId"] in processed
    return found


def _lastItems(mapper, acquisitions: List[Dict[str, Any]], now: datetime) -> Dict[int, Optional[str]]:
    """When each acquisition received its last item."""
    rates = _rates(mapper, [output["setId"] for output in acquisitions], now) if acquisitions else {}
    return {setId: rate.get("lastItemAt") for setId, rate in rates.items()}


def _flow(mapper, projectId: int, source: Optional[Dict[str, Any]], stages: List[Dict[str, Any]],
          rates: Dict[int, Dict[str, Any]], limits: Dict[str, Optional[float]], now: datetime) -> Optional[Dict[str, Any]]:
    """Whether the stream flows (see stream_flow), with the timeout of an import still open."""
    if source is None:
        return None
    entry = {key: value for key, value in source.items() if not key.startswith("_")}
    entry["lastItemAt"] = rates.get(source["setId"], {}).get("lastItemAt")
    timeout = None
    if source.get("streaming"):
        try:
            timeout = stream_flow.durationSeconds(
                _store(mapper).getProtocolParam(projectId, source["protocolId"], "timeout"))
        except Exception:
            logger.warning("The import timeout of project %s could not be read", projectId, exc_info=True)
    return stream_flow.streamFlow(entry, stages, limits, now, timeout, _iso(source.get("_updatedAt")))


def streamingMonitor(mapper, projectId: int, ctfSetId: Optional[int] = None, afterSetId: Optional[int] = None,
                     afterRowId: Optional[int] = None, thresholds: Optional[Dict[str, Any]] = None,
                     now: Optional[datetime] = None, afterPickSetId: Optional[int] = None,
                     afterPickRowId: Optional[int] = None, coordinatesSetId: Optional[int] = None,
                     classesSetId: Optional[int] = None, afterDoseKey: Optional[str] = None,
                     afterDoseRowId: Optional[int] = None, qualityWindowSize: int = 0,
                     acquisitionSetId: Optional[int] = None, particlesSetId: Optional[int] = None,
                     micrographsSetId: Optional[int] = None) -> Dict[str, Any]:
    """The followed stream of a project: its stages, their rates, and the quality points after the given one.

    It follows the branch of one acquisition (``acquisitionSetId``, else the one stream_branches chooses):
    the outputs, selectors and series below are those of that branch only.
    """
    now = now or datetime.now(timezone.utc)
    allOutputs = _outputs(mapper, projectId)
    inputs = _inputsOf(mapper, projectId, allOutputs)
    acquisitions = _acquisitions(allOutputs, inputs)
    lastItems = _lastItems(mapper, acquisitions, now)
    root = stream_branches.followedAcquisition(acquisitions, lastItems, acquisitionSetId)
    outputs = stream_branches.branchOutputs(allOutputs, inputs, root, acquisitions)
    chain = _chain(outputs, inputs, ctfSetId, coordinatesSetId, classesSetId, particlesSetId, micrographsSetId)
    acquisition = root or _acquisitionOutput(outputs, inputs, chain)
    rates = _rates(mapper, sorted({chain[stage]["setId"] for stage in STAGES if stage in chain and stage != "classes2d"}
                                  | ({acquisition["setId"]} if acquisition is not None else set())), now)
    limits = thresholdsWith(storedThresholds(mapper, projectId) if thresholds is None else thresholds)
    # Counted once per poll: the stages and the counts sent come from the same chunk
    micCounts = {stage: countByMicrograph(mapper, chain[stage]["setId"])
                 for stage in ("coordinates", "particles") if stage in chain}
    picking = _picking(chain, micCounts, afterPickSetId, afterPickRowId)
    classes = _classes(mapper, chain)
    stages = _stages(chain, rates, micCounts, classes)
    return {
        "now": now.isoformat(),
        "streaming": any(chain[stage]["streaming"] for stage in STAGES if stage in chain),
        "acquisitions": stream_branches.describeAcquisitions(acquisitions, lastItems),
        "acquisitionSetId": None if root is None else root["setId"],
        "stages": stages,
        "flow": _flow(mapper, projectId, acquisition, stages, rates, limits, now),
        # The micrographs of the branch: the aligner's and what each filter kept or left out
        "micrographsOutputs": [{"setId": output["setId"], "protocolId": output["protocolId"],
                                "label": output["label"], "outputName": output["outputName"],
                                "status": output.get("status", "")}
                               for output in sorted((o for o in outputs if o["stage"] == "micrographs"),
                                                    key=lambda o: o["setId"])],
        # The CTFs made from the followed micrographs when the user chose them; else all of the branch
        "ctfOutputs": [{"setId": output["setId"], "protocolId": output["protocolId"], "label": output["label"],
                        "outputName": output["outputName"], "status": output.get("status", "")}
                       for output in sorted(chain.get("ctfChoices", []), key=lambda o: o["setId"])],
        "coordinatesOutputs": [{"setId": picking["coordinates"]["setId"],
                                "protocolId": picking["coordinates"]["protocolId"],
                                "label": picking["coordinates"]["label"],
                                "outputName": picking["coordinates"]["outputName"],
                                "status": picking["coordinates"].get("status", "")}
                               for picking in sorted(chain.get("pickings", []),
                                                     key=lambda item: item["coordinates"]["setId"])],
        # The particles made from the followed picking, the nearest first (its extraction, then any screening)
        "particlesOutputs": [{"setId": output["setId"], "protocolId": output["protocolId"], "label": output["label"],
                              "outputName": output["outputName"], "status": output.get("status", "")}
                             for output in chain.get("particlesChoices", [])],
        "classesOutputs": [{"setId": output["setId"], "protocolId": output["protocolId"], "label": output["label"],
                            "outputName": output["outputName"], "status": output.get("status", "")}
                           for output in sorted(chain.get("classesChoices", []), key=lambda o: o["setId"])],
        "thresholds": limits,
        "series": _series(mapper, chain, afterSetId, afterRowId, limits),
        # Upstream over the whole project: past a union of two imports, the movies of both
        "exposures": _exposureWindow(mapper, chain, allOutputs, inputs, limits, micCounts, qualityWindowSize),
        "dose": _doseSeries(mapper, _doseOutputs(mapper, outputs, inputs), afterDoseKey, afterDoseRowId, limits),
        "picking": picking,
        "classes": classes,
        # Tilt series in the project: the monitor shows its tomography view too
        "tomography": _hasTomography(mapper, projectId),
    }


def _hasTomography(mapper, projectId: int) -> bool:
    from app.backend.api.services import tomo_monitor
    try:
        return tomo_monitor.hasTomography(mapper, projectId)
    except Exception:
        logger.warning("Whether project %s has tilt series could not be read", projectId, exc_info=True)
        return False


# -- coordinates and particles per micrograph --------------------------------------
#
# Coordinates and particles come many per micrograph, and a long session has millions: grouping a whole Set
# by micrograph on every poll is out of the question (its values have no index). Each process keeps a count
# per micrograph of every followed Set and adds to it the rows written since the last poll, through the row
# id; after a restart it counts again in chunks, one per poll. A Set rebuilt with new rows (its first row is
# above the ones counted) is counted from the start.

MIC_COUNT_CHUNK = 50000


_micCounts: Dict[int, Dict[str, Any]] = {}
_micCountsLock = threading.Lock()


def countByMicrograph(mapper, setId: int) -> Dict[str, Any]:
    """How many items of the Set each micrograph has, as far as counted: ``counts`` (micrograph id ->
    items), ``changed`` (micrograph id -> the last row that added to it), ``lastRowId`` and ``complete``."""
    with _micCountsLock:
        state = _micCounts.get(int(setId))
        if state is not None and state["lastRowId"]:
            first = _store(mapper).getFirstRowId(setId)
            if first is not None and int(first) > state["lastRowId"]:
                state = None
        if state is None:
            state = {"lastRowId": 0, "counts": {}, "changed": {}, "complete": False}
            _micCounts[int(setId)] = state
        rows = _store(mapper).countItemsPerMicrograph(setId, state["lastRowId"], MIC_COUNT_CHUNK)
        read = 0
        for row in rows:
            count = int(row.get("n") or 0)
            read += count
            lastRowId = int(row.get("lastRowId") or 0)
            state["lastRowId"] = max(state["lastRowId"], lastRowId)
            micId = _toInt(row.get("mic"))
            if micId is None:
                continue
            state["counts"][micId] = state["counts"].get(micId, 0) + count
            state["changed"][micId] = max(state["changed"].get(micId, 0), lastRowId)
        state["complete"] = read < MIC_COUNT_CHUNK
        return state


def _picking(chain: Dict[str, Dict[str, Any]], micCounts: Dict[str, Dict[str, Any]], afterSetId: Optional[int],
             afterRowId: Optional[int]) -> Dict[str, Any]:
    """The coordinates of each micrograph that changed since the caller's cursor (all of them on a first
    call, or when the coordinates output is another one), and where to read them to draw them."""
    coordinates = chain.get("coordinates")
    if coordinates is None:
        return {"setId": None, "reset": afterSetId is not None, "lastRowId": None, "complete": True, "counts": {},
                "protocolId": None, "outputName": None, "boxSize": None}
    state = micCounts["coordinates"]
    reset = afterSetId != coordinates["setId"] or afterRowId is None or int(afterRowId) > state["lastRowId"]
    after = 0 if reset else int(afterRowId)
    return {
        "setId": coordinates["setId"],
        "reset": bool(reset and afterSetId is not None),
        "lastRowId": state["lastRowId"],
        "complete": state["complete"],
        "counts": {str(micId): state["counts"][micId] for micId, row in state["changed"].items() if row > after},
        "protocolId": coordinates["protocolId"],
        "outputName": coordinates["outputName"],
        "boxSize": coordinates["_boxSize"],
    }


# -- alerts for the notification bell ---------------------------------------------

ALERT_WINDOW = 300
ALERT_CACHE_SECONDS = 10.0

THRESHOLD_TEXT = {
    "minDefocus": "Defocus below %s Å",
    "maxDefocus": "Defocus above %s Å",
    "maxAstigmatism": "Astigmatism above %s Å",
    "maxResolution": "CTF resolution worse than %s Å",
    "maxFrameShift": "Frame shift above %s Å",
    "maxTotalDrift": "Total drift above %s Å",
    "minParticles": "Fewer than %s particles picked",
    "maxDoseDifference": "Dose off the session median by more than %s %%",
    "minTilts": "Fewer than %s tilts",
    "minAngleSpan": "Tilt range short of ±%s°",
    "maxFailedCtfTilts": "More than %s tilts without CTF",
    "maxResidual": "Alignment residual above %s px",
    "maxMoviePauseMinutes": "No new movies for over %s min",
    "maxStageStallMinutes": "No progress for over %s min",
    "maxTiltPauseMinutes": "No new tilts for over %s min",
    "maxTiltSeriesStallMinutes": "No progress for over %s min",
    "acquisitionFinished": "Acquisition finished",
}


# projectId -> (when it was computed, its alert runs): every open tab polls the bell, the work is done once
_alertCache: Dict[int, tuple] = {}


def _limitText(kind: str, thresholds: Dict[str, Optional[float]]) -> str:
    value = thresholds.get(kind)
    shown = "%g" % value if value is not None else "?"
    return THRESHOLD_TEXT.get(kind, kind) % shown


def projectAlertRuns(mapper, projectId: int, now: Optional[datetime] = None) -> List[Dict[str, Any]]:
    """The alert runs among the newest micrographs of the project's streams, as the bell tells them: of every
    open acquisition (at most stream_branches.MAX_ALERT_BRANCHES), else of the one the monitor follows.

    A run whose first micrograph is the oldest one looked at may have started before: it is left out, so a
    long run is not announced again as it slides out of the window.
    """
    cached = _alertCache.get(int(projectId))
    if cached is not None and time.monotonic() - cached[0] < ALERT_CACHE_SECONDS:
        return cached[1]
    now = now or datetime.now(timezone.utc)
    allOutputs = _outputs(mapper, projectId)
    if not any(output.get("streaming") for output in allOutputs):
        # Nothing open in streaming: no new micrographs to watch (e.g. only a refinement runs), nothing is read
        _alertCache[int(projectId)] = (time.monotonic(), [])
        return []
    inputs = _inputsOf(mapper, projectId, allOutputs)
    acquisitions = _acquisitions(allOutputs, inputs)
    lastItems = _lastItems(mapper, acquisitions, now)
    thresholds = thresholdsWith(storedThresholds(mapper, projectId))
    runs: List[Dict[str, Any]] = []
    seen = set()
    for root in stream_branches.alertAcquisitions(acquisitions, lastItems):
        outputs = stream_branches.branchOutputs(allOutputs, inputs, root, acquisitions)
        # Branches joined later share what comes after: told once
        for run in _branchAlertRuns(mapper, projectId, outputs, inputs, root, thresholds, now):
            key = (run["kind"], run["protocolId"], run["startedAt"], run["micrographName"])
            if key not in seen:
                seen.add(key)
                runs.append(run)
    _alertCache[int(projectId)] = (time.monotonic(), runs)
    return runs


def _branchAlertRuns(mapper, projectId: int, outputs: List[Dict[str, Any]], inputs: Dict[str, List[tuple]],
                     root: Optional[Dict[str, Any]], thresholds: Dict[str, Optional[float]],
                     now: datetime) -> List[Dict[str, Any]]:
    """The alert runs of one branch: whether it flows, its micrographs and its movies past a threshold."""
    chain = _chain(outputs, inputs, None)
    base = chain.get("ctf") or chain.get("micrographs")
    acquisition = root or _acquisitionOutput(outputs, inputs, chain)
    rates = _rates(mapper, sorted({chain[stage]["setId"] for stage in STAGES if stage in chain and stage != "classes2d"}
                                  | ({acquisition["setId"]} if acquisition is not None else set())), now)
    micCounts = {stage: countByMicrograph(mapper, chain[stage]["setId"])
                 for stage in ("coordinates", "particles") if stage in chain}
    flowStages = _stages(chain, rates, micCounts, _classes(mapper, chain))
    # Whether the stream flows: a pause of the acquisition, its end, a stage that stopped
    runs = stream_flow.flowAlertRuns(_flow(mapper, projectId, acquisition, flowStages, rates, thresholds, now),
                                     flowStages, thresholds)
    if base is not None:
        rows = list(reversed(_store(mapper).listLatestItems(base["setId"], ALERT_WINDOW)))
        picked = micCounts["coordinates"]["counts"] if "coordinates" in micCounts else None
        points = _points(mapper, chain, base, rows, thresholds, picked)
        runs += _windowRuns(points, len(rows) >= ALERT_WINDOW, thresholds, base, "micrographName", "Micrograph")
    doseOutputs = _doseOutputs(mapper, outputs, inputs)
    if doseOutputs:
        latest = [(row, output) for output in doseOutputs
                  for row in _store(mapper).listLatestItems(output["setId"], ALERT_WINDOW)]
        # The newest movies of the kept and the discarded ones together
        latest = sorted(latest, key=lambda pair: int(pair[0]["scipionItemId"]))[-ALERT_WINDOW:]
        runs += _windowRuns(_dosePoints(latest, thresholds), len(latest) >= ALERT_WINDOW, thresholds,
                            doseOutputs[0], "movieName", "Movie")
    return runs


def _windowRuns(points: List[Dict[str, Any]], windowFull: bool, thresholds: Dict[str, Optional[float]],
                output: Dict[str, Any], nameKey: str, itemKind: str) -> List[Dict[str, Any]]:
    """The alert runs of the newest items of an output, as the bell tells them."""
    oldest = min((point["id"] for point in points), default=None)
    runs = []
    for run in alertRuns(points):
        if windowFull and run["first"]["id"] == oldest:
            continue
        runs.append({
            "kind": run["kind"],
            "text": _limitText(run["kind"], thresholds),
            "startedAt": run["first"].get("time"),
            "micrographName": run["first"].get(nameKey) or "%s %s" % (itemKind, run["first"]["id"]),
            "count": run["count"],
            "ongoing": run["ongoing"],
            "protocolId": output["protocolId"],
            "protocolClassName": output["protocolClassName"],
        })
    return runs


def _startedAfter(run: Dict[str, Any], since: datetime) -> bool:
    try:
        started = datetime.fromisoformat(str(run["startedAt"]))
    except (TypeError, ValueError):
        return False
    if started.tzinfo is None:
        started = started.replace(tzinfo=timezone.utc)
    return started > since


def alertsSince(mapper, projectId: int, since: datetime, now: Optional[datetime] = None) -> List[Dict[str, Any]]:
    """The alert runs of a project that started after ``since``."""
    return [run for run in projectAlertRuns(mapper, projectId, now) if _startedAfter(run, since)]


# The newest micrographs a watch compares (see streaming_watch)
WATCH_WINDOW = 60


def _median(values: List[float]) -> Optional[float]:
    values = sorted(value for value in values if value is not None)
    if not values:
        return None
    middle = len(values) // 2
    return values[middle] if len(values) % 2 else (values[middle - 1] + values[middle]) / 2.0


def watchSnapshot(mapper, projectId: int, now: Optional[datetime] = None,
                  window: int = WATCH_WINDOW) -> Dict[str, Any]:
    """How the followed stream of a project is now, for a watch: the medians of its newest micrographs (CTF
    resolution, astigmatism, drift, particles picked), the share past the thresholds, the items of each stage
    and whether it flows."""
    now = now or datetime.now(timezone.utc)
    allOutputs = _outputs(mapper, projectId)
    inputs = _inputsOf(mapper, projectId, allOutputs)
    acquisitions = _acquisitions(allOutputs, inputs)
    lastItems = _lastItems(mapper, acquisitions, now)
    root = stream_branches.followedAcquisition(acquisitions, lastItems, None)
    outputs = stream_branches.branchOutputs(allOutputs, inputs, root, acquisitions)
    chain = _chain(outputs, inputs, None)
    acquisition = root or _acquisitionOutput(outputs, inputs, chain)
    thresholds = thresholdsWith(storedThresholds(mapper, projectId))
    rates = _rates(mapper, sorted({chain[stage]["setId"] for stage in STAGES if stage in chain and stage != "classes2d"}
                                  | ({acquisition["setId"]} if acquisition is not None else set())), now)
    micCounts = {stage: countByMicrograph(mapper, chain[stage]["setId"])
                 for stage in ("coordinates", "particles") if stage in chain}
    stages = _stages(chain, rates, micCounts, _classes(mapper, chain))
    flow = _flow(mapper, projectId, acquisition, stages, rates, thresholds, now)
    quality: Dict[str, Any] = {"items": 0}
    base = chain.get("ctf") or chain.get("micrographs")
    if base is not None:
        rows = list(reversed(_store(mapper).listLatestItems(base["setId"], window)))
        picked = micCounts["coordinates"]["counts"] if "coordinates" in micCounts else None
        points = [point for point in _points(mapper, chain, base, rows, thresholds, picked)
                  if not point.get("failed")]
        quality = {"items": len(points), "lastId": max((point["id"] for point in points), default=None),
                   "outside": (sum(1 for point in points if point.get("alerts")) / len(points)) if points else None}
        for key in ("resolution", "astigmatism", "totalDrift", "particles"):
            value = _median([abs(point[key]) if key == "astigmatism" else point[key]
                             for point in points if point.get(key) is not None])
            if value is not None:
                quality[key] = value
    return {"time": now.isoformat(), "streaming": any(chain[stage]["streaming"] for stage in STAGES if stage in chain),
            "stages": {stage["stage"]: stage.get("items") for stage in stages}, "quality": quality,
            "flow": {key: (flow or {}).get(key) for key in ("acquisition", "idleMinutes", "items", "unit", "label",
                                                            "complete")},
            "stalled": [{key: item.get(key) for key in ("stage", "protocolId", "label", "behind", "minutes")}
                        for item in (flow or {}).get("stalled") or []],
            "thresholds": {key: thresholds.get(key) for key in ("maxResolution", "maxTotalDrift", "minParticles")}}
