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
import re
from pathlib import Path
from typing import Optional

import typer
from importlib import metadata as importlibMetadata

from scipionapi_cli.bootstrap import bootstrapCommand
from scipionapi_cli.plugins import app as pluginsApp
from scipionapi_cli.nodes_cli import multinodeApp, nodeApp
from scipionapi_cli.install import installCommand
from scipionapi_cli.provision import provisionCommand
from scipionapi_cli.doctor import doctorCommand
from scipionapi_cli.github_release import DEFAULT_GITHUB_REPO
from scipionapi_cli.release import (
    DEFAULT_RELEASE_BASE_URL,
    DEFAULT_RELEASE_LOGIN,
    DEFAULT_RELEASE_REMOTE_DIR,
    releaseCommand,
)
from scipionapi_cli.uninstall import uninstallWebCommand
from scipionapi_cli.update import updateCommand
from scipionapi_cli.version import DEFAULT_PYTHON_VERSION, SCIPIONAPI_RELEASE_TAG
from scipionapi_cli.runtime import (
    VALID_ROLES,
    logsCommand,
    restartCommand,
    startCommand,
    statusCommand,
    stopCommand,
)


def _validateRole(role: str) -> str:
    # validateRoleOption
    value = (role or "").strip().lower()

    if value not in VALID_ROLES:
        raise typer.BadParameter(
            f"Unsupported role: {role!r}. Expected one of: {', '.join(VALID_ROLES)}.",
            param_hint="--role",
        )

    return value


def _resolveCliVersion() -> str:
    # resolveCliVersion
    if SCIPIONAPI_RELEASE_TAG:
        return SCIPIONAPI_RELEASE_TAG

    packageName = "scipionapi"

    try:
        return importlibMetadata.version(packageName)
    except Exception:
        pass

    try:
        currentFile = Path(__file__).resolve()
        for parent in [currentFile.parent, *currentFile.parents]:
            pyprojectPath = parent / "pyproject.toml"
            if not pyprojectPath.exists():
                continue

            text = pyprojectPath.read_text(encoding="utf-8")
            match = re.search(
                r'^\s*version\s*=\s*"([^"]+)"\s*$',
                text,
                flags=re.MULTILINE,
            )
            if match:
                value = match.group(1)
                return value if value.startswith("v") else f"v{value}"
    except Exception:
        pass

    return "unknown"


def _resolveAdminPassword(
    password: Optional[str],
    passwordEnv: Optional[str],
    promptLabel: str = "Admin password",
) -> str:
    # Resolve admin password from CLI, environment variable, or hidden prompt.
    if password:
        return password

    if passwordEnv:
        envValue = os.environ.get(passwordEnv)
        if envValue:
            return envValue

        raise typer.BadParameter(
            f"Environment variable '{passwordEnv}' is not set or is empty.",
            param_hint="--password-env",
        )

    return typer.prompt(promptLabel, hide_input=True, confirmation_prompt=True)


CLI_VERSION = _resolveCliVersion()

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    rich_markup_mode="rich",
    context_settings={"help_option_names": ["-h", "--help"]},
    help=(
        f"[bold cyan]Scipion API CLI[/bold cyan] [dim]{CLI_VERSION}[/dim]\n\n"
        "Utilities to bootstrap the conda environment, install and configure the "
        "application, optionally deploy the web frontend, manage runtime services, "
        "and update existing installations.\n\n"
        "[bold]Typical usage[/bold]\n"
        "  scipionapi bootstrap\n"
        "  scipionapi install --user <name> --email <email>\n"
        "  scipionapi install --user <name> --email <email> --password-env ADMIN_PASSWORD\n"
        "  scipionapi provision --user <name> --email <email> [--web-dist <dir|zip>]\n"
        "  scipionapi update\n"
        "  scipionapi update --version v4.0.0\n"
        "  scipionapi release --upload --version v4.0.0 --downloads-dir <dir>\n"
        "  scipionapi start\n"
        "  scipionapi status\n"
        "  scipionapi logs\n"
        "  scipionapi version\n\n"
        "  scipionapi doctor\n"
        "[bold]Command groups[/bold]\n"
        "  [cyan]Setup[/cyan]: bootstrap, install, provision\n"
        "  [cyan]Update[/cyan]: update\n"
        "  [cyan]Release[/cyan]: release\n"
        "  [cyan]Runtime[/cyan]: start, stop, restart, status, logs\n"
        "  [cyan]Diagnostics[/cyan]: doctor\n"
        "  [cyan]Several machines[/cyan]: multinode enable (main node), node join|leave|list (compute nodes)\n"
        "  [cyan]Info[/cyan]: version\n"
    ),
)


