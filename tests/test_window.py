"""The window protocol: parsing, the WizardWindow process client, the CLI fallback, and wizard.js in --check mode."""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path

import support
from support import PASSWORD, TOKEN
from moneymoney_cospend import cli
from moneymoney_cospend import window as window_module
from moneymoney_cospend.config import read_settings
from moneymoney_cospend.keychain import Keychain, account_for
from moneymoney_cospend.window import (SCRIPT, WindowClosed, WindowDismissed, WindowError, WizardWindow, encode_command,
                                        parse_event)
from moneymoney_cospend.wizard import Screen

REAL_OSASCRIPT = Path("/usr/bin/osascript")


def call_with_timeout(test, window, fn, timeout=20):
    """Run a call that can block on the window, and fail the test (killing the window) instead of hanging."""
    result = {}

    def run():
        try:
            result["value"] = fn()
        except Exception as exc:  # noqa: BLE001 - handed to the test thread
            result["error"] = exc
    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(timeout)
    if thread.is_alive():
        window.proc.kill()
        test.fail(f"blocked for more than {timeout} seconds")
    if "error" in result:
        raise result["error"]
    return result["value"]
ASK = Screen(2, "Paste", input="area", value="v", buttons=[("next", "Next")])
BUSY = Screen(4, "t", cancel=False, busy="Working…")


class ParseEventTest(unittest.TestCase):
    def test_valid_events(self):
        self.assertEqual(parse_event('{"event":"ready"}\n'), {"event": "ready"})
        self.assertEqual(parse_event('{"event":"button","id":"next"}'), {"event": "button", "id": "next", "value": ""})
        self.assertEqual(parse_event('{"event":"button","id":"n","value":"a\\nb ü"}')["value"], "a\nb ü")
        self.assertEqual(parse_event('{"event":"closed"}'), {"event": "closed"})

    # breaks-if: malformed, truncated or unknown messages are accepted as events
    def test_rejects_malformed_truncated_and_unknown(self):
        for line in ("", "garbage", '{"event":"button","id":"ne', "[1,2]", '"ready"', '{"event":"explode"}',
                     '{"cmd":"show"}', '{"event":"button"}', '{"event":"button","id":3}',
                     '{"event":"button","id":"n","value":null}', '{"event":"error","message":7}'):
            with self.subTest(line=line):
                self.assertIsNone(parse_event(line))

    def test_encode_command_is_one_line(self):
        data = encode_command({"cmd": "show", "text": "a\nb", "value": 'q"\\ ü'})
        self.assertEqual(data.count(b"\n"), 1)
        self.assertTrue(data.endswith(b"\n"))
        self.assertEqual(json.loads(data)["value"], 'q"\\ ü')


