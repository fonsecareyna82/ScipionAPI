"""The angular distribution of a Set aligned as projections of a map, for the 3D viewer."""
from __future__ import annotations

from typing import Any, Dict, List

from fastapi import HTTPException

from app.backend.utils.angular_distribution import (
    DEFAULT_REGION_COUNT,
    angularDistributionCache,
    countDirections,
)


def listAlignedSets(setMapper, projectId: int) -> List[Dict[str, Any]]:
    """The Sets of the project that can show an angular distribution."""
    sets = []
    for row in setMapper.listProjectProjectionAlignedSets(projectId):
        sets.append({
            "protocolId": str(row["protocolId"]),
            "protocolLabel": row.get("protocolLabel") or "",
            "outputName": row["outputName"],
            "className": row.get("className") or "",
            "size": int(row.get("size") or 0),
        })
    return sets


def getAngularDistribution(setMapper, projectId: int, protocolId: str, outputName: str,
                           regionCount: int = DEFAULT_REGION_COUNT) -> Dict[str, Any]:
    """How many items of the Set were seen from each direction (cached until the Set changes)."""
    version = setMapper.getProtocolOutputSetVersion(projectId, protocolId, outputName)
    if version is None:
        raise HTTPException(status_code=404, detail="The output %s of protocol %s was not found" % (outputName, protocolId))
    if version.get("alignment") != "Projection":
        raise HTTPException(
            status_code=422,
            detail="The output %s of protocol %s is not aligned as projections of a map" % (outputName, protocolId),
        )

    key = (int(version["id"]), str(version.get("updatedAt")), str(version.get("itemsUpdatedAt")), int(regionCount))
    cached = angularDistributionCache.get(key)
    if cached is None:
        cached = countDirections(setMapper.iterStoredSetItemMatrices(int(version["id"])), regionCount)
        angularDistributionCache.put(key, cached)
    return {**cached, "protocolId": str(protocolId), "outputName": str(outputName)}
