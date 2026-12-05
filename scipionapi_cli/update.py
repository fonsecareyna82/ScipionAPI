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
from __future__ import annotations

from scipionapi_cli import progress as _progress

import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import time
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin
from urllib.request import Request, urlopen

from scipionapi_cli.db import runAlembicUpgrade
from scipionapi_cli.envfile import exportEnvToOs, readEnvFile, writeEnvFile
from scipionapi_cli import preflight, release_check
from scipionapi_cli.provision import deployWebDist
from scipionapi_cli.runtime import startCommand, stopCommand
from scipionapi_cli.shell import machineUrl, resolveRepoRoot, runCmd
from scipionapi_cli.version import SCIPIONAPI_RELEASE_TAG


try:
    from rich.console import Console
    from rich.panel import Panel
    from rich.table import Table

    _HAS_RICH = True
    _console = Console()
except Exception:
    _HAS_RICH = False
    _console = None


DEFAULT_UPDATE_BASE_URL = "https://scipion.cnb.csic.es/downloads/scipion/scipionWeb/"
# Releases are looked for on GitHub first (ScipionWeb's releases), then on the CNB server above
DEFAULT_GITHUB_REPO = "fonsecareyna82/ScipionWeb"
GITHUB_RESOLVE_TIMEOUT = 30.0
DEFAULT_MANIFEST_NAME = "manifest.json"

API_ARCHIVE_RE = re.compile(
    r"ScipionAPI-(v?[0-9]+(?:\.[0-9]+){1,3}(?:[-._A-Za-z0-9]*)?)\.zip"
)

API_MANAGED_PATHS = [
    "app",
    "scipionapi_cli",
    "scripts",
    "alembic",
    "alembic.ini",
    "pyproject.toml",
    "requirements.txt",
    "README.rst",
    "LICENSE",
    "install.sh",
]

_UPDATE_STEP_INDEX = 0


def _resetProgress() -> None:
    # resetProgress
    global _UPDATE_STEP_INDEX
    _UPDATE_STEP_INDEX = 0


def _humanSize(numBytes: int) -> str:
    # humanSize
    value = float(max(0, numBytes))
    for unit in ["B", "KB", "MB", "GB", "TB"]:
        if value < 1024.0 or unit == "TB":
            if unit == "B":
                return f"{int(value)} {unit}"
            return f"{value:.1f} {unit}"
        value /= 1024.0

    return f"{numBytes} B"


def _shortDigest(value: str, length: int = 12) -> str:
    # shortDigest
    text = (value or "").strip()
    if len(text) <= length:
        return text
    return text[:length]


def _formatChecksum(value: Optional[str]) -> str:
    # formatChecksum
    if not value:
        return "not provided"
    return _shortDigest(value)


def _printLine(message: str = "") -> None:
    if _progress.handle("line", message, source=__name__):
        return
    # printLine
    if _HAS_RICH:
        _console.print(message)
    else:
        print(message, flush=True)


def _printPanel(title: str, body: str = "") -> None:
    if _progress.handle("panel", title, body, source=__name__):
        return
    # printPanel
    if _HAS_RICH:
        _console.print(Panel.fit(body or "", title=title, border_style="cyan"))
    else:
        print(f"\n== {title} ==", flush=True)
        if body:
            print(body, flush=True)


def _printInfo(message: str) -> None:
    if _progress.handle("info", message, source=__name__):
        return
    # printInfo
    if _HAS_RICH:
        _console.print(f"[bold cyan]INFO[/bold cyan] {message}")
    else:
        print(f"INFO {message}", flush=True)


def _printSuccess(message: str) -> None:
    if _progress.handle("success", message, source=__name__):
        return
    # printSuccess
    if _HAS_RICH:
        _console.print(f"[bold green]SUCCESS[/bold green] {message}")
    else:
        print(f"SUCCESS {message}", flush=True)


def _printWarning(message: str) -> None:
    if _progress.handle("warning", message, source=__name__):
        return
    # printWarning
    if _HAS_RICH:
        _console.print(f"[bold yellow]WARNING[/bold yellow] {message}")
    else:
        print(f"WARNING {message}", flush=True)


def _printStep(step: str, detail: str = "") -> None:
    if _progress.handle("step", step, detail, source=__name__):
        return
    # printStep
    global _UPDATE_STEP_INDEX
    _UPDATE_STEP_INDEX += 1
    prefix = f"[{_UPDATE_STEP_INDEX:02d}]"

    if _HAS_RICH:
        if detail:
            _console.print(f"[bold magenta]{prefix} {step}[/bold magenta] [dim]{detail}[/dim]")
        else:
            _console.print(f"[bold magenta]{prefix} {step}[/bold magenta]")
    else:
        if detail:
            print(f"\n{prefix} {step} | {detail}", flush=True)
        else:
            print(f"\n{prefix} {step}", flush=True)


def _printKeyValueTable(title: str, rows: List[Tuple[str, Any]]) -> None:
    if _progress.handle("table", title, rows, source=__name__):
        return
    # printKeyValueTable
    if _HAS_RICH:
        table = Table(title=title, header_style="bold magenta")
        table.add_column("Field", style="bold white", no_wrap=True)
        table.add_column("Value", style="white")
        for key, value in rows:
            table.add_row(str(key), str(value))
        _console.print(table)
    else:
        print(f"\n{title}:", flush=True)
        for key, value in rows:
            print(f"  {key}: {value}", flush=True)


def _normalizeBaseUrl(value: str) -> str:
    # normalizeBaseUrl
    baseUrl = (value or DEFAULT_UPDATE_BASE_URL).strip()
    if not baseUrl:
        baseUrl = DEFAULT_UPDATE_BASE_URL
    if not baseUrl.endswith("/"):
        baseUrl = f"{baseUrl}/"
    return baseUrl


def _normalizeVersionTag(value: str) -> str:
    # normalizeVersionTag
    version = (value or "").strip()
    if not version or version.lower() == "latest":
        return "latest"
    if re.match(r"^[0-9]+(?:\.[0-9]+){1,3}(?:[-._A-Za-z0-9]*)?$", version):
        return f"v{version}"
    return version


def _versionSortKey(version: str) -> Tuple[int, int, int, int, str]:
    # versionSortKey
    normalized = _normalizeVersionTag(version)
    match = re.match(r"^v?([0-9]+)(?:\.([0-9]+))?(?:\.([0-9]+))?(?:\.([0-9]+))?(.*)$", normalized)
    if not match:
        return (0, 0, 0, 0, normalized)

    parts = []
    for index in range(1, 5):
        token = match.group(index)
        parts.append(int(token) if token is not None else 0)

    return (parts[0], parts[1], parts[2], parts[3], match.group(5) or "")


