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
import json
from urllib.error import URLError

import scipionapi_cli.doctor as doctor


def test_RevisionMissingMeansZero(tmp_path):
    row = doctor._checkRevisionFile(tmp_path, ".environment_revision", "Environment revision")

    assert row[1] == "OK"
    assert row[2].startswith("0 · not initialized")


def test_RevisionIsRead(tmp_path):
    (tmp_path / ".environment_revision").write_text("12", encoding="utf-8")

    row = doctor._checkRevisionFile(tmp_path, ".environment_revision", "Environment revision")

    assert row[1] == "OK"
    assert row[2].startswith("12 ·")


def test_InvalidRevisionFails(tmp_path):
    (tmp_path / ".environment_revision").write_text("invalid", encoding="utf-8")

    row = doctor._checkRevisionFile(tmp_path, ".environment_revision", "Environment revision")

    assert row[1] == "FAIL"


def test_RuntimeOverridesAreValidated(tmp_path):
    configDir = tmp_path / "config"
    configDir.mkdir()
    path = configDir / "scipionweb_environment.json"
    path.write_text(json.dumps({"SCIPION_JAVA_HOME": "/tmp/java", "CUSTOM_VAR": "value"}), encoding="utf-8")

    row = doctor._checkRuntimeOverrides(tmp_path)

    assert row[1] == "OK"
    assert row[2].startswith("2 configured")


def test_InvalidRuntimeOverridesFail(tmp_path):
    configDir = tmp_path / "config"
    configDir.mkdir()
    (configDir / "scipionweb_environment.json").write_text("{invalid", encoding="utf-8")

    row = doctor._checkRuntimeOverrides(tmp_path)

    assert row[1] == "FAIL"


def test_ApiHealthWarnsWhenUnavailable(monkeypatch):
    def unavailable(*args, **kwargs):
        raise URLError("connection refused")

    monkeypatch.setattr(doctor, "urlopen", unavailable)

    row = doctor._checkApiHealth({"API_HOST": "0.0.0.0", "API_PORT": "8080"})

    assert row[1] == "WARN"


def test_ApiHealthAcceptsScipionApi(monkeypatch):
    class Response:
        status = 200

        def getcode(self):
            return 200

        def read(self):
            return b'{"status":"ok","mode":"api-only"}'

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc_value, traceback):
            return False

    monkeypatch.setattr(doctor, "urlopen", lambda *args, **kwargs: Response())

    row = doctor._checkApiHealth({"API_HOST": "0.0.0.0", "API_PORT": "8080"})

    assert row[1] == "OK"
    assert "mode=api-only" in row[2]


def test_WritableDirectoryIsOk(tmp_path):
    row = doctor._checkDirectoryWritable(tmp_path, "Projects directory")

    assert row[1] == "OK"
    assert "Writable" in row[2]


def test_NonWritableDirectoryFails(tmp_path, monkeypatch):
    monkeypatch.setattr(doctor.os, "access", lambda path, mode: False)

    row = doctor._checkDirectoryWritable(tmp_path, "Projects directory")

    assert row[1] == "FAIL"
    assert "Not writable" in row[2]


def test_RuntimeDirectoryCanBeCreated(tmp_path, monkeypatch):
    monkeypatch.setattr(doctor.os, "access", lambda path, mode: True)

    row = doctor._checkRuntimeDirectory(tmp_path)

    assert row[1] == "OK"
    assert "Can be created" in row[2]


def test_DiskSpaceWarnsWhenLow(tmp_path, monkeypatch):
    class Usage:
        total = 100 * doctor._GIB
        used = 91 * doctor._GIB
        free = 9 * doctor._GIB

    monkeypatch.setattr(doctor.shutil, "disk_usage", lambda path: Usage())

    row = doctor._checkDiskSpace(tmp_path, "Disk space")

    assert row[1] == "WARN"
    assert "9.0 GiB free" in row[2]


def test_DiskSpaceFailsWhenCritical(tmp_path, monkeypatch):
    class Usage:
        total = 100 * doctor._GIB
        used = 99 * doctor._GIB
        free = 1 * doctor._GIB

    monkeypatch.setattr(doctor.shutil, "disk_usage", lambda path: Usage())

    row = doctor._checkDiskSpace(tmp_path, "Disk space")

    assert row[1] == "FAIL"
    assert "1.0 GiB free" in row[2]