class WizardWindowTest(support.TempEnv):
    """WizardWindow against the fake window (tests/fake_osascript.py)."""

    def setUp(self):
        super().setUp()
        self.logged = []

    def window(self, actions, **kw):
        self.security.script_window(actions)
        w = WizardWindow(log=self.logged.extend, **kw)
        self.addCleanup(w.close)
        return w

    def test_ask_and_busy_round_trip(self):
        w = self.window([{"click": "next", "value": "typed"}]).start()
        w.busy(BUSY)
        self.assertEqual(w.ask(ASK), ("next", "typed"))
        w.close()
        commands = self.security.window_commands()
        self.assertEqual(commands[0]["argv"], ["-l", "JavaScript", str(SCRIPT)])
        self.assertEqual([c.get("cmd") for c in commands[1:]], ["show", "show", "quit"])
        self.assertEqual(w.proc.returncode, 0)

    # breaks-if: a malformed line from the window ends the setup instead of being skipped
    def test_malformed_and_unknown_messages_are_skipped_and_logged(self):
        w = self.window([{"raw": "not json"}, {"raw": '{"event":"button","id":"ne'}, {"raw": '{"event":"wat"}'},
                         {"click": "next"}]).start()
        self.assertEqual(w.ask(ASK), ("next", ""))
        self.assertEqual(sum("ignored a malformed message" in line for line in self.logged), 3)

    # breaks-if: a button id the screen does not have is returned to the step logic
    def test_unknown_button_is_ignored(self):
        w = self.window([{"click": "launch"}]).start()
        w.show(ASK)
        w.send({"cmd": "show", **{k: v for k, v in ASK.command().items() if k != "cmd"}})
        with self.assertRaises(WindowClosed):  # the fake has no more actions and exits
            call_with_timeout(self, w, lambda: w.wait_button(ASK.button_ids()))
        self.assertTrue(any("ignored unknown button 'launch'" in line for line in self.logged))

    # breaks-if: a window that exits mid-step leaves Python waiting forever
    def test_window_exits_mid_step(self):
        w = self.window([{"die": 3}]).start()
        with self.assertRaisesRegex(WindowClosed, r"exit 3\): fake window crashed"):
            w.ask(ASK)

    # breaks-if: _closed() waits for the process without a limit, so a window that says "bye" but lingers hangs the setup
    def test_lingering_window_is_killed(self):
        old, window_module.CLOSE_WAIT = window_module.CLOSE_WAIT, 0.5
        self.addCleanup(setattr, window_module, "CLOSE_WAIT", old)
        w = self.window([{"linger": True}]).start()
        started = time.monotonic()
        with self.assertRaisesRegex(WindowClosed, r"exit -9\)"):
            w.ask(ASK)
        self.assertLess(time.monotonic() - started, 10)

    # breaks-if: the end-of-output marker is consumed once, so a second wait on a dead window blocks forever
    def test_closed_state_is_sticky(self):
        w = self.window([{"die": 3}]).start()
        with self.assertRaises(WindowClosed):
            w.ask(ASK)
        result = {}

        def wait():
            try:
                w.wait_button(ASK.button_ids())
            except WindowClosed as exc:
                result["error"] = exc
        thread = threading.Thread(target=wait, daemon=True)
        thread.start()
        thread.join(5)
        self.assertIsInstance(result.get("error"), WindowClosed)

    # breaks-if: the close button is ignored, or treated as a crash that falls back to dialogs
    def test_close_button_raises_dismissed_not_closed(self):
        w = self.window([{"close": True}]).start()
        with self.assertRaises(WindowDismissed) as cm:
            w.ask(ASK)
        self.assertNotIsInstance(cm.exception, WindowError)
        w.close()
        self.assertEqual(w.proc.returncode, 0)

    # breaks-if: an error event (the window could not draw the screen) is ignored
    def test_render_error_raises(self):
        w = self.window([{"error": "TypeError: undefined is not an object"}]).start()
        with self.assertRaisesRegex(WindowError, "reported: TypeError"):
            w.ask(ASK)

    # breaks-if: the stderr of a crashed window reaches the log unredacted
    def test_secrets_redacted_from_crash_output(self):
        w = self.window([{"start": "die"}])
        w.add_secret("execution error")
        with self.assertRaises(WindowClosed) as cm:
            w.start()
        self.assertIn("***: Error: window failed", str(cm.exception))

    # breaks-if: the fake window treats an unknown "start" value as a click and crashes with a KeyError
    def test_fake_rejects_unknown_start_action(self):
        w = self.window([{"start": "hnag"}])
        with self.assertRaisesRegex(WindowClosed, "unknown start action 'hnag'"):
            w.start()

    # breaks-if: the ready timeout is removed, so start() blocks forever on a window that never answers
    def test_no_ready_within_timeout(self):
        w = self.window([{"start": "hang"}], ready_timeout=0.5)
        started = time.monotonic()
        with self.assertRaisesRegex(WindowError, "did not answer within 0.5 seconds"):
            w.start()
        w.close()
        self.assertLess(time.monotonic() - started, 10)
        self.assertIsNotNone(w.proc.poll(), "close() must end a hanging window")

    # breaks-if: show() waits without a timeout for "shown", or does not turn silence into WindowError
    def test_no_shown_within_reply_timeout(self):
        w = self.window([{"mute": True}], reply_timeout=0.5).start()
        started = time.monotonic()
        with self.assertRaisesRegex(WindowError, "did not answer within 0.5 seconds"):
            w.show(ASK)
        self.assertLess(time.monotonic() - started, 5)

    # breaks-if: a failed write to the window's stdin escapes as BrokenPipeError instead of WindowClosed
    def test_send_to_an_exited_window_raises_closed(self):
        w = self.window([]).start()
        w.proc.kill()
        w.proc.wait()
        with self.assertRaises(WindowClosed):
            for _ in range(100):  # the pipe buffer can take a few writes before the broken pipe shows
                w.send({"cmd": "status", "text": "x" * 1000})

    # breaks-if: send reports a broken pipe as a crash although the user closed the window (its event is still unread),
    # or a crash without a "closed" event counts as the user's Cancel
    def test_send_tells_a_closed_window_from_a_crashed_one(self):
        for event, expected in (('{"event":"closed"}', WindowDismissed), ('{"event":"shown"}', WindowClosed),
                                ("noise", WindowClosed)):
            with self.subTest(event=event):
                script = self.tmp / "window.sh"
                script.write_text(f"#!/bin/sh\necho '{{\"event\":\"ready\"}}'\necho '{event}'\nexit 0\n")
                script.chmod(0o755)
                window = WizardWindow(osascript=str(script)).start()
                self.addCleanup(window.close)
                window.proc.wait(timeout=10)
                for call in range(2):  # the second call must answer too, not hang
                    with self.assertRaises((WindowDismissed, WindowClosed)) as caught:
                        window.send({"cmd": "quit"})
                    if call == 0:
                        self.assertIs(type(caught.exception), expected)

    # breaks-if: every ignored line restarts the timeout, so a window that keeps printing noise is waited on forever
    def test_noise_does_not_extend_the_timeout(self):
        w = WizardWindow(log=self.logged.extend)
        stop = threading.Event()

        def noise():
            while not stop.wait(0.05):
                w._events.put("not json\n")

        feeder = threading.Thread(target=noise, daemon=True)
        feeder.start()
        self.addCleanup(feeder.join, 2)
        self.addCleanup(stop.set)
        started = time.monotonic()
        with self.assertRaisesRegex(WindowError, "did not answer within 0.5 seconds"):
            w._wait_for({"shown"}, 0.5)
        self.assertLess(time.monotonic() - started, 2)

    # breaks-if: a missing osascript binary escapes start() as a raw OSError instead of WindowError
    def test_osascript_missing(self):
        with self.assertRaisesRegex(WindowError, "cannot start the setup window"):
            WizardWindow(osascript=str(self.tmp / "none")).start()

    def test_close_is_idempotent_and_safe_before_start(self):
        WizardWindow().close()
        w = self.window([]).start()
        w.close()
        w.close()


