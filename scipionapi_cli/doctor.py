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
import importlib.metadata
import json
import os
import re
import shutil
import socket
import sys
import time
from pathlib import Path

from typing import Any, Dict, List, Optional, Tuple
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import urlopen

from scipionapi_cli.envfile import exportEnvToOs, readEnvFile
from scipionapi_cli import doctor_fix, nodes
from scipionapi_cli.shell import resolveRepoRoot, runCmd
from configparser import RawConfigParser
from scipionapi_cli.bootstrap import _parseJavaMajorVersion


try:
    from rich.console import Console
    from rich.panel import Panel
    from rich.table import Table
    from rich.text import Text

    _HAS_RICH = True
    _console = Console()
except Exception:
    _HAS_RICH = False
    _console = None


StatusRow = Tuple[str, str, str]
_GIB = 1024 ** 3


def _printPanel(title: str, body: str = "") -> None:
    # Print a panel with optional fallback.
    if _HAS_RICH:
        _console.print(Panel.fit(body or "", title=title, border_style="cyan"))
    else:
        print(f"\n== {title} ==", flush=True)
        if body:
            print(body, flush=True)


def _statusStyle(status: str) -> str:
    # Return rich style for a doctor status value.
    value = (status or "").upper()
    if value == "OK":
        return "bold green"
    if value == "WARN":
        return "bold yellow"
    if value == "FAIL":
        return "bold red"
    return "bold cyan"


def _printRows(rows: List[StatusRow]) -> None:
    # Print doctor check rows.
    if _HAS_RICH:
        table = Table(title="Doctor checks", show_header=True, header_style="bold magenta")
        table.add_column("Check", style="bold white", no_wrap=True)
        table.add_column("Status", no_wrap=True)
        table.add_column("Details", style="white")

        for name, status, detail in rows:
            table.add_row(name, Text(status, style=_statusStyle(status)), detail)

        _console.print(table)
        return

    print("\nDoctor checks:", flush=True)
    for name, status, detail in rows:
        print(f"  [{status}] {name}: {detail}", flush=True)


def _ok(name: str, detail: str) -> StatusRow:
    return name, "OK", detail


def _warn(name: str, detail: str) -> StatusRow:
    return name, "WARN", detail


def _fail(name: str, detail: str) -> StatusRow:
    return name, "FAIL", detail


def _pathExists(path: Path, label: str, required: bool = True) -> StatusRow:
    # Check whether a path exists.
    if path.exists():
        return _ok(label, str(path))

    if required:
        return _fail(label, f"Missing: {path}")

    return _warn(label, f"Not found: {path}")


def _commandExists(command: str) -> bool:
    # Check whether a command exists in PATH.
    for item in os.environ.get("PATH", "").split(os.pathsep):
        if not item:
            continue
        candidate = Path(item) / command
        if candidate.exists() and os.access(str(candidate), os.X_OK):
            return True
    return False


def _checkCommand(command: str, label: Optional[str] = None, required: bool = True) -> StatusRow:
    # Check command availability.
    displayName = label or command
    if _commandExists(command):
        return _ok(displayName, f"Command found: {command}")

    if required:
        return _fail(displayName, f"Command not found: {command}")

    return _warn(displayName, f"Command not found: {command}")


def _resolveScipionHome(repoRoot: Path, defaultEnv: Dict[str, str]) -> Path:
    # Resolve SCIPION_HOME like install/provision.
    configured = os.environ.get("SCIPION_HOME") or defaultEnv.get("SCIPION_HOME")
    if configured:
        return Path(configured).expanduser().resolve()
    return (repoRoot / "scipion_home").resolve()


def _loadDoctorEnv(repoRoot: Path) -> Tuple[Path, Path, Dict[str, str]]:
    # Resolve env file and load it into os.environ.
    defaultHome = (repoRoot / "scipion_home").resolve()
    defaultEnvPath = defaultHome / ".env"
    defaultEnv = readEnvFile(defaultEnvPath)

    scipionHome = _resolveScipionHome(repoRoot, defaultEnv)
    envPath = scipionHome / ".env"

    if envPath.exists():
        exportEnvToOs(envPath)
        # On a compute node, its own profile over the shared .env
        env = nodes.applyProfile(readEnvFile(envPath), scipionHome)
    else:
        env = {}

    return scipionHome, envPath, env


def _checkPythonVersion() -> StatusRow:
    # Check Python version used by the CLI.
    versionText = ".".join(str(part) for part in sys.version_info[:3])

    from scipionapi_cli.version import DEFAULT_PYTHON_VERSION, SUPPORTED_PYTHON

    lowest, highest = SUPPORTED_PYTHON
    current = sys.version_info[:2]
    if current < lowest:
        return _fail("Python", f"Python {versionText}; Python {lowest[0]}.{lowest[1]} or newer is required")
    if current > highest:
        return _warn("Python", f"Python {versionText}; tested up to Python {highest[0]}.{highest[1]}")
    if ".".join(map(str, current)) != DEFAULT_PYTHON_VERSION:
        return _ok("Python", f"Python {versionText} (supported; new installations use {DEFAULT_PYTHON_VERSION})")
    return _ok("Python", f"Python {versionText}")


def _checkScipionCoreVersions() -> StatusRow:
    # Report installed Scipion core distribution versions.
    packages = [
        ("ScipionAPI", "scipionapi"),
        ("scipion-pyworkflow", "scipion-pyworkflow"),
        ("scipion-em", "scipion-em"),
        ("scipion-app", "scipion-app"),
    ]

    versions = []
    missing = []

    for label, distributionName in packages:
        try:
            packageVersion = importlib.metadata.version(distributionName)
        except importlib.metadata.PackageNotFoundError:
            missing.append(label)
            continue
        except Exception as exc:
            return _fail(
                "Scipion core",
                f"Could not read {label} version: {exc}",
            )

        versions.append(f"{label} {packageVersion}")

    detail = " · ".join(versions)

    if missing:
        missingDetail = ", ".join(missing)
        if detail:
            detail += f" · missing: {missingDetail}"
        else:
            detail = f"Missing: {missingDetail}"

        return _fail("Scipion core", detail)

    return _ok("Scipion core", detail)


