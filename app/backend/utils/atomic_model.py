"""An atomic model (PDB or mmCIF file) ready to be drawn over its map.

The atoms are placed in the map's voxels the way the map is opened with its models: the stored origin of the map
(Å) is where its first voxel is, so an atom at x Å is at voxel (x - origin) / pixel size.
"""
from __future__ import annotations

import os
import warnings
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

from app.backend.utils.small_cache import SmallCache

# Atoms of the backbone trace: the alpha carbon of amino acids and the phosphorus of nucleotides
BACKBONE_ATOMS = {"CA", "P"}
# Longest step between consecutive backbone atoms of a chain (Å); a longer one is a gap in the model
MAX_BACKBONE_STEP = {"CA": 4.3, "P": 8.0}
# Bonds: two atoms are bonded when closer than their covalent radii together, plus this tolerance (Å)
BOND_TOLERANCE = 0.45
COVALENT_RADII = {
    "H": 0.31, "C": 0.76, "N": 0.71, "O": 0.66, "S": 1.05, "P": 1.07, "SE": 1.20, "F": 0.57, "CL": 1.02,
    "BR": 1.20, "I": 1.39, "MG": 1.41, "ZN": 1.22, "FE": 1.32, "CA": 1.76, "NA": 1.66, "K": 2.03, "MN": 1.39,
    "CU": 1.32, "CO": 1.26, "NI": 1.24,
}
DEFAULT_COVALENT_RADIUS = 0.8
# Above this many atoms only the backbone is sent: the bonds of every atom would be too heavy to draw
MAX_ATOMS_WITH_BONDS = 250000


class AtomicModelError(ValueError):
    """The file is not an atomic model that can be read."""


def readAtomicModel(path: str) -> Dict[str, Any]:
    """The atoms of the first model of a PDB or mmCIF file: positions (Å) and what each atom is."""
    from Bio.PDB import MMCIFParser, PDBParser

    lowered = path.lower()
    parser = MMCIFParser(QUIET=True) if lowered.endswith((".cif", ".mmcif", ".cif.gz")) else PDBParser(QUIET=True)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            structure = parser.get_structure("model", path)
    except Exception as exc:
        raise AtomicModelError("The atomic model %s could not be read: %s" % (os.path.basename(path), exc))

    models = list(structure)
    if not models:
        raise AtomicModelError("The atomic model %s has no atoms" % os.path.basename(path))

    positions: List[Sequence[float]] = []
    elements: List[str] = []
    names: List[str] = []
    chainIndex: List[int] = []
    residueNumbers: List[int] = []
    residueNames: List[str] = []
    bFactors: List[float] = []
    hetero: List[bool] = []
    chains: List[str] = []
    for chain in models[0]:
        chainId = str(chain.id).strip() or "_"
        chains.append(chainId)
        for residue in chain:
            isHetero = residue.id[0] not in (" ", "")
            for atom in residue:
                if atom.is_disordered():
                    atom = atom.selected_child
                element = (atom.element or "").strip().upper() or atom.get_name().strip()[:1].upper()
                positions.append(atom.coord)
                elements.append(element)
                names.append(atom.get_name().strip())
                chainIndex.append(len(chains) - 1)
                residueNumbers.append(int(residue.id[1]))
                residueNames.append(residue.get_resname().strip())
                bFactors.append(float(atom.get_bfactor() or 0.0))
                hetero.append(isHetero)

    if not positions:
        raise AtomicModelError("The atomic model %s has no atoms" % os.path.basename(path))
    return {
        "positions": np.asarray(positions, dtype=np.float64).reshape(-1, 3),
        "elements": elements,
        "names": names,
        "chainIndex": np.asarray(chainIndex, dtype=np.int32),
        "chains": chains,
        "residueNumbers": np.asarray(residueNumbers, dtype=np.int32),
        "residueNames": residueNames,
        "bFactors": np.asarray(bFactors, dtype=np.float32),
        "hetero": np.asarray(hetero, dtype=bool),
        "modelCount": len(models),
    }


def findBonds(positions: np.ndarray, elements: Sequence[str]) -> np.ndarray:
    """Pairs of bonded atoms (by distance and covalent radii), shape (n, 2)."""
    from scipy.spatial import cKDTree

    if len(positions) < 2:
        return np.zeros((0, 2), dtype=np.int32)
    radii = np.array([COVALENT_RADII.get(element, DEFAULT_COVALENT_RADIUS) for element in elements])
    maxDistance = 2 * float(radii.max()) + BOND_TOLERANCE
    pairs = cKDTree(positions).query_pairs(maxDistance, output_type="ndarray")
    if pairs.size == 0:
        return np.zeros((0, 2), dtype=np.int32)
    distance = np.linalg.norm(positions[pairs[:, 0]] - positions[pairs[:, 1]], axis=1)
    limit = radii[pairs[:, 0]] + radii[pairs[:, 1]] + BOND_TOLERANCE
    isHydrogen = np.array([element == "H" for element in elements])
    keep = (distance > 0.4) & (distance <= limit) & ~(isHydrogen[pairs[:, 0]] & isHydrogen[pairs[:, 1]])
    return pairs[keep].astype(np.int32)


