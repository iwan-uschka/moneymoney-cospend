"""Keychain access through a fake `security` first on PATH. The real Keychain is never touched."""

from __future__ import annotations

import contextlib
import io
import os
import subprocess
import unittest
from unittest import mock

import support
from support import PASSWORD, TOKEN
from moneymoney_cospend.cli import main
from moneymoney_cospend.config import load_config
from moneymoney_cospend.keychain import (
    SERVICE, Keychain, KeychainError, account_for, decode_value, encode_value, label_for, resolve_password,
)

SERVER = "https://nextcloud.example.com"
TRICKY = ['pass word', 'quo"te\'s', "ünïcødé 🔑", "line1\nline2", "back\\slash $HOME `x`", "-leading-dash", " "]


class KeychainTestCase(support.TempEnv):
    def setUp(self):
        super().setUp()
        self.kc = Keychain()
        self.account = account_for(SERVER, TOKEN)

    def assert_password_not_in_argv(self, *passwords):
        calls = self.security.calls()
        self.assertTrue(calls)
        for call in calls:
            joined = " ".join(call["argv"])
            for pw in passwords:
                self.assertNotIn(pw, call["argv"])
                if pw.strip():
                    self.assertNotIn(pw, joined)
                    self.assertNotIn(pw.encode("utf-8").hex(), joined)


class KeychainTest(KeychainTestCase):
    def test_set_then_get_round_trips_tricky_passwords(self):
        for pw in TRICKY:
            self.kc.set(self.account, pw, label_for(SERVER))
            self.assertEqual(self.kc.get(self.account), pw, repr(pw))
        self.assert_password_not_in_argv(*TRICKY)

    def test_write_goes_through_stdin_of_interactive_mode(self):
        self.kc.set(self.account, PASSWORD, label_for(SERVER))
        add = [c for c in self.security.calls() if c["argv"] == ["-i"]]
        self.assertEqual(len(add), 1)
        self.assertIn(f"add-generic-password -U -s {SERVICE} -a {self.account}", add[0]["stdin"])
        self.assertIn(encode_value(PASSWORD), add[0]["stdin"])
        self.assertNotIn(PASSWORD, add[0]["stdin"])

    def test_update_existing_item(self):
        self.kc.set(self.account, "old", label_for(SERVER))
        self.kc.set(self.account, "new", label_for(SERVER))
        self.assertEqual(self.kc.get(self.account), "new")
        self.assertEqual(len(self.security.items()), 1)

    def test_several_projects_coexist(self):
        other = account_for(SERVER, "OtherToken99")
        self.kc.set(self.account, "one", label_for(SERVER))
        self.kc.set(other, "two", label_for(SERVER))
        self.assertEqual((self.kc.get(self.account), self.kc.get(other)), ("one", "two"))

    def test_account_hides_token_and_differs_per_server(self):
        self.assertTrue(self.account.startswith("nextcloud.example.com/"))
        self.assertNotIn(TOKEN, self.account)
        self.assertNotEqual(self.account, account_for("https://other.example.com", TOKEN))
        self.assertEqual(account_for("http://127.0.0.1:8080/nc", TOKEN).split("/")[0], "127.0.0.1:8080")

    def test_missing_item_is_none(self):
        self.assertIsNone(self.kc.get(self.account))

    def test_item_added_by_hand_without_prefix_is_used_as_is(self):
        self.security.put(self.account, "plain-password")
        self.assertEqual(self.kc.get(self.account), "plain-password")

    def test_delete_and_delete_missing(self):
        self.kc.set(self.account, "x", label_for(SERVER))
        self.kc.delete(self.account)
        self.kc.delete(self.account)
        self.assertIsNone(self.kc.get(self.account))

    # breaks-if: a locked keychain reads as "no password" instead of an error
    def test_locked_keychain(self):
        os.environ["FAKE_SECURITY_MODE"] = "locked"
        with self.assertRaisesRegex(KeychainError, "refused to read.*User interaction is not allowed.*Unlock"):
            self.kc.get(self.account)

    # breaks-if: a refused access prompt is treated as a missing item
    def test_denied_read(self):
        os.environ["FAKE_SECURITY_MODE"] = "denied"
        with self.assertRaisesRegex(KeychainError, "refused to read"):
            self.kc.get(self.account)

    # breaks-if: set() trusts the exit status of `security -i` instead of reading the item back
    def test_write_that_silently_fails_is_detected(self):
        os.environ["FAKE_SECURITY_MODE"] = "readonly"
        with self.assertRaisesRegex(KeychainError, "Could not store.*Write permissions error") as cm:
            self.kc.set(self.account, PASSWORD, label_for(SERVER))
        self.assertNotIn(PASSWORD, str(cm.exception))
        self.assertNotIn(encode_value(PASSWORD), str(cm.exception))

    # breaks-if: a locked keychain on delete is ignored
    def test_locked_delete(self):
        os.environ["FAKE_SECURITY_MODE"] = "locked"
        with self.assertRaisesRegex(KeychainError, "refused to delete"):
            self.kc.delete(self.account)

    # breaks-if: a missing security binary raises FileNotFoundError instead of KeychainError
    def test_security_binary_missing(self):
        kc = Keychain(security=str(self.tmp / "no-such-security"))
        for call in (lambda: kc.get(self.account), lambda: kc.set(self.account, "x"), lambda: kc.delete(self.account)):
            with self.assertRaisesRegex(KeychainError, "'security' tool was not found"):
                call()

    # breaks-if: _run stops converting TimeoutExpired into KeychainError
    def test_security_timeout(self):
        with mock.patch("subprocess.run", side_effect=subprocess.TimeoutExpired("security", 120)):
            with self.assertRaisesRegex(KeychainError, "did not answer within 2 minutes"):
                self.kc.get(self.account)

    # breaks-if: _run stops converting a generic OSError into KeychainError
    def test_security_not_executable(self):
        with mock.patch("subprocess.run", side_effect=PermissionError(13, "Permission denied")):
            with self.assertRaisesRegex(KeychainError, "Cannot run.*Permission denied"):
                self.kc.get(self.account)

    # breaks-if: get() or delete() stops accepting the "could not be found" message with an exit status other than 44
    def test_not_found_message_with_other_exit_status_means_no_item(self):
        missing = subprocess.CompletedProcess([], 1, "", "security: SecKeychainSearchCopyNext: The specified item "
                                                        "could not be found in the keychain.")
        with mock.patch("subprocess.run", return_value=missing):
            self.assertIsNone(self.kc.get(self.account))
            self.kc.delete(self.account)  # returns without raising
        broken = subprocess.CompletedProcess([], 1, "", "security: some other failure")
        with mock.patch("subprocess.run", return_value=broken):
            with self.assertRaises(KeychainError):
                self.kc.get(self.account)
            with self.assertRaises(KeychainError):
                self.kc.delete(self.account)

    # breaks-if: decode_value accepts a damaged hex value
    def test_damaged_item(self):
        with self.assertRaisesRegex(KeychainError, "damaged"):
            decode_value("mmc1:zz")
        with self.assertRaisesRegex(KeychainError, "damaged"):
            decode_value("mmc1:ff")  # not UTF-8

    # breaks-if: set() stops refusing account names that interactive mode would split
    def test_unsafe_account_rejected(self):
        with self.assertRaisesRegex(KeychainError, "unsafe"):
            self.kc.set("a b", "x")

    # breaks-if: set() stops validating the label, so a label with a space or newline reaches `security -i`
    def test_unsafe_label_rejected(self):
        with self.assertRaisesRegex(KeychainError, "unsafe"):
            self.kc.set(self.account, "x", "bad label\nadd-generic-password")
        self.assertEqual(self.security.calls(), [])

    # breaks-if: account_for or label_for puts a host with unsafe characters into the `security -i` command
    def test_odd_host_falls_back_to_safe_names(self):
        server = "https://bad!host.example"
        account = account_for(server, TOKEN)
        self.assertRegex(account, r"^[0-9a-f]{16}$")  # the bare digest, no host part
        self.assertEqual(label_for(server), SERVICE)

    # breaks-if: the safe-token check uses `$`, which accepts a trailing newline that ends the `security -i` command
    def test_trailing_newline_in_account_or_label_rejected(self):
        with self.assertRaisesRegex(KeychainError, "unsafe"):
            self.kc.set("host/abc\n", "x")
        with self.assertRaisesRegex(KeychainError, "unsafe"):
            self.kc.set("host/abc", "x", label="lab\n")


