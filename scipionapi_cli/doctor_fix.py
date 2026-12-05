"""`scipionapi doctor --fix`: what the doctor found and can be put right here, and what to do by hand otherwise.

Only safe repairs on this installation: folders, pid files left behind, Scipion's config files and its Java. The
database, the services and the machine are never changed: for those it says what to run.
"""
from __future__ import annotations

import re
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


def _javaFix(context: Context) -> Optional[Fix]:
    from scipionapi_cli import install

    configPath = context.scipionHome / "config" / "scipion.conf"
    envJava = install._resolveManagedJavaHome()

    def setJavaHome() -> None:
        javaHome = install._resolveManagedJavaHome()
        if javaHome is None:
            from scipionapi_cli import bootstrap, doctor

            condaExe = doctor._resolveCondaExe(context.env)
            if not condaExe:
                raise RuntimeError("conda was not found to install Java; run scipionapi bootstrap")
            bootstrap._ensureJavaRuntime(condaExe, Path(sys.prefix).name)
            javaHome = install._resolveManagedJavaHome()
            if javaHome is None:
                raise RuntimeError("Java was installed but is not in %s" % sys.prefix)
        # The one configured is replaced (it is missing, old or broken: that is why it failed)
        text = configPath.read_text(encoding="utf-8")
        kept = [line for line in text.splitlines() if not re.match(r"(?i)^\s*SCIPION_JAVA_HOME\s*=", line)]
        configPath.write_text("\n".join(kept) + ("\n" if text.endswith("\n") else ""), encoding="utf-8")
        install._ensureScipionJavaHome(configPath, javaHome)

    if not configPath.exists():
        return None  # the config files' fix comes first; the next doctor sees Java
    if envJava is not None:
        return Fix("Set SCIPION_JAVA_HOME in scipion.conf to this environment's Java (%s)" % envJava, setJavaHome)
    return Fix("Install Java 21 in this environment (conda, openjdk) and set SCIPION_JAVA_HOME to it", setJavaHome)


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
