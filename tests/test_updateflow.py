"""The update screens in the setup window, with a fake updater and a fake window."""

from __future__ import annotations

import threading
import unittest

import support  # noqa: F401  (import path)
from moneymoney_cospend.updateflow import CONTINUE, UpdateFlow, release_text
from moneymoney_cospend.updater import CheckResult, Release, UpdateError
from moneymoney_cospend.wizard import CANCEL, INSTALLING

RELEASE = Release("0.2.0", "MoneyMoney-Cospend-0.2.0.zip", "https://x/z.zip", "a" * 64, 10, ("feat: faster",))


class FakeUpdater:
    def __init__(self, background=None, forced=None, enabled=True, due=True, install_errors=()):
        self.enabled = enabled
        self.disabled_reason = "Updates are switched off in this build: it contains no update key."
        self.current = "0.1.0"
        self.background = background or CheckResult("current", "latest")
        self.forced = forced or CheckResult("current", "MoneyMoney Cospend 0.1.0 is the latest version.")
        self._due = due
        self.install_errors = list(install_errors)
        self.checks = []
        self.installs = []
        self.gate = threading.Event()
        self.gate.set()

    def due(self):
        return self._due

    def check(self, force=False):
        self.checks.append(force)
        if not force:
            self.gate.wait(10)
        return self.forced if force else self.background

    def install(self, release, progress=None):
        self.installs.append(release.version)
        if progress:
            progress("Downloading the update… 50%")
        if self.install_errors:
            raise self.install_errors.pop(0)


class FakeUI:
    def __init__(self, answers):
        self.answers = list(answers)
        self.screens = []
        self.statuses = []

    def busy(self, screen):
        self.screens.append(("busy", screen))

    def status(self, text):
        self.statuses.append(text)

    def ask(self, screen):
        self.screens.append(("ask", screen))
        if not self.answers:
            raise AssertionError(f"unexpected screen {screen.text[:50]!r}")
        answer = self.answers.pop(0)
        assert answer in screen.button_ids(), (answer, screen.button_ids())
        return answer, ""

    def asked(self):
        return [s for kind, s in self.screens if kind == "ask"]


def flow(updater, auto=True):
    logged = []
    f = UpdateFlow(updater, auto=auto, log=logged.extend)
    if f._thread is not None:
        f._thread.join(10)
    return f, logged


class OfferTest(unittest.TestCase):
    def test_update_offered_and_installed(self):
        updater = FakeUpdater(background=CheckResult("update", "", RELEASE))
        f, _ = flow(updater)
        ui = FakeUI(["update"])
        self.assertEqual(f.offer(ui), INSTALLING)
        self.assertEqual(updater.installs, ["0.2.0"])
        self.assertEqual(f.installing, "0.2.0")
        screen = ui.asked()[0]
        self.assertEqual((screen.step, screen.title), (0, "Update"))
        self.assertIn("feat: faster", screen.text)
        self.assertEqual(ui.statuses, ["Downloading the update… 50%"])
        self.assertIn("closes now", ui.screens[-1][1].text)

    # breaks-if: an update installs without the user's click on "Update now"
    def test_later_installs_nothing(self):
        updater = FakeUpdater(background=CheckResult("update", "", RELEASE))
        f, _ = flow(updater)
        self.assertEqual(f.offer(FakeUI(["later"])), CONTINUE)
        self.assertEqual(updater.installs, [])

    # breaks-if: CANCEL on the update screen is turned into CONTINUE and the setup carries on
    def test_cancel_on_update_screen_cancels_setup(self):
        f, _ = flow(FakeUpdater(background=CheckResult("update", "", RELEASE)))
        self.assertEqual(f.offer(FakeUI([CANCEL])), CANCEL)

    # breaks-if: a failed install ends the setup or hides the reason
    def test_install_failure_shows_error_and_retry(self):
        updater = FakeUpdater(background=CheckResult("update", "", RELEASE),
                              install_errors=[UpdateError("Not enough free disk space for the update.")])
        f, logged = flow(updater)
        ui = FakeUI(["update", "update"])
        self.assertEqual(f.offer(ui), INSTALLING)
        retry = ui.asked()[1]
        self.assertEqual(retry.error, "Not enough free disk space for the update.")
        self.assertIn(("update", "Try again"), retry.buttons)
        self.assertTrue(any("update failed" in line for line in logged))

    # breaks-if: a failed background check shows anything to the user
    def test_background_failure_is_silent(self):
        f, _ = flow(FakeUpdater(background=CheckResult("error", "cannot reach host")))
        ui = FakeUI([])
        self.assertEqual(f.offer(ui), CONTINUE)
        self.assertEqual(ui.screens, [])

    # breaks-if: _background stops catching exceptions other than UpdateError, so the cause never reaches the log
    def test_background_crash_is_logged_and_silent(self):
        updater = FakeUpdater()

        def crash(force=False):
            raise ValueError("bad feed")

        updater.check = crash
        f, logged = flow(updater)
        ui = FakeUI([])
        self.assertEqual(f.offer(ui), CONTINUE)
        self.assertEqual(ui.screens, [])
        self.assertIn("update check crashed: ValueError: bad feed", logged)

    # breaks-if: automatic checks run although they are switched off, or more than once a day
    def test_no_background_check_when_off_or_not_due(self):
        cases = (({}, False, "automatic checks are switched off"),
                 ({"due": False}, True, None),
                 ({"enabled": False}, True, "no update key"))
        for kwargs, auto, expected in cases:
            with self.subTest(kwargs=kwargs, auto=auto):
                updater = FakeUpdater(**kwargs)
                f, logged = flow(updater, auto=auto)
                self.assertEqual(f.offer(FakeUI([])), CONTINUE)
                self.assertEqual(updater.checks, [])
                if expected:
                    self.assertTrue(any(expected in line for line in logged), logged)
                else:
                    self.assertEqual(logged, [])

    # breaks-if: a slow background check blocks the setup for longer than the wait limit
    def test_slow_background_check_is_not_awaited_forever(self):
        import moneymoney_cospend.updateflow as module
        updater = FakeUpdater(background=CheckResult("update", "", RELEASE))
        updater.gate.clear()
        old, module.OFFER_WAIT = module.OFFER_WAIT, 0.2
        try:
            logged = []
            f = UpdateFlow(updater, log=logged.extend)
            ui = FakeUI([])
            self.assertEqual(f.offer(ui), CONTINUE)
            self.assertEqual(ui.screens[0][1].busy, "Checking for updates…")
            self.assertEqual(len(ui.screens), 1)  # no update screen once the wait ran out
            self.assertEqual(updater.installs, [])
            self.assertIn("updates: the check is still running, not waiting for it", logged)
        finally:
            module.OFFER_WAIT = old
            updater.gate.set()


