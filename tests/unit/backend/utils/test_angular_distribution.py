import json

import numpy as np
import pytest
from fastapi import HTTPException

from app.backend.api.services import angular_distribution_service as service
from app.backend.utils.angular_distribution import (
    countDirections,
    fibonacciSphere,
    parseMatrix,
    projectionDirection,
    regionCountForStep,
)

# A particle's stored transform (rot 150, tilt 50 in the classic plots) and the direction those plots draw for it
STORED = [[-0.279454, 0.694109, -0.663414, 0.0], [-0.923721, -0.005813, 0.383022, -0.0],
          [0.262003, 0.719846, 0.642788, 0.0], [0.0, 0.0, 0.0, 1.0]]
ROT, TILT = np.radians(150), np.radians(50)
CLASSIC_DIRECTION = [np.cos(ROT) * np.sin(TILT), np.sin(ROT) * np.sin(TILT), np.cos(TILT)]


def test_TheDirectionIsTheOneTheClassicPlotsDraw():
    direction = projectionDirection(parseMatrix(json.dumps(STORED)))
    assert direction == pytest.approx(CLASSIC_DIRECTION, abs=1e-5)


def test_ParseMatrixSkipsWhatIsNotARotation():
    assert parseMatrix(None) is None
    assert parseMatrix("not a matrix") is None
    assert parseMatrix("[1, 2, 3]") is None
    assert parseMatrix(json.dumps([[float("nan")] * 4] * 4)) is None
    assert parseMatrix(STORED).shape == (3, 3)


def test_TheSphereRegionsAreUnitVectorsCoveringBothPoles():
    centers = fibonacciSphere(500)
    assert centers.shape == (500, 3)
    assert np.linalg.norm(centers, axis=1) == pytest.approx(np.ones(500))
    assert centers[:, 2].max() > 0.99 and centers[:, 2].min() < -0.99
    assert abs(centers.mean(axis=0)).max() < 0.01
    assert regionCountForStep(5) == pytest.approx(1650, rel=0.01)
    assert regionCountForStep(0.1) == 20000


def test_CountsTheParticlesOfEachDirection():
    top = np.eye(4).tolist()  # seen from +z
    side = [[1, 0, 0, 0], [0, 0, -1, 0], [0, 1, 0, 0], [0, 0, 0, 1]]  # seen from -y
    result = countDirections([json.dumps(top)] * 3 + [json.dumps(side)] * 5 + [None, "bad"], regionCount=500)

    assert result["particleCount"] == 8
    assert result["skippedCount"] == 2
    assert result["maxCount"] == 5
    assert result["emptyRegionCount"] == 498
    byCount = dict(zip(result["counts"], result["directions"]))
    assert byCount[3] == pytest.approx([0, 0, 1], abs=0.1)
    assert byCount[5] == pytest.approx([0, -1, 0], abs=0.1)


class FakeSetMapper:
    def __init__(self, alignment="Projection", matrices=None):
        self.alignment = alignment
        self.matrices = matrices if matrices is not None else [json.dumps(STORED)] * 4
        self.reads = 0

    def getProtocolOutputSetVersion(self, projectId, protocolId, outputName):
        if outputName == "missing":
            return None
        return {"id": 41, "alignment": self.alignment, "updatedAt": "t1", "itemsUpdatedAt": "t2"}

    def iterStoredSetItemMatrices(self, setId):
        self.reads += 1
        return iter(self.matrices)

    def listProjectProjectionAlignedSets(self, projectId):
        return [{"protocolId": 12, "protocolLabel": "refine", "outputName": "outputParticles",
                 "className": "SetOfParticles", "size": 4}]


def test_TheServiceReadsTheParticlesOnceUntilTheSetChanges():
    mapper = FakeSetMapper()
    first = service.getAngularDistribution(mapper, 1, "12", "outputParticles", 300)
    second = service.getAngularDistribution(mapper, 1, "12", "outputParticles", 300)

    assert first["particleCount"] == 4 and first["protocolId"] == "12"
    assert second == first
    assert mapper.reads == 1


def test_TheServiceRefusesASetThatIsNotAlignedAsProjections():
    with pytest.raises(HTTPException) as notAligned:
        service.getAngularDistribution(FakeSetMapper(alignment="2D"), 1, "12", "outputParticles")
    assert notAligned.value.status_code == 422
    with pytest.raises(HTTPException) as missing:
        service.getAngularDistribution(FakeSetMapper(), 1, "12", "missing")
    assert missing.value.status_code == 404


def test_TheServiceListsTheAlignedSetsWithTextIds():
    assert service.listAlignedSets(FakeSetMapper(), 1) == [{
        "protocolId": "12", "protocolLabel": "refine", "outputName": "outputParticles",
        "className": "SetOfParticles", "size": 4,
    }]
