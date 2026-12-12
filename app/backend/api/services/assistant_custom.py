"""A custom operation proposed by the AI assistant: a short Python script on any outputs of the project, for
something no installed protocol does. It becomes one protocol of the project (ProtCustomOperation) with the script
kept as its parameter, so it can be checked and run again; it runs in a sandbox where the server lets one start.
Only users with the protocols.customCode permission can be offered it or apply it."""
import ast
import re
import importlib.util
import sysconfig
from typing import Any, Callable, Dict, List, Optional

from app.backend.api.services.assistant_actions import ProposalError
from app.backend.api.services.custom_code import PERMISSION

CLASS_NAME = "ProtCustomOperation"
FINISHED = "finished"
MAX_SCRIPT = 20000
MAX_OPERATION = 500
MAX_TITLE = 80
MAX_INPUTS = 10
# What a script may import besides Python's own modules, when the server has it (nothing is installed for it):
# import name -> what it is for
CANDIDATES = {
    "numpy": "arrays",
    "scipy": "maths and filters (scipy.ndimage)",
    "mrcfile": "reading and writing .mrc maps",
    "matplotlib": "plots, drawn to files only (savefig)",
    "skimage": "image processing: thresholds, labelling and measuring parts, masks (scikit-image)",
    "sklearn": "clustering, PCA, outliers (scikit-learn)",
    "tifffile": "reading .tif movies and gain references",
    "emtable": "reading and writing STAR files of other programs (emtable.Table); never the inputs, which are CSV",
}


