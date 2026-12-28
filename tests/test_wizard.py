"""The setup window's step logic, with an in-process fake window, the local fake Cospend server and fake Keychain."""

from __future__ import annotations

import json
import os
import stat
import unittest

import support
from support import PASSWORD, TOKEN
from moneymoney_cospend.config import load_config, read_settings
from moneymoney_cospend.cospend import CospendClient
from moneymoney_cospend.extension import MISSING, NOT_PERMITTED, ExtensionError
from moneymoney_cospend.keychain import Keychain, account_for
from moneymoney_cospend.setupflow import CANCELLED_MESSAGE
from moneymoney_cospend.window import WindowClosed
from moneymoney_cospend.wizard import HOW_TO, TOTAL, Screen, run_wizard


class FakeUI:
    """Answers each ask() with the next (button, value); records every screen, busy ones included."""

    def __init__(self, answers, close_after=None):
        self.answers = list(answers)
        self.screens = []
        self.secrets = []
        self.close_after = close_after  # raise WindowClosed after this many asks

    def add_secret(self, value):
        self.secrets.append(value)

    def busy(self, screen):
        self.screens.append(("busy", screen))

    def ask(self, screen):
        self.screens.append(("ask", screen))
        if self.close_after is not None and len(self.asked()) > self.close_after:
            raise WindowClosed("the setup window closed (exit 1): crashed")
        if not self.answers:
            raise AssertionError(f"unexpected screen: step {screen.step} {screen.text[:40]!r}")
        answer = self.answers.pop(0)
        button, value = answer if isinstance(answer, tuple) else (answer, "")
        assert button in screen.button_ids(), (button, screen.button_ids())
        return button, value

    def asked(self):
        return [s for kind, s in self.screens if kind == "ask"]


