"""A new project proposed by the assistant, made when the user applies the card: empty ("make a project called
X"), or with the import of the data the user speaks of ("… and we import particles from /data/x").

What is imported picks one of the installed import protocols (movies, micrographs, particles, volumes,
tilt-series, tomograms…), never guessed: with nothing said about data the project is made empty. A folder is used
only when the user gave it, and only one the user may browse (fs_browser: the data folders, or anywhere with
files.browseServer); its files are found with the pattern given or the usual ones of that data (EPU's grid
squares for movies). Only the values the user said are filled, and only those the import's form has. The import
is added saved, not launched: its form opens for the user to review and launch it.
"""
import glob
import itertools
import os
import re
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from app.backend.api.services import assistant_templates as templates
from app.backend.api.services.assistant_actions import ProposalError

# What the user may call each kind of data, by import protocol
ALIASES = {
    "ProtImportMovies": ("movies", "movie", "frames"),
    "ProtImportMicrographs": ("micrographs", "micrograph", "mics"),
    "ProtImportParticles": ("particles", "particle", "particle stack", "particle stacks"),
    "ProtImportVolumes": ("volumes", "volume", "map", "maps", "3d map", "3d maps", "reference", "references"),
    "ProtImportAverages": ("averages", "2d averages", "class averages", "2d classes", "templates"),
    "ProtImportCTF": ("ctf", "ctfs", "ctf estimations"),
    "ProtImportCoordinates": ("coordinates", "coords", "picks", "2d coordinates"),
    "ProtImportMask": ("mask", "masks"),
    "ProtImportPdb": ("atomic structure", "atomic model", "pdb", "model", "mmcif", "cif"),
    "ProtImportSequence": ("sequence", "sequences"),
    "ProtImportTsMovies": ("tilt-series movies", "tilt series movies", "ts movies", "tomo movies",
                           "tilt movies"),
    "ProtImportTs": ("tilt-series", "tilt series", "tiltseries", "ts"),
    "ProtImportTomograms": ("tomograms", "tomogram", "tomos"),
    "ProtImportSubTomograms": ("subtomograms", "subtomogram", "subtomos"),
    "ProtImportCoordinates3D": ("3d coordinates", "coordinates 3d", "tomo coordinates"),
    "ProtImportTomomasks": ("tomomasks", "segmentations", "tomo masks"),
    "ProtImportTsCTF": ("tomo ctf", "tilt-series ctf", "ts ctf"),
}
# The files each kind usually has; EPU's grid squares for movies and micrographs
EXTENSIONS = {
    "ProtImportMovies": ("tif", "tiff", "eer", "mrc", "mrcs"),
    "ProtImportMicrographs": ("mrc", "tif", "tiff"),
    "ProtImportParticles": ("star", "mrcs", "xmd", "sqlite", "hdf", "stk"),
    "ProtImportVolumes": ("mrc", "map", "vol"),
    "ProtImportAverages": ("mrcs", "mrc", "stk"),
    "ProtImportTsMovies": ("mdoc", "tif", "tiff", "eer"),
    "ProtImportTs": ("mdoc", "st", "mrc", "ali"),
    "ProtImportTomograms": ("mrc", "rec"),
    "ProtImportSubTomograms": ("mrc",),
    "ProtImportCoordinates": ("star", "box", "pos", "json"),
}
EPU = ("Images-Disc*/GridSquare_*/Data/*_Fractions.{ext}", "Images-Disc*/GridSquare_*/Data/*.{ext}")
MAX_COUNTED = 100000
EXAMPLES = 3
MAX_NAME = 120
# The values the user may give: (name, label, lowest, highest)
VALUES = (
    ("samplingRate", "Pixel size (Å)", 0.05, 50.0),
    ("voltage", "Voltage (kV)", 60.0, 400.0),
    ("sphericalAberration", "Spherical aberration (mm)", 0.0, 10.0),
    ("amplitudeContrast", "Amplitude contrast", 0.0, 1.0),
    ("dosePerFrame", "Dose per frame (e/Å²)", 0.0, 50.0),
)
NEEDED = ("samplingRate", "voltage")
# Steps that cannot run without the microscope's gain reference in the import, and the switches (on unless the
# template turns them off) that make them need it
GAIN_NEEDED_BY = {"XmippProtMovieGain": ("estimateOrientation", "normalizeGain")}
GAIN_LABEL = "gain reference"
# The imports whose files come with the microscope's metadata (EPU XML, SerialEM MDOC) beside them
READABLE = ("ProtImportMovies", "ProtImportMicrographs", "ProtImportTsMovies")
# What the metadata reader gives for each value: (its key, how each value was found when not DIRECT)
READ_VALUES = (("samplingRate", "pixelSize"), ("voltage", "voltageKv"), ("dosePerFrame", "dosePerFrame"))
# Reads what the microscope wrote with the first file (folder, the file under it): the facility's reading, or
# None when there is no metadata beside it
AcquisitionReader = Callable[[Path, str], Optional[Dict[str, Any]]]


