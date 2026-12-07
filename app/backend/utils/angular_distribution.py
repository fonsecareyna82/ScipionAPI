"""How many particles were seen from each direction: the angular distribution of a refinement.

Each particle aligned as a projection of a map carries a rotation; the direction it was projected along is the
third column of that rotation (the same direction the classic angular distribution plots use). The sphere of
directions is split into nearly equal regions (a Fibonacci sphere) and the particles of each region are counted.
"""
from __future__ import annotations

import json
import math
import threading
from collections import OrderedDict
from typing import Any, Dict, Iterable, Optional, Tuple

import numpy as np

DEFAULT_REGION_COUNT = 2000
MIN_REGION_COUNT = 100
MAX_REGION_COUNT = 20000
_BATCH = 20000


def fibonacciSphere(count: int) -> np.ndarray:
    """count unit vectors spread almost evenly over the sphere, shape (count, 3)."""
    count = int(count)
    index = np.arange(count, dtype=np.float64) + 0.5
    z = 1.0 - 2.0 * index / count
    radius = np.sqrt(np.clip(1.0 - z * z, 0.0, None))
    angle = math.pi * (3.0 - math.sqrt(5.0)) * index
    return np.stack([radius * np.cos(angle), radius * np.sin(angle), z], axis=1)


def regionCountForStep(stepDegrees: float) -> int:
    """How many regions give about that angular step between neighbours."""
    step = math.radians(float(stepDegrees))
    return int(np.clip(round(4.0 * math.pi / (step * step)), MIN_REGION_COUNT, MAX_REGION_COUNT))


def parseMatrix(text: Any) -> Optional[np.ndarray]:
    """A stored 4x4 (or 3x3) transformation as a 3x3 rotation; None when absent or not a matrix."""
    if text is None:
        return None
    try:
        values = json.loads(text) if isinstance(text, str) else text
        matrix = np.asarray(values, dtype=np.float64)
    except (TypeError, ValueError):
        return None
    if matrix.ndim != 2 or matrix.shape[0] < 3 or matrix.shape[1] < 3 or not np.all(np.isfinite(matrix[:3, :3])):
        return None
    return matrix[:3, :3]


def projectionDirection(rotation: np.ndarray) -> np.ndarray:
    """The unit direction a particle with this rotation was projected along, in the map's x, y, z."""
    direction = np.asarray(rotation, dtype=np.float64)[:, 2]
    norm = float(np.linalg.norm(direction))
    return direction / norm if norm > 0 else direction


def countDirections(matrices: Iterable[Any], regionCount: int = DEFAULT_REGION_COUNT) -> Dict[str, Any]:
    """Count the particles of each region of the sphere of directions.

    Returns the centre of every region seen at least once with its count, plus the totals; the particles without
    a valid rotation are counted apart.
    """
    regionCount = int(np.clip(int(regionCount), MIN_REGION_COUNT, MAX_REGION_COUNT))
    centers = fibonacciSphere(regionCount)
    from scipy.spatial import cKDTree
    tree = cKDTree(centers)
    counts = np.zeros(regionCount, dtype=np.int64)
    skipped = 0
    batch = []

    def flush():
        if not batch:
            return
        directions = np.stack(batch)
        _, nearest = tree.query(directions)
        counts[:] += np.bincount(nearest, minlength=regionCount)
        batch.clear()

    for text in matrices:
        rotation = parseMatrix(text)
        if rotation is None:
            skipped += 1
            continue
        batch.append(projectionDirection(rotation))
        if len(batch) >= _BATCH:
            flush()
    flush()

    seen = np.nonzero(counts)[0]
    return {
        "regionCount": regionCount,
        "directions": np.round(centers[seen], 5).tolist(),
        "counts": counts[seen].tolist(),
        "particleCount": int(counts.sum()),
        "skippedCount": int(skipped),
        "maxCount": int(counts.max()) if counts.size else 0,
        "emptyRegionCount": int(regionCount - seen.size),
    }


class AngularDistributionCache:
    """The last few distributions computed, so turning them on and off does not read every particle again."""

    def __init__(self, size: int = 8):
        self._size = int(size)
        self._items: "OrderedDict[Tuple, Dict[str, Any]]" = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: Tuple) -> Optional[Dict[str, Any]]:
        with self._lock:
            value = self._items.get(key)
            if value is not None:
                self._items.move_to_end(key)
            return value

    def put(self, key: Tuple, value: Dict[str, Any]) -> None:
        with self._lock:
            self._items[key] = value
            self._items.move_to_end(key)
            while len(self._items) > self._size:
                self._items.popitem(last=False)


angularDistributionCache = AngularDistributionCache()
