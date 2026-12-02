import logging
import os
import time
from pathlib import Path
from typing import List

from dotenv import load_dotenv

# loadDotEnvFromRepoRoot
repoRoot = Path(__file__).resolve().parents[2]  # ScipionAPI/
dotEnvPath = (repoRoot / "scipion_home" / ".env").resolve()
load_dotenv(dotEnvPath, override=False)

from celery import Celery, Task
from celery.exceptions import Ignore
from celery.signals import worker_ready
from celery.worker.control import control_command

from app.backend.api.services.environment import prepareEnvironment
from app.backend.api.services.scipion_domain_refresh_service import (
    refreshScipionDomainIfNeeded,
)
from app.backend.api.services.plugin_task_log import (
    appendPluginTaskLog,
    pluginTaskLogCapture,
    writePluginTaskStep,
)
from app.backend.api.services.plugins_revision import bumpPluginsRevision
from app.backend.api.services.reload_trigger import triggerBackendReloadIfEnabled
from app.backend.api.services.system_task_service import SystemTaskService

celeryApp = Celery("scipionweb")
celeryApp.config_from_object("app.workers.celeryconfig")
logger = logging.getLogger(__name__)
systemTaskService = SystemTaskService()

logger.debug(
    "celeryEnvLoaded dotEnvPath=%s scipionHome=%s",
    str(dotEnvPath),
    os.environ.get("SCIPION_HOME"),
)

ANSI_RESET = "\033[0m"
ANSI_BOLD = "\033[1m"
ANSI_YELLOW = "\033[33m"
ANSI_RED = "\033[31m"
ANSI_GREEN = "\033[32m"


def ansi(text: str, color: str, bold: bool = False) -> str:
    prefix = f"{ANSI_BOLD}{color}" if bold else color
    return f"{prefix}{text}{ANSI_RESET}"


def _lowerPluginTaskPriority() -> None:
    try:
        targetNice = int(
            os.environ.get(
                "PLUGIN_TASK_NICE",
                "5",
            )
        )

        targetNice = max(
            0,
            min(19, targetNice),
        )

        currentNice = os.getpriority(
            os.PRIO_PROCESS,
            0,
        )

        if currentNice < targetNice:
            os.setpriority(
                os.PRIO_PROCESS,
                0,
                targetNice,
            )

    except Exception:
        logger.debug(
            "Could not lower plugin task priority.",
            exc_info=True,
        )


PROTOCOL_SUCCESS_STATUSES = {
    "finished",
    "interactive",
}

PROTOCOL_FAILURE_STATUSES = {
    "failed",
}

PROTOCOL_CANCELLED_STATUSES = {
    "aborted",
}

PROTOCOL_TERMINAL_STATUSES = (
    PROTOCOL_SUCCESS_STATUSES
    | PROTOCOL_FAILURE_STATUSES
    | PROTOCOL_CANCELLED_STATUSES
)


def _getProtocolStatus(mapper, projectId: int, protocolId: int) -> str:
    protocolRow = mapper.getProtocolByProtocolId(protocolId=protocolId, projectId=projectId)

    if protocolRow is None:
        raise RuntimeError(
            "Protocol was not found in PostgreSQL. "
            f"projectId={projectId} protocolId={protocolId}"
        )

    return str(protocolRow.get("status") or "").strip().lower()


def _waitForProtocolTerminalStatus(
    mapper,
    projectId: int,
    protocolId: int,
    timeoutSeconds=None,
    pollSeconds: float = 1.0,
) -> str:
    deadline = None if timeoutSeconds is None else time.monotonic() + max(0.0, float(timeoutSeconds))

    while True:
        protocolStatus = _getProtocolStatus(mapper, projectId, protocolId)

        if protocolStatus in PROTOCOL_TERMINAL_STATUSES:
            return protocolStatus

        if deadline is not None and time.monotonic() >= deadline:
            raise RuntimeError(
                "Protocol worker exited but protocol did not reach a terminal state. "
                f"projectId={projectId} protocolId={protocolId} status={protocolStatus}"
            )

        time.sleep(max(0.1, float(pollSeconds)))