def test_NvidiaGpuDetectedWithoutSmiFailsDriver(monkeypatch):
    monkeypatch.setattr(doctor, "_hasNvidiaDisplayDevice", lambda: True)
    monkeypatch.setattr(doctor.shutil, "which", lambda command: None)

    rows = doctor._checkNvidiaRuntime()

    gpuRow = next(row for row in rows if row[0] == "NVIDIA GPU")
    driverRow = next(row for row in rows if row[0] == "NVIDIA driver")

    assert gpuRow[1] == "OK"
    assert driverRow[1] == "FAIL"
    assert "nvidia-smi" in driverRow[2]


def test_NoNvidiaGpuWithoutSmiWarns(monkeypatch):
    monkeypatch.setattr(doctor, "_hasNvidiaDisplayDevice", lambda: False)
    monkeypatch.setattr(doctor.shutil, "which", lambda command: None)

    rows = doctor._checkNvidiaRuntime()

    gpuRow = next(row for row in rows if row[0] == "NVIDIA GPU")
    driverRow = next(row for row in rows if row[0] == "NVIDIA driver")

    assert gpuRow[1] == "WARN"
    assert driverRow[1] == "WARN"


def test_NvidiaRuntimeReportsGpuDriverAndCuda(monkeypatch):
    class Result:
        def __init__(self, stdout="", stderr="", returncode=0):
            self.stdout = stdout
            self.stderr = stderr
            self.returncode = returncode

    def fakeRunCmd(args, **kwargs):
        if any(str(arg).startswith("--query-gpu=") for arg in args):
            return Result(
                stdout="0, NVIDIA RTX 4090, 24564, 580.82.09\n",
            )

        return Result(
            stdout="NVIDIA-SMI 580.82.09    Driver Version: 580.82.09    CUDA Version: 13.0\n",
        )

    monkeypatch.setattr(doctor, "_hasNvidiaDisplayDevice", lambda: True)
    monkeypatch.setattr(doctor.shutil, "which", lambda command: "/usr/bin/nvidia-smi")
    monkeypatch.setattr(doctor, "runCmd", fakeRunCmd)

    rows = doctor._checkNvidiaRuntime()

    gpuRow = next(row for row in rows if row[0] == "NVIDIA GPU")
    driverRow = next(row for row in rows if row[0] == "NVIDIA driver")
    cudaRow = next(row for row in rows if row[0] == "CUDA driver capability")

    assert gpuRow[1] == "OK"
    assert "NVIDIA RTX 4090" in gpuRow[2]

    assert driverRow[1] == "OK"
    assert "580.82.09" in driverRow[2]

    assert cudaRow[1] == "OK"
    assert "CUDA 13.0" in cudaRow[2]


def test_CudaToolkitWarnsWhenNvccMissing(monkeypatch):
    monkeypatch.setattr(doctor.shutil, "which", lambda command: None)

    row = doctor._checkCudaToolkit()

    assert row[1] == "WARN"
    assert "nvcc not found" in row[2]


def test_CudaToolkitReportsVersion(monkeypatch):
    class Result:
        stdout = "Cuda compilation tools, release 12.4, V12.4.131"
        stderr = ""
        returncode = 0

    monkeypatch.setattr(doctor.shutil, "which", lambda command: "/usr/local/cuda/bin/nvcc")
    monkeypatch.setattr(doctor, "runCmd", lambda *args, **kwargs: Result())

    row = doctor._checkCudaToolkit()

    assert row[1] == "OK"
    assert "CUDA 12.4" in row[2]


def test_CudaVisibilityWarnsWhenDisabled(monkeypatch):
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "-1")

    row = doctor._checkCudaVisibility()

    assert row[1] == "WARN"
    assert "explicitly hidden" in row[2]


def test_CudaVisibilityReportsSelectedDevices(monkeypatch):
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "0,2")

    row = doctor._checkCudaVisibility()

    assert row[1] == "OK"
    assert "0,2" in row[2]


