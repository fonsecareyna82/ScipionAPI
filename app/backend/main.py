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
import os
from contextlib import asynccontextmanager
from pathlib import Path

from app.backend.bootstrap import bootstrapEnv
from app.backend.api.services.environment import prepareEnvironment

# bootstrapEnvFirst
bootstrapEnv()

# prepareScipionEnvironmentBeforeImportingRouters
prepareEnvironment()

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.backend.api.routers.project_router import router as projects, publicRouter as publicProjects
# from app.backend.api.routers.protocol_router import router as protocols
from app.backend.api.routers.plugin_router import router as plugins
from app.backend.api.routers.auth_router import router as auth
from app.backend.api.routers.user_router import router as users
from app.backend.api.routers.settings_router import router as settingsRouter
from app.backend.api.routers.coords2d_router import router as coords2dRouter
from app.backend.api.routers.xmipp_picking_router import router as xmippPickingRouter
from app.backend.api.routers.system_router import router as systemRouter
from app.backend.api.routers.system_updates_router import router as systemUpdatesRouter
from app.backend.api.routers.workspace_router import router as workspaceRouter
from app.backend.api.routers.access_router import router as accessRouter
from app.backend.api.routers.project_upload_router import router as projectUploadRouter
from app.backend.api.routers.facility_router import router as facilityRouter
from app.backend.api.routers.notifications_router import router as notificationsRouter
from app.backend.api.routers.storage_router import router as storageRouter
from app.backend.api.routers.usage_router import router as usageRouter
from app.backend.api.routers.resources_router import router as resourcesRouter
from app.backend.api.routers.remote_display_router import router as remoteDisplayRouter
from app.backend.api.routers.help_chat_router import router as helpChatRouter
from app.backend.api.audit import ClientAddressMiddleware
from app.backend.utils.error_handlers import registerAllErrorHandlers
from starlette.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHttpException


class SpaStaticFiles(StaticFiles):
    # spaStaticFilesFallbackToIndex
    async def get_response(self, path: str, scope):
        # getResponseOrFallbackToIndexHtml
        try:
            response = await super().get_response(path, scope)
            if getattr(response, "status_code", None) == 404:
                return await super().get_response("index.html", scope)
            return response
        except StarletteHttpException as exc:
            if exc.status_code == 404:
                return await super().get_response("index.html", scope)
            raise


def _buildApiApp() -> FastAPI:
    # buildApiApp
    apiApp = FastAPI(
        title="Scipion API",
        debug=True,
        docs_url="/docs",
        redoc_url="/redoc",
        openapi_url="/openapi.json",
    )

    # registerCustomErrorHandlers
    registerAllErrorHandlers(apiApp)

    # The audit log keeps where each request came from
    apiApp.add_middleware(ClientAddressMiddleware)

    # Requests slow to answer are kept in the log (see slow_requests)
    from app.backend.api.slow_requests import SlowRequestMiddleware

    apiApp.add_middleware(SlowRequestMiddleware)

    apiApp.add_middleware(
        CORSMiddleware,
        allow_origins=[
            "http://localhost:5173",
            "http://localhost:5174",
            "http://127.0.0.1:5173",
        ],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=[
            "*",
            "Authorization",
            "Content-Type",
            "X-Requested-With",
            "X-Scipion-Colormap",
            "X-Preview-Colormap",
            "X-Colormap",
            "Scipion-Colormap",
            "Colormap",
            "X-Preview-Schema",
            "X-Preview-Name",
        ],
        expose_headers=[
            "Content-Disposition",
            "X-Preview-Mime",
            "X-Preview-Width",
            "X-Preview-Height",
            "X-Preview-Original-Width",
            "X-Preview-Original-Height",
            "X-Preview-Scale-X",
            "X-Preview-Scale-Y",
            "X-Preview-Origin",
            "X-Preview-Orientation",
            "X-Preview-Depth",
            "X-Preview-Colormap",
            "X-Preview-Colormap-Note",
            "X-Preview-Tiles",
            "X-Preview-SizeBytes",
            "X-Preview-Columns",
            "X-Preview-RowCount",
            "X-Archive-Kind",
            "X-Preview-VoxelSize",
            "X-Preview-Schema",
            "X-Preview-Name",
            "X-Preview-MicrographId",
            "X-Preview-Format",
        ],
    )

    # includeRouters
    apiApp.include_router(projects)
    apiApp.include_router(publicProjects)
    # apiApp.include_router(protocols)
    apiApp.include_router(plugins)
    apiApp.include_router(auth)
    apiApp.include_router(users)
    apiApp.include_router(settingsRouter)
    apiApp.include_router(coords2dRouter)
    apiApp.include_router(xmippPickingRouter)
    apiApp.include_router(systemRouter)
    apiApp.include_router(systemUpdatesRouter)
    apiApp.include_router(workspaceRouter)
    apiApp.include_router(accessRouter)
    apiApp.include_router(projectUploadRouter)
    apiApp.include_router(facilityRouter)
    apiApp.include_router(notificationsRouter)
    apiApp.include_router(storageRouter)
    apiApp.include_router(usageRouter)
    apiApp.include_router(resourcesRouter)
    apiApp.include_router(remoteDisplayRouter)
    apiApp.include_router(helpChatRouter)

    @apiApp.get("/health")
    def health_check():
        # healthCheck
        return {"status": "ok"}

    return apiApp


def _normalizeMountPath(value: str) -> str:
    # normalizeMountPath
    mountPath = (value or "/api").strip()
    if not mountPath.startswith("/"):
        mountPath = f"/{mountPath}"
    if mountPath != "/" and mountPath.endswith("/"):
        mountPath = mountPath.rstrip("/")
    return mountPath


