"""Config loading, share link parsing and the init template."""

from __future__ import annotations

import os
import stat
import unittest
from unittest import mock

import support
from moneymoney_cospend.config import (
    TEMPLATE, load_config, normalize_share_link, parse_share_link, read_settings, save_settings, update_ini, write_template,
)
from moneymoney_cospend.errors import ConfigError

LINK = "https://nextcloud.example.com/index.php/apps/cospend/s/AbCdEf123456"


class ShareLinkTest(unittest.TestCase):
    def test_standard_link(self):
        self.assertEqual(parse_share_link(LINK), ("https://nextcloud.example.com", "AbCdEf123456"))

    def test_pretty_url_subfolder_trailing_slash_and_query(self):
        self.assertEqual(
            parse_share_link(" https://example.org:8443/nc/apps/cospend/s/abcd/?x=1#frag "),
            ("https://example.org:8443/nc", "abcd"),
        )

    def test_token_length_boundaries(self):
        self.assertEqual(parse_share_link(LINK.replace("AbCdEf123456", "a" * 64))[1], "a" * 64)
        self.assertEqual(parse_share_link(LINK.replace("AbCdEf123456", "abcd"))[1], "abcd")

    # breaks-if: the token pattern check is dropped (Cospend rejects such tokens at routing)
    def test_bad_tokens_rejected(self):
        for token in ("abc", "a" * 65, "abc-def"):
            with self.assertRaisesRegex(ConfigError, "4 to 64 letters or digits"):
                parse_share_link(LINK.replace("AbCdEf123456", token))

    # breaks-if: parse_share_link accepts links that are not Cospend share links
    def test_wrong_links_rejected(self):
        cases = {
            "": "empty",
            "nextcloud.example.com/apps/cospend/s/abcd": "must start with https://",
            "ftp://nextcloud.example.com/apps/cospend/s/abcd": "must start with https://",
            "https://nextcloud.example.com/index.php/apps/cospend/p/myproject": "not a Cospend share link",
            "https://nextcloud.example.com/s/abcdEFGH": "not a Cospend share link",
            "https://user:pw@nextcloud.example.com/apps/cospend/s/abcd": "must not contain a user name",
            "https://user@nextcloud.example.com/apps/cospend/s/abcd": "must not contain a user name",
            "https://nextcloud.example.com:99999/apps/cospend/s/abcd": "invalid port",
            "https://nextcloud.example.com:abc/apps/cospend/s/abcd": "invalid port",
        }
        for link, message in cases.items():
            with self.assertRaisesRegex(ConfigError, message, msg=link):
                parse_share_link(link)