def _resolveCondaExe(env: Dict[str, str]) -> str:
    # Resolve conda executable from env or PATH.
    candidates = [
        (os.environ.get("SCIPIONAPI_CONDA_EXE") or "").strip(),
        (os.environ.get("CONDA_EXE") or "").strip(),
        (env.get("CONDA_EXE") or "").strip(),
        "conda",
    ]

    for candidate in candidates:
        if not candidate:
            continue

        try:
            proc = runCmd([candidate, "--version"], capture=True, timeout=5)
        except Exception:
            continue

        if proc.returncode == 0:
            return candidate

    return ""


def _checkConda(env: Dict[str, str]) -> List[StatusRow]:
    # Check conda executable and target environment.
    rows: List[StatusRow] = []

    condaExe = _resolveCondaExe(env)
    if not condaExe:
        rows.append(_fail("Conda", "conda executable not found"))
        return rows

    rows.append(_ok("Conda", f"Executable OK: {condaExe}"))

    envName = (
        os.environ.get("SCIPIONAPI_CONDA_ENV")
        or os.environ.get("SCIPIONAPI_ENV_NAME")
        or "scipion4Web"
    )

    proc = runCmd([condaExe, "env", "list"], capture=True, timeout=10)
    output = (proc.stdout or "") + "\n" + (proc.stderr or "")

    if proc.returncode != 0:
        rows.append(_warn("Conda env list", output.strip() or "Failed to list conda envs"))
        return rows

    found = False
    for line in output.splitlines():
        parts = line.strip().split()
        if not parts:
            continue
        if parts[0] == envName:
            found = True
            break

    if found:
        rows.append(_ok("Conda env", f"Found target env: {envName}"))
    else:
        rows.append(_warn("Conda env", f"Target env not found in conda list: {envName}"))

    activeEnv = os.environ.get("CONDA_DEFAULT_ENV") or ""
    if activeEnv:
        if activeEnv == envName:
            rows.append(_ok("Active conda env", activeEnv))
        else:
            rows.append(_warn("Active conda env", f"{activeEnv}; expected {envName}"))
    else:
        rows.append(_warn("Active conda env", "CONDA_DEFAULT_ENV is not set"))

    return rows


def _checkImport(moduleName: str, label: Optional[str] = None, required: bool = True) -> StatusRow:
    # Check whether a Python module can be imported.
    displayName = label or f"Import {moduleName}"

    try:
        __import__(moduleName)
        return _ok(displayName, f"Imported {moduleName}")
    except Exception as exc:
        if required:
            return _fail(displayName, str(exc))
        return _warn(displayName, str(exc))


def _tcpReachable(host: str, port: str, timeoutSec: float = 2.0) -> bool:
    # Check TCP connectivity.
    try:
        targetHost = (host or "").strip()
        if targetHost in ("", "0.0.0.0", "::"):
            targetHost = "127.0.0.1"

        targetPort = int(str(port).strip())

        with socket.create_connection((targetHost, targetPort), timeout=timeoutSec):
            return True
    except Exception:
        return False


def _checkTcp(host: str, port: str, label: str, required: bool = False) -> StatusRow:
    # Check whether a TCP endpoint is reachable.
    if _tcpReachable(host, port):
        return _ok(label, f"Reachable at {host}:{port}")

    detail = f"Not reachable at {host}:{port}"
    if required:
        return _fail(label, detail)
    return _warn(label, detail)


def _checkApiHealth(env: Dict[str, str]) -> StatusRow:
    # Check the actual ScipionAPI health endpoint.
    host = (env.get("API_HOST") or "0.0.0.0").strip()
    port = (env.get("API_PORT") or "8080").strip()
    targetHost = "127.0.0.1" if host in ("", "0.0.0.0", "::") else host
    url = f"http://{targetHost}:{port}/health"

    try:
        with urlopen(url, timeout=2.0) as response:
            status = int(getattr(response, "status", None) or response.getcode())
            body = response.read().decode("utf-8", errors="replace")
    except HTTPError as exc:
        return _fail("API health", f"{url} returned HTTP {exc.code}")
    except URLError as exc:
        return _warn("API health", f"Unavailable at {url}: {exc.reason}")
    except Exception as exc:
        return _fail("API health", f"Failed to check {url}: {exc}")

    if status < 200 or status >= 300:
        return _fail("API health", f"{url} returned HTTP {status}")

    try:
        payload = json.loads(body)
    except Exception as exc:
        return _fail("API health", f"Invalid JSON from {url}: {exc}")

    if not isinstance(payload, dict) or payload.get("status") != "ok":
        return _fail("API health", f"Unexpected payload from {url}")

    mode = payload.get("mode")
    detail = f"Healthy at {url}"
    if mode:
        detail += f" · mode={mode}"

    return _ok("API health", detail)


def _checkRequiredEnv(env: Dict[str, str], keys: List[str]) -> List[StatusRow]:
    # Check required .env keys.
    rows: List[StatusRow] = []

    for key in keys:
        value = (env.get(key) or "").strip()
        if value:
            rows.append(_ok(f"Env {key}", "Configured"))
        else:
            rows.append(_fail(f"Env {key}", "Missing or empty"))

    return rows


def _checkOptionalEnv(env: Dict[str, str], keys: List[str]) -> List[StatusRow]:
    # Check optional .env keys.
    rows: List[StatusRow] = []

    for key in keys:
        value = (env.get(key) or "").strip()
        if value:
            rows.append(_ok(f"Env {key}", "Configured"))
        else:
            rows.append(_warn(f"Env {key}", "Not configured"))

    return rows


