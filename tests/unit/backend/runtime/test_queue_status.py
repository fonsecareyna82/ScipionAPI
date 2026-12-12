"""Reading the queue (SLURM): its nodes, the jobs of this account with their GPUs, the others only counted."""
import threading

from app.backend.runtime import queue_status

NODES = (
    "NodeName=mayr Arch=x86_64 CoresPerSocket=12 CPUAlloc=30 CPUEfctv=48 CPUTot=48 CPULoad=20.1 "
    "Gres=gpu:4 GresUsed=gpu:3(IDX:0-1,3) NodeAddr=mayr RealMemory=385553 AllocMem=193000 State=MIXED "
    "Partitions=standard,fast CfgTRES=cpu=48 AllocTRES=cpu=30\n"
    "NodeName=milgrom CPUAlloc=0 CPUTot=80 Gres=gpu:a100:2(S:0-1),gpu:t4:2 GresUsed=gpu:a100:0,gpu:t4:0 "
    "RealMemory=1000 AllocMem=0 State=DOWN+DRAIN Partitions=standard Reason=Disk_full [root@2026-12-01]\n"
)


def _job(*values):
    return queue_status.SEPARATOR.join(values)


JOBS = "\n".join([
    _job("700", "scipionweb", "PENDING", "Resources", "standard", "", "gres/gpu:1", "4", "N/A",
         "2026-12-12T09:00:00", "0:00", "41", "/data/p/A", "/data/p/A/Runs/000041_X/logs/scipion41.job"),
    _job("701", "scipionweb", "RUNNING", "None", "standard", "mayr", "gres/gpu:2", "8", "2026-12-12T09:05:00",
         "2026-12-12T09:00:00", "1:00", "42", "/data/p/B", "/data/p/B/Runs/000042_Y/logs/scipion42.job"),
    _job("702", "ana", "RUNNING", "None", "standard", "mayr", "gres/gpu:1", "2", "2026-12-12T08:00:00",
         "2026-12-12T08:00:00", "2:00", "mine", "/home/ana", "(null)"),
    _job("703", "ana", "PENDING", "Priority", "fast", "", "N/A", "2", "N/A", "2026-12-12T08:00:00", "0:00",
         "mine2", "/home/ana", "(null)"),
])

JOB_701 = """JobId=701 JobName=42
   NumNodes=1 NumCPUs=8 NumTasks=1 CPUs/Task=8
     Nodes=mayr CPU_IDs=0-7 Mem=16000 GRES=gpu:2(IDX:0-1)
"""


def test_GpuCountsAndNumbers():
    assert queue_status.gpuCount("gpu:a100:2(S:0-1),gpu:t4:2") == 4
    assert queue_status.gpuCount("gres/gpu:1") == 1
    assert queue_status.gpuCount("(null)") == 0
    assert queue_status.gpuIndexes("gpu:3(IDX:0-1,3)") == ["0", "1", "3"]


def test_TheNodesWithWhatIsGivenToJobs():
    mayr, milgrom = queue_status.parseNodes(NODES)

    assert (mayr["name"], mayr["state"], mayr["partitions"]) == ("mayr", "mixed", ["standard", "fast"])
    assert (mayr["gpuTotal"], mayr["gpuGiven"], mayr["cpuTotal"], mayr["cpuGiven"]) == (4, 3, 48, 30)
    assert mayr["memoryGivenBytes"] == 193000 * 1024 * 1024
    assert (milgrom["gpuTotal"], milgrom["gpuGiven"], milgrom["state"]) == (4, 0, "down+drain")


def test_OnlyThisAccountsJobsComeWithTheirDetails(monkeypatch):
    calls = []

    def run(arguments):
        calls.append(arguments)
        if arguments[1:3] == ["show", "node"]:
            return NODES
        if arguments[1:3] == ["show", "job"]:
            return JOB_701
        return JOBS

    monkeypatch.setattr(queue_status, "_run", run)
    queue = queue_status.readQueue(account="scipionweb", squeue="squeue", scontrol="scontrol")

    waiting, running = queue["jobs"]
    assert (waiting["state"], waiting["reason"], waiting["gpus"], waiting["startedAt"]) == \
        ("pending", "Resources", 1, None)
    assert waiting["script"].endswith("scipion41.job")
    assert (running["nodes"], running["gpuIndexes"], running["reason"]) == ("mayr", {"mayr": ["0", "1"]}, None)
    assert (queue["othersRunning"], queue["othersPending"]) == (1, 1)
    assert "ana" not in str(queue["jobs"])
    # Only the running job with GPUs is looked at in detail
    assert [call for call in calls if call[1:3] == ["show", "job"]] == [["scontrol", "show", "job", "-d", "701"]]


def test_AQueueThatDoesNotAnswerSaysSo(monkeypatch):
    monkeypatch.setattr(queue_status, "_run", lambda arguments: None)

    queue = queue_status.readQueue(account="x", squeue="squeue", scontrol="scontrol")

    assert queue["error"] and queue["jobs"] == []


def test_NoQueueOnThisMachine(monkeypatch):
    monkeypatch.setattr(queue_status.shutil, "which", lambda name: None)

    assert queue_status.readQueue() is None
    assert queue_status.queueSnapshot() is None


def test_TheQueueIsReadInAThreadAndKeptForAWhile():
    reads = []
    release = threading.Event()

    def reader():
        reads.append(1)
        release.wait(5)
        return {"jobs": [], "n": len(reads)}

    cache = queue_status._QueueCache(reader)
    # A slow first reading: the answer does not wait for it
    assert cache.get(wait=0.05) is None
    release.set()
    cache.reading.join(5)
    assert cache.get() == {"jobs": [], "n": 1}
    assert cache.get() == {"jobs": [], "n": 1}
    assert len(reads) == 1