class InstallPluginTask(Task):
    acks_late = True

    def on_retry(self, exc, task_id, args, kwargs, einfo):
        logger.warning("Task %s retrying: %s", task_id, exc)
        appendPluginTaskLog(str(task_id), ansi(f"[retry] {str(exc)}", ANSI_YELLOW, bold=True))
        systemTaskService.updateTask(
            taskId=str(task_id),
            status="RETRY",
            error=str(exc),
        )
        super().on_retry(exc, task_id, args, kwargs, einfo)

    def on_failure(self, exc, task_id, args, kwargs, einfo):
        logger.error("Task %s failed: %s", task_id, exc)
        appendPluginTaskLog(str(task_id), ansi(f"[failure] {str(exc)}", ANSI_RED, bold=True))
        systemTaskService.updateTask(
            taskId=str(task_id),
            status="FAILURE",
            error=str(exc),
        )
        super().on_failure(exc, task_id, args, kwargs, einfo)

    def on_success(self, retval, task_id, args, kwargs):
        appendPluginTaskLog(
            str(task_id),
            ansi("[success] Task completed successfully", ANSI_GREEN, bold=True),
        )
        systemTaskService.updateTask(
            taskId=str(task_id),
            status="SUCCESS",
            step="Completed",
            result=retval,
            error=None,
        )
        super().on_success(retval, task_id, args, kwargs)


@celeryApp.task(base=InstallPluginTask, bind=True, name="app.tasks.installPluginTask")
def installPluginTask(self, pip_name: str, skip_binaries: bool = False, accept_license: bool = False) -> str:
    taskId = str(self.request.id)

    with pluginTaskLogCapture(taskId):
        self.update_state(state="PROGRESS", meta={"step": "Preparing environment..."})
        writePluginTaskStep(taskId, "Preparing environment...")
        prepareEnvironment()
        _lowerPluginTaskPriority()

        self.update_state(state="PROGRESS", meta={"step": "Loading service..."})
        writePluginTaskStep(taskId, "Loading service...")
        from app.backend.api.services.plugin_service import PluginService
        service = PluginService()

        installStep = "Installing plugin without binaries..." if skip_binaries else "Installing plugin..."
        self.update_state(state="PROGRESS", meta={"step": installStep})
        writePluginTaskStep(taskId, installStep)
        try:
            service.installPlugin(
                pip_name,
                taskId=taskId,
                skipBinaries=skip_binaries,
                refreshDomain=False,
                acceptLicense=accept_license,
            )
        except Exception:
            # The rollback may have left something changed: the API and the workers look again
            bumpPluginsRevision()
            raise

        self.update_state(state="PROGRESS", meta={"step": "Refreshing plugin metadata..."})
        writePluginTaskStep(taskId, "Refreshing plugin metadata...")
        newRev = bumpPluginsRevision()
        logger.warning("pluginsRevisionBumped=%s", newRev)
        logger.warning(
            "pluginsRevisionBumped=%s scipionHome=%s",
            newRev,
            os.environ.get("SCIPION_HOME"),
        )
        writePluginTaskStep(taskId, f"Plugins revision bumped to {newRev}")

        writePluginTaskStep(taskId, "Triggering backend reload if enabled...")
        triggerBackendReloadIfEnabled()

        self.update_state(state="PROGRESS", meta={"step": "Completed"})
        writePluginTaskStep(taskId, "Completed")
        suffix = " without binaries" if skip_binaries else ""
        return f"Plugin {pip_name} installed successfully{suffix}!"