app.add_typer(pluginsApp, name="plugins")
app.add_typer(multinodeApp, name="multinode")
app.add_typer(nodeApp, name="node")

@app.command(
    "bootstrap",
    help="Create/update the conda env, install requirements, install Scipion core packages if needed, and install this package editable."
)
def bootstrap(
    envName: str = typer.Option(
        "scipion4Web",
        "--env-name",
        envvar="SCIPIONAPI_ENV_NAME",
        help="Target conda environment name.",
        show_default=True,
    ),
    pythonVersion: str = typer.Option(
        DEFAULT_PYTHON_VERSION,
        "--python",
        envvar="SCIPIONAPI_PYTHON_VERSION",
        help="Python version for the conda environment.",
        show_default=True,
    ),
    installScipionCore: bool = typer.Option(
        True,
        "--install-scipion-core/--no-install-scipion-core",
        envvar="SCIPIONAPI_INSTALL_SCIPION_CORE",
        help="Install Scipion core packages if pyworkflow is not already available.",
        show_default=True,
    ),
    scipionCorePackages: str = typer.Option(
        "scipion-pyworkflow scipion-em scipion-app",
        "--scipion-core-packages",
        envvar="SCIPIONAPI_SCIPION_CORE_PACKAGES",
        help="Space-separated list of Scipion core packages to install.",
        show_default=True,
    ),
) -> None:
    # bootstrapCondaEnv
    bootstrapCommand(
        envName=envName,
        pythonVersion=pythonVersion,
        installScipionCore=installScipionCore,
        scipionCorePackages=scipionCorePackages,
    )


@app.command(
    "install",
    help="Configure SCIPION_HOME/.env, create required directories and config files, ensure DB/user, run migrations, and ensure admin user. Does not install Python packages."
)
def install(
    user: str = typer.Option(
        ...,
        "--user",
        help="Admin username.",
    ),
    email: str = typer.Option(
        ...,
        "--email",
        help="Admin email.",
    ),
    password: Optional[str] = typer.Option(
        None,
        "--pass",
        "--password",
        help="Admin password. Prefer the hidden prompt or --password-env for security.",
        show_default=False,
    ),
    passwordEnv: Optional[str] = typer.Option(
        None,
        "--password-env",
        envvar="SCIPIONAPI_ADMIN_PASSWORD_ENV",
        help="Name of an environment variable containing the admin password.",
        show_default=False,
    ),
    apiPort: Optional[int] = typer.Option(
        None,
        "--api-port",
        envvar="SCIPIONAPI_API_PORT",
        help=(
            "API/Web port. If omitted, an existing API_PORT "
            "is preserved or a free port is selected automatically."
        ),
        min=1,
        max=65535,
        show_default=False,
    ),

) -> None:
    # nonInteractiveInstall
    adminPassword = _resolveAdminPassword(password, passwordEnv)

    installCommand(
        adminUser=user,
        adminEmail=email,
        adminPassword=adminPassword,
        apiPort=apiPort,
    )