class ResolvePasswordTest(KeychainTestCase):
    def config(self, **kw):
        self.write_config(f"{SERVER}/index.php/apps/cospend/s/{TOKEN}", **kw)
        return load_config(warn=lambda m: None)

    def test_keychain_password_used(self):
        self.assertEqual(resolve_password(self.config(), self.kc).password, PASSWORD)

    # breaks-if: resolve_password reads the Keychain although the config has no password
    def test_no_password_does_not_touch_keychain(self):
        c = resolve_password(self.config(password=""), self.kc)
        self.assertEqual((c.password, c.url_password), ("", "nopass"))
        self.assertEqual(self.security.calls(), [])

    def test_legacy_ini_password_without_keychain(self):
        self.assertEqual(resolve_password(self.config(legacy=True), self.kc).password, PASSWORD)

    # breaks-if: the legacy_password fallback in resolve_password is removed, so a missing item with a legacy INI key raises
    def test_flag_set_item_missing_but_legacy_password_present(self):
        self.raw_config(f"[cospend]\nshare_link = {SERVER}/index.php/apps/cospend/s/{TOKEN}\npayer = Alice\n"
                        "password_in_keychain = true\nlink_password = legacy-pw\n")
        c = resolve_password(load_config(warn=lambda m: None), self.kc)
        self.assertEqual(c.password, "legacy-pw")

    # breaks-if: a missing Keychain item silently becomes "no password" although the config says there is one
    def test_flag_set_but_item_missing(self):
        c = self.config()
        self.security.db.write_text("{}")
        with self.assertRaisesRegex(KeychainError, "Keychain has none for this link.*set-password"):
            resolve_password(c, self.kc)