class WizardTest(support.TempEnv):
    def setUp(self):
        super().setUp()
        self.fake = support.FakeCospend()
        self.fake.__enter__()
        self.addCleanup(self.fake.__exit__)
        self.link = self.fake.share_link
        self.kc = Keychain()
        self.account = account_for(self.fake.base, TOKEN)
        self.installed = "installed"
        self.revealed = 0
        self.logged = []

    def install(self):
        if isinstance(self.installed, list):
            item = self.installed.pop(0)
        else:
            item = self.installed
        if isinstance(item, Exception):
            raise item
        return item

    def reveal(self):
        self.revealed += 1

    def run_wizard(self, *answers, close_after=None, updates=None):
        self.ui = FakeUI(answers, close_after)
        result = run_wizard(self.ui, self.kc, lambda s, t, p: CospendClient(s, t, p, timeout=2), self.install,
                            self.config_path, reveal_files=self.reveal, log=self.logged.extend, updates=updates)
        self.assertEqual(self.ui.answers, [], "not every scripted answer was used")
        return result

    def steps(self):
        return [(kind, s.step) for kind, s in self.ui.screens]

    def happy(self, link=None):
        return ("next", ("next", link or self.link), ("next", PASSWORD), ("save", "Bob"), "done")

    def test_happy_path_one_step_after_another(self):
        result = self.run_wizard(*self.happy())
        self.assertTrue(result.ok, result.message)
        self.assertEqual(self.steps(), [("busy", 1), ("ask", 1), ("ask", 2), ("ask", 3), ("busy", 4), ("ask", 4),
                                        ("busy", 4), ("ask", 5)])
        busy = [s.busy for kind, s in self.ui.screens if kind == "busy"]
        self.assertEqual(busy, ["Installing the MoneyMoney extension…", "Testing the connection…", "Saving the settings…"])
        link, password, member, done = self.ui.asked()[1:]
        self.assertEqual((link.input, password.input, member.input), ("area", "secure", "popup"))
        self.assertEqual(password.value, "", "the password field is never prefilled")
        self.assertEqual(list(member.items), ["Alice", "Bob", "Dan"])  # Carol is inactive
        self.assertEqual((done.button_ids(), done.cancel), (["done"], False))
        self.assertIn('paid by Bob', done.text)
        self.assertIn(HOW_TO, done.text)
        self.assertEqual(self.kc.get(self.account), PASSWORD)
        self.assertEqual(stat.S_IMODE(self.config_path.stat().st_mode), 0o600)
        self.assertEqual(load_config(self.config_path, warn=lambda m: None).payer, "Bob")
        self.assertNotIn(PASSWORD, self.config_path.read_text())

    def test_every_screen_has_title_and_step_counter(self):
        self.run_wizard(*self.happy())
        for kind, screen in self.ui.screens:
            command = screen.command()
            self.assertEqual(command["total"], TOTAL)
            self.assertTrue(command["title"])
            self.assertEqual(command["cmd"], "show")
            if kind == "busy":
                self.assertEqual((command["buttons"], command["cancel"]), ([], False))

    def test_reopen_prefills_link_and_payer_and_empty_password_keeps_stored(self):
        self.run_wizard(*self.happy())
        result = self.run_wizard("next", ("next", self.link), ("next", ""), ("save", "Bob"), "done")
        self.assertTrue(result.ok)
        link, password, member = self.ui.asked()[1:4]
        self.assertEqual(link.value, self.link)
        self.assertIn("Leave the field empty to keep it", password.text)
        self.assertEqual(member.value, "Bob")
        self.assertEqual(self.kc.get(self.account), PASSWORD)

    def test_wrapped_link_is_joined(self):
        pasted = f"  {self.link[:25]}\n{self.link[25:]}\n"
        self.assertTrue(self.run_wizard(*self.happy(pasted)).ok)
        self.assertEqual(read_settings(self.config_path).share_link, self.link)

    # breaks-if: an invalid link advances to the password step or loses the typed text
    def test_invalid_link_shows_error_in_same_step(self):
        result = self.run_wizard("next", ("next", "not-a-link"), ("next", self.link), ("next", PASSWORD),
                                 ("save", "Alice"), "done")
        self.assertTrue(result.ok)
        retry = self.ui.asked()[2]
        self.assertEqual((retry.step, retry.value), (2, "not-a-link"))
        self.assertIn("must start with https://", retry.error)
        self.assertEqual(self.ui.asked()[3].error, "", "the error is gone once the link is valid")

    # breaks-if: whitespace-only input is taken as a link
    def test_whitespace_only_link(self):
        self.run_wizard("next", ("next", " \n\t"), "cancel")
        self.assertIn("share_link is empty", self.ui.asked()[2].error)

    def test_back_from_password_keeps_link(self):
        result = self.run_wizard("next", ("next", self.link), "back", ("next", self.link), ("next", PASSWORD),
                                 ("save", "Alice"), "done")
        self.assertTrue(result.ok)
        self.assertEqual([s.step for s in self.ui.asked()], [1, 2, 3, 2, 3, 4, 5])
        self.assertEqual(self.ui.asked()[3].value, self.link)

    # breaks-if: Back from the member step skips the new connection test after a password change
    def test_back_from_member_step_tests_connection_again(self):
        self.run_wizard("next", ("next", self.link), ("next", PASSWORD), "back", ("next", PASSWORD), ("save", "Dan"), "done")
        self.assertEqual(self.steps().count(("busy", 4)), 3)  # two connection tests, one save

    # breaks-if: a failed connection test saves anything, or "Try again" does not test again
    def test_connection_failure_then_retry_succeeds(self):
        self.fake.project_response = (503, "busy")
        original_ask = FakeUI.ask

        def ask(ui, screen):
            if screen.error.startswith("The connection test failed"):
                self.assertFalse(self.config_path.exists())  # nothing is saved while the failure screen shows
                self.assertEqual(self.security.items(), {})
                self.fake.project_response = None  # the server is back
            return original_ask(ui, screen)

        FakeUI.ask = ask
        self.addCleanup(setattr, FakeUI, "ask", original_ask)
        result = self.run_wizard("next", ("next", self.link), ("next", PASSWORD), "retry", ("save", "Alice"), "done")
        self.assertTrue(result.ok)
        failure = self.ui.asked()[3]
        self.assertEqual((failure.step, failure.button_ids()), (4, ["back", "retry", "cancel"]))
        self.assertNotIn(PASSWORD, failure.error)

    # breaks-if: a 401 during the connection test is not shown as "rejected the share link", or the typed password
    # reaches the error text
    def test_wrong_password_back_to_password_step(self):
        result = self.run_wizard("next", ("next", self.link), ("next", "wrong"), "back", ("next", PASSWORD),
                                 ("save", "Alice"), "done")
        self.assertTrue(result.ok)
        self.assertIn("rejected the share link", self.ui.asked()[3].error)
        self.assertNotIn("wrong", self.ui.asked()[3].error)

    # breaks-if: Cancel at any step writes the config file or a Keychain item
    def test_cancel_at_each_step_changes_nothing(self):
        self.write_config(self.link, password="", payer="Alice")
        before = self.config_path.read_text()
        prefixes = [[], ["next"], ["next", ("next", self.link)], ["next", ("next", self.link), ("next", PASSWORD)]]
        for prefix in prefixes:
            with self.subTest(step=len(prefix) + 1):
                result = self.run_wizard(*prefix, "cancel")
                self.assertEqual((result.ok, result.message), (False, CANCELLED_MESSAGE))
                self.assertEqual(self.config_path.read_text(), before)
                self.assertEqual(self.security.items(), {})

    # breaks-if: a project without active members offers an empty member list
    def test_no_active_members(self):
        self.fake.members = [{"id": 1, "name": "Ghost", "activated": False}]
        self.run_wizard("next", ("next", self.link), ("next", PASSWORD), "cancel")
        self.assertIn("no active members", self.ui.asked()[3].error)
        self.assertFalse(self.config_path.exists())

    # breaks-if: a value that is not one of the members is saved as payer
    def test_member_not_in_list_is_rejected(self):
        self.run_wizard("next", ("next", self.link), ("next", PASSWORD), ("save", "Mallory"), "cancel")
        self.assertEqual(self.ui.asked()[4].error, "Pick your name from the list.")
        self.assertFalse(self.config_path.exists())

    # breaks-if: the INI is written although the Keychain write failed, or the error leaves the window
    def test_keychain_failure_shows_error_then_retry(self):
        os.environ["FAKE_SECURITY_MODE"] = "readonly"
        original_ask = FakeUI.ask

        def ask(ui, screen):
            if screen.error.startswith("Saving failed"):
                self.assertFalse(self.config_path.exists())
                os.environ["FAKE_SECURITY_MODE"] = ""
            return original_ask(ui, screen)

        FakeUI.ask = ask
        self.addCleanup(setattr, FakeUI, "ask", original_ask)
        result = self.run_wizard("next", ("next", self.link), ("next", PASSWORD), ("save", "Alice"), ("save", "Alice"), "done")
        self.assertTrue(result.ok)
        failed = self.ui.asked()[4]
        self.assertIn("Could not store", failed.error)
        self.assertNotIn(PASSWORD, failed.error)
        self.assertEqual(self.kc.get(self.account), PASSWORD)

    # breaks-if: a payer picked for one project stays preselected after the user switches to another project's link
    def test_payer_of_previous_project_is_not_preselected(self):
        os.environ["FAKE_SECURITY_MODE"] = "readonly"
        other = self.link.replace(TOKEN, "OtherProject42")
        self.assertNotEqual(other, self.link)
        original_ask = FakeUI.ask

        def ask(ui, screen):
            if screen.error.startswith("Saving failed"):
                self.fake.token = "OtherProject42"
                self.fake.members = [{"id": 7, "name": "Aaron", "activated": True},
                                     {"id": 8, "name": "Bob", "activated": True}]
            return original_ask(ui, screen)

        FakeUI.ask = ask
        self.addCleanup(setattr, FakeUI, "ask", original_ask)
        self.run_wizard("next", ("next", self.link), ("next", PASSWORD), ("save", "Bob"), "back", "back",
                        ("next", other), ("next", PASSWORD), "cancel")
        self.assertEqual(self.ui.asked()[-1].value, "Aaron")  # the first name, not the stale "Bob"
        self.assertFalse(self.config_path.exists())

    # breaks-if: a locked Keychain during the stored-password lookup crashes the wizard
    def test_locked_keychain_on_link_step(self):
        os.environ["FAKE_SECURITY_MODE"] = "locked"
        self.run_wizard("next", ("next", self.link), "cancel")
        self.assertIn("refused to read", self.ui.asked()[2].error)

    # breaks-if: the permission help loses its "Show files" button or Show files leaves the step
    def test_extension_not_permitted_show_files_then_skip(self):
        self.installed = ExtensionError("macOS did not let ...", NOT_PERMITTED, 1, self.extensions)
        result = self.run_wizard("show", "show", "skip", ("next", self.link), ("next", PASSWORD), ("save", "Alice"), "done")
        self.assertTrue(result.ok)
        first = self.ui.asked()[0]
        self.assertEqual(first.button_ids(), ["show", "skip", "retry", "cancel"])
        self.assertEqual(self.revealed, 2)
        self.assertIn("Still to do: macOS did not let", self.ui.asked()[-1].text)
        self.assertTrue(any("reason=not_permitted errno=1 (EPERM)" in line for line in self.logged))

    def test_extension_retry_succeeds(self):
        self.installed = [ExtensionError("does not exist yet", MISSING, 2, self.extensions), "installed"]
        self.run_wizard("retry", "next", "cancel")
        self.assertEqual(self.ui.asked()[0].button_ids(), ["skip", "retry", "cancel"])  # no Show files
        self.assertIn("is installed", self.ui.asked()[1].text)
        self.assertEqual(self.steps()[:4], [("busy", 1), ("ask", 1), ("busy", 1), ("ask", 1)])

    # breaks-if: Cancel on the extension error screen continues to the link step
    def test_cancel_on_extension_error_screen(self):
        self.installed = ExtensionError("does not exist yet", MISSING, 2, self.extensions)
        result = self.run_wizard("cancel")
        self.assertEqual((result.ok, result.message), (False, CANCELLED_MESSAGE))
        self.assertEqual(self.ui.asked()[0].button_ids(), ["skip", "retry", "cancel"])
        self.assertFalse(self.config_path.exists())

    # breaks-if: a window crash before saving is swallowed instead of reaching the dialog fallback
    def test_window_closed_before_saving_raises(self):
        with self.assertRaises(WindowClosed):
            self.run_wizard("next", ("next", self.link), close_after=2)
        self.assertFalse(self.config_path.exists())

    def test_window_closed_after_saving_still_succeeds(self):
        result = self.run_wizard("next", ("next", self.link), ("next", PASSWORD), ("save", "Alice"), close_after=4)
        self.assertTrue(result.ok)
        self.assertTrue(self.config_path.exists())

    # breaks-if: the password or token reaches a screen, the log or the result
    def test_no_secret_in_screens_or_log(self):
        result = self.run_wizard(*self.happy())
        shown = json.dumps([s.command() for _, s in self.ui.screens]) + json.dumps(self.logged) + result.message
        self.assertNotIn(PASSWORD, shown)
        self.assertIn(PASSWORD, self.ui.secrets)
        self.assertIn(TOKEN, self.ui.secrets)

    def test_check_for_updates_button_then_continue(self):
        updates = FakeUpdates(check_now=["continue"])
        result = self.run_wizard("updates", *self.happy(), updates=updates)
        self.assertTrue(result.ok)
        self.assertEqual(updates.calls, ["check_now", "offer"])
        self.assertIn(("updates", "Check for updates"), self.ui.asked()[0].buttons)

    # breaks-if: the setup goes on (and keeps the app open) after an update was handed to the helper
    def test_update_from_offer_ends_setup(self):
        updates = FakeUpdates(offer="installing")
        result = self.run_wizard("next", updates=updates)
        self.assertTrue(result.ok)
        self.assertEqual(result.message, "Updating to version 0.2.0.")
        self.assertFalse(self.config_path.exists())
        self.assertEqual(updates.calls, ["offer"])

    def test_update_from_check_button_ends_setup(self):
        updates = FakeUpdates(check_now=["installing"])
        result = self.run_wizard("updates", updates=updates)
        self.assertEqual(result.message, "Updating to version 0.2.0.")
        self.assertEqual(updates.calls, ["check_now"])

    # breaks-if: Cancel on an update screen continues the setup
    def test_cancel_on_update_screens(self):
        offered = FakeUpdates(offer="cancel")
        self.assertFalse(self.run_wizard("next", updates=offered).ok)
        self.assertEqual(offered.calls, ["offer"])
        checked = FakeUpdates(check_now=["cancel"])
        self.assertFalse(self.run_wizard("updates", updates=checked).ok)
        self.assertEqual(checked.calls, ["check_now"])

    def test_without_updates_no_button(self):
        self.run_wizard(*self.happy())
        self.assertEqual(self.ui.asked()[0].button_ids(), ["next", "cancel"])


