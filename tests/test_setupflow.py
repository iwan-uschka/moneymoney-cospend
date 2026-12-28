"""The setup dialogs, driven by scripted answers against the local fake Cospend server and fake Keychain."""

from __future__ import annotations

import contextlib
import io
import json
import os
import stat
import unittest
from unittest import mock

import support
from support import PASSWORD, TOKEN
from moneymoney_cospend import cli
from moneymoney_cospend.config import load_config, read_settings
from moneymoney_cospend.cospend import CospendClient
from moneymoney_cospend.extension import MISSING, NOT_A_FOLDER, NOT_PERMITTED, OTHER, ExtensionError
from moneymoney_cospend.keychain import Keychain, account_for
from moneymoney_cospend.setupflow import (
    CANCELLED_MESSAGE, LINK_PROMPT, PAYER_PROMPT, choose_password, default_payer, password_prompt, run_setup,
)

CANCEL = object()


class FakeDialogs:
    """Answers queued per call; CANCEL means the user pressed Cancel. Records every call."""

    def __init__(self, answers):
        self.answers = list(answers)
        self.calls = []

    def _next(self, call):
        self.calls.append(call)
        if not self.answers:
            raise AssertionError(f"unexpected dialog: {call}")
        answer = self.answers.pop(0)
        return None if answer is CANCEL else answer

    def ask_text(self, prompt, default="", hidden=False):
        return self._next(("ask", prompt, default, hidden))

    def ask_long_text(self, prompt, default=""):
        return self._next(("area", prompt, default, False))

    def choose(self, prompt, items, default=None):
        return self._next(("choose", prompt, list(items), default))

    def message(self, text, buttons, cancel=None):
        return self._next(("message", text, list(buttons), cancel))


