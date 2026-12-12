"""What the machines have in use right now, for everyone: processors, memory, disks and each GPU with whose run
holds it, the runs going on and the protocols waiting (and why).

Each worker reports its own machine (report_node_resources); a process on a GPU is tied to its run by the worker
process the run recorded (pid on that host) being the process or one it descends from. A run given GPUs on its
machine (not through a queue) holds them even while idle.

A worker on a machine that can talk to a queue (SLURM) also reports the queue: its nodes with what is given to jobs,
and the jobs of the account ScipionWeb runs as. A job is tied to the protocol that sent it by its script, which
lives in the protocol's folder (<project>/Runs/000123_Class/logs/).

Privacy: who may see everyone's computing (storage.view) sees every run; anyone else sees their own runs in full
and the others only as "another user" (no name, project or protocol), and only their own waiting protocols. Jobs
in the queue follow the same rule; the jobs of other accounts are only counted.
"""
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from app.backend.api.permissions import hasPermission
from app.backend.api.services.compute_usage import staleSeconds
from app.backend.mapper.resources_mapper import ResourcesPostgresqlMapper

VIEW_ALL_PERMISSION = "storage.view"


def _iso(value: Any) -> Any:
    return value.isoformat() if isinstance(value, datetime) else value


def _name(row: Dict[str, Any]) -> str:
    name = " ".join(part for part in (row.get("userFirstName"), row.get("userLastName"))
                    if part and str(part).strip()).strip()
    return name or row.get("userEmail") or "Unknown user"


def _projectName(path: Any) -> Optional[str]:
    text = str(path or "").rstrip("/")
    return Path(text).name or text or None


def collectReports(replies: Iterable[Any]) -> List[Dict[str, Any]]:
    """One report per machine from the workers' replies (several workers of a machine answer the same)."""
    byHost: Dict[str, Dict[str, Any]] = {}
    for envelope in replies or []:
        if not isinstance(envelope, dict):
            continue
        for workerName, payload in envelope.items():
            if not isinstance(payload, dict):
                continue
            host = str(payload.get("hostname") or "").strip() or str(workerName or "").partition("@")[2].strip()
            if host and (host not in byHost or byHost[host].get("error")):
                byHost[host] = dict(payload, hostname=host)
    return [byHost[host] for host in sorted(byHost)]


def _runOut(run: Dict[str, Any], visible: bool, mine: bool) -> Dict[str, Any]:
    out = {"id": int(run["id"]), "mine": mine, "host": run.get("host"), "gpus": int(run.get("gpus") or 0),
           "gpuIds": [gpu for gpu in str(run.get("gpuIds") or "").split(",") if gpu],
           "queued": bool(run.get("queueName")), "startedAt": _iso(run.get("startedAt")),
           "streaming": bool(run.get("streaming"))}
    if visible:
        out.update({"userId": run.get("userId"), "userName": _name(run), "projectId": run.get("projectId"),
                    "projectName": _projectName(run.get("projectPath")), "protocolId": run.get("protocolId"),
                    "protocolClassName": run.get("protocolClassName"), "protocolLabel": run.get("protocolLabel"),
                    "queueName": run.get("queueName"), "queueJobId": run.get("queueJobId")})
    return out


def _waitReason(row: Dict[str, Any], job: Optional[Dict[str, Any]] = None) -> str:
    if job is not None:
        where = " %s" % job["partition"] if job.get("partition") else ""
        if job.get("state") == "running":
            return "Starting in the queue%s on %s" % (where, job.get("nodes") or "a node")
        return "Waits in the queue%s%s" % (where, ": %s" % job["reason"] if job.get("reason") else "")
    slot = row.get("waitingForSlot")
    if isinstance(slot, dict) and slot.get("limit"):
        return "Waits for a free run slot: %s of %s in use" % (slot.get("inUse"), slot.get("limit"))
    if row.get("status") == "scheduled":
        return "Waits for its inputs"
    return "Waits for a free worker"