def _source(acquisition: Dict[str, Any], name: str) -> str:
    """read: the metadata gives it; derived: worked out from other values (a dose from the total and frames)."""
    statuses = acquisition.get("statuses") or {}
    if name == "samplingRate":
        return "read" if statuses.get("pixelSize") in ("DIRECT", "CALIBRATED") else "derived"
    if name == "dosePerFrame":
        return "read" if statuses.get("totalDose") == "DIRECT" and statuses.get("frames") == "DIRECT" else "derived"
    return "read"


def readValues(reader: Optional[AcquisitionReader], className: str, folder: Optional[Path],
               files: Optional[Dict[str, Any]], form: set, said: Dict[str, float]) -> Dict[str, Any]:
    """What the first file's metadata gives for the values the user did not say: {values, sources, gainFile,
    metadata}. metadata says what was read (or that nothing was there), for the card."""
    found: Dict[str, Any] = {"values": {}, "sources": {}, "gainFile": None, "metadata": None}
    if reader is None or className not in READABLE or folder is None or not files or not files.get("examples"):
        return found
    try:
        acquisition = reader(folder, files["examples"][0])
    except Exception as error:  # A file that cannot be read never stops the card: the values are asked
        acquisition = {"error": str(error)}
    if acquisition is None:
        found["metadata"] = {"found": False}
        return found
    if acquisition.get("error"):
        found["metadata"] = {"found": False, "file": acquisition.get("metadataFile"),
                             "error": str(acquisition["error"])[:300]}
        return found
    limits = {name: (lowest, highest) for name, _, lowest, highest in VALUES}
    warnings = [str(item) for item in acquisition.get("warnings") or []][:5]
    for name, key in READ_VALUES:
        value = acquisition.get(key)
        if name in said or name not in form or value in (None, ""):
            continue
        try:
            number = round(float(value), 4)
        except (TypeError, ValueError):
            continue
        lowest, highest = limits[name]
        if not lowest <= number <= highest:
            warnings.append("The metadata gives %s %s, out of %s–%s: not used" % (name, value, lowest, highest))
            continue
        found["values"][name] = number
        found["sources"][name] = _source(acquisition, name)
    if "gainFile" in form and acquisition.get("gainFile"):
        found["gainFile"] = str(acquisition["gainFile"])
    found["metadata"] = {"found": True, "file": acquisition.get("metadataPath") or acquisition.get("metadataFile"),
                         "format": acquisition.get("format"), "camera": acquisition.get("cameraName"),
                         "detector": acquisition.get("detectorName"), "warnings": warnings}
    return found


def _on(value: Any) -> bool:
    return str(value).strip().lower() not in ("false", "0", "no", "none", "")


def needsGain(protocols: List[Dict[str, Any]]) -> bool:
    """Whether a step of the template cannot run without the gain reference in the import."""
    return any(any(_on(protocol.get(switch, True)) for switch in GAIN_NEEDED_BY[protocol.get("object.className")])
               for protocol in protocols if protocol.get("object.className") in GAIN_NEEDED_BY)