class SetupFlowTest(support.TempEnv):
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
        if isinstance(self.installed, Exception):
            raise self.installed
        return self.installed

    def reveal(self):
        self.revealed += 1

    def run_flow(self, *answers):
        self.dialogs = FakeDialogs(answers)
        result = run_setup(self.dialogs, self.kc, lambda s, t, p: CospendClient(s, t, p, timeout=2), self.install,
                           self.config_path, reveal_files=self.reveal, log=self.logged.extend)
        self.assertEqual(self.dialogs.answers, [], "not every scripted answer was used")
        return result

    def kinds(self):
        return [c[0] for c in self.dialogs.calls]

    def assert_unchanged(self, before):
        self.assertEqual(self.config_path.read_text() if self.config_path.exists() else None, before)

    def test_happy_path_saves_private_ini_and_keychain_item(self):
        result = self.run_flow(self.link, PASSWORD, "Bob", "OK")
        self.assertTrue(result.ok, result.message)
        self.assertEqual(self.kinds(), ["area", "ask", "choose", "message"])
        _, link_prompt, link_default, link_hidden = self.dialogs.calls[0]
        self.assertEqual((link_prompt, link_default, link_hidden), (LINK_PROMPT, "", False))
        self.assertTrue(self.dialogs.calls[1][3], "password field must be hidden")
        self.assertEqual(self.dialogs.calls[1][2], "", "password field must never be prefilled")
        self.assertEqual(self.dialogs.calls[2][1:], (PAYER_PROMPT, ["Alice", "Bob", "Dan"], None))  # Carol inactive
        self.assertIn("paid by Bob", self.dialogs.calls[3][1])
        self.assertEqual(stat.S_IMODE(self.config_path.stat().st_mode), 0o600)
        self.assertEqual(self.kc.get(self.account), PASSWORD)
        text = self.config_path.read_text()
        self.assertNotIn(PASSWORD, text)
        self.assertNotIn("link_password", text)
        config = load_config(self.config_path, warn=lambda m: None)
        self.assertEqual((config.payer, config.password_in_keychain, config.token), ("Bob", True, TOKEN))
        self.assertIn("extension: installed", self.logged)

    # breaks-if: the password != keychain.get(account) guard in run_setup is removed, so an unchanged password is rewritten
    def test_reopen_prefills_link_and_payer_and_empty_password_keeps_stored(self):
        self.run_flow(self.link, PASSWORD, "Bob", "OK")
        security_writes = len([c for c in self.security.calls() if c["argv"] == ["-i"]])
        result = self.run_flow(self.link, "", "Bob", "OK")
        self.assertTrue(result.ok)
        self.assertEqual(self.dialogs.calls[0][2], self.link)
        self.assertEqual(self.dialogs.calls[1][1], password_prompt(True))
        self.assertIn("Leave the field empty to keep it", self.dialogs.calls[1][1])
        self.assertEqual(self.dialogs.calls[2][3], "Bob")
        self.assertEqual(self.kc.get(self.account), PASSWORD)
        self.assertEqual(len([c for c in self.security.calls() if c["argv"] == ["-i"]]), security_writes,
                         "an unchanged password must not be written again")

    def test_link_without_password(self):
        self.fake.password = ""
        result = self.run_flow(self.link, "", "Alice", "OK")
        self.assertTrue(result.ok)
        self.assertEqual(self.dialogs.calls[1][1], password_prompt(False))
        self.assertIn("password_in_keychain = false", self.config_path.read_text())
        self.assertEqual(self.security.items(), {})

    def test_legacy_plain_text_password_migrates_to_keychain(self):
        self.write_config(self.link, legacy=True)
        result = self.run_flow(self.link, "", "Alice", "OK")
        self.assertTrue(result.ok, result.message)
        self.assertIn("Leave the field empty to keep it", self.dialogs.calls[1][1])
        self.assertEqual(self.kc.get(self.account), PASSWORD)
        text = self.config_path.read_text()
        self.assertNotIn("link_password", text)
        self.assertNotIn(PASSWORD, text)
        self.assertIn("timeout = 2", text, "other settings must survive")

    # breaks-if: the legacy password of one project is offered for a different link
    def test_legacy_password_not_reused_for_other_link(self):
        self.write_config(f"https://other.example.com/index.php/apps/cospend/s/{TOKEN}", legacy=True)
        self.run_flow(self.link, CANCEL)
        self.assertEqual(self.dialogs.calls[1][1], password_prompt(False))

    # breaks-if: an invalid link is accepted or ends the setup instead of asking again
    def test_invalid_link_asks_again_with_typed_text(self):
        result = self.run_flow("not-a-link", "OK", self.link, PASSWORD, "Alice", "OK")
        self.assertTrue(result.ok)
        self.assertEqual(self.kinds()[:3], ["area", "message", "area"])
        self.assertEqual(self.dialogs.calls[2][2], "not-a-link")

    def test_link_wrapped_over_lines_is_joined_and_saved_on_one_line(self):
        half = len(self.link) // 2
        pasted = f"  {self.link[:20]}\n{self.link[20:half]} \r\n\t{self.link[half:]}\n"
        result = self.run_flow(pasted, PASSWORD, "Alice", "OK")
        self.assertTrue(result.ok, result.message)
        self.assertEqual(read_settings(self.config_path).share_link, self.link)

    # breaks-if: whitespace-only input is accepted, or the setup ends instead of asking again
    def test_whitespace_only_link_asks_again(self):
        result = self.run_flow(" \n\t ", "OK", CANCEL)
        self.assertEqual(result.message, CANCELLED_MESSAGE)
        self.assertIn("share_link is empty", self.dialogs.calls[1][1])
        self.assertEqual(self.dialogs.calls[2][2], "")

    def test_link_prompt_shows_the_example_link(self):
        self.assertIn("https://nextcloud.example.com/index.php/apps/cospend/s/AbCdEf123456", LINK_PROMPT)

    # breaks-if: a failed connection test still saves settings, or "Try again" does not re-ask
    def test_wrong_password_then_try_again(self):
        result = self.run_flow(self.link, "wrong", "Try again", self.link, PASSWORD, "Alice", "OK")
        self.assertTrue(result.ok)
        failure = self.dialogs.calls[2]
        self.assertEqual(failure[0], "message")
        self.assertIn("connection test failed", failure[1])
        self.assertEqual((failure[2], failure[3]), (["Cancel", "Try again"], "Cancel"))
        self.assertNotIn("wrong", failure[1])

    # breaks-if: cancelling after a failed connection test saves anything
    def test_wrong_password_then_cancel(self):
        result = self.run_flow(self.link, "wrong", CANCEL)
        self.assertEqual((result.ok, result.message), (False, CANCELLED_MESSAGE))
        self.assertFalse(self.config_path.exists())
        self.assertEqual(self.security.items(), {})

    # breaks-if: cancelling any step writes settings or a Keychain item
    def test_cancel_at_each_step_changes_nothing(self):
        self.write_config(self.link, password="", payer="Alice")
        before = self.config_path.read_text()
        for answers in ([CANCEL], [self.link, CANCEL], [self.link, PASSWORD, CANCEL]):
            with self.subTest(steps=len(answers)):
                result = self.run_flow(*answers)
                self.assertEqual((result.ok, result.message), (False, CANCELLED_MESSAGE))
                self.assert_unchanged(before)
                self.assertEqual(self.security.items(), {})

    # breaks-if: a project without active members gets saved with no usable payer
    def test_no_active_members(self):
        self.fake.members = [{"id": 1, "name": "Ghost", "activated": False}]
        result = self.run_flow(self.link, PASSWORD, "OK")
        self.assertFalse(result.ok)
        self.assertIn("no active members", self.dialogs.calls[-1][1])
        self.assertFalse(self.config_path.exists())

    # breaks-if: the INI is written (password_in_keychain = true) although the Keychain write failed
    def test_keychain_failure_aborts_before_ini_write(self):
        os.environ["FAKE_SECURITY_MODE"] = "readonly"
        result = self.run_flow(self.link, PASSWORD, "Alice", "OK")
        self.assertFalse(result.ok)
        self.assertIn("Setup failed", self.dialogs.calls[-1][1])
        self.assertIn("Could not store", self.dialogs.calls[-1][1])
        self.assertNotIn(PASSWORD, self.dialogs.calls[-1][1])
        self.assertFalse(self.config_path.exists())

    # breaks-if: a locked Keychain while looking up the stored password crashes the setup
    def test_locked_keychain_during_lookup(self):
        os.environ["FAKE_SECURITY_MODE"] = "locked"
        result = self.run_flow(self.link, "OK")
        self.assertFalse(result.ok)
        self.assertIn("refused to read", result.message)
        self.assertIn("Setup failed", self.dialogs.calls[-1][1])
        self.assertFalse(self.config_path.exists())
        self.assertEqual(self.security.items(), {})

    # breaks-if: a config write failure escapes as an exception instead of a dialog
    def test_config_write_failure(self):
        self.config_path = self.tmp / "file-not-dir" / "config.ini"
        (self.tmp / "file-not-dir").write_text("x")
        result = self.run_flow(self.link, PASSWORD, "Alice", "OK")
        self.assertFalse(result.ok)
        self.assertIn("config file", result.message)
        self.assertEqual(len(self.security.items()), 1, "the Keychain item is written before the INI, so it stays")

    # breaks-if: a permission problem hides the "Show files" button or ignores the click
    def test_extension_not_permitted_offers_show_files(self):
        self.installed = ExtensionError("macOS did not let ...", NOT_PERMITTED, 1, self.extensions)
        result = self.run_flow("Show files", self.link, PASSWORD, "Alice", "OK")
        self.assertTrue(result.ok)
        self.assertEqual(self.dialogs.calls[0][2], ["Show files", "Continue"])
        self.assertEqual(self.revealed, 1)
        self.assertIn("Still to do: macOS did not let", self.dialogs.calls[-1][1])
        self.assertTrue(any("reason=not_permitted errno=1 (EPERM)" in line for line in self.logged))

    # breaks-if: the Continue answer calls reveal_files
    def test_extension_not_permitted_continue_does_not_reveal(self):
        self.installed = ExtensionError("denied", NOT_PERMITTED, 1, self.extensions)
        self.run_flow("Continue", CANCEL)
        self.assertEqual(self.revealed, 0)

    # breaks-if: the reason check narrows to NOT_PERMITTED (a file in place of the folder or another error then gets
    # no "Show files" button), or the button is offered although no reveal_files callback exists
    def test_show_files_offered_for_every_reason_but_missing_and_only_with_a_callback(self):
        for reason in (NOT_A_FOLDER, OTHER):
            with self.subTest(reason=reason):
                self.installed = ExtensionError("trouble", reason, 5, self.extensions)
                self.run_flow("Continue", CANCEL)
                self.assertEqual(self.dialogs.calls[0][2], ["Show files", "Continue"])
        self.installed = ExtensionError("denied", NOT_PERMITTED, 1, self.extensions)
        self.dialogs = FakeDialogs(["OK", CANCEL])
        run_setup(self.dialogs, self.kc, lambda s, t, p: CospendClient(s, t, p, timeout=2), self.install,
                  self.config_path, reveal_files=None, log=self.logged.extend)
        self.assertEqual(self.dialogs.calls[0][2], ["OK"])
        self.assertEqual(self.revealed, 0)

    # breaks-if: a missing folder offers "Show files", which would open a folder that does not exist
    def test_extension_missing_folder_only_ok(self):
        self.installed = ExtensionError("does not exist yet", MISSING, 2, self.extensions)
        self.run_flow("OK", CANCEL)
        self.assertEqual(self.dialogs.calls[0][2], ["OK"])
        self.assertEqual(self.revealed, 0)

    # breaks-if: the password reaches a dialog argument, the log or the result message
    def test_password_never_shown_or_logged(self):
        result = self.run_flow(self.link, PASSWORD, "Alice", "OK")
        shown = json.dumps(self.dialogs.calls[2:]) + json.dumps(self.logged) + result.message
        self.assertNotIn(PASSWORD, shown)