def _installed(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


# The ones this server has, checked once when the API starts
LIBRARIES = tuple(name for name in CANDIDATES if _installed(name))
# A text of the script that names a column (_defocusU, _ctfModel._defocusU)
COLUMN_NAME = re.compile(r"^_[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*$")
# Columns of the metadata table that the script's CSV does not have, and the ones it adds
NOT_IN_CSV = ("enabled", "stack")
ADDED_3D = ("x_px", "y_px", "z_px")
# Sets whose items are tilt series (or their CTFs): the script also reads their tilt images, whose columns the
# metadata table of the set does not list
SERIES_TYPES = ("TiltSeries", "CTFTomoSeries")

CONTRACT = ("The script runs in a folder of its own, with the variable inputs (also in inputs.json there): a list "
            "(empty for something made from nothing, e.g. a spherical mask: then give samplingRate) "
            "in the order given, one entry per input with \"protocolId\", \"output\" and \"type\" (its class, "
            "e.g. Volume, SetOfCTFs). A set has \"count\", \"samplingRate\" if any, and \"file\": a CSV, one row "
            "per item, with the column id and the item's values by their names (as protocol_details or the "
            "metadata schema show them, e.g. _defocusU, _ctfModel._defocusU, _index, _filename; files are whole "
            "paths), listed in \"columns\". 3D coordinates keep _x, _y, _z (from the tomogram's centre) and add "
            "x_px, y_px, z_px: pixels from the tomogram's corner, as mrcfile indexes it; use those to cut or to "
            "look near the edges. Subtomograms have their own values (_filename, their alignment...) and, when "
            "they have one, their coordinate's (as _coordinate._x and also as _x, _y, _z, x_px...). Tilt series "
            "(and CTFs of tilt series): rows(N) gives one row per series (tsId, size...); tilts(N) one per tilt "
            "image (or tilt's CTF) with tsId, seriesId (its series' id), id, enabled and its values (e.g. "
            "_tiltAngle, _acqOrder), listed in \"tiltsColumns\". Anything else has its values by their names, \"file\" and \"index\" "
            "if it has a file, and \"samplingRate\" if any. It writes its results in output/: volume.mrc becomes "
            "the protocol's output volume (pixel size of the first input that has one); mask.mrc becomes its "
            "output mask (values 0 to 1 with a soft edge if wanted, that protocols taking a mask accept: a 2D mask "
            "when it is one image, e.g. a circle; a 3D one for a volume, e.g. a sphere); write maps with "
            "'with mrcfile.new(\"output/x.mrc\", overwrite=True) as handle: handle.set_data(array.astype("
            "numpy.float32))' and never set their pixel size (the protocol gives it to its outputs); "
            "any other .mrc there "
            "becomes its output set of volumes (several maps, in the order of their names); result.txt is shown in "
            "its summary; .png or .jpg plots there are shown in the summary as images (in the order of their "
            "names); output/tomograms/<tsId>.mrc, a map made from the input tomogram with that tsId (filtered, "
            "denoised...), becomes outputTomograms, a set of tomograms that keeps each one's tsId and acquisition; "
            "output/tomomasks/<tsId>.mrc, a segmentation of that tomogram (0 to 1), becomes outputTomoMasks; "
            "use those, not volume.mrc, for tomograms; keep_N.txt, the ids (one per line, the CSV's id column) of the items of input N (from 1, a "
            "set) to keep, becomes the output outputSubsetN: a set of the same kind with those items as they are "
            "(classes with their own items). Besides Python's own modules it can import only: " + "; ".join(
                "%s: %s" % (name, CANDIDATES[name]) for name in LIBRARIES) + "; there is no network and it can write only in its own folder. Read a set's "
            "items with rows(N) (N from 0, like inputs): one dict per item by column name, numbers already as "
            "numbers; never by position, by splitting lines, nor with emtable (the file is a CSV, not STAR). Use only the columns its input has (an error "
            "lists them).")


def _isStandard(name: str) -> bool:
    """Whether name is one of Python's own modules (not one installed on top)."""
    try:
        spec = importlib.util.find_spec(name)
    except (ImportError, ValueError):
        return False
    if spec is None:
        return False
    if spec.origin in ("built-in", "frozen"):
        return True
    places = [spec.origin] if spec.origin else list(spec.submodule_search_locations or [])
    standard = sysconfig.get_paths()["stdlib"]
    return bool(places) and all(str(place).startswith(standard) and "site-packages" not in str(place)
                                for place in places)


def checkImports(code: str) -> None:
    """ProposalError naming the modules the script imports that it cannot use."""
    names = set()
    for node in ast.walk(ast.parse(code)):
        if isinstance(node, ast.Import):
            names.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
            names.add(node.module.split(".")[0])
    refused = sorted(name for name in names if name not in LIBRARIES and not _isStandard(name))
    if refused:
        raise ProposalError("The script imports %s, which it cannot use here: only %s and Python's own modules "
                            "(read the CSV files with csv or numpy). Write it again without %s." % (
                                ", ".join(refused), ", ".join(LIBRARIES), "them" if len(refused) > 1 else "it"))


# Modules a script often uses by these names: one used without being imported fails when it runs
USUAL_NAMES = {"np": "import numpy as np", "numpy": "import numpy", "mrcfile": "import mrcfile",
               "plt": "import matplotlib.pyplot as plt", "matplotlib": "import matplotlib", "scipy": "import scipy",
               "ndimage": "from scipy import ndimage", "os": "import os", "json": "import json", "csv": "import csv",
               "math": "import math", "glob": "import glob", "re": "import re", "shutil": "import shutil",
               "skimage": "import skimage", "tifffile": "import tifffile"}


def checkUndefinedModules(code: str) -> None:
    """ProposalError naming the usual modules the script uses without importing them (e.g. mrcfile.open with no
    import mrcfile): it would fail as soon as it runs."""
    tree = ast.parse(code)
    bound = set()
    used = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            bound.update((alias.asname or alias.name).split(".")[0] for alias in node.names)
        elif isinstance(node, ast.Name):
            (used if isinstance(node.ctx, ast.Load) else bound).add(node.id)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bound.add(node.name)
        elif isinstance(node, ast.arg):
            bound.add(node.arg)
    missing = sorted(name for name in used - bound if name in USUAL_NAMES)
    if missing:
        raise ProposalError("The script uses %s without importing %s: add %s. Write it again." % (
            ", ".join(missing), "them" if len(missing) > 1 else "it",
            "; ".join(USUAL_NAMES[name] for name in missing)))


def checkInputsReadAsCsv(code: str) -> None:
    """ProposalError when the script reads an input's file as a STAR file (emtable): it is a CSV, read with rows(N)."""
    for node in ast.walk(ast.parse(code)):
        if not isinstance(node, ast.Call):
            continue
        function = node.func
        name = function.attr if isinstance(function, ast.Attribute) else getattr(function, "id", "")
        owner = getattr(function.value, "id", "") if isinstance(function, ast.Attribute) else ""
        if name != "Table" and owner != "emtable":
            continue
        arguments = list(node.args) + [keyword.value for keyword in node.keywords]
        if any(isinstance(inner, ast.Name) and inner.id == "inputs" for argument in arguments
               for inner in ast.walk(argument)):
            raise ProposalError("Line %s reads an input's file with emtable, as a STAR file: it is a CSV. Read a "
                                "set's items with rows(N) (one dict per item by column name). Write it again."
                                % node.lineno)


def checkMrcfileUse(code: str) -> None:
    """ProposalError for a pixel size set as mrcfile has no way to (handle.voxel_size.set(...))."""
    for node in ast.walk(ast.parse(code)):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "set"
                and isinstance(node.func.value, ast.Attribute) and node.func.value.attr == "voxel_size"):
            raise ProposalError("Line %s calls voxel_size.set(), which mrcfile does not have: leave the pixel size "
                                "out (the protocol gives it to its outputs). Write it again." % node.lineno)


