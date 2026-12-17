"""The requests that take long to answer, kept in the API's log with how many others were being answered at the time.

All the API's routes share one process: while protocols run, the pages poll several routes every few seconds, and a
slow one can make the others (opening a protocol's form) wait. Each request slower than SCIPIONWEB_SLOW_REQUEST_SECONDS
(1 by default; 0 turns it off) is logged with its method, path and the requests in progress when it started and ended.

The time is until the answer starts (what the browser shows as waiting): a long download is not slow. The query
string is never logged (signed links carry tokens there).

Each slow request also says where its time went ("busy in: ..."): while it runs past half the threshold, the thread
that runs its route is looked at every few hundredths of a second, and the places it was found most are logged (the
innermost line of the API's own code, and the line outside it that was running, such as a read of a file).

The stacks are written out by faulthandler, all at once from C, and only that text is read: walking the frames of
other threads from Python (frame.f_back) while they keep running crashed the whole API in Python 3.11.
"""
import collections
import faulthandler
import logging
import os
import re
import tempfile
import threading
import time
from typing import Dict, List, Optional, Tuple

logger = logging.getLogger("scipionweb.slow_requests")


def threshold(environ=os.environ) -> float:
    try:
        return max(0.0, float(environ.get("SCIPIONWEB_SLOW_REQUEST_SECONDS", "1")))
    except ValueError:
        return 1.0


_APP_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))) + os.sep


# One line of a stack: file, line number, function name
Place = Tuple[str, int, str]

_THREAD_LINE = re.compile(r'^(?:Current thread|Thread) 0x[0-9a-fA-F]+')
_FRAME_LINE = re.compile(r'^\s+File "(.*)", line (\d+) in (.*)$')


def _shortPlace(place: Place, appRoot: str = _APP_ROOT) -> str:
    path, line, name = place
    if path.startswith(appRoot):
        path = path[len(appRoot):]
    else:
        path = "/".join(path.split(os.sep)[-2:])
    return "%s:%d %s" % (path, line, name)


def parseStacks(text: str) -> List[List[Place]]:
    """The stacks of a faulthandler dump, each from its innermost line out."""
    stacks: List[List[Place]] = []
    for line in text.splitlines():
        if _THREAD_LINE.match(line):
            stacks.append([])
            continue
        match = _FRAME_LINE.match(line)
        if match and stacks:
            stacks[-1].append((match.group(1), int(match.group(2)), match.group(3)))
    return stacks


class _StackDump:
    """Every thread's stack as faulthandler writes it, into a scratch file kept open."""

    def __init__(self):
        self.file = None

    def __call__(self) -> str:
        if self.file is None:
            self.file = tempfile.TemporaryFile()
        fd = self.file.fileno()
        os.lseek(fd, 0, os.SEEK_SET)
        os.ftruncate(fd, 0)
        faulthandler.dump_traceback(self.file, all_threads=True)
        size = os.lseek(fd, 0, os.SEEK_CUR)
        os.lseek(fd, 0, os.SEEK_SET)
        chunks, left = [], size
        while left > 0:
            chunk = os.read(fd, left)
            if not chunk:
                break
            chunks.append(chunk)
            left -= len(chunk)
        return b"".join(chunks).decode("utf-8", "replace")