def _checkPostgres(env: Dict[str, str]) -> List[StatusRow]:
    # Check PostgreSQL connectivity, server identity, and latency.
    databaseUrl = (env.get("DATABASE_URL") or "").strip()

    if not databaseUrl:
        return [_fail("PostgreSQL", "DATABASE_URL is missing")]

    try:
        import psycopg2
    except Exception as exc:
        return [_fail("PostgreSQL", f"psycopg2 import failed: {exc}")]

    conn = None
    cur = None

    try:
        connectStart = time.perf_counter()
        conn = psycopg2.connect(databaseUrl, connect_timeout=3)
        connectMs = (time.perf_counter() - connectStart) * 1000.0

        cur = conn.cursor()

        queryStart = time.perf_counter()
        cur.execute(
            "SELECT current_database(), current_user, current_setting('server_version')"
        )
        databaseName, databaseUser, serverVersion = cur.fetchone()
        queryMs = (time.perf_counter() - queryStart) * 1000.0

        rows = [
            _ok(
                "PostgreSQL",
                f"PostgreSQL {serverVersion} · database={databaseName} · user={databaseUser}",
            )
        ]

        detail = f"connect={connectMs:.1f} ms · query={queryMs:.1f} ms"

        if connectMs >= 500.0 or queryMs >= 100.0:
            rows.append(_warn("PostgreSQL latency", detail))
        else:
            rows.append(_ok("PostgreSQL latency", detail))

        return rows

    except Exception as exc:
        return [_fail("PostgreSQL", str(exc))]

    finally:
        if cur is not None:
            try:
                cur.close()
            except Exception:
                pass

        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _checkValkey(env: Dict[str, str]) -> List[StatusRow]:
    # Check Valkey using the Redis-compatible protocol and measure PING latency.
    brokerUrl = (env.get("BROKER_URL") or "").strip()

    if not brokerUrl:
        return [_warn("Valkey", "BROKER_URL is missing")]

    parsed = urlparse(brokerUrl)

    if parsed.scheme not in ("redis", "rediss"):
        return [
            _warn(
                "Valkey",
                f"Unsupported broker scheme: {parsed.scheme}",
            )
        ]

    try:
        import redis
    except Exception as exc:
        return [_fail("Valkey", f"redis-py import failed: {exc}")]

    client = None

    try:
        client = redis.Redis.from_url(
            brokerUrl,
            socket_connect_timeout=3,
            socket_timeout=3,
            decode_responses=True,
        )

        pingStart = time.perf_counter()
        pong = client.ping()
        pingMs = (time.perf_counter() - pingStart) * 1000.0

        if not pong:
            return [_fail("Valkey", "PING did not return PONG")]

        serverInfo = client.info(section="server")

        serverName = str(
            serverInfo.get("server_name")
            or "Valkey/Redis"
        ).strip()

        serverVersion = str(
            serverInfo.get("valkey_version")
            or serverInfo.get("redis_version")
            or ""
        ).strip()

        host = parsed.hostname or "localhost"
        port = parsed.port or 6379

        versionDetail = (
            f"{serverName} {serverVersion}"
            if serverVersion
            else serverName
        )

        rows = [
            _ok(
                "Valkey",
                f"PONG · {versionDetail} · {host}:{port}",
            )
        ]

        detail = f"PING={pingMs:.1f} ms"

        if pingMs >= 100.0:
            rows.append(_warn("Valkey latency", detail))
        else:
            rows.append(_ok("Valkey latency", detail))

        return rows

    except Exception as exc:
        return [_fail("Valkey", str(exc))]

    finally:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass


def _checkAlembic(repoRoot: Path) -> StatusRow:
    # Check Alembic current revision.
    try:
        proc = runCmd(
            ["alembic", "current"],
            cwd=repoRoot,
            capture=True,
            timeout=10,
        )
    except Exception as exc:
        return _fail("Alembic", str(exc))

    output = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
    # Alembic's own INFO lines say nothing about the database
    output = "\n".join(line for line in output.splitlines()
                       if line.strip() and not line.lstrip().startswith("INFO")).strip()

    if proc.returncode == 0:
        if output and "(head)" not in output:
            return _warn("Alembic", "%s · the database is not at the latest migration: run alembic upgrade head"
                         % output)
        return _ok("Alembic", output or "current revision available")

    return _fail("Alembic", output or "alembic current failed")


def _readPidSafe(path: Path) -> Optional[int]:
    # Read PID file safely.
    try:
        return int(path.read_text(encoding="utf-8").strip())
    except Exception:
        return None


def _isProcessAlive(pid: int) -> bool:
    # Check process existence.
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:
        return False


def _checkPidFile(path: Path, label: str) -> StatusRow:
    # Check runtime PID file.
    if not path.exists():
        return _warn(label, f"PID file not found: {path}")

    pid = _readPidSafe(path)
    if pid is None:
        return _fail(label, f"Invalid PID file: {path}")

    if _isProcessAlive(pid):
        return _ok(label, f"Running with pid={pid}")

    return _warn(label, f"Stale PID file: {path} pid={pid}")


def _checkRevisionFile(scipionHome: Path, fileName: str, label: str) -> StatusRow:
    # Check a persisted runtime revision.
    path = scipionHome / fileName

    if not path.exists():
        return _ok(label, f"0 · not initialized · {path}")

    try:
        raw = path.read_text(encoding="utf-8").strip()
        revision = int(raw or "0")
    except Exception as exc:
        return _fail(label, f"Invalid revision file {path}: {exc}")

    if revision < 0:
        return _fail(label, f"Invalid negative revision {revision} · {path}")

    return _ok(label, f"{revision} · {path}")


def _checkRuntimeRevisions(scipionHome: Path) -> List[StatusRow]:
    # Check revisions shared across backend and workers.
    return [
        _checkRevisionFile(scipionHome, ".environment_revision", "Environment revision"),
        _checkRevisionFile(scipionHome, ".plugins_revision", "Plugins revision"),
    ]


def _checkRuntimeOverrides(scipionHome: Path) -> StatusRow:
    # Check ScipionWeb runtime overrides without exposing their values.
    path = scipionHome / "config" / "scipionweb_environment.json"

    if not path.exists():
        return _ok("Runtime overrides", f"None configured · {path}")

    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        return _fail("Runtime overrides", f"Invalid JSON {path}: {exc}")

    if not isinstance(raw, dict):
        return _fail("Runtime overrides", f"Expected JSON object · {path}")

    validNames = [str(name).strip() for name in raw if str(name).strip()]
    ignoredCount = len(raw) - len(validNames)

    if ignoredCount:
        return _warn(
            "Runtime overrides",
            f"{len(validNames)} configured · {ignoredCount} invalid name(s) ignored · {path}",
        )

    return _ok("Runtime overrides", f"{len(validNames)} configured · {path}")