class ScreenTest(unittest.TestCase):
    def test_command_shape(self):
        c = Screen(3, "t", input="secure", buttons=[("back", "Back"), ("next", "Next")]).command()
        self.assertEqual(c, {"cmd": "show", "step": 3, "total": 5, "title": "Password", "text": "t", "input": "secure",
                             "value": "", "items": [], "buttons": [{"id": "back", "label": "Back"},
                                                                   {"id": "next", "label": "Next"}],
                             "cancel": True, "error": "", "busy": ""})

    def test_button_ids_include_cancel_only_when_allowed(self):
        self.assertEqual(Screen(5, "", buttons=[("done", "Done")], cancel=False).button_ids(), ["done"])

    def test_step_zero_uses_its_own_title(self):
        c = Screen(0, "t", title="Update", buttons=[("later", "Later")]).command()
        self.assertEqual((c["step"], c["title"]), (0, "Update"))


class FakeUpdates:
    """Stands in for updateflow.UpdateFlow: scripted outcomes for check_now and offer."""

    def __init__(self, check_now=(), offer="continue"):
        self.check_now_outcomes = list(check_now)
        self.offer_outcome = offer
        self.installing = "0.2.0"
        self.calls = []

    def check_now(self, ui):
        self.calls.append("check_now")
        return self.check_now_outcomes.pop(0)

    def offer(self, ui):
        self.calls.append("offer")
        return self.offer_outcome


if __name__ == "__main__":
    unittest.main()
