from __future__ import annotations

import importlib
import os
import shutil
import subprocess
import sys
import types
import warnings
from pathlib import Path
from typing import Iterator, Any
from datetime import datetime, timezone
from fastapi import HTTPException

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient
from starlette.responses import PlainTextResponse, Response

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))


def _makeRouterModule(moduleName: str) -> types.ModuleType:
    # makeRouterModule
    module = types.ModuleType(moduleName)
    router = APIRouter()
    module.router = router
    # The projects module also has the routes reached without a signed-in user
    module.publicRouter = APIRouter()
    # ...and the dependency other routers take from it (the remote viewers')
    module.getProjectService = lambda: None
    return module


def _installStubModules() -> dict[str, types.ModuleType | None]:
    # installStubModules
    moduleNames = [
        "app.backend.bootstrap",
        "app.backend.api.services.environment",
        "app.backend.utils.error_handlers",
        "app.backend.api.routers.project_router",
        "app.backend.api.routers.protocol_router",
        "app.backend.api.routers.plugin_router",
        "app.backend.api.routers.auth_router",
        "app.backend.api.routers.user_router",
        "app.backend.api.routers.settings_router",
    ]

    previousModules: dict[str, types.ModuleType | None] = {
        name: sys.modules.get(name) for name in moduleNames
    }

    bootstrapModule = types.ModuleType("app.backend.bootstrap")
    bootstrapModule.bootstrapEnv = lambda: None
    sys.modules["app.backend.bootstrap"] = bootstrapModule

    environmentModule = types.ModuleType("app.backend.api.services.environment")
    environmentModule.prepareEnvironment = lambda: None
    environmentModule.removeCustomEnvironmentVariables = lambda *args, **kwargs: None
    sys.modules["app.backend.api.services.environment"] = environmentModule

    errorHandlersModule = types.ModuleType("app.backend.utils.error_handlers")
    errorHandlersModule.registerAllErrorHandlers = lambda app: None
    sys.modules["app.backend.utils.error_handlers"] = errorHandlersModule

    sys.modules["app.backend.api.routers.project_router"] = _makeRouterModule(
        "app.backend.api.routers.project_router"
    )
    sys.modules["app.backend.api.routers.protocol_router"] = _makeRouterModule(
        "app.backend.api.routers.protocol_router"
    )
    sys.modules["app.backend.api.routers.plugin_router"] = _makeRouterModule(
        "app.backend.api.routers.plugin_router"
    )
    sys.modules["app.backend.api.routers.auth_router"] = _makeRouterModule(
        "app.backend.api.routers.auth_router"
    )
    sys.modules["app.backend.api.routers.user_router"] = _makeRouterModule(
        "app.backend.api.routers.user_router"
    )
    sys.modules["app.backend.api.routers.settings_router"] = _makeRouterModule(
        "app.backend.api.routers.settings_router"
    )

    return previousModules


def _restoreStubModules(previousModules: dict[str, types.ModuleType | None]) -> None:
    # restoreStubModules
    for moduleName, previousModule in previousModules.items():
        if previousModule is None:
            sys.modules.pop(moduleName, None)
        else:
            sys.modules[moduleName] = previousModule


def _importMainModule():
    # importMainModule
    sys.modules.pop("app.backend.main", None)
    return importlib.import_module("app.backend.main")


ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))


@pytest.fixture(scope="session")
def postgresqlIntegrationEnv():
    explicitTestEnvironment = bool(
        (os.getenv("SCIPIONAPI_TEST_DATABASE_NAME") or "").strip()
    )

    if explicitTestEnvironment:
        databaseUrl = (
            os.getenv("SCIPIONAPI_TEST_DATABASE_URL")
            or ""
        ).strip()
        databaseName = (
            os.getenv("SCIPIONAPI_TEST_DATABASE_NAME")
            or ""
        ).strip()
        databaseUser = (
            os.getenv("SCIPIONAPI_TEST_DATABASE_USER")
            or ""
        ).strip()
        databasePass = (
            os.getenv("SCIPIONAPI_TEST_DATABASE_PASS")
            or ""
        ).strip()
        postgresHost = (
            os.getenv("SCIPIONAPI_TEST_POSTGRES_HOST")
            or ""
        ).strip()
        postgresPort = (
            os.getenv("SCIPIONAPI_TEST_POSTGRES_PORT")
            or ""
        ).strip()

    else:
        databaseUrl = (
            os.getenv("DATABASE_URL")
            or ""
        ).strip()
        databaseName = (
            os.getenv("DATABASE_NAME")
            or ""
        ).strip()
        databaseUser = (
            os.getenv("DATABASE_USER")
            or ""
        ).strip()
        databasePass = (
            os.getenv("DATABASE_PASS")
            or ""
        ).strip()
        postgresHost = (
            os.getenv("POSTGRES_HOST")
            or ""
        ).strip()
        postgresPort = (
            os.getenv("POSTGRES_PORT")
            or ""
        ).strip()

    if not databaseName or "test" not in databaseName.lower():
        pytest.skip(
            "PostgreSQL integration tests require a dedicated test database. "
            "Set SCIPIONAPI_TEST_DATABASE_* variables or use DATABASE_NAME "
            "containing 'test'."
        )

    requiredValues = {
        "databaseUrl": databaseUrl,
        "databaseName": databaseName,
        "databaseUser": databaseUser,
        "databasePass": databasePass,
        "postgresHost": postgresHost,
        "postgresPort": postgresPort,
    }

    missingValues = [
        key
        for key, value in requiredValues.items()
        if not value
    ]

    if missingValues:
        pytest.skip(
            "PostgreSQL integration environment is incomplete: %s"
            % ", ".join(missingValues)
        )

    try:
        postgresPortValue = int(
            postgresPort
        )

    except ValueError as error:
        raise RuntimeError(
            "Invalid PostgreSQL integration test port: %s"
            % postgresPort
        ) from error

    return {
        "rootDir": ROOT_DIR,
        "databaseUrl": databaseUrl,
        "databaseName": databaseName,
        "databaseUser": databaseUser,
        "databasePass": databasePass,
        "postgresHost": postgresHost,
        "postgresPort": postgresPortValue,
    }


def _buildPostgresqlIntegrationProcessEnv(
        postgresqlIntegrationEnv,
):
    processEnv = os.environ.copy()

    processEnv.update({
        "DATABASE_URL": postgresqlIntegrationEnv["databaseUrl"],
        "DATABASE_NAME": postgresqlIntegrationEnv["databaseName"],
        "DATABASE_USER": postgresqlIntegrationEnv["databaseUser"],
        "DATABASE_PASS": postgresqlIntegrationEnv["databasePass"],
        "POSTGRES_HOST": postgresqlIntegrationEnv["postgresHost"],
        "POSTGRES_PORT": str(postgresqlIntegrationEnv["postgresPort"]),
    })

    return processEnv


@pytest.fixture(scope="session")
def postgresqlMigratedEnv(
        postgresqlIntegrationEnv,
):
    alembicExecutable = shutil.which("alembic")

    assert alembicExecutable is not None, (
        "Alembic executable was not found in the current test environment."
    )

    migrationResult = subprocess.run(
        [
            alembicExecutable,
            "upgrade",
            "head",
        ],
        cwd=postgresqlIntegrationEnv["rootDir"],
        env=_buildPostgresqlIntegrationProcessEnv(
            postgresqlIntegrationEnv
        ),
        capture_output=True,
        text=True,
    )

    assert migrationResult.returncode == 0, (
        "Alembic migration failed.\n"
        "stdout:\n%s\n"
        "stderr:\n%s"
        % (
            migrationResult.stdout,
            migrationResult.stderr,
        )
    )

    _removeStaleTestProjects(postgresqlIntegrationEnv)

    return postgresqlIntegrationEnv


def _removeStaleTestProjects(env):
    """Delete test projects left behind by killed runs (their teardown never ran).

    Only projects of @example.com test users older than an hour are removed,
    so a concurrent test session keeps its own.
    """
    from app.backend.mapper.postgresql import PostgresqlDb, PostgresqlFlatMapper

    try:
        db = PostgresqlDb(
            dbName=env["databaseName"],
            user=env["databaseUser"],
            password=env["databasePass"],
            host=env["postgresHost"],
            port=env["postgresPort"],
        )
    except Exception as error:
        warnings.warn("Could not clean stale test projects: %s" % error)
        return
    try:
        stale = db.fetchAll(
            """
            SELECT p.id, p."ownerId"
              FROM projects p
              JOIN users u ON u.id = p."ownerId"
             WHERE u.email LIKE '%%@example.com'
               AND p."createdAt" < NOW() - INTERVAL '1 hour'
            """
        ) or []
        flat = PostgresqlFlatMapper(db)
        for row in stale:
            flat.deleteProject(projectId=row["id"], ownerId=row["ownerId"])
    except Exception as error:
        warnings.warn("Could not clean stale test projects: %s" % error)
    finally:
        db.close()


