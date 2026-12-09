import pytest

from app.backend.api.services import assistant_new_project as new
from app.backend.api.services.assistant_actions import ProposalError

FORM = ["filesPath", "filesPattern", "samplingRate", "voltage", "sphericalAberration", "amplitudeContrast",
        "dataStreaming", "importFrom"]
PROTOCOLS = [
    {"className": "ProtImportMovies", "label": "import movies", "params": [{"name": n} for n in FORM + [
        "dosePerFrame", "gainFile", "samplingRateMode"]]},
    {"className": "ProtImportParticles", "label": "import particles", "params": [{"name": n} for n in FORM]},
    {"className": "ProtImportTsMovies", "label": "import tilt-series movies", "params": [{"name": n} for n in FORM]},
    {"className": "ProtImportTs", "label": "import tilt-series", "params": [{"name": n} for n in FORM]},
    {"className": "ProtImportPdb", "label": "import atomic structure", "params": []},
]


def plan(name="p", folder="", data="", pattern="", given=None, streaming=False, browse=False):
    return new.plan(name, folder, data, pattern, given or {}, streaming, "", browse, PROTOCOLS)


@pytest.fixture
def folder(tmp_path, monkeypatch):
    monkeypatch.delenv("SCIPIONWEB_DATA_ROOTS", raising=False)
    data = tmp_path / "Images-Disc1" / "GridSquare_1" / "Data"
    data.mkdir(parents=True)
    for index in range(4):
        (data / ("FoilHole_%d_Fractions.tiff" % index)).write_text("x")
    (tmp_path / "particles.star").write_text("x")
    return tmp_path


def test_OnlyANameMakesAnEmptyProject():
    data = plan(name="Test-Krios 27")
    assert data == {"name": "Test-Krios 27", "importClass": None}
    assert new.card(data)["importClass"] is None


def test_AFolderWithoutSayingWhatDataIsRefused(folder):
    with pytest.raises(ProposalError):
        plan(folder=str(folder))


def test_TheImportIsPickedByTheDataSaid():
    assert plan(data="particles")["importClass"] == "ProtImportParticles"
    assert plan(data="tilt series movies")["importClass"] == "ProtImportTsMovies"
    assert plan(data="Tilt-Series")["importClass"] == "ProtImportTs"
    assert plan(data="importing the movies")["importClass"] == "ProtImportMovies"
    assert plan(data="a pdb")["importClass"] == "ProtImportPdb"
    with pytest.raises(ProposalError) as error:
        plan(data="spaceships")
    assert "import particles" not in str(error.value) and "particles" in str(error.value)


def test_AnImportWithoutFolderIsLeftForTheForm():
    data = plan(data="particles", given={"samplingRate": 1.1, "dosePerFrame": 2})
    protocol = new.importProtocol(data)
    assert protocol == {"object.className": "ProtImportParticles", "object.id": "1",
                        "object.label": "import particles", "dataStreaming": False, "samplingRate": 1.1}


def test_TheMoviesAreFoundInTheGridSquares(folder):
    data = plan(folder=str(folder), data="movies", given={"samplingRate": "0.83", "voltage": 300})
    assert data["files"]["pattern"] == "Images-Disc*/GridSquare_*/Data/*_Fractions.tiff"
    assert data["files"]["count"] == 4 and data["missing"] == []
    protocol = new.importProtocol(data)
    assert protocol["object.className"] == "ProtImportMovies" and protocol["samplingRate"] == 0.83
    assert protocol["filesPath"] == str(folder) and protocol["importFrom"] == 0
    assert protocol["samplingRateMode"] == 0


def test_ParticlesFromAStarFile(folder):
    data = plan(folder=str(folder), data="particles")
    assert data["files"]["pattern"] == "*.star"
    assert data["missing"] == ["Pixel size (Å)", "Voltage (kV)"]
    assert "importFrom" not in new.importProtocol(data)


def test_AnImportWithoutFolderInItsFormRefusesOne(folder):
    with pytest.raises(ProposalError):
        plan(folder=str(folder), data="atomic structure")


def test_ThePatternGivenMustFindFiles(folder):
    with pytest.raises(ProposalError):
        plan(folder=str(folder), data="movies", pattern="*.eer")
    with pytest.raises(ProposalError):
        plan(folder=str(folder), data="movies", pattern="../*.tiff")


def test_OnlyTheDataFoldersWithoutBrowsingTheServer(folder, monkeypatch, tmp_path_factory):
    other = tmp_path_factory.mktemp("allowed")
    monkeypatch.setenv("SCIPIONWEB_DATA_ROOTS", str(other))
    with pytest.raises(ProposalError) as error:
        plan(folder=str(folder), data="movies")
    assert "out of the folders" in str(error.value)
    assert plan(folder=str(folder), data="movies", browse=True)["files"]["count"] == 4


def test_ValuesOutOfRangeAreRefused(folder):
    with pytest.raises(ProposalError):
        plan(folder=str(folder), data="movies", given={"voltage": 3000})
    with pytest.raises(ProposalError):
        plan(folder="relative/path", data="movies")


