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