class SetPasswordCliTest(KeychainTestCase):
    LINK = f"{SERVER}/index.php/apps/cospend/s/{TOKEN}"

    def run_cli(self, *argv, stdin=""):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("sys.stdin", io.StringIO(stdin)), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(list(argv))
        self.out, self.err = out.getvalue(), err.getvalue()
        return code

    def test_reads_stdin_stores_and_migrates_legacy_key(self):
        self.write_config(self.LINK, password="old-plain", legacy=True)
        self.assertEqual(self.run_cli("set-password", stdin="new secret\n"), 0, self.err)
        self.assertEqual(self.kc.get(self.account), "new secret")
        text = self.config_path.read_text()
        self.assertIn("password_in_keychain = true", text)
        self.assertNotIn("link_password", text)
        self.assertNotIn("old-plain", text)
        self.assertNotIn("new secret", self.out + self.err)
        self.assert_password_not_in_argv("new secret")

    def test_multiline_stdin_keeps_inner_newlines(self):
        self.write_config(self.LINK, password="")
        self.assertEqual(self.run_cli("set-password", stdin="a\nb\r\n"), 0, self.err)
        self.assertEqual(self.kc.get(self.account), "a\nb")

    def test_empty_removes_password(self):
        self.write_config(self.LINK)
        self.assertEqual(self.run_cli("set-password", stdin=""), 0)
        self.assertIsNone(self.kc.get(self.account))
        self.assertIn("password_in_keychain = false", self.config_path.read_text())

    # breaks-if: set-password grows an argv option for the password
    def test_password_not_accepted_as_argument(self):
        self.write_config(self.LINK)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            with self.assertRaises(SystemExit) as cm:
                main(["set-password", "secret-on-argv"])
        self.assertEqual(cm.exception.code, 2)
        self.assertIn("unrecognized arguments", err.getvalue())

    # breaks-if: a Keychain failure in set-password still flips password_in_keychain to true
    def test_keychain_failure_leaves_config_alone(self):
        self.write_config(self.LINK, password="")
        before = self.config_path.read_text()
        os.environ["FAKE_SECURITY_MODE"] = "readonly"
        self.assertEqual(self.run_cli("set-password", stdin="pw\n"), 2)
        self.assertIn("Could not store", self.err)
        self.assertEqual(self.config_path.read_text(), before)

    # breaks-if: a config write failure after the Keychain write hides that the Keychain already changed
    def test_config_write_failure_says_keychain_was_updated(self):
        from moneymoney_cospend.errors import ConfigError
        self.write_config(self.LINK, password="")
        with mock.patch("moneymoney_cospend.cli.save_settings", side_effect=ConfigError("Cannot write config file x.")):
            self.assertEqual(self.run_cli("set-password", stdin="pw\n"), 2)
        self.assertIn("Cannot write config file x. The Keychain was already updated", self.err)
        self.assertEqual(self.kc.get(self.account), "pw")

    # breaks-if: set-password runs without a share link to derive the Keychain account from
    def test_needs_config(self):
        self.assertEqual(self.run_cli("set-password", stdin="pw\n"), 2)
        self.assertIn("No config file", self.err)
        self.assertEqual(self.security.calls(), [])


class FakeSecurityTest(support.TempEnv):
    """The fake `security` itself, so a typo in its error branches cannot make another test pass for the wrong reason."""

    def run_security(self, *argv, stdin=""):
        return subprocess.run(["security", *argv], input=stdin, capture_output=True, text=True, timeout=30)

    # breaks-if: the fake accepts an add without -U for an existing item
    def test_refuses_duplicate_add_without_update(self):
        self.security.put("acct", "old")
        proc = self.run_security("-i", stdin="add-generic-password -s moneymoney-cospend -a acct -w new\n")
        self.assertEqual(proc.returncode, 0)
        self.assertIn("already exists", proc.stderr)
        self.assertEqual(self.security.items(), {"moneymoney-cospend|acct": "old"})

    # breaks-if: the fake stores True or crashes when an interactive add has no password value
    def test_add_without_password_value_stores_nothing(self):
        for line in ("add-generic-password -s moneymoney-cospend -a acct -w\n",
                     "add-generic-password -s moneymoney-cospend -a acct\n"):
            with self.subTest(line=line):
                proc = self.run_security("-i", stdin=line)
                self.assertEqual(proc.returncode, 0)
                self.assertIn("missing password", proc.stderr)
                self.assertEqual(self.security.items(), {})

    # breaks-if: the fake runs interactive lines other than add-generic-password
    def test_unknown_interactive_command_is_refused(self):
        proc = self.run_security("-i", stdin="delete-keychain login.keychain\n")
        self.assertIn("unknown command ['delete-keychain']", proc.stderr)
        self.assertEqual(self.security.items(), {})

    # breaks-if: the fake answers a command it does not simulate with success
    def test_unsupported_command_fails(self):
        proc = self.run_security("dump-keychain")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("unsupported", proc.stderr)


if __name__ == "__main__":
    unittest.main()