def _readUrlText(url: str, timeoutSec: float) -> str:
    # readUrlText
    req = Request(url, headers={"User-Agent": "scipionapi-cli/update"})
    with urlopen(req, timeout=timeoutSec) as response:
        raw = response.read()
    return raw.decode("utf-8", errors="replace")


def _readJsonUrl(url: str, timeoutSec: float) -> Dict[str, Any]:
    # readJsonUrl
    text = _readUrlText(url, timeoutSec=timeoutSec)
    payload = json.loads(text)
    if not isinstance(payload, dict):
        raise RuntimeError(f"Manifest is not a JSON object: {url}")
    return payload


def _manifestFileEntry(value: Any, fallbackFile: str) -> Tuple[str, Optional[str]]:
    # parseManifestFileEntry
    if isinstance(value, str):
        return value, None

    if isinstance(value, dict):
        fileName = (
            value.get("file")
            or value.get("filename")
            or value.get("url")
            or fallbackFile
        )
        sha256 = value.get("sha256")
        return str(fileName), str(sha256) if sha256 else None

    return fallbackFile, None


def _releaseFromManifest(
    manifest: Dict[str, Any],
    requestedVersion: str,
) -> Tuple[str, str, str, Optional[str], Optional[str]]:
    # resolveReleaseFromManifest
    releases = manifest.get("releases") if isinstance(manifest.get("releases"), dict) else {}
    latest = _normalizeVersionTag(str(manifest.get("latest") or ""))

    if requestedVersion == "latest":
        if latest == "latest":
            raise RuntimeError("Manifest does not define a valid 'latest' version.")
        version = latest
    else:
        version = requestedVersion

    release = releases.get(version) if isinstance(releases, dict) else None
    fallbackApiFile = f"ScipionAPI-{version}.zip"
    fallbackWebFile = f"ScipionWeb-{version}-dist.zip"

    if isinstance(release, dict):
        apiFile, apiSha256 = _manifestFileEntry(release.get("api"), fallbackApiFile)
        webFile, webSha256 = _manifestFileEntry(release.get("web"), fallbackWebFile)
        return version, apiFile, webFile, apiSha256, webSha256

    return version, fallbackApiFile, fallbackWebFile, None, None


def _resolveLatestFromDirectory(baseUrl: str, timeoutSec: float) -> str:
    # resolveLatestVersionFromDirectoryListing
    html = _readUrlText(baseUrl, timeoutSec=timeoutSec)
    versions = sorted(set(API_ARCHIVE_RE.findall(html)), key=_versionSortKey)

    if not versions:
        raise RuntimeError(
            "Could not detect the latest version from the update directory listing. "
            "Provide --version explicitly or publish a manifest.json file."
        )

    return _normalizeVersionTag(versions[-1])


def _githubRepo(env: Dict[str, str]) -> str:
    return (env.get("SCIPIONWEB_GITHUB_REPO") or os.environ.get("SCIPIONWEB_GITHUB_REPO")
            or DEFAULT_GITHUB_REPO).strip().strip("/")


def _resolveFromGithub(
    repo: str,
    requestedVersion: str,
    timeoutSec: float,
) -> Tuple[str, Tuple[str, str, str, Optional[str], Optional[str]]]:
    """(base URL, release) of a GitHub release: the one asked for, or the newest one, test releases (pre-releases)
    included, which GitHub's own "latest" link leaves out. Raises when GitHub does not have it or does not answer."""
    tag = _normalizeVersionTag(requestedVersion)
    if tag == "latest":
        text = _readUrlText(f"https://api.github.com/repos/{repo}/releases?per_page=1", timeoutSec=timeoutSec)
        releases = json.loads(text)
        if not isinstance(releases, list) or not releases or not releases[0].get("tag_name"):
            raise RuntimeError(f"{repo} has no releases on GitHub")
        tag = str(releases[0]["tag_name"])
    baseUrl = f"https://github.com/{repo}/releases/download/{tag}/"
    manifest = _readJsonUrl(urljoin(baseUrl, DEFAULT_MANIFEST_NAME), timeoutSec=timeoutSec)
    releases = manifest.get("releases") if isinstance(manifest.get("releases"), dict) else {}
    if tag not in releases:
        raise RuntimeError(f"The manifest of GitHub release {tag} does not list it")
    return baseUrl, _releaseFromManifest(manifest, tag)


def chosenBaseUrl(*values: Optional[str]) -> Optional[str]:
    """The update address an administrator chose, if any. The CNB default does not count: updates before
    2026-11-14 wrote it to .env as SCIPIONAPI_UPDATE_BASE_URL, and it would keep them off GitHub."""
    for value in values:
        if value and value.strip() and _normalizeBaseUrl(value) != DEFAULT_UPDATE_BASE_URL:
            return value.strip()
    return None


def _explicitBaseUrl(baseUrl: Optional[str], env: Dict[str, str]) -> Optional[str]:
    """The only source of an update, if one was chosen. `--base-url` also comes from the environment variable
    SCIPIONAPI_UPDATE_BASE_URL (older installations exported the CNB address), so it is filtered too."""
    return chosenBaseUrl(baseUrl, env.get("SCIPIONAPI_UPDATE_BASE_URL"), os.environ.get("SCIPIONAPI_UPDATE_BASE_URL"))


def _resolveSource(
    explicitBaseUrl: Optional[str],
    env: Dict[str, str],
    requestedVersion: str,
    timeoutSec: float,
) -> Tuple[str, Tuple[str, str, str, Optional[str], Optional[str]], Optional[str]]:
    """(base URL, release, the base URL to fall back to when its files do not download). An address given is the
    only source; otherwise GitHub first and the CNB server when GitHub does not give the release."""
    if explicitBaseUrl:
        baseUrl = _normalizeBaseUrl(explicitBaseUrl)
        return baseUrl, _resolveRelease(baseUrl, requestedVersion, timeoutSec=timeoutSec), None
    try:
        baseUrl, release = _resolveFromGithub(
            _githubRepo(env), requestedVersion, timeoutSec=min(timeoutSec, GITHUB_RESOLVE_TIMEOUT))
        return baseUrl, release, DEFAULT_UPDATE_BASE_URL
    except Exception as exc:
        _printWarning(f"GitHub does not give release {requestedVersion} ({exc}); using the CNB download server.")
    return (DEFAULT_UPDATE_BASE_URL,
            _resolveRelease(DEFAULT_UPDATE_BASE_URL, requestedVersion, timeoutSec=timeoutSec), None)


