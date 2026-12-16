import base64
import gzip
import json
import logging
import os
import hashlib
from email.utils import formatdate
from urllib.parse import quote
from time import perf_counter

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    status,
    Path as PathParam,
    Query,
    Request, Body,
    Header,
)
from fastapi.encoders import jsonable_encoder
from typing import List, Any, Union, Optional, Literal, Dict
from fastapi.responses import JSONResponse, FileResponse, Response, StreamingResponse
from starlette.concurrency import run_in_threadpool

from pydantic import BaseModel, Field, StrictBool, StrictFloat, StrictInt, StrictStr

from app.backend.api.dependencies import getCurrentUser
from app.backend.api.schemas.protocols_schema import (
    ExportProtocolsRequest,
    RemoteFileWriteRequest,
    WorkflowExportRequest,
    WorkflowImportRequest,
)
from app.backend.api.schemas.tags_schema import ProtocolTagCreateIn, ProtocolTagUpdateIn, ProtocolTagsSetIn
from app.backend.database import getMapperDependency as getMapper
from app.backend.api.schemas.project_schema import (ProjectCreate, ProjectOut, ProjectUpdate, ProjectShareCreate,
                                                    ApplyWorkflowToProjectRequest, TiltSeriesNewSetRequest,
                                                    ProjectImportIn, ProjectImportOut,
                                                    ProtocolRelationCandidatesRequest, ProtocolRelationCandidatesResponse,
                                                    ProtocolWizardRunRequest, ProtocolViewerWizardRunRequest,)
from app.backend.api.services.protocol_wizard_runtime_service import (
    runProtocolViewerWizard, runProtocolWizard)
from app.backend.api.services.protocol_viewer_persisted_resolution_service import (
    PersistedProtocolViewerError,
    resolvePersistedProtocolViewerCandidates,
)
from app.backend.api.services.scipion_domain_refresh_service import getScipionViewerResolutionSnapshot
from app.backend.api.services.protocol_viewer_runtime_preview_http_service import (
    ProtocolViewerRuntimePreviewHttpError,
    isProtocolViewerRuntimePreviewAvailable,
    requestProtocolViewerRuntimePreview,
)
from app.backend.api.services.protocol_viewer_dynamic_form_service import (
    DynamicProtocolViewerFormError,
)
from app.backend.api.services.project_service import ProjectService, _thumbnailProjectLock
from app.backend.runtime.preview_process_executor import (
    runOutputPreviewInProcess,
    runOutputThumbnailsBatchInProcess,
)
from app.backend.models.project_model import ExternalViewerLaunchRequest
from app.backend.models.protocol_model import (
    ProtocolRequest,
    ProtocolRenameIn,
    DuplicatePayload,
    DeletePayload, ProtocolOutputThumbnailsRequest, ProtocolWorkflowExecutionRequest,
)
from app.backend.mapper.postgresql import PostgresqlFlatMapper
from app.backend.mapper.tomogram_review_mapper import (
    TomogramReviewRevisionConflict,
    TomogramReviewSchemaRevisionConflict,
)

logger = logging.getLogger(__name__)

from app.backend.utils.tilt_series_stack import parseIndices as parseTiltStackIndices
from app.backend.utils.file_handlers import FileHandlers
from app.backend.api.project_access import projectRouteAccess
from app.backend.api.permissions import checkPermission, checkProjectAccess, hasPermission
from app.backend.api.audit import recordAudit

# Every project route checks the signed-in user's access to its project (see project_access)
router = APIRouter(prefix="/projects", tags=["projects"], dependencies=[Depends(projectRouteAccess(getMapper))])
# Routes reached without a signed-in user (a download link carries its own grant)
publicRouter = APIRouter(prefix="/projects", tags=["projects"])


def getProjectService() -> ProjectService:
    """Return a fresh ProjectService per request to avoid shared state."""
    return ProjectService()

def _appendProtocolSyncCounts(response: Dict[str, Any], result: Any) -> Dict[str, Any]:
    if not isinstance(result, dict):
        return response

    protocolsCount = result.get("protocolsCount", result.get("protocols"))
    dependenciesCount = result.get("dependenciesCount", result.get("dependencies"))

    if protocolsCount is not None:
        response["protocolsCount"] = protocolsCount
    if dependenciesCount is not None:
        response["dependenciesCount"] = dependenciesCount

    return response

# ======================================================================
#                           PROJECT WORKFLOWS
# ======================================================================


class WorkflowFileRequest(BaseModel):
    path: str = Field(..., min_length=1)


@router.get(
    "/workflows",
    response_model=Any,
    status_code=status.HTTP_200_OK,
)
def listProjectWorkflows(
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    """
    Return the list of predefined workflows available for the current user.
    """
    try:
        workflows = service.listProjectWorkflows()
        return workflows or []
    except Exception as e:
        logger.exception("Error in listProjectWorkflows: %s", e)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to load workflows: {e}",
        )


@router.post(
    "/workflows/inspect-file",
    response_model=Any,
    status_code=status.HTTP_200_OK,
)
def inspectWorkflowFile(
    payload: WorkflowFileRequest,
    currentUser=Depends(getCurrentUser),
    service: ProjectService = Depends(getProjectService),
):
    try:
        return service.inspectWorkflowFile(
            workflowPath=payload.path,
            includeWorkflow=False,
        )
    except HTTPException:
        raise
    except Exception as error:
        logger.exception(
            "Error inspecting workflow file %s",
            payload.path,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to inspect workflow file: {error}",
        )


@router.post(
    "/{projectId}/workflows/load",
    response_model=Any,
    status_code=status.HTTP_200_OK,
)
def applyWorkflowToProject(
    projectId: int,
    payload: ApplyWorkflowToProjectRequest,
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    """
    Apply a predefined workflow to an existing project.
    """
    project = service.loadPostgresqlRuntimeProjectForMutation(
        mapper=mapper,
        projectId=projectId,
        currentUser=currentUser,
    )
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    try:
        result = service.applyWorkflowToProject(
            mapper=mapper,
            projectId=projectId,
            workflowId=payload.workflowId,
            currentUser=currentUser,
        )
        return result
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Error in applyWorkflowToProject: %s", e)
        raise HTTPException(
            status_code=500,
            detail=f"Failed to apply workflow to project {projectId}: {e}",
        )


@router.post(
    "/{projectId}/workflows/import-file",
    response_model=Any,
    status_code=status.HTTP_200_OK,
)
def importWorkflowFile(
    projectId: int,
    payload: WorkflowFileRequest,
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    project = service.loadPostgresqlRuntimeProjectForMutation(
        mapper=mapper,
        projectId=projectId,
        currentUser=currentUser,
    )

    if not project:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Project not found",
        )

    inspection = service.inspectWorkflowFile(
        workflowPath=payload.path,
        includeWorkflow=True,
    )

    if not inspection.get("canLoad"):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=inspection.get("disabledReason") or "Workflow cannot be loaded.",
        )

    importPayload = WorkflowImportRequest(
        workflow=inspection["workflow"],
        mode="append",
    )

    result = service.importWorkflowProtocolsService(
        mapper=mapper,
        projectId=projectId,
        currentUser=currentUser,
        payload=importPayload,
    )

    if isinstance(result, dict):
        result["fileName"] = inspection.get("fileName")
        result["requiredPluginNames"] = inspection.get("requiredPluginNames") or []

    return result


# ======================================================================
#                            PROJECTS CRUD
# ======================================================================
@router.get("/", response_model=List[ProjectOut])
def listProjects(
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    return service.listProjects(mapper, currentUser)


def _field(record, name: str):
    """A field of a dict or a model."""
    return record.get(name) if isinstance(record, dict) else getattr(record, name, None)


def _projectName(mapper, projectId: int, currentUser: dict) -> Optional[str]:
    """The project's name as the audit log shows it (None when it cannot be read)."""
    try:
        row = mapper.getProject(projectId=projectId, userId=currentUser["id"])
        return os.path.basename(str(row["name"]).rstrip("/")) if row else None
    except Exception:
        return None


def _auditProject(mapper, currentUser: dict, action: str, projectId, projectName: Optional[str],
                  details: Optional[Dict[str, Any]] = None) -> None:
    if projectName:
        projectName = os.path.basename(str(projectName).rstrip("/")) or str(projectName)
    recordAudit(mapper, currentUser, action, "project", projectId, projectName, details)


def _shareTargets(mapper, userIds, groupIds) -> Dict[str, List[str]]:
    """The emails and group names a project is shared with or taken from."""
    from app.backend.mapper.access_mapper import AccessPostgresqlMapper

    targets: Dict[str, List[str]] = {}
    try:
        if userIds:
            targets["users"] = [(mapper.getUserById(int(userId)) or {}).get("email") or "#%s" % userId
                                for userId in userIds]
        if groupIds:
            access = AccessPostgresqlMapper(mapper.db)
            targets["groups"] = [(access.getGroup(int(groupId)) or {}).get("name") or "#%s" % groupId
                                 for groupId in groupIds]
    except Exception:
        targets = {"userIds": list(userIds or ()), "groupIds": list(groupIds or ())}
    return targets


@router.post("/", response_model=ProjectOut)
def createProject(
    projectData: ProjectCreate,
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    project = service.createProject(mapper, projectData, currentUser)
    _auditProject(mapper, currentUser, "projects.created", _field(project, "id"), _field(project, "name"))
    return project


@router.get("/import/{importId}", response_model=Any)
def getProjectImportProgress(importId: str, currentUser=Depends(getCurrentUser)):
    """How far an import of this user has gone: its step and how much of it is done (404 until it starts)."""
    from app.backend.api.services import import_progress

    state = import_progress.read(currentUser["id"], importId)
    if state is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No such import")
    return JSONResponse(state, headers={"Cache-Control": "no-store"})


@router.post("/import/{importId}/stop", response_model=Any)
def stopProjectImport(importId: str, currentUser=Depends(getCurrentUser)):
    """Ask an import of this user to stop: it stops between two files or two protocols, and undoes what it did
    (its copy is removed in the background)."""
    from app.backend.api.services import import_progress

    if not import_progress.requestStop(currentUser["id"], importId):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No import of yours is going on there")
    return {"ok": True}


@router.post("/import", response_model=ProjectImportOut, status_code=status.HTTP_201_CREATED)
def importProject(
    projectData: ProjectImportIn,
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    project = service.importProject(mapper, projectData, currentUser)
    _auditProject(mapper, currentUser, "projects.imported", _field(project, "id"), _field(project, "name"),
                  {"source": projectData.projectLocation})
    return project


@router.get("/{projectId}", response_model=Any)
def getProject(
    projectId: int,
    includeTableMetrics: bool = False,
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    if includeTableMetrics:
        project = service.getProjectById(mapper=mapper, projectId=projectId, currentUser=currentUser,
                                         includeTableMetrics=True)
    else:
        project = service.getProjectById(mapper=mapper, projectId=projectId, currentUser=currentUser)

    if not project:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Project not found")

    return project


@router.get("/{projectId}/summary",
            response_model=ProjectOut,
            status_code=status.HTTP_200_OK,
)
def getProjectSummary(
        projectId: int,
        includeDiskUsage: bool = Query(False),
        currentUser=Depends(getCurrentUser),
        mapper: PostgresqlFlatMapper = Depends(getMapper),
        service: ProjectService = Depends(getProjectService),
):
    project = service.getProjectSummaryFromPostgresql(
        mapper=mapper,
        projectId=projectId,
        currentUser=currentUser,
        includeDiskUsage=includeDiskUsage,
    )

    if not project:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Project not found",
        )

    return project

@router.get(
    "/{projectId}/effective-settings",
    response_model=Any,
    status_code=status.HTTP_200_OK,
)
def getProjectEffectiveSettings(
    projectId: int,
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    """
    Return runtime-effective settings for a project.

    This endpoint is read-only and aggregates the relevant settings that
    the frontend may need when opening a project, such as:
    - user settings
    - instance settings
    - host execution settings

    The project must be accessible by the authenticated user.
    """
    project = service.getProjectDbRow(mapper, projectId, currentUser)
    if not project:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Project not found",
        )

    try:
        return service.getProjectEffectiveSettings(
            mapper=mapper,
            projectId=projectId,
            currentUser=currentUser,
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Error in getProjectEffectiveSettings: %s", e)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to load project effective settings: {e}",
        )


@router.put("/{projectId}", response_model=Any, status_code=status.HTTP_200_OK)
def updateProject(
    projectId: int,
    projectData: ProjectUpdate,
    currentUser: dict = Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    previousName = _projectName(mapper, projectId, currentUser)
    project = service.updateProject(mapper, projectId, currentUser, projectData)
    newName = _projectName(mapper, projectId, currentUser)
    _auditProject(mapper, currentUser, "projects.updated", projectId, newName,
                  {"renamedFrom": previousName} if previousName and previousName != newName else {})
    return project


@router.delete("/{projectId}", status_code=status.HTTP_200_OK)
def deleteProject(
    projectId: int,
    currentUser: dict = Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    """
    Delete a project owned by the authenticated user.
    """
    projectName = _projectName(mapper, projectId, currentUser)
    result = service.deleteProject(mapper, currentUser, projectId)
    _auditProject(mapper, currentUser, "projects.deleted", projectId, projectName)
    return result


# ======================================================================
#                            PROJECT SHARING
# ======================================================================

@router.post("/{projectId}/share", status_code=status.HTTP_201_CREATED)
def shareProject(
    projectId: int,
    payload: ProjectShareCreate,
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    projectService: ProjectService = Depends(getProjectService),
    currentUser: dict = Depends(getCurrentUser),
):
    """
    Share a project with another users.
    """
    share = projectService.shareProjectWithUser(
        mapper=mapper,
        projectId=projectId,
        currentUser=currentUser,
        targetUserIds=payload.userIds,
        permission=payload.permission,
        targetGroupIds=payload.groupIds,
    )
    _auditProject(mapper, currentUser, "projects.shared", projectId, _projectName(mapper, projectId, currentUser),
                  dict(_shareTargets(mapper, payload.userIds, payload.groupIds), level=share.get("permission")))
    from app.backend.api.services import notify_events

    notify_events.projectShared(getattr(mapper, "db", None), currentUser, projectId, _projectName(mapper, projectId, currentUser),
                                payload.userIds, payload.groupIds, share.get("permission") or payload.permission)
    return share

@router.delete(
    "/{projectId}/share/{targetUserId}",
    status_code=status.HTTP_200_OK,
)
def revokeProjectShare(
    projectId: int,
    targetUserId: int,
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    projectService: ProjectService = Depends(getProjectService),
    currentUser: dict = Depends(getCurrentUser),
) -> Dict[str, bool]:
    """
    Revoke sharing of a project for a specific user.

    Only the project owner is allowed to revoke access.
    """
    projectService.revokeProjectShareForUser(
        mapper=mapper,
        projectId=projectId,
        currentUser=currentUser,
        targetUserId=targetUserId,
    )
    _auditProject(mapper, currentUser, "projects.unshared", projectId, _projectName(mapper, projectId, currentUser),
                  _shareTargets(mapper, [targetUserId], []))
    return {"success": True}


@router.delete(
    "/{projectId}/share/group/{targetGroupId}",
    status_code=status.HTTP_200_OK,
)
def revokeProjectGroupShare(
    projectId: int,
    targetGroupId: int,
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    projectService: ProjectService = Depends(getProjectService),
    currentUser: dict = Depends(getCurrentUser),
) -> Dict[str, bool]:
    """Revoke the sharing of a project with a group."""
    projectService.revokeProjectShareForUser(
        mapper=mapper,
        projectId=projectId,
        currentUser=currentUser,
        targetUserId=0,
        targetGroupId=targetGroupId,
    )
    _auditProject(mapper, currentUser, "projects.unshared", projectId, _projectName(mapper, projectId, currentUser),
                  _shareTargets(mapper, [], [targetGroupId]))
    return {"success": True}


@router.get("/{projectId}/shares")
def listProjectShares(
    projectId: int,
        mapper: PostgresqlFlatMapper = Depends(getMapper),
        projectService: ProjectService = Depends(getProjectService),
        currentUser: dict = Depends(getCurrentUser),
):
    """
    Return the list of users the project is shared with.
    """
    return projectService.listProjectShares(
        mapper=mapper,
        projectId=projectId,
        currentUser=currentUser,
    )

# ======================================================================
#                    PROTOCOLS: LOAD / PARAMS / GRAPH
# ======================================================================

@router.get(
    "/{projectId}/protocols",
    response_model=Any,
    status_code=status.HTTP_200_OK,
)
def loadProtocols(
    projectId: int = PathParam(..., ge=1, title="Numeric project ID"),
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    project = service.getProjectDbRow(mapper, projectId, currentUser)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    protocols = service.getProtocols(mapper, projectId, currentUser)
    if not protocols:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Protocols not found",
        )
    return protocols


@router.get(
    "/{projectId}/runtime/protocols",
    response_model=Any,
    status_code=status.HTTP_200_OK,
)
def getProtocolRuntimeSummaries(
        projectId: int,
        protocolIds: List[int] = Query(...),
        currentUser=Depends(
            getCurrentUser
        ),
        mapper: PostgresqlFlatMapper = Depends(
            getMapper
        ),
        service: ProjectService = Depends(
            getProjectService
        ),
):
    project = (
        service
        .getProjectDbRow(
            mapper,
            projectId,
            currentUser,
        )
    )

    if not project:
        raise HTTPException(
            status_code=(
                status.HTTP_404_NOT_FOUND
            ),
            detail="Project not found",
        )

    if len(protocolIds) > 256:
        raise HTTPException(
            status_code=(
                status.HTTP_422_UNPROCESSABLE_ENTITY
            ),
            detail=(
                "Too many protocol ids "
                "requested."
            ),
        )

    return (
        service
        .getProtocolRuntimeSummaries(
            mapper=mapper,
            projectId=projectId,
            protocolIds=protocolIds,
        )
    )


@router.get("/{projectId}/protocols/{protocolId}", response_model=Any)
def loadProtocol(
    projectId: int,
    protocolId: int,
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    from app.backend.api.slow_requests import PhaseTimer

    phases = PhaseTimer("Opening protocol %s of project %s" % (protocolId, projectId))
    with phases.phase("load project"):
        project = service.loadPostgresqlRuntimeProjectForMutation(
            mapper=mapper,
            projectId=projectId,
            currentUser=currentUser,
        )

    if not project:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Project not found",
        )

    with phases.phase("protocol params"):
        params = service.getProtocolParams(
            mapper=mapper,
            projectId=projectId,
            protocolId=protocolId,
        )
    phases.logIfSlow()
    return params


class ProtocolStepStatusUpdate(BaseModel):
    status: Literal["new", "finished"] = Field(..., description="New status for the selected protocol step")


@router.get("/{projectId}/protocols/{protocolId}/steps", response_model=Any)
def listProtocolSteps(
    projectId: int,
    protocolId: int,
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    project = service.getProjectDbRow(mapper, projectId, currentUser)
    if not project:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Project not found")

    return service.listProtocolStepsService(
        mapper,
        projectId,
        protocolId,
        protocolIdIsScipionId=True,
    )


@router.patch(
    "/{projectId}/protocols/{protocolId}/steps/{stepIndex}/status",
    response_model=Any,
)
def updateProtocolStepStatus(
        projectId: int,
        protocolId: int,
        stepIndex: int,
        payload: ProtocolStepStatusUpdate,
        currentUser=Depends(getCurrentUser),
        mapper: PostgresqlFlatMapper = Depends(
            getMapper
        ),
        service: ProjectService = Depends(
            getProjectService
        ),
):
    project = service.getProjectDbRow(
        mapper=mapper,
        projectId=projectId,
        currentUser=currentUser,
    )

    if not project:
        raise HTTPException(
            status_code=(
                status.HTTP_404_NOT_FOUND
            ),
            detail="Project not found",
        )

    return (
        service
        .updateProtocolStepStatusService(
            mapper=mapper,
            projectId=projectId,
            protocolId=protocolId,
            stepIndex=stepIndex,
            stepStatus=payload.status,
            protocolIdIsScipionId=True,
        )
    )


@router.get("/{projectId}/protclass/{protClassName}", response_model=Any)
def loadNewProtocol(
    projectId: int,
    protClassName: str,
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    project = service.loadPostgresqlRuntimeProjectForMutation(
        mapper=mapper,
        projectId=projectId,
        currentUser=currentUser,
    )

    if not project:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Project not found",
        )

    return service.getNewProtocolParams(
        projectId,
        protClassName,
    )


# ======================================================================
#                        PROTOCOL SAVE / LAUNCH
# ======================================================================

def _normalizeErrors(detail: Any) -> List[str]:
    if detail is None:
        return ["Unknown error"]
    if isinstance(detail, list):
        return [str(item) for item in detail]
    return [str(detail)]


@router.post("/{projectId}/launch", response_model=Any)
def launchProtocol(
    projectId: int,
    request: ProtocolRequest,
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    """
    Launch, restart, schedule, or stop a protocol in a given project.
    """
    try:

        project = service.loadPostgresqlRuntimeProjectForMutation(
            mapper=mapper,
            projectId=projectId,
            currentUser=currentUser,
        )
        if not project:
            return JSONResponse(
                status_code=status.HTTP_404_NOT_FOUND,
                content={
                    "status": 1,
                    "errors": ["Project not found"],
                    "workflow": [],
                },
            )

        result = service.launchProtocol(
            mapper=mapper,
            projectId=projectId,
            protocolId=request.getProtocolId(),
            protocolClassName=request.getProtocolClassName(),
            params=request.getParams(),
            executeMode=request.getMode(),
            currentUserId=currentUser["id"],
            protocolIdIsScipionId=True,
        ) or {}

        response = {
            "status": 0,
            "errors": [],
            "workflow": [],
        }

        return _appendProtocolSyncCounts(response, result)

    except HTTPException as e:
        errorDetail = e.detail
        responseProtocolId = errorDetail.get("protocolId") if isinstance(errorDetail, dict) else None
        normalizedDetail = errorDetail.get("errors") if isinstance(errorDetail,
                                                                   dict) and "errors" in errorDetail else errorDetail

        content = {"status": 1, "errors": _normalizeErrors(normalizedDetail), "workflow": []}

        if responseProtocolId not in (None, ""):
            content["protocolId"] = str(responseProtocolId)

        return JSONResponse(status_code=e.status_code, content=content)

    except Exception:
        logger.exception("Unexpected error while launching protocol")
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={
                "status": 1,
                "errors": ["Internal server error"],
                "workflow": [],
            },
        )


@router.post("/{projectId}/save", response_model=Any)
def saveProtocol(
    projectId: int,
    request: ProtocolRequest,
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    """
    Save protocol parameters in a given project.
    """
    try:
        project = service.loadPostgresqlRuntimeProjectForMutation(
            mapper=mapper,
            projectId=projectId,
            currentUser=currentUser,
        )
        if not project:
            return JSONResponse(
                status_code=status.HTTP_404_NOT_FOUND,
                content={"status": 1,
                         "errors": ["Project not found"],
                         "workflow": []},
            )

        protocolId = request.getProtocolId()
        protocolClassName = request.getProtocolClassName()
        params = request.getParams()

        protocol, errors = service.saveProtocol(
            mapper=mapper,
            projectId=projectId,
            protocolId=protocolId,
            protocolClassName=protocolClassName,
            params=params,
            protocolIdIsScipionId=True,
        )
        errors = errors or []

        workflow = []

        if not errors:
            refreshedProject = service.getProjectById(
                mapper,
                projectId,
                currentUser,
            )

            if refreshedProject:
                workflow = refreshedProject.get("protocols", [])

        return {
            "status": 0 if not errors else 1,
            "errors": [str(err) for err in errors],
            "workflow": workflow,
        }

    except HTTPException as e:
        return JSONResponse(
            status_code=e.status_code,
            content={"status": 1,
                     "errors": _normalizeErrors(e.detail),
                     "workflow": []},
        )
    except Exception as e:
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"status": 1,
                     "errors": [str(e)],
                     "workflow": []},
        )


# ======================================================================
#                   PROTOCOL OPERATIONS (RENAME / COPY / ETC.)
# ======================================================================

@router.get("/{projectId}/protocols/{protocolId}/suggestions/next", response_model=Any, status_code=status.HTTP_200_OK)
def suggestionProtocol(
    projectId: int,
    protocolId: int,
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    project = service.loadPostgresqlRuntimeProjectForMutation(
        mapper=mapper,
        projectId=projectId,
        currentUser=currentUser,
    )
    if not project:
        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND,
            content={"status": 1,
                     "errors": ["Project not found"],
                     "workflow": []},
        )
    try:
        return service.getNextProtocolSuggestions(
            mapper=mapper,
            projectId=projectId,
            protocolId=protocolId,
            protocolIdIsScipionId=True,
        )
    except HTTPException as e:
        return JSONResponse(
            status_code=e.status_code,
            content={
                "status": 1,
                "errors": _normalizeErrors(e.detail),
                "workflow": [],
            },
        )
    except Exception as e:
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={
                "status": 1,
                "errors": [str(e)],
                "workflow": [],
            },
        )


@router.put(
    "/{projectId}/protocols/{protocolId}/rename",
    response_model=Any,
    status_code=status.HTTP_200_OK,
)
def renameProtocol(
        projectId: int,
        protocolId: int,
        payload: ProtocolRenameIn,
        currentUser=Depends(
            getCurrentUser
        ),
        mapper: PostgresqlFlatMapper = Depends(
            getMapper
        ),
        service: ProjectService = Depends(
            getProjectService
        ),
):
    try:
        project = service.loadPostgresqlRuntimeProjectForMutation(
            mapper=mapper,
            projectId=projectId,
            currentUser=currentUser,
        )
        if not project:
            return JSONResponse(
                status_code=(
                    status.HTTP_404_NOT_FOUND
                ),
                content={
                    "status": 1,
                    "errors": [
                        "Project not found"
                    ],
                    "workflow": [],
                },
            )

        newName = getattr(
            payload,
            "runName",
            None,
        )

        newComment = getattr(
            payload,
            "comment",
            "",
        )

        if newName is None:
            return JSONResponse(
                status_code=(
                    status
                    .HTTP_422_UNPROCESSABLE_ENTITY
                ),
                content={
                    "status": 1,
                    "errors": [
                        "Missing name"
                    ],
                    "workflow": [],
                },
            )

        newNameText = str(
            newName
        )

        if (
                newNameText != ""
                and not newNameText.strip()
        ):
            return JSONResponse(
                status_code=(
                    status
                    .HTTP_422_UNPROCESSABLE_ENTITY
                ),
                content={
                    "status": 1,
                    "errors": [
                        "Missing name"
                    ],
                    "workflow": [],
                },
            )

        renameResult = (
            service.renameProtocol(
                mapper=mapper,
                projectId=projectId,
                protocolId=protocolId,
                newName=(
                    newNameText.strip()
                ),
                newComment=str(
                    newComment or ""
                ).strip(),
                protocolIdIsScipionId=True,
            )
            or {}
        )

        return {
            "status": renameResult.get(
                "status",
                0,
            ),
            "errors": renameResult.get(
                "errors",
                [],
            ),
            "workflow": [],
            "protocolsCount": 1,
            "dependenciesCount": 0,
        }

    except HTTPException as error:
        return JSONResponse(
            status_code=error.status_code,
            content={
                "status": 1,
                "errors": _normalizeErrors(
                    error.detail
                ),
                "workflow": [],
            },
        )

    except Exception as error:
        logger.exception(
            "Error renaming protocol. "
            "projectId=%s protocolId=%s",
            projectId,
            protocolId,
        )

        return JSONResponse(
            status_code=(
                status
                .HTTP_500_INTERNAL_SERVER_ERROR
            ),
            content={
                "status": 1,
                "errors": [
                    str(error)
                ],
                "workflow": [],
            },
        )


@router.post("/{projectId}/protocols/duplicate", response_model=Any, status_code=status.HTTP_201_CREATED)
def duplicateProtocol(
    projectId: int,
    payload: DuplicatePayload = None,
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    project = service.loadPostgresqlRuntimeProjectForMutation(
        mapper=mapper,
        projectId=projectId,
        currentUser=currentUser,
    )
    if not project:
        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND,
            content={"status": 1,
                     "errors": ["Project not found"],
                     "workflow": []},
        )

    try:
        items = getattr(payload, "items", None) if payload is not None else None
        if not items:
            return JSONResponse(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                content={"status": 1,
                         "errors": ["Missing items"],
                         "workflow": []},
            )

        result = service.duplicateProtocol(
            mapper,
            projectId,
            items,
            protocolIdIsScipionId=True,
        ) or {}
        workflow = []

        refreshedProject = service.getProjectById(
            mapper,
            projectId,
            currentUser,
        )

        if refreshedProject:
            workflow = refreshedProject.get("protocols", [])
        # Keep 201 on success, but still return unified schema
        response = {
            "status": result.get("status", 0),
            "errors": result.get("errors", []),
            "workflow": workflow,
            "duplicated": result.get("duplicated", []),
        }

        return _appendProtocolSyncCounts(response, result)

    except HTTPException as e:
        return JSONResponse(
            status_code=e.status_code,
            content={"status": 1,
                     "errors": _normalizeErrors(e.detail),
                     "workflow": []},
        )
    except Exception as e:
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"status": 1,
                     "errors": [str(e)],
                     "workflow": []},
        )


@router.post("/{projectId}/protocols/delete", response_model=Any, status_code=status.HTTP_200_OK)
def deleteProtocol(
    projectId: int,
    payload: DeletePayload = None,
    includeWorkflow: bool = Query(True, description="Rebuild and return the workflow afterwards"),
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    try:
        project = service.loadPostgresqlRuntimeProjectForMutation(
            mapper=mapper,
            projectId=projectId,
            currentUser=currentUser,
        )
        if not project:
            return JSONResponse(
                status_code=status.HTTP_404_NOT_FOUND,
                content={"status": 1,
                         "errors": ["Project not found"],
                         "workflow": []},
            )

        protocolIds = getattr(payload, "protocolIds", None) if payload is not None else None
        if not protocolIds:
            return JSONResponse(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                content={"status": 1,
                         "errors": ["Missing protocolIds"],
                         "workflow": []},
            )

        result = service.deleteProtocol(
            mapper,
            projectId,
            protocolIds,
            protocolIdIsScipionId=True,
            requestedBy=currentUser.get("email") or currentUser.get("id"),
        ) or {}
        workflow = []

        refreshedProject = service.getProjectById(
            mapper,
            projectId,
            currentUser,
        ) if includeWorkflow else None

        if refreshedProject:
            workflow = refreshedProject.get("protocols", [])

        response = {
            "status": result.get("status", 0),
            "errors": result.get("errors", []),
            "workflow": workflow,
        }

        for key in ("message", "deleteInfo", "runtimeCleanup"):
            value = result.get(key)
            if value is not None:
                response[key] = value

        return _appendProtocolSyncCounts(response, result)

    except HTTPException as e:
        return JSONResponse(
            status_code=e.status_code,
            content={
                "status": 1,
                "errors": _normalizeErrors(e.detail),
                "workflow": [],
            },
        )

    except Exception as e:
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={
                "status": 1,
                "errors": _normalizeErrors(str(e)),
                "workflow": [],
            },
        )


@router.get("/{projectId}/protocols/{protocolId}/workflow-execution/preflight", response_model=Any, status_code=status.HTTP_200_OK)
def protocolWorkflowExecutionPreflight(projectId: int, protocolId: int, mode: Literal["continue", "restart"] = Query(...), currentUser=Depends(getCurrentUser), mapper: PostgresqlFlatMapper = Depends(getMapper), service: ProjectService = Depends(getProjectService)):
    project = service.loadPostgresqlRuntimeProjectForMutation(mapper=mapper, projectId=projectId, currentUser=currentUser)

    if not project:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Project not found")

    return service.getProtocolWorkflowExecutionPreflight(mapper=mapper, projectId=projectId, protocolId=protocolId, mode=mode)


@router.post("/{projectId}/protocols/{protocolId}/workflow-execution", response_model=Any, status_code=status.HTTP_200_OK)
def executeProtocolWorkflow(projectId: int, protocolId: int, payload: ProtocolWorkflowExecutionRequest, currentUser=Depends(getCurrentUser), mapper: PostgresqlFlatMapper = Depends(getMapper), service: ProjectService = Depends(getProjectService)):
    project = service.loadPostgresqlRuntimeProjectForMutation(mapper=mapper, projectId=projectId, currentUser=currentUser)

    if not project:
        return JSONResponse(status_code=status.HTTP_404_NOT_FOUND, content={"status": 1, "errors": ["Project not found"], "workflow": []})

    try:
        result = service.executeProtocolWorkflow(mapper=mapper,
                                                 projectId=projectId,
                                                 protocolId=protocolId,
                                                 protocolClassName=payload.protocolClassName,
                                                 params=payload.params,
                                                 mode=payload.mode,
                                                 scope=payload.scope,
                                                 currentUserId=currentUser["id"],) or {}
        refreshedProject = service.getProjectById(mapper, projectId, currentUser)
        workflow = refreshedProject.get("protocols", []) if refreshedProject else []
        return {"status": result.get("status", 0), "errors": result.get("errors", []), "workflow": workflow, "workflowExecution": result.get("workflowExecution")}
    except HTTPException as error:
        return JSONResponse(status_code=error.status_code, content={"status": 1, "errors": _normalizeErrors(error.detail), "workflow": []})
    except Exception as error:
        logger.exception("Failed to execute protocol workflow. projectId=%s protocolId=%s", projectId, protocolId)
        return JSONResponse(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, content={"status": 1, "errors": [str(error)], "workflow": []})

@router.post(
    "/{projectId}/protocols/{protocolId}/restart-all",
    response_model=Any,
    status_code=status.HTTP_200_OK,
)
def restartProtocolAll(
    projectId: int,
    protocolId: int,
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    project = service.loadPostgresqlRuntimeProjectForMutation(
        mapper=mapper,
        projectId=projectId,
        currentUser=currentUser,
    )
    if not project:
        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND,
            content={"status": 1,
                     "errors": ["Project not found"],
                     "workflow": []},
        )

    try:
        result = service.restartProtocolAll(
            mapper=mapper,
            projectId=projectId,
            protocolId=protocolId,
            currentUserId=currentUser["id"],
        )

        workflow = []

        refreshedProject = service.getProjectById(
            mapper,
            projectId,
            currentUser,
        )

        if refreshedProject:
            workflow = refreshedProject.get("protocols", [])

        response = {
            "status": result.get("status", 0),
            "errors": result.get("errors", []),
            "workflow": workflow,
        }

        return _appendProtocolSyncCounts(response, result)

    except HTTPException as e:
        return JSONResponse(
            status_code=e.status_code,
            content={"status": 1,
                     "errors": _normalizeErrors(e.detail),
                     "workflow": []},
        )
    except Exception as e:
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"status": 1,
                     "errors": [str(e)],
                     "workflow": []},
        )


