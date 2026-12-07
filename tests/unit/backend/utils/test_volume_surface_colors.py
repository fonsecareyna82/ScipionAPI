"""A surface colored by another volume (e.g. a local resolution map) gets that volume's value at each vertex."""
import numpy as np

from app.backend.utils.volume_surface_mesh import (
    buildVolumeSurfaceMesh, decodeSurfaceMeshBinary, encodeSurfaceMeshBinary, sameBoxShape,
    sampleVolumeAtMeshVertices, validValueRange,
)


def _sphere(size=32, radius=8):
    z, y, x = np.mgrid[:size, :size, :size]
    center = (size - 1) / 2
    return (np.sqrt((x - center) ** 2 + (y - center) ** 2 + (z - center) ** 2) < radius).astype(np.float32)


def _halves(size):
    """3 Å on the left half (x), 6 Å on the right, 0 (no estimate) nowhere near the surface."""
    resolution = np.full((size, size, size), 3.0, dtype=np.float32)
    resolution[:, :, size // 2:] = 6.0
    return resolution


def test_EachVertexGetsTheValueOfTheOtherVolumeWhereItIs():
    mesh = buildVolumeSurfaceMesh(_sphere(), level=0.5, asArrays=True)
    values = sampleVolumeAtMeshVertices(mesh, (32, 32, 32), _halves(32))

    xs = np.asarray(mesh["vertices"]).reshape(-1, 3)[:, 0]
    assert set(np.unique(values)) == {3.0, 6.0}
    assert np.all(values[xs < -0.02] == 3.0) and np.all(values[xs > 0.02] == 6.0)


def test_AReducedMeshStillReadsTheFullSizeVolume():
    """The surface may be built from a reduction of the map; the resolution map keeps the map's size."""
    full = _sphere(64, 16)
    mesh = buildVolumeSurfaceMesh(full[::2, ::2, ::2], level=0.5, asArrays=True)
    values = sampleVolumeAtMeshVertices(mesh, (32, 32, 32), _halves(64))

    xs = np.asarray(mesh["vertices"]).reshape(-1, 3)[:, 0]
    assert np.all(values[xs < -0.02] == 3.0) and np.all(values[xs > 0.02] == 6.0)


def test_OnlyVolumesOfTheSameBoxProportionsAreUsed():
    assert sameBoxShape((64, 64, 64), (128, 128, 128))
    assert not sameBoxShape((64, 64, 64), (64, 64, 32))


def test_TheRangeIgnoresVoxelsWithoutAnEstimate():
    assert validValueRange([0.0, 3.2, np.nan, 7.5, -1]) == (3.2, 7.5)
    assert validValueRange([0.0, 0.0]) is None


def test_TheColorValuesTravelInTheBinaryMesh():
    mesh = buildVolumeSurfaceMesh(_sphere(), level=0.5, asArrays=True)
    mesh["colorValues"] = sampleVolumeAtMeshVertices(mesh, (32, 32, 32), _halves(32))
    mesh["colorRange"] = [3.0, 6.0]

    decoded = decodeSurfaceMeshBinary(encodeSurfaceMeshBinary(mesh))

    assert np.array_equal(decoded["colorValues"], mesh["colorValues"])
    assert decoded["colorRange"] == [3.0, 6.0]
    assert "colorValues" not in decodeSurfaceMeshBinary(
        encodeSurfaceMeshBinary(buildVolumeSurfaceMesh(_sphere(), level=0.5, asArrays=True)))


class _Reader:
    def __init__(self, volume):
        self.volume = volume
        self.lastSkipReason = None

    def getVolumeArray(self, volumeId):
        return self.volume, {}, {}


def test_TheServiceAddsTheValuesAndRefusesAnotherBox():
    import pytest
    from fastapi import HTTPException
    from app.backend.api.services.project_service import ProjectService

    mesh = buildVolumeSurfaceMesh(_sphere(), level=0.5, asArrays=True)
    colorBy = {"protocolId": 12, "outputName": "resolution_Volume", "volumeId": 0}
    ProjectService._addSurfaceColorValues(mesh, (32, 32, 32), (32, 32, 32), _Reader(_halves(32)), colorBy, True)

    assert mesh["colorRange"] == [3.0, 6.0] and len(mesh["colorValues"]) == len(mesh["vertices"]) // 3
    assert mesh["colorSource"] == {"protocolId": "12", "outputName": "resolution_Volume", "volumeId": "0"}

    with pytest.raises(HTTPException) as error:
        ProjectService._addSurfaceColorValues(mesh, (32, 32, 32), (32, 32, 32),
                                              _Reader(np.zeros((32, 32, 16), np.float32)), colorBy, True)
    assert error.value.status_code == 422 and "another box" in error.value.detail
