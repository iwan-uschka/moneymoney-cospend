"""The update screens of the setup window.

An automatic check (at most once per 24 hours, if switched on) runs in a
background thread while the window shows step 1. When the user leaves step 1,
`offer` shows an available update with "Later" and "Update now". The
"Check for updates" button on step 1 runs `check_now`, which always asks the
server and shows the answer. Nothing installs without a click on "Update now".
"""

from __future__ import annotations

import threading
from typing import Callable, Optional

from .updater import CheckResult, Release, UpdateError, Updater
from .wizard import CANCEL, INSTALLING, Screen

TITLE = "Update"
CONTINUE = "continue"
OFFER_WAIT = 5.0  # seconds to wait for a background check that is still running


def _screen(text: str, **kw) -> Screen:
    return Screen(0, text, title=TITLE, **kw)


def release_text(release: Release, current: str) -> str:
    text = f"MoneyMoney Cospend {release.version} is available. You have {current}."
    if release.notes:
        text += "\n\nWhat's new:\n" + "\n".join(f"• {note}" for note in release.notes[:8])
    return text


class UpdateFlow:
    def __init__(self, updater: Updater, auto: bool = True, log: Callable[[list], None] = lambda lines: None):
        self.updater = updater
        self.log = log
        self.installing: Optional[str] = None  # the version handed to the helper
        self._result: Optional[CheckResult] = None
        self._thread: Optional[threading.Thread] = None
        if not updater.enabled:
            log([f"updates: {updater.disabled_reason}"])
        elif not auto:
            log(["updates: automatic checks are switched off (check_automatically = false)"])
        elif updater.due():
            self._thread = threading.Thread(target=self._background, daemon=True)
            self._thread.start()

    def _background(self) -> None:
        try:
            self._result = self.updater.check()
        except Exception as exc:  # a background check must never break the setup
            self.log([f"update check crashed: {type(exc).__name__}: {exc}"])

    def offer(self, ui) -> str:
        """Show the result of the background check if it found an update."""
        if self._thread is None:
            return CONTINUE
        if self._thread.is_alive():
            ui.busy(_screen("", cancel=False, busy="Checking for updates…"))
            self._thread.join(OFFER_WAIT)
            if self._thread.is_alive():
                self.log(["updates: the check is still running, not waiting for it"])
                self._thread = None
                return CONTINUE
        result, self._thread = self._result, None
        if result is None or result.status != "update":
            return CONTINUE  # failures were logged; a background check stays silent
        return self._update_screen(ui, result.release)

    def check_now(self, ui) -> str:
        """The "Check for updates" button: ask the server now and show the answer."""
        if not self.updater.enabled:
            result = CheckResult("disabled", self.updater.disabled_reason)
        else:
            ui.busy(_screen("", cancel=False, busy="Checking for updates…"))
            if self._thread is not None:
                self._thread.join()  # never two checks writing update-check.json at once
            result = self.updater.check(force=True)
        if result.status == "update":
            self._thread, self._result = None, None  # a later offer() must not repeat this prompt
            return self._update_screen(ui, result.release)
        if result.status == "error":
            choice, _ = ui.ask(_screen("Could not check for updates.", error=result.message, buttons=[("ok", "OK")]))
        else:
            choice, _ = ui.ask(_screen(result.message, buttons=[("ok", "OK")]))
        return CANCEL if choice == CANCEL else CONTINUE

    def _update_screen(self, ui, release: Release) -> str:
        text = release_text(release, self.updater.current)
        error, update_label = "", "Update now"
        while True:
            choice, _ = ui.ask(_screen(text, error=error, buttons=[("later", "Later"), ("update", update_label)]))
            if choice == CANCEL:
                return CANCEL
            if choice != "update":
                self.log([f"updates: {release.version} postponed"])
                return CONTINUE
            ui.busy(_screen(text, cancel=False, busy="Preparing the update…"))
            status = getattr(ui, "status", None)
            try:
                self.updater.install(release, progress=status)
            except UpdateError as exc:
                self.log([f"update failed: {exc}"])
                error, update_label = str(exc), "Try again"
                continue
            self.installing = release.version
            ui.busy(_screen(f"Installing MoneyMoney Cospend {release.version}. The app closes now and "
                            "opens again in a few seconds.", cancel=False, busy="Installing…"))
            return INSTALLING
