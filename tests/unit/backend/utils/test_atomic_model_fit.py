import numpy as np
import pytest

from app.backend.utils.atomic_model_fit import (
    AtomicModelFitError,
    applyMoveSteps,
    fitPartToMap,
    makePart,
    partMask,
    partPivot,
)


def _rotation(axis, degrees):
    from scipy.spatial.transform import Rotation

    axis = np.asarray(axis, dtype=float)
    return Rotation.from_rotvec(axis / np.linalg.norm(axis) * np.radians(degrees)).as_matrix()


def _model():
    """Two chains of a dozen atoms each, an irregular shape so that a turn is told apart."""
    rng = np.random.default_rng(3)
    a = rng.uniform(18, 30, size=(12, 3))
    b = rng.uniform(32, 44, size=(12, 3))
    names = (["N", "CA", "C"] * 4) * 2
    residues = [1 + i // 3 for i in range(12)] * 2
    return {
        "chains": ["A", "B"],
        "chainIndex": np.array([0] * 12 + [1] * 12),
        "residueNumbers": np.array(residues),
        "names": names,
    }, np.vstack([a, b])


def _mapOf(voxels, size=64, sigma=1.2):
    """A map with a blob of density at every atom."""
    z, y, x = np.mgrid[0:size, 0:size, 0:size].astype(np.float32)
    volume = np.zeros((size, size, size), dtype=np.float32)
    for px, py, pz in voxels:
        volume += np.exp(-((x - px) ** 2 + (y - py) ** 2 + (z - pz) ** 2) / (2 * sigma ** 2))
    return volume


def _apply(fit, points):
    return points @ np.asarray(fit["rotation"]).reshape(3, 3).T + np.asarray(fit["translation"])


def test_TheWholeModelGoesBackIntoItsDensity():
    model, voxels = _model()
    volume = _mapOf(voxels)
    rotation = _rotation([1, 2, 0.5], 6)
    centre = voxels.mean(axis=0)
    placed = (voxels - centre) @ rotation.T + centre + [1.2, -0.8, 0.9]

    part = makePart({})
    mask = partMask(model, part)
    fit = fitPartToMap(volume, placed, mask, partPivot(model, placed, part, mask), level=0.5)
    assert np.abs(_apply(fit, placed) - voxels).max() < 0.3
    assert fit["after"]["density"] > fit["before"]["density"]
    assert fit["after"]["inside"] > fit["before"]["inside"]
    assert fit["angle"] > 3 and fit["shift"] > 1


def test_OnlyThePartMovesAndAHingeOnlyTurnsAboutIt():
    model, voxels = _model()
    volume = _mapOf(voxels)
    # Chain B shifted off its density: only it is fitted
    placed = voxels.copy()
    placed[12:] += [1.0, 1.0, 0.0]
    part = makePart({"chain": "B"})
    mask = partMask(model, part)
    assert mask.tolist() == [False] * 12 + [True] * 12
    fit = fitPartToMap(volume, placed, mask, partPivot(model, placed, part, mask))
    assert np.abs(_apply(fit, placed[12:]) - voxels[12:]).max() < 0.3

    # The hinge (alpha carbon of residue 2 of chain A) stays where it is
    hinge = makePart({"chain": "A", "hinge": 2, "side": "after"})
    mask = partMask(model, hinge)
    pivot = partPivot(model, voxels, hinge, mask)
    assert np.allclose(pivot, voxels[4])
    turned = voxels.copy()
    turned[mask] = (voxels[mask] - pivot) @ _rotation([0, 0, 1], 5).T + pivot
    fit = fitPartToMap(volume, turned, mask, pivot, turnOnly=True)
    assert np.allclose(_apply(fit, pivot[None])[0], pivot, atol=1e-6)
    assert np.abs(_apply(fit, turned[mask]) - voxels[mask]).max() < 0.4


def test_MovesMadeByHandAreReplayedAndBadPartsRefused():
    model, voxels = _model()
    steps = [{"chain": "B", "rotation": [1, 0, 0, 0, 1, 0, 0, 0, 1], "translation": [0, 0, 2]},
             {"rotation": [1, 0, 0, 0, 1, 0, 0, 0, 1], "translation": [1, 0, 0]}]
    moved = applyMoveSteps(model, voxels, steps)
    assert np.allclose(moved[:12], voxels[:12] + [1, 0, 0])
    assert np.allclose(moved[12:], voxels[12:] + [1, 0, 2])
    with pytest.raises(AtomicModelFitError):
        makePart({"first": 3, "last": 4})
    with pytest.raises(AtomicModelFitError):
        applyMoveSteps(model, voxels, [{"rotation": [2, 0, 0, 0, 1, 0, 0, 0, 1], "translation": [0, 0, 0]}])
    with pytest.raises(AtomicModelFitError):
        fitPartToMap(_mapOf(voxels), voxels, np.zeros(len(voxels), dtype=bool), voxels[0])