def backboneTrace(model: Dict[str, Any]) -> np.ndarray:
    """Pairs of consecutive backbone atoms of each chain, without jumping over gaps, shape (n, 2)."""
    names = model["names"]
    chainIndex = model["chainIndex"]
    positions = model["positions"]
    links = []
    previous: Dict[Tuple[int, str], int] = {}
    for index, name in enumerate(names):
        if name not in BACKBONE_ATOMS or model["hetero"][index]:
            continue
        key = (int(chainIndex[index]), name)
        last = previous.get(key)
        if last is not None and np.linalg.norm(positions[index] - positions[last]) <= MAX_BACKBONE_STEP[name]:
            links.append((last, index))
        previous[key] = index
    return np.asarray(links, dtype=np.int32).reshape(-1, 2)


def defaultMapOrigin(dimsXyz: Sequence[int], samplingRate: float) -> List[float]:
    """Where the first voxel of a map without a stored origin is (Å): the map centred on 0."""
    x, y, z = (float(value) for value in dimsXyz)
    return [-x / 2.0 * samplingRate, -y / 2.0 * samplingRate, (-z / 2.0 if z > 1 else z) * samplingRate]


def toMapVoxels(positions: np.ndarray, originShifts: Sequence[float], samplingRate: float) -> np.ndarray:
    """Atom positions (Å) as voxel coordinates (x, y, z) of the map."""
    return (np.asarray(positions, dtype=np.float64) - np.asarray(originShifts, dtype=np.float64)) / float(samplingRate)


def mapVoxelMoveToAngstroms(rotation, translationVoxels, originShifts: Sequence[float],
                            samplingRate: float) -> Tuple[np.ndarray, np.ndarray]:
    """A rigid move of the atoms made in the voxels of a map (v' = R v + t) as the same move in Å
    (x' = R x + t'), with v = (x - origin) / pixel size: t' = pixel size * t + origin - R origin.
    The rotation must be a proper one (no scaling or mirror)."""
    rotation = np.asarray(rotation, dtype=np.float64).reshape(-1)
    translation = np.asarray(translationVoxels, dtype=np.float64).reshape(-1)
    if rotation.size != 9 or translation.size != 3:
        raise ValueError("The move needs a rotation of 9 values and a translation of 3")
    if not (np.all(np.isfinite(rotation)) and np.all(np.isfinite(translation))):
        raise ValueError("The move has values that are not numbers")
    rotation = rotation.reshape(3, 3)
    if np.abs(rotation @ rotation.T - np.eye(3)).max() > 1e-3 or abs(np.linalg.det(rotation) - 1.0) > 1e-3:
        raise ValueError("The rotation of the move is not a proper rotation")
    origin = np.asarray(originShifts, dtype=np.float64)
    return rotation, float(samplingRate) * translation + origin - rotation @ origin


def _drawable(model: Dict[str, Any], positions: np.ndarray) -> Dict[str, Any]:
    """What the viewer draws of a model, with the atoms at the given positions."""
    withBonds = len(positions) <= MAX_ATOMS_WITH_BONDS
    bonds = findBonds(model["positions"], model["elements"]) if withBonds else np.zeros((0, 2), dtype=np.int32)
    return {
        "atomCount": int(len(positions)),
        "modelCount": int(model["modelCount"]),
        "chains": model["chains"],
        "positions": np.round(positions, 3).astype(np.float32).ravel().tolist(),
        "elements": model["elements"],
        "chainIndex": model["chainIndex"].tolist(),
        "residueNumbers": model["residueNumbers"].tolist(),
        "residueNames": model["residueNames"],
        "atomNames": model["names"],
        "hetero": model["hetero"].astype(np.int8).tolist(),
        "bFactors": np.round(model["bFactors"], 2).tolist(),
        "bonds": bonds.ravel().tolist(),
        "bondsOmitted": not withBonds,
        "backbone": backboneTrace(model).ravel().tolist(),
    }


def buildAtomicModelForMap(path: str, originShifts: Sequence[float], samplingRate: float,
                           mapDimsXyz: Sequence[int]) -> Dict[str, Any]:
    """What the viewer draws: atoms in the map's voxels, chains, bonds (when not too many) and backbone."""
    model = readAtomicModel(path)
    voxels = toMapVoxels(model["positions"], originShifts, samplingRate)
    dims = np.asarray(mapDimsXyz, dtype=np.float64)
    inside = np.all((voxels >= -0.5) & (voxels <= dims - 0.5), axis=1)
    result = _drawable(model, voxels)
    result.update({
        "insideFraction": float(inside.mean()) if len(inside) else 0.0,
        "samplingRate": float(samplingRate),
        "originShifts": [float(value) for value in originShifts],
    })
    return result


def buildAtomicModelAlone(path: str) -> Dict[str, Any]:
    """A model shown on its own: atoms in Å, with the centre and radius of the model to frame it."""
    model = readAtomicModel(path)
    positions = model["positions"]
    center = (positions.min(axis=0) + positions.max(axis=0)) / 2.0
    radius = float(np.linalg.norm(positions - center, axis=1).max()) if len(positions) else 1.0
    result = _drawable(model, positions)
    result.update({
        "center": [float(value) for value in center],
        "radius": max(radius, 1.0),
        "samplingRate": 1.0,
    })
    return result


atomicModelCache = SmallCache(6)
