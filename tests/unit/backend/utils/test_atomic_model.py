import numpy as np
import pytest
from fastapi import HTTPException

from app.backend.utils.atomic_model import (
    AtomicModelError,
    backboneTrace,
    buildAtomicModelForMap,
    defaultMapOrigin,
    findBonds,
    mapVoxelMoveToAngstroms,
    readAtomicModel,
    toMapVoxels,
)


def pdbLine(serial, name, resName, chain, resSeq, x, y, z, element, record="ATOM"):
    return "%-6s%5d %-4s %3s %1s%4d    %8.3f%8.3f%8.3f%6.2f%6.2f          %2s" % (
        record, serial, name if len(name) == 4 else " " + name, resName, chain, resSeq, x, y, z, 1.0, 20.0, element)


# Two residues of chain A (bonded backbone), one far residue after a gap, a residue of chain B and a water
ATOMS = [
    ("N", "ALA", "A", 1, 0.0, 0.0, 0.0, "N"),
    ("CA", "ALA", "A", 1, 1.46, 0.0, 0.0, "C"),
    ("C", "ALA", "A", 1, 2.0, 1.4, 0.0, "C"),
    ("O", "ALA", "A", 1, 1.3, 2.4, 0.0, "O"),
    ("N", "GLY", "A", 2, 3.3, 1.5, 0.0, "N"),
    ("CA", "GLY", "A", 2, 4.0, 2.8, 0.0, "C"),
    ("CA", "GLY", "A", 9, 30.0, 2.8, 0.0, "C"),
    ("CA", "SER", "B", 1, 10.0, 10.0, 10.0, "C"),
]


@pytest.fixture
def pdbFile(tmp_path):
    lines = [pdbLine(i + 1, *atom) for i, atom in enumerate(ATOMS)]
    lines.append(pdbLine(len(ATOMS) + 1, "O", "HOH", "W", 1, 20.0, 20.0, 20.0, "O", record="HETATM"))
    path = tmp_path / "model.pdb"
    path.write_text("\n".join(lines + ["END"]) + "\n")
    return str(path)


def test_ReadsTheAtomsAndChains(pdbFile):
    model = readAtomicModel(pdbFile)
    assert model["chains"] == ["A", "B", "W"]
    assert len(model["positions"]) == 9
    assert model["elements"][:4] == ["N", "C", "C", "O"]
    assert model["hetero"].tolist() == [False] * 8 + [True]


def test_BondsJoinOnlyCloseAtoms(pdbFile):
    model = readAtomicModel(pdbFile)
    bonds = {tuple(sorted(pair)) for pair in findBonds(model["positions"], model["elements"]).tolist()}
    assert {(0, 1), (1, 2), (2, 3), (2, 4), (4, 5)} <= bonds
    assert not any(6 in pair or 7 in pair or 8 in pair for pair in bonds)


def test_TheBackboneFollowsEachChainWithoutJumpingGaps(pdbFile):
    trace = backboneTrace(readAtomicModel(pdbFile)).tolist()
    assert trace == [[1, 5]]  # residue 9 is 26 Å away and chain B has a single CA


def test_AtomsArePlacedInTheMapVoxelsFromItsOrigin():
    voxels = toMapVoxels(np.array([[10.0, 20.0, 30.0]]), [-50.0, -50.0, -50.0], 2.0)
    assert voxels.tolist() == [[30.0, 35.0, 40.0]]
    assert defaultMapOrigin([100, 80, 60], 1.5) == [-75.0, -60.0, -45.0]


def test_BuildsWhatTheViewerDraws(pdbFile):
    result = buildAtomicModelForMap(pdbFile, [0.0, 0.0, 0.0], 1.0, [16, 16, 16])
    assert result["atomCount"] == 9
    assert result["positions"][:6] == pytest.approx([0, 0, 0, 1.46, 0, 0])
    assert result["backbone"] == [1, 5]
    assert len(result["bonds"]) % 2 == 0 and not result["bondsOmitted"]
    # The water at (20, 20, 20) and the far residue at x 30 are outside a 16 voxel box
    assert result["insideFraction"] == pytest.approx(7 / 9)
    assert result["bFactors"] == [20.0] * 9