@app.command(
    "provision",
    help=(
        "Run the full one-shot provisioning flow: optional bootstrap, install, "
        "optional web frontend deployment, and runtime startup."
    ),
)
def provision(
    user: str = typer.Option(
        ...,
        "--user",
        help="Admin username.",
    ),
    email: str = typer.Option(
        ...,
        "--email",
        help="Admin email.",
    ),
    password: Optional[str] = typer.Option(
        None,
        "--pass",
        "--password",
        help="Admin password. Prefer the hidden prompt or --password-env for security.",
        show_default=False,
    ),
    passwordEnv: Optional[str] = typer.Option(
        None,
        "--password-env",
        envvar="SCIPIONAPI_ADMIN_PASSWORD_ENV",
        help="Name of an environment variable containing the admin password.",
        show_default=False,
    ),
    webDist: Optional[str] = typer.Option(
        None,
        "--web-dist",
        help="Path to a Vite dist directory or a .zip containing the built frontend.",
    ),
    apiMountPath: str = typer.Option(
        "/api",
        "--api-mount-path",
        help="Mount path used by the API in integrated web mode.",
        show_default=True,
    ),
    apiBaseUrl: Optional[str] = typer.Option(
        None,
        "--api-base-url",
        help="API base URL the web frontend should use. Defaults to the resolved API mount path.",
    ),
    apiPort: Optional[int] = typer.Option(
        None,
        "--api-port",
        envvar="SCIPIONAPI_API_PORT",
        help=(
            "API/Web port. If omitted, an existing API_PORT "
            "is preserved or a free port is selected automatically."
        ),
        min=1,
        max=65535,
        show_default=False,
    ),
    runBootstrap: bool = typer.Option(
        True,
        "--bootstrap/--no-bootstrap",
        help="Run bootstrap before install and startup.",
        show_default=True,
    ),
    envName: str = typer.Option(
        "scipion4Web",
        "--env-name",
        envvar="SCIPIONAPI_ENV_NAME",
        help="Target conda environment name.",
        show_default=True,
    ),
    pythonVersion: str = typer.Option(
        DEFAULT_PYTHON_VERSION,
        "--python",
        envvar="SCIPIONAPI_PYTHON_VERSION",
        help="Python version for the conda environment.",
        show_default=True,
    ),
    installScipionCore: bool = typer.Option(
        True,
        "--install-scipion-core/--no-install-scipion-core",
        envvar="SCIPIONAPI_INSTALL_SCIPION_CORE",
        help="Install Scipion core packages if pyworkflow is not already available.",
        show_default=True,
    ),
    scipionCorePackages: str = typer.Option(
        "scipion-pyworkflow scipion-em scipion-app",
        "--scipion-core-packages",
        envvar="SCIPIONAPI_SCIPION_CORE_PACKAGES",
        help="Space-separated list of Scipion core packages to install.",
        show_default=True,
    ),
    verbose: bool = typer.Option(
        False,
        "--verbose",
        envvar="SCIPIONAPI_VERBOSE",
        help="Show every command output instead of the compact progress view.",
        show_default=True,
    ),
) -> None:
    # provisionOneShot
    adminPassword = _resolveAdminPassword(password, passwordEnv)

    provisionCommand(
        adminUser=user,
        adminEmail=email,
        adminPassword=adminPassword,
        webDist=webDist,
        apiMountPath=apiMountPath,
        apiBaseUrl=apiBaseUrl,
        runBootstrap=runBootstrap,
        envName=envName,
        pythonVersion=pythonVersion,
        installScipionCore=installScipionCore,
        scipionCorePackages=scipionCorePackages,
        apiPort=apiPort,
        verbose=verbose,
    )