@celeryApp.task(base=InstallPluginTask, bind=True, name="app.tasks.installPluginsBatchTask")
def installPluginsBatchTask(self, pip_names: List[str], skip_binaries: bool = False) -> str:
    taskId = str(self.request.id)
    cleanPipNames = [str(pipName).strip() for pipName in pip_names if str(pipName).strip()]
    total = len(cleanPipNames)

    with pluginTaskLogCapture(taskId):
        self.update_state(state="PROGRESS", meta={"step": "Preparing environment..."})
        writePluginTaskStep(taskId, "Preparing environment...")
        prepareEnvironment()
        _lowerPluginTaskPriority()

        self.update_state(state="PROGRESS", meta={"step": "Loading service..."})
        writePluginTaskStep(taskId, "Loading service...")
        from app.backend.api.services.plugin_service import PluginService
        service = PluginService()

        installed = []
        failed = []

        for index, pipName in enumerate(cleanPipNames, start=1):
            step = f"Installing {index}/{total}: {pipName}"
            if skip_binaries:
                step = f"Installing {index}/{total} without binaries: {pipName}"

            self.update_state(
                state="PROGRESS",
                meta={
                    "step": step,
                    "current": pipName,
                    "index": index,
                    "total": total,
                    "installed": installed,
                    "failed": failed,
                },
            )
            writePluginTaskStep(taskId, step)

            try:
                service.installPlugin(
                    pipName,
                    taskId=taskId,
                    skipBinaries=skip_binaries,
                    refreshDomain=False,
                )
                installed.append(pipName)
                writePluginTaskStep(taskId, f"Completed {index}/{total}: {pipName}")
            except Exception as exc:
                # Rolled back by installPlugin; the others are installed all the same
                failed.append({"pipName": pipName, "error": str(exc)})
                writePluginTaskStep(taskId, f"Failed {index}/{total}: {pipName}: {exc}")

        self.update_state(state="PROGRESS", meta={"step": "Refreshing plugin metadata..."})
        writePluginTaskStep(taskId, "Refreshing plugin metadata...")
        newRev = bumpPluginsRevision()
        logger.warning("pluginsRevisionBumped=%s", newRev)
        logger.warning(
            "pluginsRevisionBumped=%s scipionHome=%s",
            newRev,
            os.environ.get("SCIPION_HOME"),
        )
        writePluginTaskStep(taskId, f"Plugins revision bumped to {newRev}")

        writePluginTaskStep(taskId, "Triggering backend reload if enabled...")
        triggerBackendReloadIfEnabled()

        self.update_state(
            state="PROGRESS",
            meta={
                "step": "Completed",
                "total": total,
                "installed": installed,
                "failed": failed,
            },
        )
        if failed:
            # The task ends failed, naming each plugin that failed and why (the installed ones stay)
            raise RuntimeError(
                "Installed %d of %d plugin(s)%s. Failed: %s" % (
                    len(installed), total, " without binaries" if skip_binaries else "",
                    " | ".join("%s: %s" % (item["pipName"], item["error"]) for item in failed)))
        writePluginTaskStep(taskId, "Completed")
        suffix = " without binaries" if skip_binaries else ""
        return f"Installed {len(installed)} plugin(s){suffix}."


@celeryApp.task(base=InstallPluginTask, bind=True, name="app.tasks.installDevelPluginTask")
def installDevelPluginTask(
    self,
    plugin_path: str,
    skip_binaries: bool = False,
    force: bool = False,
    accept_license: bool = False,
) -> str:
    taskId = str(self.request.id)

    with pluginTaskLogCapture(taskId):
        self.update_state(state="PROGRESS", meta={"step": "Preparing environment..."})
        writePluginTaskStep(taskId, "Preparing environment...")
        prepareEnvironment()
        _lowerPluginTaskPriority()

        self.update_state(state="PROGRESS", meta={"step": "Loading devel service..."})
        writePluginTaskStep(taskId, "Loading devel service...")
        from app.backend.api.services.plugin_devel_service import PluginDevelService
        service = PluginDevelService()

        self.update_state(state="PROGRESS", meta={"step": "Installing devel plugin..."})
        writePluginTaskStep(taskId, "Installing devel plugin...")
        result = service.installDevelPlugin(
            plugin_path,
            taskId=taskId,
            skipBinaries=skip_binaries,
            force=force,
            acceptLicense=accept_license,
        )

        self.update_state(state="PROGRESS", meta={"step": "Refreshing plugin metadata..."})
        writePluginTaskStep(taskId, "Refreshing plugin metadata...")
        newRev = bumpPluginsRevision()
        logger.warning("pluginsRevisionBumped=%s", newRev)
        logger.warning(
            "pluginsRevisionBumped=%s scipionHome=%s",
            newRev,
            os.environ.get("SCIPION_HOME"),
        )
        writePluginTaskStep(taskId, f"Plugins revision bumped to {newRev}")

        writePluginTaskStep(taskId, "Triggering backend reload if enabled...")
        triggerBackendReloadIfEnabled()

        self.update_state(state="PROGRESS", meta={"step": "Completed"})
        writePluginTaskStep(taskId, "Completed")
        return f"Devel plugin {result.get('pipName')} installed successfully from {result.get('path')}!"