class LoadConfigTest(support.TempEnv):
    def test_full_config(self):
        self.write_config(LINK, extra="category_id = 5\npayment_mode_id = 7\nexpenses_only = yes\ninclude_pending = true\n"
                                      "[debug]\nlog_handoff = on")
        c = load_config()
        self.assertEqual((c.server, c.token, c.payer, c.password_in_keychain), ("https://nextcloud.example.com", "AbCdEf123456", "Alice", True))
        # load_config itself never reads the Keychain; keychain.resolve_password does
        self.assertEqual((c.password, c.legacy_password), ("", ""))
        self.assertEqual(self.security.calls(), [])
        self.assertEqual((c.category_id, c.payment_mode_id, c.expenses_only, c.include_pending, c.timeout, c.log_handoff),
                         (5, 7, True, True, 2.0, True))

    def test_defaults_and_nopass_placeholder(self):
        self.raw_config(f"[cospend]\nshare_link = {LINK}\npayer = Alice\n")
        c = load_config()
        self.assertEqual((c.category_id, c.payment_mode_id, c.expenses_only, c.include_pending, c.timeout, c.log_handoff),
                         (None, None, False, False, 30.0, False))
        self.assertEqual(c.url_password, "nopass")

    def test_legacy_plain_text_password_still_read(self):
        warnings = []
        self.write_config(LINK, password="50%off;x", legacy=True)
        c = load_config(warn=warnings.append)
        self.assertEqual((c.legacy_password, c.password, c.url_password), ("50%off;x", "50%off;x", "50%off;x"))
        self.assertIn("50%off;x", c.secrets)
        # breaks-if: the deprecation warning for a plain-text link_password is dropped
        self.assertTrue(any("deprecated" in w and "Keychain" in w for w in warnings))
        self.assertFalse(any("50%off" in w for w in warnings))

    # breaks-if: a missing config file is treated as empty instead of pointing to init
    def test_missing_file(self):
        with self.assertRaisesRegex(ConfigError, "No config file.*moneymoney-cospend init"):
            load_config()

    # breaks-if: the [cospend] section check is removed (KeyError instead of a message)
    def test_missing_section(self):
        self.raw_config("[import]\n")
        with self.assertRaisesRegex(ConfigError, r"no \[cospend\] section"):
            load_config()

    # breaks-if: configparser errors escape as tracebacks
    def test_unparsable_file(self):
        self.raw_config("share_link = no section header\n")
        with self.assertRaisesRegex(ConfigError, "Cannot read config file"):
            load_config()

    # breaks-if: _read_parser puts configparser's message, which quotes file lines, into the ConfigError
    def test_unparsable_file_hides_token_and_password(self):
        self.raw_config(f"share_link = {LINK}\nlink_password = hunter2\n")
        with self.assertRaises(ConfigError) as ctx:
            load_config()
        self.assertIn("not valid INI (line 1)", str(ctx.exception))
        self.assertNotIn("AbCdEf123456", str(ctx.exception))
        self.raw_config(f"[cospend]\nshare_link = {LINK}\nlink_password hunter2\n")
        with self.assertRaises(ConfigError) as ctx:
            load_config()
        self.assertNotIn("hunter2", str(ctx.exception))

    # breaks-if: an empty payer is accepted and fails later at the server
    def test_empty_payer(self):
        self.write_config(LINK, payer="")
        with self.assertRaisesRegex(ConfigError, "payer is empty"):
            load_config()

    # breaks-if: the template's empty share_link passes validation
    def test_untouched_template_rejected(self):
        write_template()
        with self.assertRaisesRegex(ConfigError, "share_link is empty"):
            load_config()

    # breaks-if: _optional_int / _bool / timeout parsing stop validating
    def test_invalid_values(self):
        cases = {
            "category_id = five": "category_id must be a whole number",
            "payment_mode_id = 1.5": "payment_mode_id must be a whole number",
            "expenses_only = maybe": "expenses_only must be true or false",
            "include_pending = 2": "include_pending must be true or false",
            "timeout = soon": "timeout must be a number",
        }
        for extra, message in cases.items():
            self.raw_config(f"[cospend]\nshare_link = {LINK}\npayer = A\n[import]\n{extra}\n")
            with self.assertRaisesRegex(ConfigError, message, msg=extra):
                load_config()
        self.raw_config(f"[cospend]\nshare_link = {LINK}\npayer = A\npassword_in_keychain = maybe\n")
        with self.assertRaisesRegex(ConfigError, "password_in_keychain must be true or false"):
            load_config()
        self.raw_config(f"[cospend]\nshare_link = {LINK}\npayer = A\n[debug]\nlog_handoff = x\n")
        with self.assertRaisesRegex(ConfigError, "log_handoff must be true or false"):
            load_config()

    # breaks-if: UnicodeDecodeError is no longer caught in _read_parser, so a non-UTF-8 config crashes load_config
    def test_non_utf8_config_is_config_error(self):
        self.config_path.write_bytes(b"[cospend]\npayer = M\xfcller\n")
        with self.assertRaisesRegex(ConfigError, "Cannot read config file"):
            load_config()

    def test_update_check_setting(self):
        base = f"[cospend]\nshare_link = {LINK}\npayer = A\n"
        self.raw_config(base)
        self.assertTrue(load_config().update_check)
        self.assertTrue(read_settings().update_check)
        self.raw_config(base + "[updates]\ncheck_automatically = false\n")
        self.assertFalse(load_config().update_check)
        self.assertFalse(read_settings().update_check)

    # breaks-if: a mistyped check_automatically is read as on (or off) without a word in load_config,
    # or breaks the setup window's settings read
    def test_update_check_invalid_value(self):
        self.raw_config(f"[cospend]\nshare_link = {LINK}\npayer = A\n[updates]\ncheck_automatically = maybe\n")
        with self.assertRaisesRegex(ConfigError, "check_automatically must be true or false"):
            load_config()
        self.assertTrue(read_settings().update_check)
        self.assertEqual(read_settings().payer, "A")

    def test_template_switches_update_checks_on(self):
        self.assertIn("[updates]\n", TEMPLATE)
        self.assertIn("check_automatically = true", TEMPLATE)

    # breaks-if: the timeout range check is removed (0 would mean "never wait")
    def test_timeout_bounds(self):
        for value, ok in (("0", False), ("0.1", True), ("600", True), ("601", False), ("-1", False)):
            self.raw_config(f"[cospend]\nshare_link = {LINK}\npayer = A\n[import]\ntimeout = {value}\n")
            if ok:
                self.assertEqual(load_config().timeout, float(value))
            else:
                with self.assertRaisesRegex(ConfigError, "between 0 and 600"):
                    load_config()

    # breaks-if: read_settings ignores [import] timeout, or fails on a value load_config rejects
    def test_read_settings_timeout(self):
        base = f"[cospend]\nshare_link = {LINK}\npayer = A\n"
        self.raw_config(base)
        self.assertEqual(read_settings().timeout, 30.0)
        for value, expected in (("90", 90.0), ("600", 600.0), ("601", 30.0), ("0", 30.0), ("soon", 30.0), ("nan", 30.0)):
            self.raw_config(base + f"[import]\ntimeout = {value}\n")
            self.assertEqual(read_settings().timeout, expected, value)

    # breaks-if: the http:// or chmod 600 warning in load_config is removed
    def test_warns_about_open_permissions_and_http(self):
        warnings = []
        self.write_config("http://nextcloud.example.com/apps/cospend/s/abcd", mode=0o644)
        load_config(warn=warnings.append)
        self.assertTrue(any("http://" in w for w in warnings))
        self.assertTrue(any("chmod 600" in w for w in warnings))

    # breaks-if: the permission warning fires for a correctly protected file
    def test_no_warning_for_private_https_config(self):
        warnings = []
        self.write_config(LINK, mode=0o600)
        load_config(warn=warnings.append)
        self.assertEqual(warnings, [])