def test_PostgresReportsServerAndLatency(monkeypatch):
    class Cursor:
        def execute(self, query):
            pass

        def fetchone(self):
            return "scipion_db", "scipion_user", "16.9"

        def close(self):
            pass

    class Connection:
        def cursor(self):
            return Cursor()

        def close(self):
            pass

    class Psycopg2:
        @staticmethod
        def connect(*args, **kwargs):
            return Connection()

    times = iter([1.000, 1.010, 2.000, 2.005])

    monkeypatch.setitem(__import__("sys").modules, "psycopg2", Psycopg2())
    monkeypatch.setattr(doctor.time, "perf_counter", lambda: next(times))

    rows = doctor._checkPostgres(
        {"DATABASE_URL": "postgresql://user:pass@localhost/db"}
    )

    serviceRow = next(row for row in rows if row[0] == "PostgreSQL")
    latencyRow = next(row for row in rows if row[0] == "PostgreSQL latency")

    assert serviceRow[1] == "OK"
    assert "PostgreSQL 16.9" in serviceRow[2]
    assert "database=scipion_db" in serviceRow[2]

    assert latencyRow[1] == "OK"
    assert "connect=10.0 ms" in latencyRow[2]
    assert "query=5.0 ms" in latencyRow[2]


def test_PostgresSlowQueryWarns(monkeypatch):
    class Cursor:
        def execute(self, query):
            pass

        def fetchone(self):
            return "scipion_db", "scipion_user", "16.9"

        def close(self):
            pass

    class Connection:
        def cursor(self):
            return Cursor()

        def close(self):
            pass

    class Psycopg2:
        @staticmethod
        def connect(*args, **kwargs):
            return Connection()

    times = iter([1.000, 1.010, 2.000, 2.250])

    monkeypatch.setitem(__import__("sys").modules, "psycopg2", Psycopg2())
    monkeypatch.setattr(doctor.time, "perf_counter", lambda: next(times))

    rows = doctor._checkPostgres(
        {"DATABASE_URL": "postgresql://user:pass@localhost/db"}
    )

    latencyRow = next(row for row in rows if row[0] == "PostgreSQL latency")

    assert latencyRow[1] == "WARN"
    assert "query=250.0 ms" in latencyRow[2]


def test_ValkeyReportsPingVersionAndLatency(monkeypatch):
    class Client:
        def ping(self):
            return True

        def info(self, section=None):
            return {
                "server_name": "valkey",
                "valkey_version": "8.1.3",
            }

        def close(self):
            pass

    class Redis:
        class Redis:
            @staticmethod
            def from_url(*args, **kwargs):
                return Client()

    times = iter([1.000, 1.003])

    monkeypatch.setitem(__import__("sys").modules, "redis", Redis())
    monkeypatch.setattr(doctor.time, "perf_counter", lambda: next(times))

    rows = doctor._checkValkey(
        {"BROKER_URL": "redis://localhost:6379/0"}
    )

    serviceRow = next(row for row in rows if row[0] == "Valkey")
    latencyRow = next(row for row in rows if row[0] == "Valkey latency")

    assert serviceRow[1] == "OK"
    assert "PONG" in serviceRow[2]
    assert "valkey 8.1.3" in serviceRow[2]

    assert latencyRow[1] == "OK"
    assert "PING=3.0 ms" in latencyRow[2]


def test_ValkeySlowPingWarns(monkeypatch):
    class Client:
        def ping(self):
            return True

        def info(self, section=None):
            return {"redis_version": "8.0.0"}

        def close(self):
            pass

    class Redis:
        class Redis:
            @staticmethod
            def from_url(*args, **kwargs):
                return Client()

    times = iter([1.000, 1.150])

    monkeypatch.setitem(__import__("sys").modules, "redis", Redis())
    monkeypatch.setattr(doctor.time, "perf_counter", lambda: next(times))

    rows = doctor._checkValkey(
        {"BROKER_URL": "redis://localhost:6379/0"}
    )

    latencyRow = next(row for row in rows if row[0] == "Valkey latency")

    assert latencyRow[1] == "WARN"
    assert "PING=150.0 ms" in latencyRow[2]


def test_DeploymentModeDefaultsToSingleNode(monkeypatch):
    monkeypatch.delenv("SCIPIONAPI_DEPLOYMENT_MODE", raising=False)

    mode, warning = doctor._resolveDeploymentMode({})

    assert mode == "single-node"
    assert warning is None