@celeryApp.task(base=InstallPluginTask, bind=True, name="app.tasks.uninstallPluginTask")
def uninstallPluginTask(self, pip_name: str) -> str:
    taskId = str(self.request.id)

    with pluginTaskLogCapture(taskId):
        self.update_state(state="PROGRESS", meta={"step": "Preparing environment..."})
        writePluginTaskStep(taskId, "Preparing environment...")
        prepareEnvironment()
        _lowerPluginTaskPriority()

        self.update_state(state="PROGRESS", meta={"step": "Loading service..."})
        writePluginTaskStep(taskId, "Loading service...")
        from app.backend.api.services.plugin_service import PluginService
        service = PluginService()

        self.update_state(state="PROGRESS", meta={"step": "Uninstalling plugin..."})
        writePluginTaskStep(taskId, "Uninstalling plugin...")
        service.uninstallPlugin(
            pip_name,
            taskId=taskId,
            refreshDomain=False,
        )

        self.update_state(state="PROGRESS", meta={"step": "Refreshing plugin metadata..."})
        writePluginTaskStep(taskId, "Refreshing plugin metadata...")
        newRev = bumpPluginsRevision()
        logger.warning("pluginsRevisionBumped=%s", newRev)
        logger.warning(
            "pluginsRevisionBumped=%s scipionHome=%s",
            newRev,
            os.environ.get("SCIPION_HOME"),
        )
        writePluginTaskStep(taskId, f"Plugins revision bumped to {newRev}")

        writePluginTaskStep(taskId, "Triggering backend reload if enabled...")
        triggerBackendReloadIfEnabled()

        self.update_state(state="PROGRESS", meta={"step": "Completed"})
        writePluginTaskStep(taskId, "Completed")
        return f"Plugin {pip_name} uninstalled successfully!"


@celeryApp.task(
    base=InstallPluginTask,
    bind=True,
    name="app.tasks.installPluginBinaryTask",
)
def installPluginBinaryTask(
        self,
        pip_name: str,
        binary_target: str,
        accept_license: bool = False,
) -> str:
    taskId = str(self.request.id)

    with pluginTaskLogCapture(taskId):
        self.update_state(
            state="PROGRESS",
            meta={
                "step": "Preparing environment...",
            },
        )
        writePluginTaskStep(
            taskId,
            "Preparing environment...",
        )

        prepareEnvironment()
        _lowerPluginTaskPriority()

        self.update_state(
            state="PROGRESS",
            meta={
                "step": "Loading service...",
            },
        )
        writePluginTaskStep(
            taskId,
            "Loading service...",
        )

        from app.backend.api.services.plugin_service import PluginService
        service = PluginService()

        step = (
            f"Installing binary {binary_target}..."
        )

        self.update_state(
            state="PROGRESS",
            meta={
                "step": step,
                "pluginName": pip_name,
                "binaryTarget": binary_target,
            },
        )
        writePluginTaskStep(
            taskId,
            step,
        )

        service.installPluginBinary(
            pip_name,
            binary_target,
            taskId=taskId,
            acceptLicense=accept_license,
        )

        self.update_state(
            state="PROGRESS",
            meta={
                "step": "Refreshing plugin metadata...",
                "pluginName": pip_name,
                "binaryTarget": binary_target,
            },
        )
        writePluginTaskStep(
            taskId,
            "Refreshing plugin metadata...",
        )

        newRev = bumpPluginsRevision()

        logger.warning(
            "pluginsRevisionBumped=%s scipionHome=%s",
            newRev,
            os.environ.get("SCIPION_HOME"),
        )

        writePluginTaskStep(
            taskId,
            f"Plugins revision bumped to {newRev}",
        )

        self.update_state(
            state="PROGRESS",
            meta={
                "step": "Completed",
                "pluginName": pip_name,
                "binaryTarget": binary_target,
            },
        )

        writePluginTaskStep(
            taskId,
            "Completed",
        )

        return (
            f"Binary {binary_target} installed successfully "
            f"for plugin {pip_name}!"
        )


