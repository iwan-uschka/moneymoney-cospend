"""End-to-end: the CLI commands against a local fake Cospend server."""

from __future__ import annotations

import contextlib
import io
import json
import os
import stat
import sys
import unittest
from decimal import Decimal
from unittest import mock

import support
from support import PASSWORD, TOKEN, FakeCospend, row
from moneymoney_cospend.cli import main
from moneymoney_cospend.errors import BillError


class CliTestCase(support.TempEnv):
    def setUp(self):
        super().setUp()
        self.fake = FakeCospend().__enter__()
        self.addCleanup(self.fake.__exit__)

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(list(argv))
        self.out, self.err = out.getvalue(), err.getvalue()
        for secret in (PASSWORD, TOKEN):
            self.assertNotIn(secret, self.out + self.err)
        return code

    def posts(self):
        return [r for r in self.fake.requests if r[0] == "POST"]


class PushTest(CliTestCase):
    def setUp(self):
        super().setUp()
        self.write_config(self.fake.share_link)

    def test_three_rows_create_three_bills(self):
        export = self.write_export([row(1, "-12.34"), row(2, "-5"), row(3, "20", name="Bob", purpose="Rückzahlung")])
        self.assertEqual(self.run_cli("push", str(export)), 0, self.err)
        self.assertEqual([b["amount"] for b in self.fake.bills], [12.34, 5, -20])
        self.assertEqual({b["payer"] for b in self.fake.bills}, {1})
        self.assertEqual({b["payedFor"] for b in self.fake.bills}, {"1,2,4"})
        self.assertEqual(self.fake.bills[2]["what"], "Bob - Rückzahlung")
        self.assertIn('Created 3 bills in Cospend project "WG Kasse".', self.out)

    def test_one_row(self):
        self.assertEqual(self.run_cli("push", str(self.write_export([row(1)]))), 0)
        self.assertIn("Created 1 bill in", self.out)

    # breaks-if: the state check in push() is removed (second run duplicates bills)
    def test_second_run_creates_nothing(self):
        export = self.write_export([row(1), row(2)])
        self.assertEqual(self.run_cli("push", str(export)), 0)
        self.assertEqual(self.run_cli("push", str(export)), 0)
        self.assertEqual(len(self.posts()), 2)
        self.assertIn("Created 0 bills", self.out)
        self.assertIn("Skipped 2: 2 already sent.", self.out)

    # breaks-if: failed rows are recorded as sent, or one failure stops the remaining rows
    def test_500_on_one_bill_of_three_then_retry(self):
        export = self.write_export([row(1), row(2), row(3)])
        self.fake.bill_responses = [None, 500, None]
        self.assertEqual(self.run_cli("push", str(export)), 1)
        self.assertEqual(len(self.fake.bills), 2)
        self.assertIn("Created 2 bills", self.out)
        self.assertIn("transaction 2: ", self.out)
        self.assertIn("HTTP 500", self.out)
        # retry: only the failed row is sent again
        self.assertEqual(self.run_cli("push", str(export)), 0)
        self.assertEqual(len(self.posts()), 4)
        self.assertEqual(json.loads(self.posts()[-1][3])["comment"], "moneymoney-id:2")
        self.assertIn("Created 1 bill", self.out)
        self.assertIn("2 already sent", self.out)

    # breaks-if: --dry-run posts bills or writes the state file
    def test_dry_run_sends_and_records_nothing(self):
        export = self.write_export([row(1), row(2)])
        self.assertEqual(self.run_cli("push", "--dry-run", str(export)), 0)
        self.assertEqual(self.posts(), [])
        self.assertFalse(self.state_path.exists())
        self.assertIn("Would create 2 bills", self.out)
        self.assertEqual(self.out.count("[dry-run] "), 2)
        self.assertIn('"amount":12.34', self.out)

    # breaks-if: the KeyboardInterrupt handler in cli.main is removed
    def test_keyboard_interrupt_exits_usage(self):
        with mock.patch("moneymoney_cospend.cli.read_export", side_effect=KeyboardInterrupt):
            self.assertEqual(self.run_cli("push", str(self.write_export([row(1)]))), 2)
        self.assertNotIn("Traceback", self.err)
        self.assertEqual(self.posts(), [])

    def test_empty_selection_is_nothing_to_do(self):
        self.assertEqual(self.run_cli("push", str(self.write_export([]))), 0)
        self.assertIn("Nothing to do", self.out)
        self.assertEqual(self.fake.requests, [])

    # breaks-if: an export with only invalid rows contacts the server, or its invalid rows stop counting as failures
    def test_export_with_only_invalid_rows_fails_without_a_request(self):
        path = self.write_export([{"amount": -1, "bookingDate": 0}])
        self.assertEqual(self.run_cli("push", str(path)), 1)
        self.assertEqual(self.fake.requests, [])
        self.assertIn("Created 0 bills.\n", self.out)  # no project name: the project was never loaded
        self.assertIn("Failed 1:", self.out)
        self.assertIn("row 1: row has no MoneyMoney id", self.out)

    # breaks-if: the mask call around a failed bill's message in push() is removed, so a secret in it reaches the summary
    def test_secrets_in_a_bill_failure_message_are_masked_in_the_summary(self):
        with mock.patch("moneymoney_cospend.cospend.CospendClient.create_bill",
                        side_effect=BillError(f"server said {TOKEN} and {PASSWORD}")):
            self.assertEqual(self.run_cli("push", str(self.write_export([row(1)]))), 1)
        self.assertIn("transaction 1: server said *** and ***", self.out)

    # breaks-if: a state write failure after a created bill is swallowed, or the run keeps sending later rows
    def test_state_write_failure_stops_the_run_and_names_the_created_bill(self):
        with mock.patch("moneymoney_cospend.state.os.replace", side_effect=OSError(28, "No space left on device")):
            self.assertEqual(self.run_cli("push", str(self.write_export([row(1), row(2)]))), 2)
        self.assertIn("Bill 101 was created", self.err)
        self.assertEqual(len(self.posts()), 1)

    def test_skip_rules_counted_not_silent(self):
        rows = [row(1), row(1), row(2, booked=False), row(3, "0"), row(4, "15"), row(5)]
        self.write_config(self.fake.share_link, extra="expenses_only = true")
        self.assertEqual(self.run_cli("push", str(self.write_export(rows))), 0)
        self.assertEqual([json.loads(p[3])["comment"] for p in self.posts()], ["moneymoney-id:1", "moneymoney-id:5"])
        self.assertIn("Skipped 4: 1 pending (not booked yet), 1 incoming money (expenses_only = true), "
                      "1 zero amount, 1 listed twice in the export.", self.out)

    def test_pending_included_when_configured(self):
        self.write_config(self.fake.share_link, extra="include_pending = true")
        self.assertEqual(self.run_cli("push", str(self.write_export([row(1, booked=False)]))), 0)
        self.assertEqual(len(self.fake.bills), 1)

    def test_category_and_payment_mode_sent(self):
        self.write_config(self.fake.share_link, extra="category_id = 5\npayment_mode_id = 7")
        self.run_cli("push", str(self.write_export([row(1)])))
        self.assertEqual((self.fake.bills[0]["categoryId"], self.fake.bills[0]["paymentModeId"]), (5, 7))

    def test_tricky_strings_and_exact_amounts_reach_cospend(self):
        text = ('{"transactions":[{"id":1,"amount":-1234567890.12,"bookingDate":0,"name":"A \\"B\\" \\\\ C",'
                '"purpose":"line1\\nline2\\u0001","comment":"Notiz \\u00e4\\ud83d\\ude00"}]}')
        export = self.tmp / "tricky.json"
        export.write_text(text, encoding="utf-8")
        self.assertEqual(self.run_cli("push", str(export)), 0, self.err)
        body = self.posts()[0][3].decode("utf-8")
        self.assertIn('"amount":1234567890.12,', body)
        sent = json.loads(body, parse_float=Decimal)
        self.assertEqual(sent["what"], 'A "B" \\ C - line1')
        self.assertEqual(sent["comment"], "moneymoney-id:1\nNotiz ä\U0001F600")
        self.assertEqual(sent["timestamp"], 0)

    # breaks-if: invalid rows are dropped silently with exit 0
    def test_invalid_row_reported_and_others_sent(self):
        export = self.write_export([{"amount": -1, "bookingDate": 0}, row(2)])
        self.assertEqual(self.run_cli("push", str(export)), 1)
        self.assertEqual(len(self.fake.bills), 1)
        self.assertIn("row 1: row has no MoneyMoney id", self.out)

    # breaks-if: an unknown payer creates bills with some other member as payer
    def test_unknown_payer(self):
        self.write_config(self.fake.share_link, payer="Eve")
        self.assertEqual(self.run_cli("push", str(self.write_export([row(1)]))), 2)
        self.assertIn("'Eve' is not a member", self.err)
        self.assertIn("Alice, Bob, Dan", self.err)
        self.assertEqual(self.posts(), [])

    # breaks-if: a wrong link password exits 0 or prints the password
    def test_wrong_password(self):
        self.write_config(self.fake.share_link, password="wrong")
        self.assertEqual(self.run_cli("push", str(self.write_export([row(1)]))), 3)
        self.assertIn("rejected the share link (Project password is invalid)", self.err)
        self.assertNotIn("wrong", self.err)

    # breaks-if: a 401 during bill creation lets the run continue through every row
    def test_viewer_link_stops_after_first_bill(self):
        self.fake.bill_responses = [("raw", 401, '{"message":"Insufficient access level"}')]
        self.assertEqual(self.run_cli("push", str(self.write_export([row(1), row(2)]))), 3)
        self.assertEqual(len(self.posts()), 1)
        self.assertFalse(self.state_path.exists())

    # breaks-if: an unreachable server exits 0
    def test_unreachable_server(self):
        self.write_config("http://127.0.0.1:9/apps/cospend/s/" + TOKEN)
        self.assertEqual(self.run_cli("push", str(self.write_export([row(1)]))), 3)
        self.assertIn("Cannot reach 127.0.0.1:9", self.err)

    # breaks-if: read_export errors escape as tracebacks or exit 0
    def test_bad_input_files(self):
        missing = self.tmp / "missing.json"
        self.assertEqual(self.run_cli("push", str(missing)), 2)
        self.assertIn("Cannot read", self.err)
        broken = self.tmp / "broken.json"
        broken.write_text('{"transactions": [', encoding="utf-8")
        self.assertEqual(self.run_cli("push", str(broken)), 2)
        self.assertIn("not valid JSON", self.err)
        latin = self.tmp / "latin1.json"
        latin.write_bytes('{"transactions":[{"name":"M\xfcller"}]}'.encode("latin-1"))
        self.assertEqual(self.run_cli("push", str(latin)), 2)
        self.assertIn("not UTF-8", self.err)

    # breaks-if: the size guard in read_export is removed or moves (a file over the limit is read into memory)
    def test_export_size_limit_is_inclusive_of_the_limit_itself(self):
        path = self.write_export([row(1)])
        size = path.stat().st_size
        with mock.patch("moneymoney_cospend.exportfile.MAX_FILE_BYTES", size):
            self.assertEqual(self.run_cli("push", str(path)), 0, self.err)
        with mock.patch("moneymoney_cospend.exportfile.MAX_FILE_BYTES", size - 1):
            self.assertEqual(self.run_cli("push", str(path)), 2)
        self.assertIn("is larger than", self.err)

    # breaks-if: read_export decodes with plain utf-8, so a file that starts with a BOM is rejected as invalid JSON
    def test_export_with_utf8_bom_is_accepted(self):
        path = self.write_export([row(1)])
        path.write_bytes(b"\xef\xbb\xbf" + path.read_bytes())
        self.assertEqual(self.run_cli("push", str(path)), 0, self.err)
        self.assertEqual(len(self.fake.bills), 1)

    # breaks-if: push runs without a config file
    def test_missing_config(self):
        self.config_path.unlink()
        self.assertEqual(self.run_cli("push", str(self.write_export([row(1)]))), 2)
        self.assertIn("No config file", self.err)
        self.assertEqual(self.fake.requests, [])

    # breaks-if: a damaged state file is ignored and everything is sent again
    def test_damaged_state_blocks_push(self):
        self.state_path.parent.mkdir(parents=True)
        self.state_path.write_text("garbage")
        self.assertEqual(self.run_cli("push", str(self.write_export([row(1)]))), 2)
        self.assertIn("is damaged", self.err)
        self.assertEqual(self.posts(), [])