def _checkWebDist(env: Dict[str, str]) -> StatusRow:
    # Check integrated web dist when enabled.
    serveWeb = (env.get("SERVE_WEB") or "").strip() == "1"
    if not serveWeb:
        return _warn("Web dist", "SERVE_WEB is disabled")

    webDist = (env.get("WEB_DIST_PATH") or "").strip()
    if not webDist:
        return _fail("Web dist", "SERVE_WEB=1 but WEB_DIST_PATH is missing")

    path = Path(webDist).expanduser()
    if not path.exists():
        return _fail("Web dist", f"WEB_DIST_PATH does not exist: {path}")

    if not (path / "index.html").exists():
        return _fail("Web dist", f"index.html not found in {path}")

    return _ok("Web dist", str(path))


def _checkScipionConfig(scipionHome: Path) -> List[StatusRow]:
    # Check Scipion config files.
    configDir = scipionHome / "config"
    return [
        _pathExists(configDir / "scipion.conf", "scipion.conf", required=True),
        _pathExists(configDir / "hosts.conf", "hosts.conf", required=True),
    ]


def _readScipionJavaHome(scipionHome: Path) -> str:
    # readScipionJavaHome
    configPath = scipionHome / "config" / "scipion.conf"

    if not configPath.exists():
        return ""

    parser = RawConfigParser()
    parser.optionxform = str

    try:
        parser.read(configPath, encoding="utf-8")
        return parser.get(
            "PYWORKFLOW",
            "SCIPION_JAVA_HOME",
            fallback="",
        ).strip()
    except Exception:
        return ""


def _checkJavaRuntime(scipionHome: Path) -> StatusRow:
    # checkJavaRuntime
    javaHome = _readScipionJavaHome(scipionHome)

    if not javaHome:
        return _fail(
            "Java runtime",
            "SCIPION_JAVA_HOME is not configured in scipion.conf",
        )

    javaHomePath = Path(
        os.path.expandvars(
            os.path.expanduser(javaHome)
        )
    )

    javaBin = javaHomePath / "bin" / "java"

    if not javaBin.is_file():
        return _fail(
            "Java runtime",
            f"Java executable not found: {javaBin}",
        )

    try:
        proc = runCmd(
            [str(javaBin), "-version"],
            capture=True,
            timeout=10,
        )
    except Exception as exc:
        return _fail("Java runtime", str(exc))

    output = (
        (proc.stdout or "")
        + "\n"
        + (proc.stderr or "")
    ).strip()

    if proc.returncode != 0:
        return _fail(
            "Java runtime",
            output or f"Failed to run {javaBin}",
        )

    javaVersion = _parseJavaMajorVersion(output)

    if javaVersion is None:
        return _fail(
            "Java runtime",
            f"Could not determine Java version from: {javaBin}",
        )

    if javaVersion < 21:
        return _fail(
            "Java runtime",
            f"Java {javaVersion} detected; Java 21+ is required",
        )

    return _ok(
        "Java runtime",
        f"Java {javaVersion} · {javaBin}",
    )


def _hasNvidiaDisplayDevice() -> Optional[bool]:
    # Detect NVIDIA display hardware independently from the NVIDIA driver.
    pciRoot = Path("/sys/bus/pci/devices")

    if not pciRoot.is_dir():
        return None

    try:
        devices = list(pciRoot.iterdir())
    except OSError:
        return None

    for devicePath in devices:
        try:
            vendor = (devicePath / "vendor").read_text(encoding="utf-8").strip().lower()
            deviceClass = (devicePath / "class").read_text(encoding="utf-8").strip().lower()
        except OSError:
            continue

        if vendor == "0x10de" and deviceClass.startswith("0x03"):
            return True

    return False

_XPRA_WEB_PAGES = (Path("/usr/share/xpra/www"), Path("/usr/local/share/xpra/www"))


def _checkHostQueues(scipionHome: Path) -> StatusRow:
    # Whether hosts.conf matches the scheduler of this server (Settings → Host → Detect sets it up)
    try:
        from app.backend.api.services.host_detection_service import checkHostsConf

        result = checkHostsConf(scipionHome / "config" / "hosts.conf")
    except Exception as exc:  # noqa: BLE001 - shown as it is
        return _warn("Queues", f"Could not be checked: {exc}")
    return _ok("Queues", result["detail"]) if result["status"] == "ok" else _warn("Queues", result["detail"])


def _checkRemoteViewers() -> StatusRow:
    # Optional: Xpra and its web page show desktop viewers (opened on this machine) in the users' browsers.
    label = "Viewers in the browser"
    executable = shutil.which("xpra")
    if not executable:
        return _warn(label, "Optional, off: Xpra is not installed, so desktop viewers open on this machine's "
                            "screen. See the docs: Installation > Desktop Viewers in the Browser")
    if not any((path / "index.html").is_file() for path in _XPRA_WEB_PAGES):
        return _warn(label, "Xpra is installed without its web page: install the xpra-html5 package")
    version = ""
    try:
        import subprocess
        proc = subprocess.run([executable, "--version"], capture_output=True, text=True, timeout=15)
        version = (proc.stdout or "").strip().splitlines()[0] if proc.returncode == 0 and proc.stdout else ""
    except Exception:
        pass
    return _ok(label, f"On: {version or executable}")


