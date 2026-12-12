"""What the queue (SLURM) has now: its nodes, with the GPUs, cores and memory given to jobs, and the jobs.

A worker on a machine that can talk to the queue answers this with the machine's resources (report_node_resources).
Only the jobs of the account the worker runs as come with their details (folders, nodes, GPUs): the server ties them
to the protocols that sent them. The jobs of other accounts are only counted.

The queue is read in a thread and kept for a few seconds, so answering never waits long for a slow queue.
"""
import getpass
import logging
import re
import shutil
import subprocess
import threading
import time
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

COMMAND_TIMEOUT_SECONDS = 8
# How long what was read stays good, and how long an answer waits for a reading that is going on
FRESH_SECONDS = 10
WAIT_SECONDS = 1.0
# Most jobs of this account looked at in detail (to know their GPUs), and most of them sent
MAX_DETAILED_JOBS = 40
MAX_JOBS = 300

SEPARATOR = "|#|"
# Id, account, state, reason, partition, nodes, resources per node, cores, start, submit, time used, name,
# folder, script
JOB_FORMAT = SEPARATOR.join(["%i", "%u", "%T", "%r", "%P", "%N", "%b", "%C", "%S", "%V", "%M", "%j", "%Z", "%o"])
JOB_FIELDS = ["id", "account", "state", "reason", "partition", "nodes", "perNode", "cores", "start", "submit",
              "elapsed", "name", "folder", "script"]

GPU_COUNT = re.compile(r"gpu(?::[^:,()\s]+)?:(\d+)")
GPU_INDEXES = re.compile(r"gpu(?::[^:,()\s]+)?:\d+\(IDX:([^)]*)\)")


def _run(arguments: List[str]) -> Optional[str]:
    try:
        result = subprocess.run(arguments, capture_output=True, text=True, timeout=COMMAND_TIMEOUT_SECONDS)
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout if result.returncode == 0 else None


def gpuCount(text: Optional[str]) -> int:
    """GPUs in a SLURM resources text: "gpu:4", "gpu:a100:2(S:0-1)", "gres/gpu:1", "gpu:1,gpu:t4:1"."""
    return sum(int(count) for count in GPU_COUNT.findall(str(text or "").replace("gres/", "")))


def gpuIndexes(text: Optional[str]) -> List[str]:
    """The GPU numbers in "gpu:2(IDX:0-1)" or "gpu:2(IDX:0,3)"."""
    indexes: List[str] = []
    for group in GPU_INDEXES.findall(str(text or "")):
        for part in group.split(","):
            first, _, last = part.strip().partition("-")
            if first.isdigit() and last.isdigit():
                indexes.extend(str(number) for number in range(int(first), int(last) + 1))
            elif first.isdigit():
                indexes.append(first)
    return indexes


def _fields(line: str) -> Dict[str, str]:
    """The key=value pairs of a one-line scontrol record (values hold no spaces, except the OS one, not wanted)."""
    values: Dict[str, str] = {}
    for token in line.split():
        key, sep, value = token.partition("=")
        if sep and key and key not in values:
            values[key] = value
    return values


def _int(value: Any) -> Optional[int]:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def parseNodes(text: str) -> List[Dict[str, Any]]:
    """The nodes from `scontrol show node -o -d`."""
    nodes = []
    for line in text.splitlines():
        values = _fields(line)
        name = values.get("NodeName")
        if not name:
            continue
        memoryTotal = _int(values.get("RealMemory"))
        memoryGiven = _int(values.get("AllocMem"))
        nodes.append({
            "name": name,
            "state": values.get("State", "").lower(),
            "partitions": [part for part in values.get("Partitions", "").split(",") if part and part != "(null)"],
            "cpuTotal": _int(values.get("CPUTot")),
            "cpuGiven": _int(values.get("CPUAlloc")),
            "memoryTotalBytes": memoryTotal * 1024 * 1024 if memoryTotal is not None else None,
            "memoryGivenBytes": memoryGiven * 1024 * 1024 if memoryGiven is not None else None,
            "gpuTotal": gpuCount(values.get("Gres")),
            "gpuGiven": gpuCount(values.get("GresUsed")),
            "reason": values.get("Reason") or None,
        })
    return nodes