@app.command(
    "update",
    help=(
        "Update an existing installation from ScipionAPI/ScipionWeb release ZIPs "
        "while preserving SCIPION_HOME, .env, projects, logs, and database data."
    ),
)
def update(
    version: str = typer.Option(
        "latest",
        "--version",
        envvar="SCIPIONAPI_UPDATE_VERSION",
        help="Target release tag such as v4.0.0. Use latest to resolve the newest release.",
        show_default=True,
    ),
    baseUrl: Optional[str] = typer.Option(
        None,
        "--base-url",
        envvar="SCIPIONAPI_UPDATE_BASE_URL",
        help="Base URL containing manifest.json and release ZIPs.",
        show_default=False,
    ),
    apiZipUrl: Optional[str] = typer.Option(
        None,
        "--api-zip-url",
        help="Explicit ScipionAPI ZIP URL. Overrides the URL resolved from version/base URL.",
        show_default=False,
    ),
    webZipUrl: Optional[str] = typer.Option(
        None,
        "--web-zip-url",
        help="Explicit ScipionWeb dist ZIP URL. Overrides the URL resolved from version/base URL.",
        show_default=False,
    ),
    apiOnly: bool = typer.Option(
        False,
        "--api-only",
        help="Update only the API source/package and migrations.",
        show_default=True,
    ),
    webOnly: bool = typer.Option(
        False,
        "--web-only",
        help="Update only the deployed web dist.",
        show_default=True,
    ),
    dryRun: bool = typer.Option(
        False,
        "--dry-run",
        help="Resolve the target release and print the update plan without changing files.",
        show_default=True,
    ),
    noRestart: bool = typer.Option(
        False,
        "--no-restart",
        help="Do not restart services after applying the update.",
        show_default=True,
    ),
    force: bool = typer.Option(
        False,
        "--force",
        help="Install even when this installation already has the published build.",
        show_default=True,
    ),
    verbose: bool = typer.Option(
        False,
        "--verbose",
        help="Show every command output instead of the compact progress view.",
        show_default=True,
    ),
    check: bool = typer.Option(
        False,
        "--check",
        help="Only say whether a newer build is published; change nothing.",
        show_default=True,
    ),
) -> None:
    # updateExistingInstallation
    if check:
        from scipionapi_cli.update import checkCommand

        checkCommand()
        return
    updateCommand(
        version=version,
        baseUrl=baseUrl,
        apiZipUrl=apiZipUrl,
        webZipUrl=webZipUrl,
        apiOnly=apiOnly,
        webOnly=webOnly,
        dryRun=dryRun,
        noRestart=noRestart,
        force=force,
        verbose=verbose,
    )


@app.command(
    "rollback",
    help=(
        "Go back to what an update replaced, from the backup it made: the API, the Scipion core and the web. "
        "The database stays as it is. The current state is backed up first, so it can be undone."
    ),
)
def rollback(
    backup: Optional[str] = typer.Option(
        None,
        "--backup",
        help="The backup to go back to (its name, or the start of it). Default: the newest.",
        show_default=False,
    ),
    listOnly: bool = typer.Option(False, "--list", help="Only list the backups.", show_default=True),
    yes: bool = typer.Option(False, "--yes", "-y", help="Do not ask for confirmation.", show_default=True),
    noRestart: bool = typer.Option(
        False, "--no-restart", help="Leave the services stopped afterwards.", show_default=True,
    ),
    verbose: bool = typer.Option(
        False, "--verbose", help="Show every command output instead of the compact progress view.",
        show_default=True,
    ),
) -> None:
    from scipionapi_cli.rollback import rollbackCommand

    rollbackCommand(backupName=backup, listOnly=listOnly, yes=yes, noRestart=noRestart, verbose=verbose)