class ReleaseTextTest(unittest.TestCase):
    # breaks-if: the [:8] cap or the `if release.notes` guard in release_text is removed
    def test_release_text_note_boundaries(self):
        def r(n):
            return Release("0.2.0", "z", "https://x/z", "a" * 64, 1, tuple(f"n{i}" for i in range(n)))

        self.assertNotIn("What's new", release_text(r(0), "0.1.0"))
        self.assertIn("• n0", release_text(r(1), "0.1.0"))
        self.assertIn("• n7", release_text(r(8), "0.1.0"))
        self.assertIn("• n7", release_text(r(9), "0.1.0"))
        self.assertNotIn("n8", release_text(r(9), "0.1.0"))


class CheckNowTest(unittest.TestCase):
    def test_up_to_date(self):
        f, _ = flow(FakeUpdater(due=False))
        ui = FakeUI(["ok"])
        self.assertEqual(f.check_now(ui), CONTINUE)
        self.assertIn("latest version", ui.asked()[0].text)

    # breaks-if: a failed check after a click on "Check for updates" stays invisible
    def test_error_is_shown(self):
        f, _ = flow(FakeUpdater(due=False, forced=CheckResult("error", "cannot reach host: offline")))
        ui = FakeUI(["ok"])
        f.check_now(ui)
        self.assertEqual(ui.asked()[0].error, "cannot reach host: offline")

    # breaks-if: check_now contacts the server in a build that has no update key
    def test_disabled_build_says_so(self):
        updater = FakeUpdater(enabled=False)
        f, _ = flow(updater)
        ui = FakeUI(["ok"])
        f.check_now(ui)
        self.assertIn("no update key", ui.asked()[0].text)
        self.assertEqual(updater.checks, [])

    def test_update_found(self):
        f, _ = flow(FakeUpdater(due=False, forced=CheckResult("update", "", RELEASE)))
        self.assertEqual(f.check_now(FakeUI(["update"])), INSTALLING)

    # breaks-if: CANCEL on the check-now screen is turned into CONTINUE and the setup carries on
    def test_cancel(self):
        f, _ = flow(FakeUpdater(due=False))
        self.assertEqual(f.check_now(FakeUI([CANCEL])), CANCEL)

    # breaks-if: check_now leaves the background result in place, so offer() asks about the same release again
    def test_postponed_update_is_not_offered_again(self):
        updater = FakeUpdater(background=CheckResult("update", "", RELEASE), forced=CheckResult("update", "", RELEASE))
        f, _ = flow(updater)
        self.assertEqual(f.check_now(FakeUI(["later"])), CONTINUE)
        ui = FakeUI([])
        self.assertEqual(f.offer(ui), CONTINUE)
        self.assertEqual(ui.screens, [])

    # breaks-if: check_now starts its forced check while the background check still runs
    def test_check_now_waits_for_the_background_check(self):
        updater = FakeUpdater()
        updater.gate.clear()
        forced_while_gated = []
        check = updater.check

        def recording_check(force=False):
            if force:
                forced_while_gated.append(not updater.gate.is_set())
            return check(force)

        updater.check = recording_check
        f = UpdateFlow(updater, log=lambda lines: None)
        threading.Timer(0.2, updater.gate.set).start()
        self.assertEqual(f.check_now(FakeUI(["ok"])), CONTINUE)
        self.assertEqual(forced_while_gated, [False])


if __name__ == "__main__":
    unittest.main()