def checkNewLines(code: str) -> None:
    """ProposalError when a text of the script has a backslash and an n written where a new line was meant (the
    script escaped twice), which would write them as they are."""
    for node in ast.walk(ast.parse(code)):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and "\\n" in node.value:
            raise ProposalError("Line %s of the script writes a backslash and an n, not a new line: write \\n "
                                "once in the text (not \\\\n). Write it again." % node.lineno)


def checkColumns(code: str, inputs: List[Dict[str, Any]]) -> None:
    """ProposalError when the script names a column no input has (only when every input is a set whose columns
    are known: anything else has values the check cannot know)."""
    if not inputs or any(not item.get("columns") for item in inputs):
        return
    known = {column for item in inputs for column in item["columns"]}
    named = {node.value for node in ast.walk(ast.parse(code))
             if isinstance(node, ast.Constant) and isinstance(node.value, str) and COLUMN_NAME.match(node.value)}
    unknown = sorted(named - known)
    if unknown:
        raise ProposalError("The script reads %s, which no input has. %s. Write it again with those names." % (
            ", ".join(unknown), "; ".join("Input %d (%s) has: %s" % (number, item["type"], ", ".join(item["columns"]))
                                          for number, item in enumerate(inputs))))


def _columns(columns: Optional[List[str]]) -> Optional[List[str]]:
    """The CSV's columns from the metadata table's ones."""
    if not columns:
        return None
    names = [name for name in columns if name not in NOT_IN_CSV]
    # A subtomogram's coordinate comes also flat, as coordinates give it
    names += [name[len("_coordinate."):] for name in names if name.startswith("_coordinate.")]
    if "_x" in names and "_z" in names:
        names += list(ADDED_3D)
    return names


def _input(item: Dict[str, Any], protocolOf: Callable[[str], Optional[Dict[str, Any]]],
           outputsOf: Callable[[str], List[Dict[str, Any]]]) -> Dict[str, Any]:
    protocolId = str(item.get("protocolId") or "").strip().lstrip("#")
    protocol = protocolOf(protocolId) if protocolId else None
    if not protocol:
        raise ProposalError("There is no protocol %s in that project" % (protocolId or "(none given)"))
    if str(protocol.get("status") or "").lower() != FINISHED:
        raise ProposalError("Protocol %s has not finished; its outputs are not ready" % protocolId)
    outputs = {str(row["outputName"]): row for row in outputsOf(protocolId)}
    wanted = str(item.get("output") or "").strip()
    if wanted:
        if wanted not in outputs:
            raise ProposalError("Protocol %s has no output called %s%s" % (
                protocolId, wanted, (" (it has: %s)" % ", ".join(outputs)) if outputs else ""))
    elif len(outputs) == 1:
        wanted = next(iter(outputs))
    elif not outputs:
        raise ProposalError("Protocol %s has no outputs" % protocolId)
    else:
        raise ProposalError("Which output of protocol %s? It has: %s" % (protocolId, ", ".join(outputs)))
    row = outputs[wanted]
    return {"protocolId": protocolId, "protocolLabel": str(protocol.get("label") or protocol.get("className") or ""),
            "output": wanted, "type": str(row.get("setClassName") or ""),
            "size": int(row["size"]) if row.get("size") is not None else None}


