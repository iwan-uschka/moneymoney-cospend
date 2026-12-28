"""macOS dialogs through `osascript`. Kept thin: the setup logic lives in wizard.py (window) and setupflow.py (fallback).

Each dialog runs a script read from stdin (`osascript -`). Prompts and
default answers go in as arguments, answers come back on stdout. No value is
ever pasted into script source, so quotes and backslashes need no escaping. A
hidden answer (the password) only travels on stdout, never as an argument.

The share link uses a multi-line text area: an NSAlert with an NSTextView,
run as JavaScript for Automation (`osascript -l JavaScript`), because
AppleScript's `display dialog` only has a single-line field. If that script
fails to start, ask_long_text falls back to `display dialog`.
"""

from __future__ import annotations

import re
import subprocess
from typing import Callable, List, Optional

from .errors import AppError

TITLE = "MoneyMoney Cospend"
CANCELLED = re.compile(r"\(-128\)")  # AppleScript's "User canceled. (-128)"
AREA_OK = "OK:"  # the text area prints AREA_OK + text, or AREA_CANCEL alone
AREA_CANCEL = "CANCEL"
AREA_CHECK = "--check"  # 4th argument: build the alert, do not show it, print "CHECKED"

ASK_TEXT = """
on run argv
	activate
	set r to display dialog (item 1 of argv) default answer (item 2 of argv) with title (item 3 of argv) buttons {"Cancel", "OK"} default button "OK" cancel button "Cancel"%s
	return text returned of r
end run
"""

CHOOSE = """
on run argv
	activate
	set opts to items 4 thru -1 of argv
	if (item 2 of argv) is "" then
		set r to choose from list opts with prompt (item 1 of argv) with title (item 3 of argv)
	else
		set r to choose from list opts with prompt (item 1 of argv) with title (item 3 of argv) default items {item 2 of argv}
	end if
	if r is false then return ""
	return item 1 of r
end run
"""

MESSAGE = """
on run argv
	activate
	set btns to items 4 thru -1 of argv
	if (item 3 of argv) is "" then
		set r to display dialog (item 1 of argv) with title (item 2 of argv) buttons btns default button (count of btns)
	else
		set r to display dialog (item 1 of argv) with title (item 2 of argv) buttons btns default button (count of btns) cancel button (item 3 of argv)
	end if
	return button returned of r
end run
"""

_TEXT_AREA = """
ObjC.import('Cocoa');
function run(argv) {
  var prompt = argv[0], value = argv[1], title = argv[2], check = argv[3] === '@CHECK@';
  var app = $.NSApplication.sharedApplication;
  // Accessory: a window but no Dock icon and no menu bar for osascript.
  app.setActivationPolicy($.NSApplicationActivationPolicyAccessory);
  var alert = $.NSAlert.alloc.init;
  alert.messageText = title;
  alert.informativeText = prompt;
  alert.addButtonWithTitle('OK');
  alert.addButtonWithTitle('Cancel');
  var scroll = $.NSScrollView.alloc.initWithFrame($.NSMakeRect(0, 0, @WIDTH@, @HEIGHT@));
  scroll.hasVerticalScroller = true;
  scroll.borderType = $.NSBezelBorder;
  var size = scroll.contentSize;
  var text = $.NSTextView.alloc.initWithFrame($.NSMakeRect(0, 0, size.width, size.height));
  text.minSize = $.NSMakeSize(0, size.height);
  text.maxSize = $.NSMakeSize(1e7, 1e7);
  text.verticallyResizable = true;
  text.horizontallyResizable = false;  // long lines wrap instead of scrolling sideways
  text.autoresizingMask = $.NSViewWidthSizable;
  text.textContainer.containerSize = $.NSMakeSize(size.width, 1e7);
  text.textContainer.widthTracksTextView = true;
  text.richText = false;
  text.automaticQuoteSubstitutionEnabled = false;
  text.automaticDashSubstitutionEnabled = false;
  text.automaticTextReplacementEnabled = false;
  text.automaticLinkDetectionEnabled = false;
  text.font = $.NSFont.userFixedPitchFontOfSize(@FONT@);
  text.string = $(value);
  text.selectAll(null);
  scroll.documentView = text;
  alert.accessoryView = scroll;
  alert.layout;
  alert.window.initialFirstResponder = text;
  if (check) { return 'CHECKED'; }
  app.activateIgnoringOtherApps(true);
  alert.window.makeKeyAndOrderFront(null);
  var response = alert.runModal;  // NSAlertFirstButtonReturn (1000) is OK
  if (response != 1000) { return '@CANCEL@'; }
  return '@OK@' + ObjC.unwrap(text.string);
}
"""