class ProjectKeyTest(unittest.TestCase):
    """push() called directly with a stub client, for a project answer without an id."""

    class StubClient:
        def __init__(self, token, project_id):
            from moneymoney_cospend.cospend import ProjectInfo
            from moneymoney_cospend.mapping import Member
            self.token = token
            self.project = ProjectInfo(id=project_id, name="P", members=[Member(1, "Alice", True)])
            self.created = 0

        def get_project(self):
            return self.project

        def create_bill(self, bill):
            self.created += 1
            return self.created

    # breaks-if: push() keys the sent state by the (empty) project id alone, so two links share it
    def test_missing_project_id_keeps_projects_apart(self):
        import tempfile
        from pathlib import Path
        from moneymoney_cospend.config import Config
        from moneymoney_cospend.exportfile import parse_export
        from moneymoney_cospend.push import push
        from moneymoney_cospend.state import SentState
        export = parse_export(json.dumps({"transactions": [row(1)]}))
        with tempfile.TemporaryDirectory() as d:
            state = SentState(Path(d) / "sent.json")
            for token in ("TokenA1", "TokenB2"):
                config = Config(path=Path(d) / "c.ini", server="https://cloud.example", token=token, payer="Alice")
                client = self.StubClient(token, "")
                report = push(export, config, client, state)
                self.assertEqual((report.created, report.already_sent), (1, 0), token)
            self.assertTrue(state.is_sent("https://cloud.example#TokenA1", "1"))
            self.assertTrue(state.is_sent("https://cloud.example#TokenB2", "1"))