def _shouldServeWeb() -> bool:
    # shouldServeWeb
    return (os.getenv("SERVE_WEB") or "").strip() == "1"


def _resolveWebDistPath() -> Path:
    # resolveWebDistPath
    raw = (os.getenv("WEB_DIST_PATH") or "").strip()
    if not raw:
        return Path("")
    return Path(raw).expanduser().resolve()


apiApp = _buildApiApp()

serveWeb = _shouldServeWeb()
webDistPath = _resolveWebDistPath()
apiMountPath = _normalizeMountPath(os.getenv("API_MOUNT_PATH") or "/api")

def resumeBackgroundDeletes():
    """Finish the project deletions and trash removals an earlier run left half done."""
    import logging
    import threading
    from pathlib import Path as _Path

    def run():
        log = logging.getLogger(__name__)
        try:
            from app.backend.api.services.project_service import ProjectService, resumePendingProjectDeletions
            from app.backend.database import getMapper
            from app.backend.utils.background_delete import TRASH_FOLDER, purgeTrash

            mapper = getMapper()
            try:
                resumed = resumePendingProjectDeletions(mapper)
            finally:
                mapper.db.close()
            if resumed:
                log.info("Resuming the deletion of %s project(s)", resumed)
            # After the projects' (the same queue, in order): their owners being deleted go once they are gone
            from app.backend.api.services.user_deletion import resumePendingUserDeletions

            mapper = getMapper()
            try:
                users = resumePendingUserDeletions(mapper)
            finally:
                mapper.db.close()
            if users:
                log.info("Resuming the deletion of %s account(s)", users)
            purgeTrash(_Path(ProjectService().manager.PROJECTS) / TRASH_FOLDER)
        except Exception:
            log.warning("Could not resume the background deletions", exc_info=True)

    threading.Thread(target=run, name="resume-background-deletes", daemon=True).start()


def startSetItemPurge():
    """Remove, in the background, the items of the Sets deleted here or left queued by an earlier run."""
    from app.backend.database import getMapper
    from app.backend.utils.set_item_purge import startSetItemPurge as start

    start(lambda: getMapper().db)


def startFacilitySessionWatcher():
    """Watch the folders of the facility's sessions that acquire (it idles while facility mode is off)."""
    from app.backend.api.services.facility_session_watcher import startSessionWatcher
    from app.backend.database import getMapper

    startSessionWatcher(lambda: getMapper().db)


def startNotificationSender():
    """Mail the users' notices in the background (nothing while no mail server is set)."""
    from app.backend.api.services.notification_sender import startNotificationSender as start
    from app.backend.database import getMapper

    start(lambda: getMapper().db)


def startDiskUsageMeasurer():
    """Measure, in the background and paced, the disk each project uses."""
    from app.backend.api.services.project_storage import projectsRoot, startDiskUsageMeasurer as start
    from app.backend.database import getMapper

    start(lambda: getMapper().db, projectsRoot)


def startStreamingWatcher():
    """Look at the streams the assistant watches for users (idle while nothing is watched)."""
    from app.backend.api.services.streaming_watch import startStreamingWatcher as start
    from app.backend.database import getMapper

    start(lambda: getMapper().db)


def startFailureExplainer():
    """Explain failed protocols in their notice with the AI assistant (idle unless an administrator turns it on)."""
    from app.backend.api.services.failure_explainer import startFailureExplainer as start
    from app.backend.database import getMapper

    start(lambda: getMapper().db)


def startReleaseWatch():
    """Tell the administrators when a newer ScipionWeb build is published (off with SCIPIONAPI_UPDATE_CHECK=0)."""
    from app.backend.api.services.release_watch import startReleaseWatch as start
    from app.backend.database import getMapper

    start(lambda: getMapper().db)


def startLostRunsWatch():
    """Mark failed the protocols left running after their process ended without saying how."""
    from app.backend.api.services.lost_runs_watch import startLostRunsWatch as start
    from app.backend.database import getMapper

    start(getMapper)


def startLogRotation():
    """Keep app.log small while the API runs (only when the CLI started it with a log file)."""
    from app.backend.utils.log_rotation import startLogRotation as start

    start()


@asynccontextmanager
async def lifespan(_app):
    resumeBackgroundDeletes()
    startSetItemPurge()
    startFacilitySessionWatcher()
    startNotificationSender()
    startDiskUsageMeasurer()
    startFailureExplainer()
    startStreamingWatcher()
    startReleaseWatch()
    startLostRunsWatch()
    startLogRotation()
    yield


# alwaysMountApiUnderApiMountPath
app = FastAPI(
    title="Scipion Web",
    lifespan=lifespan,
    debug=True,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)

app.mount(apiMountPath, apiApp)



@app.get("/health", include_in_schema=False)
def health_check():
    # healthCheckRoot
    return {
        "status": "ok",
        "mode": "api-only" if not serveWeb else "combined",
        "apiMountPath": apiMountPath,
    }


# optional: keepConvenienceRedirects
@app.get("/docs", include_in_schema=False)
def docs_redirect():
    # redirectDocsToApiDocs
    from fastapi.responses import RedirectResponse
    return RedirectResponse(url=f"{apiMountPath}/docs")


@app.get("/openapi.json", include_in_schema=False)
def openapi_redirect():
    # redirectOpenApiToApiOpenApi
    from fastapi.responses import RedirectResponse
    return RedirectResponse(url=f"{apiMountPath}/openapi.json")


if serveWeb and webDistPath and (webDistPath / "index.html").exists():
    # mountSpaStaticRootLast
    app.mount("/", SpaStaticFiles(directory=str(webDistPath), html=True), name="web")