@pytest.fixture
def postgresqlIntegrationDb(
        postgresqlMigratedEnv,
):
    from app.backend.mapper.postgresql import PostgresqlDb

    db = PostgresqlDb(
        dbName=postgresqlMigratedEnv["databaseName"],
        user=postgresqlMigratedEnv["databaseUser"],
        password=postgresqlMigratedEnv["databasePass"],
        host=postgresqlMigratedEnv["postgresHost"],
        port=postgresqlMigratedEnv["postgresPort"],
    )

    try:
        yield db

    finally:
        db.close()


@pytest.fixture
def backgroundDeletesOnTestDb(postgresqlMigratedEnv, monkeypatch):
    """The background steps of a deletion (a project's rows) open their own connection with the installation's
    settings: here they open it on the test database. Without it they reach no database in the CI, and the
    developer's own one on a machine with an installation."""
    from app.backend import database
    from app.backend.mapper.postgresql import PostgresqlDb, PostgresqlFlatMapper

    def testMapper():
        return PostgresqlFlatMapper(PostgresqlDb(
            dbName=postgresqlMigratedEnv["databaseName"],
            user=postgresqlMigratedEnv["databaseUser"],
            password=postgresqlMigratedEnv["databasePass"],
            host=postgresqlMigratedEnv["postgresHost"],
            port=postgresqlMigratedEnv["postgresPort"],
        ))

    monkeypatch.setattr(database, "getMapper", testMapper)


def makeProjectOut(projectId: int = 1, name: str = "Demo Project", **overrides):
    # makeProjectOut
    payload = {
        "id": projectId,
        "name": name,
        "description": "Demo description",
        "status": "active",
        "createdAt": datetime.now(timezone.utc),
        "updatedAt": datetime.now(timezone.utc),
        "protocolsCount": 0,
        "diskUsage": "0.0 GB",
        "isOwner": True,
        "isShared": False,
        "permission": "full",
        "projectOwnerId": 1,
    }
    payload.update(overrides)
    return payload