def test_AnImportForAProjectThatExistsNeedsItsData(tmp_path, monkeypatch):
    from app.backend.api.services.assistant_actions import ProposalError

    monkeypatch.delenv("SCIPIONWEB_DATA_ROOTS", raising=False)
    protocols = [{"className": "ProtImportVolumes", "label": "import volumes",
                  "params": [{"name": "filesPath"}, {"name": "filesPattern"}, {"name": "samplingRate"}]}]
    (tmp_path / "ref.mrc").write_text("x")
    with pytest.raises(ProposalError, match="what data"):
        new.addPlan("", str(tmp_path), "", {}, False, "", False, protocols)
    data = new.addPlan("reference", str(tmp_path), "ref.mrc", {"samplingRate": 1.1}, False, "", False,
                               protocols)
    assert data["launchable"] is True and data["files"]["count"] == 1
    card = new.addCard(7, "Workflow_2D", data, "you asked")
    assert card["action"] == "addimport" and card["projectId"] == 7 and card["label"] == "Workflow_2D"
    assert card["launchable"] is True and card["values"] == [{"name": "samplingRate", "label": "Pixel size (Å)",
                                                              "value": 1.1}]
    # Without the pixel size: added for its form
    assert new.addPlan("volume", str(tmp_path), "ref.mrc", {}, False, "", False, protocols)["launchable"] \
        is False


# A template as materialized: the movies' import with the template's own values, then what follows it
WORKFLOW = [
    {"object.id": "1", "object.className": "ProtImportMovies", "object.label": "import movies",
     "filesPath": "/home/x/Movies", "filesPattern": "*.tiff", "samplingRate": 0.907, "voltage": 300,
     "dosePerFrame": 1.0, "dataStreaming": True},
    {"object.id": "2", "object.className": "ProtMotionCorr", "inputMovies": "1.outputMovies"},
    {"object.id": "3", "object.className": "ProtCryo2D", "object.label": "2D", "inputParticles": "2.outputMicrographs"},
]
TEMPLATE_ITEM = {"id": "WH:SPA", "name": "SPA streaming"}


def workflow(folder="", data="", pattern="", given=None, streaming=None, content=None):
    return new.workflowPlan("Krios", TEMPLATE_ITEM, content or WORKFLOW, data, folder, pattern, given or {},
                            streaming, "", False, PROTOCOLS)


def test_AWorkflowTakesTheFolderAndValuesSaidAndKeepsTheRest(folder):
    data = workflow(folder=str(folder), given={"samplingRate": 0.83}, streaming=False)
    # The template's *.tiff finds nothing at the top of the folder: the usual layouts are tried
    assert data["files"]["pattern"] == "Images-Disc*/GridSquare_*/Data/*_Fractions.tiff"
    assert data["importId"] == "1" and data["overrides"] == {
        "filesPath": str(folder), "filesPattern": "Images-Disc*/GridSquare_*/Data/*_Fractions.tiff",
        "importFrom": 0, "samplingRateMode": 0, "samplingRate": 0.83, "dataStreaming": False}
    assert data["kept"] == [{"name": "voltage", "label": "Voltage (kV)", "value": "300"},
                            {"name": "dosePerFrame", "label": "Dose per frame (e/Å²)", "value": "1.0"}]
    assert [(step["id"], step["stop"]) for step in data["steps"]] == [("1", False), ("2", False), ("3", True)]
    card = new.workflowCard(data, "why")
    assert card["action"] == "newproject" and card["workflow"]["templateName"] == "SPA streaming"
    assert card["values"] == [{"name": "samplingRate", "label": "Pixel size (Å)", "value": 0.83}]
    assert card["missing"] == [] and card["streaming"] is False


def test_AWorkflowWithNothingSaidKeepsAllTheTemplateHas():
    data = workflow()
    assert data["overrides"] == {} and data["importClass"] == "ProtImportMovies"
    assert [item["name"] for item in data["kept"]] == ["filesPath", "filesPattern", "samplingRate", "voltage",
                                                      "dosePerFrame", "dataStreaming"]
    assert data["kept"][-1]["value"] == "yes"


def test_AWorkflowUsesTheTemplatesPatternWhenItFindsFiles(folder):
    (folder / "a.tiff").write_text("x")
    data = workflow(folder=str(folder))
    assert data["overrides"]["filesPattern"] == "*.tiff" and "dataStreaming" not in data["overrides"]


def test_AWorkflowWithSeveralImportsAsksWhichData(folder):
    content = WORKFLOW + [{"object.id": "4", "object.className": "ProtImportParticles", "object.label": "parts"}]
    with pytest.raises(ProposalError) as error:
        workflow(folder=str(folder), content=content)
    assert "import movies, parts" in str(error.value)
    assert workflow(folder=str(folder), data="movies", content=content)["importId"] == "1"
    with pytest.raises(ProposalError):
        workflow(folder=str(folder), data="tilt-series")