def test_AFileThatIsNotAModelIsRefused(tmp_path):
    path = tmp_path / "empty.pdb"
    path.write_text("REMARK nothing here\nEND\n")
    with pytest.raises(AtomicModelError):
        readAtomicModel(str(path))


class FakeReader:
    def __init__(self, path, origin=None):
        self.path = path
        self.origin = origin
        self.lastSkipReason = None

    def getVolumeFile(self, volumeId):
        info = {"fileName": self.path, "samplingRate": 2.0}
        if self.origin is not None:
            info["originShifts"] = self.origin
        return info

    def _extractSamplingRate(self, props):
        return None


def serviceWithMap(monkeypatch, tmp_path, pdbFile, origin=None, stored="Runs/000003_Import/model.pdb"):
    import mrcfile
    from app.backend.api.services.project_service import ProjectService
    from app.backend.mapper import scipion_set_mapper
    from app.backend.utils.small_cache import SmallCache
    from app.backend.utils import atomic_model
    from app.backend.viewers import postgresql_path_resolver

    mapPath = str(tmp_path / "map.mrc")
    with mrcfile.new(mapPath) as handle:
        handle.set_data(np.zeros((10, 12, 14), dtype=np.float32))

    class FakeSetMapper:
        def __init__(self, db):
            pass

        def getProjectAtomicModelFile(self, projectId, protocolId, outputName, itemId):
            return stored

    class FakeResolver:
        def __init__(self, db, projectId):
            pass

        def resolveExistingPath(self, fileName):
            return pdbFile if fileName == "Runs/000003_Import/model.pdb" else None

    monkeypatch.setattr(scipion_set_mapper, "ScipionSetPostgresqlMapper", FakeSetMapper)
    monkeypatch.setattr(postgresql_path_resolver, "PostgresqlProjectPathResolver", FakeResolver)
    monkeypatch.setattr(atomic_model, "atomicModelCache", SmallCache(2))
    service = ProjectService.__new__(ProjectService)
    monkeypatch.setattr(service, "_getPostgresqlVolumeReaderIfAvailable",
                        lambda **kwargs: FakeReader(mapPath, origin), raising=False)
    mapper = type("Mapper", (), {"db": object()})()
    return service, mapper


def test_TheServicePlacesTheModelWithTheStoredOrigin(monkeypatch, tmp_path, pdbFile):
    service, mapper = serviceWithMap(monkeypatch, tmp_path, pdbFile, origin=[-2.0, -4.0, -6.0])
    result = service.getAtomicModelForVolume(mapper, 1, 5, "outputVolume", 0,
                                             {"protocolId": "3", "outputName": "outputPdb", "itemId": None})
    assert result["mapDims"] == [14, 12, 10]
    assert result["originStored"] is True
    assert result["positions"][:3] == pytest.approx([1.0, 2.0, 3.0])  # (0 - (-2)) / 2, ...


def test_TheServiceCentresAMapWithoutOrigin(monkeypatch, tmp_path, pdbFile):
    service, mapper = serviceWithMap(monkeypatch, tmp_path, pdbFile)
    result = service.getAtomicModelForVolume(mapper, 1, 5, "outputVolume", 0,
                                             {"protocolId": "3", "outputName": "outputPdb", "itemId": ""})
    assert result["originStored"] is False
    assert result["positions"][:3] == pytest.approx([7.0, 6.0, 5.0])  # the box centre


def test_TheServiceSaysWhenTheModelFileIsMissing(monkeypatch, tmp_path, pdbFile):
    service, mapper = serviceWithMap(monkeypatch, tmp_path, pdbFile, stored="Runs/gone.pdb")
    with pytest.raises(HTTPException) as missing:
        service.getAtomicModelForVolume(mapper, 1, 5, "outputVolume", 0,
                                        {"protocolId": "3", "outputName": "outputPdb", "itemId": None})
    assert missing.value.status_code == 404