class FakeProjectService:
    # fakeProjectService
    def __init__(self):
        self.listProjectWorkflowsResult = [{"id": "wf-1", "name": "Workflow 1"}]
        self.listProjectWorkflowsError = None

        self.projectByIdResult = makeProjectOut()
        self.lastGetProjectByIdCall = None

        self.postgresqlRuntimeMutationResult = makeProjectOut()
        self.lastLoadPostgresqlRuntimeProjectForMutationCall = None

        self.projectDbRowResult = makeProjectOut()
        self.lastGetProjectDbRowCall = None
        self.lastGetProtocolsCall = None

        self.protocolsResult = [{"id": 11, "name": "Prot A"}]

        self.logChannelsResult = [{"id": "stdout", "label": "Output"}]
        self.pollLogsResult = {
            "channels": {
                "stdout": {"content": "hello", "offset": 5, "truncated": False},
            }
        }
        self.lastPollLogsCall = None
        self.lastListProtocolLogChannelsCall = None

        self.resolveViewerResult = {"handled": False}
        self.resolveViewerError = None
        self.lastResolveViewerCall = None

        self.runMetadataTableActionResult = {"success": True, "message": "Subset created"}
        self.lastRunMetadataTableActionCall = None

        self.exportMetadataTableResponse = PlainTextResponse(
            "id,name\n1,row1\n",
            media_type="text/csv",
        )
        self.lastExportMetadataTableCall = None

        self.metadataTablesResult = [
            {
                "name": "objects",
                "alias": "Particles",
                "rowCount": 1,
                "hasColumnId": True,
            }
        ]

        self.lastListOutputMetadataTablesCall = None

        self.metadataTableSchemaResult = {
            "name": "objects",
            "alias": "Particles",
            "hasColumnId": True,
            "actions": ["Particle"],
            "columns": [],
        }
        self.lastGetMetadataTableSchemaCall = None

        self.metadataTablePageResult = {
            "pageNumber": 1,
            "pageSize": 20,
            "totalRows": 1,
            "rows": [
                {
                    "id": 1,
                    "values": ["row-1"],
                }
            ],
        }
        self.metadataTableWindowResult = {
            "offset": 10,
            "limit": 25,
            "totalRows": 1,
            "rows": [{"id": 1, "values": ["row-1"]}],
        }
        self.lastGetMetadataTableWindowCall = None
        self.lastGetMetadataTablePageCall = None

        self.renderMetadataImageCellResponse = PlainTextResponse(
            "image-bytes",
            media_type="image/png",
        )
        self.lastRenderMetadataImageCellCall = None

        self.renderMetadataImageCellsBatchResult = {
            "tableName": "particles",
            "fmt": "png",
            "items": [],
            "errors": [],
        }
        self.lastRenderMetadataImageCellsBatchCall = None

        self.listProjectsResult = [makeProjectOut()]
        self.lastListProjectsCall = None

        self.inspectWorkflowFileResult = {
            "path": "workflow.json",
            "fileName": "workflow.json",
            "scipionWebWrapped": True,
            "protocolsCount": 2,
            "requiredPluginNames": ["xmipp3"],
            "missingPluginNames": [],
            "canLoad": True,
            "disabledReason": "",
            "workflow": [
                {
                    "object.id": "1",
                    "object.className": "ProtImportMovies",
                },
                {
                    "object.id": "2",
                    "object.className": "ProtMotionCorr",
                    "inputMovies": "1.outputMovies",
                },
            ],
        }
        self.inspectWorkflowFileError = None
        self.lastInspectWorkflowFileCall = None

        self.importWorkflowProtocolsResult = {
            "status": 0,
            "errors": [],
            "created": [
                {
                    "sourceId": "1",
                    "newId": "101",
                },
                {
                    "sourceId": "2",
                    "newId": "102",
                },
            ],
            "protocolsCount": 2,
            "dependenciesCount": 1,
        }
        self.importWorkflowProtocolsError = None
        self.lastImportWorkflowProtocolsCall = None

        self.createProjectResult = makeProjectOut(projectId=2, name="Created Project")
        self.lastCreateProjectCall = None

        self.updateProjectResult = makeProjectOut(projectId=1, name="Updated Project",
                                                  description="Updated description")
        self.lastUpdateProjectCall = None

        self.deleteProjectResult = {"success": True}
        self.lastDeleteProjectCall = None

        self.shareProjectResult = {"success": True, "sharedUserIds": [2, 3]}
        self.lastShareProjectCall = None

        self.lastRevokeProjectShareCall = None

        self.projectSharesResult = [
            {"userId": 2, "permission": "read"},
            {"userId": 3, "permission": "full"},
        ]
        self.lastListProjectSharesCall = None

        self.applyWorkflowResult = {"success": True, "workflowId": "wf-1"}
        self.applyWorkflowError = None
        self.lastApplyWorkflowCall = None

        self.protocolParamsResult = {
            "protocolId": "10",
            "protocolClassName": "ProtClass",
            "params": {"a": 1},
        }
        self.lastGetProtocolParamsCall = None

        self.newProtocolParamsResult = {
            "protocolClassName": "ProtClass",
            "params": {"x": 2},
        }
        self.lastGetNewProtocolParamsCall = None

        self.launchProtocolError = None
        self.lastLaunchProtocolCall = None

        self.executeProtocolWorkflowError = None
        self.executeProtocolWorkflowResult = {
            "status": 0,
            "errors": [],
            "workflowExecution": {
                "mode": "restart",
                "scope": "all",
            },
        }
        self.lastExecuteProtocolWorkflowCall = None

        self.saveProtocolError = None
        self.saveProtocolResult = ({"protocolId": "10"}, [])
        self.lastSaveProtocolCall = None

        self.nextProtocolSuggestionsResult = [{"id": "next-1", "name": "Next protocol"}]
        self.nextProtocolSuggestionsError = None
        self.lastGetNextProtocolSuggestionsCall = None

        self.renameProtocolError = None
        self.lastRenameProtocolCall = None

        self.duplicateProtocolError = None
        self.duplicateProtocolResult = {
            "status": 0,
            "errors": [],
            "duplicated": [],
        }
        self.lastDuplicateProtocolCall = None

        self.deleteProtocolError = None
        self.lastDeleteProtocolCall = None

        self.restartProtocolAllError = None
        self.restartProtocolAllResult = {
            "status": 0,
            "errors": [],
            "protocolsCount": 1,
            "dependenciesCount": 0,
        }
        self.lastRestartProtocolAllCall = None

        self.continueProtocolAllError = None
        self.continueProtocolAllResult = {
            "status": 0,
            "errors": [],
            "protocolsCount": 1,
            "dependenciesCount": 0,
        }
        self.lastContinueProtocolAllCall = None

        self.resetProtocolFromError = None
        self.resetProtocolFromResult = {
            "status": 0,
            "errors": [],
            "protocolsCount": 1,
            "dependenciesCount": 0,
        }
        self.lastResetProtocolFromCall = None

        self.stopProtocolError = None
        self.stopProtocolResult = {
            "status": 0,
            "errors": [],
            "protocolsCount": 1,
            "dependenciesCount": 0,
        }
        self.lastStopProtocolCall = None
        self.volumeItemsResult = [
            {
                "id": "vol-1",
                "label": "Volume 1",
                "fileName": "/tmp/volume.mrc",
            }
        ]
        self.lastListOutputVolumesCall = None

        self.volumeInfoResult = {
            "id": "vol-1",
            "label": "Volume 1",
            "dimensions": [64, 64, 64],
        }
        self.lastGetVolumeInfoCall = None

        self.volumeHistogramResult = {
            "binEdges": [0.0, 1.0],
            "counts": [10],
        }
        self.lastGetVolumeHistogramCall = None

        self.tiltSeriesResult = [
            {
                "tiltSeriesId": "TS_001",
                "label": "TS_001",
                "nViews": 3,
            }
        ]
        self.lastListOutputTiltSeriesCall = None

        self.tiltSeriesFramesResult = {
            "tiltSeriesId": "TS_001",
            "label": "TS_001",
            "frames": [
                {"index": 0, "tiltAngle": -1.0},
                {"index": 1, "tiltAngle": 0.0},
            ],
        }
        self.lastGetTiltSeriesFramesCall = None

        self.newTiltSeriesSetResult = {
            "status": 0,
            "outputName": "TiltSeries_2",
            "createdTiltSeries": 1,
            "hasOddEven": False,
            "restack": False,
            "postgresqlSync": {"stored": True},
            "postgresqlError": None,
        }
        self.lastCreateNewSetOfTiltSeriesCall = None

        self.ctftomoSeriesResult = [
            {
                "tiltSeriesId": "TS_001",
                "label": "TS_001",
                "nViews": 3,
            }
        ]
        self.lastListOutputCtftomoSeriesCall = None

        self.ctftomoSeriesViewsResult = {
            "tiltSeriesId": "TS_001",
            "label": "TS_001",
            "frames": [
                {"index": 0, "defocusU": 10000.0},
                {"index": 1, "defocusU": 11000.0},
            ],
        }
        self.lastGetCtftomoSeriesViewsCall = None
        self.newCtftomoSeriesSetResult = {
            "status": 0,
            "outputName": "CTFTomoSeries2",
            "createdSeries": 1,
            "restack": False,
            "postgresqlSync": {"stored": True},
            "postgresqlError": None,
        }
        self.lastCreateNewSetOfCtftomoSeriesCall = None

        self.coords3dTomogramsResult = [
            {
                "id": "tomo-1",
                "name": "Tomogram 1",
                "label": "tomo-1",
                "dims": [64, 64, 64],
                "voxelSize": [1.0, 1.0, 1.0],
            }
        ]
        self.lastListCoordinates3dTomogramsCall = None

        self.coords3dPointsResult = [
            {
                "id": 1,
                "x": 10.0,
                "y": 20.0,
                "z": 30.0,
                "tomoId": "tomo-1",
            }
        ]
        self.lastGetCoordinates3dPointsCall = None

        self.integratedAnalyzeContextResult = {
            "root": {
                "projectId": 1,
                "protocolId": 2,
                "outputName": "out",
            },
            "links": {},
            "summaries": {},
            "relations": {"items": []},
        }
        self.lastGetIntegratedAnalyzeContextCall = None

        self.projectTagsResult = [
            {
                "id": "tag-1",
                "title": "Good",
                "description": "Good protocols",
                "color": "#00ff00",
            }
        ]
        self.lastListProjectTagsCall = None

        self.createProjectTagResult = {
            "id": "tag-2",
            "title": "New tag",
            "description": None,
            "color": "#ff0000",
        }
        self.lastCreateProjectTagCall = None

        self.updateProjectTagResult = {
            "id": "tag-1",
            "title": "Updated tag",
            "description": "Updated",
            "color": "#0000ff",
        }
        self.lastUpdateProjectTagCall = None

        self.deleteProjectTagResult = True
        self.lastDeleteProjectTagCall = None

        self.protocolTagsResult = {
            "protocolId": "2",
            "protocolDbId": 22,
            "tagIds": ["tag-1"],
        }
        self.lastListProtocolTagsCall = None

        self.setProtocolTagsResult = {
            "protocolId": "2",
            "protocolDbId": 22,
            "tagIds": ["tag-1", "tag-2"],
        }
        self.lastSetProtocolTagsCall = None

        self.contextMenuVisibilityResult = {
            "open": True,
            "delete": True,
            "manageTags": True,
        }
        self.lastGetContextMenuVisibilityPolicyCall = None

        self.fscRowsResult = {
            "threshold": 0.143,
            "rows": [
                {
                    "label": "FSC 1",
                    "resolution": 3.2,
                    "x": [0.01, 0.02],
                    "y": [0.95, 0.87],
                }
            ],
        }
        self.lastGetFscRowsCall = None

        self.projectEffectiveSettingsResult = {
            "projectId": 1,
            "settings": {
                "user": {"protocolView": "tree"},
                "instance": {"executionMode": "local"},
                "host": {"queueSystem": "slurm"},
            },
        }
        self.lastGetProjectEffectiveSettingsCall = None

        self.coords3dSliceResponse = Response(
            content=b"slice-bytes",
            media_type="image/png",
        )
        self.lastRenderCoords3dTomogramSliceCall = None

        self.resolveAnalyzeViewerDecisionResult = {
            "handled": False,
        }
        self.resolveViewerError = None

        self.lastResolveViewerCall = None
        self.lastResolveAnalyzeViewerDecisionCall = None

        self.volumeSliceResponse = Response(
            content=b"volume-slice-bytes",
            media_type="image/png",
        )
        self.lastRenderVolumeSliceCall = None

        self.volumeSlicesBatchResult = {
            "volumeId": "1",
            "fmt": "webp",
            "items": [],
            "errors": [],
        }
        self.lastRenderVolumeSlicesBatchCall = None

        self.volumeData3dResult = {
            "dims": [2, 2, 2],
            "values": [0.0, 1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0],
        }
        self.lastGetVolumeData3dCall = None

        self.volumeSurfaceMeshResult = {
            "vertices": [[0.0, 0.0, 0.0]],
            "faces": [[0, 0, 0]],
            "level": 0.5,
            "volumeId": "vol-1",
        }
        self.lastGetVolumeSurfaceMeshCall = None

        self.tiltSeriesImageResponse = Response(
            content=b"tilt-image-bytes",
            media_type="image/png",
        )
        self.lastRenderTiltSeriesImageCall = None

        self.tiltSeriesBatchResult = {
            "tiltSeriesId": "TS_001",
            "size": 256,
            "fmt": "webp",
            "applyTransform": True,
            "items": [
                {
                    "index": 0,
                    "contentType": "image/png",
                    "dataUrl": "data:image/png;base64,AAAA",
                    "cache": "MISS",
                }
            ],
            "errors": [],
        }
        self.lastRenderTiltSeriesImagesBatchCall = None

        self.ctftomoPsdResponse = Response(
            content=b"ctftomo-psd-bytes",
            media_type="image/png",
        )
        self.lastRenderCtfTomoPsdImageCall = None
        self.renderCtfTomoPsdImageError = None

    def listProjectWorkflows(self):
        if self.listProjectWorkflowsError is not None:
            raise self.listProjectWorkflowsError
        return self.listProjectWorkflowsResult

    def inspectWorkflowFile(
            self,
            workflowPath,
            includeWorkflow=False,
    ):
        self.lastInspectWorkflowFileCall = {
            "workflowPath": workflowPath,
            "includeWorkflow": includeWorkflow,
        }

        if self.inspectWorkflowFileError is not None:
            raise self.inspectWorkflowFileError

        result = dict(self.inspectWorkflowFileResult)

        if not includeWorkflow:
            result.pop("workflow", None)

        return result

    def importWorkflowProtocolsService(
            self,
            mapper,
            projectId,
            currentUser,
            payload,
    ):
        self.lastImportWorkflowProtocolsCall = {
            "mapper": mapper,
            "projectId": projectId,
            "currentUser": currentUser,
            "workflow": payload.workflow,
            "mode": payload.mode,
            "sourceProjectId": payload.sourceProjectId,
            "sourceProjectName": payload.sourceProjectName,
        }

        if self.importWorkflowProtocolsError is not None:
            raise self.importWorkflowProtocolsError

        return dict(self.importWorkflowProtocolsResult)

    def getProjectById(
            self,
            mapper,
            projectId,
            currentUser,
    ):
        self.lastGetProjectByIdCall = {
            "mapper": mapper,
            "projectId": projectId,
            "currentUser": currentUser,
        }

        return self.projectByIdResult

    def loadPostgresqlRuntimeProjectForMutation(
            self,
            mapper,
            projectId,
            currentUser,
    ):
        self.lastLoadPostgresqlRuntimeProjectForMutationCall = {
            "mapper": mapper,
            "projectId": projectId,
            "currentUser": currentUser,
        }

        return self.postgresqlRuntimeMutationResult

    def getProjectDbRow(self, mapper, projectId, currentUser):
        self.lastGetProjectDbRowCall = {
            "mapper": mapper,
            "projectId": projectId,
            "currentUser": currentUser,
        }
        return self.projectDbRowResult

    def listProjectLogChannelsService(self, projectId, protocolId):
        return self.logChannelsResult

    def listProtocolLogChannelsService(
            self,
            projectId,
            protocolId,
            mapper=None,
            currentUser=None,
            protocolIdIsScipionId=False,
    ):
        self.lastListProtocolLogChannelsIdIsScipionId = (
            protocolIdIsScipionId
        )
        self.lastListProtocolLogChannelsCall = {
            "projectId": projectId,
            "protocolId": protocolId,
            "mapper": mapper,
            "currentUser": currentUser,
        }
        return self.logChannelsResult

    def pollProtocolLogsService(
            self,
            projectId,
            protocolId,
            offsets,
            maxBytes,
            maxLines,
            mapper=None,
            currentUser=None,
            protocolIdIsScipionId=False,
    ):
        self.lastPollLogsIdIsScipionId = protocolIdIsScipionId
        self.lastPollLogsCall = {
            "projectId": projectId,
            "protocolId": protocolId,
            "offsets": dict(offsets),
            "maxBytes": maxBytes,
            "maxLines": maxLines,
            "mapper": mapper,
            "currentUser": currentUser,
        }
        return self.pollLogsResult

    def listOutputMetadataTablesService(
            self,
            projectId,
            protocolId,
            outputName,
            mapper,
            protocolIdIsScipionId=False,
    ):
        self.lastListOutputMetadataTablesCall = {
            "projectId": projectId,
            "protocolId": protocolId,
            "outputName": outputName,
            "mapper": mapper,
        }
        return self.metadataTablesResult

    def getMetadataTableSchemaService(
            self,
            projectId,
            protocolId,
            outputName,
            tableName,
            mapper,
            protocolIdIsScipionId=False,
    ):
        self.lastGetMetadataTableSchemaCall = {
            "projectId": projectId,
            "protocolId": protocolId,
            "outputName": outputName,
            "tableName": tableName,
            "mapper": mapper,
        }
        return self.metadataTableSchemaResult

    def getMetadataTablePageService(
            self,
            projectId,
            protocolId,
            outputName,
            tableName,
            page,
            pageSize,
            sortBy,
            asc,
            selectionOnly,
            mapper,
            protocolIdIsScipionId=False,
    ):
        self.lastGetMetadataTablePageCall = {
            "projectId": projectId,
            "protocolId": protocolId,
            "outputName": outputName,
            "tableName": tableName,
            "page": page,
            "pageSize": pageSize,
            "sortBy": sortBy,
            "asc": asc,
            "selectionOnly": selectionOnly,
            "mapper": mapper,
        }
        return self.metadataTablePageResult

    def getMetadataTableWindowService(
            self,
            projectId,
            protocolId,
            outputName,
            tableName,
            offset,
            limit,
            selectionOnly,
            sortBy,
            asc,
            mapper,
            protocolIdIsScipionId=False,
    ):
        self.lastGetMetadataTableWindowCall = {
            "projectId": projectId,
            "protocolId": protocolId,
            "outputName": outputName,
            "tableName": tableName,
            "offset": offset,
            "limit": limit,
            "selectionOnly": selectionOnly,
            "sortBy": sortBy,
            "asc": asc,
            "mapper": mapper,
        }
        return self.metadataTableWindowResult

    def renderMetadataImageCellCachedService(
            self,
            projectId,
            protocolId,
            outputName,
            tableName,
            rowId,
            rowIndex,
            columnName,
            size,
            applyTransform,
            inline,
            fmt,
            sortBy,
            asc,
            mapper,
            ifNoneMatch=None,
            protocolIdIsScipionId=False,
    ):
        self.lastRenderMetadataImageCellCall = {
            "projectId": projectId,
            "protocolId": protocolId,
            "outputName": outputName,
            "tableName": tableName,
            "rowId": rowId,
            "rowIndex": rowIndex,
            "columnName": columnName,
            "size": size,
            "applyTransform": applyTransform,
            "inline": inline,
            "fmt": fmt,
            "sortBy": sortBy,
            "asc": asc,
            "mapper": mapper,
            "ifNoneMatch": ifNoneMatch,
        }
        return self.renderMetadataImageCellResponse

    def renderMetadataImageCellsBatchService(
            self,
            projectId,
            protocolId,
            outputName,
            tableName,
            items,
            size=256,
            applyTransform=False,
            inline=True,
            fmt="png",
            sortBy="id",
            asc=True,
            mapper=None,
            protocolIdIsScipionId=False,
    ):
        self.lastRenderMetadataImageCellsBatchCall = {
            "projectId": projectId,
            "protocolId": protocolId,
            "outputName": outputName,
            "tableName": tableName,
            "items": items,
            "size": size,
            "applyTransform": applyTransform,
            "inline": inline,
            "fmt": fmt,
            "sortBy": sortBy,
            "asc": asc,
            "mapper": mapper,
        }
        return self.renderMetadataImageCellsBatchResult

    def runMetadataTableActionService(
            self,
            projectId,
            protocolId,
            outputName,
            tableName,
            action,
            subsetName,
            ids,
            currentUser,
            mapper,
            protocolIdIsScipionId=False,
    ):
        self.lastRunMetadataTableActionCall = {
            "projectId": projectId,
            "protocolId": protocolId,
            "outputName": outputName,
            "tableName": tableName,
            "action": action,
            "subsetName": subsetName,
            "ids": ids,
            "currentUser": currentUser,
            "mapper": mapper,
        }
        return self.runMetadataTableActionResult

    def exportMetadataTableService(
            self,
            projectId,
            protocolId,
            outputName,
            tableName,
            fmt,
            selectionOnly,
            ids,
            mapper,
            protocolIdIsScipionId=False,
    ):
        self.lastExportMetadataTableCall = {
            "projectId": projectId,
            "protocolId": protocolId,
            "outputName": outputName,
            "tableName": tableName,
            "fmt": fmt,
            "selectionOnly": selectionOnly,
            "ids": ids,
            "mapper": mapper,
        }
        return self.exportMetadataTableResponse

    def listProjects(self, mapper, currentUser):
        self.lastListProjectsCall = {
            "mapper": mapper,
            "currentUser": currentUser,
        }
        return self.listProjectsResult

    def createProject(self, mapper, projectData, currentUser):
        self.lastCreateProjectCall = {
            "mapper": mapper,
            "projectData": projectData,
            "currentUser": currentUser,
        }
        return self.createProjectResult

    def updateProject(self, mapper, projectId, currentUser, projectData):
        self.lastUpdateProjectCall = {
            "mapper": mapper,
            "projectId": projectId,
            "currentUser": currentUser,
            "projectData": projectData,
        }
        return self.updateProjectResult

    def deleteProject(self, mapper, currentUser, projectId):
        self.lastDeleteProjectCall = {
            "mapper": mapper,
            "currentUser": currentUser,
            "projectId": projectId,
        }
        return self.deleteProjectResult

    def shareProjectWithUser(self, mapper, projectId, currentUser, targetUserIds, permission, targetGroupIds=None):
        self.lastShareProjectCall = {
            "mapper": mapper,
            "projectId": projectId,
            "currentUser": currentUser,
            "targetUserIds": targetUserIds,
            "targetGroupIds": targetGroupIds,
            "permission": permission,
        }
        return self.shareProjectResult

    def revokeProjectShareForUser(self, mapper, projectId, currentUser, targetUserId):
        self.lastRevokeProjectShareCall = {
            "mapper": mapper,
            "projectId": projectId,
            "currentUser": currentUser,
            "targetUserId": targetUserId,
        }

    def listProjectShares(self, mapper, projectId, currentUser):
        self.lastListProjectSharesCall = {
            "mapper": mapper,
            "projectId": projectId,
            "currentUser": currentUser,
        }
        return self.projectSharesResult

    def getProtocols(self, mapper, projectId, currentUser):
        self.lastGetProtocolsCall = {
            "mapper": mapper,
            "projectId": projectId,
            "currentUser": currentUser,
        }
        return self.protocolsResult

    def applyWorkflowToProject(
            self,
            mapper,
            projectId,
            workflowId,
            currentUser,
    ):
        self.lastApplyWorkflowCall = {
            "mapper": mapper,
            "projectId": projectId,
            "workflowId": workflowId,
            "currentUser": currentUser,
        }

        if self.applyWorkflowError is not None:
            raise self.applyWorkflowError

        return self.applyWorkflowResult

    def getProtocolParams(self, projectId, protocolId, mapper=None):
        self.lastGetProtocolParamsCall = {
            "projectId": projectId,
            "protocolId": protocolId,
            "mapper": mapper,
        }
        return self.protocolParamsResult

    def getNewProtocolParams(self, projectId, protClassName):
        self.lastGetNewProtocolParamsCall = {
            "projectId": projectId,
            "protClassName": protClassName,
        }
        return self.newProtocolParamsResult

    def launchProtocol(
            self,
            mapper,
            projectId,
            protocolId,
            protocolClassName,
            params,
            executeMode,
            currentUserId=None,
            protocolIdIsScipionId=False,
    ):
        self.lastLaunchProtocolIdIsScipionId = protocolIdIsScipionId
        self.lastLaunchProtocolCall = {
            "mapper": mapper,
            "projectId": projectId,
            "protocolId": protocolId,
            "protocolClassName": protocolClassName,
            "params": params,
            "executeMode": executeMode,
            "currentUserId": currentUserId,
        }

        if self.launchProtocolError is not None:
            raise self.launchProtocolError

    def executeProtocolWorkflow(
            self,
            mapper,
            projectId,
            protocolId,
            protocolClassName,
            params,
            mode,
            scope,
            currentUserId=None,
    ):
        self.lastExecuteProtocolWorkflowCall = {
            "mapper": mapper,
            "projectId": projectId,
            "protocolId": protocolId,
            "protocolClassName": protocolClassName,
            "params": params,
            "mode": mode,
            "scope": scope,
            "currentUserId": currentUserId,
        }

        if self.executeProtocolWorkflowError is not None:
            raise self.executeProtocolWorkflowError

        return self.executeProtocolWorkflowResult

    def saveProtocol(
            self,
            mapper,
            projectId,
            protocolId,
            protocolClassName,
            params,
            protocolIdIsScipionId=False,
    ):
        self.lastSaveProtocolIdIsScipionId = protocolIdIsScipionId
        self.lastSaveProtocolCall = {
            "mapper": mapper,
            "projectId": projectId,
            "protocolId": protocolId,
            "protocolClassName": protocolClassName,
            "params": params,
        }
        if self.saveProtocolError is not None:
            raise self.saveProtocolError
        return self.saveProtocolResult

    def getNextProtocolSuggestions(
            self,
            protocolId,
            mapper=None,
            projectId=None,
            protocolIdIsScipionId=False,
    ):
        self.lastGetNextProtocolSuggestionsIdIsScipionId = (
            protocolIdIsScipionId
        )
        self.lastGetNextProtocolSuggestionsCall = {
            "protocolId": protocolId,
            "mapper": mapper,
            "projectId": projectId,
        }
        if self.nextProtocolSuggestionsError is not None:
            raise self.nextProtocolSuggestionsError
        return self.nextProtocolSuggestionsResult

    def renameProtocol(
            self,
            mapper,
            projectId,
            protocolId,
            newName,
            newComment="",
            protocolIdIsScipionId=False,
    ):
        self.lastRenameProtocolIdIsScipionId = protocolIdIsScipionId
        self.lastRenameProtocolCall = {
            "mapper": mapper,
            "projectId": projectId,
            "protocolId": protocolId,
            "newName": newName,
            "newComment": newComment,
        }
        if self.renameProtocolError is not None:
            raise self.renameProtocolError

    def duplicateProtocol(
            self,
            mapper,
            projectId,
            items,
            protocolIdIsScipionId=False,
    ):
        self.lastDuplicateProtocolIdIsScipionId = protocolIdIsScipionId
        self.lastDuplicateProtocolCall = {
            "mapper": mapper,
            "projectId": projectId,
            "items": items,
        }
        if self.duplicateProtocolError is not None:
            raise self.duplicateProtocolError
        return self.duplicateProtocolResult

    def deleteProtocol(
            self,
            mapper,
            projectId,
            protocolIds,
            protocolIdIsScipionId=False,
            requestedBy=None,
    ):
        self.lastDeleteProtocolIdIsScipionId = protocolIdIsScipionId
        self.lastDeleteProtocolCall = {
            "mapper": mapper,
            "projectId": projectId,
            "protocolIds": protocolIds,
        }
        if self.deleteProtocolError is not None:
            raise self.deleteProtocolError

    def restartProtocolAll(
            self,
            mapper,
            projectId,
            protocolId,
            currentUserId=None,
            executionId=None,
    ):
        self.lastRestartProtocolAllCall = {
            "mapper": mapper,
            "projectId": projectId,
            "protocolId": protocolId,
            "currentUserId": currentUserId,
            "executionId": executionId,
        }

        if self.restartProtocolAllError is not None:
            raise self.restartProtocolAllError

        return self.restartProtocolAllResult

    def continueProtocolAll(
            self,
            mapper,
            projectId,
            protocolId,
            currentUserId=None,
            executionId=None,
    ):
        self.lastContinueProtocolAllCall = {
            "mapper": mapper,
            "projectId": projectId,
            "protocolId": protocolId,
            "currentUserId": currentUserId,
            "executionId": executionId,
        }

        if self.continueProtocolAllError is not None:
            raise self.continueProtocolAllError

        return self.continueProtocolAllResult

    def resetProtocolFrom(
            self,
            mapper,
            projectId,
            protocolId,
    ):
        self.lastResetProtocolFromCall = {
            "mapper": mapper,
            "projectId": projectId,
            "protocolId": protocolId,
        }

        if self.resetProtocolFromError is not None:
            raise self.resetProtocolFromError

        return self.resetProtocolFromResult

    def stopProtocol(
            self,
            mapper,
            projectId,
            protocolIds,
            protocolIdIsScipionId=False,
    ):
        self.lastStopProtocolIdIsScipionId = protocolIdIsScipionId
        self.lastStopProtocolCall = {
            "mapper": mapper,
            "projectId": projectId,
            "protocolIds": protocolIds,
        }

        if self.stopProtocolError is not None:
            raise self.stopProtocolError

        return self.stopProtocolResult

    def listOutputVolumesService(
            self,
            projectId,
            protocolId,
            outputName,
            mapper=None,
            protocolIdIsScipionId=False,
    ):
        self.lastListOutputVolumesCall = {
            "projectId": projectId,
            "protocolId": protocolId,
            "outputName": outputName,
            "mapper": mapper,
        }
        return self.volumeItemsResult

    def getVolumeInfoService(
            self,
            projectId,
            protocolId,
            outputName,
            volumeId,
            mapper=None,
            protocolIdIsScipionId=False,
    ):
        self.lastGetVolumeInfoCall = {
            "projectId": projectId,
            "protocolId": protocolId,
            "outputName": outputName,
            "volumeId": volumeId,
            "mapper": mapper,
        }
        return self.volumeInfoResult

    def getVolumeHistogramService(
            self,
            projectId,
            protocolId,
            outputName,
            volumeId,
            bins=128,
            mapper=None,
            protocolIdIsScipionId=False,
    ):
        self.lastGetVolumeHistogramCall = {
            "projectId": projectId,
            "protocolId": protocolId,
            "outputName": outputName,
            "volumeId": volumeId,
            "bins": bins,
            "mapper": mapper,
        }
        return self.volumeHistogramResult

    def listOutputTiltSeriesService(
            self,
            projectId,
            protocolId,
            outputName,
            mapper=None,
            protocolIdIsScipionId=False,
    ):
        self.lastListOutputTiltSeriesCall = {
            "projectId": projectId,
            "protocolId": protocolId,
            "outputName": outputName,
            "mapper": mapper,
        }
        return self.tiltSeriesResult

    def getTiltSeriesFramesService(
            self,
            projectId,
            protocolId,
            outputName,
            tiltSeriesId,
            mapper=None,
            protocolIdIsScipionId=False,
    ):
        self.lastGetTiltSeriesFramesCall = {
            "projectId": projectId,
            "protocolId": protocolId,
            "outputName": outputName,
            "tiltSeriesId": tiltSeriesId,
            "mapper": mapper,
        }
        return self.tiltSeriesFramesResult

    def createNewSetOfTiltSeriesService(
            self,
            projectId,
            protocolId,
            outputName,
            exclusions,
            restack,
            mapper=None,
            protocolIdIsScipionId=False,
    ):
        self.lastCreateNewSetOfTiltSeriesCall = {
            "projectId": projectId,
            "protocolId": protocolId,
            "outputName": outputName,
            "exclusions": exclusions,
            "restack": restack,
            "mapper": mapper,
        }
        return self.newTiltSeriesSetResult

    def listOutputCtftomoSeriesService(
            self,
            projectId,
            protocolId,
            outputName,
            mapper=None,
            protocolIdIsScipionId=False,
    ):
        self.lastListOutputCtftomoSeriesCall = {
            "projectId": projectId,
            "protocolId": protocolId,
            "outputName": outputName,
            "mapper": mapper,
        }
        return self.ctftomoSeriesResult

    def getCtftomoSeriesViewsService(
            self,
            projectId,
            protocolId,
            outputName,
            tiltSeriesId,
            mapper=None,
            protocolIdIsScipionId=False,
    ):
        self.lastGetCtftomoSeriesViewsCall = {
            "projectId": projectId,
            "protocolId": protocolId,
            "outputName": outputName,
            "tiltSeriesId": tiltSeriesId,
            "mapper": mapper,
        }
        return self.ctftomoSeriesViewsResult

    def createNewSetOfCtftomoSeriesService(
            self,
            projectId,
            protocolId,
            outputName,
            exclusions,
            restack,
            mapper=None,
            protocolIdIsScipionId=False,
    ):
        self.lastCreateNewSetOfCtftomoSeriesCall = {
            "projectId": projectId,
            "protocolId": protocolId,
            "outputName": outputName,
            "exclusions": exclusions,
            "restack": restack,
            "mapper": mapper,
        }
        return self.newCtftomoSeriesSetResult

    def listCoordinates3dTomogramsService(
            self,
            projectId,
            protocolId,
            outputName,
            mapper=None,
            protocolIdIsScipionId=False,
    ):
        self.lastListCoordinates3dTomogramsCall = {
            "projectId": projectId,
            "protocolId": protocolId,
            "outputName": outputName,
            "mapper": mapper,
        }
        return self.coords3dTomogramsResult

    def getCoordinates3dPointsService(
            self,
            projectId,
            protocolId,
            outputName,
            tomogramId,
            mapper=None,
            protocolIdIsScipionId=False,
    ):
        self.lastGetCoordinates3dPointsCall = {
            "projectId": projectId,
            "protocolId": protocolId,
            "outputName": outputName,
            "tomogramId": tomogramId,
            "mapper": mapper,
        }
        return self.coords3dPointsResult

    def getIntegratedAnalyzeContextService(
            self,
            projectId,
            protocolId,
            outputName,
            mapper=None,
            protocolIdIsScipionId=False,
    ):
        self.lastGetIntegratedAnalyzeContextCall = {
            "projectId": projectId,
            "protocolId": protocolId,
            "outputName": outputName,
            "mapper": mapper,
        }
        return self.integratedAnalyzeContextResult

    def listProjectTags(self, mapper, projectId, currentUser):
        self.lastListProjectTagsCall = {
            "mapper": mapper,
            "projectId": projectId,
            "currentUser": currentUser,
        }
        return self.projectTagsResult

    def createProjectTag(self, mapper, projectId, currentUser, payload):
        self.lastCreateProjectTagCall = {
            "mapper": mapper,
            "projectId": projectId,
            "currentUser": currentUser,
            "payload": payload,
        }
        return self.createProjectTagResult

    def updateProjectTag(self, mapper, projectId, tagId, currentUser, payload):
        self.lastUpdateProjectTagCall = {
            "mapper": mapper,
            "projectId": projectId,
            "tagId": tagId,
            "currentUser": currentUser,
            "payload": payload,
        }
        return self.updateProjectTagResult

    def deleteProjectTag(self, mapper, projectId, tagId, currentUser):
        self.lastDeleteProjectTagCall = {
            "mapper": mapper,
            "projectId": projectId,
            "tagId": tagId,
            "currentUser": currentUser,
        }
        return self.deleteProjectTagResult

    def listProtocolTags(self, mapper, projectId, protocolId, currentUser, protocolIdIsScipionId=False):
        self.lastListProtocolTagsCall = {
            "mapper": mapper,
            "projectId": projectId,
            "protocolId": protocolId,
            "currentUser": currentUser,
        }
        return self.protocolTagsResult

    def setProtocolTags(self, mapper, projectId, protocolId, tagIds, currentUser, protocolIdIsScipionId=False):
        self.lastSetProtocolTagsCall = {
            "mapper": mapper,
            "projectId": projectId,
            "protocolId": protocolId,
            "tagIds": tagIds,
            "currentUser": currentUser,
        }
        return self.setProtocolTagsResult

    def getContextMenuVisibilityPolicy(self):
        self.lastGetContextMenuVisibilityPolicyCall = {}
        return self.contextMenuVisibilityResult

    def getFscRowsService(
            self,
            projectId,
            protocolId,
            outputName,
            mapper=None,
            currentUser=None,
            protocolIdIsScipionId=False,
    ):
        self.lastGetFscRowsCall = {
            "projectId": projectId,
            "protocolId": protocolId,
            "outputName": outputName,
            "mapper": mapper,
            "currentUser": currentUser,
        }
        return self.fscRowsResult

    def getProjectEffectiveSettings(self, mapper, projectId, currentUser):
        self.lastGetProjectEffectiveSettingsCall = {
            "mapper": mapper,
            "projectId": projectId,
            "currentUser": currentUser,
        }
        return self.projectEffectiveSettingsResult

    def renderCoords3dTomogramSliceService(
            self,
            projectId,
            protocolId,
            outputName,
            tomogramId,
            sliceIndex,
            axis="z",
            colormap=None,
            normalize="minmax",
            scale=1.0,
            inline=True,
            fmt="webp",
            thumb=None,
            fast=True,
            quality=75,
            mapper=None,
            ifNoneMatch=None,
            protocolIdIsScipionId=False,
    ):
        self.lastRenderCoords3dTomogramSliceCall = {
            "projectId": projectId,
            "protocolId": protocolId,
            "outputName": outputName,
            "tomogramId": tomogramId,
            "sliceIndex": sliceIndex,
            "axis": axis,
            "colormap": colormap,
            "normalize": normalize,
            "scale": scale,
            "inline": inline,
            "fmt": fmt,
            "thumb": thumb,
            "fast": fast,
            "quality": quality,
            "mapper": mapper,
        }
        return self.coords3dSliceResponse

    def resolveAnalyzeViewerDecision(
            self,
            projectId,
            protocolId,
            ctx,
            mapper=None,
            protocolIdIsScipionId=False,
    ):
        call = {
            "projectId": projectId,
            "protocolId": protocolId,
            "ctx": ctx,
            "mapper": mapper,
        }

        self.lastResolveViewerCall = call
        self.lastResolveAnalyzeViewerDecisionCall = call

        if self.resolveViewerError is not None:
            raise self.resolveViewerError

        return self.resolveAnalyzeViewerDecisionResult

    def renderVolumeSliceService(
            self,
            projectId,
            protocolId,
            outputName,
            volumeId,
            sliceIndex,
            axis,
            colormap,
            normalize,
            scale,
            inline,
            fmt="webp",
            thumb=None,
            fast=True,
            quality=75,
            mapper=None,
            windowMin=None,
            windowMax=None,
            ifNoneMatch=None,
            protocolIdIsScipionId=False,
    ):
        self.lastRenderVolumeSliceCall = {
            "projectId": projectId,
            "protocolId": protocolId,
            "outputName": outputName,
            "volumeId": volumeId,
            "sliceIndex": sliceIndex,
            "axis": axis,
            "colormap": colormap,
            "normalize": normalize,
            "windowMin": windowMin,
            "windowMax": windowMax,
            "scale": scale,
            "inline": inline,
            "fmt": fmt,
            "thumb": thumb,
            "fast": fast,
            "quality": quality,
            "mapper": mapper,
        }
        return self.volumeSliceResponse

    def getVolumeData3dService(
            self,
            projectId,
            protocolId,
            outputName,
            volumeId,
            maxDim=160,
            method="binning",
            mapper=None,
            binary=False,
            ifNoneMatch=None,
            protocolIdIsScipionId=False,
    ):
        self.lastGetVolumeData3dCall = {
            "projectId": projectId,
            "protocolId": protocolId,
            "outputName": outputName,
            "volumeId": volumeId,
            "maxDim": maxDim,
            "method": method,
            "mapper": mapper,
            "binary": binary
        }
        return self.volumeData3dResult

    def getVolumeSurfaceMesh(
            self,
            projectId,
            protocolId,
            outputName,
            volumeId,
            level=None,
            maxDim=192,
            method="stride",
            maxTriangles=350000,
            currentUser=None,
            mapper=None,
            minComponentTriangles=0,
            smoothingIterations=0,
            ifNoneMatch=None,
            protocolIdIsScipionId=False,
            meshFormat="json",
            colorBy=None,
    ):
        self.lastGetVolumeSurfaceMeshCall = {
            "meshFormat": meshFormat,
            "colorBy": colorBy,
            "projectId": projectId,
            "protocolId": protocolId,
            "outputName": outputName,
            "volumeId": volumeId,
            "level": level,
            "maxDim": maxDim,
            "method": method,
            "maxTriangles": maxTriangles,
            "minComponentTriangles": minComponentTriangles,
            "smoothingIterations": smoothingIterations,
            "currentUser": currentUser,
            "mapper": mapper,
        }
        return self.volumeSurfaceMeshResult

    def renderVolumeSlicesBatchService(
            self,
            projectId,
            protocolId,
            outputName,
            volumeId,
            items,
            colormap=None,
            normalize="minmax",
            windowMin=None,
            windowMax=None,
            scale=1.0,
            fmt="webp",
            thumb=None,
            fast=True,
            quality=75,
            inline=True,
            mapper=None,
    ):
        self.lastRenderVolumeSlicesBatchCall = {
            "projectId": projectId,
            "protocolId": protocolId,
            "outputName": outputName,
            "volumeId": volumeId,
            "items": items,
            "colormap": colormap,
            "normalize": normalize,
            "windowMin": windowMin,
            "windowMax": windowMax,
            "scale": scale,
            "fmt": fmt,
            "thumb": thumb,
            "fast": fast,
            "quality": quality,
            "inline": inline,
            "mapper": mapper,
        }
        return self.volumeSlicesBatchResult

    def renderTiltSeriesImageService(
            self,
            projectId,
            protocolId,
            outputName,
            tiltSeriesId,
            index=0,
            size=1024,
            fmt="png",
            applyTransform=True,
            inline=True,
            requestHeaders=None,
            mapper=None,
            protocolIdIsScipionId=False,
    ):
        self.lastRenderTiltSeriesImageCall = {
            "projectId": projectId,
            "protocolId": protocolId,
            "outputName": outputName,
            "tiltSeriesId": tiltSeriesId,
            "index": index,
            "size": size,
            "fmt": fmt,
            "applyTransform": applyTransform,
            "inline": inline,
            "requestHeaders": requestHeaders,
            "mapper": mapper,
        }
        return self.tiltSeriesImageResponse

    def renderTiltSeriesImagesBatchService(
            self,
            projectId,
            protocolId,
            outputName,
            tiltSeriesId,
            indices,
            size=512,
            fmt="webp",
            applyTransform=True,
            inline=True,
            requestHeaders=None,
            mapper=None,
            protocolIdIsScipionId=False,
    ):
        self.lastRenderTiltSeriesImagesBatchCall = {
            "projectId": projectId,
            "protocolId": protocolId,
            "outputName": outputName,
            "tiltSeriesId": tiltSeriesId,
            "indices": indices,
            "size": size,
            "fmt": fmt,
            "applyTransform": applyTransform,
            "inline": inline,
            "requestHeaders": requestHeaders,
            "mapper": mapper,
        }
        return self.tiltSeriesBatchResult

    def renderTiltSeriesStackService(
            self,
            projectId,
            protocolId,
            outputName,
            tiltSeriesId,
            indices=None,
            maxDim=1024,
            mapper=None,
            protocolIdIsScipionId=False,
    ):
        from fastapi import Response

        self.lastRenderTiltSeriesStackCall = {
            "tiltSeriesId": tiltSeriesId,
            "indices": indices,
            "maxDim": maxDim,
            "protocolIdIsScipionId": protocolIdIsScipionId,
        }
        return Response(content=b"TSST", media_type="application/octet-stream")

    def renderCoords3dTomogramVolumeService(
            self,
            projectId,
            protocolId,
            outputName,
            tomogramId,
            maxVoxels=64_000_000,
            mapper=None,
            protocolIdIsScipionId=False,
    ):
        from fastapi import Response

        self.lastRenderCoords3dTomogramVolumeCall = {
            "tomogramId": tomogramId,
            "maxVoxels": maxVoxels,
            "protocolIdIsScipionId": protocolIdIsScipionId,
        }
        return Response(content=b"TVOL", media_type="application/octet-stream")

    def renderCtfTomoPsdImageService(
            self,
            projectId,
            protocolId,
            outputName,
            psdPath,
            size=1024,
            fmt="png",
            inline=True,
            index=0,
            quality=75,
            applyTransform=False,
            rot=None,
            shifts=None,
            mapper=None,
            protocolIdIsScipionId=False,
    ):
        self.lastRenderCtfTomoPsdImageCall = {
            "projectId": projectId,
            "protocolId": protocolId,
            "outputName": outputName,
            "psdPath": psdPath,
            "size": size,
            "fmt": fmt,
            "inline": inline,
            "index": index,
            "quality": quality,
            "applyTransform": applyTransform,
            "rot": rot,
            "shifts": shifts,
            "mapper": mapper,
        }

        if self.renderCtfTomoPsdImageError is not None:
            raise self.renderCtfTomoPsdImageError

        return self.ctftomoPsdResponse