@app.command(
    "release",
    help=(
            "Build paired ScipionAPI/ScipionWeb release archives locally "
            "and optionally publish them to the download server."
    ),
)
def release(
        upload: bool = typer.Option(
            False,
            "--upload",
            help=(
                    "Publish the release to the configured remote server "
                    "after building it, unless --no-build is used."
            ),
            show_default=True,
        ),
        buildArtifacts: bool = typer.Option(
            True,
            "--build/--no-build",
            help=(
                "Build fresh ScipionAPI and ScipionWeb release ZIPs first. "
                "Use --no-build only when uploading existing archives."
            ),
            show_default=True,
        ),
        version: Optional[str] = typer.Option(
            None,
            "--version",
            help=(
                    "Optional expected release version, for example v4.0.0. "
                    "The actual version is read from ScipionAPI and ScipionWeb."
            ),
            show_default=False,
        ),
        webRoot: Optional[str] = typer.Option(
            None,
            "--web-root",
            envvar="SCIPIONWEB_RELEASE_WEB_ROOT",
            help=(
                "Path to the ScipionWeb repository. "
                "Defaults to a ScipionWeb sibling of ScipionAPI."
            ),
            show_default=False,
        ),
        downloadsDir: str = typer.Option(
            ".",
            "--downloads-dir",
            help="Directory where the ScipionAPI and ScipionWeb release ZIPs are created or read.",
            show_default=True,
        ),
        apiFile: Optional[str] = typer.Option(
            None,
            "--api-file",
            help="Optional custom ScipionAPI ZIP path or filename.",
            show_default=False,
        ),
        webFile: Optional[str] = typer.Option(
            None,
            "--web-file",
            help="Optional custom ScipionWeb ZIP path or filename.",
            show_default=False,
        ),
        login: str = typer.Option(
            DEFAULT_RELEASE_LOGIN,
            "--login",
            envvar="SCIPIONWEB_RELEASE_LOGIN",
            help="SSH login used to publish release files.",
            show_default=True,
        ),
        remoteDir: str = typer.Option(
            DEFAULT_RELEASE_REMOTE_DIR,
            "--remote-dir",
            envvar="SCIPIONWEB_RELEASE_REMOTE_DIR",
            help="Remote directory corresponding to the public ScipionWeb download URL.",
            show_default=True,
        ),
        baseUrl: str = typer.Option(
            DEFAULT_RELEASE_BASE_URL,
            "--base-url",
            envvar="SCIPIONWEB_RELEASE_BASE_URL",
            help="Public HTTP base URL used to verify the published manifest.",
            show_default=True,
        ),
        setLatest: bool = typer.Option(
            True,
            "--latest/--no-latest",
            help="Update manifest.json latest to this release.",
            show_default=True,
        ),
        dryRun: bool = typer.Option(
            False,
            "--dry-run",
            help="Resolve and validate the release plan without uploading files.",
            show_default=True,
        ),
        yes: bool = typer.Option(
            False,
            "--yes",
            "-y",
            help="Upload without interactive confirmation.",
            show_default=True,
        ),
        force: bool = typer.Option(
            False,
            "--force",
            help="Intentionally replace an already-published release version.",
            show_default=True,
        ),
        toCnb: bool = typer.Option(
            True,
            "--cnb/--no-cnb",
            help="Publish on the CNB download server.",
            show_default=True,
        ),
        toGithub: bool = typer.Option(
            True,
            "--github/--no-github",
            help="Publish on GitHub too (needs GITHUB_TOKEN). Installs and updates look there first.",
            show_default=True,
        ),
        githubRepo: str = typer.Option(
            DEFAULT_GITHUB_REPO,
            "--github-repo",
            envvar="SCIPIONWEB_GITHUB_REPO",
            help="GitHub repository whose releases hold ScipionWeb.",
            show_default=True,
        ),
        prerelease: bool = typer.Option(
            True,
            "--prerelease/--official",
            help="Mark the GitHub release as a test release (pre-release) or as an official one.",
            show_default=True,
        ),
    ) -> None:
    if not buildArtifacts and not upload:
        raise typer.BadParameter(
            "--no-build requires --upload because there would be no release action.",
            param_hint="--no-build",
        )

    releaseCommand(
        upload=upload,
        buildArtifacts=buildArtifacts,
        version=version,
        webRoot=webRoot,
        downloadsDir=downloadsDir,
        apiFile=apiFile,
        webFile=webFile,
        login=login,
        remoteDir=remoteDir,
        baseUrl=baseUrl,
        setLatest=setLatest,
        dryRun=dryRun,
        yes=yes,
        force=force,
        toCnb=toCnb,
        toGithub=toGithub,
        githubRepo=githubRepo,
        prerelease=prerelease,
    )


_ROLE_HELP = (
    "Which services to manage on this node: 'all' (default, single-node), "
    "'api', 'plugins' (plugin Celery worker), or 'protocols' (protocol Celery worker). "
    "Use a non-'all' role to run only part of the stack on a given node in a multi-node deployment."
)

_QUEUE_HELP = (
    "Name of the Celery queue the protocol worker listens on (default: 'protocols'). "
    "Set this on a dedicated node (e.g. --queue protocols-gpu) and map protocol hosts to "
    "that same queue name in scipion_home/config/celery_queue_routing.json so only matching "
    "protocols are dispatched to it. For the setting to also apply to worker restarts "
    "triggered from the web UI, set PROTOCOLS_CELERY_QUEUE in the node's .env instead."
)


@app.command(
    "start",
    help="Start uvicorn and the celery worker(s) as detached processes using PID files under .run/.",
)
def start(
    role: str = typer.Option(
        "all",
        "--role",
        help=_ROLE_HELP,
        show_default=True,
    ),
    queue: Optional[str] = typer.Option(
        None,
        "--queue",
        help=_QUEUE_HELP,
    ),
) -> None:
    # startRuntimeServices
    startCommand(_validateRole(role), queue=queue)