def serviceForOutput(monkeypatch, pdbFile, rows, maps=None):
    from app.backend.api.services.project_service import ProjectService
    from app.backend.mapper import scipion_set_mapper
    from app.backend.utils import atomic_model
    from app.backend.utils.small_cache import SmallCache
    from app.backend.viewers import postgresql_path_resolver

    class FakeSetMapper:
        def __init__(self, db):
            pass

        def listOutputAtomicModels(self, projectId, protocolId, outputName):
            return rows

        def findProjectVolumeOutputByFile(self, projectId, fileName):
            return (maps or {}).get(fileName)

    class FakeResolver:
        def __init__(self, db, projectId):
            pass

        def resolveExistingPath(self, fileName):
            return pdbFile if fileName and fileName.endswith(".pdb") else None

    monkeypatch.setattr(scipion_set_mapper, "ScipionSetPostgresqlMapper", FakeSetMapper)
    monkeypatch.setattr(postgresql_path_resolver, "PostgresqlProjectPathResolver", FakeResolver)
    monkeypatch.setattr(atomic_model, "atomicModelCache", SmallCache(2))
    return ProjectService.__new__(ProjectService), type("Mapper", (), {"db": object()})()


def test_AModelAloneIsFramedOnItsOwnCentreAndBringsItsMap(monkeypatch, pdbFile):
    rows = [{"itemId": None, "fileName": "Runs/000219_ProtImportPdb/extra/model.pdb",
             "volumeFileName": "Runs/000218_ProtImportVolumes/extra/map.mrc"}]
    service, mapper = serviceForOutput(monkeypatch, pdbFile, rows, {
        "Runs/000218_ProtImportVolumes/extra/map.mrc": {"protocolId": 218, "outputName": "outputVolume"}})

    result = service.getAtomicModelAlone(mapper, 7, "219", "outputPdb")
    assert result["atomCount"] == 9 and result["samplingRate"] == 1.0
    assert result["positions"][:3] == pytest.approx([0, 0, 0])  # in Å, as in the file
    assert result["center"] == pytest.approx([15.0, 10.0, 10.0])
    assert result["radius"] > 15
    assert result["map"] == {"protocolId": "218", "outputName": "outputVolume"}
    assert result["fileName"] == "model.pdb"


def test_ChoosesTheItemOfASetOfModels(monkeypatch, pdbFile):
    rows = [{"itemId": 1, "fileName": "a.cif", "volumeFileName": None},
            {"itemId": 2, "fileName": "b.pdb", "volumeFileName": None}]
    service, mapper = serviceForOutput(monkeypatch, pdbFile, rows)

    assert service.listOutputAtomicModels(mapper, 7, "220", "outputAtomStructs") == [
        {"itemId": "1", "fileName": "a.cif", "hasMap": False},
        {"itemId": "2", "fileName": "b.pdb", "hasMap": False},
    ]
    second = service.getAtomicModelAlone(mapper, 7, "220", "outputAtomStructs", "2")
    assert second["itemId"] == "2" and second["map"] is None
    with pytest.raises(HTTPException) as missing:
        service.getAtomicModelAlone(mapper, 7, "220", "outputAtomStructs", "1")  # a.cif cannot be found
    assert missing.value.status_code == 404


def _rotationAbout(axis, angle):
    axis = np.asarray(axis, dtype=float) / np.linalg.norm(axis)
    k = np.array([[0, -axis[2], axis[1]], [axis[2], 0, -axis[0]], [-axis[1], axis[0], 0]])
    return np.eye(3) + np.sin(angle) * k + (1 - np.cos(angle)) * k @ k


def test_AMoveInTheMapVoxelsIsTheSameMoveInAngstroms():
    origin, sampling = [-10.0, 4.0, 7.5], 1.3
    rotation = _rotationAbout([1, 2, 3], 0.7)
    translation = [2.0, -3.0, 0.5]
    atoms = np.array([[1.0, 2.0, 3.0], [-4.0, 0.0, 12.0], [30.0, -7.0, 2.0]])

    voxels = toMapVoxels(atoms, origin, sampling)
    movedVoxels = voxels @ rotation.T + translation
    rotationA, translationA = mapVoxelMoveToAngstroms(rotation.ravel().tolist(), translation, origin, sampling)
    movedAtoms = atoms @ rotationA.T + translationA
    assert toMapVoxels(movedAtoms, origin, sampling) == pytest.approx(movedVoxels)


