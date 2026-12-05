# ******************************************************************************
# *
# * Authors:     Yunior C. Fonseca Reyna
# *
# * Unidad de  Bioinformatica of Centro Nacional de Biotecnologia , CSIC
# *
# * This program is free software; you can redistribute it and/or modify
# * it under the terms of the GNU General Public License as published by
# * the Free Software Foundation; either version 3 of the License, or
# * (at your option) any later version.
# *
# * This program is distributed in the hope that it will be useful,
# * but WITHOUT ANY WARRANTY; without even the implied warranty of
# * MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# * GNU General Public License for more details.
# *
# * You should have received a copy of the GNU General Public License
# * along with this program; if not, write to the Free Software
# * Foundation, Inc., 59 Temple Place, Suite 330, Boston, MA
# * 02111-1307  USA
# *
# *  All comments concerning this program package may be sent to the
# *  e-mail address 'scipion@cnb.csic.es'
# *
# ******************************************************************************
"""Updating ScipionWeb from the web (Settings > Updates), for whoever may change the settings."""
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel

from app.backend.api.audit import recordAudit
from app.backend.api.permissions import requirePermission
from app.backend.api.services import system_update
from app.backend.database import getMapper

router = APIRouter(prefix="/system/updates", tags=["system"])


class UpdateStartRequest(BaseModel):
    action: str = "update"  # update | rollback
    force: bool = False
    backup: Optional[str] = None


@router.get("", status_code=status.HTTP_200_OK)
def getUpdates(currentUser: dict = Depends(requirePermission("settings.manage"))) -> Dict[str, Any]:
    """The installed build, the last check, the running or last update, the backups, and whether it can run."""
    return system_update.overview()


@router.post("/check", status_code=status.HTTP_200_OK)
def checkUpdates(currentUser: dict = Depends(requirePermission("settings.manage"))) -> Dict[str, Any]:
    try:
        return system_update.checkNow()
    except Exception as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY,
                            detail="The download servers could not be asked: %s" % exc)


@router.get("/status", status_code=status.HTTP_200_OK)
def getUpdateStatus(currentUser: dict = Depends(requirePermission("settings.manage"))) -> Dict[str, Any]:
    return {"status": system_update.currentStatus()}


@router.post("/start", status_code=status.HTTP_202_ACCEPTED)
def startUpdate(payload: UpdateStartRequest, currentUser: dict = Depends(requirePermission("settings.manage")),
                mapper=Depends(getMapper)) -> Dict[str, Any]:
    """Start an update or a rollback; it stops and starts the services, this API included."""
    try:
        started = system_update.start(payload.action, force=payload.force, backup=payload.backup)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    recordAudit(mapper, currentUser, "system.%s" % ("rollback" if payload.action == "rollback" else "update"),
                details={"force": payload.force, "backup": payload.backup or ""})
    return started