def text_area_script(lines: int = 5, width: int = 440, font_size: int = 12) -> str:
    """The JXA source of the text area. Only these validated numbers go into the source."""
    for name, value, low, high in (("lines", lines, 1, 20), ("width", width, 200, 1200), ("font_size", font_size, 8, 32)):
        if not isinstance(value, int) or isinstance(value, bool) or not low <= value <= high:
            raise ValueError(f"{name} must be an integer from {low} to {high}")
    height = lines * (font_size + 5) + 8
    script = _TEXT_AREA
    for key, value in (("@WIDTH@", width), ("@HEIGHT@", height), ("@FONT@", font_size), ("@CHECK@", AREA_CHECK),
                       ("@CANCEL@", AREA_CANCEL), ("@OK@", AREA_OK)):
        script = script.replace(key, str(value))
    return script


def parse_area_output(stdout: str) -> tuple:
    """("ok", text), ("cancel", None) or ("bad", None) for output that matches neither."""
    out = stdout[:-1] if stdout.endswith("\n") else stdout  # osascript adds one newline
    if out == AREA_CANCEL:
        return "cancel", None
    if out.startswith(AREA_OK):
        return "ok", out[len(AREA_OK):]
    return "bad", None


class DialogError(AppError):
    pass


class OsaDialogs:
    def __init__(self, osascript: str = "osascript", title: str = TITLE, log: Callable[[list], None] = lambda lines: None):
        self.osascript = osascript
        self.title = title
        self.log = log

    def _call(self, command: List[str], script: str) -> subprocess.CompletedProcess:
        try:
            return subprocess.run(command, input=script, capture_output=True, text=True)
        except OSError as exc:
            raise DialogError(f"Cannot show a dialog: {exc.strerror or exc}") from None

    def _run(self, script: str, args: List[str], redact: str = "") -> Optional[str]:
        """Run one dialog script. ``redact`` is an argument (a default answer) that must not appear in an error."""
        proc = self._call([self.osascript, "-", *args], script)
        if proc.returncode != 0:
            if CANCELLED.search(proc.stderr):
                return None
            detail = proc.stderr.strip()
            if redact:
                detail = detail.replace(redact, "***")
            raise DialogError(f"Cannot show a dialog: {detail[:200]}")
        out = proc.stdout
        return out[:-1] if out.endswith("\n") else out

    def ask_text(self, prompt: str, default: str = "", hidden: bool = False) -> Optional[str]:
        """The typed text, or None when cancelled. A hidden field never gets a default."""
        script = ASK_TEXT % (" with hidden answer" if hidden else "")
        return self._run(script, [prompt, "" if hidden else default, self.title], redact="" if hidden else default)

    def ask_long_text(self, prompt: str, default: str = "") -> Optional[str]:
        """Multi-line text area; the text as typed (may contain line breaks), or None when cancelled.

        Falls back to the single-line ask_text when the text area cannot be
        shown, and logs why. The default value never reaches the log.
        """
        try:
            proc = self._call([self.osascript, "-l", "JavaScript", "-", prompt, default, self.title], text_area_script())
        except DialogError as exc:
            reason = str(exc)
        else:
            kind, text = parse_area_output(proc.stdout) if proc.returncode == 0 else ("bad", None)
            if kind == "ok":
                return text
            if kind == "cancel" or (proc.returncode != 0 and CANCELLED.search(proc.stderr)):
                return None
            detail = proc.stderr.strip() or f"unexpected output of {len(proc.stdout)} characters"
            if default:
                detail = detail.replace(default, "***")
            reason = f"exit {proc.returncode}: {detail[:200]}"
        self.log([f"text area failed, using a single-line field: {reason}"])
        return self.ask_text(prompt, default)

    def choose(self, prompt: str, items: List[str], default: Optional[str] = None) -> Optional[str]:
        answer = self._run(CHOOSE, [prompt, default or "", self.title, *items])
        return answer or None

    def message(self, text: str, buttons: List[str], cancel: Optional[str] = None) -> Optional[str]:
        """Show text; returns the clicked button, or None for the cancel button."""
        return self._run(MESSAGE, [text, self.title, cancel or "", *buttons])