@app.command(
    "stop",
    help="Stop uvicorn and the celery worker(s) using the PID files stored under .run/.",
)
def stop(
    role: str = typer.Option(
        "all",
        "--role",
        help=_ROLE_HELP,
        show_default=True,
    ),
) -> None:
    # stopRuntimeServices
    stopCommand(_validateRole(role))


@app.command(
    "restart",
    help="Restart uvicorn and the celery worker(s).",
)
def restart(
    role: str = typer.Option(
        "all",
        "--role",
        help=_ROLE_HELP,
        show_default=True,
    ),
    queue: Optional[str] = typer.Option(
        None,
        "--queue",
        help=_QUEUE_HELP,
    ),
) -> None:
    # restartRuntimeServices
    restartCommand(_validateRole(role), queue=queue)


@app.command(
    "status",
    help="Show runtime status for uvicorn and the celery worker(s), including health checks and log locations.",
)
def status(
    role: str = typer.Option(
        "all",
        "--role",
        help=_ROLE_HELP,
        show_default=True,
    ),
    queue: Optional[str] = typer.Option(
        None,
        "--queue",
        help=_QUEUE_HELP,
    ),
    verbose: bool = typer.Option(
        False,
        "--verbose",
        "-v",
        help="Show each service in detail (pids, files, health checks).",
    ),
) -> None:
    # showRuntimeStatus
    statusCommand(_validateRole(role), queue=queue, verbose=verbose)


@app.command(
    "logs",
    help="Follow the application and celery log files.",
)
def logs(
    role: str = typer.Option(
        "all",
        "--role",
        help=_ROLE_HELP,
        show_default=True,
    ),
) -> None:
    # followRuntimeLogs
    logsCommand(_validateRole(role))


@app.command(
    "doctor",
    help="Run read-only diagnostics for the repository, environment, database, broker, imports, and runtime services.",
)
def doctor(
    strict: bool = typer.Option(
        False,
        "--strict/--no-strict",
        help="Exit with code 1 when failures are detected.",
        show_default=True,
    ),
    full: bool = typer.Option(
        True,
        "--full/--quick",
        help="Run heavier checks such as importing the FastAPI app and checking Alembic.",
        show_default=True,
    ),
    showAll: bool = typer.Option(
        False,
        "--all",
        help="List every check with its details (by default only what is not OK is listed).",
    ),
    fix: bool = typer.Option(
        False,
        "--fix",
        help="Repair what can be repaired here (missing folders, pid files left behind, Scipion's config files "
             "and Java), after saying what it will do; then check again.",
    ),
    yes: bool = typer.Option(
        False,
        "--yes",
        "-y",
        help="With --fix: do not ask before repairing.",
    ),
) -> None:
    # runDoctorDiagnostics
    doctorCommand(strict=strict, full=full, showAll=showAll, fix=fix, yes=yes)