class CliWindowTest(support.TempEnv):
    """`setup` through the CLI: the fake window first, the fake dialogs as fallback."""

    def setUp(self):
        super().setUp()
        self.extensions.mkdir()
        self.fake = support.FakeCospend().__enter__()
        self.addCleanup(self.fake.__exit__)

    def setup_cli(self):
        with contextlib.redirect_stdout(io.StringIO()):
            return cli.main(["setup"])

    def log(self):
        return self.log_path.read_text() if self.log_path.exists() else ""

    def test_window_runs_all_steps(self):
        self.security.script_window([{"click": "next"}, {"click": "next", "value": self.fake.share_link},
                                     {"click": "next", "value": PASSWORD}, {"click": "save", "value": "Dan"},
                                     {"click": "done"}])
        self.assertEqual(self.setup_cli(), 0)
        self.assertEqual(read_settings(self.config_path).payer, "Dan")
        self.assertEqual(Keychain().get(account_for(self.fake.base, TOKEN)), PASSWORD)
        self.assertEqual(self.security.dialog_calls(), [], "no separate dialogs when the window works")
        commands = self.security.window_commands()
        self.assertEqual([c["step"] for c in commands[1:] if c.get("cmd") == "show"], [1, 1, 2, 3, 4, 4, 4, 5])
        # breaks-if: the password reaches the window's argv or any command sent to it, or the log
        everything = json.dumps(commands) + self.log()
        self.assertNotIn(PASSWORD, everything)

    # breaks-if: a window that cannot start leaves the user without any setup
    def test_window_cannot_start_falls_back_to_dialogs(self):
        self.security.script_window([{"start": "die"}])
        self.security.script_dialogs(["OK:" + self.fake.share_link, PASSWORD, "Dan", "OK"])
        self.assertEqual(self.setup_cli(), 0)
        self.assertEqual(read_settings(self.config_path).payer, "Dan")
        self.assertIn("setup window failed, using separate dialogs: the setup window closed (exit 1)", self.log())

    # breaks-if: a window crash in the middle of the steps ends the setup instead of falling back
    def test_window_crash_mid_setup_falls_back_and_saves_nothing_twice(self):
        self.security.script_window([{"click": "next"}, {"die": 9}])
        self.security.script_dialogs(["CANCEL"])
        self.assertEqual(self.setup_cli(), 2)
        self.assertIn("using separate dialogs: the setup window closed (exit 9)", self.log())
        self.assertFalse(self.config_path.exists())

    # breaks-if: the close button falls back to dialogs, writes settings or leaves the CLI waiting
    def test_close_button_cancels_without_fallback(self):
        self.security.script_window([{"click": "next"}, {"click": "next", "value": self.fake.share_link},
                                     {"close": True}])
        self.assertEqual(self.setup_cli(), 2)
        self.assertEqual(self.security.dialog_calls(), [])
        self.assertFalse(self.config_path.exists())
        self.assertEqual(self.security.items(), {})
        self.assertNotIn("separate dialogs", self.log())

    # breaks-if: closing the window during a busy screen (connection test) is missed and the CLI waits
    def test_close_during_busy_screen_cancels(self):
        self.security.script_window([{"click": "next"}, {"click": "next", "value": self.fake.share_link},
                                     {"click": "next", "value": PASSWORD}, {"close": "busy"}])
        started = time.monotonic()
        self.assertEqual(self.setup_cli(), 2)
        self.assertLess(time.monotonic() - started, 30)
        self.assertEqual(self.security.dialog_calls(), [])
        self.assertFalse(self.config_path.exists())

    def test_close_button_after_saving_reports_success(self):
        self.security.script_window([{"click": "next"}, {"click": "next", "value": self.fake.share_link},
                                     {"click": "next", "value": PASSWORD}, {"click": "save", "value": "Dan"},
                                     {"close": True}])
        self.assertEqual(self.setup_cli(), 0)
        self.assertEqual(read_settings(self.config_path).payer, "Dan")

    def test_window_crash_after_saving_reports_success(self):
        self.security.script_window([{"click": "next"}, {"click": "next", "value": self.fake.share_link},
                                     {"click": "next", "value": PASSWORD}, {"click": "save", "value": "Dan"},
                                     {"die": 1}])
        self.assertEqual(self.setup_cli(), 0)
        self.assertEqual(self.security.dialog_calls(), [])
        self.assertEqual(read_settings(self.config_path).payer, "Dan")