def plan(inputs: Any, script: Any, operation: Any, title: Any, canRun: bool,
         protocolOf: Callable[[str], Optional[Dict[str, Any]]],
         outputsOf: Callable[[str], List[Dict[str, Any]]],
         columnsOf: Optional[Callable[[str, str], Optional[List[str]]]] = None,
         samplingRate: Any = None) -> Dict[str, Any]:
    """The operation checked as the project is now, or ProposalError saying what is wrong. samplingRate: the pixel
    size of the maps it writes; needed with no inputs (something made from nothing, e.g. a spherical mask)."""
    if not canRun:
        raise ProposalError("Custom operations need the %s permission; an administrator gives it" % PERMISSION)
    code = str(script or "")
    if not code.strip():
        raise ProposalError("The script is empty")
    if len(code) > MAX_SCRIPT:
        raise ProposalError("The script is too long (at most %d characters)" % MAX_SCRIPT)
    try:
        compile(code, "operation.py", "exec")
    except SyntaxError as error:
        raise ProposalError("The script has a syntax error in line %s: %s" % (error.lineno, error.msg))
    checkImports(code)
    checkUndefinedModules(code)
    checkInputsReadAsCsv(code)
    checkMrcfileUse(code)
    checkNewLines(code)
    words = " ".join(str(operation or "").split())
    if not words:
        raise ProposalError("Say in plain words what the operation does")
    rate = _pixelSize(samplingRate)
    if inputs in (None, ""):
        inputs = []
    if not isinstance(inputs, list):
        raise ProposalError("The inputs must be a list of outputs of the project")
    if not inputs and rate is None:
        raise ProposalError("Without inputs (something made from nothing), give the pixel size of what it makes "
                            "(samplingRate, in Å/px)")
    if len(inputs) > MAX_INPUTS:
        raise ProposalError("At most %d inputs" % MAX_INPUTS)
    checked = [_input(item if isinstance(item, dict) else {}, protocolOf, outputsOf) for item in inputs]
    refs = ["%s.%s" % (item["protocolId"], item["output"]) for item in checked]
    if len(set(refs)) != len(refs):
        raise ProposalError("The same output is given twice")
    for item in checked:
        if item["size"] is not None and columnsOf is not None and not any(
                kind in item["type"] for kind in SERIES_TYPES):
            item["columns"] = _columns(columnsOf(item["protocolId"], item["output"]))
    checkColumns(code, checked)
    name = " ".join(str(title or "").split())[:MAX_TITLE] or "custom operation"
    return {"title": name, "operation": words[:MAX_OPERATION], "script": code, "inputs": checked,
            "samplingRate": rate}


def _pixelSize(value: Any) -> Optional[float]:
    """A pixel size given (Å/px), checked; None when not given."""
    if value in (None, "", 0, "0"):
        return None
    try:
        rate = float(value)
    except (TypeError, ValueError):
        raise ProposalError("The pixel size takes a number in Å/px, not %r" % value)
    if not 0.05 <= rate <= 50:
        raise ProposalError("A pixel size of %s Å/px is out of 0.05–50" % value)
    return rate


def card(projectId: int, data: Dict[str, Any], reason: str) -> Dict[str, Any]:
    return {"kind": "action", "action": "custom", "projectId": int(projectId), "protocolId": "", "label": data["title"],
            "title": data["title"], "operation": data["operation"], "script": data["script"],
            "lines": len(data["script"].splitlines()), "inputs": data["inputs"],
            "samplingRate": data.get("samplingRate"), "reason": reason}


def workflowProtocol(data: Dict[str, Any], newId: int) -> Dict[str, Any]:
    """The operation as a one-protocol workflow, its inputs pointing to the project's outputs."""
    protocol = {"object.className": CLASS_NAME, "object.id": str(newId), "object.label": data["title"],
                "object.comment": data["operation"], "operation": data["operation"], "script": data["script"]}
    protocol["inputs"] = ["%s.%s" % (item["protocolId"], item["output"]) for item in data["inputs"]]
    if data.get("samplingRate"):
        protocol["samplingRate"] = data["samplingRate"]
    return protocol
