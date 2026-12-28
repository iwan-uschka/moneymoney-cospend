"""The setup steps shown one after another in a single window.

1 MoneyMoney extension, 2 Cospend link, 3 password, 4 connection test and
your name, 5 done. Steps that do work show a spinner and a status line first.
Writes happen only when step 4 is confirmed: the Keychain item first, then the
config file. Cancel before that changes nothing.

`ui` is a WizardWindow (window.py) or, in tests, a fake with the same
ask(screen) -> (button id, value) and busy(screen) methods.

`updates` (updateflow.UpdateFlow, optional) adds the "Check for updates"
button to step 1 and offers an available update when the user leaves step 1.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, List, Optional, Sequence, Tuple

from .config import NO_PASSWORD, normalize_share_link, parse_share_link, read_settings, save_settings
from .errors import AppError, ConfigError, CospendError
from .extension import NOT_PERMITTED, ExtensionError
from .keychain import Keychain, KeychainError, account_for, label_for
from .setupflow import CANCELLED_MESSAGE, SetupResult, choose_password, default_payer, password_prompt, stored_password
from .window import WindowClosed, WindowDismissed

TOTAL = 5
TITLES = {1: "MoneyMoney extension", 2: "Cospend link", 3: "Password", 4: "Your name", 5: "Done"}
CANCEL = "cancel"
INSTALLING = "installing"  # an update was handed to the helper; the app must quit now

EXTENSION_TEXT = "MoneyMoney Cospend adds an export to MoneyMoney, so you can send transactions from there."
EXTENSION_DONE = {
    "installed": "The MoneyMoney extension is installed. Restart MoneyMoney after the setup so it shows the new entry.",
    "updated": "The MoneyMoney extension is updated. Restart MoneyMoney after the setup so it uses the new version.",
    "current": "The MoneyMoney extension is installed and up to date.",
}
LINK_TEXT = (
    "Paste the Cospend share link of your project.\n\n"
    "In Cospend: open the project, open its sharing settings, add a share link with access level "
    "\"Participant\" and copy it. It looks like "
    "https://nextcloud.example.com/index.php/apps/cospend/s/AbCdEf123456"
)
MEMBER_TEXT = ('Connected to the Cospend project "{project}".\n\n'
               "Who are you in this project? Every bill is paid by this member and split between all active members.")
HOW_TO = ("To send transactions: select them in MoneyMoney, right-click them and choose "
          "\"Umsätze an Cospend (JSON) senden\".")


@dataclass
class Screen:
    step: int
    text: str
    input: str = "none"  # none, area, secure, popup
    value: str = ""
    items: Sequence[str] = ()
    buttons: Sequence[Tuple[str, str]] = ()  # (id, label); the last one is the default button
    cancel: bool = True
    error: str = ""
    busy: str = ""
    title: str = ""  # step 0 screens (updates) have no step number and need a title

    def button_ids(self) -> List[str]:
        return [b[0] for b in self.buttons] + ([CANCEL] if self.cancel else [])

    def command(self) -> dict:
        return {
            "cmd": "show", "step": self.step, "total": TOTAL, "title": self.title or TITLES.get(self.step, ""), "text": self.text,
            "input": self.input, "value": self.value, "items": list(self.items),
            "buttons": [{"id": i, "label": label} for i, label in self.buttons],
            "cancel": self.cancel, "error": self.error, "busy": self.busy,
        }


def busy_screen(step: int, text: str, status: str) -> Screen:
    return Screen(step, text, cancel=False, busy=status)


@dataclass
class _State:
    link: str = ""
    server: str = ""
    token: str = ""
    stored: Optional[str] = None
    password: str = ""
    project: object = None
    names: List[str] = field(default_factory=list)
    payer: str = ""
    extension_note: str = ""
    saved_to: Optional[Path] = None


def run_wizard(
    ui,
    keychain: Keychain,
    make_client: Callable,
    install_extension: Callable[[], str],
    config_path: Optional[Path] = None,
    reveal_files: Optional[Callable[[], None]] = None,
    log: Callable[[list], None] = lambda lines: None,
    updates=None,
) -> SetupResult:
    """Run the steps. Raises WindowClosed if the window dies before anything is saved.

    Closing the window with its close button counts as Cancel, at any step.
    """
    settings = read_settings(config_path)
    s = _State(link=settings.share_link)
    secret = getattr(ui, "add_secret", lambda value: None)
    step, error = 1, ""
    try:
        while True:
            if step == 1:
                step = _extension_step(ui, s, install_extension, reveal_files, log, updates)
                if step == 2 and updates is not None:
                    step = {CANCEL: 0, INSTALLING: -1}.get(updates.offer(ui), 2)
                if step == 0:
                    return SetupResult(False, CANCELLED_MESSAGE)
                if step == -1:
                    return SetupResult(True, f"Updating to version {updates.installing}.")
            elif step == 2:
                choice, value = ui.ask(Screen(2, LINK_TEXT, input="area", value=s.link, buttons=[("next", "Next")], error=error))
                if choice == CANCEL:
                    return SetupResult(False, CANCELLED_MESSAGE)
                s.link = normalize_share_link(value)
                try:
                    server, token = parse_share_link(s.link)
                    if (server, token) != (s.server, s.token):
                        s.payer = ""  # a payer picked for another project is not preselected here
                    s.server, s.token = server, token
                    secret(s.token)
                    s.stored = stored_password(settings, s.server, s.token, keychain)
                except (ConfigError, KeychainError) as exc:
                    error = str(exc)
                    continue
                if s.stored:
                    secret(s.stored)
                step, error = 3, ""
            elif step == 3:
                choice, value = ui.ask(Screen(3, password_prompt(s.stored is not None), input="secure",
                                              buttons=[("back", "Back"), ("next", "Next")]))
                if choice == CANCEL:
                    return SetupResult(False, CANCELLED_MESSAGE)
                if choice == "back":
                    step = 2
                    continue
                secret(value)
                s.password = choose_password(value, s.stored)
                s.project = None
                step = 4
            elif step == 4:
                if s.project is None:
                    choice = _connect(ui, s, make_client)
                    if choice == CANCEL:
                        return SetupResult(False, CANCELLED_MESSAGE)
                    if choice == "back":
                        step = 3
                    continue  # connected, or "retry"
                text = MEMBER_TEXT.format(project=s.project.name)
                choice, value = ui.ask(Screen(4, text, input="popup", items=s.names,
                                              value=s.payer or default_payer(s.names, settings.payer) or s.names[0],
                                              buttons=[("back", "Back"), ("save", "Save")], error=error))
                if choice == CANCEL:
                    return SetupResult(False, CANCELLED_MESSAGE)
                if choice == "back":
                    step, error = 3, ""
                    continue
                if value not in s.names:
                    error = "Pick your name from the list."
                    continue
                s.payer = value
                ui.busy(busy_screen(4, text, "Saving the settings…"))
                try:
                    _save(s, keychain, config_path)
                except AppError as exc:
                    error = f"Saving failed: {exc}"
                    continue
                log([f"setup: saved to {s.saved_to}"])
                step, error = 5, ""
            else:
                ui.ask(Screen(5, _done_text(s), buttons=[("done", "Done")], cancel=False))
                return SetupResult(True, f"Setup saved to {s.saved_to}.")
    except WindowDismissed:
        if s.saved_to is not None:
            return SetupResult(True, f"Setup saved to {s.saved_to}.")
        return SetupResult(False, CANCELLED_MESSAGE)
    except WindowClosed:
        if s.saved_to is not None:
            return SetupResult(True, f"Setup saved to {s.saved_to}.")
        raise


def _extension_step(ui, s: _State, install_extension, reveal_files, log, updates=None) -> int:
    """Returns the next step (2), 0 when the user cancelled, -1 when an update is installing."""
    while True:
        ui.busy(busy_screen(1, EXTENSION_TEXT, "Installing the MoneyMoney extension…"))
        try:
            status = install_extension()
        except ExtensionError as exc:
            log([exc.log_line()])
            buttons = [("skip", "Skip"), ("retry", "Try again")]
            if exc.reason == NOT_PERMITTED and reveal_files is not None:
                buttons.insert(0, ("show", "Show files"))
            while True:
                choice, _ = ui.ask(Screen(1, EXTENSION_TEXT, error=str(exc), buttons=buttons))
                if choice != "show":
                    break
                reveal_files()
            if choice == CANCEL:
                return 0
            if choice == "retry":
                continue
            s.extension_note = str(exc)
            return 2
        log([f"extension: {status}"])
        buttons = ([("updates", "Check for updates")] if updates is not None else []) + [("next", "Next")]
        while True:
            choice, _ = ui.ask(Screen(1, EXTENSION_DONE.get(status, EXTENSION_DONE["current"]), buttons=buttons))
            if choice != "updates":
                return 0 if choice == CANCEL else 2
            outcome = updates.check_now(ui)
            if outcome != "continue":
                return -1 if outcome == INSTALLING else 0


def _connect(ui, s: _State, make_client) -> str:
    """Test the connection; returns "ok", "back", "retry" or CANCEL."""
    ui.busy(busy_screen(4, f"Cospend server: {s.server}", "Testing the connection…"))
    try:
        project = make_client(s.server, s.token, s.password or NO_PASSWORD).get_project()
    except CospendError as exc:
        problem = f"The connection test failed.\n\n{exc}"
    else:
        names = sorted((m.name for m in project.members if m.activated), key=str.casefold)
        if names:
            s.project, s.names = project, names
            return "ok"
        problem = f'The Cospend project "{project.name}" has no active members. Add members in Cospend, then try again.'
    choice, _ = ui.ask(Screen(4, f"Cospend server: {s.server}", error=problem, buttons=[("back", "Back"), ("retry", "Try again")]))
    return choice


def _save(s: _State, keychain: Keychain, config_path: Optional[Path]) -> None:
    account = account_for(s.server, s.token)
    if s.password and s.password != keychain.get(account):
        keychain.set(account, s.password, label_for(s.server))
    s.saved_to = save_settings({
        "share_link": s.link,
        "payer": s.payer,
        "password_in_keychain": "true" if s.password else "false",
        "link_password": None,
    }, config_path)


def _done_text(s: _State) -> str:
    text = (f'Setup complete. Bills go to the Cospend project "{s.project.name}", paid by {s.payer}.\n\n{HOW_TO}')
    if s.extension_note:
        text += f"\n\nStill to do: {s.extension_note}"
    return text

