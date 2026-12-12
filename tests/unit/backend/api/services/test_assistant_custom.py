import pytest

from app.backend.api.services import assistant_custom
from app.backend.api.services.assistant_actions import ProposalError

ROWS = {"45": {"protocolId": "45", "label": "refine", "status": "finished"},
        "46": {"protocolId": "46", "label": "ctffind", "status": "finished"},
        "47": {"protocolId": "47", "label": "running one", "status": "running"},
        "48": {"protocolId": "48", "label": "nothing", "status": "finished"}}
OUTPUTS = {"45": [{"outputName": "outputVolume", "setClassName": "Volume", "size": None},
                  {"outputName": "outputParticles", "setClassName": "SetOfParticles", "size": 1200}],
           "46": [{"outputName": "outputCTF", "setClassName": "SetOfCTF", "size": 300}],
           "47": [{"outputName": "outputVolume", "setClassName": "Volume"}]}
SCRIPT = "print('ok')\n"


def _plan(inputs, script=SCRIPT, operation="Does it", canRun=True, title="Op"):
    return assistant_custom.plan(inputs, script, operation, title, canRun, ROWS.get, lambda pid: OUTPUTS.get(pid, []))


def test_AnyOutputsInTheOrderGivenBecomeOneListOfPointers():
    data = _plan([{"protocolId": "#46"}, {"protocolId": "45", "output": "outputVolume"},
                  {"protocolId": "45", "output": "outputParticles"}])
    assert [(item["output"], item["type"], item["size"]) for item in data["inputs"]] == [
        ("outputCTF", "SetOfCTF", 300), ("outputVolume", "Volume", None), ("outputParticles", "SetOfParticles", 1200)]
    protocol = assistant_custom.workflowProtocol(data, 100060)
    assert protocol["object.className"] == "ProtCustomOperation" and protocol["object.id"] == "100060"
    assert protocol["inputs"] == ["46.outputCTF", "45.outputVolume", "45.outputParticles"]
    card = assistant_custom.card(7, data, "because")
    assert card["action"] == "custom" and card["lines"] == 1 and card["label"] == "Op"


@pytest.mark.parametrize("inputs, message", [
    ([], "give the pixel size"),
    ([{"protocolId": "99"}], "no protocol 99"),
    ([{"protocolId": "47"}], "has not finished"),
    ([{"protocolId": "45"}], "protocol 45. It has: outputVolume, outputParticles"),
    ([{"protocolId": "45", "output": "outputMask"}], "no output called outputMask"),
    ([{"protocolId": "48"}], "has no outputs"),
    ([{"protocolId": "46"}, {"protocolId": "46", "output": "outputCTF"}], "same output is given twice"),
    ([{"protocolId": "46"}] * 11, "At most 10"),
])
def test_WrongInputsAreSaid(inputs, message):
    with pytest.raises(ProposalError, match=message):
        _plan(inputs)


def test_TheScriptAndThePermissionAreChecked():
    ctf = [{"protocolId": "46"}]
    with pytest.raises(ProposalError, match="protocols.customCode"):
        _plan(ctf, canRun=False)
    with pytest.raises(ProposalError, match="empty"):
        _plan(ctf, script="  \n")
    with pytest.raises(ProposalError, match="syntax error in line 2"):
        _plan(ctf, script="x = 1\nif x print(x)\n")
    with pytest.raises(ProposalError, match="plain words"):
        _plan(ctf, operation=" ")
    with pytest.raises(ProposalError, match="too long"):
        _plan(ctf, script="x = 1\n" * 5000)