@unittest.skipUnless(REAL_OSASCRIPT.exists() and os.environ.get("MMC_SKIP_REAL_WINDOW") != "1",
                     "needs macOS osascript (set MMC_SKIP_REAL_WINDOW=1 to skip)")
class RealWindowCheckTest(unittest.TestCase):
    """wizard.js in the real osascript with --check: the Cocoa code runs, no window is shown."""

    def test_compiles(self):
        if not shutil.which("osacompile"):
            self.skipTest("no osacompile")
        with tempfile.TemporaryDirectory() as tmp:
            proc = subprocess.run(["osacompile", "-l", "JavaScript", "-o", str(Path(tmp) / "w.scpt"), str(SCRIPT)],
                                  capture_output=True, text=True, timeout=60)
            self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_drives_every_input_kind_headless(self):
        w = WizardWindow(osascript=str(REAL_OSASCRIPT), check=True, ready_timeout=30)
        self.addCleanup(w.close)
        w.start()
        tricky = 'https://x/"q"\\ ü\nline2'
        w.show(Screen(2, "Paste", input="area", value=tricky, buttons=[("next", "Next")]))
        w.send({"cmd": "click", "id": "next"})
        self.assertEqual(w.wait_button(["next", "cancel"]), ("next", tricky))
        w.show(Screen(3, "pw", input="secure", buttons=[("back", "Back"), ("next", "Next")], error="bad"))
        w.send({"cmd": "click", "id": "next", "value": "s3crét"})
        self.assertEqual(w.wait_button(["back", "next", "cancel"]), ("next", "s3crét"))
        w.show(Screen(4, "who", input="popup", items=["Alice", "Bob"], value="Bob", buttons=[("save", "Save")]))
        w.send({"cmd": "click", "id": "cancel"})
        self.assertEqual(w.wait_button(["save", "cancel"]), ("cancel", ""))
        w.busy(Screen(4, "who", cancel=False, busy="Saving…"))
        w.show(Screen(5, "done", buttons=[("done", "Done")], cancel=False))
        w.close()
        self.assertEqual(w.proc.returncode, 0)

    def real_window(self):
        w = WizardWindow(osascript=str(REAL_OSASCRIPT), check=True, ready_timeout=30, reply_timeout=30)
        self.addCleanup(w.close)
        return w.start()

    def ask_real(self, w, screen, command, timeout=20):
        """Show a screen, send a test command, and wait for the button without hanging the suite."""
        w.show(screen)
        w.send(command)
        return call_with_timeout(self, w, lambda: w.wait_button(screen.button_ids()), timeout)

    # breaks-if: the event loop does not dequeue mouse events (the $.NSEventMaskAny bug: buttons drawn
    # but no click ever arrives)
    def test_real_mouse_clicks_reach_the_buttons(self):
        w = self.real_window()
        pw = Screen(3, "pw", input="secure", buttons=[("back", "Back"), ("next", "Next")])
        self.assertEqual(self.ask_real(w, pw, {"cmd": "mouse", "id": "next", "value": "s3crét"}), ("next", "s3crét"))
        self.assertEqual(self.ask_real(w, pw, {"cmd": "mouse", "id": "back"}), ("back", ""))
        self.assertEqual(self.ask_real(w, ASK, {"cmd": "mouse", "id": "cancel"}), ("cancel", ""))

    # breaks-if: Return does not press the default button or Escape does not press Cancel
    def test_real_return_and_escape(self):
        w = self.real_window()
        screen = Screen(1, "ok", buttons=[("skip", "Skip"), ("next", "Next")])
        self.assertEqual(self.ask_real(w, screen, {"cmd": "key", "key": "return"}), ("next", ""))
        self.assertEqual(self.ask_real(w, screen, {"cmd": "key", "key": "escape"}), ("cancel", ""))

    # breaks-if: the window has no close button, or closing it leaves the process running
    def test_real_close_button_ends_the_window(self):
        w = self.real_window()
        with self.assertRaises(WindowDismissed):
            self.ask_real(w, ASK, {"cmd": "mouse", "id": "@close"})
        self.assertEqual(w.proc.wait(timeout=10), 0)

    def test_status_line_and_untitled_screen(self):
        w = self.real_window()
        w.busy(Screen(0, "Installing", title="Update", cancel=False, busy="Downloading the update…"))
        w.status("Downloading the update… 50%")  # an untitled screen and a status line both draw without an error

    # breaks-if: a status command without text is accepted silently
    def test_status_without_text_is_an_error(self):
        w = self.real_window()
        w.busy(Screen(0, "Installing", title="Update", cancel=False, busy="Downloading the update…"))
        with self.assertRaisesRegex(WindowError, "status needs a text") as cm:
            w.status(None)
        self.assertNotIsInstance(cm.exception, WindowClosed)

    # breaks-if: a test command for a missing button or an unknown key is silently ignored
    def test_real_test_commands_reject_unknown_targets(self):
        w = self.real_window()
        for command in ({"cmd": "mouse", "id": "launch"}, {"cmd": "key", "key": "space"}):
            with self.subTest(command=command), self.assertRaises(WindowError) as cm:
                self.ask_real(w, ASK, command)
            self.assertNotIsInstance(cm.exception, WindowClosed)  # a crashed window would also raise WindowError

    # breaks-if: a line that is not JSON ends the window or is dropped silently instead of answering with an error
    def test_real_unreadable_command_is_an_error_and_the_window_survives(self):
        w = self.real_window()
        w.proc.stdin.write(b"{not json\n")
        w.proc.stdin.flush()
        with self.assertRaisesRegex(WindowError, "unreadable command") as cm:
            call_with_timeout(self, w, lambda: w._wait_for({"shown"}, 20))
        self.assertNotIsInstance(cm.exception, WindowClosed)
        self.assertEqual(self.ask_real(w, ASK, {"cmd": "click", "id": "next"}), ("next", "v"))  # still usable

    # breaks-if: a test click on a screen that already answered is dropped silently and the test hangs
    def test_real_second_click_on_answered_screen_is_an_error(self):
        w = self.real_window()
        self.assertEqual(self.ask_real(w, ASK, {"cmd": "click", "id": "next"}), ("next", "v"))
        with self.assertRaisesRegex(WindowError, "screen is not waiting for an answer"):
            w.send({"cmd": "click", "id": "next"})
            w._wait_for({"button"}, 20)

    # breaks-if: Python keeps waiting for a button after the window process is gone
    def test_python_stops_waiting_when_the_window_process_exits(self):
        w = self.real_window()
        w.show(ASK)
        timer = threading.Timer(1.0, w.proc.kill)
        timer.daemon = True
        self.addCleanup(timer.cancel)
        timer.start()
        started = time.monotonic()
        with self.assertRaises(WindowClosed):
            call_with_timeout(self, w, lambda: w.wait_button(ASK.button_ids()))
        self.assertLess(time.monotonic() - started, 15)


if __name__ == "__main__":
    unittest.main()