@pytest.fixture
def authTestEnv(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    # authTestEnv
    scipionHome = tmp_path / "scipion_home"
    projectsPath = tmp_path / "projects"

    scipionHome.mkdir(parents=True, exist_ok=True)
    projectsPath.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("SCIPION_HOME", str(scipionHome))
    monkeypatch.setenv("PROJECTS_PATH", str(projectsPath))
    monkeypatch.setenv("DATABASE_URL", "sqlite+pysqlite:///:memory:")
    monkeypatch.setenv("DATABASE_NAME", "scipion_test")
    monkeypatch.setenv("DATABASE_USER", "scipion_test")
    monkeypatch.setenv("DATABASE_PASS", "scipion_test")
    monkeypatch.setenv("POSTGRES_HOST", "localhost")
    monkeypatch.setenv("POSTGRES_PORT", "5432")
    monkeypatch.setenv("SECRET_KEY", "test-secret-key")

    return scipionHome

@pytest.fixture
def projectRouterModule(authTestEnv):
    # projectRouterModule
    return importlib.import_module("app.backend.api.routers.project_router")


class OwnedProjectMapper:
    """Every project is the signed-in user's own (manage access); routes are what these tests check."""

    def getProject(self, projectId, userId):
        return {"id": int(projectId), "ownerId": int(userId), "isOwner": True, "access": "manage",
                "permission": "owner"}


@pytest.fixture
def fakeProjectMapper():
    # fakeProjectMapper
    return OwnedProjectMapper()


@pytest.fixture
def fakeProjectService():
    # fakeProjectServiceFixture
    return FakeProjectService()


@pytest.fixture
def projectClient(
    projectRouterModule,
    fakeProjectMapper,
    fakeProjectService,
) -> Iterator[TestClient]:
    # projectClient
    app = FastAPI()
    app.include_router(projectRouterModule.router)

    app.dependency_overrides[projectRouterModule.getMapper] = lambda: fakeProjectMapper
    app.dependency_overrides[projectRouterModule.getCurrentUser] = lambda: {
        "id": 1,
        "email": "user@example.com",
        "role": "user",
    }
    app.dependency_overrides[projectRouterModule.getProjectService] = lambda: fakeProjectService
    # These tests check what each route asks its service; the access to projects has its own tests
    for dependency in projectRouterModule.router.dependencies:
        app.dependency_overrides[dependency.dependency] = lambda: None

    with TestClient(app) as client:
        yield client

    app.dependency_overrides.clear()

class FakeMapper:
    # fakeMapper
    def __init__(self):
        self.usersByEmail: dict[str, dict[str, Any]] = {}
        self.usersById: dict[int, dict[str, Any]] = {}
        self.usersByVerificationCode: dict[str, dict[str, Any]] = {}
        self.insertedUsers: list[dict[str, Any]] = []
        self.updatedVerificationCodes: list[tuple[int, str]] = []
        self.updatedUserFields: list[tuple[int, dict[str, Any]]] = []
        self.updatedUserPasswords: list[tuple[int, str]] = []
        self.verifiedUserIds: list[int] = []
        self.nextUserId = 1

    def getUserByEmail(self, email: str):
        return self.usersByEmail.get(email)

    def insertUser(
        self,
        *,
        email: str,
        hashedPassword: str,
        firstName: str,
        lastName: str,
        institution: str,
        role: str,
        isActive: bool,
        isVerified: bool,
        verificationCode: str,
    ):
        userId = self.nextUserId
        self.nextUserId += 1

        user = {
            "id": userId,
            "email": email,
            "hashedPassword": hashedPassword,
            "firstName": firstName,
            "lastName": lastName,
            "institution": institution,
            "role": role,
            "isActive": isActive,
            "isVerified": isVerified,
            "verificationCode": verificationCode,
        }

        self.usersByEmail[email] = user
        self.usersById[userId] = user
        self.usersByVerificationCode[verificationCode] = user
        self.insertedUsers.append(user)
        return userId

    def getUserByVerificationCode(self, verificationCode: str):
        return self.usersByVerificationCode.get(verificationCode)

    def verifyUser(self, userId: int):
        user = self.usersById.get(userId)
        if user is not None:
            user["isVerified"] = True
            self.verifiedUserIds.append(userId)

    def updateUserVerificationCode(self, userId: int, newCode: str):
        user = self.usersById[userId]
        oldCode = user.get("verificationCode")
        if oldCode:
            self.usersByVerificationCode.pop(oldCode, None)
        user["verificationCode"] = newCode
        self.usersByVerificationCode[newCode] = user
        self.updatedVerificationCodes.append((userId, newCode))

    def getUserById(self, userId: int):
        return self.usersById.get(userId)

    def updateUserFields(self, userId: int, fields: dict[str, Any]):
        user = self.usersById[userId]
        user.update(fields)
        self.updatedUserFields.append((userId, fields))

    def updateUserPassword(self, userId: int, hashedPassword: str):
        user = self.usersById[userId]
        user["hashedPassword"] = hashedPassword
        self.updatedUserPasswords.append((userId, hashedPassword))

@pytest.fixture
def mainModule(monkeypatch: pytest.MonkeyPatch, authTestEnv: Path):
    # mainModule
    scipionHome = authTestEnv
    webDistPath = scipionHome / "web" / "dist"
    webDistPath.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("SCIPION_HOME", str(scipionHome))
    monkeypatch.setenv("SERVE_WEB", "0")
    monkeypatch.setenv("API_MOUNT_PATH", "/api")
    monkeypatch.setenv("WEB_DIST_PATH", str(webDistPath))

    previousModules = _installStubModules()

    try:
        module = _importMainModule()
        yield module
    finally:
        sys.modules.pop("app.backend.main", None)
        _restoreStubModules(previousModules)


@pytest.fixture
def client(mainModule) -> Iterator[TestClient]:
    # client
    with TestClient(mainModule.app) as testClient:
        yield testClient


@pytest.fixture
def loadMainModule(monkeypatch: pytest.MonkeyPatch, authTestEnv: Path):
    # loadMainModuleWithCustomEnv
    def _load(
        *,
        serveWeb: str = "0",
        apiMountPath: str = "/api",
        createIndexHtml: bool = False,
    ):
        scipionHome = authTestEnv
        webDistPath = scipionHome / "web" / "dist"
        webDistPath.mkdir(parents=True, exist_ok=True)

        if createIndexHtml:
            (webDistPath / "index.html").write_text(
                "<!doctype html><html><body>web ok</body></html>",
                encoding="utf-8",
            )

        monkeypatch.setenv("SCIPION_HOME", str(scipionHome))
        monkeypatch.setenv("SERVE_WEB", serveWeb)
        monkeypatch.setenv("API_MOUNT_PATH", apiMountPath)
        monkeypatch.setenv("WEB_DIST_PATH", str(webDistPath))

        previousModules = _installStubModules()
        try:
            sys.modules.pop("app.backend.main", None)
            module = importlib.import_module("app.backend.main")
            return module
        finally:
            sys.modules.pop("app.backend.main", None)
            _restoreStubModules(previousModules)

    return _load


@pytest.fixture
def fakeMapper():
    # fakeMapperFixture
    return FakeMapper()


@pytest.fixture
def authClient(authTestEnv, fakeMapper, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    # authClient
    import app.backend.api.routers.auth_router as authRouterModule

    monkeypatch.setattr(authRouterModule, "hashPassword", lambda password: f"hashed::{password}")
    monkeypatch.setattr(
        authRouterModule,
        "verifyPassword",
        lambda plainPassword, hashedPassword: hashedPassword == f"hashed::{plainPassword}",
    )
    monkeypatch.setattr(
        authRouterModule,
        "createAccessToken",
        lambda data: f"access::{data['sub']}",
    )
    monkeypatch.setattr(
        authRouterModule,
        "createRefreshToken",
        lambda data: f"refresh::{data['sub']}",
    )
    monkeypatch.setattr(
        authRouterModule,
        "verifyToken",
        lambda token, expected_type="refresh": {"sub": "user@example.com"} if token == "valid-refresh" else {},
    )

    # A new account gets the default roles (their rules are tested against the database)
    class DefaultRoles:
        def __init__(self, db):
            pass

        def giveDefaultRoles(self, userId):
            fakeMapper.defaultRolesGiven.append(userId)

    fakeMapper.defaultRolesGiven = []
    fakeMapper.db = None
    monkeypatch.setattr(authRouterModule, "AccessService", DefaultRoles)

    app = FastAPI()
    app.include_router(authRouterModule.router)

    app.dependency_overrides[authRouterModule.getMapper] = lambda: fakeMapper
    app.dependency_overrides[authRouterModule.getCurrentUser] = lambda: {
        "id": 1,
        "email": "user@example.com",
        "role": "user",
    }

    with TestClient(app) as client:
        yield client

    app.dependency_overrides.clear()


@pytest.fixture(autouse=True)
def noWarmViewerWorker(monkeypatch):
    # Viewer workers run as one-shot processes in tests unless a test enables
    # the warm worker itself (test_protocol_viewer_warm_pool).
    monkeypatch.setenv("SCIPION_PROTOCOL_VIEWER_WARM_WORKER", "0")


@pytest.fixture(autouse=True)
def defaultItemStorage(monkeypatch):
    # The .env of the installation may store Set items once; tests start from the default (items and their root
    # copies) and the tests of single storage turn it on themselves.
    monkeypatch.delenv("SCIPIONAPI_SINGLE_ITEM_STORAGE", raising=False)


@pytest.fixture(autouse=True)
def noBackgroundDiskMeasurer(monkeypatch):
    # An app started by a test would start the real disk measurer on the test database, which then measures the
    # projects other tests make (with the wrong projects folder) while they measure them themselves. The tests of
    # the measurer call it directly.
    from app.backend.api.services import facility_session_watcher, notification_sender, project_storage

    monkeypatch.setattr(project_storage, "startDiskUsageMeasurer", lambda *args, **kwargs: None)
    # The same for the facility's session watcher and the mail sender: they change the sessions and notices
    # other tests are checking
    monkeypatch.setattr(facility_session_watcher, "startSessionWatcher", lambda *args, **kwargs: None)
    monkeypatch.setattr(notification_sender, "startNotificationSender", lambda *args, **kwargs: None)