def test_DeploymentModeReadsMultiNode(monkeypatch):
    monkeypatch.delenv("SCIPIONAPI_DEPLOYMENT_MODE", raising=False)

    mode, warning = doctor._resolveDeploymentMode(
        {"SCIPIONAPI_DEPLOYMENT_MODE": "multi-node"}
    )

    assert mode == "multi-node"
    assert warning is None


def test_DeploymentModeWarnsOnUnrecognizedValue(monkeypatch):
    monkeypatch.delenv("SCIPIONAPI_DEPLOYMENT_MODE", raising=False)

    mode, warning = doctor._resolveDeploymentMode(
        {"SCIPIONAPI_DEPLOYMENT_MODE": "cluster"}
    )

    assert mode == "single-node"
    assert warning is not None
    assert warning[1] == "WARN"
    assert "cluster" in warning[2]


def test_SharedEndpointOnLoopbackIsRightForSingleNode():
    row = doctor._checkSharedEndpoint(
        "redis://localhost:6379/0",
        "BROKER_URL",
        "Broker reachability",
        "single-node",
    )

    assert row[1] == "OK"
    assert "localhost" in row[2] and "before adding another node" in row[2]


def test_SharedEndpointFailsOnLoopbackForMultiNode():
    row = doctor._checkSharedEndpoint(
        "postgresql://user:pass@127.0.0.1/db",
        "DATABASE_URL",
        "Database reachability",
        "multi-node",
    )

    assert row[1] == "FAIL"
    assert "127.0.0.1" in row[2]


def test_SharedEndpointOkOnRoutableHost():
    row = doctor._checkSharedEndpoint(
        "redis://redis.internal.example.com:6379/0",
        "BROKER_URL",
        "Broker reachability",
        "multi-node",
    )

    assert row[1] == "OK"
    assert "redis.internal.example.com" in row[2]


def test_SharedEndpointSkippedWhenUrlMissing():
    row = doctor._checkSharedEndpoint(
        "",
        "BROKER_URL",
        "Broker reachability",
        "multi-node",
    )

    assert row is None


def test_SharedProjectsFilesystemOkOnNetworkFsForMultiNode(tmp_path, monkeypatch):
    monkeypatch.setattr(doctor, "_readMountFsType", lambda path: "nfs4")

    row = doctor._checkSharedProjectsFilesystem(tmp_path, "multi-node")

    assert row[1] == "OK"
    assert "nfs4" in row[2]


def test_SharedProjectsFilesystemFailsOnLocalFsForMultiNode(tmp_path, monkeypatch):
    monkeypatch.setattr(doctor, "_readMountFsType", lambda path: "ext4")

    row = doctor._checkSharedProjectsFilesystem(tmp_path, "multi-node")

    assert row[1] == "FAIL"
    assert "ext4" in row[2]


def test_SharedProjectsFilesystemOkOnLocalFsForSingleNode(tmp_path, monkeypatch):
    monkeypatch.setattr(doctor, "_readMountFsType", lambda path: "ext4")

    row = doctor._checkSharedProjectsFilesystem(tmp_path, "single-node")

    assert row[1] == "OK"


def test_SharedProjectsFilesystemWarnsWhenFsTypeUnknown(tmp_path, monkeypatch):
    monkeypatch.setattr(doctor, "_readMountFsType", lambda path: None)

    row = doctor._checkSharedProjectsFilesystem(tmp_path, "multi-node")

    assert row[1] == "WARN"


def test_MultiNodeReadinessAggregatesRows(tmp_path, monkeypatch):
    monkeypatch.setattr(doctor, "_readMountFsType", lambda path: "nfs")

    rows = doctor._checkMultiNodeReadiness(
        {
            "SCIPIONAPI_DEPLOYMENT_MODE": "multi-node",
            "BROKER_URL": "redis://localhost:6379/0",
            "DATABASE_URL": "postgresql://user:pass@db.internal:5432/db",
            "PROJECTS_PATH": str(tmp_path),
        },
        tmp_path,
    )

    names = {row[0] for row in rows}
    assert "Deployment mode" in names
    assert "Broker reachability" in names
    assert "Database reachability" in names
    assert "Projects filesystem" in names

    brokerRow = next(row for row in rows if row[0] == "Broker reachability")
    databaseRow = next(row for row in rows if row[0] == "Database reachability")

    assert brokerRow[1] == "FAIL"
    assert databaseRow[1] == "OK"