class SetupHelpersTest(unittest.TestCase):
    def test_choose_password(self):
        self.assertEqual(choose_password("", "stored"), "stored")
        self.assertEqual(choose_password("new", "stored"), "new")
        self.assertEqual(choose_password("", None), "")

    def test_default_payer_matches_case_insensitively(self):
        self.assertEqual(default_payer(["Alice", "Bob"], " bob "), "Bob")
        self.assertIsNone(default_payer(["Alice"], "Zed"))
        self.assertIsNone(default_payer(["Alice"], ""))


class SetupThroughOsascriptTest(support.TempEnv):
    """`setup` end to end through the CLI, with the fake osascript first on PATH."""

    def test_cli_setup_with_scripted_osascript(self):
        self.extensions.mkdir()
        with support.FakeCospend() as fake:
            self.security.script_dialogs(["OK:" + fake.share_link, PASSWORD, "Dan", "OK"])
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = cli.main(["setup"])
            self.assertEqual(code, 0, out.getvalue())
            self.assertEqual(read_settings(self.config_path).payer, "Dan")
            self.assertTrue((self.extensions / "MoneyMoney-Cospend.lua").exists())
            calls = self.security.dialog_calls()
            self.assertEqual(len(calls), 4)
            for call in calls:
                self.assertNotIn(PASSWORD, call["argv"])
                self.assertNotIn(PASSWORD, call["stdin"])
            self.assertEqual(calls[0]["argv"][:3], ["-l", "JavaScript", "-"])
            self.assertIn("with hidden answer", calls[1]["stdin"])
            self.assertEqual(Keychain().get(account_for(fake.base, TOKEN)), PASSWORD)

    # breaks-if: a text area that cannot start ends the setup instead of falling back to display dialog
    def test_text_area_failure_falls_back_and_logs(self):
        self.extensions.mkdir()
        with support.FakeCospend() as fake:
            self.security.script_dialogs([{"rc": 1, "err": "execution error: Error: ReferenceError (-2700)"},
                                          fake.share_link, PASSWORD, "Dan", "OK"])
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(cli.main(["setup"]), 0)
            calls = self.security.dialog_calls()
            self.assertEqual(len(calls), 5)
            self.assertEqual(calls[1]["argv"][:2], ["-", LINK_PROMPT])
            self.assertEqual(read_settings(self.config_path).payer, "Dan")
        log = self.log_path.read_text()
        self.assertIn("text area failed, using a single-line field: exit 1: execution error: Error: ReferenceError", log)
        self.assertNotIn(PASSWORD, log)

    def test_reveal_files_opens_bundled_file_and_folder(self):
        self.extensions.mkdir()
        cli.reveal_files()
        lines = self.security.open_log.read_text().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[0].startswith("-R ") and lines[0].endswith("MoneyMoney-Cospend.lua"))
        self.assertEqual(lines[1], str(self.extensions))

    # breaks-if: a missing `open` tool makes "Show files" crash the setup
    def test_reveal_files_without_open_tool(self):
        with mock.patch("subprocess.run", side_effect=FileNotFoundError(2, "No such file")) as run:
            cli.reveal_files()
        self.assertEqual(run.call_count, 2)  # the second `open` is still tried after the first failed


if __name__ == "__main__":
    unittest.main()