def _resolveRelease(
    baseUrl: str,
    requestedVersion: str,
    timeoutSec: float,
) -> Tuple[str, str, str, Optional[str], Optional[str]]:
    # resolveTargetRelease
    requestedVersion = _normalizeVersionTag(requestedVersion)

    manifestUrl = urljoin(baseUrl, DEFAULT_MANIFEST_NAME)
    try:
        manifest = _readJsonUrl(manifestUrl, timeoutSec=timeoutSec)
        return _releaseFromManifest(manifest, requestedVersion)
    except (HTTPError, URLError, json.JSONDecodeError, RuntimeError) as exc:
        if requestedVersion != "latest":
            version = requestedVersion
            return (
                version,
                f"ScipionAPI-{version}.zip",
                f"ScipionWeb-{version}-dist.zip",
                None,
                None,
            )

        _printWarning(f"Could not use manifest.json ({exc}); trying directory listing.")
        version = _resolveLatestFromDirectory(baseUrl, timeoutSec=timeoutSec)
        return (
            version,
            f"ScipionAPI-{version}.zip",
            f"ScipionWeb-{version}-dist.zip",
            None,
            None,
        )


def _resolveScipionHome(repoRoot: Path, defaultEnv: Dict[str, str]) -> Path:
    # resolveScipionHome
    configured = os.environ.get("SCIPION_HOME") or defaultEnv.get("SCIPION_HOME")
    if configured:
        return Path(configured).expanduser().resolve()
    return (repoRoot / "scipion_home").resolve()


def _loadCurrentEnv(repoRoot: Path) -> Tuple[Path, Path, Dict[str, str]]:
    # loadCurrentEnv
    defaultHome = (repoRoot / "scipion_home").resolve()
    defaultEnvPath = defaultHome / ".env"
    defaultEnv = readEnvFile(defaultEnvPath)

    scipionHome = _resolveScipionHome(repoRoot, defaultEnv)
    envPath = scipionHome / ".env"

    if envPath.exists():
        exportEnvToOs(envPath)
        env = readEnvFile(envPath)
    else:
        env = {}

    return scipionHome, envPath, env


def _updatesDir(scipionHome: Path) -> Path:
    # ensureUpdatesDir
    path = scipionHome / "updates"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _downloadFile(url: str, destPath: Path, timeoutSec: float) -> None:
    # downloadFile
    destPath.parent.mkdir(parents=True, exist_ok=True)

    req = Request(url, headers={"User-Agent": "scipionapi-cli/update"})
    downloadedBytes = 0
    lastProgressAt = time.monotonic()
    startedAt = lastProgressAt

    with urlopen(req, timeout=timeoutSec) as response:
        contentLength = response.headers.get("Content-Length")
        totalBytes = int(contentLength) if contentLength and contentLength.isdigit() else None

        if totalBytes:
            _printInfo(f"Remote size: {_humanSize(totalBytes)}")
        else:
            _printInfo("Remote size: unknown")

        with open(destPath, "wb") as handle:
            while True:
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break

                handle.write(chunk)
                downloadedBytes += len(chunk)

                now = time.monotonic()
                if _progress.active() is not None:
                    if now - lastProgressAt >= 0.3:
                        speed = downloadedBytes / max(1e-6, now - startedAt)
                        if totalBytes:
                            _progress.outputLine(
                                f"{destPath.name}: {_humanSize(downloadedBytes)} / {_humanSize(totalBytes)} "
                                f"({downloadedBytes * 100.0 / totalBytes:.0f}%) · {_humanSize(int(speed))}/s"
                            )
                        else:
                            _progress.outputLine(f"{destPath.name}: {_humanSize(downloadedBytes)} · "
                                                 f"{_humanSize(int(speed))}/s")
                        lastProgressAt = now
                elif now - lastProgressAt >= 5.0:
                    if totalBytes:
                        percent = (downloadedBytes / totalBytes) * 100.0
                        _printInfo(
                            f"Downloaded {_humanSize(downloadedBytes)} / "
                            f"{_humanSize(totalBytes)} ({percent:.1f}%)"
                        )
                    else:
                        _printInfo(f"Downloaded {_humanSize(downloadedBytes)}")
                    lastProgressAt = now

    _printSuccess(f"Saved {destPath.name} ({_humanSize(downloadedBytes)})")


def _sha256(path: Path) -> str:
    # sha256File
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _verifySha256(path: Path, expectedSha256: Optional[str]) -> None:
    # verifySha256
    _printInfo(f"Calculating SHA256 for {path.name}")
    actual = _sha256(path)

    if not expectedSha256:
        _printWarning(
            f"No SHA256 was provided by the manifest for {path.name}; "
            f"calculated {_shortDigest(actual)}"
        )
        return

    if actual.lower() != expectedSha256.lower():
        raise RuntimeError(
            f"SHA256 mismatch for {path.name}. Expected {expectedSha256}, got {actual}."
        )

    _printSuccess(f"Checksum verified for {path.name}: {_shortDigest(actual)}")


def _safeExtractZip(zipPath: Path, destDir: Path) -> None:
    # safeExtractZip
    destDir.mkdir(parents=True, exist_ok=True)
    destRoot = destDir.resolve()

    with zipfile.ZipFile(zipPath, "r") as zf:
        for member in zf.infolist():
            memberPath = (destDir / member.filename).resolve()
            try:
                memberPath.relative_to(destRoot)
            except ValueError:
                raise RuntimeError(f"Unsafe zip content detected: {member.filename}")
        zf.extractall(destDir)


def _normalizeApiSourceRoot(extractedDir: Path) -> Path:
    # normalizeApiSourceRoot
    candidates = [extractedDir]
    children = [path for path in extractedDir.iterdir() if path.is_dir()]
    candidates.extend(children)

    for candidate in candidates:
        if (
            (candidate / "pyproject.toml").exists()
            and (candidate / "alembic.ini").exists()
            and (candidate / "app").is_dir()
            and (candidate / "scipionapi_cli").is_dir()
            and (candidate / "scripts").is_dir()
        ):
            return candidate

    raise RuntimeError(
        "ScipionAPI source archive is not valid. Expected pyproject.toml, "
        "alembic.ini, app/, scipionapi_cli/, and scripts/."
    )