class StackSampler:
    """Where the routes of slow requests spend their time, seen from their threads' stacks."""

    def __init__(self, after: float, interval: float = 0.05, appRoot: str = _APP_ROOT, clock=time.monotonic,
                 dump=None):
        self.after = after
        self.interval = interval
        self.appRoot = appRoot.rstrip(os.sep) + os.sep
        self.clock = clock
        self.dump = dump if dump is not None else _StackDump()
        self.requests: Dict[int, dict] = {}
        self.lock = threading.Lock()
        self.thread: Optional[threading.Thread] = None

    def begin(self, key: int, scope: dict) -> None:
        with self.lock:
            self.requests[key] = {"scope": scope, "started": self.clock(), "samples": collections.Counter()}
            if self.thread is None:
                self.thread = threading.Thread(target=self._run, name="slow-request-sampler", daemon=True)
                self.thread.start()

    def end(self, key: int) -> collections.Counter:
        with self.lock:
            request = self.requests.pop(key, None)
        return request["samples"] if request else collections.Counter()

    def _run(self) -> None:
        while True:
            time.sleep(self.interval)
            try:
                self.sampleOnce()
            except Exception:  # never let a look at the stacks stop the sampling
                pass

    def sampleOnce(self) -> None:
        now = self.clock()
        with self.lock:
            due = [r for r in self.requests.values() if now - r["started"] >= self.after]
        if not due:
            return
        stacks = parseStacks(self.dump())
        for request in due:
            code = getattr(request["scope"].get("endpoint"), "__code__", None)
            if code is None:
                continue
            for stack in stacks:
                place = self._placeIn(stack, code)
                if place:
                    request["samples"][place] += 1
                    break

    def _placeIn(self, stack: List[Place], code) -> Optional[str]:
        """Where a thread running the route ``code`` is: its innermost line of the API, and the line outside it
        it is running (a library, a file read), or None when the thread does not run that route."""
        ours = None
        for place in stack:
            path, _, name = place
            if path.startswith(self.appRoot) and ours is None:
                ours = place
            if path == code.co_filename and name == code.co_name:
                where = _shortPlace(ours or place, self.appRoot)
                if ours is not None and ours is not stack[0]:
                    where += " > " + _shortPlace(stack[0], self.appRoot)
                return where
        return None


def busySummary(samples: collections.Counter, top: int = 4) -> str:
    total = sum(samples.values())
    return ", ".join("%s %d%%" % (place, round(100.0 * count / total)) for place, count in samples.most_common(top))


class SlowRequestMiddleware:
    def __init__(self, app, seconds: float = None, clock=time.monotonic, log=None, sampler=None):
        self.app = app
        self.seconds = threshold() if seconds is None else seconds
        self.clock = clock
        self.log = log or logger.warning
        self.inFlight: Dict[int, str] = {}
        self._next = 0
        self.sampler = sampler if sampler is not None else (StackSampler(self.seconds / 2) if self.seconds else None)

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http" or not self.seconds:
            await self.app(scope, receive, send)
            return
        self._next += 1
        key = self._next
        what = "%s %s" % (scope.get("method", ""), scope.get("path", ""))
        startedWith = len(self.inFlight)
        self.inFlight[key] = what
        if self.sampler is not None:
            self.sampler.begin(key, scope)
        started = self.clock()
        answered = {"at": None, "status": None}

        async def timedSend(message):
            if message.get("type") == "http.response.start" and answered["at"] is None:
                answered["at"] = self.clock()
                answered["status"] = message.get("status")
            await send(message)

        try:
            await self.app(scope, receive, timedSend)
        finally:
            self.inFlight.pop(key, None)
            samples = self.sampler.end(key) if self.sampler is not None else None
            took = (answered["at"] if answered["at"] is not None else self.clock()) - started
            if took >= self.seconds:
                busy = "; busy in: " + busySummary(samples) if samples else ""
                self.log("Slow request: %s took %.2f s (status %s); %d other requests in progress when it started, "
                         "%d when it ended%s", what, took, answered["status"], startedWith, len(self.inFlight), busy)


class PhaseTimer:
    """How long each phase of a slow piece of work took, logged only when the whole passes the slow request
    threshold: e.g. "Slow: Protocol 60 of project 3 (ProtCryoSparcNewNonUniformRefine3D) took 10.97 s: load protocol
    9.80 s, build form context 1.15 s"."""

    def __init__(self, subject: str, seconds: float = None, clock=time.monotonic, log=None):
        self.subject = subject
        self.seconds = threshold() if seconds is None else seconds
        self.clock = clock
        self.log = log or logger.warning
        self.took: Dict[str, float] = {}
        self._made = clock()

    def phase(self, name: str):
        timer = self

        class _Phase:
            def __enter__(self):
                self.started = timer.clock()

            def __exit__(self, *exc):
                timer.took[name] = timer.took.get(name, 0.0) + timer.clock() - self.started
                return False

        return _Phase()

    def mark(self, name: str) -> None:
        """The time since the previous mark (or since this timer was made) is phase ``name``."""
        now = self.clock()
        last = getattr(self, "_last", None)
        self.took[name] = self.took.get(name, 0.0) + now - (last if last is not None else self._made)
        self._last = now

    def logIfSlow(self) -> None:
        total = sum(self.took.values())
        if self.seconds and total >= self.seconds:
            self.log("Slow: %s took %.2f s: %s", self.subject, total,
                     ", ".join("%s %.2f s" % (name, took) for name, took in self.took.items()))