class TemplateTest(support.TempEnv):
    def test_init_creates_private_file_with_template(self):
        path, created = write_template(self.tmp / "sub" / "config.ini")
        self.assertTrue(created)
        self.assertEqual(path.read_text(encoding="utf-8"), TEMPLATE)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    # breaks-if: write_template overwrites an existing config
    def test_init_twice_keeps_content_and_fixes_permissions(self):
        self.raw_config("[cospend]\nshare_link = mine\n", mode=0o644)
        path, created = write_template()
        self.assertFalse(created)
        self.assertEqual(path.read_text(encoding="utf-8"), "[cospend]\nshare_link = mine\n")
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    # breaks-if: write_template lets an OSError escape instead of a ConfigError (traceback, wrong exit code)
    @unittest.skipIf(os.geteuid() == 0, "root ignores directory permissions")
    def test_write_failure_is_config_error(self):
        folder = self.tmp / "locked"
        folder.mkdir()
        folder.chmod(0o555)
        try:
            with self.assertRaisesRegex(ConfigError, "Cannot write config file"):
                write_template(folder / "config.ini")
            with self.assertRaisesRegex(ConfigError, "Cannot write config file"):
                write_template(folder / "sub" / "config.ini")
            self.assertEqual(os.listdir(folder), [])
        finally:
            folder.chmod(0o755)