def _validateWebArchive(zipPath: Path) -> Path:
    # validateWebArchive
    with tempfile.TemporaryDirectory(prefix="scipionweb-validate-") as tmpName:
        tmpDir = Path(tmpName)
        _safeExtractZip(zipPath, tmpDir)

        candidates = [tmpDir, tmpDir / "dist"]
        children = [path for path in tmpDir.iterdir() if path.is_dir()]
        candidates.extend(children)

        for candidate in candidates:
            if (candidate / "index.html").exists():
                return candidate

    raise RuntimeError("ScipionWeb dist archive is not valid. index.html was not found.")


def _copyPath(srcPath: Path, dstPath: Path) -> None:
    # copyPath
    if srcPath.is_dir():
        shutil.copytree(srcPath, dstPath, symlinks=True)
    else:
        dstPath.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(srcPath, dstPath)


def _replacePath(srcPath: Path, dstPath: Path) -> None:
    # replacePath
    if dstPath.exists() or dstPath.is_symlink():
        if dstPath.is_dir() and not dstPath.is_symlink():
            shutil.rmtree(dstPath)
        else:
            dstPath.unlink()

    _copyPath(srcPath, dstPath)


def _backupPath(srcPath: Path, backupRoot: Path, relativePath: str) -> None:
    # backupPath
    if not srcPath.exists() and not srcPath.is_symlink():
        return

    targetPath = backupRoot / relativePath
    targetPath.parent.mkdir(parents=True, exist_ok=True)
    _copyPath(srcPath, targetPath)


