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
"""The compact view of install and update: one living line per step.

While a session is open, the messages of every module (steps, info, tables,
the output of pip, conda, alembic...) go to a log file; the screen shows each
step as one line with a spinner, its time and, below it in grey, the last thing
the step said. A finished step keeps a green tick and its time; a failed one a
red cross, the last lines of the log and where the log is. Warnings stay on
screen. Without a terminal (ssh without tty, CI) there is no spinner: a step is
a line when it starts and when it ends, and a "still ..." line every
HEARTBEAT_SECONDS. --verbose opens no session: everything is shown as before.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from collections import deque
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Deque, Iterator, List, Optional, Sequence, Set, Tuple

HEARTBEAT_SECONDS = 15.0
TAIL_LINES_ON_FAILURE = 30
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")

try:
    from rich.console import Console, Group
    from rich.live import Live
    from rich.panel import Panel
    from rich.spinner import Spinner
    from rich.table import Table
    from rich.text import Text

    _HAS_RICH = True
except Exception:  # pragma: no cover - rich is a dependency
    _HAS_RICH = False


def formatSeconds(seconds: float) -> str:
    if seconds < 10:
        return f"{seconds:.1f} s"
    if seconds < 60:
        return f"{seconds:.0f} s"
    minutes, rest = divmod(int(round(seconds)), 60)
    if minutes < 60:
        return f"{minutes}m {rest:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes:02d}m"


def _clean(line: str) -> str:
    return _ANSI.sub("", str(line)).replace("\t", " ").strip()


class _Step:
    def __init__(self, number: int, title: str, detail: str = "") -> None:
        self.number = number
        self.title = title
        self.detail = detail
        self.started = time.monotonic()
        self.lastLine = detail
        self.seconds: Optional[float] = None
        self.failed = False

    def elapsed(self) -> float:
        return (self.seconds if self.seconds is not None else time.monotonic() - self.started)


class ProgressSession:
    def __init__(self, title: str, logPath: Path, stepSources: Set[str], console: Any = None,
                 statusPath: Optional[Path] = None) -> None:
        self.title = title
        self.logPath = Path(logPath)
        # Where the web reads how it goes (Settings > Updates), also while the API is stopped by it
        self.statusPath = Path(statusPath) if statusPath else None
        self.startedAt = datetime.now().astimezone().isoformat(timespec="seconds")
        self._statusWrittenAt = 0.0
        self.outcome = ""
        self.stepSources = set(stepSources)
        self.started = time.monotonic()
        self.steps: List[_Step] = []
        self.current: Optional[_Step] = None
        self.results: List[Tuple[str, Any]] = []
        self.tail: Deque[str] = deque(maxlen=TAIL_LINES_ON_FAILURE)
        self._lock = threading.RLock()
        self._live: Any = None
        self._paused = False
        self._stop = threading.Event()
        self._heartbeat: Optional[threading.Thread] = None
        self.console = console if console is not None else (Console() if _HAS_RICH else None)
        self.interactive = bool(self.console is not None and self.console.is_terminal)
        self.logPath.parent.mkdir(parents=True, exist_ok=True)
        self._log = open(self.logPath, "a", encoding="utf-8", buffering=1)

    # Log

    def log(self, text: str) -> None:
        stamp = datetime.now().strftime("%H:%M:%S")
        with self._lock:
            for line in str(text).splitlines() or [""]:
                self._log.write(f"{stamp} {line}\n")

    # Status file

    def writeStatus(self, state: str = "running", error: str = "", force: bool = False) -> None:
        if self.statusPath is None:
            return
        now = time.monotonic()
        if not force and now - self._statusWrittenAt < 1.0:
            return
        self._statusWrittenAt = now
        current = self.current
        status = {
            "title": self.title, "state": state, "pid": os.getpid(), "startedAt": self.startedAt,
            "updatedAt": datetime.now().astimezone().isoformat(timespec="seconds"),
            "elapsed": round(now - self.started, 1), "logPath": str(self.logPath),
            "steps": [{"number": step.number, "title": step.title, "failed": step.failed,
                       "seconds": None if step.seconds is None else round(step.seconds, 1)}
                      for step in self.steps if step is not current],
            "current": None if current is None else {
                "number": current.number, "title": current.title, "elapsed": round(current.elapsed(), 1),
                "lastLine": current.lastLine},
            "results": [[str(key), str(value)] for key, value in self.results],
            "error": error, "tail": list(self.tail) if state == "failed" else [],
            "outcome": self.outcome,
        }
        try:
            self.statusPath.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.statusPath.with_name(self.statusPath.name + ".tmp")
            temporary.write_text(json.dumps(status), encoding="utf-8")
            os.replace(temporary, self.statusPath)
        except OSError:
            pass

    # Screen

    def _print(self, renderable: Any) -> None:
        if self.console is None:
            print(_clean(str(renderable)), flush=True)
        elif self._live is not None:
            self._live.console.print(renderable)
        else:
            self.console.print(renderable)

    def _stepLabel(self, step: _Step) -> str:
        return f"[{step.number}]"

    def _render(self) -> Any:
        step = self.current
        if step is None:
            return Text("")
        head = Table.grid(expand=True)
        head.add_column(no_wrap=True)
        head.add_column(justify="right", no_wrap=True)
        title = Text.assemble((f"{self._stepLabel(step)} ", "bold cyan"), (step.title, "bold"))
        head.add_row(
            Group(Spinner("dots", text=title, style="cyan")),
            Text(formatSeconds(step.elapsed()), style="cyan"),
        )
        rows: List[Any] = [head]
        if step.lastLine:
            width = max(20, (self.console.width if self.console else 100) - 6)
            line = step.lastLine if len(step.lastLine) <= width else step.lastLine[:width - 1] + "…"
            rows.append(Text(f"    {line}", style="dim"))
        return Group(*rows)

    def _startLive(self) -> None:
        if self.interactive and self._live is None and not self._paused:
            self._live = Live(get_renderable=self._render, console=self.console, refresh_per_second=10,
                              transient=True, redirect_stdout=True, redirect_stderr=True)
            self._live.start()

    def _stopLive(self) -> None:
        if self._live is not None:
            self._live.stop()
            self._live = None

    def _heartbeatLoop(self) -> None:
        while not self._stop.wait(HEARTBEAT_SECONDS):
            with self._lock:
                step = self.current
                if step is None or self._paused:
                    continue
                said = f": {step.lastLine}" if step.lastLine else ""
                print(f"      … still {step.title.lower()} ({formatSeconds(step.elapsed())}){said}", flush=True)

    # Session

    def start(self) -> None:
        self.log(f"=== {self.title} ===")
        self.writeStatus(force=True)
        if self.console is not None and _HAS_RICH:
            self.console.print()
            self.console.print(Text.assemble(("  " + self.title, "bold cyan")))
            self.console.print(Text(f"  Full log: {self.logPath}", style="dim"))
            self.console.print()
        else:
            print(f"\n{self.title}\nFull log: {self.logPath}\n", flush=True)
        if not self.interactive:
            self._heartbeat = threading.Thread(target=self._heartbeatLoop, name="progress-heartbeat", daemon=True)
            self._heartbeat.start()

    def step(self, title: str, detail: str = "") -> None:
        with self._lock:
            self._endStep()
            self.tail.clear()  # a failure shows what its own step said
            step = _Step(len(self.steps) + 1, title, _clean(detail))
            self.steps.append(step)
            self.current = step
            self.log(f"--> [{step.number}] {title}" + (f" | {detail}" if detail else ""))
            if self.interactive:
                self._startLive()
            else:
                self._print(f"  [{step.number}] {title} …")
            self.writeStatus(force=True)

    def _endStep(self, failed: bool = False) -> None:
        step = self.current
        if step is None:
            return
        step.seconds = time.monotonic() - step.started
        step.failed = failed
        self.current = None
        self.log(f"<-- [{step.number}] {'failed' if failed else 'done'} in {formatSeconds(step.seconds)}")
        if self.console is not None and _HAS_RICH:
            mark, style = ("✗", "bold red") if failed else ("✓", "bold green")
            line = Table.grid(expand=True)
            line.add_column(no_wrap=True)
            line.add_column(justify="right", no_wrap=True)
            line.add_row(
                Text.assemble((f"{mark} ", style), (f"{self._stepLabel(step)} ", "dim"),
                              (step.title, "red" if failed else "")),
                Text(formatSeconds(step.seconds), style="dim"),
            )
            self._print(line)
        else:
            print(f"  {'FAILED' if failed else 'done'} [{step.number}] {step.title} ({formatSeconds(step.seconds)})",
                  flush=True)

    def activity(self, text: str) -> None:
        line = _clean(text)
        if not line:
            return
        with self._lock:
            self.log(line)
            self.tail.append(line)
            if self.current is not None:
                self.current.lastLine = line
            self.writeStatus()

    def warning(self, text: str) -> None:
        with self._lock:
            self.log(f"WARNING {text}")
            self.tail.append(f"WARNING {text}")
            if self.console is not None and _HAS_RICH:
                self._print(Text.assemble(("  ! ", "bold yellow"), (str(text), "yellow")))
            else:
                print(f"  WARNING {text}", flush=True)

    def notice(self, text: str) -> None:
        """Something the user must read now (not a warning)."""
        with self._lock:
            self.log(str(text))
            if self.console is not None and _HAS_RICH:
                self._print(Text.assemble(("  ▸ ", "bold cyan"), (str(text), "cyan")))
            else:
                print(f"  {text}", flush=True)

    def table(self, title: str, rows: Sequence[Tuple[str, Any]]) -> None:
        self.log(f"{title}:")
        for key, value in rows:
            self.log(f"  {key}: {value}")

    def result(self, rows: Sequence[Tuple[str, Any]]) -> None:
        self.table("Result", rows)
        self.results.extend(rows)

    @contextmanager
    def paused(self) -> Iterator[None]:
        """For a step that talks to the user (sudo's password): the living line steps aside."""
        with self._lock:
            self._paused = True
            self._stopLive()
            step = self.current
            if step is not None and self.console is not None and _HAS_RICH:
                self._print(Text.assemble(("  ▸ ", "cyan"), (f"{self._stepLabel(step)} {step.title}", "bold")))
        try:
            yield
        finally:
            with self._lock:
                self._paused = False
                if self.current is not None:
                    self._startLive()

    def finish(self, doneTitle: str) -> None:
        with self._lock:
            self._endStep()
            self._close()
            self.outcome = doneTitle
            self.writeStatus("done", force=True)
            total = formatSeconds(time.monotonic() - self.started)
            if self.console is not None and _HAS_RICH:
                body = Table.grid(padding=(0, 2))
                body.add_column(style="bold", no_wrap=True)
                body.add_column()
                for key, value in self.results:
                    body.add_row(str(key), Text(str(value), overflow="fold"))
                body.add_row("Full log", Text(str(self.logPath), style="dim", overflow="fold"))
                self.console.print()
                self.console.print(Panel(body, title=f"[bold green]✓ {doneTitle} in {total}[/bold green]",
                                         border_style="green", expand=False))
            else:
                print(f"\n{doneTitle} in {total}", flush=True)
                for key, value in self.results:
                    print(f"  {key}: {value}", flush=True)
                print(f"  Full log: {self.logPath}", flush=True)

    def fail(self, error: BaseException, failedTitle: str) -> None:
        with self._lock:
            step = self.current
            self.log(f"ERROR {error}")
            self._endStep(failed=True)
            self._close()
            self.outcome = failedTitle
            self.writeStatus("failed", error=str(error), force=True)
            lines = list(self.tail)[-TAIL_LINES_ON_FAILURE:]
            if self.console is not None and _HAS_RICH:
                body = Text()
                if lines:
                    body.append("Last lines:\n", style="bold")
                    body.append("\n".join(lines) + "\n\n", style="dim")
                body.append(str(error) + "\n\n", style="red")
                body.append("Full log: ", style="bold")
                body.append(str(self.logPath))
                where = f" at [{step.number}] {step.title}" if step else ""
                self.console.print()
                self.console.print(Panel(body, title=f"[bold red]✗ {failedTitle}{where}[/bold red]",
                                         border_style="red", expand=False))
            else:
                print(f"\n{failedTitle}: {error}", flush=True)
                for line in lines:
                    print(f"  | {line}", flush=True)
                print(f"Full log: {self.logPath}", flush=True)

    def _close(self) -> None:
        self._stop.set()
        self._stopLive()
        try:
            self._log.close()
        except Exception:
            pass


_session: Optional[ProgressSession] = None


def active() -> Optional[ProgressSession]:
    return _session


@contextmanager
def session(title: str, logPath: Path, stepSources: Sequence[str], doneTitle: str, failedTitle: str,
            console: Any = None, statusPath: Optional[Path] = None) -> Iterator[ProgressSession]:
    """Opens the compact view; nested sessions (provision runs install) join the open one. With statusPath,
    how it goes is also kept there as JSON (for the web)."""
    global _session
    if _session is not None:
        yield _session
        return
    current = ProgressSession(title, logPath, set(stepSources), console=console, statusPath=statusPath)
    _session = current
    current.start()
    try:
        yield current
    except BaseException as exc:
        current.fail(exc, failedTitle)
        raise
    else:
        current.finish(doneTitle)
    finally:
        _session = None


def handle(kind: str, *parts: Any, source: str = "") -> bool:
    """Takes a message of a module's print helpers while a session is open (then they print nothing).

    kind: step (title, detail), info, success, line, warning (message), panel (title, body),
    table (title, rows), result (rows). A step of a module not in the session's stepSources is only
    something its current step says.
    """
    current = _session
    if current is None:
        return False
    if kind == "step":
        title, detail = (list(parts) + ["", ""])[:2]
        if source in current.stepSources:
            current.step(str(title), str(detail or ""))
        else:
            current.activity(f"{title} {detail}".strip())
    elif kind in ("info", "success", "line"):
        current.activity(str(parts[0]) if parts else "")
    elif kind == "warning":
        current.warning(str(parts[0]) if parts else "")
    elif kind == "panel":
        title, body = (list(parts) + ["", ""])[:2]
        current.log(f"== {title} ==\n{body}".rstrip())
    elif kind == "table":
        current.table(str(parts[0]), parts[1])
    elif kind == "result":
        current.result(parts[0])
    else:
        current.activity(" ".join(str(part) for part in parts))
    return True


def outputLine(line: str) -> bool:
    """A line of a command's output: to the current step while a session is open."""
    current = _session
    if current is None:
        return False
    current.activity(line)
    return True


@contextmanager
def paused() -> Iterator[None]:
    current = _session
    if current is None:
        yield
        return
    with current.paused():
        yield