def test_OnlyTheLibrariesThereAndPythonsOwnModulesMayBeImported():
    ctf = [{"protocolId": "46"}]
    allowed = ("import csv, json, os.path\nfrom collections import Counter\nimport numpy as np\n"
               "from scipy import ndimage\nimport mrcfile\nimport matplotlib.pyplot as plt\n")
    assert _plan(ctf, script=allowed)["script"] == allowed
    with pytest.raises(ProposalError, match="imports pandas, which it cannot use"):
        _plan(ctf, script="import numpy\nimport pandas as pd\n")
    with pytest.raises(ProposalError, match="imports nosuchmodule, torch"):
        _plan(ctf, script="from torch import nn\nimport nosuchmodule\n")


def test_ANewLineWrittenAsABackslashAndAnNIsSentBack():
    ctf = [{"protocolId": "46"}]
    good = "open('output/keep_1.txt', 'w').write('\\n'.join(['16', '17']) + '\\n')\n"
    assert _plan(ctf, script=good)["script"] == good
    twice = "ids = [16, 17]\nopen('output/keep_1.txt', 'w').write('\\\\n'.join(map(str, ids)))\n"
    with pytest.raises(ProposalError, match="Line 2 of the script writes a backslash and an n"):
        _plan(ctf, script=twice)
    inFString = "x = 3\nprint(f'mean {x}\\\\n')\n"
    with pytest.raises(ProposalError, match="Line 2"):
        _plan(ctf, script=inFString)


CTF_COLUMNS = ["id", "enabled", "_defocusU", "_defocusV", "_astigmatism", "_resolution", "_micObj._filename"]


def test_TheColumnsOfEachSetAreGivenAndTheScriptMayOnlyNameThose():
    columnsOf = lambda pid, output: CTF_COLUMNS if output == "outputCTF" else None  # noqa: E731
    good = ("keep = [row['id'] for row in rows(0) if row['_defocusU'] < 15000 and row['_astigmatism'] < 44]\n"
            "open('output/keep_1.txt', 'w').write('\\n'.join(map(str, keep)))\n")
    data = assistant_custom.plan([{"protocolId": "46"}], good, "Keeps some", "Op", True, ROWS.get,
                                 lambda pid: OUTPUTS.get(pid, []), columnsOf)
    assert data["inputs"][0]["columns"] == ["id", "_defocusU", "_defocusV", "_astigmatism", "_resolution",
                                            "_micObj._filename"]
    wrong = "keep = [row['id'] for row in rows(0) if row['_defocus_u'] < 15000]\n"
    with pytest.raises(ProposalError, match="reads _defocus_u, which no input has. Input 0 \\(SetOfCTF\\) has: id, "
                                            "_defocusU"):
        assistant_custom.plan([{"protocolId": "46"}], wrong, "x", "Op", True, ROWS.get,
                              lambda pid: OUTPUTS.get(pid, []), columnsOf)
    # With an input whose values are not known (a volume), nothing is checked
    mixed = assistant_custom.plan([{"protocolId": "46"}, {"protocolId": "45", "output": "outputVolume"}], wrong,
                                  "x", "Op", True, ROWS.get, lambda pid: OUTPUTS.get(pid, []), columnsOf)
    assert mixed["inputs"][1].get("columns") is None


def test_3DCoordinatesGetTheirCornerColumns():
    assert assistant_custom._columns(["id", "_x", "_y", "_z", "_tomoId"])[-3:] == ["x_px", "y_px", "z_px"]


def test_OnlyTheCandidatesThisServerHasAreOffered(monkeypatch):
    ctf = [{"protocolId": "46"}]
    script = "from skimage import measure\nfrom sklearn.cluster import KMeans\nimport tifffile\nimport emtable\n"
    monkeypatch.setattr(assistant_custom, "LIBRARIES", tuple(assistant_custom.CANDIDATES))
    assert _plan(ctf, script=script)["script"] == script
    # A server without scikit-learn: it is refused, as anything else not there
    monkeypatch.setattr(assistant_custom, "LIBRARIES", ("numpy", "scipy", "mrcfile", "matplotlib", "skimage"))
    with pytest.raises(ProposalError, match="imports emtable, sklearn, tifffile"):
        _plan(ctf, script=script)
    assert assistant_custom._installed("numpy") and not assistant_custom._installed("nosuchlibrary")


