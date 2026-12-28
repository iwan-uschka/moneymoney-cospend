"""Remember which MoneyMoney transactions were already sent, per Cospend project."""

from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path
from typing import Optional

from .errors import StateError

STATE_ENV = "MONEYMONEY_COSPEND_STATE"
STATE_VERSION = 1


def default_state_path() -> Path:
    override = os.environ.get(STATE_ENV)
    if override:
        return Path(override).expanduser()
    return Path.home() / ".local" / "state" / "moneymoney-cospend" / "sent.json"


class SentState:
    """A JSON file mapping project key -> MoneyMoney id -> created bill id.

    Every call to ``mark_sent`` rewrites the file atomically (temp file,
    fsync, rename), so a crash leaves either the old or the new version.
    """

    def __init__(self, path: Optional[Path] = None):
        self.path = path or default_state_path()
        self._data = self._load()

    def _load(self) -> dict:
        try:
            raw = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {"version": STATE_VERSION, "projects": {}}
        except UnicodeDecodeError:
            raw = None  # not UTF-8: report it as damaged below
        except OSError as exc:
            raise StateError(f"Cannot read state file {self.path}: {exc.strerror or exc}") from None
        try:
            data = json.loads(raw) if raw is not None else None
        except ValueError:
            data = None
        if (not isinstance(data, dict)
                or not isinstance(data.get("projects"), dict)
                or not all(isinstance(v, dict) for v in data["projects"].values())):
            # Starting over would forget what was sent and create duplicates.
            raise StateError(
                f"State file {self.path} is damaged. It records which transactions were already sent. "
                "Fix or move it away; without it, re-sent transactions become duplicate bills."
            )
        return data

    def is_sent(self, project: str, mm_id: str) -> bool:
        return mm_id in self._data["projects"].get(project, {})

    def sent_count(self, project: str) -> int:
        return len(self._data["projects"].get(project, {}))

    def mark_sent(self, project: str, mm_id: str, bill_id: Optional[int]) -> None:
        entries = self._data["projects"].setdefault(project, {})
        previous = entries.get(mm_id)
        entries[mm_id] = {"billId": bill_id, "sentAt": int(time.time())}
        try:
            self._write()
        except OSError as exc:
            # Put back what was recorded before, so an earlier entry is not forgotten.
            if previous is None:
                del entries[mm_id]
                if not entries:
                    del self._data["projects"][project]
            else:
                entries[mm_id] = previous
            raise StateError(
                f"Bill {bill_id} was created, but the state file {self.path} could not be written "
                f"({exc.strerror or exc}). Sending this transaction again would duplicate it."
            ) from None

    def _write(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".sent-", suffix=".tmp", dir=str(self.path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(self._data, fh, indent=1, sort_keys=True)
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