def _checkNvidiaRuntime() -> List[StatusRow]:
    # Check NVIDIA hardware, driver, and CUDA capability exposed by the driver.
    rows: List[StatusRow] = []
    hardwareDetected = _hasNvidiaDisplayDevice()
    executable = shutil.which("nvidia-smi")

    if not executable:
        if hardwareDetected is True:
            rows.append(_ok("NVIDIA GPU", "NVIDIA display device detected through PCI"))
            rows.append(_fail("NVIDIA driver", "GPU detected but nvidia-smi was not found in PATH"))
        elif hardwareDetected is False:
            rows.append(_warn("NVIDIA GPU", "No NVIDIA display device detected"))
            rows.append(_warn("NVIDIA driver", "nvidia-smi not found in PATH"))
        else:
            rows.append(_warn("NVIDIA GPU", "Could not determine whether NVIDIA hardware is present"))
            rows.append(_warn("NVIDIA driver", "nvidia-smi not found in PATH"))

        rows.append(_warn("CUDA driver capability", "Unavailable because nvidia-smi is not available"))
        return rows

    try:
        proc = runCmd(
            [
                executable,
                "--query-gpu=index,name,memory.total,driver_version",
                "--format=csv,noheader,nounits",
            ],
            capture=True,
            timeout=5,
        )
    except Exception as exc:
        status = _fail if hardwareDetected is True else _warn
        rows.append(status("NVIDIA driver", f"Failed to execute {executable}: {exc}"))
        rows.append(_warn("NVIDIA GPU", "GPU inventory unavailable because nvidia-smi failed"))
        rows.append(_warn("CUDA driver capability", "Unavailable because nvidia-smi failed"))
        return rows

    if proc.returncode != 0:
        output = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
        status = _fail if hardwareDetected is True else _warn
        rows.append(status("NVIDIA driver", output or "nvidia-smi failed"))
        rows.append(_warn("NVIDIA GPU", "GPU inventory unavailable because nvidia-smi failed"))
        rows.append(_warn("CUDA driver capability", "Unavailable because nvidia-smi failed"))
        return rows

    gpus = []
    driverVersions = set()

    for line in (proc.stdout or "").splitlines():
        parts = [part.strip() for part in line.split(",", 3)]

        if len(parts) != 4:
            continue

        try:
            gpuIndex = int(parts[0])
        except ValueError:
            continue

        try:
            memoryMiB = int(float(parts[2]))
        except ValueError:
            memoryMiB = None

        driverVersion = parts[3]
        if driverVersion:
            driverVersions.add(driverVersion)

        gpus.append(
            {
                "index": gpuIndex,
                "name": parts[1],
                "memoryMiB": memoryMiB,
            }
        )

    if gpus:
        descriptions = []

        for gpu in gpus[:4]:
            detail = f"{gpu['index']}: {gpu['name']}"

            if gpu["memoryMiB"] is not None:
                detail += f" ({gpu['memoryMiB']} MiB)"

            descriptions.append(detail)

        if len(gpus) > 4:
            descriptions.append(f"+{len(gpus) - 4} more")

        rows.append(_ok("NVIDIA GPU", f"{len(gpus)} device(s) · {'; '.join(descriptions)}"))
    else:
        rows.append(_warn("NVIDIA GPU", "nvidia-smi returned no GPU devices"))

    if driverVersions:
        rows.append(_ok("NVIDIA driver", f"{', '.join(sorted(driverVersions))} · {executable}"))
    else:
        rows.append(_ok("NVIDIA driver", f"nvidia-smi operational · {executable}"))

    try:
        versionProc = runCmd([executable], capture=True, timeout=5)
        versionOutput = ((versionProc.stdout or "") + "\n" + (versionProc.stderr or "")).strip()
    except Exception as exc:
        rows.append(_warn("CUDA driver capability", f"Could not query CUDA capability: {exc}"))
        return rows

    if versionProc.returncode != 0:
        rows.append(_warn("CUDA driver capability", "Could not query CUDA capability from nvidia-smi"))
        return rows

    match = re.search(r"CUDA Version:\s*([0-9.]+)", versionOutput)

    if match:
        rows.append(
            _ok(
                "CUDA driver capability",
                f"CUDA {match.group(1)} maximum supported by NVIDIA driver",
            )
        )
    else:
        rows.append(_warn("CUDA driver capability", "CUDA capability not reported by nvidia-smi"))

    return rows


def _checkCudaToolkit() -> StatusRow:
    # Check the optional CUDA compiler toolkit.
    executable = shutil.which("nvcc")

    if not executable:
        return _warn(
            "CUDA toolkit",
            "nvcc not found in PATH; runtime-only CUDA installations may still be valid",
        )

    try:
        proc = runCmd([executable, "--version"], capture=True, timeout=5)
    except Exception as exc:
        return _warn("CUDA toolkit", f"Failed to execute {executable}: {exc}")

    output = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()

    if proc.returncode != 0:
        return _warn("CUDA toolkit", output or f"{executable} --version failed")

    match = re.search(r"\brelease\s+([0-9.]+)", output, flags=re.IGNORECASE)

    if not match:
        return _warn("CUDA toolkit", f"nvcc found but version could not be determined · {executable}")

    return _ok("CUDA toolkit", f"CUDA {match.group(1)} · {executable}")


def _checkCudaVisibility() -> StatusRow:
    # Check process-level CUDA device filtering.
    if "CUDA_VISIBLE_DEVICES" not in os.environ:
        return _ok("CUDA visibility", "CUDA_VISIBLE_DEVICES is not set")

    value = os.environ.get("CUDA_VISIBLE_DEVICES", "").strip()

    if value in ("", "-1"):
        return _warn("CUDA visibility", f"CUDA GPUs are explicitly hidden · CUDA_VISIBLE_DEVICES={value!r}")

    return _ok("CUDA visibility", f"CUDA_VISIBLE_DEVICES={value}")


def _checkGpuDiagnostics() -> List[StatusRow]:
    # Check NVIDIA GPU and CUDA runtime/toolkit visibility.
    rows = _checkNvidiaRuntime()
    rows.append(_checkCudaToolkit())
    rows.append(_checkCudaVisibility())
    return rows


def _checkDirectoryWritable(path: Path, label: str, required: bool = True) -> StatusRow:
    # Check that a directory exists and is writable without modifying it.
    if not path.exists():
        detail = f"Missing: {path}"
        return _fail(label, detail) if required else _warn(label, detail)

    if not path.is_dir():
        return _fail(label, f"Not a directory: {path}")

    if not os.access(path, os.W_OK | os.X_OK):
        return _fail(label, f"Not writable: {path}")

    return _ok(label, f"Writable · {path}")


def _checkRuntimeDirectory(repoRoot: Path) -> StatusRow:
    # Check whether runtime PID files can be stored.
    runDir = repoRoot / ".run"

    if runDir.exists():
        return _checkDirectoryWritable(runDir, "Runtime directory", required=True)

    if os.access(repoRoot, os.W_OK | os.X_OK):
        return _ok("Runtime directory", f"Can be created · {runDir}")

    return _fail(
        "Runtime directory",
        f"Cannot create {runDir}; repository root is not writable",
    )