def test_AMoveThatIsNotARotationIsRefused():
    with pytest.raises(ValueError):
        mapVoxelMoveToAngstroms(np.diag([2.0, 1.0, 1.0]), [0, 0, 0], [0, 0, 0], 1.0)
    with pytest.raises(ValueError):
        mapVoxelMoveToAngstroms(np.diag([-1.0, 1.0, 1.0]), [0, 0, 0], [0, 0, 0], 1.0)
    with pytest.raises(ValueError):
        mapVoxelMoveToAngstroms(np.eye(3), [0, 0], [0, 0, 0], 1.0)


def test_SavingAFitLaunchesANewRunLinkedToTheModelAndTheMap(monkeypatch, tmp_path, pdbFile):
    from pyworkflow.object import Pointer, Set, String

    service, mapper = serviceWithMap(monkeypatch, tmp_path, pdbFile, origin=[-2.0, -4.0, -6.0])
    modelSet, singleMap = Set(), String("map")
    contexts = {("3", "outputAtomStructs"): {"output": modelSet, "parentProtocolId": 3},
                (5, "outputVolume"): {"output": singleMap, "parentProtocolId": 5}}
    monkeypatch.setattr(service, "_resolveMetadataActionInputContext",
                        lambda **kwargs: contexts[(kwargs["protocolId"], kwargs["outputName"])], raising=False)

    class FakeRun:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            self.inputStructure, self.inputVolume = Pointer(), Pointer()

    class FakeProject:
        def newProtocol(self, cls, **kwargs):
            assert cls.__name__ == "ProtFitAtomStructByHand"
            return FakeRun(**kwargs)

    launched = {}
    service.currentProject = FakeProject()
    monkeypatch.setattr(service, "_launchBatchProtocol",
                        lambda mapper, projectId, run, params, user: launched.update(run=run, params=params)
                        or {"protocolId": "9"}, raising=False)

    result = service.saveAtomicModelFit(
        mapper, 1, 5, "outputVolume", 0, {"protocolId": "3", "outputName": "outputAtomStructs", "itemId": "4"},
        [0, -1, 0, 1, 0, 0, 0, 0, 1], [1.0, 0.0, 0.0], "  my fit ", {"id": 7})

    assert result == {"protocolId": "9"}
    assert launched["params"] == {"inputStructure": "3.outputAtomStructs.4", "inputVolume": "5.outputVolume"}
    run = launched["run"]
    assert run.kwargs["label"] == "my fit"
    assert [float(v) for v in run.kwargs["rotation"].split()] == [0, -1, 0, 1, 0, 0, 0, 0, 1]
    # t' = 2 * (1, 0, 0) + origin - R origin, origin (-2, -4, -6): R origin = (4, -2, -6)
    assert [float(v) for v in run.kwargs["translation"].split()] == pytest.approx([-4.0, -2.0, 0.0])
    assert run.inputStructure.getExtended() == "4"
    assert not run.inputVolume.hasExtended()


