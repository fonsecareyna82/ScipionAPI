"""The requests that take long to answer, kept in the API's log with how many others were being answered at the time.

All the API's routes share one process: while protocols run, the pages poll several routes every few seconds, and a
slow one can make the others (opening a protocol's form) wait. Each request slower than SCIPIONWEB_SLOW_REQUEST_SECONDS
(1 by default; 0 turns it off) is logged with its method, path and the requests in progress when it started and ended.

The time is until the answer starts (what the browser shows as waiting): a long download is not slow. The query
string is never logged (signed links carry tokens there).
"""
import logging
import os
import time
from typing import Dict

logger = logging.getLogger("scipionweb.slow_requests")


def threshold(environ=os.environ) -> float:
    try:
        return max(0.0, float(environ.get("SCIPIONWEB_SLOW_REQUEST_SECONDS", "1")))
    except ValueError:
        return 1.0


class SlowRequestMiddleware:
    def __init__(self, app, seconds: float = None, clock=time.monotonic, log=None):
        self.app = app
        self.seconds = threshold() if seconds is None else seconds
        self.clock = clock
        self.log = log or logger.warning
        self.inFlight: Dict[int, str] = {}
        self._next = 0

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http" or not self.seconds:
            await self.app(scope, receive, send)
            return
        self._next += 1
        key = self._next
        what = "%s %s" % (scope.get("method", ""), scope.get("path", ""))
        startedWith = len(self.inFlight)
        self.inFlight[key] = what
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
            took = (answered["at"] if answered["at"] is not None else self.clock()) - started
            if took >= self.seconds:
                self.log("Slow request: %s took %.2f s (status %s); %d other requests in progress when it started, "
                         "%d when it ended", what, took, answered["status"], startedWith, len(self.inFlight))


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