def _checkDiskSpace(path: Path, label: str) -> StatusRow:
    # Check available disk space without writing to the filesystem.
    if not path.exists():
        return _warn(label, f"Path not found: {path}")

    try:
        usage = shutil.disk_usage(path)
    except Exception as exc:
        return _warn(label, f"Could not read disk usage for {path}: {exc}")

    if usage.total <= 0:
        return _warn(label, f"Invalid filesystem size reported for {path}")

    freeGiB = usage.free / _GIB
    totalGiB = usage.total / _GIB
    freePercent = usage.free * 100.0 / usage.total
    detail = f"{freeGiB:.1f} GiB free of {totalGiB:.1f} GiB ({freePercent:.1f}% free) · {path}"

    if freeGiB < 5.0 or freePercent < 2.0:
        return _fail(label, detail)

    if freeGiB < 20.0 or freePercent < 10.0:
        return _warn(label, detail)

    return _ok(label, detail)


_LOOPBACK_HOSTS = {"", "localhost", "127.0.0.1", "0.0.0.0", "::1", "::"}

_NETWORK_FILESYSTEM_TYPES = {
    "nfs", "nfs4", "cifs", "smb3", "smbfs", "9p",
    "glusterfs", "ceph", "cephfs", "lustre", "afs", "davfs",
}

_LOCAL_ONLY_FILESYSTEM_TYPES = {
    "ext2", "ext3", "ext4", "xfs", "btrfs", "zfs",
    "overlay", "tmpfs", "vfat", "exfat", "ntfs", "ntfs3", "f2fs",
}


def _resolveDeploymentMode(env: Dict[str, str]) -> Tuple[str, Optional[StatusRow]]:
    # Resolve the declared deployment mode, defaulting to single-node so
    # existing single-machine setups keep passing doctor unchanged.
    raw = (
        os.environ.get("SCIPIONAPI_DEPLOYMENT_MODE")
        or env.get("SCIPIONAPI_DEPLOYMENT_MODE")
        or "single-node"
    ).strip().lower()

    if raw in ("single-node", "multi-node"):
        return raw, None

    return (
        "single-node",
        _warn(
            "Deployment mode",
            f"Unrecognized SCIPIONAPI_DEPLOYMENT_MODE={raw!r}; "
            "expected single-node or multi-node. Treating as single-node.",
        ),
    )


def _checkDeploymentMode(deploymentMode: str) -> StatusRow:
    if deploymentMode == "multi-node":
        return _ok(
            "Deployment mode",
            "multi-node · shared broker/database/filesystem checks are enforced as failures",
        )

    return _ok(
        "Deployment mode",
        "single-node (default) · set SCIPIONAPI_DEPLOYMENT_MODE=multi-node "
        "on every node once you deploy across more than one host",
    )


def _isLoopbackHost(host: str) -> bool:
    return (host or "").strip().lower() in _LOOPBACK_HOSTS


def _checkSharedEndpoint(url: str, envKey: str, label: str, deploymentMode: str) -> Optional[StatusRow]:
    # Check that a broker/database endpoint is not bound to loopback,
    # which other nodes in a multi-node deployment could never reach.
    if not url:
        return None

    host = (urlparse(url).hostname or "").strip()

    if not _isLoopbackHost(host):
        return _ok(label, f"{envKey} points to a routable host: {host}")

    detail = (
        f"{envKey} points to {host or 'an empty host'}, which is only reachable "
        "from this machine. Other nodes would not be able to connect."
    )

    if deploymentMode == "multi-node":
        return _fail(label, detail)

    # Right on one machine: nothing to fix until another node is added
    return _ok(label, f"{envKey} points to {host or 'an empty host'}: fine on one machine, change it before "
                      "adding another node")


def _readMountFsType(path: Path) -> Optional[str]:
    # Best-effort lookup of the filesystem type backing `path`, by
    # matching the longest mount-point prefix in /proc/mounts.
    mountsPath = Path("/proc/mounts")

    if not mountsPath.exists():
        return None

    try:
        resolved = path.resolve()
    except OSError:
        resolved = path

    bestMatch = ""
    bestFsType: Optional[str] = None

    try:
        for line in mountsPath.read_text(encoding="utf-8", errors="replace").splitlines():
            parts = line.split()
            if len(parts) < 3:
                continue

            mountPoint, fsType = parts[1], parts[2]

            try:
                resolvedIsRelative = str(resolved).startswith(mountPoint)
            except Exception:
                continue

            if resolvedIsRelative and len(mountPoint) >= len(bestMatch):
                bestMatch = mountPoint
                bestFsType = fsType
    except OSError:
        return None

    return bestFsType


def _checkSharedProjectsFilesystem(projectsPath: Path, deploymentMode: str) -> StatusRow:
    # Check whether the shared projects directory looks like a network
    # filesystem, which multi-node deployments require so every node
    # sees the same project/run files.
    label = "Projects filesystem"

    if not projectsPath.exists():
        return _warn(label, f"Cannot check filesystem type; path not found: {projectsPath}")

    fsType = _readMountFsType(projectsPath)

    if fsType is None:
        return _warn(label, f"Could not determine filesystem type for {projectsPath}")

    if fsType in _NETWORK_FILESYSTEM_TYPES or fsType.startswith("fuse."):
        return _ok(label, f"{fsType} · looks shareable across nodes · {projectsPath}")

    detail = f"{fsType} · does not look like a shared network filesystem · {projectsPath}"

    if deploymentMode == "multi-node" and fsType in _LOCAL_ONLY_FILESYSTEM_TYPES:
        return _fail(
            label,
            detail + ". PROJECTS_PATH must be a shared filesystem reachable "
            "with the same content from every node.",
        )

    if deploymentMode == "multi-node":
        return _warn(label, detail + ". Could not confirm it is shared; verify manually.")

    return _ok(label, f"{fsType} · {projectsPath} (single-node, sharing not required)")


def _checkMultiNodeReadiness(env: Dict[str, str], scipionHome: Path) -> List[StatusRow]:
    # Check configuration that must be routable/shared once more than
    # one node participates in the same deployment.
    deploymentMode, modeWarning = _resolveDeploymentMode(env)

    rows: List[StatusRow] = []

    if modeWarning is not None:
        rows.append(modeWarning)

    rows.append(_checkDeploymentMode(deploymentMode))

    brokerRow = _checkSharedEndpoint(
        (env.get("BROKER_URL") or "").strip(),
        "BROKER_URL",
        "Broker reachability",
        deploymentMode,
    )
    if brokerRow is not None:
        rows.append(brokerRow)

    databaseRow = _checkSharedEndpoint(
        (env.get("DATABASE_URL") or "").strip(),
        "DATABASE_URL",
        "Database reachability",
        deploymentMode,
    )
    if databaseRow is not None:
        rows.append(databaseRow)

    projectsPath = Path(env.get("PROJECTS_PATH") or (scipionHome / "projects")).expanduser()
    rows.append(_checkSharedProjectsFilesystem(projectsPath, deploymentMode))

    return rows