@app.command(
    "uninstall",
    help=(
        "Remove ScipionWeb/ScipionAPI runtime resources: services, database, "
        "web dist and optionally SCIPION_HOME. Use the wrapper for --full."
    ),
)
def uninstall(
    yes: bool = typer.Option(
        False,
        "--yes",
        "-y",
        help="Run without interactive confirmation.",
        show_default=True,
    ),
    dryRun: bool = typer.Option(
        False,
        "--dry-run",
        help="Print the cleanup plan without removing anything.",
        show_default=True,
    ),
    keepDatabase: bool = typer.Option(
        False,
        "--keep-database",
        help="Do not drop the configured PostgreSQL database.",
        show_default=True,
    ),
    keepDatabaseRole: bool = typer.Option(
        False,
        "--keep-database-role",
        help="Drop the database but keep the configured role.",
        show_default=True,
    ),
    keepWebDist: bool = typer.Option(
        False,
        "--keep-web-dist",
        help="Do not remove the deployed web dist directory.",
        show_default=True,
    ),
    removeScipionHome: bool = typer.Option(
        False,
        "--remove-scipion-home",
        help="Remove SCIPION_HOME after stopping services and cleaning the database.",
        show_default=True,
    ),
    full: bool = typer.Option(
        False,
        "--full",
        help=(
            "Completely remove a guided installation. Only available through "
            "./scripts/scipionapi, which can act from outside the conda env."
        ),
        show_default=True,
    ),
    removeCondaEnv: bool = typer.Option(
        False,
        "--remove-conda-env",
        help=(
            "Remove the conda env. Only available through ./scripts/scipionapi, "
            "which can act from outside the conda env."
        ),
        show_default=True,
    ),
) -> None:
    # rejectStepsThisProcessCannotPerform
    #
    # Removing the conda env, or the installation root that contains it,
    # cannot be done from inside that env: this very interpreter lives
    # there. The wrapper runs the Python cleanup first and only then
    # removes them, from outside. Say so rather than half-finishing.
    unsupported = [
        name
        for name, requested in (("--full", full),
                                ("--remove-conda-env", removeCondaEnv))
        if requested
    ]

    if unsupported:
        raise typer.BadParameter(
            "%s cannot run from inside the conda env. Use: "
            "./scripts/scipionapi uninstall %s"
            % (" and ".join(unsupported), " ".join(unsupported))
        )

    # runWebUninstall
    uninstallWebCommand(
        yes=yes,
        dryRun=dryRun,
        keepDatabase=keepDatabase,
        keepDatabaseRole=keepDatabaseRole,
        keepWebDist=keepWebDist,
        removeScipionHome=removeScipionHome,
        keepCondaEnv=True,
    )


@app.command(
    "version",
    help="Show the installed Scipion API CLI version.",
)
def version() -> None:
    # showCliVersion
    typer.echo(f"scipionapi {CLI_VERSION}")


if __name__ == "__main__":
    app()


@app.command(
    "import-emhub",
    help="Import EMhub's users, PIs' labs, resources and bookings (and, with --with-sessions, its sessions as "
         "history) from a copy of its SQLite database. Only shows what it would do unless --apply is given.",
)
def importEmhub(
    database: Path = typer.Argument(..., help="A copy of EMhub's SQLite database (opened read only)."),
    apply: bool = typer.Option(False, "--apply", help="Write it (in one transaction); without it nothing changes."),
    withSessions: bool = typer.Option(False, "--with-sessions", help="Also its sessions, archived, as history."),
    since: Optional[str] = typer.Option(None, "--since", help="Only bookings ending on or after this day (YYYY-MM-DD)."),
    details: bool = typer.Option(False, "--details", help="List what was left out and why, and EMhub's staff."),
) -> None:
    """The import runs against this installation's database (its .env)."""
    import datetime as _datetime

    from scipionapi_cli.runtime import _loadEnv

    _loadEnv(Path(__file__).resolve().parents[1])
    from app.backend.database import getMapper
    from app.backend.importers import emhub
    from app.backend.mapper.import_mapper import ImportPostgresqlMapper

    sinceDay = _datetime.date.fromisoformat(since) if since else None
    data = emhub.readEmhub(str(database))
    mapper = getMapper()
    try:
        if apply:
            report = emhub.apply(data, mapper.db, withSessions=withSessions, since=sinceDay)
        else:
            report = emhub.plan(data, ImportPostgresqlMapper(mapper.db), withSessions=withSessions, since=sinceDay)
            mapper.db.rollback()
    finally:
        mapper.db.close()
    typer.echo(("Imported" if apply else "Would import (nothing written; --apply to do it)") + ":")
    for kind, counts in emhub.summary(report).items():
        typer.echo("  %-10s %s" % (kind, ", ".join("%s %d" % item for item in sorted(counts.items())) or "none"))
    typer.echo("  counted only (not imported): %s" % ", ".join("%s %d" % item for item in report["countedOnly"].items()))
    typer.echo("  EMhub staff to give roles to by hand: %d" % len(report["staffRoles"]))
    if details:
        for entry in report["skipped"]:
            typer.echo("  left out %s %s: %s" % (entry["kind"], entry["id"], entry["why"]))
        for entry in report["staffRoles"]:
            typer.echo("  staff %s: %s" % (entry["email"], ", ".join(entry["roles"])))