def _backupCurrentInstall(
    repoRoot: Path,
    scipionHome: Path,
    env: Dict[str, str],
    timestamp: str,
    includeApi: bool,
    includeWeb: bool,
) -> Path:
    # backupCurrentInstall
    backupRoot = _updatesDir(scipionHome) / "backups" / timestamp
    backupRoot.mkdir(parents=True, exist_ok=True)

    if includeApi:
        apiBackupRoot = backupRoot / "api"
        for relativePath in API_MANAGED_PATHS:
            _backupPath(repoRoot / relativePath, apiBackupRoot, relativePath)

    if includeWeb:
        webDist = Path(env.get("WEB_DIST_PATH") or (scipionHome / "web" / "dist")).expanduser()
        if webDist.exists():
            _backupPath(webDist, backupRoot / "web", "dist")

    metadata = {
        "timestamp": timestamp,
        "repoRoot": str(repoRoot),
        "scipionHome": str(scipionHome),
        "apiVersionBefore": SCIPIONAPI_RELEASE_TAG,
        "webDistPath": env.get("WEB_DIST_PATH", ""),
        # The core as it was (its exact commits), so a rollback puts it back too
        "corePackages": installedCoreRequirements(),
    }
    (backupRoot / "metadata.json").write_text(
        json.dumps(metadata, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )

    return backupRoot


def _restoreApiBackup(repoRoot: Path, backupRoot: Path) -> None:
    # restoreApiBackup
    apiBackupRoot = backupRoot / "api"
    if not apiBackupRoot.exists():
        return

    for relativePath in API_MANAGED_PATHS:
        backupPath = apiBackupRoot / relativePath
        targetPath = repoRoot / relativePath

        if targetPath.exists() or targetPath.is_symlink():
            if targetPath.is_dir() and not targetPath.is_symlink():
                shutil.rmtree(targetPath)
            else:
                targetPath.unlink()

        if backupPath.exists() or backupPath.is_symlink():
            _copyPath(backupPath, targetPath)

    _ensurePostUpdatePermissions(repoRoot)


def _ensureExecutableFile(path: Path) -> None:
    # ensureExecutableFile
    if not path.exists() or not path.is_file():
        return

    currentMode = path.stat().st_mode
    path.chmod(currentMode | 0o755)


def _ensurePostUpdatePermissions(repoRoot: Path) -> None:
    # ensurePostUpdatePermissions
    _ensureExecutableFile(repoRoot / "scripts" / "scipionapi")


def _applyApiUpdate(repoRoot: Path, apiSourceRoot: Path) -> None:
    # applyApiUpdate
    for relativePath in API_MANAGED_PATHS:
        srcPath = apiSourceRoot / relativePath
        if not srcPath.exists() and not srcPath.is_symlink():
            _printWarning(f"API path missing in archive, skipping: {relativePath}")
            continue

        _printInfo(f"Updating API path: {relativePath}")
        _replacePath(srcPath, repoRoot / relativePath)

    _ensurePostUpdatePermissions(repoRoot)


def _runPipInstall(repoRoot: Path, args: List[str]) -> None:
    # runPipInstallForCurrentInterpreter
    command = [sys.executable, "-m", "pip", "install"] + list(args)
    _printInfo(f"Running command: {' '.join(command)}")
    proc = runCmd(command, cwd=repoRoot, live=True, timeout=None)
    if proc.returncode != 0:
        raise RuntimeError(f"pip install failed: {' '.join(command)}")


def _loadProjectDependencies(repoRoot: Path) -> List[str]:
    # [project].dependencies of pyproject.toml, as written
    pyprojectPath = repoRoot / "pyproject.toml"
    lines = pyprojectPath.read_text(encoding="utf-8").splitlines()

    inProject = False
    inDependencies = False
    dependencies: List[str] = []

    for line in lines:
        stripped = line.strip()

        if stripped.startswith("[") and stripped.endswith("]"):
            if inDependencies:
                break
            inProject = stripped == "[project]"
            continue

        if not inProject:
            continue

        if not inDependencies:
            if stripped.startswith("dependencies") and "=" in stripped:
                rhs = stripped.split("=", 1)[1].strip()
                if rhs != "[":
                    raise RuntimeError(
                        "Expected [project].dependencies to start with '['."
                    )
                inDependencies = True
            continue

        if stripped == "]":
            break

        if not stripped or stripped.startswith("#"):
            continue

        if stripped.endswith(","):
            stripped = stripped[:-1].rstrip()

        if (
            len(stripped) < 2
            or stripped[0] not in ("\"", "'")
            or stripped[-1] != stripped[0]
        ):
            raise RuntimeError(
                "Unsupported dependency entry in pyproject.toml: "
                f"{line}"
            )

        dependencies.append(stripped[1:-1])

    if not inDependencies:
        raise RuntimeError(
            "Could not read [project].dependencies from pyproject.toml."
        )
    return dependencies


SCIPION_CORE_NAMES = ("scipion-pyworkflow", "scipion-em", "scipion-app")


def _loadScipionCoreRequirements(repoRoot: Path) -> List[str]:
    # loadScipionCoreRequirementsFromPyproject
    dependencies = _loadProjectDependencies(repoRoot)
    coreNames = SCIPION_CORE_NAMES
    requirements: List[str] = []

    for coreName in coreNames:
        prefix = f"{coreName} @"
        matches = [
            requirement.strip()
            for requirement in dependencies
            if requirement.strip().startswith(prefix)
        ]

        if len(matches) != 1:
            raise RuntimeError(
                f"Expected exactly one direct dependency for {coreName} "
                "in pyproject.toml."
            )

        requirements.append(matches[0])

    return requirements


def installedCoreRequirements() -> List[str]:
    """The installed Scipion core as pip requirements at their exact commits ('name @ git+url@commit');
    a package installed otherwise (from a folder, editable) is left out."""
    try:
        from importlib import metadata as importlibMetadata
    except ImportError:  # pragma: no cover
        return []
    requirements: List[str] = []
    for name in SCIPION_CORE_NAMES:
        try:
            raw = importlibMetadata.distribution(name).read_text("direct_url.json")
            info = json.loads(raw or "{}")
        except Exception:
            continue
        url = str(info.get("url") or "")
        commit = str((info.get("vcs_info") or {}).get("commit_id") or "")
        if url and commit and (info.get("vcs_info") or {}).get("vcs") == "git":
            requirements.append(f"{name} @ git+{url}@{commit}")
    return requirements


def _installUpdatedApi(repoRoot: Path, coreRequirements: Optional[List[str]] = None) -> None:
    # installUpdatedApi: the core at coreRequirements (a rollback's exact commits), else as pyproject says
    _printStep(
        "Refreshing Scipion core packages",
        str(repoRoot / "pyproject.toml"),
    )
    coreRequirements = coreRequirements or _loadScipionCoreRequirements(repoRoot)
    _runPipInstall(
        repoRoot,
        [
            "--upgrade",
            "--force-reinstall",
            "--no-deps",
            *coreRequirements,
        ],
    )

    _printStep(
        "Installing updated ScipionAPI and Python dependencies",
        str(repoRoot),
    )
    _printInfo(
        "This can take a few minutes depending on network and package cache."
    )
    # The core is in already: named without its git address, pip only checks its dependencies instead
    # of cloning it again; the API itself goes in without dependencies for the same reason
    otherRequirements = [
        requirement for requirement in _loadProjectDependencies(repoRoot)
        if not any(requirement.strip().startswith(f"{name} @") for name in SCIPION_CORE_NAMES)
    ]
    _runPipInstall(repoRoot, [*otherRequirements, *SCIPION_CORE_NAMES])
    _runPipInstall(
        repoRoot,
        ["--no-deps", "-e", str(repoRoot)],
    )


# Free space an update needs where it writes: downloads, the extracted API, the backup, the wheels pip
# builds and the packages it installs. A full disk also stops PostgreSQL, so an update never starts short.
UPDATE_MIN_FREE_GB = 5.0


def _minFreeBytes(env: Dict[str, str]) -> int:
    raw = env.get("SCIPIONAPI_UPDATE_MIN_FREE_GB") or os.environ.get("SCIPIONAPI_UPDATE_MIN_FREE_GB")
    try:
        gigabytes = float(raw) if raw not in (None, "") else UPDATE_MIN_FREE_GB
    except ValueError:
        gigabytes = UPDATE_MIN_FREE_GB
    return int(max(0.0, gigabytes) * 1024 ** 3)


def _existingAncestor(path: Path) -> Path:
    path = Path(path).expanduser().absolute()
    while not path.exists() and path != path.parent:
        path = path.parent
    return path


def _checkFreeSpace(paths: Dict[str, Path], minFreeBytes: int) -> None:
    """Stop before changing anything when a disk the update writes to has less than minFreeBytes free."""
    if minFreeBytes <= 0:
        return
    seenDevices = set()
    short = []
    for label, path in paths.items():
        existing = _existingAncestor(path)
        try:
            device = existing.stat().st_dev
            if device in seenDevices:
                continue
            seenDevices.add(device)
            free = shutil.disk_usage(existing).free
        except OSError:
            continue
        _printInfo(f"Free space for {label} ({existing}): {_humanSize(free)}")
        if free < minFreeBytes:
            short.append(f"{label} ({existing}): {_humanSize(free)} free")
    if short:
        raise RuntimeError(
            "Not enough free disk space to update; at least "
            f"{_humanSize(minFreeBytes)} is needed on each disk the update writes to: " + "; ".join(short)
            + ". Free some space (a full disk also stops PostgreSQL) or set SCIPIONAPI_UPDATE_MIN_FREE_GB."
        )


def _useUpdateTemp(tempDir: Path) -> Tuple[Optional[str], Optional[str]]:
    """Temporary files of the update (pip builds, the Web archive check) go under scipion_home, not /tmp. Returns
    what there was before, for _restoreTemp."""
    previous = (os.environ.get("TMPDIR"), tempfile.tempdir)
    tempDir.mkdir(parents=True, exist_ok=True)
    os.environ["TMPDIR"] = str(tempDir)
    tempfile.tempdir = str(tempDir)
    return previous


def _restoreTemp(previous: Tuple[Optional[str], Optional[str]]) -> None:
    """Back to the temporary folder there was before the update: the services it starts inherit this process's
    environment, and the update's own folder is removed when it ends (they then failed to make any temporary file:
    GPG, flatpak, pip builds...)."""
    environTmp, tempdir = previous
    if environTmp is None:
        os.environ.pop("TMPDIR", None)
    else:
        os.environ["TMPDIR"] = environTmp
    tempfile.tempdir = tempdir


def _cleanupWorkDirs(scipionHome: Path, keep: Optional[Path] = None) -> None:
    """Remove update work directories (downloads, extracted archives, temporary files); never reused."""
    workDir = _updatesDir(scipionHome) / "work"
    if not workDir.exists():
        return
    for path in workDir.iterdir():
        if path.is_dir() and (keep is None or path.resolve() != keep.resolve()):
            shutil.rmtree(path, ignore_errors=True)


def _cleanupOldBackups(scipionHome: Path, keepBackups: int) -> None:
    # cleanupOldBackups
    if keepBackups <= 0:
        _printInfo("Backup cleanup disabled.")
        return

    backupsDir = _updatesDir(scipionHome) / "backups"
    if not backupsDir.exists():
        _printInfo("No backup directory found.")
        return

    backups = sorted([path for path in backupsDir.iterdir() if path.is_dir()])
    removedCount = 0
    while len(backups) > keepBackups:
        oldest = backups.pop(0)
        shutil.rmtree(oldest, ignore_errors=True)
        removedCount += 1

    if removedCount:
        _printSuccess(f"Removed {removedCount} old backup(s).")
    else:
        _printInfo(f"Backup retention OK; keeping up to {keepBackups} backup(s).")


def _boolEnv(env: Dict[str, str], key: str, default: bool = False) -> bool:
    # readBoolEnv
    value = (env.get(key) or os.environ.get(key) or "").strip().lower()
    if not value:
        return default
    return value in {"1", "true", "yes", "on"}


def _intEnv(env: Dict[str, str], key: str, default: int) -> int:
    # readIntEnv
    try:
        return int((env.get(key) or os.environ.get(key) or "").strip() or default)
    except Exception:
        return default


def statusPath(scipionHome: Path) -> Path:
    """How the running (or last) update or rollback goes, as JSON: the web's Settings > Updates reads it."""
    return scipionHome / "updates" / "status.json"


def _sameBuild(env: Dict[str, str], includeApi: bool, includeWeb: bool, apiSha256: Optional[str],
               webSha256: Optional[str]) -> Optional[bool]:
    """Whether what would be updated is the build installed already; None when it cannot be told (no checksum
    published, or none kept by the installation)."""
    pairs = []
    if includeApi:
        pairs.append((env.get(release_check.INSTALLED_API_SHA_KEY), apiSha256))
    if includeWeb:
        pairs.append((env.get(release_check.INSTALLED_WEB_SHA_KEY), webSha256))
    if not pairs or any(not installed or not published for installed, published in pairs):
        return None
    return all(installed.lower() == published.lower() for installed, published in pairs)


def _goBack(failure: BaseException, repoRoot: Path, scipionHome: Path, env: Dict[str, str], backupRoot: Path,
            touched: Dict[str, bool], noRestart: bool) -> str:
    """A step failed with the services stopped: put back what the update had changed (from the backup it made)
    and start the services again. Returns what to tell: the failure, what was done, and what was not."""
    from scipionapi_cli import rollback as _rollback

    _printStep("Going back to the previous version")
    _printWarning(f"The update failed: {failure}")
    problems: List[str] = []
    backup = _rollback.Backup(Path(backupRoot))

    def attempt(what: str, action) -> None:
        try:
            action()
        except Exception as exc:
            problems.append(f"{what}: {exc}")
            _printWarning(f"Could not {what[0].lower() + what[1:]}: {exc}")

    # A failed start may have left some services running
    attempt("Stop what had started", stopCommand)
    if touched.get("api"):
        attempt("Put back the API files", lambda: _restoreApiBackup(repoRoot, Path(backupRoot)))
    if touched.get("packages"):
        attempt("Put back the Python packages",
                lambda: _installUpdatedApi(repoRoot, _rollback._coreRequirements(repoRoot, backup)[0]))
    if touched.get("web") and backup.hasWeb:
        attempt("Put back the web", lambda: _rollback._restoreWeb(backup, scipionHome, env))
    if not noRestart:
        attempt("Start the services", startCommand)

    lines = [str(failure), ""]
    if problems:
        lines.append("Going back to the previous version did not fully work:")
        lines += [f"- {problem}" for problem in problems]
        lines.append(f"Finish it with: scipionapi rollback --backup {backup.name}")
    else:
        lines.append("Nothing was lost: the previous version is back"
                     + ("" if noRestart else " and the services run again") + ".")
    if touched.get("api"):
        lines.append("Database migrations, if any ran, are not undone.")
    return "\n".join(lines)


def checkCommand() -> None:
    """`scipionapi update --check`: says whether a newer build is published, changing nothing."""
    _scipionHome, _envPath, env = _loadCurrentEnv(resolveRepoRoot())
    result = release_check.checkForUpdate(env)
    print(release_check.describe(result))
    if result["state"] != "current":
        print("Update with: scipionapi update")


def _checkReady(repoRoot: Path, scipionHome: Path, env: Dict[str, str], apiSourceRoot: Optional[Path],
                includeWeb: bool) -> None:
    """Everything the update needs once the services are stopped, checked while they still run: the update
    stops here, changing nothing, when any of it fails."""
    _printStep("Checking everything is ready")
    problems: List[str] = []
    webDist = Path(env.get("WEB_DIST_PATH") or (scipionHome / "web" / "dist")).expanduser()
    writable = [scipionHome / "updates"]
    if apiSourceRoot is not None:
        writable += [repoRoot, Path(sys.prefix)]
    if includeWeb:
        writable.append(webDist.parent)
    problems += preflight.checkWritable(writable)
    if apiSourceRoot is not None:
        problems += preflight.checkCommands(repoRoot)
        _printInfo("Checking the database answers")
        problems += preflight.checkDatabase(os.environ.get("DATABASE_URL") or env.get("DATABASE_URL"))
        newDependencies = _loadProjectDependencies(apiSourceRoot)
        coreRequirements = [item for item in newDependencies
                            if any(item.strip().startswith(f"{name} @") for name in SCIPION_CORE_NAMES)]
        _printInfo("Checking the Scipion core repositories answer")
        problems += preflight.checkGitSources(coreRequirements)
        _printInfo("Checking pip can get the Python packages of the new version")
        problems += preflight.checkPythonPackages(
            [item for item in newDependencies if item not in coreRequirements], apiSourceRoot)
    if problems:
        raise RuntimeError("The update stopped before changing anything; the services still run:\n- "
                           + "\n- ".join(problems))
    _printSuccess("Everything is ready.")


def _printResult(rows: List[Tuple[str, Any]]) -> None:
    # What the compact view shows at the end; a table otherwise
    if _progress.handle("result", rows, source=__name__):
        return
    _printKeyValueTable("Update summary", rows)


def updateCommand(
    version: str = "latest",
    baseUrl: Optional[str] = None,
    apiZipUrl: Optional[str] = None,
    webZipUrl: Optional[str] = None,
    apiOnly: bool = False,
    webOnly: bool = False,
    dryRun: bool = False,
    noRestart: bool = False,
    force: bool = False,
    verbose: bool = False,
) -> None:
    # updateCommand: compact view unless verbose or a dry run; everything goes to the log
    arguments = dict(version=version, baseUrl=baseUrl, apiZipUrl=apiZipUrl, webZipUrl=webZipUrl,
                     apiOnly=apiOnly, webOnly=webOnly, dryRun=dryRun, noRestart=noRestart, force=force)
    if verbose or dryRun:
        _updateCommand(**arguments)
        return
    scipionHome, _envPath, _env = _loadCurrentEnv(resolveRepoRoot())
    logPath = scipionHome / "logs" / f"update-{datetime.now().strftime('%Y%m%d-%H%M%S')}.log"
    with _progress.session("ScipionWeb update", logPath, ["scipionapi_cli.update"],
                           doneTitle="Update completed", failedTitle="Update failed",
                           statusPath=statusPath(scipionHome)):
        _updateCommand(**arguments)


def _updateCommand(
    version: str = "latest",
    baseUrl: Optional[str] = None,
    apiZipUrl: Optional[str] = None,
    webZipUrl: Optional[str] = None,
    apiOnly: bool = False,
    webOnly: bool = False,
    dryRun: bool = False,
    noRestart: bool = False,
    force: bool = False,
) -> None:
    # updateCommand
    if apiOnly and webOnly:
        raise RuntimeError("--api-only and --web-only cannot be used together.")

    _resetProgress()
    preflight.useEnvironmentTools()

    repoRoot = resolveRepoRoot()
    scipionHome, envPath, env = _loadCurrentEnv(repoRoot)

    explicitBaseUrl = _explicitBaseUrl(baseUrl, env)

    requestedVersionInput = (version or "").strip()
    if requestedVersionInput.lower() == "latest":
        requestedVersionInput = ""

    requestedVersion = _normalizeVersionTag(
        requestedVersionInput
        or env.get("SCIPIONAPI_UPDATE_VERSION")
        or os.environ.get("SCIPIONAPI_UPDATE_VERSION")
        or "latest"
    )
    timeoutSec = float(_intEnv(env, "SCIPIONAPI_UPDATE_TIMEOUT", 300))
    keepBackups = _intEnv(env, "SCIPIONAPI_UPDATE_KEEP_BACKUPS", 3)

    includeApi = not webOnly
    includeWeb = not apiOnly

    if not envPath.exists():
        raise RuntimeError(
            f"Environment file not found: {envPath}. "
            "Run `scipionapi install` or `scipionapi provision` before update."
        )

    _printStep("Finding the release", requestedVersion)
    effectiveBaseUrl, release, fallbackBaseUrl = _resolveSource(explicitBaseUrl, env, requestedVersion, timeoutSec)
    targetVersion, apiFile, webFile, apiSha256, webSha256 = release

    resolvedApiUrl = apiZipUrl or urljoin(effectiveBaseUrl, apiFile)
    resolvedWebUrl = webZipUrl or urljoin(effectiveBaseUrl, webFile)

    _printPanel(
        "ScipionAPI update",
        "This command updates the API source and/or the web dist while preserving "
        "SCIPION_HOME, projects, logs, database, and the current .env file. "
        "A filesystem backup is created before replacing managed files.",
    )
    _printKeyValueTable(
        "Update plan",
        [
            ("Repo root", repoRoot),
            ("SCIPION_HOME", scipionHome),
            ("Env file", envPath),
            ("Current API version", SCIPIONAPI_RELEASE_TAG),
            ("Target version", targetVersion),
            ("Base URL", effectiveBaseUrl),
            ("API archive", resolvedApiUrl if includeApi else "skipped"),
            ("API checksum", _formatChecksum(apiSha256) if includeApi else "skipped"),
            ("Web archive", resolvedWebUrl if includeWeb else "skipped"),
            ("Web checksum", _formatChecksum(webSha256) if includeWeb else "skipped"),
            ("Dry run", "yes" if dryRun else "no"),
            ("Restart services", "no" if noRestart else "yes"),
            ("Force reinstall", "yes" if force else "no"),
            ("Backups to keep", keepBackups),
        ],
    )

    sameBuild = _sameBuild(env, includeApi, includeWeb, apiSha256, webSha256)
    if sameBuild is True and not force:
        _printWarning("This installation already has this build. Use --force to install it again.")
        _printResult([("Version", f"{targetVersion} (already installed)")])
        return
    if sameBuild is None and SCIPIONAPI_RELEASE_TAG == targetVersion and not force and includeApi:
        # The published archives have no checksums: the version is all there is to go by
        _printWarning(
            "The installed API version already matches the target version. "
            "Use --force to reinstall the same version."
        )
        if not includeWeb:
            return

    spacePaths = {"scipion_home": scipionHome, "Python environment": Path(sys.prefix)}
    if dryRun:
        try:
            _checkFreeSpace(spacePaths, _minFreeBytes(env))
        except RuntimeError as exc:
            _printWarning(str(exc))
        _printSuccess("Dry run completed. No files were changed.")
        return
    # Leftovers of earlier updates (a failed one keeps its work directory) take space on the same disk
    _cleanupWorkDirs(scipionHome)
    _checkFreeSpace(spacePaths, _minFreeBytes(env))

    timestamp = datetime.utcnow().strftime("%Y%m%dT%H%M%SZ")
    workRoot = _updatesDir(scipionHome) / "work" / timestamp
    downloadsDir = workRoot / "downloads"
    extractDir = workRoot / "extract"
    downloadsDir.mkdir(parents=True, exist_ok=True)
    extractDir.mkdir(parents=True, exist_ok=True)
    previousTemp = _useUpdateTemp(workRoot / "tmp")

    apiZipPath = downloadsDir / Path(apiFile).name
    webZipPath = downloadsDir / Path(webFile).name

    try:
        _printStep("Preparing update workspace", str(workRoot))
        _printInfo(f"Downloads directory: {downloadsDir}")
        _printInfo(f"Extraction directory: {extractDir}")
        _printSuccess("Update workspace ready.")

        def downloadArchives(apiUrl, webUrl, apiChecksum, webChecksum):
            if includeApi:
                _printStep("Downloading API archive", apiUrl)
                _downloadFile(apiUrl, apiZipPath, timeoutSec=timeoutSec)
                _verifySha256(apiZipPath, apiChecksum)
            if includeWeb:
                _printStep("Downloading Web archive", webUrl)
                _downloadFile(webUrl, webZipPath, timeoutSec=timeoutSec)
                _verifySha256(webZipPath, webChecksum)

        try:
            downloadArchives(resolvedApiUrl, resolvedWebUrl, apiSha256, webSha256)
        except Exception as exc:
            # The release came from GitHub but its files did not: the same release from the CNB server
            if fallbackBaseUrl is None or apiZipUrl or webZipUrl:
                raise
            _printWarning(f"Could not download the release from GitHub ({exc}); using the CNB download server.")
            _, cnbApiFile, cnbWebFile, cnbApiSha, cnbWebSha = _resolveRelease(
                fallbackBaseUrl, targetVersion, timeoutSec=timeoutSec)
            downloadArchives(urljoin(fallbackBaseUrl, cnbApiFile), urljoin(fallbackBaseUrl, cnbWebFile),
                             cnbApiSha, cnbWebSha)

        apiSourceRoot: Optional[Path] = None
        if includeApi:
            apiExtractDir = extractDir / "api"
            _printStep("Extracting API archive", str(apiZipPath))
            _safeExtractZip(apiZipPath, apiExtractDir)
            apiSourceRoot = _normalizeApiSourceRoot(apiExtractDir)
            _printSuccess(f"API archive validated: {apiSourceRoot}")

        if includeWeb:
            _printStep("Validating Web archive", str(webZipPath))
            webDistRoot = _validateWebArchive(webZipPath)
            _printSuccess(f"Web archive validated: {webDistRoot}")

        _checkReady(repoRoot, scipionHome, env, apiSourceRoot if includeApi else None, includeWeb)

        _printStep("Creating backup")
        backupRoot = _backupCurrentInstall(
            repoRoot=repoRoot,
            scipionHome=scipionHome,
            env=env,
            timestamp=timestamp,
            includeApi=includeApi,
            includeWeb=includeWeb,
        )
        _printSuccess(f"Backup created: {backupRoot}")

        _printStep("Stopping services")
        stopCommand()
        _printSuccess("Services stopped or already inactive.")

        # How far it got, for going back when a later step fails
        touched = {"api": False, "packages": False, "web": False}
        try:
            if includeApi:
                assert apiSourceRoot is not None
                _printStep("Applying API update", str(apiSourceRoot))
                touched["api"] = True
                _applyApiUpdate(repoRoot, apiSourceRoot)
                _printSuccess("API managed files updated.")

                touched["packages"] = True
                _installUpdatedApi(repoRoot)
                _printSuccess("Updated API package installed.")

                _printStep("Running Alembic migrations")
                runAlembicUpgrade(repoRoot)
                _printSuccess("Database migrations completed.")

            if includeWeb:
                serveWeb = _boolEnv(env, "SERVE_WEB", False)
                if serveWeb:
                    apiBaseUrl = env.get("WEB_API_BASE_URL") or env.get("API_MOUNT_PATH") or "/api"
                    _printStep("Deploying updated Web dist", str(webZipPath))
                    touched["web"] = True
                    distPath = deployWebDist(
                        scipionHome=scipionHome,
                        webDist=webZipPath,
                        apiBaseUrl=apiBaseUrl,
                    )
                    writeEnvFile(
                        envPath,
                        {
                            "WEB_DIST_PATH": str(distPath),
                            "WEB_API_BASE_URL": apiBaseUrl,
                        },
                    )
                    exportEnvToOs(envPath)
                    _printSuccess(f"Web dist deployed: {distPath}")
                else:
                    _printWarning(
                        "SERVE_WEB is not enabled; Web archive was downloaded and validated but not deployed."
                    )

            if noRestart:
                _printWarning("Services were left stopped because --no-restart was used.")
            else:
                _printStep("Starting services")
                _restoreTemp(previousTemp)
                startCommand()
                _printSuccess("Services started.")

        except Exception as failure:
            # The services are stopped: going back to what ran before, and starting it, keeps the server up
            _restoreTemp(previousTemp)
            raise RuntimeError(_goBack(failure, repoRoot, scipionHome, env, backupRoot, touched, noRestart)) \
                from failure

        _printStep("Writing update metadata", str(envPath))
        updateMetadata = {
            "SCIPIONAPI_LAST_UPDATE_VERSION": targetVersion,
            "SCIPIONAPI_LAST_UPDATE_AT": timestamp,
            # Where it came from, for information only: SCIPIONAPI_UPDATE_BASE_URL would pin the next updates
            "SCIPIONAPI_LAST_UPDATE_SOURCE": effectiveBaseUrl,
        }
        # Which build is installed (a release can be published again under the same version)
        if includeApi:
            updateMetadata[release_check.INSTALLED_API_SHA_KEY] = _sha256(apiZipPath)
        if includeWeb:
            updateMetadata[release_check.INSTALLED_WEB_SHA_KEY] = _sha256(webZipPath)
        # Installations from before it get the setting, limiting nothing until it is changed
        if "SCIPIONWEB_DATA_ROOTS" not in readEnvFile(envPath):
            updateMetadata["SCIPIONWEB_DATA_ROOTS"] = "/"
        writeEnvFile(envPath, updateMetadata)
        _printSuccess("Update metadata written.")

        _printStep("Cleaning old backups")
        _cleanupOldBackups(scipionHome, keepBackups)
        _cleanupWorkDirs(scipionHome)

        resultRows: List[Tuple[str, Any]] = [("Version", targetVersion)]
        finalEnv = readEnvFile(envPath)
        apiPort = (finalEnv.get("API_PORT") or "").strip()
        if apiPort and (finalEnv.get("SERVE_WEB") or "").strip() == "1":
            resultRows.append(("Web", machineUrl(apiPort)))
        resultRows += [
            ("Updated", " + ".join(part for part, done in (("API", includeApi), ("Web", includeWeb)) if done)),
            ("Services", "stopped (start them with: scipionapi start)" if noRestart else "running"),
            ("Backup", backupRoot),
        ]
        _printResult(resultRows)
        _printPanel("Update completed", "ScipionAPI update finished successfully.")

    except Exception as exc:
        # The work directory stays for a look (the next update removes it), but not its temporary files
        shutil.rmtree(workRoot / "tmp", ignore_errors=True)
        _printPanel("Update failed", str(exc))
        raise