def _checkFilesystem(env: Dict[str, str], scipionHome: Path, repoRoot: Path) -> List[StatusRow]:
    # Check core filesystem paths, permissions, and available space.
    configPath = scipionHome / "config"
    softwarePath = scipionHome / "software"
    logsPath = Path(env.get("LOGS_PATH") or (scipionHome / "logs")).expanduser()
    projectsPath = Path(env.get("PROJECTS_PATH") or (scipionHome / "projects")).expanduser()

    rows = [
        _checkDirectoryWritable(scipionHome, "SCIPION_HOME", required=True),
        _checkDirectoryWritable(configPath, "Config directory", required=False),
        _checkDirectoryWritable(logsPath, "Logs directory", required=False),
        _checkDirectoryWritable(projectsPath, "Projects directory", required=False),
        _checkDirectoryWritable(softwarePath, "Software directory", required=False),
        _checkRuntimeDirectory(repoRoot),
        _checkDiskSpace(scipionHome, "SCIPION_HOME disk space"),
    ]

    if projectsPath.exists() and scipionHome.exists():
        try:
            if projectsPath.stat().st_dev != scipionHome.stat().st_dev:
                rows.append(_checkDiskSpace(projectsPath, "Projects disk space"))
        except OSError:
            pass

    return rows


def _summary(rows: List[StatusRow]) -> Tuple[int, int, int]:
    # Count status rows.
    okCount = sum(1 for _, status, _ in rows if status == "OK")
    warnCount = sum(1 for _, status, _ in rows if status == "WARN")
    failCount = sum(1 for _, status, _ in rows if status == "FAIL")
    return okCount, warnCount, failCount


# The checks, grouped as the report shows them
DOCTOR_GROUPS = ("Installation", "Folders and disk", "Settings", "Database and broker", "Services",
                 "GPU and Java")


def _doctorGroups(repoRoot: Path, scipionHome: Path, envPath: Path, env: Dict[str, str],
                  full: bool) -> List[Tuple[str, Any]]:
    """(group, function returning its rows), in the order they run."""
    envExists = envPath.exists()

    def installation() -> List[StatusRow]:
        rows = [
            _pathExists(repoRoot / "pyproject.toml", "Repository pyproject.toml", required=True),
            _pathExists(repoRoot / "alembic.ini", "Repository alembic.ini", required=True),
            _pathExists(repoRoot / "app", "Repository app package", required=True),
            _checkPythonVersion(),
            _checkScipionCoreVersions(),
        ]
        rows += _checkConda(env)
        rows += [_checkCommand("alembic", required=True), _checkCommand("psql", required=False),
                 _checkCommand("valkey-server", required=False)]
        for module, required in (("fastapi", True), ("uvicorn", True), ("celery", True), ("redis", True),
                                 ("sqlalchemy", True), ("psycopg2", True), ("pyworkflow", False)):
            rows.append(_checkImport(module, "Import %s" % module, required=required))
        if full:
            rows.append(_checkImport("app.backend.main", "Import app.backend.main", required=True))
        return rows

    def folders() -> List[StatusRow]:
        return _checkFilesystem(env, scipionHome, repoRoot)

    def settings() -> List[StatusRow]:
        rows = [_pathExists(envPath, ".env file", required=False)]
        if envExists:
            rows += _checkRequiredEnv(env, ["SCIPION_HOME", "DATABASE_URL", "DATABASE_NAME", "DATABASE_USER",
                                            "DATABASE_PASS", "SECRET_KEY", "BROKER_URL", "API_HOST", "API_PORT"])
        else:
            rows.append(_warn("Environment configuration",
                              "Install has not been run yet. Run `scipionapi install` or `scipionapi provision`."))
        rows += _checkOptionalEnv(env, ["CONDA_EXE", "CONDA_ACTIVATION_CMD", "SERVE_WEB", "WEB_DIST_PATH",
                                        "WEB_API_BASE_URL", "CELERY_APP", "CELERY_LOGLEVEL",
                                        "PROTOCOL_WORKER_CONCURRENCY"])
        rows += _checkMultiNodeReadiness(env, scipionHome)
        rows += _checkScipionConfig(scipionHome)
        rows += _checkRuntimeRevisions(scipionHome)
        rows.append(_checkRuntimeOverrides(scipionHome))
        return rows

    def database() -> List[StatusRow]:
        if not envExists:
            return [_warn("PostgreSQL", "Skipped because .env file is missing"),
                    _warn("Valkey", "Skipped because .env file is missing")]
        rows = _checkPostgres(env) + _checkValkey(env)
        if full:
            rows.append(_checkAlembic(repoRoot))
        return rows

    def services() -> List[StatusRow]:
        rows = [_checkTcp(env.get("API_HOST") or "0.0.0.0", env.get("API_PORT") or "8080", "API TCP",
                          required=False)]
        rows.append(_checkApiHealth(env) if envExists
                    else _warn("API health", "Skipped because .env file is missing"))
        runDir = nodes.runDirOf(repoRoot, scipionHome)
        if nodes.readProfile(scipionHome):
            # A compute node runs only its protocol worker
            rows.append(_ok("Node", "compute node %s · queue %s" % (
                nodes.nodeName(), env.get("PROTOCOLS_CELERY_QUEUE") or nodes.DEFAULT_QUEUE)))
        else:
            rows.append(_checkPidFile(runDir / "api.pid", "API PID"))
            rows.append(_checkPidFile(runDir / "worker.pid", "Plugin worker PID"))
            # The viewers run where the API runs
            rows.append(_checkRemoteViewers())
            rows.append(_checkHostQueues(scipionHome))
        rows.append(_checkPidFile(runDir / "protocol-worker.pid", "Protocol worker PID"))
        rows.append(_checkWebDist(env) if envExists
                    else _warn("Web dist", "Skipped because .env file is missing"))
        return rows

    def gpuAndJava() -> List[StatusRow]:
        return [_checkJavaRuntime(scipionHome)] + _checkGpuDiagnostics()

    return list(zip(DOCTOR_GROUPS, (installation, folders, settings, database, services, gpuAndJava)))


