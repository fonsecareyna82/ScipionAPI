"""Rigid fit of an atomic model (or of a part of it) into its map, from where it was placed by hand.

Everything is in the map's voxels (x, y, z); the map array is (z, y, x). The part moves as a rigid body to where
its atoms sit on the highest density (the average map value at the atoms, as ChimeraX's "fit in map" does), by a
local search: it finds the nearest good fit, not one far away.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence

import numpy as np

# Atoms used in the search at most: more only make it slower, the fit does not change
MAX_FIT_ATOMS = 20000
# Space around the part kept from the map (voxels): how far the fit can go
CROP_MARGIN = 24
# The map is smoothed a little for the search, so a noisy map does not stop it at the first bump
SEARCH_SMOOTHING = 1.0


class AtomicModelFitError(ValueError):
    """The part cannot be fitted (no atoms, outside the map...)."""


def _parts():
    from pwem.convert.rigid_fit import MovePart

    return MovePart


def makePart(part: Optional[Dict[str, Any]]):
    """The part a move or a fit is about, from {"chain", "first", "last", "hinge", "side"} (all optional)."""
    part = part or {}
    MovePart = _parts()
    try:
        return MovePart(part.get("chain"), part.get("first"), part.get("last"), part.get("hinge"), part.get("side"))
    except (TypeError, ValueError) as error:
        raise AtomicModelFitError("The part to fit is not valid: %s" % error)


def partMask(model: Dict[str, Any], part) -> np.ndarray:
    """Which atoms of the model (as readAtomicModel gives it) are in the part."""
    chains, chainIndex = model["chains"], model["chainIndex"]
    residues, names = model["residueNumbers"], model["names"]
    return np.array([part.contains(chains[int(chainIndex[atom])], int(residues[atom]), names[atom])
                     for atom in range(len(names))], dtype=bool)


def _rotation(values: Sequence[float]) -> np.ndarray:
    rotation = np.asarray(values, dtype=np.float64).reshape(3, 3)
    if np.abs(rotation @ rotation.T - np.eye(3)).max() > 1e-3 or abs(np.linalg.det(rotation) - 1.0) > 1e-3:
        raise AtomicModelFitError("A move is not a proper rotation")
    return rotation


def applyMoveSteps(model: Dict[str, Any], voxels: np.ndarray, steps: Sequence[Dict[str, Any]]) -> np.ndarray:
    """The atoms (voxels) after the moves made by hand, one after the other (v' = R v + t)."""
    moved = np.array(voxels, dtype=np.float64, copy=True)
    for step in steps or []:
        mask = partMask(model, makePart(step))
        rotation = _rotation(step["rotation"])
        translation = np.asarray(step["translation"], dtype=np.float64).reshape(3)
        moved[mask] = moved[mask] @ rotation.T + translation
    return moved


def partPivot(model: Dict[str, Any], voxels: np.ndarray, part, mask: np.ndarray) -> np.ndarray:
    """Where the part turns about: the alpha carbon (or phosphorus) of a hinge, else the centre of its atoms."""
    if part.hinge is not None:
        chains, chainIndex = model["chains"], model["chainIndex"]
        for name in ("CA", "P", "C4'"):
            for atom in range(len(model["names"])):
                if (model["names"][atom] == name and int(model["residueNumbers"][atom]) == part.hinge
                        and chains[int(chainIndex[atom])] == part.chain):
                    return voxels[atom].copy()
    return voxels[mask].mean(axis=0)


def _sample(volume: np.ndarray, points: np.ndarray, outside: float) -> np.ndarray:
    from scipy.ndimage import map_coordinates

    return map_coordinates(volume, points[:, ::-1].T, order=1, mode="constant", cval=outside)


def _scores(volume: np.ndarray, points: np.ndarray, level: Optional[float]) -> Dict[str, Optional[float]]:
    values = _sample(volume, points, float(volume.min()))
    return {
        "density": float(values.mean()),
        "inside": float((values >= level).mean()) if level is not None else None,
    }


def _rotationFromVector(vector: np.ndarray) -> np.ndarray:
    from scipy.spatial.transform import Rotation

    return Rotation.from_rotvec(vector).as_matrix()


def fitPartToMap(volume: np.ndarray, voxels: np.ndarray, mask: np.ndarray, pivot: np.ndarray,
                 turnOnly: bool = False, level: Optional[float] = None) -> Dict[str, Any]:
    """The rigid move (v' = R v + t, voxels) that brings the atoms of the part to the highest density near
    where they are, turning about the pivot (only turning, for a hinge). With the average density (and the
    fraction of atoms above the level of the surface) before and after."""
    from scipy.ndimage import gaussian_filter
    from scipy.optimize import minimize

    points = voxels[mask]
    if len(points) == 0:
        raise AtomicModelFitError("The part to fit has no atoms")
    step = max(1, int(np.ceil(len(points) / MAX_FIT_ATOMS)))
    searchPoints = points[::step]

    # Only the box around the part, smoothed a little, is searched
    shape = np.array(volume.shape[::-1])  # x, y, z
    low = np.maximum(np.floor(points.min(axis=0)) - CROP_MARGIN, 0).astype(int)
    high = np.minimum(np.ceil(points.max(axis=0)) + CROP_MARGIN + 1, shape).astype(int)
    if np.any(high <= low):
        raise AtomicModelFitError("The part is outside the map: place it over the map first")
    crop = np.asarray(volume[low[2]:high[2], low[1]:high[1], low[0]:high[0]], dtype=np.float32)
    search = gaussian_filter(crop, SEARCH_SMOOTHING) if SEARCH_SMOOTHING > 0 else crop
    outside = float(search.min())
    local = searchPoints - low
    centre = pivot - low

    # Turns in steps of about 3 degrees and shifts of about a voxel to start with
    scale = np.array([0.05, 0.05, 0.05, 1.0, 1.0, 1.0])
    size = 3 if turnOnly else 6

    def moved(params: np.ndarray) -> np.ndarray:
        full = np.zeros(6)
        full[:size] = params * scale[:size]
        rotation = _rotationFromVector(full[:3])
        return (local - centre) @ rotation.T + centre + full[3:]

    def cost(params: np.ndarray) -> float:
        return -float(_sample(search, moved(params), outside).mean())

    start = cost(np.zeros(size))
    result = minimize(cost, np.zeros(size), method="Powell",
                      options={"xtol": 1e-3, "ftol": 1e-7, "maxfev": 4000})
    params = result.x if result.fun < start else np.zeros(size)

    full = np.zeros(6)
    full[:size] = params * scale[:size]
    rotation = _rotationFromVector(full[:3])
    shift = full[3:]
    # v' = R (v - pivot) + pivot + shift
    translation = pivot + shift - rotation @ pivot

    before = _scores(volume, points, level)
    after = _scores(volume, points @ rotation.T + translation, level)
    if after["density"] < before["density"]:
        rotation, translation, after = np.eye(3), np.zeros(3), before
    return {
        "rotation": [float(value) for value in rotation.ravel()],
        "translation": [float(value) for value in translation],
        "before": before,
        "after": after,
        "atoms": int(len(points)),
        "turnOnly": bool(turnOnly),
        # How much it turned (degrees) and how far its pivot went (voxels)
        "angle": float(np.degrees(np.arccos(np.clip((np.trace(rotation) - 1.0) / 2.0, -1.0, 1.0)))),
        "shift": float(np.linalg.norm(rotation @ pivot + translation - pivot)),
    }