def _gpuView(gpu: Dict[str, Any], hostRuns: List[Dict[str, Any]], runsOut: Dict[int, Dict[str, Any]],
             seeAll: bool) -> Dict[str, Any]:
    byPid = {int(run["pid"]): run for run in hostRuns if run.get("pid")}
    uses: List[Dict[str, Any]] = []
    holding = set()
    for process in gpu.get("processes") or []:
        chain = [int(process.get("pid") or 0)] + [int(pid) for pid in process.get("ancestors") or []]
        run = next((byPid[pid] for pid in chain if pid in byPid), None)
        if run is not None:
            holding.add(int(run["id"]))
            existing = next((use for use in uses if use.get("run", {}).get("id") == int(run["id"])), None)
            if existing:
                existing["memoryBytes"] += int(process.get("memoryBytes") or 0)
            else:
                uses.append({"kind": "run", "run": runsOut[int(run["id"])],
                             "memoryBytes": int(process.get("memoryBytes") or 0)})
        else:
            use = {"kind": "other", "memoryBytes": int(process.get("memoryBytes") or 0)}
            if seeAll:
                use["pid"] = process.get("pid")
            uses.append(use)
    # Given to a run (on this machine, not through a queue) that does not use it now
    for run in hostRuns:
        ids = [gpu for gpu in str(run.get("gpuIds") or "").split(",") if gpu]
        if not run.get("queueName") and str(gpu.get("index")) in ids and int(run["id"]) not in holding:
            uses.append({"kind": "reserved", "run": runsOut[int(run["id"])], "memoryBytes": 0})
    state = "free"
    if any(use["kind"] in ("run", "other") for use in uses):
        state = "busy"
    elif uses:
        state = "reserved"
    view = {key: gpu.get(key) for key in ("index", "name", "busy", "memoryUsedBytes", "memoryTotalBytes",
                                          "temperature")}
    view.update(state=state, uses=uses)
    return view


# The folder of a protocol in a path: <project>/Runs/000123_Class/...
RUN_FOLDER = re.compile(r"^(.*?)/Runs/0*(\d+)_[^/]+(?:/|$)")

# Why SLURM keeps a job waiting, in words
QUEUE_REASONS = {
    "Resources": "waits for free GPUs, cores or memory",
    "Priority": "other jobs go first",
    "Dependency": "waits for another job to end",
    "BeginTime": "waits for the time it should start",
    "ReqNodeNotAvail": "the nodes it needs are not available",
    "PartitionDown": "its partition is down",
    "PartitionInactive": "its partition is not active",
    "PartitionNodeLimit": "it asks for more nodes than its partition allows",
    "PartitionTimeLimit": "it asks for more time than its partition allows",
    "JobHeldUser": "held",
    "JobHeldAdmin": "held by the administrator",
    "launch failed requeued held": "held after it failed to start",
    "NodeDown": "a node it needs is down",
}


def queueReason(reason: Optional[str]) -> Optional[str]:
    text = str(reason or "").strip()
    if not text or text == "None":
        return None
    if text in QUEUE_REASONS:
        return QUEUE_REASONS[text]
    if text.startswith(("QOS", "Assoc")):
        return "a limit of the queue for this account (%s)" % text
    return text


def sentFrom(job: Dict[str, Any]) -> Optional[Tuple[str, str]]:
    """The project folder and the protocol a job was sent from, by its script (else its folder)."""
    for path in (job.get("script"), job.get("folder")):
        match = RUN_FOLDER.match(str(path or ""))
        if match:
            return os.path.normpath(match.group(1)), match.group(2)
    return None