def _runGroups(groups: List[Tuple[str, Any]]) -> List[Tuple[str, List[StatusRow]]]:
    """Run each group's checks, with a living line saying which one runs (a check never stops the others)."""
    results = []
    status = _console.status("Checking…") if _HAS_RICH and _console.is_terminal else None
    if status is not None:
        status.start()
    try:
        for title, check in groups:
            if status is not None:
                status.update("Checking %s…" % title.lower())
            try:
                rows = list(check())
            except Exception as exc:
                rows = [_fail(title, "The check itself failed: %s" % exc)]
            results.append((title, rows))
    finally:
        if status is not None:
            status.stop()
    return results


def _printReport(results: List[Tuple[str, List[StatusRow]]]) -> None:
    """One line per group; only what is not OK is listed, with its details."""
    if not _HAS_RICH:
        for title, rows in results:
            okCount, warnCount, failCount = _summary(rows)
            print("%s: %d OK, %d warnings, %d failures" % (title, okCount, warnCount, failCount), flush=True)
            for name, state, detail in rows:
                if state != "OK":
                    print("  [%s] %s: %s" % (state, name, detail), flush=True)
                    toDo = doctor_fix.hint(name, state, detail)
                    if toDo:
                        print("      -> " + toDo, flush=True)
        return
    table = Table.grid(padding=(0, 1))
    table.add_column(no_wrap=True)
    table.add_column(no_wrap=True)
    table.add_column(overflow="fold")
    for title, rows in results:
        okCount, warnCount, failCount = _summary(rows)
        if failCount:
            mark = Text("✗", style="bold red")
        elif warnCount:
            mark = Text("!", style="bold yellow")
        else:
            mark = Text("✓", style="bold green")
        counts = ["%d OK" % okCount] + (["%d warning%s" % (warnCount, "s" if warnCount > 1 else "")]
                                         if warnCount else []) + (
            ["%d failed" % failCount] if failCount else [])
        table.add_row(mark, Text(title, style="bold"), Text(" · ".join(counts), style="dim"))
        for name, state, detail in rows:
            if state == "OK":
                continue
            style = "red" if state == "FAIL" else "yellow"
            table.add_row("", Text("  " + ("✗" if state == "FAIL" else "!") + " " + name, style=style),
                          Text(detail.strip()))
            toDo = doctor_fix.hint(name, state, detail)
            if toDo:
                table.add_row("", "", Text("→ " + toDo, style="cyan"))
    _console.print(table)


def _say(text: str, style: str = "") -> None:
    if _HAS_RICH:
        _console.print(Text(text, style=style))
    else:
        print(text, flush=True)


def _repair(results: List[Tuple[str, List[StatusRow]]], context: "doctor_fix.Context", yes: bool) -> bool:
    """Make the repairs the problems found have, after saying them (and asking, unless yes). True when any was
    made, so the checks run again."""
    rows = [row for _, groupRows in results for row in groupRows]
    fixes = doctor_fix.plan(rows, context)
    if not fixes:
        _say("Nothing here that --fix can repair." + (
            " What is left is to do by hand (→ above)." if any(state != "OK" for _, state, _ in rows) else ""),
            "bold")
        return False
    _say("--fix will:", "bold")
    for fix in fixes:
        _say("  • " + fix.what)
    if not yes:
        import typer

        if not typer.confirm("Go ahead?", default=True):
            _say("Nothing was changed.")
            return False
    failed = doctor_fix.apply(fixes, lambda what, done: _say(("  ✓ " if done else "  ✗ ") + what,
                                                             "green" if done else "red"))
    _say("Repaired %d of %d. Checking again…" % (len(fixes) - failed, len(fixes)), "bold")
    return True


def doctorCommand(strict: bool = False, full: bool = True, showAll: bool = False, fix: bool = False,
                  yes: bool = False) -> None:
    """Read-only checks of the installation. Shows what is wrong; --all lists every check; --fix repairs what
    can be repaired here (folders, pid files left behind, Scipion's config and Java) after asking."""
    repoRoot = resolveRepoRoot()
    scipionHome, envPath, env = _loadDoctorEnv(repoRoot)

    if showAll:
        _printPanel("ScipionAPI doctor", "Read-only checks for repository, Python environment, hardware, "
                                         "configuration, database, broker, and runtime.")
    results = _runGroups(_doctorGroups(repoRoot, scipionHome, envPath, env, full))
    if showAll:
        _printRows([row for _, groupRows in results for row in groupRows])
    else:
        _printReport(results)
    rows = [row for _, groupRows in results for row in groupRows]
    context = doctor_fix.Context(repoRoot=repoRoot, scipionHome=scipionHome,
                                 runDir=nodes.runDirOf(repoRoot, scipionHome), env=env)
    if fix and _repair(results, context, yes):
        results = _runGroups(_doctorGroups(repoRoot, scipionHome, envPath, env, full))
        _printReport(results)
        rows = [row for _, groupRows in results for row in groupRows]
    repairable = not fix and bool(doctor_fix.plan(rows, context))

    okCount, warnCount, failCount = _summary(rows)
    if failCount:
        title, style = "%d check%s failed" % (failCount, "s" if failCount > 1 else ""), "red"
    elif warnCount:
        title, style = "Working, with %d warning%s" % (warnCount, "s" if warnCount > 1 else ""), "yellow"
    else:
        title, style = "Everything is fine", "green"
    body = "%d checks: %d OK, %d warning%s, %d failed" % (len(rows), okCount, warnCount,
                                                           "" if warnCount == 1 else "s", failCount)
    if repairable:
        body += "\nSome can be repaired here: scipionapi doctor --fix"
    if not showAll:
        body += "\nEvery check with its details: scipionapi doctor --all"
    if _HAS_RICH:
        mark = "✗" if failCount else ("!" if warnCount else "✓")
        _console.print(Panel(body, title="%s %s" % (mark, title), title_align="left", border_style=style,
                             expand=False))
    else:
        _printPanel(title, body)

    if strict and failCount:
        raise SystemExit(1)