@celeryApp.task(
    base=InstallPluginTask,
    bind=True,
    name="app.tasks.uninstallPluginBinaryTask",
)
def uninstallPluginBinaryTask(
        self,
        pip_name: str,
        binary_target: str,
) -> str:
    taskId = str(self.request.id)

    with pluginTaskLogCapture(taskId):
        self.update_state(
            state="PROGRESS",
            meta={
                "step": "Preparing environment...",
            },
        )
        writePluginTaskStep(
            taskId,
            "Preparing environment...",
        )

        prepareEnvironment()
        _lowerPluginTaskPriority()

        self.update_state(
            state="PROGRESS",
            meta={
                "step": "Loading service...",
            },
        )
        writePluginTaskStep(
            taskId,
            "Loading service...",
        )

        from app.backend.api.services.plugin_service import PluginService
        service = PluginService()

        step = (
            f"Uninstalling binary {binary_target}..."
        )

        self.update_state(
            state="PROGRESS",
            meta={
                "step": step,
                "pluginName": pip_name,
                "binaryTarget": binary_target,
            },
        )
        writePluginTaskStep(
            taskId,
            step,
        )

        service.uninstallPluginBinary(
            pip_name,
            binary_target,
            taskId=taskId,
        )

        self.update_state(
            state="PROGRESS",
            meta={
                "step": "Refreshing plugin metadata...",
                "pluginName": pip_name,
                "binaryTarget": binary_target,
            },
        )
        writePluginTaskStep(
            taskId,
            "Refreshing plugin metadata...",
        )

        newRev = bumpPluginsRevision()

        logger.warning(
            "pluginsRevisionBumped=%s scipionHome=%s",
            newRev,
            os.environ.get("SCIPION_HOME"),
        )

        writePluginTaskStep(
            taskId,
            f"Plugins revision bumped to {newRev}",
        )

        self.update_state(
            state="PROGRESS",
            meta={
                "step": "Completed",
                "pluginName": pip_name,
                "binaryTarget": binary_target,
            },
        )

        writePluginTaskStep(
            taskId,
            "Completed",
        )

        return (
            f"Binary {binary_target} uninstalled successfully "
            f"for plugin {pip_name}!"
        )

