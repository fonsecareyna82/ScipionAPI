"""Requests slow to answer are logged, with how many others were in progress; the query string never is."""
import asyncio

from app.backend.api import slow_requests
from app.backend.api.slow_requests import SlowRequestMiddleware


class _Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


def _run(middleware, path, query=b""):
    async def receive():
        return {"type": "http.request"}

    async def send(message):
        pass

    scope = {"type": "http", "method": "GET", "path": path, "query_string": query}
    asyncio.run(middleware(scope, receive, send))


def test_OnlySlowRequestsAreLogged():
    clock, logged = _Clock(), []

    async def app(scope, receive, send):
        clock.now += 2.5 if scope["path"] == "/slow" else 0.1
        await send({"type": "http.response.start", "status": 200})
        # A long body (a download) does not count: the answer had started
        clock.now += 30
        await send({"type": "http.response.body", "body": b""})

    middleware = SlowRequestMiddleware(app, seconds=1.0, clock=clock, log=lambda *args: logged.append(args))
    _run(middleware, "/fast")
    assert logged == []
    _run(middleware, "/slow", b"token=secret")
    message = logged[0][0] % logged[0][1:]
    assert message.startswith("Slow request: GET /slow took 2.50 s (status 200)")
    assert "secret" not in message and "token" not in message
    assert middleware.inFlight == {}


def test_ZeroTurnsItOffAndTheThresholdComesFromTheEnvironment():
    assert slow_requests.threshold({"SCIPIONWEB_SLOW_REQUEST_SECONDS": "0"}) == 0.0
    assert slow_requests.threshold({"SCIPIONWEB_SLOW_REQUEST_SECONDS": "2.5"}) == 2.5
    assert slow_requests.threshold({}) == 1.0 and slow_requests.threshold({"SCIPIONWEB_SLOW_REQUEST_SECONDS": "x"}) == 1.0
    logged = []

    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200})

    _run(SlowRequestMiddleware(app, seconds=0, log=lambda *args: logged.append(args)), "/any")
    assert logged == []


def test_PhasesOfSlowWorkAreLogged():
    from app.backend.api.slow_requests import PhaseTimer

    clock, logged = _Clock(), []
    timer = PhaseTimer("Protocol 60 of project 3", seconds=1.0, clock=clock, log=lambda *args: logged.append(args))
    with timer.phase("load protocol"):
        clock.now += 9.8
    with timer.phase("build form context"):
        clock.now += 1.2
    timer.logIfSlow()
    assert logged[0][0] % logged[0][1:] == ("Slow: Protocol 60 of project 3 took 11.00 s: load protocol 9.80 s, "
                                           "build form context 1.20 s")
    fast = PhaseTimer("x", seconds=1.0, clock=clock, log=lambda *args: logged.append(args))
    with fast.phase("a"):
        clock.now += 0.2
    fast.logIfSlow()
    assert len(logged) == 1


def test_MarksSplitTheTimeBetweenThem():
    from app.backend.api.slow_requests import PhaseTimer

    clock, logged = _Clock(), []
    timer = PhaseTimer("Form context of ProtX", seconds=1.0, clock=clock, log=lambda *args: logged.append(args))
    clock.now += 0.5
    timer.mark("help")
    clock.now += 9.0
    timer.mark("viewers")
    timer.logIfSlow()
    assert logged[0][0] % logged[0][1:] == "Slow: Form context of ProtX took 9.50 s: help 0.50 s, viewers 9.00 s"


def _waitInsideAHelper(started, release):
    started.set()
    release.wait(5)


def _route(started, release):
    _waitInsideAHelper(started, release)


def test_ASlowRequestSaysWhereItsRouteWasBusy():
    import os
    import threading
    from app.backend.api.slow_requests import StackSampler

    sampler = StackSampler(after=0.0, interval=0.01, appRoot=os.path.dirname(os.path.abspath(__file__)))
    started, release = threading.Event(), threading.Event()
    worker = threading.Thread(target=_route, args=(started, release))
    worker.start()
    started.wait(5)
    sampler.begin(1, {"endpoint": _route})
    # A request of another route, running nowhere, gets nothing
    sampler.begin(2, {"endpoint": test_ZeroTurnsItOffAndTheThresholdComesFromTheEnvironment})
    for _ in range(5):
        sampler.sampleOnce()
    release.set()
    worker.join()
    samples, other = sampler.end(1), sampler.end(2)
    assert other == {} and sum(samples.values()) == 5
    (place,) = samples
    # The innermost line of our code, and the line outside it that was running
    assert place.startswith("test_slow_requests.py:") and " _waitInsideAHelper > " in place
    assert "threading.py" in place
    assert sampler.requests == {}


def test_TheBusyPlacesGoInTheSlowRequestLine():
    import collections

    clock, logged = _Clock(), []

    class Sampler:
        def begin(self, key, scope):
            pass

        def end(self, key):
            return collections.Counter({"api/services/project_service.py:10 render": 3,
                                        "api/services/project_service.py:20 open": 1})

    async def app(scope, receive, send):
        clock.now += 3.0
        await send({"type": "http.response.start", "status": 200})

    middleware = SlowRequestMiddleware(app, seconds=1.0, clock=clock, log=lambda *args: logged.append(args),
                                       sampler=Sampler())
    _run(middleware, "/slow")
    message = logged[0][0] % logged[0][1:]
    assert message.endswith("; busy in: api/services/project_service.py:10 render 75%, "
                            "api/services/project_service.py:20 open 25%")
