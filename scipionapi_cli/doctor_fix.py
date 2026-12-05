"""`scipionapi doctor --fix`: what the doctor found and can be put right here, and what to do by hand otherwise.

Only safe repairs on this installation: folders, pid files left behind, Scipion's config files and its Java. The
database, the services and the machine are never changed: for those it says what to run.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional

PID_CHECKS = {"API PID": "api.pid", "Plugin worker PID": "worker.pid", "Protocol worker PID": "protocol-worker.pid"}
FOLDER_CHECKS = ("SCIPION_HOME", "Config directory", "Logs directory", "Projects directory", "Software directory")


@dataclass
class Fix:
    what: str  # what it will do, in words
    action: Callable[[], None]


@dataclass
class Context:
    repoRoot: Path
    scipionHome: Path
    runDir: Path
    env: Dict[str, str]


def hint(name: str, state: str, detail: str) -> str:
    """What to do by hand about a problem --fix does not repair ('' when there is nothing to say)."""
    text = detail.lower()
    if name == "NVIDIA driver" and "mismatch" in text:
        return "The NVIDIA driver was updated and the machine not restarted: restart it (the GPUs work again then)."
    if name in ("NVIDIA GPU", "CUDA driver capability") and "nvidia-smi failed" in text:
        return "Follows from the NVIDIA driver above."
    if name in PID_CHECKS and "not found" in text:
        return "Not running: scipionapi start"
    if name == "PostgreSQL" and state == "FAIL":
        return "Start the database server (e.g. sudo systemctl start postgresql) and check DATABASE_URL in .env."
    if name == "Valkey" and state == "FAIL":
        return "Start the broker: scipionapi start starts it, or sudo systemctl start valkey-server."
    if name in ("API TCP", "API health") and state != "OK":
        return "Start the services: scipionapi start (or see scipionapi status)."
    if name == "Alembic" and state != "OK":
        return "Bring the database up to date: alembic upgrade head (from the installation folder)."
    if name.endswith("disk space") and state != "OK":
        return "Free some space there (old projects, scipion_home/updates/work)."
    if name == "Web dist" and state == "FAIL":
        return "Install the web again: scipionapi update --force"
    return ""


MIN_JAVA = 21


def _javaVersion(javaHome: Path) -> Optional[int]:
    from scipionapi_cli.bootstrap import _parseJavaMajorVersion

    try:
        proc = subprocess.run([str(javaHome / "bin" / "java"), "-version"], capture_output=True, text=True,
                              timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return _parseJavaMajorVersion((proc.stdout or "") + "\n" + (proc.stderr or "")) if proc.returncode == 0 else None


def findJavaHome() -> Optional[Path]:
    """A Java 21+ to use: this environment's first, else the machine's (the java on the PATH, its real folder)."""
    from scipionapi_cli import install

    candidates = [install._resolveManagedJavaHome()]
    onPath = shutil.which("java")
    if onPath:
        candidates.append(Path(os.path.realpath(onPath)).parent.parent)
    for javaHome in candidates:
        if javaHome is not None and (javaHome / "bin" / "java").is_file() and (_javaVersion(javaHome) or 0) >= MIN_JAVA:
            return javaHome
    return None


def _installJava(context: Context) -> Path:
    """OpenJDK 21 into this environment itself (conda), for a machine without a Java 21+."""
    from scipionapi_cli import doctor, install

    condaExe = doctor._resolveCondaExe(context.env)
    if not condaExe:
        raise RuntimeError("conda was not found to install Java; run scipionapi bootstrap")
    proc = subprocess.run([condaExe, "install", "-y", "-p", sys.prefix, "-c", "conda-forge", "openjdk=%d" % MIN_JAVA],
                          capture_output=True, text=True)
    if proc.returncode != 0:
        lines = [line for line in (proc.stderr or proc.stdout or "").splitlines() if line.strip()]
        raise RuntimeError("conda could not install openjdk: %s" % (lines[-1] if lines else "no output"))
    javaHome = install._resolveManagedJavaHome()
    if javaHome is None:
        raise RuntimeError("openjdk was installed but there is no java in %s/bin" % sys.prefix)
    return javaHome


def _javaFix(context: Context) -> Optional[Fix]:
    from scipionapi_cli import install

    configPath = context.scipionHome / "config" / "scipion.conf"
    if not configPath.exists():
        return None  # the config files' fix comes first; the next doctor sees Java
    found = findJavaHome()

    def setJavaHome() -> None:
        javaHome = found or _installJava(context)
        # The one configured is replaced (it is missing, old or broken: that is why it failed)
        text = configPath.read_text(encoding="utf-8")
        kept = [line for line in text.splitlines() if not re.match(r"(?i)^\s*SCIPION_JAVA_HOME\s*=", line)]
        configPath.write_text("\n".join(kept) + ("\n" if text.endswith("\n") else ""), encoding="utf-8")
        install._ensureScipionJavaHome(configPath, javaHome)

    if found is not None:
        return Fix("Set SCIPION_JAVA_HOME in scipion.conf to the Java %d+ found (%s)" % (MIN_JAVA, found),
                   setJavaHome)
    return Fix("Install Java %d in this environment (conda, openjdk) and set SCIPION_JAVA_HOME to it" % MIN_JAVA,
               setJavaHome)


def plan(rows, context: Context) -> List[Fix]:
    """The repairs for the problems found, in the order they are made."""
    fixes: List[Fix] = []
    problems = {name: (state, detail) for name, state, detail in rows if state != "OK"}

    for name in FOLDER_CHECKS:
        state, detail = problems.get(name, ("", ""))
        if detail.startswith("Missing: "):
            path = Path(detail[len("Missing: "):].strip())
            fixes.append(Fix("Create the folder %s" % path,
                             lambda path=path: path.mkdir(parents=True, exist_ok=True)))

    if "scipion.conf" in problems or "hosts.conf" in problems:
        def writeConfig() -> None:
            from scipionapi_cli import install

            install._ensureScipionConfigFiles(configDir=context.scipionHome / "config",
                                              condaActivationCmd=context.env.get("CONDA_ACTIVATION_CMD") or "")

        missing = " and ".join(name for name in ("scipion.conf", "hosts.conf") if name in problems)
        fixes.append(Fix("Write the default %s" % missing, writeConfig))

    if "Java runtime" in problems:
        fix = _javaFix(context)
        if fix is not None:
            fixes.append(fix)

    for name, fileName in PID_CHECKS.items():
        state, detail = problems.get(name, ("", ""))
        if detail.startswith(("Stale PID file", "Invalid PID file")):
            path = context.runDir / fileName
            fixes.append(Fix("Remove %s, left by a process that is gone" % path,
                             lambda path=path: path.unlink(missing_ok=True)))
    return fixes


def apply(fixes: List[Fix], say: Callable[[str, bool], None]) -> int:
    """Make each repair (one failing does not stop the others); returns how many failed."""
    failed = 0
    for fix in fixes:
        try:
            fix.action()
            say(fix.what, True)
        except Exception as exc:
            failed += 1
            say("%s: %s" % (fix.what, exc), False)
    return failed