def parseJobs(text: str) -> List[Dict[str, str]]:
    jobs = []
    for line in text.splitlines():
        parts = line.split(SEPARATOR)
        if len(parts) != len(JOB_FIELDS) or not parts[0].strip():
            continue
        jobs.append({field: part.strip() for field, part in zip(JOB_FIELDS, parts)})
    return jobs


def jobGpus(text: str) -> Dict[str, List[str]]:
    """The GPU numbers a running job was given on each node, from `scontrol show job -d`."""
    given: Dict[str, List[str]] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("Nodes="):
            continue
        values = _fields(line)
        node = values.get("Nodes")
        indexes = gpuIndexes(values.get("GRES"))
        if node and indexes:
            given[node] = indexes
    return given


def _time(text: str) -> Optional[str]:
    return text if text and text[0].isdigit() and "T" in text else None


def readQueue(account: Optional[str] = None, squeue: Optional[str] = None,
              scontrol: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """The queue now, or None when this machine cannot talk to one."""
    squeue = squeue or shutil.which("squeue")
    scontrol = scontrol or shutil.which("scontrol")
    if not squeue or not scontrol:
        return None
    account = account or getpass.getuser()
    nodesText = _run([scontrol, "show", "node", "-o", "-d"])
    jobsText = _run([squeue, "-h", "-a", "-o", JOB_FORMAT])
    if nodesText is None or jobsText is None:
        return {"system": "SLURM", "error": "The queue did not answer", "nodes": [], "jobs": [],
                "othersRunning": 0, "othersPending": 0}

    jobs = []
    othersRunning = othersPending = 0
    for job in parseJobs(jobsText):
        state = job["state"].lower()
        if job["account"] != account:
            if state == "running":
                othersRunning += 1
            elif state == "pending":
                othersPending += 1
            continue
        if len(jobs) >= MAX_JOBS:
            continue
        jobs.append({
            "id": job["id"], "state": state, "reason": job["reason"] if job["reason"] not in ("None", "") else None,
            "partition": job["partition"] or None, "nodes": job["nodes"] or None, "gpus": gpuCount(job["perNode"]),
            "cores": _int(job["cores"]), "startedAt": _time(job["start"]) if state == "running" else None,
            "submittedAt": _time(job["submit"]), "elapsed": job["elapsed"] or None, "name": job["name"] or None,
            "folder": job["folder"] if job["folder"] not in ("", "(null)") else None,
            "script": job["script"] if job["script"] not in ("", "(null)") else None,
        })

    detailed = 0
    for job in jobs:
        if job["state"] != "running" or not job["gpus"] or detailed >= MAX_DETAILED_JOBS:
            continue
        detailed += 1
        details = _run([scontrol, "show", "job", "-d", job["id"]])
        if details:
            job["gpuIndexes"] = jobGpus(details)

    return {"system": "SLURM", "error": None, "account": account, "nodes": parseNodes(nodesText), "jobs": jobs,
            "othersRunning": othersRunning, "othersPending": othersPending}


class _QueueCache:
    """The last reading of the queue, refreshed in a thread when it gets old."""

    def __init__(self, reader=readQueue):
        self.reader = reader
        self.lock = threading.Lock()
        self.value: Optional[Dict[str, Any]] = None
        self.readAt = 0.0
        self.reading: Optional[threading.Thread] = None

    def _read(self) -> None:
        try:
            value = self.reader()
        except Exception as error:
            logger.warning("Could not read the queue", exc_info=True)
            value = {"system": "SLURM", "error": str(error), "nodes": [], "jobs": [],
                     "othersRunning": 0, "othersPending": 0}
        with self.lock:
            self.value = value
            self.readAt = time.monotonic()
            self.reading = None

    def get(self, wait: float = WAIT_SECONDS) -> Optional[Dict[str, Any]]:
        with self.lock:
            fresh = self.readAt and time.monotonic() - self.readAt < FRESH_SECONDS
            if not fresh and self.reading is None:
                self.reading = threading.Thread(target=self._read, name="queue-status", daemon=True)
                self.reading.start()
            reading = self.reading
            value = self.value
        if reading is not None and value is None:
            reading.join(wait)
            with self.lock:
                value = self.value
        return value


_cache = _QueueCache()


def queueSnapshot() -> Optional[Dict[str, Any]]:
    """The queue as last read (read again when old); None when there is no queue here."""
    if not shutil.which("squeue"):
        return None
    return _cache.get()