@celeryApp.task(bind=True, name="app.tasks.executeProtocolTask")
def executeProtocolTask(self, project_id: int, protocol_id: int, run_mode: str = "resume", coordinator_run_id=None):
    from app.backend.runtime.protocol_status_sync_service import RuntimeProtocolStatusSyncService
    from app.backend.runtime.postgresql_protocol_worker import (
        RuntimePostgresqlProtocolWorker,
        normalizePostgresqlRunMode,
    )

    projectId = int(project_id)
    protocolId = int(protocol_id)
    runMode = normalizePostgresqlRunMode(run_mode)
    originalCwd = os.getcwd()
    runtimeWorker = None

    try:
        self.update_state(
            state="PROGRESS",
            meta={
                "step": "Preparing protocol runtime...",
                "projectId": projectId,
                "protocolId": protocolId,
                "runMode": runMode,
            },
        )

        prepareEnvironment()

        domainRefreshed = (
            refreshScipionDomainIfNeeded()
        )

        if domainRefreshed:
            logger.info(
                "Refreshed Scipion domain before "
                "protocol execution. "
                "projectId=%s protocolId=%s",
                projectId,
                protocolId,
            )

        workerArgs = dict(projectId=projectId, protocolId=protocolId, runMode=runMode)
        if coordinator_run_id is not None:
            workerArgs["coordinatorRunId"] = coordinator_run_id
        runtimeWorker = RuntimePostgresqlProtocolWorker(**workerArgs)

        runtimeWorker.load(
            configureLogging=False
        )

        protocolStatus = _getProtocolStatus(
            runtimeWorker.mapper,
            projectId,
            protocolId,
        )

        storedRow = runtimeWorker.mapper.getProjectProtocolByProtocolId(
            projectId=projectId, protocolId=protocolId,
        ) or {}
        params = RuntimeProtocolStatusSyncService().normalizeParams(storedRow.get("params"))
        metadata = params.get(RuntimeProtocolStatusSyncService.RUNTIME_METADATA_KEY) or {}
        storedRunId = str(metadata.get("coordinatorRunId") or "").strip() if isinstance(metadata, dict) else ""
        if (storedRunId or coordinator_run_id) and storedRunId != str(coordinator_run_id or "").strip():
            logger.info("Skipping stale PostgreSQL protocol dispatch. projectId=%s protocolId=%s", projectId, protocolId)
            return {"projectId": projectId, "protocolId": protocolId, "runMode": runMode,
                    "protocolStatus": protocolStatus, "coordinatorPid": None, "dispatched": False}

        if protocolStatus != "scheduled":
            logger.info(
                "Skipping PostgreSQL protocol dispatch because protocol is no longer scheduled. "
                "projectId=%s protocolId=%s status=%s",
                projectId,
                protocolId,
                protocolStatus,
            )

            return {
                "projectId": projectId,
                "protocolId": protocolId,
                "runMode": runMode,
                "protocolStatus": protocolStatus,
                "coordinatorPid": None,
                "dispatched": False,
            }

        self.update_state(
            state="PROGRESS",
            meta={
                "step": "Launching protocol...",
                "projectId": projectId,
                "protocolId": protocolId,
                "runMode": runMode,
            },
        )

        coordinatorPid = (
            runtimeWorker
            .project
            ._startPostgresqlProtocolWorker(
                protocol=runtimeWorker.protocol,
                runMode=runMode,
                wait=False,
                **({"coordinatorRunId": coordinator_run_id} if coordinator_run_id is not None else {}),
            )
        )

        protocolStatus = _getProtocolStatus(
            runtimeWorker.mapper,
            projectId,
            protocolId,
        )

        self.update_state(
            state="PROGRESS",
            meta={
                "step": "Protocol dispatched",
                "projectId": projectId,
                "protocolId": protocolId,
                "runMode": runMode,
                "protocolStatus": protocolStatus,
                "coordinatorPid": int(
                    coordinatorPid
                ),
            },
        )

        return {
            "projectId": projectId,
            "protocolId": protocolId,
            "runMode": runMode,
            "protocolStatus": protocolStatus,
            "coordinatorPid": int(
                coordinatorPid
            ),
            "dispatched": True,
        }

    finally:
        if runtimeWorker is not None:
            runtimeWorker.close()

        try:
            os.chdir(originalCwd)
        except Exception:
            logger.warning(
                "Could not restore Celery protocol worker cwd: %s",
                originalCwd,
                exc_info=True,
            )

@control_command()
def stop_postgresql_coordinator(state, project_id, protocol_id, pid, owner_hostname):
    """Stop one coordinator only on the host that currently owns its stored PID."""
    import socket

    from app.backend.database import getMapper
    from app.backend.runtime.protocol_stop_service import RuntimeProtocolStopService

    mapper = None
    try:
        project_id = int(project_id)
        protocol_id = int(protocol_id)
        pid = int(pid)
        if pid <= 0 or owner_hostname != socket.gethostname():
            raise RuntimeError("Coordinator Stop reached a different host or invalid PID")

        mapper = getMapper()
        row = mapper.getProjectProtocolByProtocolId(
            projectId=project_id, protocolId=protocol_id,
        )
        if not row:
            raise RuntimeError("Protocol row was not found")
        metadata = RuntimeProtocolStopService._getStoredRuntimeMetadata(row)
        if (
            str(row.get("status") or "").strip().lower() not in {"scheduled", "launched", "running"}
            or metadata.get("hostname") != owner_hostname
            or metadata.get("pid") != pid
        ):
            raise RuntimeError("Coordinator ownership changed before remote Stop")

        report = RuntimeProtocolStopService()._killProcessGroup(
            pid=pid, projectId=project_id, protocolId=protocol_id,
        )
        return {**report, "hostname": socket.gethostname()}
    except Exception as error:
        logger.exception(
            "Remote coordinator Stop failed: projectId=%s protocolId=%s pid=%s",
            project_id, protocol_id, pid,
        )
        return {"error": str(error)}
    finally:
        if mapper is not None:
            mapper.db.close()


