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
