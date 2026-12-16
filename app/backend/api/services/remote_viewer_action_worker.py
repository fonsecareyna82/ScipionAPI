"""Runs a viewer action on the display Xpra made for it (see remote_display_service.py).

    python -m app.backend.api.services.remote_viewer_action_worker '<json request>'

The request is the one of protocol_viewer_action_worker (already authorized by the API). The action runs as it
did for the web, but now this display is its screen, so the programs it opens (PyMol, ChimeraX...) start here.
This process then waits for them: Xpra closes the display when it ends.
"""
import json
import logging
import os
import sys
import time

from app.backend.api.services.protocol_viewer_settings_service import DESKTOP_DISPLAY_PREFIX
from app.backend.api.services.remote_viewer_worker import _adoptOrphans, _waitForPrograms

logger = logging.getLogger("remote_viewer_action_worker")


def runAction(request: dict) -> bool:
    """Run the action with this display as the screen; whether a program was opened on it."""
    from app.backend.api.services.protocol_viewer_action_worker import _run, _valid_request

    if not _valid_request(request):
        raise ValueError("invalid request")
    os.environ[DESKTOP_DISPLAY_PREFIX + "DISPLAY"] = os.environ.get("DISPLAY", "")
    os.environ.pop(DESKTOP_DISPLAY_PREFIX + "WAYLAND_DISPLAY", None)
    result = _run(request)
    if not result.get("ok"):
        raise RuntimeError("The viewer action failed: %s %s" % (result.get("error"), result.get("messages")))
    return any(item.get("kind") == "desktop" for item in result.get("items", []))


def main(argv) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    _adoptOrphans()
    started = time.monotonic()
    try:
        opened = runAction(json.loads(argv[1]))
    except Exception:
        logger.exception("The viewer action could not be run")
        opened = False
    if not opened:
        logger.error("The viewer action opened no program on this display")
        # Long enough for the page to connect and show nothing rather than a closed window
        time.sleep(max(0.0, 5.0 - (time.monotonic() - started)))
        return 1
    _waitForPrograms()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
