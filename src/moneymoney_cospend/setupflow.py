"""The setup as separate dialogs: the fallback when the setup window (wizard.py) cannot run.

Order: install the export extension, ask for the share link (multi-line
text area; whitespace and line breaks are removed), ask for the
link password (hidden), test the connection, pick the payer from the member
list, then save (password to the Keychain, the rest to the config file).
Cancelling at any point changes no settings.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Callable, List, Optional

from .config import NO_PASSWORD, StoredSettings, normalize_share_link, parse_share_link, read_settings, save_settings
from .errors import AppError, ConfigError, CospendError
from .extension import MISSING, ExtensionError
from .keychain import Keychain, KeychainError, account_for, label_for

LINK_PROMPT = (
    "Paste the Cospend share link of your project.\n\n"
    "In Cospend: open the project, open its sharing settings, add a share link with access level "
    "\"Participant\" and copy it. It looks like "
    "https://nextcloud.example.com/index.php/apps/cospend/s/AbCdEf123456"
)
PAYER_PROMPT = "Who are you in this project? Every bill is paid by this member and split between all active members."
CANCELLED_MESSAGE = "Setup cancelled. Your settings are unchanged."


def password_prompt(has_stored: bool) -> str:
    if has_stored:
        return ("Password of the share link.\n\n"
                "A password for this link is already stored. Leave the field empty to keep it.")
    return "Password of the share link.\n\nLeave the field empty if the link has no password."


def choose_password(typed: str, stored: Optional[str]) -> str:
    """An empty answer keeps the stored password (or means none)."""
    return typed if typed else (stored or "")


def default_payer(names: List[str], current: str) -> Optional[str]:
    wanted = current.strip().casefold()
    for name in names:
        if wanted and name.strip().casefold() == wanted:
            return name
    return None


def stored_password(settings: StoredSettings, server: str, token: str, keychain: Keychain) -> Optional[str]:
    """The password already known for this link: Keychain item, else the deprecated INI value."""
    found = keychain.get(account_for(server, token))
    if found is not None:
        return found
    if settings.legacy_password:
        try:
            if parse_share_link(settings.share_link) == (server, token):
                return settings.legacy_password
        except ConfigError:
            pass
    return None


@dataclass
class SetupResult:
    ok: bool
    message: str


def run_setup(
    dialogs,
    keychain: Keychain,
    make_client: Callable,
    install_extension: Callable[[], str],
    config_path: Optional[Path] = None,
    reveal_files: Optional[Callable[[], None]] = None,
    log: Callable[[list], None] = lambda lines: None,
) -> SetupResult:
    """Run the dialogs. make_client(server, token, password) returns a CospendClient.

    reveal_files() shows the bundled extension and the Extensions folder in
    Finder, offered when the extension could not be installed automatically.
    """
    extension_note = ""
    try:
        log([f"extension: {install_extension()}"])
    except ExtensionError as exc:
        log([exc.log_line()])
        extension_note = str(exc)
        text = f"{exc}\n\nThe setup continues; you can fix this afterwards."
        if reveal_files is not None and exc.reason != MISSING:
            if dialogs.message(text, ["Show files", "Continue"]) == "Show files":
                reveal_files()
        else:
            dialogs.message(text, ["OK"])

    settings = read_settings(config_path)
    link_default = settings.share_link
    while True:
        typed_link = dialogs.ask_long_text(LINK_PROMPT, default=link_default)
        if typed_link is None:
            return SetupResult(False, CANCELLED_MESSAGE)
        link = normalize_share_link(typed_link)
        link_default = link
        try:
            server, token = parse_share_link(link)
        except ConfigError as exc:
            dialogs.message(str(exc), ["OK"])
            continue
        try:
            stored = stored_password(settings, server, token, keychain)
        except KeychainError as exc:
            return _fail(dialogs, str(exc))
        typed = dialogs.ask_text(password_prompt(stored is not None), hidden=True)
        if typed is None:
            return SetupResult(False, CANCELLED_MESSAGE)
        password = choose_password(typed, stored)
        try:
            project = make_client(server, token, password or NO_PASSWORD).get_project()
        except CospendError as exc:
            again = dialogs.message(f"The connection test failed.\n\n{exc}", ["Cancel", "Try again"], cancel="Cancel")
            if again != "Try again":
                return SetupResult(False, CANCELLED_MESSAGE)
            continue
        break

    names = sorted((m.name for m in project.members if m.activated), key=str.casefold)
    if not names:
        return _fail(dialogs, f'The Cospend project "{project.name}" has no active members. Add members in Cospend first.')
    payer = dialogs.choose(PAYER_PROMPT, names, default_payer(names, settings.payer))
    if payer is None:
        return SetupResult(False, CANCELLED_MESSAGE)

    try:
        account = account_for(server, token)
        if password and password != keychain.get(account):
            keychain.set(account, password, label_for(server))
        path = save_settings({
            "share_link": link,
            "payer": payer,
            "password_in_keychain": "true" if password else "false",
            "link_password": None,
        }, config_path)
    except AppError as exc:
        return _fail(dialogs, str(exc))

    message = (f'Setup complete. Bills go to the Cospend project "{project.name}", paid by {payer}.\n\n'
               "Now select transactions in MoneyMoney, right-click them and choose "
               "\"Umsätze an Cospend (JSON) senden\".")
    if extension_note:
        message += f"\n\nStill to do: {extension_note}"
    dialogs.message(message, ["OK"])
    return SetupResult(True, f"Setup saved to {path}.")


def _fail(dialogs, text: str) -> SetupResult:
    dialogs.message(f"Setup failed.\n\n{text}", ["OK"])
    return SetupResult(False, text)