def test_SomethingMadeFromNothingNeedsItsPixelSize():
    data = assistant_custom.plan([], SCRIPT, "A sphere", "Sphere", True, ROWS.get, lambda pid: [], samplingRate="0.70")
    assert data["inputs"] == [] and data["samplingRate"] == 0.7
    protocol = assistant_custom.workflowProtocol(data, 1060)
    assert protocol["inputs"] == [] and protocol["samplingRate"] == 0.7
    assert assistant_custom.card(7, data, "")["samplingRate"] == 0.7
    with pytest.raises(ProposalError, match="out of"):
        assistant_custom.plan([], SCRIPT, "A sphere", "Sphere", True, ROWS.get, lambda pid: [], samplingRate=700)
    # With inputs, none given: the inputs' own
    assert _plan([{"protocolId": "46"}])["samplingRate"] is None


def test_AModuleUsedWithoutItsImportIsSaid():
    script = "import numpy as np\nwith mrcfile.open(inputs[0]['file']) as handle:\n    data = np.mean(handle.data)\n"
    with pytest.raises(ProposalError, match="uses mrcfile without importing it: add import mrcfile"):
        _plan([{"protocolId": "46"}], script=script)
    # Imported, or a name of its own: fine
    assistant_custom.checkUndefinedModules("import mrcfile as m\nos = 1\nprint(m.open, os)\n")
    assistant_custom.checkUndefinedModules("def f(np):\n    return np\n")


def test_AnInputIsNotReadAsAStarFile():
    script = ("import emtable\n"
              "table = emtable.Table(fileName=inputs[0].file, tableName='objects')\n")
    with pytest.raises(ProposalError, match="Line 2 reads an input's file with emtable"):
        _plan([{"protocolId": "46"}], script=script)
    # A STAR file of its own is fine
    assistant_custom.checkInputsReadAsCsv("import emtable\nt = emtable.Table(fileName='/data/run_data.star')\n")


def test_APixelSizeSetAsMrcfileCannotIsSaid():
    script = ("import mrcfile\nimport numpy as np\n"
              "with mrcfile.new('output/mask.mrc', overwrite=True) as mrc:\n"
              "    mrc.set_data(np.zeros((4, 4), dtype=np.float32))\n    mrc.voxel_size.set(0.79)\n")
    with pytest.raises(ProposalError, match="Line 5 calls voxel_size.set"):
        _plan([{"protocolId": "46"}], script=script)
    assistant_custom.checkMrcfileUse("import mrcfile\nwith mrcfile.new('a.mrc') as m:\n    m.voxel_size = 0.79\n")


def test_SubtomogramsGetTheirCoordinateFlatToo():
    names = assistant_custom._columns(["id", "_filename", "_coordinate._x", "_coordinate._y", "_coordinate._z"])
    assert {"_coordinate._x", "_x", "_y", "_z", "x_px", "y_px", "z_px"} <= set(names)


def test_TheTiltImagesOfTiltSeriesAreNotCheckedByTheSetsColumns():
    rows = dict(ROWS, **{"50": {"protocolId": "50", "label": "import ts", "status": "finished"}})
    outputs = dict(OUTPUTS, **{"50": [{"outputName": "outputTiltSeries", "setClassName": "SetOfTiltSeries",
                                       "size": 12}]})
    script = "angles = [tilt['_tiltAngle'] for tilt in tilts(0) if tilt['enabled']]\n"
    data = assistant_custom.plan([{"protocolId": "50"}], script, "x", "Op", True, rows.get,
                                 lambda pid: outputs.get(pid, []), lambda pid, output: ["id", "_tsId"])
    assert data["inputs"][0].get("columns") is None
    assert "tilts(N)" in assistant_custom.CONTRACT and "output/tomograms/<tsId>.mrc" in assistant_custom.CONTRACT
