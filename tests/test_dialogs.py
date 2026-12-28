"""OsaDialogs against the fake osascript first on PATH. No real dialog opens."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import support
from moneymoney_cospend.dialogs import (
    AREA_CANCEL, AREA_CHECK, AREA_OK, DialogError, OsaDialogs, parse_area_output, text_area_script,
)

LINK = "https://nextcloud.example.com/index.php/apps/cospend/s/AbCdEf123456"
TRICKY = 'say "hi" \\ back\\slash \' $(x) `y` ${z} </script> ünï 🔑'


class OsaDialogsTest(support.TempEnv):
    def setUp(self):
        super().setUp()
        self.d = OsaDialogs()

    def test_text_answer_and_prefill(self):
        self.security.script_dialogs(["typed"])
        self.assertEqual(self.d.ask_text("Link?", default="https://x"), "typed")
        call = self.security.dialog_calls()[0]
        self.assertEqual(call["argv"], ["-", "Link?", "https://x", "MoneyMoney Cospend"])
        self.assertNotIn("hidden answer", call["stdin"])

    # breaks-if: a hidden field passes its default (a stored password) as an argument
    def test_hidden_answer_never_prefilled_and_only_on_stdout(self):
        self.security.script_dialogs(["s3cret pass"])
        self.assertEqual(self.d.ask_text("Password?", default="leaked", hidden=True), "s3cret pass")
        call = self.security.dialog_calls()[0]
        self.assertIn("with hidden answer", call["stdin"])
        self.assertNotIn("leaked", call["argv"])
        self.assertNotIn("s3cret pass", call["argv"] + [call["stdin"]])

    def test_answer_keeps_inner_whitespace(self):
        self.security.script_dialogs([" a b "])
        self.assertEqual(self.d.ask_text("?"), " a b ")

    def test_cancel_is_none(self):
        self.security.script_dialogs([None, None, None])
        self.assertIsNone(self.d.ask_text("?"))
        self.assertIsNone(self.d.message("?", ["Cancel", "OK"], cancel="Cancel"))
        self.assertIsNone(self.d.choose("?", ["A"]))

    # breaks-if: a stderr that merely contains the digits -128 (here -1280) is taken as the user cancelling
    def test_error_number_containing_128_is_not_a_cancel(self):
        self.security.script_dialogs([{"rc": 1, "err": "execution error: Failed (-1280)"}])
        with self.assertRaisesRegex(DialogError, "Cannot show a dialog: execution error: Failed"):
            self.d.ask_text("?")

    # breaks-if: the default answer (the share link) is left in the DialogError text of a failed single-line dialog
    def test_failed_dialog_error_does_not_echo_the_default(self):
        self.security.script_dialogs([{"rc": 1, "err": f"execution error: bad value {LINK} (-2700)"}])
        with self.assertRaises(DialogError) as cm:
            self.d.ask_text("Link?", default=LINK)
        self.assertNotIn(LINK, str(cm.exception))
        self.assertIn("***", str(cm.exception))

    def test_choose_passes_items_and_default(self):
        self.security.script_dialogs(["Bob", ""])
        self.assertEqual(self.d.choose("Who?", ["Alice", "Bob"], "Bob"), "Bob")
        self.assertEqual(self.security.dialog_calls()[0]["argv"][1:], ["Who?", "Bob", "MoneyMoney Cospend", "Alice", "Bob"])
        self.assertIsNone(self.d.choose("Who?", ["Alice"]))  # "choose from list" returns false on Cancel

    def test_message_buttons(self):
        self.security.script_dialogs(["Try again"])
        self.assertEqual(self.d.message("Failed", ["Cancel", "Try again"], cancel="Cancel"), "Try again")
        self.assertEqual(self.security.dialog_calls()[0]["argv"][1:], ["Failed", "MoneyMoney Cospend", "Cancel", "Cancel", "Try again"])

    # breaks-if: an osascript error other than cancel is read as a cancel
    def test_script_error_raises(self):
        self.security.script_dialogs([{"rc": 1, "err": "execution error: Not authorized (-1743)"}])
        with self.assertRaisesRegex(DialogError, "-1743"):
            self.d.ask_text("?")

    # breaks-if: a missing osascript raises FileNotFoundError instead of DialogError
    def test_osascript_missing(self):
        with self.assertRaisesRegex(DialogError, "Cannot show a dialog"):
            OsaDialogs(osascript=str(self.tmp / "no-osascript")).message("x", ["OK"])


class TextAreaTest(support.TempEnv):
    def setUp(self):
        super().setUp()
        self.logged = []
        self.d = OsaDialogs(log=self.logged.extend)

    def test_ok_returns_text_with_line_breaks(self):
        self.security.script_dialogs([AREA_OK + "https://a/\nb c"])
        self.assertEqual(self.d.ask_long_text("Link?", LINK), "https://a/\nb c")
        call = self.security.dialog_calls()[0]
        self.assertEqual(call["argv"], ["-l", "JavaScript", "-", "Link?", LINK, "MoneyMoney Cospend"])
        self.assertIn("NSTextView", call["stdin"])
        self.assertEqual(self.logged, [])

    def test_empty_text(self):
        self.security.script_dialogs([AREA_OK])
        self.assertEqual(self.d.ask_long_text("?"), "")

    # breaks-if: a CANCEL marker from the text area is treated as bad output and opens the single-line fallback
    def test_cancel_is_none_and_no_fallback(self):
        self.security.script_dialogs([AREA_CANCEL])
        self.assertIsNone(self.d.ask_long_text("?", LINK))
        self.assertEqual(len(self.security.dialog_calls()), 1)

    # breaks-if: a user cancel reported by osascript itself (-128) opens the single-line fallback
    def test_osascript_cancel_error_is_cancel(self):
        self.security.script_dialogs([None])
        self.assertIsNone(self.d.ask_long_text("?", LINK))
        self.assertEqual((len(self.security.dialog_calls()), self.logged), (1, []))

    # breaks-if: the prefilled value is pasted into the script source instead of passed as an argument
    def test_prefill_with_quotes_and_backslashes_goes_as_argument(self):
        self.security.script_dialogs([AREA_OK + TRICKY])
        self.assertEqual(self.d.ask_long_text("?", TRICKY), TRICKY)
        call = self.security.dialog_calls()[0]
        self.assertEqual(call["argv"][4], TRICKY)
        self.assertNotIn(TRICKY, call["stdin"])
        self.assertEqual(call["stdin"], text_area_script())

    def test_very_long_prefill_and_answer(self):
        long = LINK + "x" * 100_000
        self.security.script_dialogs([AREA_OK + long])
        self.assertEqual(self.d.ask_long_text("?", long), long)

    # breaks-if: an osascript error in the text area ends the setup instead of falling back
    def test_script_error_falls_back_to_single_line_and_logs_without_value(self):
        self.security.script_dialogs([{"rc": 1, "err": f"execution error: Error: bad value {LINK} (-2700)"}, "typed"])
        self.assertEqual(self.d.ask_long_text("Link?", LINK), "typed")
        fallback = self.security.dialog_calls()[1]
        self.assertEqual(fallback["argv"], ["-", "Link?", LINK, "MoneyMoney Cospend"])
        self.assertEqual(len(self.logged), 1)
        self.assertIn("text area failed, using a single-line field: exit 1: execution error", self.logged[0])
        self.assertNotIn(LINK, self.logged[0])
        self.assertIn("***", self.logged[0])

    # breaks-if: unexpected output (no OK:/CANCEL marker) is taken as the typed text
    def test_unexpected_output_falls_back(self):
        self.security.script_dialogs(["something else", None])
        self.assertIsNone(self.d.ask_long_text("?"))
        self.assertIn("unexpected output of 15 characters", self.logged[0])
        calls = self.security.dialog_calls()
        self.assertEqual(len(calls), 2)  # the single-line fallback ran
        self.assertEqual(calls[1]["argv"][0], "-")

    # breaks-if: a non-zero exit with empty stderr is not logged as "unexpected output" before the fallback
    def test_failure_without_stderr_logs_unexpected_output_and_falls_back(self):
        self.security.script_dialogs([{"rc": 1, "err": ""}, "typed"])
        self.assertEqual(self.d.ask_long_text("?"), "typed")
        self.assertIn("exit 1: unexpected output of 0 characters", self.logged[0])

    # breaks-if: the `if default:` guard is removed, so an empty default makes replace("", "***") mangle the log text
    def test_empty_default_leaves_stderr_unchanged_in_log(self):
        self.security.script_dialogs([{"rc": 1, "err": "boom"}, "typed"])
        self.d.ask_long_text("?", "")
        self.assertIn("exit 1: boom", self.logged[0])
        self.assertNotIn("***", self.logged[0])

    # breaks-if: the link is cut to 200 characters before it is redacted, so a link across the cut leaks a prefix
    def test_link_across_the_log_cut_is_redacted_whole(self):
        self.security.script_dialogs([{"rc": 1, "err": "x" * 190 + LINK + " tail"}, "typed"])
        self.d.ask_long_text("?", LINK)
        self.assertNotIn("https://", self.logged[0])
        self.assertNotIn(LINK[:20], self.logged[0])
        self.assertIn("***", self.logged[0])

    # breaks-if: the log detail is not cut to 200 characters
    def test_long_stderr_is_truncated_in_log(self):
        self.security.script_dialogs([{"rc": 1, "err": "x" * 1000}, "typed"])
        self.d.ask_long_text("?", LINK)
        prefix = "text area failed, using a single-line field: exit 1: "
        self.assertEqual(len(self.logged[0]), len(prefix) + 200)

    # breaks-if: a missing osascript raises from the text area instead of reaching the fallback's DialogError
    def test_osascript_missing_falls_back_then_raises(self):
        d = OsaDialogs(osascript=str(self.tmp / "no-osascript"), log=self.logged.extend)
        with self.assertRaisesRegex(DialogError, "Cannot show a dialog"):
            d.ask_long_text("?", LINK)
        self.assertIn("text area failed", self.logged[0])


class TextAreaScriptTest(unittest.TestCase):
    def test_numbers_go_into_source_and_markers_match_parser(self):
        script = text_area_script(lines=4, width=500, font_size=12)
        self.assertIn("NSMakeRect(0, 0, 500, 76)", script)  # 4 * (12 + 5) + 8
        self.assertIn(f"'{AREA_OK}' + ObjC.unwrap", script)
        self.assertIn(f"'{AREA_CANCEL}'", script)
        self.assertIn(f"=== '{AREA_CHECK}'", script)
        self.assertNotIn("@", script)
        self.assertIn("NSApplicationActivationPolicyAccessory", script)
        self.assertIn("activateIgnoringOtherApps(true)", script)

    # breaks-if: the range check in text_area_script becomes exclusive or its limits move
    def test_number_boundaries(self):
        for kwargs in ({"lines": 1}, {"lines": 20}, {"width": 200}, {"width": 1200}, {"font_size": 8}, {"font_size": 32}):
            with self.subTest(kwargs=kwargs):
                text_area_script(**kwargs)
        for kwargs in ({"width": 199}, {"width": 1201}, {"font_size": 7}, {"font_size": 33}, {"lines": -1}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                text_area_script(**kwargs)

    # breaks-if: the builder accepts values that would put non-numbers into the script source
    def test_rejects_bad_numbers(self):
        for kwargs in ({"lines": 0}, {"lines": 21}, {"width": "440); evil("}, {"font_size": True}, {"width": 4.5}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                text_area_script(**kwargs)

    # breaks-if: parse_area_output accepts a lowercase or missing marker, or drops the "bad" result
    def test_parse_area_output(self):
        self.assertEqual(parse_area_output("OK:abc\n"), ("ok", "abc"))
        self.assertEqual(parse_area_output("OK:a\nb\n\n"), ("ok", "a\nb\n"))
        self.assertEqual(parse_area_output("OK:CANCEL\n"), ("ok", "CANCEL"))
        self.assertEqual(parse_area_output("CANCEL\n"), ("cancel", None))
        self.assertEqual(parse_area_output(""), ("bad", None))
        self.assertEqual(parse_area_output("ok:x"), ("bad", None))

    @unittest.skipUnless(Path("/usr/bin/osascript").exists() and shutil.which("osacompile"), "needs macOS")
    def test_real_osascript_compiles_script(self):
        """osacompile checks the JXA syntax. Nothing runs, no window opens."""
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "area.js"
            src.write_text(text_area_script())
            proc = subprocess.run(["osacompile", "-l", "JavaScript", "-o", str(Path(tmp) / "area.scpt"), str(src)],
                                  capture_output=True, text=True, timeout=60)
            self.assertEqual(proc.returncode, 0, proc.stderr)


if __name__ == "__main__":
    unittest.main()