def _listInstalledPluginsFromLocalDomainRegistry():
    # Deliberately avoids PluginService/PluginRepository: those fetch the
    # remote plugin catalog from scipion.i2pc.es, which is unbounded and
    # network-dependent. A control command runs synchronously inside the
    # worker's control channel, so a stalled network call there can wedge
    # the whole worker (observed: it stopped consuming from its task
    # queue entirely). Domain.getPlugins() only reflects plugin entry
    # points already discovered locally via importlib.metadata, and is
    # already warm by the time a worker is ready (prepareEnvironment()
    # forces protocol/plugin discovery at startup) - purely local, no I/O.
    import importlib.metadata

    from pyworkflow.plugin import Domain

    plugins = []

    for pluginName in sorted(Domain.getPlugins().keys()):
        try:
            version = importlib.metadata.version(pluginName)
        except Exception:
            version = ""

        plugins.append({
            "pipName": pluginName,
            "name": pluginName,
            "pipVersion": version,
        })

    return plugins


@control_command()
def report_node_capabilities(state):
    """Report this node's hostname, GPU inventory, installed plugins and scratch disk.

    Used by the monitoring dashboard to show, per multi-node deployment
    host, what compute/plugin capabilities are actually available there.
    Must stay strictly local/offline: this runs synchronously on the
    worker's control channel, so any blocking network call here can
    wedge the worker (see _listInstalledPluginsFromLocalDomainRegistry).
    """
    import socket

    hostname = socket.gethostname()

    try:
        from app.backend.api.services.settings_service import (
            _getNvidiaGpuResources,
        )

        gpus = _getNvidiaGpuResources()

        try:
            installedPlugins = _listInstalledPluginsFromLocalDomainRegistry()
        except Exception:
            logger.exception(
                "Failed to list installed plugins for node capability report. hostname=%s",
                hostname,
            )
            installedPlugins = []

        try:
            from app.backend.api.services.scratch_settings import scratchStatus

            scratch = scratchStatus()
        except Exception as error:
            scratch = {"path": None, "error": str(error)}

        return {
            "hostname": hostname,
            "gpuCount": len(gpus),
            "gpus": gpus,
            "plugins": installedPlugins,
            # Its fast local disk for the protocols' temporary files (only this machine sees it), and what its
            # last cleaning did
            "scratch": dict(scratch, lastCleanup=_lastScratchCleanup()),
        }

    except Exception as error:
        logger.exception(
            "Failed to report node capabilities. hostname=%s",
            hostname,
        )
        return {"hostname": hostname, "error": str(error)}


@control_command()
def report_node_resources(state):
    """What this machine has in use right now: processors, memory, disks and GPUs with their processes."""
    import socket

    try:
        from app.backend.runtime.node_resources import machineSnapshot

        return machineSnapshot()
    except Exception as error:
        logger.exception("Failed to report the node resources")
        return {"hostname": socket.gethostname(), "error": str(error)}


def _lastScratchCleanup():
    try:
        from app.backend.runtime.scratch_cleanup import lastReport

        return lastReport() or None
    except Exception:
        return None


@worker_ready.connect
def _startScratchCleaner(**_kwargs):
    """Each worker cleans what protocols leave on its machine's scratch (it idles without one)."""
    try:
        from app.backend.database import getMapper
        from app.backend.runtime.scratch_cleanup import startScratchCleaner

        startScratchCleaner(lambda: getMapper().db)
    except Exception:
        logger.warning("Could not start the scratch cleaner", exc_info=True)


@worker_ready.connect
def _startLogRotation(**_kwargs):
    """Each worker keeps its own log file (celery.log, celery-protocols.log) small."""
    try:
        from app.backend.utils.log_rotation import startLogRotation

        startLogRotation()
    except Exception:
        logger.warning("Could not start the log rotation", exc_info=True)


@control_command(args=[("hostname", str)], signature="<hostname>")
def clean_scratch(state, hostname=""):
    """Clean this machine's scratch now (only the workers of that machine do it); answers the last cleaning."""
    import socket

    if hostname and hostname != socket.gethostname():
        return {"skipped": True}
    from app.backend.runtime.scratch_cleanup import lastReport, requestClean

    requestClean()
    return {"hostname": socket.gethostname(), "requested": True, "lastCleanup": lastReport() or None}