class NormalizeShareLinkTest(unittest.TestCase):
    def test_wrapped_over_three_lines(self):
        self.assertEqual(normalize_share_link("https://nextcloud.example.com/index.php/\napps/cospend/s/\nAbCdEf123456"), LINK)

    def test_surrounding_whitespace_trailing_newline_tabs_crlf(self):
        self.assertEqual(normalize_share_link(f"\t  {LINK}\r\n"), LINK)
        self.assertEqual(normalize_share_link(LINK.replace("/s/", "/s/\t ")), LINK)

    def test_unicode_spaces_and_invisible_characters(self):
        self.assertEqual(normalize_share_link(f"\u00a0\ufeff{LINK[:10]}\u200b\u2028{LINK[10:]}\u3000"), LINK)
        self.assertEqual(normalize_share_link("https://straße.example/apps/cospend/s/abcd"), "https://straße.example/apps/cospend/s/abcd")

    # breaks-if: parse_share_link stops rejecting an empty or whitespace-only link
    def test_empty_and_whitespace_only(self):
        self.assertEqual(normalize_share_link(""), "")
        self.assertEqual(normalize_share_link(" \n\t\r "), "")
        with self.assertRaisesRegex(ConfigError, "share_link is empty"):
            parse_share_link(normalize_share_link(" \n "))

    def test_idempotent(self):
        once = normalize_share_link(f" {LINK}\n")
        self.assertEqual(normalize_share_link(once), once)

    # breaks-if: normalizing hides an invalid link from parse_share_link
    def test_validation_still_applies_after_joining(self):
        with self.assertRaisesRegex(ConfigError, "not a Cospend share link"):
            parse_share_link(normalize_share_link("https://nextcloud.example.com/\nindex.php/apps/cospend/p/x"))
        with self.assertRaisesRegex(ConfigError, "token must be 4 to 64"):
            parse_share_link(normalize_share_link(LINK + "x" * 100_000))

    # breaks-if: the example link is dropped from the share_link error messages
    def test_error_messages_show_the_example_link(self):
        for bad in ("nextcloud.example.com/x", "https://nextcloud.example.com/s/abcd"):
            with self.assertRaisesRegex(ConfigError, "https://nextcloud.example.com/index.php/apps/cospend/s/AbCdEf123456"):
                parse_share_link(bad)


class UpdateIniTest(unittest.TestCase):
    def test_sets_existing_key_keeps_comments_and_other_sections(self):
        text = "# top\n[cospend]\n# the link\nshare_link = old\npayer = A\n[import]\ntimeout = 5\n"
        out = update_ini(text, "cospend", {"share_link": "new"})
        self.assertEqual(out, "# top\n[cospend]\n# the link\nshare_link = new\npayer = A\n[import]\ntimeout = 5\n")

    def test_none_removes_key_and_duplicates(self):
        out = update_ini("[cospend]\nlink_password = x\nLINK_PASSWORD: y\npayer = A\n", "cospend", {"link_password": None})
        self.assertEqual(out, "[cospend]\npayer = A\n")

    def test_missing_key_goes_below_header(self):
        out = update_ini("[cospend]\npayer = A\n[import]\n", "cospend", {"password_in_keychain": "true"})
        self.assertEqual(out, "[cospend]\npassword_in_keychain = true\npayer = A\n[import]\n")

    # breaks-if: a key of the same name in another section is changed
    def test_same_key_in_other_section_untouched(self):
        out = update_ini("[import]\npayer = keep\n", "cospend", {"payer": "B"})
        self.assertEqual(out, "[import]\npayer = keep\n\n[cospend]\npayer = B\n")

    # breaks-if: _KEY_RE matches indented lines again, or continuation lines of a removed key stay behind
    def test_continuation_lines_follow_their_key(self):
        text = "[cospend]\nshare_link = a\n  payer: x\n  [not a header]\nlink_password = old\n  more\npayer = A\n"
        out = update_ini(text, "cospend", {"payer": "B", "link_password": None})
        self.assertEqual(out, "[cospend]\nshare_link = a\n  payer: x\n  [not a header]\npayer = B\n")

    def test_missing_section_without_additions_adds_nothing(self):
        self.assertEqual(update_ini("[import]\n", "cospend", {"link_password": None}), "[import]\n")