def _clusters(reports: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """One queue per cluster (every machine that can talk to the same queue reports it)."""
    byNodes: Dict[Tuple[str, ...], Dict[str, Any]] = {}
    for report in reports:
        queue = report.get("queue")
        if not isinstance(queue, dict):
            continue
        key = tuple(sorted(str(node.get("name")) for node in queue.get("nodes") or [])) or (report.get("hostname"),)
        if key not in byNodes or (byNodes[key].get("error") and not queue.get("error")):
            byNodes[key] = dict(queue, reportedBy=report.get("hostname"))
    return [byNodes[key] for key in sorted(byNodes)]


def _projectsByFolder(mapper: ResourcesPostgresqlMapper) -> Dict[str, Dict[str, Any]]:
    byFolder: Dict[str, Dict[str, Any]] = {}
    root = None
    for project in mapper.projects():
        name = os.path.expanduser(str(project.get("name") or "").strip())
        if not name:
            continue
        if not os.path.isabs(name):
            # A project named by its folder in the projects folder
            if root is None:
                from app.backend.api.services.project_storage import projectsRoot

                root = str(projectsRoot())
            name = os.path.join(root, name)
        for folder in {os.path.normpath(name), os.path.realpath(name)}:
            byFolder.setdefault(folder, project)
    return byFolder


def queueViews(mapper: ResourcesPostgresqlMapper, reports: List[Dict[str, Any]], userId: int,
               seeAll: bool) -> List[Dict[str, Any]]:
    """Each queue: its nodes, the jobs of ScipionWeb's protocols the user may see, and how many others."""
    clusters = _clusters(reports)
    if not clusters:
        return []
    sent = {}
    for queue in clusters:
        for job in queue.get("jobs") or []:
            origin = sentFrom(job)
            if origin:
                sent[(queue.get("reportedBy"), job.get("id"))] = origin

    projects = _projectsByFolder(mapper) if sent else {}
    origins = {}
    for key, (folder, protocolId) in sent.items():
        project = projects.get(folder) or projects.get(os.path.realpath(folder))
        if project:
            origins[key] = (int(project["id"]), protocolId)
    protocols = {}
    if origins:
        rows = mapper.queueProtocols(sorted({projectId for projectId, _ in origins.values()}),
                                     sorted({protocolId for _, protocolId in origins.values()}))
        protocols = {(int(row["projectId"]), str(row["protocolId"])): row for row in rows}

    views = []
    for queue in clusters:
        jobs = []
        othersRunning = int(queue.get("othersRunning") or 0)
        othersPending = int(queue.get("othersPending") or 0)
        for job in queue.get("jobs") or []:
            row = protocols.get(origins.get((queue.get("reportedBy"), job.get("id"))))
            mine = bool(row) and row.get("userId") is not None and int(row["userId"]) == userId
            if not row or not (seeAll or mine):
                if job.get("state") == "running":
                    othersRunning += 1
                elif job.get("state") == "pending":
                    othersPending += 1
                continue
            jobs.append({
                "id": job.get("id"), "state": job.get("state"), "reason": queueReason(job.get("reason"))
                if job.get("state") == "pending" else None, "partition": job.get("partition"),
                "nodes": job.get("nodes"), "gpus": int(job.get("gpus") or 0),
                "gpuIndexes": job.get("gpuIndexes") or {}, "cores": job.get("cores"),
                "startedAt": job.get("startedAt"), "submittedAt": job.get("submittedAt"), "mine": mine,
                "userName": _name(row), "projectId": row.get("projectId"),
                "projectName": _projectName(row.get("projectPath")), "protocolId": row.get("protocolId"),
                "protocolClassName": row.get("protocolClassName"), "protocolLabel": row.get("protocolLabel"),
            })
        views.append({"system": queue.get("system") or "SLURM", "error": queue.get("error"),
                      "reportedBy": queue.get("reportedBy"), "nodes": queue.get("nodes") or [], "jobs": jobs,
                      "othersRunning": othersRunning, "othersPending": othersPending})
    return views


def resourcesView(db, user: Dict[str, Any], reports: List[Dict[str, Any]], available: bool = True,
                  error: Optional[str] = None) -> Dict[str, Any]:
    seeAll = hasPermission(user, VIEW_ALL_PERMISSION)
    userId = int(user["id"])
    mapper = ResourcesPostgresqlMapper(db)
    runs = mapper.openRuns(staleSeconds())
    runsOut = {}
    for run in runs:
        mine = run.get("userId") is not None and int(run["userId"]) == userId
        runsOut[int(run["id"])] = _runOut(run, seeAll or mine, mine)

    machines = []
    for report in reports:
        host = report.get("hostname")
        hostRuns = [run for run in runs if run.get("host") == host]
        machine = {key: report.get(key) for key in ("hostname", "error", "cpuCount", "load1", "load5",
                                                    "memoryTotalBytes", "memoryAvailableBytes", "gpuError")}
        machine["disks"] = report.get("disks") or []
        machine["gpus"] = [_gpuView(gpu, hostRuns, runsOut, seeAll) for gpu in report.get("gpus") or []]
        machine["runs"] = len(hostRuns)
        machines.append(machine)

    queues = queueViews(mapper, reports, userId, seeAll)
    queued = {(str(job.get("projectId")), str(job.get("protocolId"))): job
              for queue in queues for job in queue["jobs"]}

    running = {(str(run.get("projectId")), str(run.get("protocolId"))) for run in runs}
    waiting = []
    for row in mapper.waitingProtocols():
        if (str(row.get("projectId")), str(row.get("protocolId"))) in running:
            continue
        mine = row.get("userId") is not None and int(row["userId"]) == userId
        if not (seeAll or mine):
            continue
        waiting.append({"mine": mine, "userName": _name(row), "projectId": row.get("projectId"),
                        "projectName": _projectName(row.get("projectPath")), "protocolId": row.get("protocolId"),
                        "protocolClassName": row.get("protocolClassName"), "status": row.get("status"),
                        "since": _iso(row.get("since")),
                        "reason": _waitReason(row, queued.get((str(row.get("projectId")), str(row.get("protocolId")))))})

    return {"available": available, "error": error, "seeAll": seeAll, "machines": machines,
            "runs": list(runsOut.values()), "waiting": waiting, "queues": queues}


GIB = 1024 ** 3


def _gib(value: Any) -> Optional[float]:
    return round(int(value) / GIB, 1) if value is not None else None


def forAssistant(view: Dict[str, Any]) -> Dict[str, Any]:
    """The machines now, short, for the AI assistant to choose GPUs, threads or MPI: each GPU free, busy or reserved
    with its memory, and the cores, load and memory of each machine."""
    if not view.get("available"):
        return {"available": False, "error": view.get("error") or "The machines are not reporting now"}
    machines = []
    for machine in view.get("machines") or []:
        machines.append({
            "machine": machine.get("hostname"), "cpuCores": machine.get("cpuCount"), "load": machine.get("load1"),
            "memoryGB": _gib(machine.get("memoryTotalBytes")), "memoryFreeGB": _gib(machine.get("memoryAvailableBytes")),
            "runs": machine.get("runs"),
            "gpus": [{"gpu": gpu.get("index"), "name": gpu.get("name"), "state": gpu.get("state"),
                      "memoryGB": _gib(gpu.get("memoryTotalBytes")), "memoryUsedGB": _gib(gpu.get("memoryUsedBytes"))}
                     for gpu in machine.get("gpus") or []],
        })
    queues = [{"system": queue.get("system"),
               "nodes": [{"node": node.get("name"), "state": node.get("state"), "partitions": node.get("partitions"),
                          "gpus": node.get("gpuTotal"), "gpusGiven": node.get("gpuGiven"),
                          "cpuCores": node.get("cpuTotal"), "cpuCoresGiven": node.get("cpuGiven")}
                         for node in queue.get("nodes") or []],
               "jobsRunning": sum(1 for job in queue.get("jobs") or [] if job.get("state") == "running")
               + int(queue.get("othersRunning") or 0),
               "jobsWaiting": sum(1 for job in queue.get("jobs") or [] if job.get("state") == "pending")
               + int(queue.get("othersPending") or 0)}
              for queue in view.get("queues") or [] if not queue.get("error")]
    out = {"available": True, "machines": machines, "waitingProtocols": len(view.get("waiting") or [])}
    if queues:
        out["queues"] = queues
    return out