@router.post(
    "/{projectId}/protocols/{protocolId}/continue-all",
    response_model=Any,
    status_code=status.HTTP_200_OK,
)
def continueProtocolAll(
    projectId: int,
    protocolId: int,
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    project = service.loadPostgresqlRuntimeProjectForMutation(
        mapper=mapper,
        projectId=projectId,
        currentUser=currentUser,
    )
    if not project:
        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND,
            content={"status": 1, "errors": ["Project not found"], "workflow": []},
        )

    try:
        result = service.continueProtocolAll(
            mapper=mapper,
            projectId=projectId,
            protocolId=protocolId,
            currentUserId=currentUser["id"],
        )
        workflow = []

        refreshedProject = service.getProjectById(
            mapper,
            projectId,
            currentUser,
        )

        if refreshedProject:
            workflow = refreshedProject.get("protocols", [])

        response = {
            "status": result.get("status", 0),
            "errors": result.get("errors", []),
            "workflow": workflow,
        }

        return _appendProtocolSyncCounts(response, result)

    except HTTPException as e:
        return JSONResponse(
            status_code=e.status_code,
            content={"status": 1, "errors": _normalizeErrors(e.detail), "workflow": []},
        )
    except Exception as e:
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"status": 1, "errors": [str(e)], "workflow": []},
        )


@router.post(
    "/{projectId}/protocols/{protocolId}/reset-from",
    response_model=Any,
    status_code=status.HTTP_200_OK,
)
def resetProtocolFrom(
    projectId: int,
    protocolId: int,
    includeWorkflow: bool = Query(True, description="Rebuild and return the workflow afterwards"),
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    project = service.loadPostgresqlRuntimeProjectForMutation(
        mapper=mapper,
        projectId=projectId,
        currentUser=currentUser,
    )
    if not project:
        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND,
            content={"status": 1, "errors": ["Project not found"], "workflow": []},
        )

    try:
        result = service.resetProtocolFrom(mapper, projectId, protocolId)

        workflow = []

        refreshedProject = service.getProjectById(
            mapper,
            projectId,
            currentUser,
        ) if includeWorkflow else None

        if refreshedProject:
            workflow = refreshedProject.get("protocols", [])

        response = {
            "status": result.get("status", 0),
            "errors": result.get("errors", []),
            "workflow": workflow,
        }

        return _appendProtocolSyncCounts(response, result)

    except HTTPException as e:
        return JSONResponse(
            status_code=e.status_code,
            content={"status": 1, "errors": _normalizeErrors(e.detail), "workflow": []},
        )
    except Exception as e:
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"status": 1, "errors": [str(e)], "workflow": []},
        )


@router.post("/{projectId}/protocols/stop", response_model=Any, status_code=status.HTTP_200_OK)
def stopProtocol(
    projectId: int,
    payload: DeletePayload = None,
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    project = service.loadPostgresqlRuntimeProjectForMutation(
        mapper=mapper,
        projectId=projectId,
        currentUser=currentUser,
    )
    if not project:
        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND,
            content={"status": 1,
                     "errors": ["Project not found"],
                     "workflow": []},
        )

    try:
        protocolIds = getattr(payload, "protocolIds", None) if payload is not None else None
        if not protocolIds:
            return JSONResponse(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                content={"status": 1,
                         "errors": ["Missing protocolIds"],
                         "workflow": []},
            )

        result = service.stopProtocol(
            mapper,
            projectId,
            protocolIds,
            protocolIdIsScipionId=True,
        )

        workflow = []

        refreshedProject = service.getProjectById(
            mapper,
            projectId,
            currentUser,
        )

        if refreshedProject:
            workflow = refreshedProject.get("protocols", [])

        response = {
            "status": result.get("status", 0),
            "errors": result.get("errors", []),
            "workflow": workflow,
        }

        return _appendProtocolSyncCounts(response, result)

    except HTTPException as e:
        return JSONResponse(
            status_code=e.status_code,
            content={"status": 1,
                     "errors": _normalizeErrors(e.detail),
                     "workflow": []},
        )
    except Exception as e:
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"status": 1,
                     "errors": [str(e)],
                     "workflow": []},
        )

# ======================================================================
#                            PROTOCOL LOGS
# ======================================================================

class LogChannelOut(BaseModel):
    id: str
    label: Optional[str] = None
    order: Optional[int] = None


class LogChunkOut(BaseModel):
    channelId: str
    text: str
    nextOffset: int
    hasMore: Optional[bool] = None


class LogsPollResponse(BaseModel):
    chunks: List[LogChunkOut]
    done: bool = False