class SaveSettingsTest(support.TempEnv):
    def test_new_file_starts_from_template_and_is_private(self):
        save_settings({"share_link": LINK, "payer": "Bob"}, self.config_path)
        self.assertEqual(stat.S_IMODE(self.config_path.stat().st_mode), 0o600)
        config = load_config(warn=lambda m: None)
        self.assertEqual((config.token, config.payer), ("AbCdEf123456", "Bob"))
        self.assertIn("[import]", self.config_path.read_text())

    # breaks-if: a value with a line break injects a second INI line (for example a fake link_password)
    def test_line_breaks_in_values_are_folded(self):
        save_settings({"payer": "Bob\nlink_password = x"}, self.config_path)
        self.assertEqual(read_settings(self.config_path).payer, "Bob link_password = x")
        self.assertEqual(read_settings(self.config_path).legacy_password, "")

    def test_rewrite_fixes_open_permissions(self):
        self.raw_config("[cospend]\npayer = A\n", mode=0o644)
        save_settings({"payer": "B"})
        self.assertEqual(stat.S_IMODE(self.config_path.stat().st_mode), 0o600)

    # breaks-if: the except around read_text in save_settings is removed, so a non-UTF-8 config escapes as UnicodeDecodeError
    def test_unreadable_existing_config_is_config_error_and_stays_untouched(self):
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        content = b"[cospend]\npayer = M\xfcller\n"  # latin-1, not UTF-8
        self.config_path.write_bytes(content)
        with self.assertRaisesRegex(ConfigError, "Cannot read config file"):
            save_settings({"payer": "B"})
        self.assertEqual(self.config_path.read_bytes(), content)

    # breaks-if: the OSError from a failed write (here: mkstemp in a read-only folder) escapes instead of becoming ConfigError
    @unittest.skipIf(os.geteuid() == 0, "root ignores directory permissions")
    def test_write_failure_is_config_error(self):
        folder = self.tmp / "locked"
        folder.mkdir()
        folder.chmod(0o555)
        try:
            with self.assertRaisesRegex(ConfigError, "Cannot write config file"):
                save_settings({"payer": "B"}, folder / "config.ini")
            self.assertEqual(os.listdir(folder), [])
        finally:
            folder.chmod(0o755)

    # breaks-if: a failed os.replace leaves the .config-*.tmp file (with the settings) behind
    def test_failed_replace_removes_temp_file(self):
        folder = self.tmp / "target"
        folder.mkdir()
        with mock.patch("moneymoney_cospend.config.os.replace", side_effect=OSError(5, "Input/output error")):
            with self.assertRaisesRegex(ConfigError, "Cannot write config file"):
                save_settings({"payer": "B"}, folder / "config.ini")
        self.assertEqual(os.listdir(folder), [])

    # breaks-if: the read guard in save_settings is removed and a UnicodeDecodeError escapes
    def test_unreadable_existing_file_is_config_error(self):
        self.config_path.write_bytes(b"\xff\xfe\x00bad")
        with self.assertRaisesRegex(ConfigError, "Cannot read config file"):
            save_settings({"payer": "B"}, self.config_path)

    def test_read_settings_is_lenient(self):
        self.assertEqual(read_settings(self.tmp / "none.ini").share_link, "")
        self.raw_config("not an ini [")
        self.assertEqual(read_settings().payer, "")


if __name__ == "__main__":
    unittest.main()
