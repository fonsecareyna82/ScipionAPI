from pathlib import Path

import scipionapi_cli.doctor_fix as doctorFix
import scipionapi_cli.install as install


def _context(tmp_path):
    home = tmp_path / "scipion_home"
    (home / "config").mkdir(parents=True)
    runDir = tmp_path / ".run"
    runDir.mkdir()
    return doctorFix.Context(repoRoot=tmp_path, scipionHome=home, runDir=runDir, env={})


def test_MissingFoldersAndPidFilesLeftBehindAreRepaired(tmp_path):
    context = _context(tmp_path)
    logs = context.scipionHome / "logs"
    stale = context.runDir / "worker.pid"
    stale.write_text("999999")
    rows = [
        ("Logs directory", "WARN", "Missing: %s" % logs),
        ("Plugin worker PID", "WARN", "Stale PID file: %s pid=999999" % stale),
        # A service that is only stopped is started by hand, not here
        ("API PID", "WARN", "PID file not found: %s" % (context.runDir / "api.pid")),
        ("NVIDIA driver", "FAIL", "Failed to initialize NVML: Driver/library version mismatch"),
    ]

    fixes = doctorFix.plan(rows, context)
    said = []
    failed = doctorFix.apply(fixes, lambda what, done: said.append((what, done)))

    assert [fix.what for fix in fixes] == ["Create the folder %s" % logs,
                                           "Remove %s, left by a process that is gone" % stale]
    assert failed == 0 and all(done for _, done in said)
    assert logs.is_dir() and not stale.exists()


def test_JavaIsSetToTheEnvironmentsReplacingABrokenOne(tmp_path, monkeypatch):
    context = _context(tmp_path)
    jdk = tmp_path / "env"
    (jdk / "bin").mkdir(parents=True)
    (jdk / "bin" / "java").write_text("")
    (jdk / "bin" / "java").chmod(0o755)
    oldJdk = tmp_path / "old-jdk"
    (oldJdk / "bin").mkdir(parents=True)
    (oldJdk / "bin" / "java").write_text("")
    (oldJdk / "bin" / "java").chmod(0o755)
    conf = context.scipionHome / "config" / "scipion.conf"
    conf.write_text("[PYWORKFLOW]\nCONDA_ACTIVATION_CMD = x\nSCIPION_JAVA_HOME = %s\n" % oldJdk)
    monkeypatch.setattr(install, "_resolveManagedJavaHome", lambda: jdk)
    monkeypatch.setattr(doctorFix, "_javaVersion", lambda javaHome: 21)

    fixes = doctorFix.plan([("Java runtime", "FAIL", "Java 11 detected; Java 21+ is required")], context)
    doctorFix.apply(fixes, lambda what, done: None)

    text = conf.read_text()
    # The old one was valid as a path but too old: replaced, not kept
    assert "SCIPION_JAVA_HOME = %s" % jdk in text and str(oldJdk) not in text
    assert "CONDA_ACTIVATION_CMD = x" in text


def test_OneRepairFailingDoesNotStopTheOthers():
    made = []

    def broken():
        raise OSError("read-only file system")

    fixes = [doctorFix.Fix("first", broken), doctorFix.Fix("second", lambda: made.append("second"))]
    said = []

    assert doctorFix.apply(fixes, lambda what, done: said.append((what, done))) == 1
    assert made == ["second"]
    assert said == [("first: read-only file system", False), ("second", True)]


def test_WhatCannotBeRepairedHereSaysWhatToDo():
    assert "restart" in doctorFix.hint("NVIDIA driver", "FAIL", "Driver/library version mismatch")
    assert doctorFix.hint("API PID", "WARN", "PID file not found: /x/api.pid") == "Not running: scipionapi start"
    assert "alembic upgrade head" in doctorFix.hint("Alembic", "WARN", "abc · not at the latest migration")
    assert doctorFix.hint("Python", "OK", "3.11") == ""


def _fakeJdk(path):
    (path / "bin").mkdir(parents=True)
    (path / "bin" / "java").write_text("")
    (path / "bin" / "java").chmod(0o755)
    return path


def test_TheMachinesJavaIsUsedWhenTheEnvironmentHasNone(tmp_path, monkeypatch):
    # The servers' case: java 21 from the system packages, none in the environment
    context = _context(tmp_path)
    conf = context.scipionHome / "config" / "scipion.conf"
    conf.write_text("[PYWORKFLOW]\n")
    systemJdk = _fakeJdk(tmp_path / "usr" / "lib" / "jvm" / "java-21")
    (tmp_path / "usr" / "bin").mkdir(parents=True)
    (tmp_path / "usr" / "bin" / "java").symlink_to(systemJdk / "bin" / "java")
    monkeypatch.setattr(install, "_resolveManagedJavaHome", lambda: None)
    monkeypatch.setattr(doctorFix.shutil, "which", lambda name: str(tmp_path / "usr" / "bin" / "java"))
    monkeypatch.setattr(doctorFix, "_javaVersion", lambda javaHome: 21)

    fixes = doctorFix.plan([("Java runtime", "FAIL", "SCIPION_JAVA_HOME is not configured in scipion.conf")],
                           context)
    assert fixes[0].what == "Set SCIPION_JAVA_HOME in scipion.conf to the Java 21+ found (%s)" % systemJdk
    assert doctorFix.apply(fixes, lambda what, done: None) == 0
    assert "SCIPION_JAVA_HOME = %s" % systemJdk in conf.read_text()


def test_AnOldJavaOnTheMachineIsNotUsed(tmp_path, monkeypatch):
    oldJdk = _fakeJdk(tmp_path / "jdk11")
    monkeypatch.setattr(install, "_resolveManagedJavaHome", lambda: None)
    monkeypatch.setattr(doctorFix.shutil, "which", lambda name: str(oldJdk / "bin" / "java"))
    monkeypatch.setattr(doctorFix, "_javaVersion", lambda javaHome: 11)

    assert doctorFix.findJavaHome() is None


def test_WithoutAnyJavaItIsInstalledInTheEnvironment(tmp_path, monkeypatch):
    import subprocess
    import sys

    import scipionapi_cli.doctor as doctor

    context = _context(tmp_path)
    conf = context.scipionHome / "config" / "scipion.conf"
    conf.write_text("[PYWORKFLOW]\n")
    jdk = tmp_path / "env"
    ran = []
    monkeypatch.setattr(doctorFix, "findJavaHome", lambda: None)
    monkeypatch.setattr(install, "_resolveManagedJavaHome", lambda: jdk if ran else None)
    monkeypatch.setattr(doctor, "_resolveCondaExe", lambda env: "/conda/bin/conda")
    monkeypatch.setattr(doctorFix.subprocess, "run",
                        lambda args, **kwargs: ran.append(args) or subprocess.CompletedProcess(args, 0, "", ""))

    fixes = doctorFix.plan([("Java runtime", "FAIL", "SCIPION_JAVA_HOME is not configured in scipion.conf")],
                           context)
    assert fixes[0].what.startswith("Install Java 21")
    assert doctorFix.apply(fixes, lambda what, done: None) == 0

    # Into this environment itself, whatever java the PATH has
    assert ran == [["/conda/bin/conda", "install", "-y", "-p", sys.prefix, "-c", "conda-forge", "openjdk=21"]]
    assert "SCIPION_JAVA_HOME = %s" % jdk in conf.read_text()