def _ensureDefaultLogChannels(channels: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    # ensureDefaultChannels
    byId = {str(c.get("id")): c for c in (channels or []) if isinstance(c, dict) and c.get("id")}

    defaults = [
        {"id": "stdout", "label": "Output", "order": 10},
        {"id": "stderr", "label": "Errors", "order": 20},
        {"id": "schedule", "label": "Schedule", "order": 30},
    ]

    for d in defaults:
        if d["id"] not in byId:
            byId[d["id"]] = dict(d)
        else:
            # mergeDefaults
            if not byId[d["id"]].get("label"):
                byId[d["id"]]["label"] = d["label"]
            if byId[d["id"]].get("order") is None:
                byId[d["id"]]["order"] = d["order"]

    out = list(byId.values())
    out.sort(key=lambda x: (x.get("order") is None, x.get("order", 10**9), str(x.get("id", ""))))
    return out


def _coerceOffsets(payload: Any) -> Dict[str, int]:
    # coerceOffsets
    if payload is None:
        return {}

    if isinstance(payload, dict):
        raw = payload.get("offsets") or payload.get("channels") or {}
    else:
        raw = getattr(payload, "offsets", None) or getattr(payload, "channels", None) or {}

    offsets: Dict[str, int] = {}
    if isinstance(raw, dict):
        for k, v in raw.items():
            try:
                offsets[str(k)] = int(v)
            except Exception:
                offsets[str(k)] = 0
    return offsets


def _coerceInt(payload: Any, key: str, default: Optional[int] = None) -> Optional[int]:
    # coerceInt
    if payload is None:
        return default
    val = payload.get(key) if isinstance(payload, dict) else getattr(payload, key, None)
    if val is None:
        return default
    try:
        return int(val)
    except Exception:
        return default


@router.get(
    "/{projectId}/protocols/{protocolId}/logs/channels",
    response_model=Any,
    status_code=status.HTTP_200_OK,
)
def listProtocolLogChannels(
    projectId: int,
    protocolId: int,
    includeDefault: bool = Query(True, description="If true, always include stdout/stderr/schedule"),
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    # listProtocolLogChannels
    project = service.getProjectDbRow(mapper, projectId, currentUser)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    try:
        channels = service.listProtocolLogChannelsService(
            projectId=projectId,
            protocolId=protocolId,
            mapper=mapper,
            currentUser=currentUser,
            protocolIdIsScipionId=True,
        )

        # normalizeChannels
        if isinstance(channels, dict) and isinstance(channels.get("channels"), list):
            channels = channels.get("channels")
        if channels is None:
            channels = []
        if not isinstance(channels, list):
            channels = []

        channelDicts: List[Dict[str, Any]] = []
        for c in channels:
            if isinstance(c, dict) and c.get("id"):
                channelDicts.append(c)
            elif isinstance(c, str):
                channelDicts.append({"id": c})

        # if includeDefault:
        #     channelDicts = _ensureDefaultLogChannels(channelDicts)

        return {"channels": channelDicts}

    except Exception as e:
        logger.exception("Error in listProtocolLogChannels: %s", e)
        raise HTTPException(status_code=500, detail=f"Failed to load log channels: {e}")


@router.get(
    "/{projectId}/protocols/{protocolId}/logs/raw",
    status_code=status.HTTP_200_OK,
)
def getProtocolLogRaw(
    projectId: int,
    protocolId: int,
    channel: str = Query(..., pattern="^(stdout|stderr|schedule)$"),
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    """Stream every byte from one authorized protocol log channel.

    Streaming avoids JSON window-boundary Unicode corruption and avoids
    reading the entire (potentially enormous) log into Python memory.
    """
    project = service.getProjectDbRow(mapper, projectId, currentUser)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    path = service.getProtocolLogPathService(
        projectId=projectId,
        protocolId=protocolId,
        channel=channel,
        mapper=mapper,
        currentUser=currentUser,
        protocolIdIsScipionId=True,
    )
    if not path or not os.path.isfile(path):
        raise HTTPException(status_code=404, detail="Protocol log not found")

    # Capture a fixed length: the protocol may still be writing this file.
    size = os.path.getsize(path)

    def chunks():
        remaining = size
        with open(path, "rb") as handle:
            while remaining > 0:
                block = handle.read(min(262144, remaining))
                if not block:
                    break
                remaining -= len(block)
                yield block

    return StreamingResponse(
        chunks(),
        media_type="text/plain; charset=utf-8",
        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
    )


@router.get(
    "/{projectId}/protocols/{protocolId}/logs/window",
    response_model=Any,
    status_code=status.HTTP_200_OK,
)
def getProtocolLogWindow(
    projectId: int,
    protocolId: int,
    channel: str = Query(..., pattern="^(stdout|stderr|schedule)$"),
    endOffset: Optional[int] = Query(None, ge=0),
    maxBytes: int = Query(65536, ge=1, le=1048576),
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    project = service.getProjectDbRow(mapper, projectId, currentUser)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    return service.readProtocolLogWindowService(
        projectId=projectId,
        protocolId=protocolId,
        channel=channel,
        endOffset=endOffset,
        maxBytes=maxBytes,
        mapper=mapper,
        currentUser=currentUser,
        protocolIdIsScipionId=True,
    )


@router.get(
    "/{projectId}/protocols/{protocolId}/logs/search",
    response_model=Any,
    status_code=status.HTTP_200_OK,
)
def searchProtocolLogs(
    projectId: int,
    protocolId: int,
    channel: str = Query(...),
    query: str = Query(...),
    startOffset: int = Query(0, ge=0),
    maxMatches: int = Query(100, ge=1, le=200),
    maxScanBytes: int = Query(1048576, ge=1, le=4194304),
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    project = service.getProjectDbRow(mapper, projectId, currentUser)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    if channel not in ("stdout", "stderr", "schedule"):
        raise HTTPException(status_code=422, detail="Invalid log channel")
    if not query.strip() or len(query) > 256:
        raise HTTPException(status_code=422, detail="Invalid search query")
    return service.searchProtocolLogsService(
        projectId=projectId, protocolId=protocolId, channel=channel,
        query=query, startOffset=startOffset, maxMatches=maxMatches,
        maxScanBytes=maxScanBytes, mapper=mapper, currentUser=currentUser,
        protocolIdIsScipionId=True,
    )


@router.post(
    "/{projectId}/protocols/{protocolId}/logs/chunk",
    response_model=Any,
    status_code=status.HTTP_200_OK,
)
def pollProtocolLogs(
    projectId: int,
    protocolId: int,
    payload: Any = Body(...),
    includeDefault: bool = Query(False, description="If true, always poll stdout/stderr/schedule keys"),
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    # pollProtocolLogs
    project = service.getProjectDbRow(mapper, projectId, currentUser)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    try:
        offsets = _coerceOffsets(payload) or {}

        if includeDefault:
            # ensureDefaultOffsets
            for k in ("stdout", "stderr", "schedule"):
                offsets.setdefault(k, 0)

        maxBytes = _coerceInt(payload, "maxBytes", 65536)
        maxLines = _coerceInt(payload, "maxLines", 2000)

        result = service.pollProtocolLogsService(
            projectId=projectId,
            protocolId=protocolId,
            offsets=offsets,
            maxBytes=maxBytes,
            maxLines=maxLines,
            mapper=mapper,
            currentUser=currentUser,
            protocolIdIsScipionId=True,
        )

        # normalizePollResponse
        if not isinstance(result, dict):
            return {"chunks": [], "done": False}

        rawChannels = result.get("channels") or {}

        # normalizeChannelsToDict
        channelsDict: Dict[str, Dict[str, Any]] = {}
        if isinstance(rawChannels, dict):
            for k, v in rawChannels.items():
                if isinstance(v, dict):
                    channelsDict[str(k)] = v
                else:
                    channelsDict[str(k)] = {}
        elif isinstance(rawChannels, list):
            # optionalSupportForListShape: [{"id":"...", ...}]
            for item in rawChannels:
                if isinstance(item, dict):
                    cid = item.get("id") or item.get("channel") or item.get("name")
                    if cid:
                        channelsDict[str(cid)] = item

        # decideWhichChannelsToReturn
        requestedIds = list(offsets.keys())
        if not requestedIds:
            # ifClientDidNotSendOffsetsUseServiceKeys
            requestedIds = list(channelsDict.keys())

        # unionWithServiceKeysSoYouDon’tSilentlyDropDynamicChannels
        # if youOnlyWantRequestedRemoveThisBlock
        for cid in channelsDict.keys():
            if cid not in offsets:
                offsets[cid] = 0
                requestedIds.append(cid)

        chunks = []
        anyTruncated = False

        for channelId in requestedIds:
            ch = channelsDict.get(channelId) or {}
            truncated = bool(ch.get("truncated", False))
            anyTruncated = anyTruncated or truncated

            chunks.append({
                "channel": channelId,
                "content": ch.get("content", "") or "",
                "offset": int(ch.get("offset", offsets.get(channelId, 0)) or 0),
                # "resetOffset": bool(ch.get("resetOffset", False)),
                # "truncated": truncated,
                # "exists": bool(ch.get("exists", False)),
                # "path": ch.get("path", "") or "",
                # "bytesRead": int(ch.get("bytesRead", 0) or 0),
                # "linesRead": int(ch.get("linesRead", 0) or 0),
                # "sizeBytes": int(ch.get("sizeBytes", 0) or 0),
            })

        done = not anyTruncated
        return {"chunks": chunks}

    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Error in pollProtocolLogs: %s", e)
        raise HTTPException(status_code=500, detail=f"Failed to poll logs: {e}")


# ======================================================================
#                FS REMOTE: list / preview / download
# ======================================================================

def _fsBrowserRoot(projectId: int, protocolId: Union[int, str], scope: str, currentUser,
                   mapper: PostgresqlFlatMapper, service: ProjectService):
    """The browsing boundary of a file browser request (see fs_browser).

    Only the user's access to the project is checked: the protocol folder
    comes from the database, so browsing never loads the project.
    """
    from app.backend.api.services import fs_browser

    if fs_browser.isImportMode(projectId, protocolId):
        return fs_browser.resolveBrowserRoot(mapper, projectId, protocolId, None)
    dbProj = service.getProjectDbRow(mapper, projectId, currentUser)
    if not dbProj:
        raise HTTPException(status_code=404, detail="Project not found")
    return fs_browser.resolveBrowserRoot(mapper, projectId, protocolId, str(dbProj["name"]), scope,
                                         canBrowseServer=hasPermission(currentUser, "files.browseServer"))


def _fsTarget(browser, path: str, folder: bool = False):
    """The path a request names, if the browser may reach it (403 otherwise)."""
    from app.backend.api.services import fs_browser

    target = FileHandlers(None)._resolveWithinRoot(browser.root, path)
    fs_browser.checkAllowed(browser, target, folder=folder)
    return target


_FS_SCOPE = Query(
    "project",
    description="project: inside the project folder; filesystem: the whole filesystem (read only).",
)


@router.get("/{projectId}/protocols/{protocolId}/fs/start-path", response_model=Any)
def getProtocolPath(
    projectId: int,
    protocolId: str,
    scope: Literal["project", "filesystem"] = _FS_SCOPE,
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    return _fsBrowserRoot(projectId, protocolId, scope, currentUser, mapper, service).toDict()


@router.get("/{projectId}/protocols/{protocolId}/fs/list", response_model=Any)
def listProtocolDir(
    projectId: int,
    protocolId: Union[int, str],
    path: str = Query("", description="Path relative to the browser root (rootAbs); empty lists the root."),
    scope: Literal["project", "filesystem"] = _FS_SCOPE,
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    from app.backend.api.services import fs_browser

    browser = _fsBrowserRoot(projectId, protocolId, scope, currentUser, mapper, service)
    folder = _fsTarget(browser, path, folder=True)
    return fs_browser.filterListing(browser, folder, FileHandlers(None).listRemoteDirectoryUnderRoot(browser.root, path))


@router.get("/{projectId}/protocols/{protocolId}/fs/preview2", response_model=None)
def previewProtocolText(
    projectId: int,
    protocolId: Union[int, str],
    path: str = Query(..., description="File path relative to the browser root"),
    scope: Literal["project", "filesystem"] = _FS_SCOPE,
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    browser = _fsBrowserRoot(projectId, protocolId, scope, currentUser, mapper, service)
    _fsTarget(browser, path)
    return FileHandlers(None).previewTextFileUnderRoot(browser.root, path)


@router.get("/{projectId}/protocols/{protocolId}/fs/preview", response_model=None)
def previewRemoteEntry(
    projectId: int,
    protocolId: Union[int, str],
    path: str = Query(..., description="File path relative to the browser root"),
    scope: Literal["project", "filesystem"] = _FS_SCOPE,
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    browser = _fsBrowserRoot(projectId, protocolId, scope, currentUser, mapper, service)
    _fsTarget(browser, path)
    return FileHandlers(None).previewRemoteEntryUnderRoot(
        browser.root, path, databaseInspector=service._inspectScipionSqliteDatabase)


@router.get("/{projectId}/protocols/{protocolId}/fs/download", response_model=None)
def previewProtocolImageFile(
    projectId: int,
    protocolId: Union[int, str],
    path: str = Query(..., description="File path relative to the browser root"),
    inline: bool = Query(False, description="If true, send Content-Disposition inline"),
    scope: Literal["project", "filesystem"] = _FS_SCOPE,
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    if not inline:
        # Shown inside the page it is a preview; saved, it is a download
        checkPermission(currentUser, "files.download")
    browser = _fsBrowserRoot(projectId, protocolId, scope, currentUser, mapper, service)
    _fsTarget(browser, path)
    return FileHandlers(None).previewImageFileUnderRoot(browser.root, path, inline)


class FsDownloadLinkRequest(BaseModel):
    path: str = Field(..., min_length=1)
    scope: Literal["project", "filesystem"] = "project"


@router.post("/{projectId}/protocols/{protocolId}/fs/download-link", response_model=Any)
def createFsDownloadLink(
    projectId: int,
    protocolId: Union[int, str],
    payload: FsDownloadLinkRequest,
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    """A short-lived signed link to download one file with the browser's own download manager."""
    from app.backend.api.services import fs_download_token

    browser = _fsBrowserRoot(projectId, protocolId, payload.scope, currentUser, mapper, service)
    target = _fsTarget(browser, payload.path)
    if not target.is_file():
        raise HTTPException(status_code=404, detail="File not found")
    grant = fs_download_token.signDownload(str(target), int(currentUser["id"]), int(projectId))
    token = fs_download_token.encodeGrant(grant)
    return {
        "url": f"/projects/{projectId}/protocols/{quote(str(protocolId), safe='')}/fs/download-file?token={token}",
        "expiresAt": grant.expiresAt,
        "name": target.name,
        "size": target.stat().st_size,
    }


@publicRouter.get("/{projectId}/protocols/{protocolId}/fs/download-file", response_model=None)
def downloadFsFile(
    projectId: int,
    protocolId: Union[int, str],
    token: str = Query(..., description="A link from fs/download-link"),
):
    """Download a file of a signed link (no bearer token: a plain browser download).

    Sent in chunks, with range requests, so big files neither fill the server's
    memory nor start over when the connection drops.
    """
    from app.backend.api.services import fs_download_token

    grant = fs_download_token.readDownloadToken(token, projectId)
    if grant is None:
        raise HTTPException(status_code=403, detail="The download link is invalid or has expired")
    if not os.path.isfile(grant.path):
        raise HTTPException(status_code=404, detail="File not found")
    return FileResponse(grant.path, filename=os.path.basename(grant.path),
                        headers={"Cache-Control": "private, no-store"})


@router.post(
    "/{projectId}/protocols/export",
    response_model=Any,
    status_code=status.HTTP_200_OK,
)
def exportProtocols(
    projectId: int,
    payload: ExportProtocolsRequest,
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    project = (
        service
        .loadPostgresqlRuntimeProjectForMutation(
            mapper=mapper,
            projectId=projectId,
            currentUser=currentUser,
        )
    )
    if not project:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Project not found",
        )

    try:
        return service.exportProtocolsService(
            mapper=mapper,
            projectId=projectId,
            currentUser=currentUser,
            payload=payload,
            protocolIdIsScipionId=True,
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Error in exportProtocols: %s", e)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to export protocols: {e}",
        )


@router.post(
    "/{projectId}/protocols/export-workflow",
    response_model=Any,
    status_code=status.HTTP_200_OK,
)
def exportWorkflowProtocols(
    projectId: int,
    payload: WorkflowExportRequest,
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    project = (
        service
        .loadPostgresqlRuntimeProjectForMutation(
            mapper=mapper,
            projectId=projectId,
            currentUser=currentUser,
        )
    )
    if not project:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Project not found",
        )

    try:
        return service.exportWorkflowProtocolsService(
            mapper=mapper,
            projectId=projectId,
            currentUser=currentUser,
            payload=payload,
            protocolIdIsScipionId=True,
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Error in exportWorkflowProtocols: %s", e)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to export workflow protocols: {e}",
        )


@router.post(
    "/{projectId}/protocols/import-workflow",
    response_model=Any,
    status_code=status.HTTP_200_OK,
)
def importWorkflowProtocols(
    projectId: int,
    payload: WorkflowImportRequest,
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    project = (
        service
        .loadPostgresqlRuntimeProjectForMutation(
            mapper=mapper,
            projectId=projectId,
            currentUser=currentUser,
        )
    )
    if not project:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Project not found",
        )

    try:
        return service.importWorkflowProtocolsService(
            mapper=mapper,
            projectId=projectId,
            currentUser=currentUser,
            payload=payload,
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Error in importWorkflowProtocols: %s", e)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to import workflow protocols: {e}",
        )


@router.post(
    "/{projectId}/protocols/{protocolId}/fs/write",
    response_model=Any,
    status_code=status.HTTP_200_OK,
)
def writeRemoteFile(
    projectId: int,
    protocolId: Union[int, str],
    payload: RemoteFileWriteRequest,
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    """Write a text file: inside the project, or a JSON file in the import area (see fs_browser)."""
    from app.backend.api.services import fs_browser

    browser = _fsBrowserRoot(projectId, protocolId, "project", currentUser, mapper, service)
    targetPath = fs_browser.writableTarget(browser, getattr(payload, "path", ""))
    if targetPath.exists() and targetPath.is_dir():
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail="Destination path points to a directory")
    content = "" if payload.content is None else str(payload.content)
    try:
        targetPath.parent.mkdir(parents=True, exist_ok=True)
        targetPath.write_text(content, encoding="utf-8")
    except OSError as e:
        logger.exception("Error in writeRemoteFile: %s", e)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                            detail=f"Failed to write remote file: {e}")
    return {
        "success": True,
        "path": str(targetPath),
        "size": targetPath.stat().st_size,
        "mimeType": getattr(payload, "mimeType", None) or "application/json",
    }


@router.get(
    "/{projectId}/protocols/{protocolId}/outputpreview/{outputName}",
    response_model=None,
)
async def previewOutput(
    projectId: int,
    protocolId: Union[int, str],
    outputName: str,
    request: Request,
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(
        getMapper
    ),
    service: ProjectService = Depends(
        getProjectService
    ),
):
    requestStartedAt = perf_counter()

    cmapHeader = (
        request.headers.get(
            "x-scipion-colormap"
        )
        or request.headers.get(
            "x-preview-colormap"
        )
        or request.headers.get(
            "x-colormap"
        )
        or request.headers.get(
            "scipion-colormap"
        )
        or request.headers.get(
            "colormap"
        )
    )

    cmapQuery = (
        request.query_params.get(
            "cmap"
        )
        or request.query_params.get(
            "colormap"
        )
    )

    fastPathStartedAt = (
        perf_counter()
    )

    fastPreview = await run_in_threadpool(
        service
        .tryRenderPostgresqlMovieOutputPreviewService,
        mapper=mapper,
        projectId=projectId,
        protocolId=protocolId,
        outputName=outputName,
        currentUser=currentUser,
        protocolIdIsScipionId=True,
    )

    fastPathMs = (
        perf_counter()
        - fastPathStartedAt
    ) * 1000

    if fastPreview is not None:
        totalMs = (
            perf_counter()
            - requestStartedAt
        ) * 1000

        fastPreview.headers[
            "Server-Timing"
        ] = (
            f"fastpath;dur={fastPathMs:.1f}, "
            f"total;dur={totalMs:.1f}"
        )

        fastPreview.headers[
            "Vary"
        ] = "Authorization"

        exposedHeaders = [
            header.strip()
            for header in (
                fastPreview.headers.get(
                    "Access-Control-Expose-Headers",
                    "",
                )
                or ""
            ).split(",")
            if header.strip()
        ]

        for headerName in (
                "Server-Timing",
                "X-Preview-Fast-Path",
        ):
            if (
                    headerName
                    not in exposedHeaders
            ):
                exposedHeaders.append(
                    headerName
                )

        fastPreview.headers[
            "Access-Control-Expose-Headers"
        ] = ", ".join(
            exposedHeaders
        )

        logger.info(
            "PostgreSQL movie preview fast path. "
            "projectId=%s protocolId=%s "
            "outputName=%s durationMs=%.1f",
            projectId,
            protocolId,
            outputName,
            totalMs,
        )

        return fastPreview

    return await runOutputPreviewInProcess(
        projectId=projectId,
        protocolId=protocolId,
        outputName=outputName,
        userId=int(
            currentUser["id"]
        ),
        requestHeaders=dict(
            request.headers
        ),
        colormap=(
            cmapHeader
            or cmapQuery
        ),
        protocolIdIsScipionId=True,
    )


# ==============================================================================
#                ANALYZE RESULTS: Resolve viewer
# ==============================================================================

from fastapi import Body

@router.get("/{projectId}/protocols/{protocolId}/viewers", response_model=Any)
def listPersistedProtocolViewers(
    projectId: int,
    protocolId: int,
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    """Read-only, advisory viewer candidates for the PostgreSQL protocol ID."""
    project = service.getProjectDbRow(mapper, projectId, currentUser)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    snapshot = getScipionViewerResolutionSnapshot()
    try:
        result = resolvePersistedProtocolViewerCandidates(
            mapper=mapper,
            project_id=projectId,
            protocol_id=protocolId,
            snapshot=snapshot,
        )
        result["runtimePreviewAvailable"] = isProtocolViewerRuntimePreviewAvailable(currentUser)
        if result["runtimePreviewAvailable"] and result.get("viewers"):
            # The user may open a viewer next: warm its worker up meanwhile.
            from app.backend.api.services.protocol_viewer_dynamic_form_service import (
                prestartViewerWorkers,
            )
            prestartViewerWorkers()
        return result
    except PersistedProtocolViewerError as exc:
        if exc.code in ("not_found", "unregistered_class"):
            code = 404 if exc.code == "not_found" else 409
        else:
            code = 409 if exc.code in ("ambiguous_class", "invalid_row", "identity_mismatch") else 422
        raise HTTPException(status_code=code, detail=str(exc)) from exc


class ProtocolViewerTarget(BaseModel):
    """An output of the protocol (or one item of it, by its Scipion id): what a viewer of objects shows."""
    outputName: StrictStr = Field(..., min_length=1, max_length=128)
    itemId: Optional[Union[StrictInt, StrictStr]] = None

    class Config:
        extra = "forbid"

    def toWorker(self) -> Dict[str, Any]:
        itemId = self.itemId
        if isinstance(itemId, str):
            if not itemId.strip():
                itemId = None
            elif itemId.strip().isdigit():
                itemId = int(itemId.strip())
            else:
                raise HTTPException(status_code=422, detail="invalid_identity")
        return {"outputName": self.outputName, "itemId": itemId}


class ProtocolViewerRuntimePreviewRequest(BaseModel):
    viewerId: StrictStr = Field(..., min_length=1, max_length=255)
    target: Optional[ProtocolViewerTarget] = None

    class Config:
        extra = "forbid"


@router.post(
    "/{projectId}/protocols/{protocolId}/viewers/runtime-preview",
    response_model=Any,
)
def inspectProtocolViewerRuntimeForm(
    projectId: int,
    protocolId: int,
    payload: ProtocolViewerRuntimePreviewRequest,
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    """The runtime form of a protocol viewer, for any user with project access."""
    if not isProtocolViewerRuntimePreviewAvailable(currentUser):
        raise HTTPException(status_code=404, detail="preview_unavailable")
    # Existing ownership/access checks precede plugin discovery and child spawn.
    project = service.getProjectDbRow(mapper, projectId, currentUser)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    snapshot = getScipionViewerResolutionSnapshot()
    try:
        return requestProtocolViewerRuntimePreview(
            mapper=mapper, current_user=currentUser, project_id=projectId,
            protocol_id=protocolId, viewer_id=payload.viewerId,
            snapshot=snapshot,
            target=payload.target.toWorker() if payload.target else None,
        )
    except ProtocolViewerRuntimePreviewHttpError as exc:
        status_code = {
            "preview_disabled": 404, "unauthenticated": 401,
            "invalid_identity": 422, "invalid_context": 422,
            "invalid_preview": 502,
        }.get(exc.code, 400)
        raise HTTPException(status_code=status_code, detail=exc.code) from exc
    except DynamicProtocolViewerFormError as exc:
        status_code = {
            "evaluation_disabled": 404, "unauthorized": 403,
            "viewer_not_applicable": 404,
            "invalid_identity": 422, "invalid_timeout": 422,
            "worker_timeout": 504, "worker_unavailable": 503,
        }.get(exc.code, 502)
        raise HTTPException(status_code=status_code, detail=exc.code) from exc
    except PersistedProtocolViewerError as exc:
        raise HTTPException(status_code=404 if exc.code == "not_found" else 409,
                            detail=exc.code) from None


class ProtocolViewerActionRequest(BaseModel):
    viewerId: StrictStr = Field(..., min_length=1, max_length=255)
    action: StrictStr = Field(..., min_length=1, max_length=128)
    values: Dict[str, Union[StrictBool, StrictInt, StrictFloat, StrictStr, None]] = Field(
        default_factory=dict)
    target: Optional[ProtocolViewerTarget] = None
    # The browser is on another computer: the programs open in a window of the web
    inBrowser: StrictBool = False

    class Config:
        extra = "forbid"


_PROTOCOL_VIEWER_ACTION_STATUS = {
    "evaluation_disabled": 404, "unauthorized": 403,
    "viewer_not_applicable": 404, "unknown_action": 404,
    "invalid_identity": 422, "invalid_values": 422,
    "validation_failed": 422, "action_failed": 422,
    "worker_timeout": 504, "worker_unavailable": 503,
}


@router.post(
    "/{projectId}/protocols/{protocolId}/viewers/action",
    response_model=Any,
)
def runProtocolViewerActionRoute(
    projectId: int,
    protocolId: int,
    payload: ProtocolViewerActionRequest,
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    """Run one viewer action (the desktop 'eye') and describe what it shows."""
    from app.backend.api.services.protocol_viewer_action_service import (
        ProtocolViewerActionError, runProtocolViewerAction,
    )
    if not isProtocolViewerRuntimePreviewAvailable(currentUser):
        raise HTTPException(status_code=404, detail="viewer_actions_unavailable")
    project = service.getProjectDbRow(mapper, projectId, currentUser)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    try:
        return runProtocolViewerAction(
            mapper=mapper, current_user=currentUser, project_id=projectId,
            protocol_id=protocolId, viewer_id=payload.viewerId,
            action=payload.action, values=payload.values,
            snapshot=getScipionViewerResolutionSnapshot(),
            target=payload.target.toWorker() if payload.target else None,
            desktop=not payload.inBrowser,
        )
    except ProtocolViewerActionError as exc:
        raise HTTPException(
            status_code=_PROTOCOL_VIEWER_ACTION_STATUS.get(exc.code, 502),
            detail={"code": exc.code, "messages": exc.messages},
        ) from None
    except PersistedProtocolViewerError as exc:
        raise HTTPException(status_code=404 if exc.code == "not_found" else 409,
                            detail={"code": exc.code, "messages": []}) from None


class ProtocolRunActionRequest(BaseModel):
    action: StrictStr = Field(..., min_length=1, max_length=128)

    class Config:
        extra = "forbid"


_PROTOCOL_RUN_ACTION_STATUS = {
    "unauthorized": 403, "not_found": 404, "unknown_action": 409, "not_running": 409,
    "invalid_identity": 422, "invalid_action": 422,
    "worker_timeout": 504, "worker_unavailable": 503,
}


def _protocolRunActionError(exc) -> HTTPException:
    return HTTPException(status_code=_PROTOCOL_RUN_ACTION_STATUS.get(exc.code, 502), detail={"code": exc.code})


@router.get("/{projectId}/protocols/{protocolId}/summary", response_model=Any)
def getProtocolSummaryRoute(
    projectId: int,
    protocolId: int,
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
):
    """The protocol's summary as the desktop Summary tab shows it: its lines (Scipion's markup) and the
    objects they link to (sci-open ids: the protocol and output each one is)."""
    from app.backend.api.services.protocol_summary_service import ProtocolSummaryError, getProtocolSummary
    try:
        return getProtocolSummary(mapper=mapper, current_user=currentUser, project_id=projectId,
                                  protocol_id=protocolId)
    except ProtocolSummaryError as exc:
        # The same codes as the run actions (both ask a child process)
        raise _protocolRunActionError(exc) from None


@router.get("/{projectId}/protocols/{protocolId}/failure", response_model=Any)
def getProtocolFailureRoute(
    projectId: int,
    protocolId: int,
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    """Why a protocol (by its Scipion id) failed: its cause when it is a known error, the error and the failed
    command with their lines in the log; {"failed": false} when it did not fail."""
    from app.backend.api.services.protocol_failure import explainProtocolFailure

    if not service.getProjectDbRow(mapper, projectId, currentUser):
        raise HTTPException(status_code=404, detail="Project not found")
    return explainProtocolFailure(mapper, service, projectId, protocolId)


@router.get("/{projectId}/protocols/{protocolId}/run-actions", response_model=Any)
def listProtocolRunActionsRoute(
    projectId: int,
    protocolId: int,
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
):
    """The actions a running protocol offers, as the desktop context menu (STOP STREAMING...)."""
    from app.backend.api.services.protocol_run_actions_service import (
        ProtocolRunActionError, listProtocolRunActions,
    )
    try:
        return {"actions": listProtocolRunActions(mapper=mapper, current_user=currentUser,
                                                  project_id=projectId, protocol_id=protocolId)}
    except ProtocolRunActionError as exc:
        raise _protocolRunActionError(exc) from None


@router.post("/{projectId}/protocols/{protocolId}/run-actions", response_model=Any)
def runProtocolRunActionRoute(
    projectId: int,
    protocolId: int,
    payload: ProtocolRunActionRequest,
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
):
    """Run one action a running protocol offers: it leaves the file the protocol looks for."""
    from app.backend.api.services.protocol_run_actions_service import (
        ProtocolRunActionError, runProtocolRunAction,
    )
    try:
        return runProtocolRunAction(mapper=mapper, current_user=currentUser, project_id=projectId,
                                    protocol_id=protocolId, action=payload.action)
    except ProtocolRunActionError as exc:
        raise _protocolRunActionError(exc) from None


@router.post("/{projectId}/protocols/{protocolId}/viewers/wizard", response_model=Any)
def runProtocolViewerWizardRoute(
    projectId: int,
    protocolId: int,
    payload: ProtocolViewerWizardRunRequest,
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
):
    """Run a wizard of a viewer's form (e.g. a color scale); replies as /wizards/run."""
    if not isProtocolViewerRuntimePreviewAvailable(currentUser):
        raise HTTPException(status_code=404, detail="viewer_actions_unavailable")
    try:
        return runProtocolViewerWizard(
            mapper=mapper, currentUser=currentUser, projectId=projectId, protocolId=protocolId,
            payload=payload, snapshot=getScipionViewerResolutionSnapshot())
    except PersistedProtocolViewerError as exc:
        raise HTTPException(status_code=404 if exc.code == "not_found" else 409,
                            detail={"code": exc.code, "messages": []}) from None


@router.post(
    "/{projectId}/protocols/{protocolId}/viewer/resolve",
    response_model=Any,
    status_code=status.HTTP_200_OK,
)
def resolveAnalyzeViewer(
    projectId: int,
    protocolId: int,
    payload: Dict[str, Any] = Body(...),
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    # resolveAnalyzeViewer
    project = service.getProjectDbRow(mapper, projectId, currentUser)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    ctx = payload.get("ctx") if isinstance(payload, dict) else None
    if isinstance(ctx, dict):
        payload = ctx  # unwrapCtx

    try:
        decision = service.resolveAnalyzeViewerDecision(
            projectId=projectId,
            protocolId=protocolId,
            ctx=payload,
            mapper=mapper,
            protocolIdIsScipionId=True,
        )
        return decision or {"handled": False}
    except Exception as e:
        logger.exception("Error in resolveAnalyzeViewer: %s", e)
        return {"handled": False, "message": str(e)}


# ==============================================================================
#    GENERIC SET POINTER ITEMS: authenticated, bounded, metadata-only browsing
# ==============================================================================

@router.get(
    "/{projectId}/protocols/{protocolId}/outputs/{outputName}/pointer-items",
    response_model=Any,
    status_code=status.HTTP_200_OK,
)
def listPointerSelectableSetItems(
    projectId: int,
    protocolId: int,
    outputName: str,
    cursor: Optional[str] = Query(
        None,
        regex=r"^[1-9][0-9]*$",
        max_length=19,
    ),
    limit: int = Query(50, ge=1, le=100),
    includePointerValues: bool = Query(False),
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    """Return persisted Scipion item metadata, never executable pointer values.

    Protocol IDs in API URLs are Scipion runtime IDs, not PostgreSQL PKs.
    The project access check must precede any item query.
    """
    project = service.getProjectDbRow(mapper, projectId, currentUser)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    try:
        # GREEN 69: forward explicit native pointer opt-in only.
        # Legacy callers must receive *exactly* the original service kwargs.
        extraOptions = (
            {"includePointerValues": True}
            if includePointerValues
            else {}
        )
        page = service.listPointerSelectableSetItemsPageService(
            mapper=mapper,
            projectId=projectId,
            protocolId=protocolId,
            outputName=outputName,
            cursor=cursor,
            limit=limit,
            protocolIdIsScipionId=True,
            **extraOptions,
        )
    except ValueError as error:
        raise HTTPException(
            status_code=422,
            detail=str(error),
        ) from error

    response = JSONResponse(page)
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Vary"] = "Authorization"
    return response


# ==============================================================================
#                ANALYZE RESULTS: VOLUMES (Volume / VolumeMask / SetOfVolumes)
# ==============================================================================

@router.get(
    "/{projectId}/protocols/{protocolId}/outputs/{outputName}/volumes",
    response_model=Any,
    status_code=status.HTTP_200_OK,
)
def listOutputVolumes(
    projectId: int,
    protocolId: int,
    outputName: str,
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    project = service.getProjectDbRow(mapper, projectId, currentUser)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    items = service.listOutputVolumesService(projectId,
                                             protocolId,
                                             outputName,
                                             mapper=mapper,
                                             protocolIdIsScipionId=True)
    from fastapi.responses import JSONResponse

    resp = JSONResponse(items)
    resp.headers["X-Debug-Auth"] = "ok"
    resp.headers["X-Debug-UserId"] = str(getattr(currentUser, "id", currentUser.get("id", "")))
    resp.headers["X-Debug-VolumeCount"] = str(len(items or []))
    resp.headers["Vary"] = "Authorization"
    return resp


@router.get(
    "/{projectId}/protocols/{protocolId}/outputs/{outputName}/volumes/{volumeId}/info",
    response_model=Any,
    status_code=status.HTTP_200_OK,
)
def getVolumeInfo(
    projectId: int,
    protocolId: int,
    outputName: str,
    volumeId: Union[int, str],
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    project = service.getProjectDbRow(mapper, projectId, currentUser)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    info = service.getVolumeInfoService(projectId,
                                        protocolId,
                                        outputName,
                                        volumeId,
                                        mapper=mapper,
                                        protocolIdIsScipionId=True)
    from fastapi.responses import JSONResponse

    resp = JSONResponse(info)
    resp.headers["X-Debug-Auth"] = "ok"
    resp.headers["X-Debug-UserId"] = str(getattr(currentUser, "id", currentUser.get("id", "")))
    resp.headers["Vary"] = "Authorization"
    return resp


@router.get(
    "/{projectId}/protocols/{protocolId}/outputs/{outputName}/volumes/{volumeId}/histogram",
    response_model=Any,
    status_code=status.HTTP_200_OK,
)
def getVolumeHistogram(
    projectId: int,
    protocolId: int,
    outputName: str,
    volumeId: Union[int, str],
    bins: int = Query(
        128,
        ge=4,
        le=8192,
        description="Number of histogram bins",
    ),
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    """
    Return intensity histogram for one volume.
    """
    project = service.getProjectDbRow(mapper, projectId, currentUser)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    hist = service.getVolumeHistogramService(
        projectId=projectId,
        protocolId=protocolId,
        outputName=outputName,
        volumeId=volumeId,
        bins=bins,
        mapper=mapper,
        protocolIdIsScipionId=True,
    )

    from fastapi.responses import JSONResponse

    resp = JSONResponse(hist or {"binEdges": [], "counts": []})
    resp.headers["X-Debug-Auth"] = "ok"
    resp.headers["X-Debug-UserId"] = str(getattr(currentUser, "id", currentUser.get("id", "")))
    resp.headers["Vary"] = "Authorization"
    return resp


@router.get(
    "/{projectId}/protocols/{protocolId}/outputs/{outputName}/volumes/{volumeId}/slice",
    response_model=None,
)
def renderVolumeSlice(
    projectId: int,
    protocolId: int,
    outputName: str,
    volumeId: Union[int, str],
    index: int = Query(0, ge=0),
    axis: str = Query("z", pattern="^(x|y|z)$"),
    cmapParam: Optional[str] = Query(None, alias="cmap"),
    colormapParam: Optional[str] = Query(None, alias="colormap"),
    formatParam: Optional[str] = Query(None, alias="format"),
    fmtParam: Optional[str] = Query(None, alias="fmt"),
    normalize: Optional[str] = Query("minmax"),
    windowMin: Optional[float] = Query(None, alias="windowMin"),
    windowMax: Optional[float] = Query(None, alias="windowMax"),
    scale: float = Query(1.0, gt=0),
    inline: bool = Query(True),
    thumb: Optional[int] = Query(None, ge=32, le=2048),
    fast: bool = Query(True),
    quality: int = Query(75, ge=1, le=100),
    ifNoneMatch: Optional[str] = Header(None, alias="If-None-Match"),
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    project = service.getProjectDbRow(mapper, projectId, currentUser)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    cmap = cmapParam or colormapParam
    fmt = fmtParam or formatParam or "webp"

    resp = service.renderVolumeSliceService(
        projectId=projectId,
        protocolId=protocolId,
        outputName=outputName,
        volumeId=volumeId,
        sliceIndex=index,
        axis=axis,
        colormap=cmap,
        normalize=normalize,
        windowMin=windowMin,
        windowMax=windowMax,
        scale=scale,
        inline=inline,
        fmt=fmt,
        thumb=thumb,
        fast=fast,
        quality=quality,
        mapper=mapper,
        ifNoneMatch=ifNoneMatch,
        protocolIdIsScipionId=True,
    )
    resp.headers["X-Debug-Auth"] = "ok"
    resp.headers["X-Debug-UserId"] = str(getattr(currentUser, "id", currentUser.get("id", "")))
    resp.headers["Vary"] = "Authorization"
    return resp


class VolumeSliceBatchItem(BaseModel):
    axis: str = Field("z", pattern="^(x|y|z)$")
    index: int = Field(0, ge=0)


class VolumeSliceBatchRenderRequest(BaseModel):
    items: List[VolumeSliceBatchItem] = Field(default_factory=list)
    cmap: Optional[str] = None
    normalize: Optional[str] = "minmax"
    windowMin: Optional[float] = None
    windowMax: Optional[float] = None
    scale: float = 1.0
    fmt: str = "webp"
    thumb: Optional[int] = None
    fast: bool = True
    quality: int = Field(75, ge=1, le=100)
    inline: bool = True


@router.post(
    "/{projectId}/protocols/{protocolId}/outputs/{outputName}/volumes/{volumeId}/slice/batch",
    response_model=Any,
    status_code=status.HTTP_200_OK,
)
def renderVolumeSlicesBatch(
    projectId: int,
    protocolId: int,
    outputName: str,
    volumeId: Union[int, str],
    payload: VolumeSliceBatchRenderRequest,
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    """
    Render several volume slices (possibly across different axes) in one
    request. Intended for triple-view loading and neighbor-slice
    prefetching in the web viewer.
    """
    project = service.getProjectDbRow(mapper, projectId, currentUser)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    result = service.renderVolumeSlicesBatchService(
        projectId=projectId,
        protocolId=protocolId,
        outputName=outputName,
        volumeId=volumeId,
        items=[(item.axis, item.index) for item in payload.items],
        colormap=payload.cmap,
        normalize=payload.normalize,
        windowMin=payload.windowMin,
        windowMax=payload.windowMax,
        scale=payload.scale,
        fmt=payload.fmt,
        thumb=payload.thumb,
        fast=payload.fast,
        quality=payload.quality,
        inline=payload.inline,
        mapper=mapper,
        protocolIdIsScipionId=True,
    )

    resp = JSONResponse(result)
    resp.headers["X-Debug-Auth"] = "ok"
    resp.headers["X-Debug-UserId"] = str(getattr(currentUser, "id", currentUser.get("id", "")))
    resp.headers["Vary"] = "Authorization"
    return resp


@router.get(
    "/{projectId}/protocols/{protocolId}/outputs/{outputName}/volumes/{volumeId}/data3d",
    summary="Get downsampled 3D volume data for Plotly preview",
)
def getVolumeData3d(
    projectId: int,
    protocolId: int,
    outputName: str,
    volumeId: Union[int, str],
    maxDim: int = Query(160, ge=32, le=512, alias="maxDim"),
    binary: bool = Query(False),
    method: Literal["binning", "stride", "none"] = Query("binning"),
    ifNoneMatch: Optional[str] = Header(None, alias="If-None-Match"),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    currentUser: Dict[str, Any] = Depends(getCurrentUser),
    service: ProjectService = Depends(getProjectService),
):
    project = service.getProjectDbRow(mapper, projectId, currentUser)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    return service.getVolumeData3dService(
        projectId=projectId,
        protocolId=protocolId,
        outputName=outputName,
        volumeId=volumeId,
        maxDim=maxDim,
        binary=binary,
        method=method,
        mapper=mapper,
        ifNoneMatch=ifNoneMatch,
        protocolIdIsScipionId=True,
    )

@router.get("/{projectId}/volume-outputs", response_model=Any, status_code=status.HTTP_200_OK)
def listProjectVolumeOutputs(
    projectId: int,
    currentUser: Dict[str, Any] = Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    """The maps of the project (a map or a set of maps per output), e.g. to color a surface by one of them."""
    project = service.getProjectDbRow(mapper, projectId, currentUser)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    from app.backend.mapper.scipion_object_mapper import ScipionObjectPostgresqlMapper

    return {"outputs": ScipionObjectPostgresqlMapper(mapper.db).listProjectVolumeOutputs(projectId)}


@router.get("/{projectId}/projection-aligned-sets", response_model=Any, status_code=status.HTTP_200_OK)
def listProjectProjectionAlignedSets(
    projectId: int,
    currentUser: Dict[str, Any] = Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    """The Sets of the project aligned as projections of a map (e.g. refined particles), to show where they come from."""
    project = service.getProjectDbRow(mapper, projectId, currentUser)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    from app.backend.api.services.angular_distribution_service import listAlignedSets
    from app.backend.mapper.scipion_set_mapper import ScipionSetPostgresqlMapper

    return {"sets": listAlignedSets(ScipionSetPostgresqlMapper(mapper.db), projectId)}


@router.get("/{projectId}/atomic-models", response_model=Any, status_code=status.HTTP_200_OK)
def listProjectAtomicModels(
    projectId: int,
    currentUser: Dict[str, Any] = Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    """The atomic models of the project (single models and the first models of each set), to draw over a map."""
    project = service.getProjectDbRow(mapper, projectId, currentUser)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    from app.backend.mapper.scipion_set_mapper import ScipionSetPostgresqlMapper

    models = []
    for row in ScipionSetPostgresqlMapper(mapper.db).listProjectAtomicModels(projectId):
        fileName = str(row.get("fileName") or "")
        models.append({
            "protocolId": str(row["protocolId"]),
            "protocolLabel": row.get("protocolLabel") or "",
            "outputName": row["outputName"],
            "itemId": None if row.get("itemId") is None else str(row["itemId"]),
            "fileName": os.path.basename(fileName),
        })
    return {"models": models}


@router.get(
    "/{projectId}/protocols/{protocolId}/outputs/{outputName}/atomic-models",
    response_model=Any,
    status_code=status.HTTP_200_OK,
)
def listOutputAtomicModels(
    projectId: int,
    protocolId: str,
    outputName: str,
    currentUser: Dict[str, Any] = Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    """The atomic models of one output: one for a single model, the items of a set of models."""
    project = service.getProjectDbRow(mapper, projectId, currentUser)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    return {"models": service.listOutputAtomicModels(mapper, projectId, protocolId, outputName)}


@router.get(
    "/{projectId}/protocols/{protocolId}/outputs/{outputName}/atomic-model",
    response_model=Any,
    status_code=status.HTTP_200_OK,
)
def getAtomicModelAlone(
    projectId: int,
    protocolId: str,
    outputName: str,
    itemId: Optional[str] = Query(None),
    currentUser: Dict[str, Any] = Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    """An atomic model on its own (atoms in Å), with the map output it is associated with, if any."""
    project = service.getProjectDbRow(mapper, projectId, currentUser)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    return service.getAtomicModelAlone(mapper, projectId, protocolId, outputName, itemId)


@router.get(
    "/{projectId}/protocols/{protocolId}/outputs/{outputName}/volumes/{volumeId}/atomic-model",
    response_model=Any,
    status_code=status.HTTP_200_OK,
)
def getAtomicModelForVolume(
    projectId: int,
    protocolId: int,
    outputName: str,
    volumeId: str,
    modelProtocolId: str = Query(...),
    modelOutputName: str = Query(...),
    modelItemId: Optional[str] = Query(None),
    currentUser: Dict[str, Any] = Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    """An atomic model of the project placed in the voxels of a map, to draw it over the map's surface."""
    project = service.getProjectDbRow(mapper, projectId, currentUser)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    model = {"protocolId": modelProtocolId, "outputName": modelOutputName, "itemId": modelItemId}
    return service.getAtomicModelForVolume(mapper, projectId, protocolId, outputName, volumeId, model)


class AtomicChainMove(BaseModel):
    """A chain moved on its own, in the map's voxels (v' = R v + t)."""
    chain: str = Field(..., min_length=1, max_length=16)
    rotation: List[float] = Field(..., min_items=9, max_items=9)
    translation: List[float] = Field(..., min_items=3, max_items=3)


class AtomicMoveStep(BaseModel):
    """A move of a part of the model, in the map's voxels (v' = R v + t): the whole model (no chain), a chain,
    residues first-last of a chain, or the side of a chain after or before a hinge residue."""
    chain: Optional[str] = Field(None, max_length=16)
    first: Optional[int] = None
    last: Optional[int] = None
    hinge: Optional[int] = None
    side: Optional[Literal["after", "before"]] = None
    rotation: List[float] = Field(..., min_items=9, max_items=9)
    translation: List[float] = Field(..., min_items=3, max_items=3)


class AtomicModelFitRequest(BaseModel):
    """An atomic model moved by hand over a map, in the map's voxels (v' = R v + t), to save as a new model.
    The chains listed in chains take their own move instead."""
    modelProtocolId: str
    modelOutputName: str
    modelItemId: Optional[str] = None
    rotation: List[float] = Field([1, 0, 0, 0, 1, 0, 0, 0, 1], min_items=9, max_items=9)
    translation: List[float] = Field([0, 0, 0], min_items=3, max_items=3)
    chains: List[AtomicChainMove] = Field([], max_items=5000)
    # Moves of parts made after the moves above, in order
    steps: List[AtomicMoveStep] = Field([], max_items=2000)
    name: Optional[str] = Field(None, max_length=200)


class AtomicModelFitToMapRequest(BaseModel):
    """A part of an atomic model to fit into the map, from where it was placed by hand (after steps)."""
    modelProtocolId: str
    modelOutputName: str
    modelItemId: Optional[str] = None
    steps: List[AtomicMoveStep] = Field([], max_items=2000)
    chain: Optional[str] = Field(None, max_length=16)
    first: Optional[int] = None
    last: Optional[int] = None
    hinge: Optional[int] = None
    side: Optional[Literal["after", "before"]] = None
    # The level of the surface drawn, to tell how many atoms fall inside it
    level: Optional[float] = None


@router.post(
    "/{projectId}/protocols/{protocolId}/outputs/{outputName}/volumes/{volumeId}/atomic-model/fit-to-map",
    response_model=Any,
    status_code=status.HTTP_200_OK,
)
def fitAtomicModelToMap(
    projectId: int,
    protocolId: int,
    outputName: str,
    volumeId: str,
    payload: AtomicModelFitToMapRequest = Body(...),
    currentUser: Dict[str, Any] = Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    """The rigid move that fits a part of an atomic model into the map from where it was placed by hand; nothing
    is saved."""
    project = service.getProjectDbRow(mapper, projectId, currentUser)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    model = {"protocolId": payload.modelProtocolId, "outputName": payload.modelOutputName,
             "itemId": payload.modelItemId}
    part = {"chain": payload.chain, "first": payload.first, "last": payload.last, "hinge": payload.hinge,
            "side": payload.side}
    return service.fitAtomicModelToMap(mapper, projectId, protocolId, outputName, volumeId, model,
                                       [step.dict() for step in payload.steps], part, payload.level)


@router.post(
    "/{projectId}/protocols/{protocolId}/outputs/{outputName}/volumes/{volumeId}/atomic-model/fit",
    response_model=Any,
    status_code=status.HTTP_200_OK,
)
def saveAtomicModelFit(
    projectId: int,
    protocolId: int,
    outputName: str,
    volumeId: str,
    payload: AtomicModelFitRequest = Body(...),
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    """Saves an atomic model moved by hand over a map as a new model of the project (a new run); the original
    model is not changed."""
    project = service.loadPostgresqlRuntimeProjectForMutation(mapper=mapper, projectId=projectId,
                                                              currentUser=currentUser)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    model = {"protocolId": payload.modelProtocolId, "outputName": payload.modelOutputName,
             "itemId": payload.modelItemId}
    chainMoves = {move.chain: (move.rotation, move.translation) for move in payload.chains}
    return service.saveAtomicModelFit(mapper, projectId, protocolId, outputName, volumeId, model,
                                      payload.rotation, payload.translation, payload.name or "", currentUser,
                                      chainMoves=chainMoves, steps=[step.dict() for step in payload.steps])


@router.get(
    "/{projectId}/protocols/{protocolId}/outputs/{outputName}/angular-distribution",
    response_model=Any,
    status_code=status.HTTP_200_OK,
)
def getProtocolOutputAngularDistribution(
    projectId: int,
    protocolId: str,
    outputName: str,
    regions: int = Query(2000, ge=100, le=20000),
    currentUser: Dict[str, Any] = Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    """How many particles of an aligned Set were seen from each direction."""
    project = service.getProjectDbRow(mapper, projectId, currentUser)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    from app.backend.api.services.angular_distribution_service import getAngularDistribution
    from app.backend.mapper.scipion_set_mapper import ScipionSetPostgresqlMapper

    return getAngularDistribution(ScipionSetPostgresqlMapper(mapper.db), projectId, protocolId, outputName, regions)


@router.get(
    "/{projectId}/protocols/{protocolId}/outputs/{outputName}/volumes/{volumeId}/surface",
    response_model=Any,
    status_code=status.HTTP_200_OK,
    summary="Get a real marching-cubes surface mesh for a volume",
)
def getVolumeSurfaceMesh(
    projectId: int,
    protocolId: int,
    outputName: str,
    volumeId: Union[int, str],
    level: Optional[float] = Query(None, description="Absolute iso level. If omitted, an automatic level is used."),
    maxDim: int = Query(192, ge=32, le=512, alias="maxDim"),
    method: Literal["binning", "stride", "linear", "fourier", "none"] = Query("stride"),
    maxTriangles: int = Query(350000, ge=1000, le=1500000, alias="maxTriangles"),
    minComponentTriangles: int = Query(
        0,
        ge=0,
        le=100000,
        alias="minComponentTriangles",
    ),
    smoothingIterations: int = Query(
        0,
        ge=0,
        le=12,
        alias="smoothingIterations",
    ),
    meshFormat: Literal["json", "binary"] = Query(
        "json",
        alias="format",
        description="binary: a JSON header followed by the arrays as little-endian typed arrays.",
    ),
    colorProtocolId: Optional[int] = Query(
        None, description="Color the surface by the value of another volume (e.g. a local resolution map): its protocol"),
    colorOutputName: Optional[str] = Query(None, description="The output of that protocol"),
    colorVolumeId: Union[int, str] = Query(0, description="The volume of that output"),
    ifNoneMatch: Optional[str] = Header(None, alias="If-None-Match"),
    currentUser: Dict[str, Any] = Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    project = service.getProjectDbRow(mapper, projectId, currentUser)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    colorBy = None
    if colorProtocolId is not None and colorOutputName:
        colorBy = {"protocolId": colorProtocolId, "outputName": colorOutputName, "volumeId": colorVolumeId}

    try:

        return service.getVolumeSurfaceMesh(projectId=projectId,
                                            protocolId=protocolId,
                                            outputName=outputName,
                                            volumeId=volumeId,
                                            level=level,
                                            maxDim=maxDim,
                                            method=method,
                                            maxTriangles=maxTriangles,
                                            minComponentTriangles=minComponentTriangles,
                                            smoothingIterations=smoothingIterations,
                                            currentUser=currentUser,
                                            mapper=mapper,
                                            ifNoneMatch=ifNoneMatch,
                                            protocolIdIsScipionId=True,
                                            meshFormat=meshFormat,
                                            colorBy=colorBy)

    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Failed to generate volume surface mesh")
        raise HTTPException(
            status_code=500,
            detail=f"Failed to generate volume surface mesh: {exc}",
        )

# ==============================================================================
#        ANALYZE RESULTS: TILT SERIES (SetOfTiltSeries)
# ==============================================================================

class TiltSeriesBatchRenderRequest(BaseModel):
    indices: List[int] = Field(default_factory=list)
    size: int = Field(512, ge=16, le=4096)
    fmt: str = "webp"
    applyTransform: bool = True
    inline: bool = True

@router.get(
    "/{projectId}/protocols/{protocolId}/outputs/{outputName}/tiltseries",
    response_model=Any,
    status_code=status.HTTP_200_OK,
)
def listOutputTiltSeries(
    projectId: int,
    protocolId: int,
    outputName: str,
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    """
    List tilt series for a SetOfTiltSeries-like output.
    """
    project = service.getProjectDbRow(mapper, projectId, currentUser)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    items = service.listOutputTiltSeriesService(
        projectId=projectId,
        protocolId=protocolId,
        outputName=outputName,
        mapper=mapper,
        protocolIdIsScipionId=True,
    )

    from fastapi.responses import JSONResponse

    resp = JSONResponse(items or [])
    resp.headers["X-Debug-Auth"] = "ok"
    resp.headers["X-Debug-UserId"] = str(getattr(currentUser, "id", currentUser.get("id", "")))
    resp.headers["Vary"] = "Authorization"
    return resp


@router.get(
    "/{projectId}/protocols/{protocolId}/outputs/{outputName}/tiltseries/{tiltSeriesId}/frames",
    response_model=Any,
    status_code=status.HTTP_200_OK,
)
def getTiltSeriesFrames(
    projectId: int,
    protocolId: int,
    outputName: str,
    tiltSeriesId: str,
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    """
    Return metadata for all tilt images in one tilt series.
    """
    project = service.getProjectDbRow(mapper, projectId, currentUser)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    try:
        payload = service.getTiltSeriesFramesService(
            projectId=projectId,
            protocolId=protocolId,
            outputName=outputName,
            tiltSeriesId=tiltSeriesId,
            mapper=mapper,
            protocolIdIsScipionId=True,
        )

        from fastapi.responses import JSONResponse

        resp = JSONResponse(payload or {})
        resp.headers["X-Debug-Auth"] = "ok"
        resp.headers["X-Debug-UserId"] = str(getattr(currentUser, "id", currentUser.get("id", "")))
        resp.headers["Vary"] = "Authorization"
        return resp
    except Exception as e:
        logger.exception("Error in get_tiltseries_frames: %s", e)
        raise HTTPException(
            status_code=500,
            detail=f"Failed to load frames for tiltseries {tiltSeriesId}: {e}",
        )


@router.get(
    "/{projectId}/protocols/{protocolId}/outputs/{outputName}/tiltseries/{tiltSeriesId}/stack",
    response_model=None,
    summary="Tilt images of a series reduced for the viewer, in one binary response",
)
def getTiltSeriesStack(
    projectId: int,
    protocolId: int,
    outputName: str,
    tiltSeriesId: str,
    indices: Optional[str] = Query(
        None,
        description="Comma separated tilt indices, in the order to send them (at most 64). All of them if omitted.",
    ),
    maxDim: int = Query(1024, ge=128, le=2048, alias="maxDim"),
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    project = service.getProjectDbRow(mapper, projectId, currentUser)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    try:
        resp = service.renderTiltSeriesStackService(
            projectId=projectId,
            protocolId=protocolId,
            outputName=outputName,
            tiltSeriesId=tiltSeriesId,
            indices=parseTiltStackIndices(indices, 64),
            maxDim=maxDim,
            mapper=mapper,
            protocolIdIsScipionId=True,
        )
        resp.headers["Vary"] = "Authorization"
        return resp
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Error rendering the stack of tilt series %s", tiltSeriesId)
        raise HTTPException(
            status_code=500,
            detail=f"Failed to render the tilt series stack {tiltSeriesId}: {e}",
        )


@router.get(
    "/{projectId}/protocols/{protocolId}/outputs/{outputName}/tiltseries/{tiltSeriesId}/tilt",
    response_model=None,
)
def renderTiltSeriesImage(
    projectId: int,
    protocolId: int,
    outputName: str,
    tiltSeriesId: str,
    index: int = Query(
        0,
        ge=0,
        description="0-based tilt index inside the tilt series",
    ),
    size: int = Query(
        1024,
        ge=16,
        le=4096,
        description="Target thumbnail size (longest side) in pixels",
    ),
    fmt: str = Query(
        "png",
        alias="fmt",
        description="Output image format: png | webp | jpeg",
    ),
    applyTransform: bool = Query(
        False,
        description="If true, apply geometric transformation if available (alignment)",
    ),
    inline: bool = Query(
        True,
        description="If true, send Content-Disposition inline",
    ),
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    """
    Render one tilt image from a tilt series.
    """
    project = service.getProjectDbRow(mapper, projectId, currentUser)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    try:
        resp = service.renderTiltSeriesImageService(
            projectId=projectId,
            protocolId=protocolId,
            outputName=outputName,
            tiltSeriesId=tiltSeriesId,
            index=index,
            size=size,
            fmt=fmt,
            applyTransform=applyTransform,
            inline=inline,
            mapper=mapper,
            protocolIdIsScipionId=True,
        )

        resp.headers["X-Debug-Auth"] = "ok"
        resp.headers["X-Debug-UserId"] = str(getattr(currentUser, "id", currentUser.get("id", "")))
        resp.headers["Vary"] = "Authorization"
        return resp
    except Exception as e:
        logger.exception("Error in get_tiltseries_frames: %s", e)
        raise HTTPException(
            status_code=500,
            detail=f"Failed to load frames for tiltseries {tiltSeriesId}: {e}",
        )

@router.post(
    "/{projectId}/protocols/{protocolId}/outputs/{outputName}/tiltseries/{tiltSeriesId}/tilt/batch",
    response_model=Any,
    status_code=status.HTTP_200_OK,
)
def renderTiltSeriesImagesBatch(
    projectId: int,
    protocolId: int,
    outputName: str,
    tiltSeriesId: str,
    payload: TiltSeriesBatchRenderRequest,
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    """
    Render several tilt images from the same tilt series in one request.
    This is intended for smooth slider prefetching in the web viewer.
    """
    project = service.getProjectDbRow(mapper, projectId, currentUser)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    try:
        result = service.renderTiltSeriesImagesBatchService(
            projectId=projectId,
            protocolId=protocolId,
            outputName=outputName,
            tiltSeriesId=tiltSeriesId,
            indices=payload.indices,
            size=payload.size,
            fmt=payload.fmt,
            applyTransform=payload.applyTransform,
            inline=payload.inline,
            mapper=mapper,
            protocolIdIsScipionId=True,
        )

        resp = JSONResponse(result or {})
        resp.headers["X-Debug-Auth"] = "ok"
        resp.headers["X-Debug-UserId"] = str(getattr(currentUser, "id", currentUser.get("id", "")))
        resp.headers["Vary"] = "Authorization"
        return resp

    except Exception as e:
        logger.exception("Error in renderTiltSeriesImagesBatch: %s", e)
        raise HTTPException(
            status_code=500,
            detail=f"Failed to render tiltseries batch for {tiltSeriesId}: {e}",
        )


@router.post(
    "/{projectId}/protocols/{protocolId}/outputs/{outputName}/tiltseries/new-set",
    response_model=Any,
    status_code=status.HTTP_200_OK,
)
def createNewSetOfTiltSeries(
    projectId: int,
    protocolId: int,
    outputName: str,
    payload: TiltSeriesNewSetRequest,
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    """
    Create a new tilt-series output applying the given exclusions.
    The backend duplicates the SetOfTiltSeries and removes excluded views,
    optionally restacking files on disk.
    """
    project = service.loadPostgresqlRuntimeProjectForMutation(
        mapper=mapper,
        projectId=projectId,
        currentUser=currentUser,
    )
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    try:
        result = service.createNewSetOfTiltSeriesService(
            projectId=projectId,
            protocolId=protocolId,
            outputName=outputName,
            exclusions=payload.exclusions,
            restack=payload.restack,
            mapper=mapper,
            protocolIdIsScipionId=True,
        )

        from fastapi.responses import JSONResponse

        resp = JSONResponse(result or {})
        resp.headers["X-Debug-Auth"] = "ok"
        resp.headers["X-Debug-UserId"] = str(
            getattr(currentUser, "id", currentUser.get("id", ""))
        )
        resp.headers["Vary"] = "Authorization"
        return resp
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Error in createNewSetOfTiltSeries: %s", e)
        raise HTTPException(
            status_code=500,
            detail=f"Failed to create new tilt-series set: {e}",
        )

_COMPRESS_FROM_BYTES = 64 * 1024


def _compressedJson(request: Request, payload: Any) -> Response:
    """A JSON answer, gzip compressed when it is big and the client takes it. Only for the routes that list
    thousands of rows: compressing every answer would also squeeze images, already compressed."""
    body = json.dumps(payload, separators=(",", ":"), default=str).encode("utf-8")
    headers = {"Vary": "Accept-Encoding"}
    if len(body) >= _COMPRESS_FROM_BYTES and "gzip" in request.headers.get("accept-encoding", "").lower():
        return Response(gzip.compress(body, compresslevel=5), media_type="application/json",
                        headers=dict(headers, **{"Content-Encoding": "gzip"}))
    return Response(body, media_type="application/json", headers=headers)


# ==============================================================================
#        ANALYZE RESULTS: CTF (SetOfCTF)
# ==============================================================================

@router.get(
    "/{projectId}/protocols/{protocolId}/outputs/{outputName}/ctf",
    response_model=Any,
    status_code=status.HTTP_200_OK,
)
def listCtfModels(
    projectId: int,
    protocolId: int,
    outputName: str,
    request: Request,
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    project = service.getProjectDbRow(
        mapper,
        projectId,
        currentUser,
    )

    if not project:
        raise HTTPException(
            status_code=404,
            detail="Project not found",
        )

    # Thousands of rows that repeat their keys: compressed, they weigh a tenth
    return _compressedJson(request, service.listOutputCtfService(
        projectId=projectId,
        protocolId=protocolId,
        outputName=outputName,
        mapper=mapper,
        protocolIdIsScipionId=True,
    ))


@router.get(
    "/{projectId}/protocols/{protocolId}/outputs/{outputName}/ctf/{ctfId}/psd",
    response_model=None,
)
def renderCtfPsdImage(
    projectId: int,
    protocolId: int,
    outputName: str,
    ctfId: str,
    size: int = Query(
        1024,
        ge=16,
        le=4096,
    ),
    fmt: str = Query(
        "png",
        alias="format",
    ),
    inline: bool = Query(True),
    quality: int = Query(
        75,
        ge=1,
        le=100,
    ),
    ifNoneMatch: Optional[str] = Header(None, alias="If-None-Match"),
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    project = service.getProjectDbRow(
        mapper,
        projectId,
        currentUser,
    )

    if not project:
        raise HTTPException(
            status_code=404,
            detail="Project not found",
        )

    return service.renderCtfPsdImageService(
        projectId=projectId,
        protocolId=protocolId,
        outputName=outputName,
        ctfId=ctfId,
        size=size,
        fmt=fmt,
        inline=inline,
        quality=quality,
        mapper=mapper,
        protocolIdIsScipionId=True,
        ifNoneMatch=ifNoneMatch,
    )


@router.get(
    "/{projectId}/protocols/{protocolId}/outputs/{outputName}/ctf/{ctfId}/micrograph",
    response_model=None,
)
def renderCtfMicrographImage(
    projectId: int,
    protocolId: int,
    outputName: str,
    ctfId: str,
    size: int = Query(
        1024,
        ge=16,
        le=4096,
    ),
    fmt: str = Query(
        "png",
        alias="format",
    ),
    inline: bool = Query(True),
    quality: int = Query(
        75,
        ge=1,
        le=100,
    ),
    ifNoneMatch: Optional[str] = Header(None, alias="If-None-Match"),
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    project = service.getProjectDbRow(
        mapper,
        projectId,
        currentUser,
    )

    if not project:
        raise HTTPException(
            status_code=404,
            detail="Project not found",
        )

    return service.renderCtfMicrographImageService(
        projectId=projectId,
        protocolId=protocolId,
        outputName=outputName,
        ctfId=ctfId,
        size=size,
        fmt=fmt,
        inline=inline,
        quality=quality,
        mapper=mapper,
        protocolIdIsScipionId=True,
        ifNoneMatch=ifNoneMatch,
    )


# ==============================================================================
#        ANALYZE RESULTS: CTF TOMOGRAPHY (SetOfCTFTomoSeries)
# ==============================================================================


class CtftomoNewSetRequest(BaseModel):
    """
    Request payload for creating a new SetOfCTFTomoSeries based on exclusions.
    The exact shape of 'exclusions' will be interpreted by the service layer.
    """
    exclusions: Dict[str, Any]
    restack: bool = False


@router.get(
    "/{projectId}/protocols/{protocolId}/outputs/{outputName}/ctftomo",
    status_code=status.HTTP_200_OK,
)
def listCtftomoSeries(
    projectId: int,
    protocolId: int,
    outputName: str,
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    """
    List CTFTomoSeries entries for a CTFTomo output.
    """
    project = service.getProjectDbRow(mapper, projectId, currentUser)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    return service.listOutputCtftomoSeriesService(
        projectId=projectId,
        protocolId=protocolId,
        outputName=outputName,
        mapper=mapper,
        protocolIdIsScipionId=True,
    )


@router.get(
    "/{projectId}/protocols/{protocolId}/outputs/{outputName}/ctftomo/{tiltSeriesId}/views",
    status_code=status.HTTP_200_OK,
)
def getCtftomoSeriesViews(
    projectId: int,
    protocolId: int,
    outputName: str,
    tiltSeriesId: str,
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    """
    Return all CTF measurements for one tilt-series (identified by tiltSeriesId).
    """
    project = service.getProjectDbRow(mapper, projectId, currentUser)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    return service.getCtftomoSeriesViewsService(
        projectId=projectId,
        protocolId=protocolId,
        outputName=outputName,
        tiltSeriesId=tiltSeriesId,
        mapper=mapper,
        protocolIdIsScipionId=True,
    )


@router.post(
    "/{projectId}/protocols/{protocolId}/outputs/{outputName}/ctftomo/new-set",
    response_model=Any,
    status_code=status.HTTP_200_OK,
)
def createNewSetOfCtftomoSeries(
    projectId: int,
    protocolId: int,
    outputName: str,
    payload: CtftomoNewSetRequest,
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    """
    Create a new CTF-tomography output applying the given exclusions.
    The backend is expected to duplicate the SetOfCTFTomoSeries and
    update excluded tilts per series.
    """
    project = service.loadPostgresqlRuntimeProjectForMutation(
        mapper=mapper,
        projectId=projectId,
        currentUser=currentUser,
    )
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    try:
        result = service.createNewSetOfCtftomoSeriesService(
            projectId=projectId,
            protocolId=protocolId,
            outputName=outputName,
            exclusions=payload.exclusions,
            restack=payload.restack,
            mapper=mapper,
            protocolIdIsScipionId=True,
        )

        from fastapi.responses import JSONResponse

        resp = JSONResponse(result or {})
        resp.headers["X-Debug-Auth"] = "ok"
        resp.headers["X-Debug-UserId"] = str(
            getattr(currentUser, "id", currentUser.get("id", ""))
        )
        resp.headers["Vary"] = "Authorization"
        return resp
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Error in createNewSetOfCtftomoSeries: %s", e)
        raise HTTPException(
            status_code=500,
            detail=f"Failed to create new CTF-tomography set: {e}",
        )


@router.get(
    "/{projectId}/protocols/{protocolId}/outputs/{outputName}/ctftomo/psd",
    response_model=None,
)
def renderCtftomoPsdImage(
    projectId: int,
    protocolId: int,
    outputName: str,
    spec: str = Query(
        ...,
        description="Stack spec string such as '3@/path/to/file.mrc'",
    ),
    size: int = Query(
        512,
        ge=16,
        le=4096,
        description="Target thumbnail size (longest side) in pixels",
    ),
    fmt: str = Query(
        "png",
        alias="fmt",
        description="Output image format: png | webp | jpeg",
    ),
    applyTransform: bool = Query(
        False,
        description="If true, apply geometric transformation if available.",
    ),
    inline: bool = Query(
        True,
        description="If true, send Content-Disposition inline",
    ),
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    """
    Render a PSD image for a CTF-tomography view, given a stack spec
    (for example '3@/path/to/TS_1.mrc').
    """
    project = service.getProjectDbRow(mapper, projectId, currentUser)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    try:
        resp = service.renderCtfTomoPsdImageService(
            projectId=projectId,
            protocolId=protocolId,
            outputName=outputName,
            psdPath=spec,
            size=size,
            fmt=fmt,
            applyTransform=applyTransform,
            inline=inline,
            mapper=mapper,
            protocolIdIsScipionId=True,
        )
        resp.headers["X-Debug-Auth"] = "ok"
        resp.headers["X-Debug-UserId"] = str(
            getattr(currentUser, "id", currentUser.get("id", ""))
        )
        resp.headers["Vary"] = "Authorization"
        return resp
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Error in renderCtftomoPsdImage: %s", e)
        raise HTTPException(
            status_code=500,
            detail=f"Failed to render CTF-tomography PSD image: {e}",
        )


# ==============================================================================
#        ANALYZE RESULTS: COORDINATES3D (SetOfCoordinates3D)
# ==============================================================================

@router.get(
    "/{projectId}/protocols/{protocolId}/outputs/{outputName}/coords3d/tomograms",
    response_model=Any,
    status_code=status.HTTP_200_OK,
)
def listCoordinates3dTomograms(
    projectId: int,
    protocolId: int,
    outputName: str,
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    """
    List tomograms referenced by a SetOfCoordinates3D output.
    """
    project = service.getProjectDbRow(mapper, projectId, currentUser)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    items = service.listCoordinates3dTomogramsService(
        projectId=projectId,
        protocolId=protocolId,
        outputName=outputName,
        mapper=mapper,
        protocolIdIsScipionId=True,
    )

    from fastapi.responses import JSONResponse

    resp = JSONResponse(items or [])
    resp.headers["X-Debug-Auth"] = "ok"
    resp.headers["X-Debug-UserId"] = str(
        getattr(currentUser, "id", currentUser.get("id", ""))
    )
    resp.headers["Vary"] = "Authorization"
    return resp


@router.get(
    "/{projectId}/protocols/{protocolId}/outputs/{outputName}/coords3d/tomograms/{tomogramId}",
    response_model=Any,
    status_code=status.HTTP_200_OK,
)
def getCoordinates3dPoints(
    projectId: int,
    protocolId: int,
    outputName: str,
    tomogramId: str,
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    """
    Return all 3D coordinates for one tomogram inside a SetOfCoordinates3D.
    """
    project = service.getProjectDbRow(mapper, projectId, currentUser)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    pts = service.getCoordinates3dPointsService(
        projectId=projectId,
        protocolId=protocolId,
        outputName=outputName,
        tomogramId=tomogramId,
        mapper=mapper,
        protocolIdIsScipionId=True,
    )

    from fastapi.responses import JSONResponse

    resp = JSONResponse(pts or [])
    resp.headers["X-Debug-Auth"] = "ok"
    resp.headers["X-Debug-UserId"] = str(
        getattr(currentUser, "id", currentUser.get("id", ""))
    )
    resp.headers["Vary"] = "Authorization"
    return resp


@router.get(
    "/{projectId}/protocols/{protocolId}/outputs/{outputName}/coords3d/tomograms/{tomogramId}/volume",
    response_model=None,
    summary="The tomogram reduced for the viewer, which cuts its slices itself",
)
def getCoords3dTomogramVolume(
    projectId: int,
    protocolId: int,
    outputName: str,
    tomogramId: str,
    maxVoxels: int = Query(64_000_000, ge=1_000_000, le=256_000_000, alias="maxVoxels"),
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    project = service.getProjectDbRow(mapper, projectId, currentUser)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    try:
        resp = service.renderCoords3dTomogramVolumeService(
            projectId=projectId,
            protocolId=protocolId,
            outputName=outputName,
            tomogramId=tomogramId,
            maxVoxels=maxVoxels,
            mapper=mapper,
            protocolIdIsScipionId=True,
        )
        resp.headers["Vary"] = "Authorization"
        return resp
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Error reducing tomogram %s", tomogramId)
        raise HTTPException(status_code=500, detail=f"Failed to read tomogram {tomogramId}: {e}")


@router.get(
    "/{projectId}/protocols/{protocolId}/outputs/{outputName}/coords3d/tomograms/{tomogramId}/slice",
    status_code=status.HTTP_200_OK,
)
def renderCoords3dTomogramSlice(
    projectId: int,
    protocolId: int,
    outputName: str,
    tomogramId: str,
    index: int = Query(
        ...,
        ge=0,
        description="0-based slice index along the selected axis",
    ),
    axis: str = Query(
        "z",
        description="Axis along which to slice the tomogram: x, y or z",
    ),
    cmap: Optional[str] = Query(
        None,
        alias="cmap",
        description="Optional colormap name (e.g. 'gray', 'viridis')",
    ),
    normalize: Optional[str] = Query(
        "minmax",
        description="Normalization mode: 'minmax' or 'zscore'",
    ),
    scale: float = Query(
        1.0,
        description="Optional scaling factor applied to the 2D slice",
    ),
    inline: bool = Query(
        True,
        description="If true, returns the image as inline preview",
    ),
    fmt: str = Query(
        "webp",
        alias="format",
        description="Output image format: png | webp | jpeg",
    ),
    thumb: Optional[int] = Query(
        None,
        description="If set, max thumbnail size (pixels) for the longest dimension",
    ),
    fast: bool = Query(
        True,
        description="Reserved flag for potential faster/approximate rendering",
    ),
    quality: int = Query(
        75,
        description="JPEG/WEBP quality (1–100) when applicable",
    ),
    ifNoneMatch: Optional[str] = Header(None, alias="If-None-Match"),
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    """
    Render a 2D slice from a tomogram referenced by a SetOfCoordinates3D.
    """
    project = service.getProjectDbRow(mapper, projectId, currentUser)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    resp = service.renderCoords3dTomogramSliceService(
        projectId=projectId,
        protocolId=protocolId,
        outputName=outputName,
        tomogramId=tomogramId,
        sliceIndex=index,
        axis=axis,
        colormap=cmap,
        normalize=normalize,
        scale=scale,
        inline=inline,
        fmt=fmt,
        thumb=thumb,
        fast=fast,
        quality=quality,
        mapper=mapper,
        ifNoneMatch=ifNoneMatch,
        protocolIdIsScipionId=True,
    )

    resp.headers["X-Debug-Auth"] = "ok"
    resp.headers["X-Debug-UserId"] = str(
        getattr(currentUser, "id", currentUser.get("id", ""))
    )
    resp.headers["Vary"] = "Authorization"
    return resp

@router.post(
    "/{projectId}/protocols/{protocolId}/outputs/{outputName}/coords3d/tomograms/{tomogramId}/gallery",
    response_model=Any,
    status_code=status.HTTP_200_OK,
)
def renderCoords3dTomogramGallery(
    projectId: int,
    protocolId: int,
    outputName: str,
    tomogramId: str,
    payload: Dict[str, Any] = Body(...),
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    project = service.getProjectDbRow(mapper, projectId, currentUser)

    if not project:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Project not found",
        )

    result = service.renderCoords3dTomogramGalleryService(
        projectId=projectId,
        protocolId=protocolId,
        outputName=outputName,
        tomogramId=tomogramId,
        payload=payload,
        mapper=mapper,
        protocolIdIsScipionId=True,
    )

    response = JSONResponse(result)
    userId = currentUser.get("id", "") if isinstance(currentUser, dict) else getattr(currentUser, "id", "")

    response.headers["X-Debug-Auth"] = "ok"
    response.headers["X-Debug-UserId"] = str(userId)
    response.headers["Vary"] = "Authorization"

    return response


class Coords3dPointIn(BaseModel):
    x: float
    y: float
    z: float
    id: Optional[Union[int, str]] = None
    score: Optional[float] = None
    classId: Optional[Union[int, str]] = None
    radius: Optional[float] = None
    tomoId: Optional[Union[int, str]] = None
    class Config: extra = "allow"


class CreateCoords3dOutputFromPointsIn(BaseModel):
    newOutputName: str = Field(..., min_length=1, description="Name for the newly created output")
    tomoId: Union[int, str] = Field(..., description="Tomogram identifier inside the source SetOfCoordinates3D")
    coords: List[Coords3dPointIn] = Field(default_factory=list, description="Full coordinates list for this tomogram")
    dims: Optional[List[int]] = Field( None, description="Optional tomogram dimensions [X, Y, Z] for backend validation", )
    voxelSize: Optional[List[float]] = Field( None, description="Optional voxel size [sx, sy, sz] for backend bookkeeping", )


@router.post( "/{projectId}/protocols/{protocolId}/outputs/{outputName}/coords3d/new-output",
              response_model=Any,
              status_code=status.HTTP_200_OK, )
def createCoords3dOutputFromPoints(projectId: int,
                                   protocolId: int,
                                   outputName: str,
                                   payload: Dict[str, Any] = Body(...),
                                   currentUser=Depends(getCurrentUser),
                                   mapper: PostgresqlFlatMapper = Depends(getMapper),
                                   service: ProjectService = Depends(getProjectService), ):
    """ Create a new SetOfCoordinates3D output from an edited full point list for a given tomogram.
    The backend must interpret `coords` as a full replacement for that tomogram inside `outputName`. """

    project = service.loadPostgresqlRuntimeProjectForMutation(
        mapper=mapper,
        projectId=projectId,
        currentUser=currentUser,
    )

    if not project:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Project not found",
        )

    try:
        result = service.createCoords3dOutputFromPointsService(
            projectId=projectId,
            protocolId=protocolId,
            outputName=outputName,
            payload=payload,
            mapper=mapper,
            protocolIdIsScipionId=True,
        )

        response = JSONResponse(result or {"success": True})
        userId = currentUser.get("id", "") if isinstance(currentUser, dict) else getattr(currentUser, "id", "")

        response.headers["X-Debug-Auth"] = "ok"
        response.headers["X-Debug-UserId"] = str(userId)
        response.headers["Vary"] = "Authorization"

        return response

    except HTTPException:
        raise

    except Exception as error:
        logger.exception(
            "Error creating Coordinates3D output. projectId=%s protocolId=%s outputName=%s",
            projectId,
            protocolId,
            outputName,
        )

        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to create coords3d output from points: {error}",
        )


@router.get(
    "/{projectId}/protocols/{protocolId}/outputs/{outputName}/integrated-context",
    response_model=Any,
    status_code=status.HTTP_200_OK,
)
def getIntegratedAnalyzeContext(
    projectId: int,
    protocolId: int,
    outputName: str,
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    project = service.getProjectDbRow(mapper, projectId, currentUser)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    payload = service.getIntegratedAnalyzeContextService(
        projectId=projectId,
        protocolId=protocolId,
        outputName=outputName,
        mapper=mapper,
        protocolIdIsScipionId=True,
    )

    resp = JSONResponse(payload)
    resp.headers["X-Debug-Auth"] = "ok"
    resp.headers["X-Debug-UserId"] = str(getattr(currentUser, "id", currentUser.get("id", "")))
    resp.headers["Vary"] = "Authorization"
    return resp

class TomogramReviewPatchRequest(BaseModel):
    reviewed: bool
    values: Dict[str, Any] = Field(default_factory=dict)
    comment: Optional[str] = None
    revision: int = Field(..., ge=0)


class TomogramReviewSchemaPutRequest(BaseModel):
    definition: Dict[str, Any]
    revision: int = Field(..., ge=0)


class TomogramReviewSubsetCriteria(BaseModel):
    qualities: List[str] = Field(default_factory=list)
    tags: List[str] = Field(default_factory=list)
    minimumTagCounts: Dict[str, int] = Field(default_factory=dict)


class TomogramReviewSubsetRequest(BaseModel):
    filter: Literal["all", "pending", "reviewed"] = "reviewed"
    criteria: Optional[TomogramReviewSubsetCriteria] = None


@router.get(
    "/{projectId}/protocols/{protocolId}/outputs/{outputName}/reviews",
    response_model=Any,
    status_code=status.HTTP_200_OK,
)
def getTomogramReviewContext(
    projectId: int,
    protocolId: int,
    outputName: str,
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    project = service.getProjectDbRow(mapper, projectId, currentUser)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    return service.getTomogramReviewContextService(
        mapper=mapper,
        projectId=projectId,
        protocolId=protocolId,
        outputName=outputName,
        protocolIdIsScipionId=True,
    )


@router.put(
    "/{projectId}/protocols/{protocolId}/outputs/{outputName}/reviews/schema",
    response_model=Any,
    status_code=status.HTTP_200_OK,
)
def putTomogramReviewSchema(
    projectId: int,
    protocolId: int,
    outputName: str,
    payload: TomogramReviewSchemaPutRequest,
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    project = service.getProjectDbRow(mapper, projectId, currentUser)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    checkProjectAccess(project, "work")

    createdByUserId = (
        currentUser.get("id")
        if isinstance(currentUser, dict)
        else getattr(currentUser, "id", None)
    )

    try:
        return service.saveTomogramReviewSchemaService(
            mapper=mapper,
            projectId=projectId,
            protocolId=protocolId,
            outputName=outputName,
            payload=payload.dict(),
            createdByUserId=createdByUserId,
            protocolIdIsScipionId=True,
        )
    except TomogramReviewSchemaRevisionConflict as error:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "message": "Tomogram review schema was modified by another user",
                "current": jsonable_encoder(error.current),
            },
        ) from error


@router.patch(
    "/{projectId}/protocols/{protocolId}/outputs/{outputName}/tomograms/{scipionItemId}/review",
    response_model=Any,
    status_code=status.HTTP_200_OK,
)
def patchTomogramReview(
    projectId: int,
    protocolId: int,
    outputName: str,
    scipionItemId: int,
    payload: TomogramReviewPatchRequest,
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    project = service.getProjectDbRow(mapper, projectId, currentUser)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    checkProjectAccess(project, "work")

    reviewedByUserId = (
        currentUser.get("id")
        if isinstance(currentUser, dict)
        else getattr(currentUser, "id", None)
    )

    try:
        return service.saveTomogramReviewService(
            mapper=mapper,
            projectId=projectId,
            protocolId=protocolId,
            outputName=outputName,
            scipionItemId=scipionItemId,
            payload=payload.dict(),
            reviewedByUserId=reviewedByUserId,
            protocolIdIsScipionId=True,
        )
    except TomogramReviewRevisionConflict as error:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "message": "Tomogram review was modified by another user",
                "current": jsonable_encoder(error.current),
            },
        ) from error

@router.post(
    "/{projectId}/protocols/{protocolId}/outputs/{outputName}/reviews/subset",
    response_model=Any,
    status_code=status.HTTP_200_OK,
)
def createTomogramReviewSubset(
    projectId: int,
    protocolId: int,
    outputName: str,
    payload: TomogramReviewSubsetRequest,
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    project = service.loadPostgresqlRuntimeProjectForMutation(
        mapper=mapper,
        projectId=projectId,
        currentUser=currentUser,
    )

    if not project:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Project not found",
        )

    checkProjectAccess(project, "work")

    try:
        return service.createTomogramReviewSubsetService(
            mapper=mapper,
            projectId=projectId,
            protocolId=protocolId,
            outputName=outputName,
            reviewFilter=payload.filter,
            reviewCriteria=payload.criteria.dict() if payload.criteria is not None else None,
            protocolIdIsScipionId=True,
        )
    except HTTPException:
        raise
    except Exception as error:
        logger.exception(
            "Error creating tomogram review subset. projectId=%s protocolId=%s outputName=%s",
            projectId,
            protocolId,
            outputName,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to create tomogram review subset: {error}",
        ) from error

# ==============================================================================
#        ANALYZE RESULTS: FSC (SetOfFSCs)
# ==============================================================================

@router.get(
    "/{projectId}/protocols/{protocolId}/outputs/{outputName}/fsc/rows",
    response_model=Any,
    status_code=status.HTTP_200_OK,
)
def getFscRows(
    projectId: int,
    protocolId: int,
    outputName: str,
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    """
    Return FSC curves for a SetOfFSCs-like output.

    Response shape:
    {
      "curves": [
        {
          "label": "FSC 1",
          "resolution": 3.21,
          "xKind": "frequency",
          "points": [
            {"x": 0.01, "y": 0.95},
            {"x": 0.02, "y": 0.87},
          ],
        },
      ],
      "threshold": 0.143,
    }
    """
    project = service.getProjectDbRow(mapper, projectId, currentUser)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    try:
        payload = service.getFscRowsService(
            projectId=projectId,
            protocolId=protocolId,
            outputName=outputName,
            mapper=mapper,
            currentUser=currentUser,
            protocolIdIsScipionId=True,
        )

        resp = JSONResponse(payload or {"curves": [], "threshold": 0.143})
        resp.headers["X-Debug-Auth"] = "ok"
        resp.headers["X-Debug-UserId"] = str(
            getattr(currentUser, "id", currentUser.get("id", ""))
        )
        resp.headers["Vary"] = "Authorization"
        return resp

    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Error in getFscRows: %s", e)
        raise HTTPException(
            status_code=500,
            detail=f"Failed to load FSC rows: {e}",
        )

# ==============================================================================
#            ANALYZE RESULTS: METADATA TABLES (.sqlite / .star / etc.)
# ==============================================================================

class MetadataTableActionRequest(BaseModel):
    action: str = Field(..., description="Action label provided by schema.actions")
    subsetName: Optional[str] = Field(None, description="Subset name for the new output/protocol")
    ids: List[int] = Field(default_factory=list, description="Selected row ids")


class MetadataTableActionResponse(BaseModel):
    success: bool
    message: Optional[str] = None
    errors: Optional[List[str]] = None

class MetadataSelectionRange(BaseModel):
    start: int
    end: int


class MetadataSelectionIdsRequest(BaseModel):
    # "none": the ranges are the selected rows; "all": every row but the ranges
    baseMode: str = "none"
    ranges: List[MetadataSelectionRange] = Field(default_factory=list)
    sortBy: Optional[str] = None
    asc: bool = True


@router.post(
    "/{projectId}/protocols/{protocolId}/outputs/{outputName}/metadata/tables/{tableName}/selection-ids",
    response_model=Any,
    status_code=status.HTTP_200_OK,
)
def resolveMetadataSelectionIds(
    projectId: int,
    protocolId: int,
    outputName: str,
    tableName: str,
    payload: MetadataSelectionIdsRequest = Body(...),
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    """The row ids of a selection by index (Select all, shift ranges), in the order the viewer shows: one
    request instead of reading the whole table in the browser."""
    if payload.baseMode not in ("none", "all"):
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="baseMode is none or all")
    project = service.getProjectDbRow(mapper, projectId, currentUser)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    return service.resolveMetadataSelectionIdsService(
        projectId=projectId,
        protocolId=protocolId,
        outputName=outputName,
        tableName=tableName,
        baseMode=payload.baseMode,
        ranges=[{"start": item.start, "end": item.end} for item in payload.ranges],
        sortBy=(payload.sortBy or "").strip() or None,
        asc=payload.asc,
        mapper=mapper,
        protocolIdIsScipionId=True,
    )


@router.get(
    "/{projectId}/protocols/{protocolId}/outputs/{outputName}/metadata/tables",
    response_model=Any,
    status_code=status.HTTP_200_OK,
)
def listOutputMetadataTables(
    projectId: int,
    protocolId: int,
    outputName: str,
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    """
    List logical metadata tables (blocks) associated with a given output.
    """
    project = service.getProjectDbRow(mapper, projectId, currentUser)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    items = service.listOutputMetadataTablesService(
        projectId=projectId,
        protocolId=protocolId,
        outputName=outputName,
        mapper=mapper,
        protocolIdIsScipionId=True,
    )

    from fastapi.responses import JSONResponse

    resp = JSONResponse(items)
    resp.headers["X-Debug-Auth"] = "ok"
    resp.headers["X-Debug-UserId"] = str(getattr(currentUser, "id", currentUser.get("id", "")))
    resp.headers["Vary"] = "Authorization"
    return resp


@router.get(
    "/{projectId}/protocols/{protocolId}/outputs/{outputName}/metadata/tables/{tableName}/schema",
    response_model=Any,
    status_code=status.HTTP_200_OK,
)
def getMetadataTableSchema(
    projectId: int,
    protocolId: int,
    outputName: str,
    tableName: str,
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    """
    Return logical schema for one metadata table: columns, renderers, flags.
    """
    project = service.getProjectDbRow(mapper, projectId, currentUser)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    schema = service.getMetadataTableSchemaService(
        projectId=projectId,
        protocolId=protocolId,
        outputName=outputName,
        tableName=tableName,
        mapper=mapper,
        protocolIdIsScipionId=True,
    )

    from fastapi.responses import JSONResponse

    resp = JSONResponse(schema)
    resp.headers["X-Debug-Auth"] = "ok"
    resp.headers["X-Debug-UserId"] = str(getattr(currentUser, "id", currentUser.get("id", "")))
    resp.headers["Vary"] = "Authorization"
    return resp

@router.post(
    "/{projectId}/protocols/{protocolId}/outputs/{outputName}/metadata/tables/{tableName}/actions",
    response_model=Any,
    status_code=status.HTTP_200_OK,
)
def runMetadataTableAction(
    projectId: int,
    protocolId: int,
    outputName: str,
    tableName: str,
    payload: MetadataTableActionRequest = Body(...),
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    # runMetadataTableAction
    project = service.loadPostgresqlRuntimeProjectForMutation(mapper=mapper,
                                                              projectId=projectId,
                                                              currentUser=currentUser)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    actionLabel = (payload.action or "").strip()
    if not actionLabel:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Missing action")

    rowIds = payload.ids or []
    if not isinstance(rowIds, list) or len(rowIds) == 0:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Missing ids",
        )

    subsetName = (payload.subsetName or "").strip() or "create subset"

    try:
        result = service.runMetadataTableActionService(
            projectId=projectId,
            protocolId=protocolId,
            outputName=outputName,
            tableName=tableName,
            action=actionLabel,
            subsetName=subsetName,
            ids=rowIds,
            currentUser=currentUser,
            mapper=mapper,
            protocolIdIsScipionId=True,
        )

        # normalizeServiceResult
        success = True
        message = None
        errors = None

        if isinstance(result, bool):
            success = bool(result)
        elif isinstance(result, dict):
            if "success" in result:
                success = bool(result.get("success"))
            if isinstance(result.get("message"), str):
                message = result.get("message")
            if isinstance(result.get("errors"), list):
                errors = [str(x) for x in result.get("errors") if x is not None]
        elif result is None:
            success = True
        else:
            # treatNonEmptyTruthinessAsSuccess
            success = True

        respPayload: Dict[str, Any] = {"success": success}
        if message:
            respPayload["message"] = message
        if errors:
            respPayload["errors"] = errors

        return JSONResponse(respPayload)

    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Error in runMetadataTableAction: %s", e)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to run metadata table action: {e}",
        )


@router.get(
    "/{projectId}/protocols/{protocolId}/outputs/{outputName}/metadata/tables/{tableName}/page",
    response_model=Any,
    status_code=status.HTTP_200_OK,
)
def getMetadataTablePage(
    projectId: int,
    protocolId: int,
    outputName: str,
    tableName: str,
    page: int = Query(1, ge=1, description="1-based page number"),
    pageSize: int = Query(100, ge=1, le=5000),
    sortBy: str = Query("id", description="Column name used for sorting"),
    asc: bool = Query(True, description="Sort ascending if true"),
    selectionOnly: bool = Query(
        False,
        description="If true, return only rows currently selected in this table (if implemented)",
    ),
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    """
    Return one logical page of rows for a metadata table.
    """
    project = service.getProjectDbRow(mapper, projectId, currentUser)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    pageData = service.getMetadataTablePageService(
        projectId=projectId,
        protocolId=protocolId,
        outputName=outputName,
        tableName=tableName,
        page=page,
        pageSize=pageSize,
        sortBy=sortBy,
        asc=asc,
        selectionOnly=selectionOnly,
        mapper=mapper,
        protocolIdIsScipionId=True,
    )

    from fastapi.responses import JSONResponse

    resp = JSONResponse(pageData)
    resp.headers["X-Debug-Auth"] = "ok"
    resp.headers["X-Debug-UserId"] = str(getattr(currentUser, "id", currentUser.get("id", "")))
    resp.headers["Vary"] = "Authorization"
    return resp


@router.get(
    "/{projectId}/protocols/{protocolId}/outputs/{outputName}/metadata/tables/{tableName}/export",
    response_model=None,
)
def exportMetadataTable(
    projectId: int,
    protocolId: int,
    outputName: str,
    tableName: str,
    fmt: str = Query(
        "csv",
        alias="format",
        pattern="^(csv|xlsx)$",
        description="Export format: csv or xlsx",
    ),
    selectionOnly: bool = Query(
        False,
        description="If true, export only selected rows (server-side selection, if implemented).",
    ),
    ids: Optional[str] = Query(
        None,
        description=(
            "Optional comma-separated row ids to export; "
            "if provided, takes precedence over selectionOnly."
        ),
    ),
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    """
    Export a metadata table (full or subset) as CSV/XLSX.
    """
    project = service.getProjectDbRow(mapper, projectId, currentUser)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    idList: Optional[List[int]] = None
    if ids:
        try:
            idList = [int(x) for x in ids.split(",") if x.strip()]
        except ValueError:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid 'ids' parameter. Expected comma-separated integers.",
            )

    resp = service.exportMetadataTableService(
        projectId=projectId,
        protocolId=protocolId,
        outputName=outputName,
        tableName=tableName,
        fmt=fmt,
        selectionOnly=selectionOnly,
        ids=idList,
        mapper=mapper,
        protocolIdIsScipionId=True,
    )
    resp.headers["X-Debug-Auth"] = "ok"
    resp.headers["X-Debug-UserId"] = str(getattr(currentUser, "id", currentUser.get("id", "")))
    resp.headers["Vary"] = "Authorization"
    return resp


@router.get("/{projectId}/protocols/{protocolId}/outputs/"
    "{outputName}/metadata/tables/{tableName}/row-position"
)
def getMetadataRowPosition(
        projectId: int,
        protocolId: int,
        outputName: str,
        tableName: str,
        rowId: int = Query(..., ge=1),
        sortBy: str = Query("id"),
        asc: bool = Query(True),
        currentUser=Depends(getCurrentUser),
        mapper: PostgresqlFlatMapper = Depends(getMapper),
        service: ProjectService = Depends(getProjectService),
):
    project = service.getProjectDbRow(
        mapper,
        projectId,
        currentUser,
    )

    if not project:
        raise HTTPException(
            status_code=404,
            detail="Project not found",
        )

    return service.getMetadataRowPositionService(
        projectId=projectId,
        protocolId=protocolId,
        outputName=outputName,
        tableName=tableName,
        rowId=rowId,
        sortBy=sortBy,
        asc=asc,
        mapper=mapper,
        protocolIdIsScipionId=True,
    )


@router.get(
    "/{projectId}/protocols/{protocolId}/outputs/{outputName}/metadata/tables/{tableName}/image",
    response_model=None,
)
def renderMetadataImageCell(
    projectId: int,
    protocolId: int,
    outputName: str,
    tableName: str,
    rowId: Optional[Union[int, str]] = Query(
        None,
        description=(
            "Logical row id (for selection/export workflows; "
            "optional in virtual scroll)."
        ),
    ),
    rowIndex: Optional[int] = Query(
        None,
        ge=0,
        description=(
            "0-based row index in the current table order "
            "(preferred for virtual scroll)."
        ),
    ),
    column: str = Query(
        ...,
        description="Column name that contains the image path or reference.",
    ),
    size: int = Query(
        256,
        ge=16,
        le=4096,
        description="Target size in pixels (the longest side; images are never enlarged past their own size).",
    ),
    applyTransform: bool = Query(
        False,
        description="If true, apply geometric transformation (rotation) if available.",
    ),
    inline: bool = Query(
        True,
        description="If true, send Content-Disposition inline (for browser display).",
    ),
    fmt: str = Query(
        "png",
        description=(
            "Image format to generate (png, jpeg, webp, etc.), "
            "implementation-dependent."
        ),
    ),
    sortBy: str = Query("id", description="Sort column for legacy positional image reads"),
    asc: bool = Query(True, description="Sort direction for positional image reads"),
    contrastMode: Literal["original", "enhanced", "volume"] = Query(
        "original",
        description="enhanced: class-average images; volume: volumes drawn as volumeView.",
    ),
    volumeView: Literal["surface", "projection", "slice"] = Query(
        "surface", description="How 3D class representatives and volumes are drawn."
    ),
    version: Optional[str] = Query(
        None,
        description="What the caller knows of the image file (e.g. when its Set was updated): a streaming "
                    "protocol rewrites its class averages in place, and another version is another image.",
    ),
    ifNoneMatch: Optional[str] = Header(None, alias="If-None-Match"),
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    """
    Render one image cell from a metadata table using the same logic as ImageRenderer.
    """
    project = service.getProjectDbRow(mapper, projectId, currentUser)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    resp = service.renderMetadataImageCellCachedService(
        projectId=projectId,
        protocolId=protocolId,
        outputName=outputName,
        tableName=tableName,
        rowId=rowId,
        rowIndex=rowIndex,
        columnName=column,
        size=size,
        applyTransform=applyTransform,
        inline=inline,
        fmt=fmt,
        sortBy=sortBy,
        asc=asc,
        mapper=mapper,
        ifNoneMatch=ifNoneMatch,
        protocolIdIsScipionId=True,
        # Preserve legacy calls for Original; Enhanced is opt-in.
        **({"contrastMode": contrastMode, "volumeView": volumeView} if contrastMode != "original" else {}),
        **({"version": version} if version is not None else {}),
    )
    resp.headers["X-Debug-Auth"] = "ok"
    resp.headers["X-Debug-UserId"] = str(getattr(currentUser, "id", currentUser.get("id", "")))
    resp.headers["Vary"] = "Authorization"
    return resp


class MetadataImageBatchItem(BaseModel):
    rowId: Optional[Union[StrictInt, StrictStr]] = None
    rowIndex: Optional[int] = Field(None, ge=0)
    columnName: str


class MetadataImageBatchRenderRequest(BaseModel):
    items: List[MetadataImageBatchItem] = Field(default_factory=list)
    size: int = Field(256, ge=16, le=2048)
    applyTransform: bool = False
    inline: bool = True
    fmt: str = "png"
    sortBy: str = "id"
    asc: bool = True
    contrastMode: Literal["original", "enhanced", "volume"] = "original"
    volumeView: Literal["surface", "projection", "slice"] = "surface"


@router.post(
    "/{projectId}/protocols/{protocolId}/outputs/{outputName}/metadata/tables/{tableName}/image/batch",
    response_model=Any,
    status_code=status.HTTP_200_OK,
)
def renderMetadataImageCellsBatch(
    projectId: int,
    protocolId: int,
    outputName: str,
    tableName: str,
    payload: MetadataImageBatchRenderRequest,
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    """
    Render several metadata image cells in one request. Intended for
    populating a freshly-scrolled screenful of gallery thumbnails without
    one HTTP round trip per cell.
    """
    project = service.getProjectDbRow(mapper, projectId, currentUser)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    result = service.renderMetadataImageCellsBatchService(
        projectId=projectId,
        protocolId=protocolId,
        outputName=outputName,
        tableName=tableName,
        items=[(item.rowId, item.rowIndex, item.columnName) for item in payload.items],
        size=payload.size,
        applyTransform=payload.applyTransform,
        inline=payload.inline,
        fmt=payload.fmt,
        sortBy=payload.sortBy,
        asc=payload.asc,
        mapper=mapper,
        protocolIdIsScipionId=True,
        **({"contrastMode": payload.contrastMode, "volumeView": payload.volumeView}
           if payload.contrastMode != "original" else {}),
    )

    resp = JSONResponse(result)
    resp.headers["X-Debug-Auth"] = "ok"
    resp.headers["X-Debug-UserId"] = str(getattr(currentUser, "id", currentUser.get("id", "")))
    resp.headers["Vary"] = "Authorization"
    return resp


@router.get(
    "/{projectId}/protocols/{protocolId}/outputs/{outputName}/metadata/tables/{tableName}/rows",
    response_model=Any,
    status_code=status.HTTP_200_OK,
)
def getMetadataTableWindow(
    projectId: int,
    protocolId: int,
    outputName: str,
    tableName: str,
    offset: int = Query(
        0,
        ge=0,
        description="0-based starting row index in the current table order",
    ),
    limit: int = Query(
        2000,
        ge=1,
        le=10000,
        description="Maximum number of rows to return in this window",
    ),
    selectionOnly: bool = Query(
        False,
        description="If true, use server-side selection instead of the full table",
    ),
    sortBy: str = Query(
        'id',
        description="Column used to sort",
    ),
    asc: bool = Query(
        True,
        description="Sort order"),
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    """
    Return a window (offset + limit) of rows for a metadata table.
    """
    project = service.getProjectDbRow(mapper, projectId, currentUser)
    if not project:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Project not found")

    windowData = service.getMetadataTableWindowService(
        projectId=projectId,
        protocolId=protocolId,
        outputName=outputName,
        tableName=tableName,
        offset=offset,
        limit=limit,
        selectionOnly=selectionOnly,
        sortBy=sortBy,
        asc=asc,
        mapper=mapper,
        protocolIdIsScipionId=True,
    )

    from fastapi.responses import JSONResponse

    resp = JSONResponse(windowData)
    resp.headers["X-Debug-Auth"] = "ok"
    resp.headers["X-Debug-UserId"] = str(getattr(currentUser, "id", currentUser.get("id", "")))
    resp.headers["Vary"] = "Authorization"
    return resp

# ======================================================================
#                            ANALYZE RESULTS:  EXTERNAL VIEWERS
# ======================================================================
@router.get(
    "/{projectId}/protocols/{protocolId}/outputs/{outputName}/external-viewers",
    response_model=Any,
    status_code=status.HTTP_200_OK,
)
def listExternalViewers(
    projectId: int,
    protocolId: int,
    outputName: str,
    objectId: Optional[Union[str, int]] = Query(None),
    objectKind: Optional[str] = Query(None),
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    project = (
        service
        .loadPostgresqlRuntimeProjectForMutation(
            mapper=mapper,
            projectId=projectId,
            currentUser=currentUser,
        )
    )
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    try:
        viewers = service.listExternalViewers(
            protocolId=protocolId,
            outputName=outputName,
            objectId=objectId,
            objectKind=objectKind,
            mapper=mapper,
            projectId=projectId,
            protocolIdIsScipionId=True,
        )

        return {"viewers": viewers or []}

    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Error in listExternalViewers: %s", e)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to list external viewers: {e}",
        )


@router.post(
    "/{projectId}/protocols/{protocolId}/outputs/{outputName}/external-viewers/{viewerId}/launch",
    response_model=Any,
    status_code=status.HTTP_200_OK,
)
def launchExternalViewer(
    projectId: int,
    protocolId: int,
    outputName: str,
    viewerId: str,
    payload: Optional[ExternalViewerLaunchRequest] = Body(default=None),
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    project = (
        service
        .loadPostgresqlRuntimeProjectForMutation(
            mapper=mapper,
            projectId=projectId,
            currentUser=currentUser,
        )
    )
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    payload = payload or ExternalViewerLaunchRequest()

    try:
        return service.launchExternalViewer(
            protocolId=protocolId,
            outputName=outputName,
            viewerId=viewerId,
            objectId=payload.objectId,
            objectKind=payload.objectKind,
            params=payload.params or {},
            mapper=mapper,
            projectId=projectId,
            protocolIdIsScipionId=True,
            inBrowserUserId=int(currentUser["id"]) if payload.inBrowser else None,
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Error in launchExternalViewer: %s", e)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to launch external viewer: {e}",
        )
# ======================================================================
#                            PROTOCOL TAGS
# ======================================================================


@router.get(
    "/{projectId}/tags",
    response_model=Any,
    status_code=status.HTTP_200_OK,
)
def listProjectTags(
    projectId: int,
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    # ensureProjectExists
    project = service.getProjectDbRow(mapper, projectId, currentUser)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    return service.listProjectTags(mapper=mapper, projectId=projectId, currentUser=currentUser)


@router.post(
    "/{projectId}/tags",
    response_model=Any,
    status_code=status.HTTP_201_CREATED,
)
def createProjectTag(
    projectId: int,
    payload: ProtocolTagCreateIn,
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    # ensureProjectExists
    project = service.getProjectDbRow(mapper, projectId, currentUser)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    return service.createProjectTag(
        mapper=mapper,
        projectId=projectId,
        currentUser=currentUser,
        payload=payload,
    )


@router.put(
    "/{projectId}/tags/{tagId}",
    response_model=Any,
    status_code=status.HTTP_200_OK,
)
def updateProjectTag(
    projectId: int,
    tagId: str,
    payload: ProtocolTagUpdateIn,
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    # ensureProjectExists
    project = service.getProjectDbRow(mapper, projectId, currentUser)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    return service.updateProjectTag(
        mapper=mapper,
        projectId=projectId,
        tagId=tagId,
        currentUser=currentUser,
        payload=payload,
    )


@router.delete(
    "/{projectId}/tags/{tagId}",
    response_model=Any,
    status_code=status.HTTP_200_OK,
)
def deleteProjectTag(
    projectId: int,
    tagId: str,
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    # ensureProjectExists
    project = service.getProjectDbRow(mapper, projectId, currentUser)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    if not service.deleteProjectTag(mapper=mapper, projectId=projectId, tagId=tagId, currentUser=currentUser):
        raise HTTPException(status_code=404, detail="Tag not found")
    return {"success": True}


@router.get(
    "/{projectId}/protocols/{protocolId}/tags",
    response_model=Any,
    status_code=status.HTTP_200_OK,
)
def listProtocolTags(
    projectId: int,
    protocolId: int,
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    # ensureProjectExists
    project = service.getProjectDbRow(mapper, projectId, currentUser)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    return service.listProtocolTags(
        mapper=mapper,
        projectId=projectId,
        protocolId=protocolId,
        currentUser=currentUser,
        protocolIdIsScipionId=True,
    )


@router.put(
    "/{projectId}/protocols/{protocolId}/tags",
    response_model=Any,
    status_code=status.HTTP_200_OK,
)
def setProtocolTags(
    projectId: int,
    protocolId: int,
    payload: ProtocolTagsSetIn,
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    # ensureProjectExists
    project = service.getProjectDbRow(mapper, projectId, currentUser)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    return service.setProtocolTags(
        mapper=mapper,
        projectId=projectId,
        protocolId=protocolId,
        tagIds=payload.tagIds or [],
        currentUser=currentUser,
        protocolIdIsScipionId=True,
    )


@router.get(
    "/{projectId}/context-menu-visibility",
    response_model=Any,
    status_code=status.HTTP_200_OK,
)
def getContextMenuVisibilityPolicy(
    projectId: int,
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    project = service.getProjectDbRow(mapper, projectId, currentUser)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    return service.getContextMenuVisibilityPolicy()


# ======================================================================
#                            THUMBNAILS
# ======================================================================
def _attachDebugHeaders(response, currentUser):
    # _attachDebugHeaders
    response.headers["X-Debug-Auth"] = "ok"
    response.headers["X-Debug-UserId"] = str(
        getattr(currentUser, "id", currentUser.get("id", ""))
    )
    response.headers["Vary"] = "Authorization"
    return response


def _buildThumbnailEtag(filePath: str) -> str:
    # _buildThumbnailEtag
    statResult = os.stat(filePath)
    payload = f"{filePath}:{int(statResult.st_mtime_ns)}:{int(statResult.st_size)}"
    digest = hashlib.sha1(payload.encode("utf-8")).hexdigest()
    return f'"{digest}"'


def _isNotModified(request: Request, etag: str) -> bool:
    # _isNotModified
    inm = request.headers.get("if-none-match")
    if not inm:
        return False

    tokens = [token.strip() for token in inm.split(",") if token.strip()]
    return etag in tokens


def _buildCachedThumbnailResponse(
    request: Request,
    filePath: str,
    filename: str,
    currentUser,
    maxAge: int = 120,
):
    # _buildCachedThumbnailResponse
    statResult = os.stat(filePath)
    etag = _buildThumbnailEtag(filePath)

    cacheHeaders = {
        "Cache-Control": f"private, max-age={int(maxAge)}, stale-while-revalidate=300",
        "ETag": etag,
        "Last-Modified": formatdate(statResult.st_mtime, usegmt=True),
        "Access-Control-Expose-Headers": "Content-Disposition, ETag, Last-Modified, Cache-Control",
    }

    if _isNotModified(request, etag):
        response = Response(status_code=status.HTTP_304_NOT_MODIFIED, headers=cacheHeaders)
        return _attachDebugHeaders(response, currentUser)

    response = FileResponse(
        path=filePath,
        media_type="image/png",
        headers={
            **cacheHeaders,
            "Content-Disposition": f'inline; filename="{filename}"',
        },
    )
    return _attachDebugHeaders(response, currentUser)


def _loadThumbnailProjectContext(
    service: ProjectService,
    mapper: PostgresqlFlatMapper,
    projectId: int,
    currentUser: Dict[str, Any],
) -> dict:
    dbProj = service.getProjectDbRow(mapper, projectId, currentUser)
    if not dbProj:
        raise HTTPException(status_code=404, detail="Project not found")

    service.loadProjectForThumbnails(
        dbProj,
        mapper=mapper,
    )
    return dbProj


def _runThumbnailProjectJob(
    service: ProjectService,
    mapper: PostgresqlFlatMapper,
    projectId: int,
    currentUser: Dict[str, Any],
    job,
):
    with _thumbnailProjectLock:
        try:
            _loadThumbnailProjectContext(service, mapper, projectId, currentUser)
            return job()
        finally:
            _clearThumbnailProjectContext(service)


def _clearThumbnailProjectContext(service: ProjectService) -> None:
    try:
        service.clearCurrentProject()
    except Exception:
        logger.debug("Could not clear thumbnail project context", exc_info=True)


@router.get(
    "/{projectId}/revision",
    response_model=Any,
    summary="A fingerprint of the project graph, to tell cheaply whether it changed",
)
def getProjectRevision(
    projectId: int,
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    if not service.getProjectDbRow(mapper, projectId, currentUser):
        raise HTTPException(status_code=404, detail="Project not found")
    payload = mapper.getProjectRevision(projectId)
    return JSONResponse(payload, headers={"Cache-Control": "no-store"})


@router.get(
    "/{projectId}/overview",
    response_model=Any,
    summary="The project at a glance: runs by status, running, failed and recent runs, run times",
)
def getProjectOverview(
    projectId: int,
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    from app.backend.api.services import project_overview

    if not service.getProjectDbRow(mapper, projectId, currentUser):
        raise HTTPException(status_code=404, detail="Project not found")
    payload = project_overview.projectOverview(mapper, projectId)
    payload["results"] = _projectResults(mapper, projectId)
    return JSONResponse(payload, headers={"Cache-Control": "no-store"})


def _projectResults(mapper, projectId: int) -> List[Dict[str, Any]]:
    """The outputs marked as the project's final results; none when they cannot be read (never breaks a page)."""
    from app.backend.mapper.project_results_mapper import ProjectResultsPostgresqlMapper

    try:
        return ProjectResultsPostgresqlMapper(mapper.db).results(projectId)
    except Exception:
        logger.warning("Could not read the final results of project %s", projectId, exc_info=True)
        try:
            mapper.db.rollback()
        except Exception:
            pass
        return []


class ProjectResultIn(BaseModel):
    protocolId: str = Field(..., max_length=32)
    outputName: str = Field(..., max_length=200)
    note: str = Field("", max_length=300)


def _changeResult(projectId: int, body: "ProjectResultIn", remove: bool, currentUser, mapper, service,
                  db) -> Dict[str, Any]:
    """Mark (or no longer) an output as a final result of the project: who may work in it, an output of a finished
    protocol (as the assistant's card checks it)."""
    from app.backend.api.services.assistant_actions import ProposalError
    from app.backend.api.services.project_results import resultCard
    from app.backend.mapper.assistant_mapper import AssistantPostgresqlMapper
    from app.backend.mapper.help_chat_mapper import HelpChatPostgresqlMapper
    from app.backend.mapper.project_results_mapper import ProjectResultsPostgresqlMapper

    project = service.getProjectDbRow(mapper, projectId, currentUser)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    checkProjectAccess(project, "work")
    results = ProjectResultsPostgresqlMapper(db)
    protocols, outputs = AssistantPostgresqlMapper(db), HelpChatPostgresqlMapper(db)
    try:
        card = resultCard(projectId, body.protocolId, body.outputName, body.note, remove,
                          lambda pid: protocols.protocol(projectId, pid),
                          lambda pid: outputs.protocolOutputs(projectId, pid), results.results(projectId))
    except ProposalError as error:
        raise HTTPException(status_code=409, detail=str(error))
    if remove:
        results.unmark(projectId, card["protocolId"], card["output"])
    else:
        results.mark(projectId, card["protocolId"], card["output"], card["note"], currentUser["id"])
    return {"results": results.results(projectId)}


@router.post(
    "/{projectId}/results",
    response_model=Any,
    summary="Mark an output as one of the project's final results (or change its note)",
)
def markProjectResult(
    projectId: int,
    body: ProjectResultIn,
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    return _changeResult(projectId, body, False, currentUser, mapper, service, mapper.db)


@router.delete(
    "/{projectId}/results",
    response_model=Any,
    summary="An output is no longer one of the project's final results",
)
def unmarkProjectResult(
    projectId: int,
    protocolId: str = Query(..., max_length=32),
    outputName: str = Query(..., max_length=200),
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    return _changeResult(projectId, ProjectResultIn(protocolId=protocolId, outputName=outputName), True,
                         currentUser, mapper, service, mapper.db)


@router.get(
    "/{projectId}/results",
    response_model=Any,
    summary="The outputs marked as the project's final results (a star on their protocol in the graph)",
)
def getProjectResults(
    projectId: int,
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    if not service.getProjectDbRow(mapper, projectId, currentUser):
        raise HTTPException(status_code=404, detail="Project not found")
    return JSONResponse({"results": _projectResults(mapper, projectId)}, headers={"Cache-Control": "no-store"})


@router.get(
    "/{projectId}/monitor",
    response_model=Any,
    summary="The streaming chain of a project: its stages, their rates and the CTF and drift of what comes out",
)
def getProjectStreamingMonitor(
    projectId: int,
    micrographsSetId: Optional[int] = Query(
        None, description="The micrographs to follow (the aligner's, or what a filter kept); the CTF's by default."),
    ctfSetId: Optional[int] = Query(None, description="The CTF output to follow; the newest one by default."),
    coordinatesSetId: Optional[int] = Query(
        None, description="The picking to follow; by default the one that goes furthest (to 2D classes)."),
    particlesSetId: Optional[int] = Query(
        None, description="The particles to follow, among those made from the picking; its extraction by default."),
    classesSetId: Optional[int] = Query(None, description="The 2D classes to follow; the nearest to the particles by default."),
    afterSetId: Optional[int] = Query(None, description="The CTF output of the points the caller has."),
    afterRowId: Optional[int] = Query(None, description="The cursor of the last answer: what the caller has."),
    afterPickSetId: Optional[int] = Query(None, description="The coordinates output of the counts the caller has."),
    afterPickRowId: Optional[int] = Query(None, description="The picking cursor of the last answer."),
    afterDoseKey: Optional[str] = Query(None, description="The dose analysis of the points the caller has."),
    afterDoseRowId: Optional[int] = Query(None, description="The dose cursor of the last answer."),
    qualityWindowSize: int = Query(0, ge=0, le=5000, description="Recent imported movies per quality window; 0 omits the exposure snapshot."),
    acquisitionSetId: Optional[int] = Query(
        None, description="The acquisition (an import) whose branch to follow; by default the open one that received something last."),
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    from app.backend.api.services import streaming_monitor

    if not service.getProjectDbRow(mapper, projectId, currentUser):
        raise HTTPException(status_code=404, detail="Project not found")
    payload = streaming_monitor.streamingMonitor(mapper, projectId, ctfSetId=ctfSetId, afterSetId=afterSetId,
                                                 afterRowId=afterRowId, afterPickSetId=afterPickSetId,
                                                 afterPickRowId=afterPickRowId, coordinatesSetId=coordinatesSetId,
                                                 classesSetId=classesSetId, afterDoseKey=afterDoseKey,
                                                 afterDoseRowId=afterDoseRowId, qualityWindowSize=qualityWindowSize,
                                                 acquisitionSetId=acquisitionSetId, particlesSetId=particlesSetId,
                                                 micrographsSetId=micrographsSetId)
    return JSONResponse(payload, headers={"Cache-Control": "no-store"})


@router.get(
    "/{projectId}/monitor/tomo",
    response_model=Any,
    summary="The tomography stream of a project: its stages and the quality of each tilt series",
)
def getProjectTomoMonitor(
    projectId: int,
    tsSetId: Optional[int] = Query(None, description="The acquired tilt series to follow; the newest by default."),
    ctfSetId: Optional[int] = Query(None, description="The CTF of those tilt series to follow; the nearest by default."),
    alignedSetId: Optional[int] = Query(
        None, description="The aligned tilt series to follow; those the nearest tomograms were made from by default."),
    tomogramsSetId: Optional[int] = Query(None, description="The tomograms of that alignment to follow; the nearest by default."),
    pickingSetId: Optional[int] = Query(None, description="The 3D picking on those tomograms to follow; the nearest by default."),
    acquisitionSetId: Optional[int] = Query(
        None, description="The acquisition (an import) whose branch to follow; by default the open one that received something last."),
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    from app.backend.api.services import tomo_monitor

    if not service.getProjectDbRow(mapper, projectId, currentUser):
        raise HTTPException(status_code=404, detail="Project not found")
    payload = tomo_monitor.tomoMonitor(mapper, projectId, tsSetId=tsSetId, acquisitionSetId=acquisitionSetId,
                                       ctfSetId=ctfSetId, alignedSetId=alignedSetId, tomogramsSetId=tomogramsSetId,
                                       pickingSetId=pickingSetId)
    return JSONResponse(payload, headers={"Cache-Control": "no-store"})


@router.get(
    "/{projectId}/monitor/tomo/tiltseries",
    response_model=Any,
    summary="Per tilt image of one tilt series of the stream: angle, dose, CTF, alignment and residual",
)
def getProjectTomoMonitorTiltSeries(
    projectId: int,
    tsId: str = Query(..., description="The tilt series."),
    tsSetId: Optional[int] = Query(None, description="The acquired tilt series followed."),
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    from app.backend.api.services import tomo_monitor

    if not service.getProjectDbRow(mapper, projectId, currentUser):
        raise HTTPException(status_code=404, detail="Project not found")
    detail = tomo_monitor.tiltSeriesDetail(mapper, projectId, tsId, tsSetId=tsSetId)
    if detail is None:
        raise HTTPException(status_code=404, detail="Tilt series not found")
    return JSONResponse(detail, headers={"Cache-Control": "no-store"})


@router.get(
    "/{projectId}/monitor/tomo/tomograms/{setId}/{itemId}/slice",
    response_model=None,
    summary="The central slice of one tomogram of the stream, cached by the file's version",
)
def getProjectTomoMonitorSlice(
    projectId: int,
    setId: int,
    itemId: int,
    size: int = Query(160, ge=32, le=1024, description="The longest side of the image."),
    ifNoneMatch: Optional[str] = Header(None, alias="If-None-Match"),
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    from app.backend.api.services import tomo_monitor

    if not service.getProjectDbRow(mapper, projectId, currentUser):
        raise HTTPException(status_code=404, detail="Project not found")
    path = tomo_monitor.tomogramPath(mapper, projectId, setId, itemId)
    if not path:
        raise HTTPException(status_code=404, detail="Tomogram file not found")
    sliceIndex = tomo_monitor.centralSlice(path)
    renderArgs = dict(volumePath=path, tomogramId="%s:%s" % (setId, itemId), sliceIndex=sliceIndex, axis="z",
                      colormap=None, normalize="minmax", windowMin=None, windowMax=None, scale=1.0, fmt="webp",
                      thumb=size, fast=True, quality=75)
    cacheKey = service._buildVolumeSliceCacheKey(**renderArgs)
    etag = service._etagFromCacheKey(cacheKey)
    if service._requestMatchesEtag(ifNoneMatch, etag):
        return Response(status_code=304, headers={"ETag": etag})
    cached = service._getCachedVolumeSliceResponse(cacheKey)
    if cached is not None:
        cached.headers["ETag"] = etag
        return cached
    response = service._renderTomogramSliceFromPath(inline=True, **renderArgs)
    response.headers["ETag"] = etag
    return service._storeCachedVolumeSliceResponse(cacheKey, response)


@router.put(
    "/{projectId}/monitor/thresholds",
    response_model=Any,
    summary="Change the streaming monitor thresholds of a project; a null threshold raises no alert",
)
def saveProjectMonitorThresholds(
    projectId: int,
    thresholds: Dict[str, Any] = Body(..., description="Threshold name -> value in A, or null."),
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    from app.backend.api.services import streaming_monitor

    if not service.getProjectDbRow(mapper, projectId, currentUser):
        raise HTTPException(status_code=404, detail="Project not found")
    try:
        saved = streaming_monitor.saveThresholds(mapper, projectId, (currentUser or {}).get("id"), thresholds)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error))
    except streaming_monitor.ThresholdsNotKept as error:
        raise HTTPException(status_code=503, detail=str(error))
    return {"thresholds": saved}


def _userName(user: Optional[dict]) -> str:
    user = user or {}
    name = " ".join(part for part in (user.get("firstName"), user.get("lastName")) if part)
    return name or str(user.get("email") or user.get("id") or "unknown")


@router.get(
    "/{projectId}/monitor/filters",
    response_model=Any,
    summary="The filters of the workflow that can apply the monitor's thresholds, and what they judge by now",
)
def getProjectMonitorFilters(
    projectId: int,
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    from app.backend.api.services import monitor_filters

    project = service.getProjectDbRow(mapper, projectId, currentUser)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    return {"filters": monitor_filters.workflowFilters(mapper, projectId, project["name"])}


@router.post(
    "/{projectId}/monitor/filters/apply",
    response_model=Any,
    summary="Make the running filters of the workflow judge what comes from now on with the monitor's thresholds",
)
def applyProjectMonitorThresholds(
    projectId: int,
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    from app.backend.api.services import monitor_filters

    project = service.getProjectDbRow(mapper, projectId, currentUser)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    checkProjectAccess(project, "work")
    try:
        filters = monitor_filters.applyToWorkflow(mapper, projectId, project["name"], _userName(currentUser))
    except OSError as error:
        logger.warning("The monitor thresholds of project %s could not reach its filters", projectId, exc_info=True)
        raise HTTPException(status_code=503, detail="The new limits could not be written: %s" % error)
    return {"filters": filters}


@router.get(
    "/{projectId}/disk-usage",
    response_model=Any,
    summary="Disk usage of the project's protocols, counted in the background",
)
def getProjectDiskUsage(
    projectId: int,
    refresh: bool = Query(False, description="Count again even if the last count is recent."),
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    from app.backend.api.services import project_overview

    dbProj = service.getProjectDbRow(mapper, projectId, currentUser)
    if not dbProj:
        raise HTTPException(status_code=404, detail="Project not found")
    payload = project_overview.diskUsageCache.get(
        projectId, str(dbProj["name"]), project_overview.projectProtocols(mapper, projectId), refresh=refresh)
    return JSONResponse(payload, headers={"Cache-Control": "no-store"})


@router.get(
    "/{projectId}/protocols/{protocolId}/launches",
    response_model=Any,
    summary="The parameters of every launch of a protocol, newest first",
)
def listProtocolLaunches(
    projectId: int,
    protocolId: int,
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    from app.backend.api.services import protocol_history

    if not service.getProjectDbRow(mapper, projectId, currentUser):
        raise HTTPException(status_code=404, detail="Project not found")
    return {"launches": protocol_history.listLaunches(mapper, projectId, protocolId)}


@router.get(
    "/{projectId}/thumbnails",
    response_model=Any,
    summary="The thumbnails of a project's card or of every output, without loading the project",
)
def listProjectThumbnails(
    projectId: int,
    scope: Literal["card", "graph"] = Query("card"),
    size: int = Query(256, ge=64, le=2048),
    maxProtocols: int = Query(6, ge=1, le=24),
    maxOutputsPerProtocol: int = Query(2, ge=1, le=12),
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    from app.backend.thumbnails.service import listProjectThumbnails as listThumbnails

    dbProj = service.getProjectDbRow(mapper, projectId, currentUser)
    if not dbProj:
        raise HTTPException(status_code=404, detail="Project not found")
    payload = listThumbnails(
        mapper,
        projectId=projectId,
        projectPath=dbProj["name"],
        userId=int(currentUser["id"]),
        scope=scope,
        size=size,
        maxProtocols=maxProtocols,
        maxOutputsPerProtocol=maxOutputsPerProtocol,
    )
    return JSONResponse(payload, headers={"Cache-Control": "no-store", "Vary": "Authorization"})


@router.get(
    "/{projectId}/protocols/{protocolId}/outputs/{outputName}/thumbnail-image",
    response_model=None,
    summary="The thumbnail image of an output (202 while it is being drawn)",
)
def getOutputThumbnailImage(
    projectId: int,
    protocolId: str,
    outputName: str,
    size: int = Query(256, ge=64, le=2048),
    sig: Optional[str] = Query(None, max_length=64),
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    from app.backend.thumbnails.service import outputThumbnailImage

    dbProj = service.getProjectDbRow(mapper, projectId, currentUser)
    if not dbProj:
        raise HTTPException(status_code=404, detail="Project not found")
    response = outputThumbnailImage(
        mapper,
        projectId=projectId,
        projectPath=dbProj["name"],
        userId=int(currentUser["id"]),
        protocolId=protocolId,
        outputName=outputName,
        size=size,
        signature=sig,
    )
    response.headers["Vary"] = "Authorization"
    return response


@router.get(
    "/{projectId}/thumbnail",
    response_model=None,
    status_code=status.HTTP_200_OK,
)
def getProjectThumbnail(
    request: Request,
    projectId: int,
    size: int = Query(640, ge=128, le=2048),
    maxProtocols: int = Query(6, ge=1, le=12),
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    try:
        with _thumbnailProjectLock:
            try:
                _loadThumbnailProjectContext(service, mapper, projectId, currentUser)

                result = service.buildProjectThumbnail(
                    force=False,
                    size=size,
                    maxProtocols=maxProtocols,
                )
            finally:
                _clearThumbnailProjectContext(service)

        thumbPath = result.get("absolutePath")
        if not thumbPath:
            raise HTTPException(status_code=404, detail="Project thumbnail not found")

        return _buildCachedThumbnailResponse(
            request=request,
            filePath=thumbPath,
            filename="project_thumbnail.png",
            currentUser=currentUser,
            maxAge=900,
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Error in getProjectThumbnail: %s", e)
        raise HTTPException(
            status_code=500,
            detail=f"Failed to load project thumbnail: {e}",
        )


@router.post(
    "/{projectId}/thumbnail/rebuild",
    response_model=Any,
    status_code=status.HTTP_200_OK,
)
def rebuildProjectThumbnail(
    projectId: int,
    size: int = Query(640, ge=128, le=2048),
    maxProtocols: int = Query(6, ge=1, le=12),
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    try:
        with _thumbnailProjectLock:
            try:
                _loadThumbnailProjectContext(service, mapper, projectId, currentUser)

                result = service.buildProjectThumbnail(
                    force=True,
                    size=size,
                    maxProtocols=maxProtocols,
                )
            finally:
                _clearThumbnailProjectContext(service)

        response = JSONResponse(
            {
                "success": True,
                "thumbnail": result,
            }
        )
        return _attachDebugHeaders(response, currentUser)

    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Error in rebuildProjectThumbnail: %s", e)
        raise HTTPException(
            status_code=500,
            detail=f"Failed to rebuild project thumbnail: {e}",
        )


@router.get(
    "/{projectId}/protocols/{protocolId}/thumbnail",
    response_model=None,
    status_code=status.HTTP_200_OK,
)
def getProtocolThumbnail(
    request: Request,
    projectId: int,
    protocolId: int,
    size: int = Query(320, ge=128, le=1024),
    outputName: Optional[str] = Query(None),
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    try:
        def buildThumbnail():
            if outputName:
                return service.buildProtocolOutputThumbnail(
                    protocolId=protocolId,
                    outputName=outputName,
                    force=False,
                    size=size,
                    mapper=mapper,
                    projectId=projectId,
                    protocolIdIsScipionId=True,
                )

            return service.buildProtocolThumbnail(
                protocolId=protocolId,
                force=False,
                size=size,
                mapper=mapper,
                projectId=projectId,
                protocolIdIsScipionId=True,
            )

        result = _runThumbnailProjectJob(
            service=service,
            mapper=mapper,
            projectId=projectId,
            currentUser=currentUser,
            job=buildThumbnail,
        )

        thumbPath = result.get("absolutePath")
        if not thumbPath:
            raise HTTPException(status_code=404, detail="Protocol thumbnail not found")

        return _buildCachedThumbnailResponse(
            request=request,
            filePath=thumbPath,
            filename=f"protocol_{protocolId}_thumbnail.png",
            currentUser=currentUser,
            maxAge=900,
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Error in getProtocolThumbnail: %s", e)
        raise HTTPException(
            status_code=500,
            detail=f"Failed to load protocol thumbnail: {e}",
        )


@router.post(
    "/{projectId}/protocols/{protocolId}/thumbnail/rebuild",
    response_model=Any,
    status_code=status.HTTP_200_OK,
)
def rebuildProtocolThumbnail(
    projectId: int,
    protocolId: int,
    size: int = Query(320, ge=128, le=1024),
    outputName: Optional[str] = Query(None),
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(getProjectService),
):
    try:
        def buildThumbnail():
            if outputName:
                return service.buildProtocolOutputThumbnail(
                    protocolId=protocolId,
                    outputName=outputName,
                    force=True,
                    size=size,
                    mapper=mapper,
                    projectId=projectId,
                    protocolIdIsScipionId=True,
                )

            return service.buildProtocolThumbnail(
                protocolId=protocolId,
                force=True,
                size=size,
                mapper=mapper,
                projectId=projectId,
                protocolIdIsScipionId=True,
            )

        result = _runThumbnailProjectJob(
            service=service,
            mapper=mapper,
            projectId=projectId,
            currentUser=currentUser,
            job=buildThumbnail,
        )

        response = JSONResponse(
            {
                "success": True,
                "thumbnail": result,
            }
        )
        return _attachDebugHeaders(response, currentUser)

    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Error in rebuildProtocolThumbnail: %s", e)
        raise HTTPException(
            status_code=500,
            detail=f"Failed to rebuild protocol thumbnail: {e}",
        )


@router.get(
    "/{projectId}/thumbnail-items",
    response_model=Any,
    status_code=status.HTTP_200_OK,
)
def listProjectThumbnailItems(
        projectId: int,
        size: int = Query(320, ge=128, le=1024),
        maxProtocols: int = Query(12, ge=1, le=24),
        maxOutputsPerProtocol: int = Query(4, ge=1, le=12),
        inlineImages: bool = Query(False),
        currentUser=Depends(getCurrentUser),
        mapper: PostgresqlFlatMapper = Depends(getMapper),
        service: ProjectService = Depends(getProjectService),
):
    try:
        with _thumbnailProjectLock:
            dbProj = service.getProjectDbRow(mapper, projectId, currentUser)
            if not dbProj:
                raise HTTPException(status_code=404, detail="Project not found")

            service.loadProjectForThumbnails(
                dbProj,
                mapper=mapper,
            )

            items = service.listProjectThumbnailItems(
                projectId=projectId,
                force=False,
                size=size,
                maxProtocols=maxProtocols,
                maxOutputsPerProtocol=maxOutputsPerProtocol,
                inlineImages=inlineImages,
                mapper=mapper,
            )
        response = JSONResponse(items)
        response.headers["Cache-Control"] = "private, max-age=60, stale-while-revalidate=300"
        response.headers["Access-Control-Expose-Headers"] = "Cache-Control"
        return _attachDebugHeaders(response, currentUser)

    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Error in listProjectThumbnailItems: %s", e)
        raise HTTPException(
            status_code=500,
            detail=f"Failed to list project thumbnail items: {e}",
        )
    finally:
        _clearThumbnailProjectContext(service)


@router.get(
    "/{projectId}/protocols/{protocolId}/outputs/{outputName}/thumbnail",
    response_model=None,
    status_code=status.HTTP_200_OK,
)
def getProtocolOutputThumbnail(
        request: Request,
        projectId: int,
        protocolId: int,
        outputName: str,
        size: int = Query(
            320,
            ge=128,
            le=1024,
        ),
        currentUser=Depends(
            getCurrentUser
        ),
        mapper: PostgresqlFlatMapper = Depends(
            getMapper
        ),
        service: ProjectService = Depends(
            getProjectService
        ),
):
    try:
        def buildThumbnail():
            return (
                service
                .buildProtocolOutputThumbnail(
                    protocolId=protocolId,
                    outputName=outputName,
                    force=False,
                    size=size,
                    mapper=mapper,
                    projectId=projectId,
                )
            )

        result = _runThumbnailProjectJob(
            service=service,
            mapper=mapper,
            projectId=projectId,
            currentUser=currentUser,
            job=buildThumbnail,
        )

        thumbPath = result.get(
            "absolutePath"
        )

        if not thumbPath:
            logger.warning(
                "Protocol output thumbnail not found. "
                "projectId=%s protocolId=%s "
                "outputName=%s result=%s",
                projectId,
                protocolId,
                outputName,
                result,
            )

            raise HTTPException(
                status_code=404,
                detail={
                    "message": (
                        "Protocol output thumbnail "
                        "not found"
                    ),
                    "projectId": projectId,
                    "protocolId": protocolId,
                    "outputName": outputName,
                    "result": result,
                },
            )

        return _buildCachedThumbnailResponse(
            request=request,
            filePath=thumbPath,
            filename=(
                f"protocol_{protocolId}_"
                f"{outputName}_thumbnail.png"
            ),
            currentUser=currentUser,
            maxAge=900,
        )

    except HTTPException:
        raise

    except Exception as e:
        logger.exception(
            "Error in getProtocolOutputThumbnail: %s",
            e,
        )

        raise HTTPException(
            status_code=500,
            detail=(
                "Failed to load protocol output "
                f"thumbnail: {e}"
            ),
        )


@router.post(
    "/{projectId}/output-thumbnails",
    response_model=Any,
    status_code=status.HTTP_200_OK,
)
async def getProtocolOutputThumbnailsBatch(
    projectId: int,
    payload: ProtocolOutputThumbnailsRequest,
    currentUser=Depends(getCurrentUser),
):
    requestedOutputs = [
        {
            "protocolId":
                int(item.protocolId),
            "outputName":
                str(item.outputName),
        }
        for item in (
            payload.outputs
            or []
        )
    ]

    response = (
        await
        runOutputThumbnailsBatchInProcess(
            projectId=projectId,
            userId=int(
                currentUser["id"]
            ),
            size=payload.size,
            inlineImages=(
                payload.inlineImages
            ),
            outputs=requestedOutputs,
            protocolIdIsScipionId=True,
        )
    )

    return _attachDebugHeaders(
        response,
        currentUser,
    )

# *****************************************
# RelationParam routers
# *****************************************
@router.post(
    "/{projectId}/relations/candidates",
    response_model=ProtocolRelationCandidatesResponse,
)
def resolveProtocolRelationCandidatesRoute(
    projectId: int,
    payload: ProtocolRelationCandidatesRequest,
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
    service: ProjectService = Depends(
        getProjectService
    ),
):
    return (
        service
        .resolveProtocolRelationCandidates(
            mapper=mapper,
            projectId=projectId,
            currentUser=currentUser,
            payload=payload,
        )
    )

# *****************************************
# Wizards routers
# *****************************************
@router.post("/{projectId}/wizards/run", response_model=Any)
def runProtocolWizardRoute(
    projectId: int,
    payload: ProtocolWizardRunRequest,
    currentUser=Depends(getCurrentUser),
    mapper: PostgresqlFlatMapper = Depends(getMapper),
):
    """Run the wizard the desktop form opens for a param, with its dialogs on the web.

    Replies one of: ``done`` (paramUpdates, messages, items), ``dialog`` (a
    dialog to show; send its answer appended to ``answers``), ``preview``
    (images for ``preview``), ``cancelled``, ``invalid``, ``unsupported`` or
    ``failed``.
    """
    return runProtocolWizard(mapper=mapper, currentUser=currentUser, projectId=projectId,
                             payload=payload)