def _words(text: Any) -> str:
    text = re.sub(r"[_\s]+", " ", str(text or "").strip().lower())
    return re.sub(r"^(import(ing)?\s+)?((the|a|an|some)\s+)?", "", text).strip()


def resolveImport(data: Any, protocols: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """The installed import protocol for the data the user spoke of; None when they spoke of none."""
    wanted = _words(data)
    if not wanted:
        return None
    installed = {protocol["className"]: protocol for protocol in protocols
                 if str(protocol.get("className", "")).startswith("ProtImport")}
    if str(data).strip() in installed:
        return installed[str(data).strip()]
    for className, names in ALIASES.items():
        if wanted in names and className in installed:
            return installed[className]
    byLabel = [protocol for protocol in installed.values() if _words(protocol.get("label")) == wanted]
    if not byLabel:
        byLabel = [protocol for protocol in installed.values() if wanted in _words(protocol.get("label"))]
    if len(byLabel) == 1:
        return byLabel[0]
    options = ", ".join(sorted(_words(protocol.get("label")) for protocol in (byLabel or installed.values())))
    raise ProposalError("Which data? The imports there are: %s" % options)


def projectName(value: Any) -> str:
    name = " ".join(str(value or "").split())
    if not name:
        raise ProposalError("Say the project's name")
    if len(name) > MAX_NAME:
        raise ProposalError("A project's name has at most %d characters" % MAX_NAME)
    return name


def _within(path: Path, folder: Path) -> bool:
    return path == folder or folder in path.parents


def reachable(path: str, canBrowseServer: bool) -> Path:
    """The folder (or file) as an absolute path, if the user may use it (as the file browser)."""
    from app.backend.api.services import fs_browser

    raw = str(path or "").strip()
    if not raw or not os.path.isabs(raw):
        raise ProposalError("Give the whole path of the folder, from /")
    if ".." in Path(raw).parts:
        raise ProposalError("The path cannot climb folders with '..'")
    absolute = Path(os.path.normpath(raw))
    roots = fs_browser.dataRoots()
    if not canBrowseServer and roots and not any(folder == Path(folder.anchor) for folder in roots):
        real = Path(os.path.realpath(str(absolute)))
        if not any(_within(absolute, root) and _within(real, Path(os.path.realpath(str(root)))) for root in roots):
            raise ProposalError("%s is out of the folders you may use (%s)" % (
                absolute, ", ".join(root.as_posix() for root in roots)))
    return absolute


def _matches(folder: Path, pattern: str) -> Tuple[int, List[str], bool]:
    found = itertools.islice(glob.iglob(str(folder / pattern)), MAX_COUNTED + 1)
    files = [path for path in found if os.path.isfile(path)]
    capped = len(files) > MAX_COUNTED
    return min(len(files), MAX_COUNTED), [os.path.relpath(path, str(folder)) for path in sorted(files)[:EXAMPLES]], capped


def checkedPattern(value: Any) -> str:
    pattern = str(value or "").strip()
    if pattern.startswith("/") or ".." in Path(pattern).parts:
        raise ProposalError("The pattern goes under the folder: no '/' at the start, no '..'")
    return pattern


def findFiles(folder: Path, className: str, pattern: str = "") -> Dict[str, Any]:
    """{pattern, count, examples, capped}: with the pattern given, or the first usual one that finds files."""
    if not folder.is_dir():
        raise ProposalError("There is no folder %s (or the server cannot read it)" % folder)
    extensions = EXTENSIONS.get(className, ())
    layouts = ("*.{ext}",) + (EPU if className in ("ProtImportMovies", "ProtImportMicrographs") else ()) + ("*/*.{ext}",)
    candidates = [pattern] if pattern else [layout.format(ext=ext) for layout in layouts for ext in extensions]
    for candidate in candidates:
        count, examples, capped = _matches(folder, candidate)
        if count:
            return {"pattern": candidate, "count": count, "examples": examples, "capped": capped}
    if pattern:
        raise ProposalError("No file of %s matches %s" % (folder, pattern))
    raise ProposalError("I found none of the usual files in %s%s: say the pattern of the files" % (
        folder, " (%s)" % ", ".join(extensions) if extensions else ""))


def givenValues(form: set, given: Dict[str, Any]) -> Dict[str, float]:
    """The values the user gave that the import's form has, checked."""
    values: Dict[str, float] = {}
    for name, label, lowest, highest in VALUES:
        raw = (given or {}).get(name)
        if raw in (None, "") or name not in form:
            continue
        try:
            number = float(raw)
        except (TypeError, ValueError):
            raise ProposalError("%s takes a number, not %r" % (label, raw))
        if not lowest <= number <= highest:
            raise ProposalError("%s %s is out of %s–%s" % (label, raw, lowest, highest))
        values[name] = number
    return values


def plan(name: Any, folder: Any, data: Any, pattern: Any, given: Dict[str, Any], streaming: Any,
         gain: Any, canBrowseServer: bool, protocols: List[Dict[str, Any]],
         reader: Optional[AcquisitionReader] = None) -> Dict[str, Any]:
    """Everything checked: what the card shows and what the apply makes."""
    name = projectName(name)
    chosen = resolveImport(data, protocols)
    if chosen is None:
        if str(folder or "").strip():
            raise ProposalError("Say what data the folder has, to pick its import")
        return {"name": name, "importClass": None}
    return dict(importPlan(chosen, folder, pattern, given, streaming, gain, canBrowseServer, reader), name=name)


def importPlan(chosen: Dict[str, Any], folder: Any, pattern: Any, given: Dict[str, Any], streaming: Any,
               gain: Any, canBrowseServer: bool, reader: Optional[AcquisitionReader] = None) -> Dict[str, Any]:
    """The import chosen, with its files and values checked. The values the user did not say come from the
    microscope's metadata beside the first file, when there is some (what the user says always wins)."""
    form = {param["name"] for param in chosen.get("params") or []}
    files = None
    where = None
    if str(folder or "").strip():
        if "filesPath" not in form:
            raise ProposalError("The %s form does not take a folder: its form asks for the files" % chosen["label"])
        where = reachable(str(folder), canBrowseServer)
        files = findFiles(where, chosen["className"], checkedPattern(pattern))
    gainFile = None
    if str(gain or "").strip() and "gainFile" in form:
        path = reachable(str(gain), canBrowseServer)
        if not path.is_file():
            raise ProposalError("There is no gain file %s" % path)
        gainFile = str(path)
    values = givenValues(form, given)
    sources = {key: "said" for key in values}
    read = readValues(reader, chosen["className"], where, files, form, values)
    values.update(read["values"])
    sources.update(read["sources"])
    if gainFile is None and read["gainFile"]:
        gainFile = read["gainFile"]
        sources["gainFile"] = "read"
    elif gainFile is not None:
        sources["gainFile"] = "said"
    labels = {key: label for key, label, _, _ in VALUES}
    missing = [labels[key] for key in NEEDED if key in form and key not in values] if files else []
    return {"importClass": chosen["className"], "importTitle": chosen.get("label") or "",
            "form": sorted(form & {"filesPath", "filesPattern", "dataStreaming", "importFrom", "samplingRateMode"}),
            "folder": str(where) if where else None, "files": files,
            "values": {key: values[key] for key, _, _, _ in VALUES if key in values}, "sources": sources,
            "metadata": read["metadata"], "missing": missing,
            "gainFile": gainFile, "streaming": bool(streaming) and "dataStreaming" in form}


def card(data: Dict[str, Any], reason: str = "") -> Dict[str, Any]:
    labels = {key: label for key, label, _, _ in VALUES}
    files = data.get("files") or {}
    return {"kind": "action", "action": "newproject", "projectId": 0, "protocolId": "", "label": data["name"],
            "name": data["name"], "importClass": data["importClass"], "importTitle": data.get("importTitle"),
            "folder": data.get("folder"), "pattern": files.get("pattern"), "count": files.get("count"),
            "capped": bool(files.get("capped")), "examples": files.get("examples") or [],
            "values": [{"name": key, "label": labels[key], "value": value,
                        "source": (data.get("sources") or {}).get(key, "said")}
                       for key, value in (data.get("values") or {}).items()],
            "gainSource": (data.get("sources") or {}).get("gainFile") if data.get("gainFile") else None,
            "metadata": data.get("metadata"),
            "missing": data.get("missing") or [], "gainFile": data.get("gainFile"),
            "streaming": bool(data.get("streaming")), "reason": str(reason or "")[:500]}


def importProtocol(data: Dict[str, Any]) -> Dict[str, Any]:
    """The import as a one-protocol workflow (as an exported workflow writes it): only what was given."""
    protocol = {"object.className": data["importClass"], "object.id": "1",
                "object.label": str(data.get("importTitle") or data["importClass"])}
    form = set(data.get("form") or [])
    if data.get("files"):
        protocol.update({"filesPath": data["folder"], "filesPattern": data["files"]["pattern"]})
        if data["importClass"] in ("ProtImportMovies", "ProtImportMicrographs"):
            # From files, with the pixel size of the image (not from the magnification)
            protocol.update({key: 0 for key in ("importFrom", "samplingRateMode") if key in form})
    if "dataStreaming" in form:
        protocol["dataStreaming"] = bool(data.get("streaming"))
    protocol.update(data.get("values") or {})
    if data.get("gainFile"):
        protocol["gainFile"] = data["gainFile"]
    return protocol


def addPlan(data: Any, folder: Any, pattern: Any, given: Dict[str, Any], streaming: Any, gain: Any,
            canBrowseServer: bool, protocols: List[Dict[str, Any]],
            reader: Optional[AcquisitionReader] = None) -> Dict[str, Any]:
    """An import to add to a project that exists: the data must be said. launchable: its files were found and the
    values it needs given, so it can be launched at once; if not, its form opens for the user."""
    chosen = resolveImport(data, protocols)
    if chosen is None:
        raise ProposalError("Say what data to import (movies, micrographs, particles, a volume, a mask…)")
    planned = importPlan(chosen, folder, pattern, given, streaming, gain, canBrowseServer, reader)
    planned["launchable"] = bool(planned["files"]) and not planned["missing"]
    return planned


def addCard(projectId: int, projectLabel: str, data: Dict[str, Any], reason: str = "") -> Dict[str, Any]:
    """The card of an import added to a project that exists (as the new project's one, with where it goes)."""
    shown = card(dict(data, name=projectLabel), reason)
    shown.update(action="addimport", projectId=int(projectId), launchable=bool(data.get("launchable")))
    return shown


# A new project with a workflow template ----------------------------------------------------------------------
# What the card shows of the template's import as the template has it, when the user did not say it
TEMPLATE_KEYS = (("filesPath", "Folder"), ("filesPattern", "Files")) + tuple(
    (key, label) for key, label, _, _ in VALUES) + (("gainFile", "Gain"), ("dataStreaming", "In streaming"))


def _shown(value: Any) -> str:
    if isinstance(value, bool):
        return "yes" if value else "no"
    return str(value)


def workflowPlan(name: Any, template: Dict[str, Any], content: Any, data: Any, folder: Any, pattern: Any,
                 given: Dict[str, Any], streaming: Optional[bool], gain: Any, canBrowseServer: bool,
                 protocols: List[Dict[str, Any]], reader: Optional[AcquisitionReader] = None) -> Dict[str, Any]:
    """A new project with a template (content: as materialized), its import taking the folder, the files and the
    values the user said; everything else as the template has it. Launched up to the template's first stops."""
    name = projectName(name)
    allSteps = templates.steps(content)
    imports = [step for step in allSteps if step["className"].startswith("ProtImport") and not step["inputs"]]
    chosen = resolveImport(data, protocols) if str(data or "").strip() else None
    if chosen is not None:
        imports = [step for step in imports if step["className"] == chosen["className"]]
        if not imports:
            raise ProposalError("The template imports no %s" % (chosen.get("label") or chosen["className"]))
    said = (bool(str(folder or "").strip() or str(pattern or "").strip() or str(gain or "").strip())
            or streaming is not None or any((given or {}).get(key) not in (None, "") for key, _, _, _ in VALUES))
    step = imports[0] if len(imports) == 1 else None
    if said and step is None:
        if not imports:
            raise ProposalError("The template has no import to take the folder or the values")
        raise ProposalError("Say which data the folder and the values are for: the template imports %s" % ", ".join(
            importStep["label"] or importStep["className"] for importStep in imports))
    byId = {str(protocol.get("object.id")): protocol for protocol in templates.protocolsOf(content)}
    planned: Dict[str, Any] = {"importClass": None, "values": {}, "files": None, "folder": None,
                               "gainFile": None, "streaming": False, "missing": []}
    overrides: Dict[str, Any] = {}
    if step is not None:
        help = chosen or next((item for item in protocols if item.get("className") == step["className"]), None)
        if help is None:
            raise ProposalError("The template's import %s is not installed" % step["className"])
        own = byId.get(step["id"]) or {}
        if said:
            ownPattern = str(own.get("filesPattern") or "").strip()
            try:
                # The files as the template names them, else the usual ones of that data
                planned = importPlan(help, folder, pattern or ownPattern, given, streaming, gain, canBrowseServer,
                                     reader)
            except ProposalError:
                if pattern or not ownPattern or not str(folder or "").strip():
                    raise
                planned = importPlan(help, folder, "", given, streaming, gain, canBrowseServer, reader)
        else:
            planned = dict(planned, importClass=help["className"], importTitle=help.get("label") or "")
        overrides = {key: value for key, value in importProtocol(dict(planned, form=planned.get("form") or [])).items()
                     if not key.startswith("object.") and key != "dataStreaming"}
        if streaming is not None and "dataStreaming" in (planned.get("form") or []):
            overrides["dataStreaming"] = bool(streaming)
        planned["streaming"] = bool(overrides.get("dataStreaming", own.get("dataStreaming")))
        kept = [{"name": key, "label": label, "value": _shown(own[key])} for key, label in TEMPLATE_KEYS
                if key not in overrides and own.get(key) not in (None, "")
                and not (key == "dataStreaming" and streaming is not None)]
        # What the import cannot run without: said, read from the metadata, or as the template has it
        labels = {key: label for key, label, _, _ in VALUES}
        importForm = {param["name"] for param in help.get("params") or []}
        planned["missing"] = [labels[key] for key in NEEDED if planned.get("files") and key in importForm
                              and key not in overrides and own.get(key) in (None, "")]
        if (planned.get("files") and "gainFile" in importForm and not overrides.get("gainFile")
                and own.get("gainFile") in (None, "") and needsGain(templates.protocolsOf(content))):
            planned["missing"].append(GAIN_LABEL)
    else:
        kept = []
    stops = set(templates.defaultStops(templates.protocolsOf(content)))
    steps = [{"id": item["id"], "className": item["className"], "label": item["label"], "keyStep": item["keyStep"],
              "stop": item["id"] in stops} for item in allSteps][:templates.MAX_STEPS]
    return dict(planned, name=name, templateId=str(template.get("id")), templateName=str(template.get("name") or ""),
                importId=step["id"] if step else None, overrides=overrides, kept=kept, steps=steps,
                streamingSaid=streaming)


def workflowCard(data: Dict[str, Any], reason: str = "") -> Dict[str, Any]:
    shown = card(data, reason)
    shown["workflow"] = {"templateId": data["templateId"], "templateName": data["templateName"],
                         "importId": data.get("importId"), "kept": data.get("kept") or [],
                         "steps": data.get("steps") or [], "streaming": data.get("streamingSaid")}
    return shown
