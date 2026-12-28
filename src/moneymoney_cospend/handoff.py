"""Log file and notification requests for the helper app, which has no window.

macOS shows a notification with the icon of the process that posts it. So
Python does not post notifications itself: `notify` writes one request line to
stdout, and the applet (scripts/build-app.sh) reads the output of its
`do shell script` call and runs `display notification` itself, with the app's
own icon. A request line is

    MMC-NOTIFY<TAB><1 for an error, else 0><TAB><title><TAB><message>

with line breaks and tabs in title and message replaced by spaces, and the
message cut to MESSAGE_MAX characters.
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path
from typing import Iterable, List, Optional

LOG_ENV = "MONEYMONEY_COSPEND_LOG"
LOG_MAX_BYTES = 1024 * 1024
PREVIEW_BYTES = 200
TITLE = "MoneyMoney Cospend"
NOTIFY_PREFIX = "MMC-NOTIFY"
MESSAGE_MAX = 230
TITLE_MAX = 60


def default_log_path() -> Path:
    override = os.environ.get(LOG_ENV)
    if override:
        return Path(override).expanduser()
    return Path.home() / "Library" / "Logs" / "moneymoney-cospend.log"


def log(lines: Iterable[str], path: Optional[Path] = None) -> None:
    """Append timestamped lines. Keeps one rotated copy once the log passes 1 MB."""
    path = path or default_log_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size > LOG_MAX_BYTES:
            try:
                os.replace(path, path.with_name(path.name + ".1"))
            except OSError:
                pass  # keep appending to the oversized file rather than lose log lines
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        with path.open("a", encoding="utf-8") as fh:
            for line in lines:
                fh.write(f"{stamp} {line}\n")
    except (OSError, UnicodeError):
        pass  # logging must never break the import itself


def describe_handoff(event: str, argv: List[str], paths: List[str], with_preview: bool) -> List[str]:
    """What the app received: event, argv, and per file its size (and first bytes if asked)."""
    lines = [f"handoff event={event!r} argv={argv!r} files={len(paths)}"]
    for p in paths:
        try:
            st = os.stat(p)
            line = f"  file {p!r} size={st.st_size}"
            if with_preview:
                with open(p, "rb") as fh:
                    line += f" first_bytes={fh.read(PREVIEW_BYTES)!r}"
        except OSError as exc:
            line = f"  file {p!r} unreadable: {exc.strerror or exc}"
        lines.append(line)
    return lines


def _one_line(text: str, limit: int) -> str:
    text = " ".join(text.split())  # line breaks, tabs and runs of spaces become one space
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def notification_line(message: str, title: str = TITLE, error: bool = False) -> str:
    return "\t".join((NOTIFY_PREFIX, "1" if error else "0", _one_line(title, TITLE_MAX) or TITLE,
                      _one_line(message, MESSAGE_MAX)))


def notify(message: str, title: str = TITLE, error: bool = False) -> None:
    """Log the message and ask the applet to show it as a notification (see the module docstring)."""
    log([f"notification: {' '.join(message.split())}"])
    if not message.strip():
        return
    try:
        sys.stdout.write(notification_line(message, title, error) + "\n")
        sys.stdout.flush()
    except (OSError, UnicodeError):
        pass  # the message is already in the log