class OtherCommandsTest(CliTestCase):
    def test_init_prints_path_and_sets_0600(self):
        self.assertEqual(self.run_cli("init"), 0)
        self.assertIn(f"Created {self.config_path}", self.out)
        self.assertEqual(stat.S_IMODE(self.config_path.stat().st_mode), 0o600)
        self.assertEqual(self.run_cli("init"), 0)
        self.assertIn("already exists", self.out)

    def test_members_lists_names_and_ids(self):
        self.write_config(self.fake.share_link)
        self.assertEqual(self.run_cli("members"), 0)
        self.assertIn("  Carol  (inactive)", self.out)
        self.assertIn("payer = Alice matches a member.", self.out)
        self.assertIn("5 = Groceries", self.out)
        self.assertIn("7 = Card", self.out)

    # breaks-if: the members command stops warning that the configured payer is not in the project
    def test_members_warns_on_unknown_payer(self):
        self.write_config(self.fake.share_link, payer="Eve")
        self.assertEqual(self.run_cli("members"), 0)
        self.assertIn("Warning: payer 'Eve' is not a member", self.out)


class HandleTest(CliTestCase):
    """The command the helper app runs: always exit 0, report by notification and log."""

    def log_text(self):
        return self.log_path.read_text(encoding="utf-8") if self.log_path.exists() else ""

    def test_open_event_pushes_and_notifies(self):
        self.write_config(self.fake.share_link)
        export = self.write_export([row(1), row(2)])
        self.assertEqual(self.run_cli("handle", "--event", "open", str(export)), 0)
        self.assertEqual(len(self.fake.bills), 2)
        log = self.log_text()
        self.assertIn("handoff event='open'", log)
        self.assertIn(f"file '{export}' size={export.stat().st_size}", log)
        self.assertNotIn("first_bytes", log)
        self.assertIn("notification: Created 2, skipped 0.", log)
        # breaks-if: the result goes back to posting through osascript instead of the applet's stdout
        self.assertEqual(self.out, "MMC-NOTIFY\t0\tMoneyMoney Cospend\tCreated 2, skipped 0.\n")
        self.assertEqual(self.security.dialog_calls(), [])

    # breaks-if: handle or push starts filtering files by extension
    def test_any_file_extension_is_accepted(self):
        self.write_config(self.fake.share_link)
        for i, name in enumerate(("MoneyMoney-1234.mmcospend", "no-extension", "export.json")):
            export = self.write_export([row(10 + i)], name=name)
            self.assertEqual(self.run_cli("handle", "--event", "open", str(export)), 0)
        self.assertEqual(self.run_cli("push", str(self.write_export([row(20)], name="x.mmcospend"))), 0, self.err)
        self.assertEqual(sorted(b["comment"] for b in self.fake.bills),
                         ["moneymoney-id:10", "moneymoney-id:11", "moneymoney-id:12", "moneymoney-id:20"])

    def test_log_handoff_flag_and_config_add_first_bytes(self):
        self.write_config(self.fake.share_link)
        export = self.write_export([])
        self.run_cli("handle", "--log-handoff", str(export))
        self.assertIn("first_bytes=b'{\"exportedAt\"", self.log_text())
        self.assertIn("notification: Nothing to do: no transactions selected.", self.log_text())
        self.log_path.unlink()
        self.write_config(self.fake.share_link, extra="[debug]\nlog_handoff = true")
        self.run_cli("handle", str(export))
        self.assertIn("first_bytes=", self.log_text())

    def test_argv_event_without_files_explains_usage(self):
        self.assertEqual(self.run_cli("handle"), 0)
        self.assertIn("handoff event='argv' argv=", self.log_text())
        self.assertIn("Umsätze an Cospend (JSON) senden", self.log_text())
        self.assertEqual(self.security.dialog_calls(), [])

    # breaks-if: the run event stops starting the setup (the share link dialog), or a cancel is not logged as cancelled
    def test_run_event_starts_setup_dialogs(self):
        self.extensions.mkdir()
        self.security.script_dialogs(["CANCEL"])  # cancel the share link text area
        self.assertEqual(self.run_cli("handle", "--event", "run"), 0)
        self.assertIn("handoff event='run' argv=", self.log_text())
        self.assertIn("setup: Setup cancelled. Your settings are unchanged.", self.log_text())
        self.assertIn("Paste the Cospend share link", self.security.dialog_calls()[0]["argv"][3])

    # breaks-if: a dialog failure in the setup escapes cmd_handle (the app would show a raw error)
    def test_run_event_dialog_failure_notifies(self):
        self.assertEqual(self.run_cli("handle", "--event", "run"), 0)
        self.assertIn("notification: Setup failed: Cannot show a dialog", self.log_text())

    # breaks-if: handle exits non-zero or stays silent when the config is missing
    def test_missing_config_notifies_setup_needed(self):
        export = self.write_export([row(1)])
        self.assertEqual(self.run_cli("handle", str(export)), 0)
        self.assertIn("notification: Setup needed: No config file", self.log_text())
        self.assertEqual(self.fake.requests, [])

    # breaks-if: row failures are not part of the notification
    def test_failures_in_notification_and_password_masked_in_log(self):
        self.write_config(self.fake.share_link)
        self.fake.bill_responses = [None, 500]
        self.run_cli("handle", str(self.write_export([row(1), row(2)])))
        log = self.log_text()
        self.assertIn("notification: Created 1, skipped 0, failed 1.", log)
        self.assertNotIn(PASSWORD, log)
        self.assertNotIn(TOKEN, log)

    # breaks-if: an auth error in the app path is logged unmasked or not notified
    def test_auth_error_notified(self):
        self.write_config(self.fake.share_link, password="wrong-pw")
        self.run_cli("handle", str(self.write_export([row(1)])))
        log = self.log_text()
        self.assertIn("notification: Error: ", log)
        self.assertIn("Project password is invalid", log)
        self.assertNotIn("wrong-pw", log)

    # breaks-if: the catch-all in cmd_handle is removed (the app would show a raw traceback)
    def test_unexpected_exception_logged_and_notified(self):
        from unittest import mock
        self.write_config(self.fake.share_link)
        with mock.patch("moneymoney_cospend.cli.push", side_effect=RuntimeError("boom " + TOKEN)):
            self.assertEqual(self.run_cli("handle", str(self.write_export([row(1)]))), 0)
        log = self.log_text()
        self.assertIn("RuntimeError: boom ***", log)
        self.assertIn("notification: Unexpected error", log)

    def test_skipped_only_and_empty_selection_lines(self):
        self.write_config(self.fake.share_link)
        export = self.write_export([row(1)])
        self.run_cli("handle", str(export))
        self.assertEqual(self.run_cli("handle", str(export)), 0)
        self.assertEqual(self.out, "MMC-NOTIFY\t0\tMoneyMoney Cospend\tCreated 0, skipped 1.\n")
        self.assertEqual(self.run_cli("handle", str(self.write_export([]))), 0)
        self.assertEqual(self.out, "MMC-NOTIFY\t0\tMoneyMoney Cospend\tNothing to do: no transactions selected.\n")

    # breaks-if: an error result is not flagged as an error, or handle exits non-zero
    def test_error_line_is_flagged(self):
        self.assertEqual(self.run_cli("handle", str(self.write_export([row(1)]))), 0)
        fields = self.out.rstrip("\n").split("\t")
        self.assertEqual(fields[:3], ["MMC-NOTIFY", "1", "MoneyMoney Cospend"])
        self.assertTrue(fields[3].startswith("Setup needed: No config file"))
        self.assertEqual(self.out.count("\n"), 1)

    # breaks-if: the export notification needs the network to mention an update, or ignores the setting
    def test_export_mentions_cached_update_without_network(self):
        from moneymoney_cospend.updater import Updater
        key = self.tmp / "key.pem"
        key.write_text("not used: the cache is read without verifying again\n")
        os.environ["MONEYMONEY_COSPEND_UPDATE_KEY"] = str(key)
        u = Updater()
        u.state.mkdir(parents=True, exist_ok=True)
        u.check_file.write_text(json.dumps({"checked_at": 1, "latest": {
            "version": "9.0.0", "zip": "MoneyMoney-Cospend-9.0.0.zip", "url": "https://x/z.zip", "sha256": "a" * 64,
            "size": 10, "notes": []}}))
        self.write_config(self.fake.share_link)
        self.run_cli("handle", str(self.write_export([row(1)])))
        self.assertIn("Created 1, skipped 0. Update 9.0.0 available: open MoneyMoney Cospend to install it.", self.out)
        self.write_config(self.fake.share_link, extra="[updates]\ncheck_automatically = false")
        self.run_cli("handle", str(self.write_export([row(2)])))
        self.assertNotIn("Update 9.0.0", self.out)

    # breaks-if: a failed update result (disk full) is not reported, or is reported again on every start
    def test_run_event_reports_last_update_once(self):
        from moneymoney_cospend.updater import Updater
        self.extensions.mkdir()
        u = Updater()
        u.state.mkdir(parents=True, exist_ok=True)
        for text, expected in (("ok 0.2.0", "MMC-NOTIFY\t0\tMoneyMoney Cospend\tUpdated to version 0.2.0.\n"),
                               ("failed: disk full", "MMC-NOTIFY\t1\tMoneyMoney Cospend\tThe update did not work: disk full\n")):
            u.result_file.write_text(text)
            self.security.script_dialogs(["CANCEL"])
            self.run_cli("handle", "--event", "run")
            self.assertTrue(self.out.startswith(expected), self.out)
            self.assertFalse(u.result_file.exists())

    # breaks-if: an exception from _report_last_update escapes cmd_handle, so handle exits non-zero without setup
    def test_run_event_survives_a_failing_update_report(self):
        with mock.patch("moneymoney_cospend.cli._report_last_update", side_effect=RuntimeError("boom")):
            self.assertEqual(self.run_cli("handle", "--event", "run"), 0)
        self.assertIn("RuntimeError: boom", self.log_text())
        self.assertIn("notification: Unexpected error", self.log_text())

    # breaks-if: a file that cannot be read in the app path is not logged or not notified
    def test_unreadable_file_logged(self):
        self.write_config(self.fake.share_link)
        self.run_cli("handle", str(self.tmp / "gone.json"))
        self.assertIn("unreadable", self.log_text())
        self.assertIn("notification: Error: Cannot read", self.log_text())