def test_ScipionCoreVersionsAreReported(monkeypatch):
    versions = {
        "scipionapi": "4.0.0",
        "scipion-pyworkflow": "3.10.0",
        "scipion-em": "3.10.0",
        "scipion-app": "3.10.0",
    }

    monkeypatch.setattr(
        doctor.importlib.metadata,
        "version",
        lambda name: versions[name],
    )

    row = doctor._checkScipionCoreVersions()

    assert row[1] == "OK"
    assert "ScipionAPI 4.0.0" in row[2]
    assert "scipion-pyworkflow 3.10.0" in row[2]
    assert "scipion-em 3.10.0" in row[2]
    assert "scipion-app 3.10.0" in row[2]





def test_ViewersInTheBrowserAreOptional(tmp_path, monkeypatch):
    monkeypatch.setattr(doctor.shutil, "which", lambda name: None)
    name, status, detail = doctor._checkRemoteViewers()
    assert status == "WARN" and "Optional" in detail

    # Xpra without its web page cannot show anything in the browser
    monkeypatch.setattr(doctor.shutil, "which", lambda name: "/usr/bin/xpra")
    monkeypatch.setattr(doctor, "_XPRA_WEB_PAGES", (tmp_path / "www",))
    assert "xpra-html5" in doctor._checkRemoteViewers()[2]

    (tmp_path / "www").mkdir()
    (tmp_path / "www" / "index.html").write_text("<html></html>")
    assert doctor._checkRemoteViewers()[1] == "OK"


def test_TheDoctorTellsWhenTheSchedulerIsNotSetUp(tmp_path, monkeypatch):
    from app.backend.api.services import host_detection_service as detection
    from scipionapi_cli import doctor

    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "hosts.conf").write_text('[localhost]\nQUEUES = { "default": {} }\n')
    monkeypatch.setattr(detection.shutil, "which", lambda command: f"/usr/bin/{command}"
                        if command in ("sbatch", "squeue", "sinfo") else None)
    row = doctor._checkHostQueues(tmp_path)
    assert "not set up" in str(row) and "Detect" in str(row)


def _recordingConsole(monkeypatch):
    from rich.console import Console

    console = Console(record=True, width=120, force_terminal=False)
    monkeypatch.setattr(doctor, "_console", console)
    monkeypatch.setattr(doctor, "_HAS_RICH", True)
    return console


def test_TheReportListsOnlyWhatIsNotOkByGroup(monkeypatch):
    console = _recordingConsole(monkeypatch)
    results = doctor._runGroups([
        ("Installation", lambda: [doctor._ok("Python", "3.11"), doctor._ok("Conda", "found")]),
        ("GPU and Java", lambda: [doctor._fail("Java runtime", "SCIPION_JAVA_HOME is not configured"),
                                  doctor._warn("CUDA toolkit", "nvcc not found")]),
        ("Services", lambda: 1 / 0),
    ])

    doctor._printReport(results)
    text = console.export_text()

    assert "Installation" in text and "2 OK" in text
    assert "Python" not in text  # what is OK is only counted
    assert "Java runtime" in text and "SCIPION_JAVA_HOME is not configured" in text
    assert "1 warning · 1 failed" in text
    # A check that breaks is a failure of its group, the others still run
    assert "The check itself failed" in text


def test_AlembicSaysWhenTheDatabaseIsBehindWithoutItsInfoLines(monkeypatch):
    import subprocess

    monkeypatch.setattr(doctor, "runCmd", lambda *args, **kwargs: subprocess.CompletedProcess(
        args, 0, "INFO  [alembic.runtime.migration] Context impl PostgresqlImpl.\nb4d8e2f6a913\n", ""))

    name, state, detail = doctor._checkAlembic(doctor.Path("."))

    assert state == "WARN" and "INFO" not in detail
    assert detail.startswith("b4d8e2f6a913") and "alembic upgrade head" in detail