def test_SavingAFitSendsTheChainsMovedOnTheirOwnInAngstroms(monkeypatch, tmp_path, pdbFile):
    import json
    from pyworkflow.object import Pointer, String

    service, mapper = serviceWithMap(monkeypatch, tmp_path, pdbFile, origin=[-2.0, -4.0, -6.0])
    monkeypatch.setattr(service, "_resolveMetadataActionInputContext",
                        lambda **kwargs: {"output": String("x"), "parentProtocolId": 3}, raising=False)

    class FakeRun:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            self.inputStructure, self.inputVolume = Pointer(), Pointer()

    service.currentProject = type("P", (), {"newProtocol": lambda self, cls, **kwargs: FakeRun(**kwargs)})()
    launched = {}
    monkeypatch.setattr(service, "_launchBatchProtocol",
                        lambda mapper, projectId, run, params, user: launched.update(run=run) or {}, raising=False)
    identity = [1, 0, 0, 0, 1, 0, 0, 0, 1]
    service.saveAtomicModelFit(mapper, 1, 5, "outputVolume", 0,
                               {"protocolId": "3", "outputName": "outputPdb", "itemId": None},
                               identity, [0, 0, 0], "", {"id": 7},
                               chainMoves={"B": (identity, [0.0, 0.0, 1.5])})
    run = launched["run"]
    assert [float(v) for v in run.kwargs["translation"].split()] == [0.0, 0.0, 0.0]
    # 1.5 voxels of 2 Å
    assert json.loads(run.kwargs["chainMoves"]) == {"B": identity + [0.0, 0.0, 3.0]}

    with pytest.raises(HTTPException):
        service.saveAtomicModelFit(mapper, 1, 5, "outputVolume", 0,
                                   {"protocolId": "3", "outputName": "outputPdb", "itemId": None},
                                   identity, [0, 0, 0], "", {"id": 7},
                                   chainMoves={"B": ([2, 0, 0, 0, 1, 0, 0, 0, 1], [0, 0, 0])})

    # Steps of parts, in order, each in Å
    service.saveAtomicModelFit(mapper, 1, 5, "outputVolume", 0,
                               {"protocolId": "3", "outputName": "outputPdb", "itemId": None},
                               identity, [0, 0, 0], "", {"id": 7},
                               steps=[{"chain": "A", "first": 3, "last": 9, "hinge": None, "side": None,
                                       "rotation": identity, "translation": [1.0, 0.0, 0.0]},
                                      {"chain": "A", "first": None, "last": None, "hinge": 12, "side": "after",
                                       "rotation": identity, "translation": [0.0, 0.5, 0.0]}])
    assert json.loads(launched["run"].kwargs["moveSteps"]) == [
        {"chain": "A", "first": 3, "last": 9, "move": identity + [2.0, 0.0, 0.0]},
        {"chain": "A", "hinge": 12, "side": "after", "move": identity + [0.0, 1.0, 0.0]},
    ]
    for wrong in ({"first": 3, "last": 9}, {"chain": "A", "first": 3}, {"chain": "A", "hinge": 3}):
        with pytest.raises(HTTPException):
            service.saveAtomicModelFit(mapper, 1, 5, "outputVolume", 0,
                                       {"protocolId": "3", "outputName": "outputPdb", "itemId": None},
                                       identity, [0, 0, 0], "", {"id": 7},
                                       steps=[{**wrong, "rotation": identity, "translation": [0, 0, 0]}])


def test_SavingAFitRefusesAMoveThatIsNotARotation(monkeypatch, tmp_path, pdbFile):
    service, mapper = serviceWithMap(monkeypatch, tmp_path, pdbFile)
    with pytest.raises(HTTPException) as refused:
        service.saveAtomicModelFit(mapper, 1, 5, "outputVolume", 0,
                                   {"protocolId": "3", "outputName": "outputPdb", "itemId": None},
                                   [2, 0, 0, 0, 1, 0, 0, 0, 1], [0, 0, 0], "", {"id": 7})
    assert refused.value.status_code == 422


def test_FittingToTheMapReadsTheModelReplaysTheMovesAndTellsTheScores(monkeypatch, tmp_path, pdbFile):
    service, mapper = serviceWithMap(monkeypatch, tmp_path, pdbFile, origin=[-2.0, -4.0, -6.0])
    identity = [1, 0, 0, 0, 1, 0, 0, 0, 1]
    result = service.fitAtomicModelToMap(
        mapper, 1, 5, "outputVolume", 0, {"protocolId": "3", "outputName": "outputPdb", "itemId": None},
        [{"chain": None, "rotation": identity, "translation": [1.0, 0.0, 0.0]}], {}, level=0.5)
    # An empty map: nothing better to go to
    assert result["rotation"] == pytest.approx(identity)
    assert result["translation"] == pytest.approx([0, 0, 0])
    assert result["before"] == result["after"]
    assert result["atoms"] > 0 and result["shiftAngstrom"] == pytest.approx(0)

    with pytest.raises(HTTPException) as wrong:
        service.fitAtomicModelToMap(mapper, 1, 5, "outputVolume", 0,
                                    {"protocolId": "3", "outputName": "outputPdb", "itemId": None},
                                    [], {"chain": "Z"})
    assert wrong.value.status_code == 422