class SetupClientTest(CliTestCase):
    def setup_client(self):
        import argparse
        from moneymoney_cospend import cli
        captured = {}

        def fake_wizard(window, updates=None, **common):
            captured["client"] = common["make_client"]("https://example.invalid", "abcd", "nopass")
            return mock.Mock(ok=True, message="done")

        with mock.patch.object(cli, "make_window", mock.Mock()), mock.patch.object(cli, "run_wizard", fake_wizard):
            cli._setup(argparse.Namespace(config=None))
        return captured["client"]

    # breaks-if: the setup's connection test ignores [import] timeout
    def test_connection_test_uses_configured_timeout(self):
        self.write_config(self.fake.share_link)  # writes [import] timeout = 2
        self.assertEqual(self.setup_client().timeout, 2.0)

    def test_connection_test_default_timeout_without_config(self):
        self.assertEqual(self.setup_client().timeout, 30.0)


class NotifyTest(unittest.TestCase):
    def test_line_format(self):
        from moneymoney_cospend.handoff import notification_line
        self.assertEqual(notification_line("Created 1, skipped 0."),
                         "MMC-NOTIFY\t0\tMoneyMoney Cospend\tCreated 1, skipped 0.")
        self.assertEqual(notification_line("x", error=True).split("\t")[1], "1")

    # breaks-if: quotes, backslashes, line breaks or tabs break the one-line, four-field format
    def test_special_characters_stay_in_one_line(self):
        from moneymoney_cospend.handoff import notification_line
        line = notification_line('Fehler: "Bäckerei" \\ C:\\x\nzweite\tZeile\r\nEnde 💶', title="T\nitle")
        self.assertNotIn("\n", line)
        self.assertNotIn("\r", line)
        parts = line.split("\t")
        self.assertEqual(parts, ["MMC-NOTIFY", "0", "T itle", 'Fehler: "Bäckerei" \\ C:\\x zweite Zeile Ende 💶'])

    # breaks-if: a long message is passed on uncut, or cut without a visible mark
    def test_long_message_is_cut(self):
        from moneymoney_cospend.handoff import MESSAGE_MAX, notification_line
        exact = notification_line("a" * MESSAGE_MAX).split("\t")[3]
        self.assertEqual(exact, "a" * MESSAGE_MAX)
        cut = notification_line("a" * (MESSAGE_MAX + 1)).split("\t")[3]
        self.assertEqual(len(cut), MESSAGE_MAX)
        self.assertTrue(cut.endswith("…"))

    # breaks-if: an empty message makes the app show an empty notification
    def test_empty_message_prints_nothing(self):
        import tempfile
        from pathlib import Path
        from moneymoney_cospend import handoff
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"MONEYMONEY_COSPEND_LOG": str(Path(d) / "l")}):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                handoff.notify("  ")
            self.assertEqual(out.getvalue(), "")

    # breaks-if: the `or TITLE` fallback or the TITLE_MAX cut in notification_line is removed
    def test_title_is_cut_and_defaults_when_blank(self):
        from moneymoney_cospend.handoff import TITLE, TITLE_MAX, notification_line
        self.assertEqual(notification_line("m", title=" \n ").split("\t")[2], TITLE)
        exact = notification_line("m", title="t" * TITLE_MAX).split("\t")[2]
        self.assertEqual(exact, "t" * TITLE_MAX)
        cut = notification_line("m", title="t" * (TITLE_MAX + 1)).split("\t")[2]
        self.assertEqual(len(cut), TITLE_MAX)
        self.assertTrue(cut.endswith("…"))

    # breaks-if: the `except OSError` in handoff.log is removed, or notify stops printing when the log is unwritable
    def test_log_failure_is_swallowed_and_notification_still_printed(self):
        import tempfile
        from pathlib import Path
        from moneymoney_cospend import handoff
        with tempfile.TemporaryDirectory() as d:
            blocker = Path(d) / "file"
            blocker.write_text("x")
            with mock.patch.dict(os.environ, {"MONEYMONEY_COSPEND_LOG": str(blocker / "sub" / "l")}):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    handoff.notify("hello")
        self.assertIn("MMC-NOTIFY\t0\t", out.getvalue())

    # breaks-if: a lone surrogate in a log line raises UnicodeEncodeError out of log()
    def test_log_swallows_encoding_errors(self):
        import tempfile
        from pathlib import Path
        from moneymoney_cospend import handoff
        with tempfile.TemporaryDirectory() as d:
            handoff.log(["bad \udcff byte"], Path(d) / "x.log")

    # breaks-if: a failing rotation (the .1 copy is a directory) stops the append, so the log freezes
    def test_log_keeps_appending_when_rotation_fails(self):
        import tempfile
        from pathlib import Path
        from moneymoney_cospend import handoff
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "x.log"
            path.write_text("x" * (handoff.LOG_MAX_BYTES + 1))
            (Path(d) / "x.log.1").mkdir()
            (Path(d) / "x.log.1" / "keep").write_text("k")  # os.replace onto a non-empty directory fails
            handoff.log(["still logged"], path)
            self.assertIn("still logged", path.read_text())

    # breaks-if: notify writes the message to the log with its line breaks, so one entry spans several log lines
    def test_notify_logs_one_line(self):
        import tempfile
        from pathlib import Path
        from moneymoney_cospend import handoff
        with tempfile.TemporaryDirectory() as d:
            log = Path(d) / "l"
            with mock.patch.dict(os.environ, {"MONEYMONEY_COSPEND_LOG": str(log)}), \
                    contextlib.redirect_stdout(io.StringIO()):
                handoff.notify("first\nsecond")
            self.assertEqual(len(log.read_text().splitlines()), 1)
            self.assertIn("notification: first second", log.read_text())

    # breaks-if: a closed stdout pipe (BrokenPipeError) escapes from notify
    def test_notify_survives_a_broken_stdout(self):
        import tempfile
        from pathlib import Path
        from moneymoney_cospend import handoff

        class Broken:
            def write(self, _):
                raise BrokenPipeError()

            def flush(self):
                pass

        with tempfile.TemporaryDirectory() as d, \
                mock.patch.dict(os.environ, {"MONEYMONEY_COSPEND_LOG": str(Path(d) / "l")}), \
                mock.patch.object(sys, "stdout", Broken()):
            handoff.notify("hello")

    def test_log_rotates_after_limit(self):
        import tempfile
        from pathlib import Path
        from moneymoney_cospend import handoff
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "x.log"
            path.write_text("x" * (handoff.LOG_MAX_BYTES + 1))
            handoff.log(["fresh"], path)
            self.assertTrue((Path(d) / "x.log.1").exists())
            self.assertIn("fresh", path.read_text())
            self.assertLess(path.stat().st_size, 100)


if __name__ == "__main__":
    unittest.main()
