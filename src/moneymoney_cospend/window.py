"""The setup window process (wizard.js) and the JSON-lines protocol to it.

Python starts `osascript -l JavaScript wizard.js`, writes one command per
line to its stdin and reads one event per line from its stdout. The window
runs its own event loop in that separate process, so it keeps drawing (and
its spinner keeps turning) while Python installs, tests or saves. The
protocol is documented in wizard.js and AGENTS.md.
"""

from __future__ import annotations

import json
import queue
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Tuple

from .errors import AppError

SCRIPT = Path(__file__).with_name("wizard.js")
CHECK = "--check"
EVENTS = {"ready", "shown", "button", "error", "closed", "bye"}
CLOSE_WAIT = 5.0  # seconds a window that ended its output gets to exit before it is killed


class WindowError(AppError):
    """The window could not start, could not show a screen, or broke the protocol."""


class WindowClosed(WindowError):
    """The window process ended while Python still needed it."""


class WindowDismissed(AppError):
    """The user closed the window with its close button. Means Cancel, so no fallback to dialogs."""


def encode_command(command: Dict) -> bytes:
    """One command as a UTF-8 JSON line. json.dumps escapes line breaks inside values."""
    return (json.dumps(command, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")


def parse_event(line: str) -> Optional[Dict]:
    """A valid event dict, or None for anything malformed, truncated or unknown."""
    try:
        event = json.loads(line)
    except ValueError:
        return None
    if not isinstance(event, dict) or event.get("event") not in EVENTS:
        return None
    if event["event"] == "button":
        if not isinstance(event.get("id"), str) or not isinstance(event.get("value", ""), str):
            return None
        event.setdefault("value", "")
    if event["event"] == "error" and not isinstance(event.get("message", ""), str):
        return None
    return event


class WizardWindow:
    """Drives one window process. ask() shows a screen and returns (button id, value)."""

    def __init__(self, osascript: str = "osascript", script: Path = SCRIPT, log: Callable[[list], None] = lambda lines: None,
                 check: bool = False, ready_timeout: float = 20.0, reply_timeout: float = 10.0):
        self.command = [osascript, "-l", "JavaScript", str(script)] + ([CHECK] if check else [])
        self.log = log
        self.ready_timeout = ready_timeout
        self.reply_timeout = reply_timeout
        self.secrets: List[str] = []
        self.proc: Optional[subprocess.Popen] = None
        self._events: "queue.Queue[Optional[str]]" = queue.Queue()
        self._stderr = b""
        self._readers: List[threading.Thread] = []

    def add_secret(self, value: str) -> None:
        if value and value not in self.secrets:
            self.secrets.append(value)

    def redact(self, text: str) -> str:
        for secret in sorted(self.secrets, key=len, reverse=True):
            text = text.replace(secret, "***")
        return text

    # process ------------------------------------------------------------

    def start(self) -> "WizardWindow":
        try:
            self.proc = subprocess.Popen(self.command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except OSError as exc:
            raise WindowError(f"cannot start the setup window: {exc.strerror or exc}") from None
        self._readers = [threading.Thread(target=self._read_stdout, daemon=True),
                         threading.Thread(target=self._read_stderr, daemon=True)]
        for reader in self._readers:
            reader.start()
        self._wait_for({"ready"}, self.ready_timeout)
        return self

    def _read_stdout(self) -> None:
        for raw in self.proc.stdout:
            self._events.put(raw.decode("utf-8", "replace"))
        self._events.put(None)

    def _read_stderr(self) -> None:
        for raw in self.proc.stderr:
            self._stderr = (self._stderr + raw)[-2000:]

    def _closed(self) -> WindowClosed:
        code = None
        if self.proc:
            try:
                code = self.proc.wait(timeout=CLOSE_WAIT)
            except subprocess.TimeoutExpired:  # stdout ended but the process lingers
                self.proc.kill()
                code = self.proc.wait()
        if len(self._readers) > 1:
            self._readers[1].join(timeout=1)  # let the stderr reader drain
        detail = self._stderr.decode("utf-8", "replace").strip().splitlines()
        tail = self.redact(detail[-1])[:200] if detail else "no error output"
        return WindowClosed(f"the setup window closed (exit {code}): {tail}")

    def send(self, command: Dict) -> None:
        try:
            self.proc.stdin.write(encode_command(command))
            self.proc.stdin.flush()
        except (BrokenPipeError, OSError, ValueError):
            closed = self._closed()
            if self._user_closed():
                raise WindowDismissed("the setup window was closed") from None
            raise closed from None

    def _user_closed(self) -> bool:
        """After the window process has exited: whether an unread event says the user closed it."""
        self._readers[0].join(timeout=1)  # let the stdout reader drain
        while True:
            try:
                line = self._events.get_nowait()
            except queue.Empty:
                return False
            if line is None:
                self._events.put(None)  # stay closed for later waits
                return False
            event = parse_event(line)
            if event is not None and event["event"] == "closed":
                return True

    def _wait_for(self, wanted: Iterable[str], timeout: Optional[float]) -> Dict:
        wanted = set(wanted)
        deadline = None if timeout is None else time.monotonic() + timeout  # ignored lines do not restart the clock
        while True:
            remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
            try:
                line = self._events.get(timeout=remaining)
            except queue.Empty:
                raise WindowError(f"the setup window did not answer within {timeout:g} seconds") from None
            if line is None:
                self._events.put(None)  # stay closed for later waits
                raise self._closed()
            event = parse_event(line)
            if event is None:
                self.log([f"setup window: ignored a malformed message ({len(line)} characters)"])
                continue
            if event["event"] in wanted:
                return event
            if event["event"] == "closed":
                raise WindowDismissed("the setup window was closed")
            if event["event"] == "error":
                raise WindowError(f"the setup window reported: {self.redact(event.get('message', ''))[:200]}")
            if event["event"] == "bye":
                raise self._closed()
            self.log([f"setup window: ignored a {event['event']!r} event"])

    # screens ------------------------------------------------------------

    def show(self, screen) -> None:
        """Replace the window content; returns once the window confirms it drew the screen."""
        self.send(screen.command())
        self._wait_for({"shown"}, self.reply_timeout)

    def wait_button(self, allowed: Iterable[str]) -> Tuple[str, str]:
        allowed = set(allowed)
        while True:
            event = self._wait_for({"button"}, None)
            if event["id"] in allowed:
                return event["id"], event["value"]
            self.log([f"setup window: ignored unknown button {event['id'][:40]!r}"])

    def ask(self, screen) -> Tuple[str, str]:
        self.show(screen)
        return self.wait_button(screen.button_ids())

    def busy(self, screen) -> None:
        self.show(screen)

    def status(self, text: str) -> None:
        """Replace the status line of the busy screen on display (download progress)."""
        self.send({"cmd": "status", "text": text})
        self._wait_for({"shown"}, self.reply_timeout)

    def close(self) -> None:
        if not self.proc:
            return
        if self.proc.poll() is None:
            try:
                self.send({"cmd": "quit"})
                self.proc.stdin.close()
            except (WindowError, OSError):
                pass
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        for reader in self._readers:
            reader.join(timeout=2)
        for stream in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            try:
                stream.close()
            except (OSError, ValueError):
                pass
