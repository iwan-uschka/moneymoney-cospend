"""Command line entry point: moneymoney-cospend <command>."""

from __future__ import annotations

import argparse
import getpass
import subprocess
import sys
import traceback
from pathlib import Path
from typing import List, Optional

from . import __version__
from .config import Config, load_config, read_settings, save_settings, write_template
from .cospend import CospendClient, mask
from .dialogs import OsaDialogs
from .errors import AppError, EXIT_OK, EXIT_USAGE
from .exportfile import read_export
from .extension import bundled_extension_path, default_extensions_dir, install_extension
from .handoff import describe_handoff, log, notify
from .keychain import Keychain, account_for, label_for, resolve_password
from .mapping import resolve_participants
from .push import push
from .setupflow import run_setup
from .window import WindowError, WizardWindow
from .wizard import run_wizard
from .state import SentState
from .updateflow import UpdateFlow
from .updater import Updater

APP_USAGE_HINT = (
    "Open this app from MoneyMoney: select transactions, right-click them and choose "
    "\"Umsätze an Cospend (JSON) senden\"."
)

# Factories, replaced in tests.
make_keychain = Keychain
make_dialogs = OsaDialogs
make_window = WizardWindow
make_updater = Updater


def _client(config: Config) -> CospendClient:
    return CospendClient(config.server, config.token, config.url_password, timeout=config.timeout)


def _load(args, warn=None) -> Config:
    """Config with the link password filled in from the Keychain."""
    return resolve_password(load_config(args.config, warn=warn), make_keychain())


def _err(message: str) -> None:
    print(f"moneymoney-cospend: {message}", file=sys.stderr)


def cmd_init(args) -> int:
    path, created = write_template(args.config)
    if created:
        print(f"Created {path} (readable only by you).")
    else:
        print(f"{path} already exists; left it unchanged and set its permissions to 600.")
    print("Fill in share_link and payer, or open the MoneyMoney Cospend app to run its setup.")
    return EXIT_OK


def cmd_members(args) -> int:
    config = _load(args)
    project = _client(config).get_project()
    print(f'Cospend project "{project.name}" members:')
    for m in sorted(project.members, key=lambda m: m.name.casefold()):
        print(f"  {m.name}{'' if m.activated else '  (inactive)'}")
    try:
        resolve_participants(project.members, config.payer)
        print(f"payer = {config.payer} matches a member.")
    except AppError as exc:
        print(f"Warning: {exc}")
    if project.categories:
        print("Categories (category_id = name):")
        for cid, name in sorted(project.categories.items()):
            print(f"  {cid} = {name}")
    if project.payment_modes:
        print("Payment modes (payment_mode_id = name):")
        for pid, name in sorted(project.payment_modes.items()):
            print(f"  {pid} = {name}")
    return EXIT_OK


def _read_password() -> str:
    """From a hidden prompt on a terminal, else all of stdin (one trailing newline removed)."""
    if sys.stdin.isatty():
        return getpass.getpass("Share link password (empty removes it): ")
    data = sys.stdin.read()
    if data.endswith("\r\n"):
        return data[:-2]
    return data[:-1] if data.endswith("\n") else data


def cmd_set_password(args) -> int:
    config = load_config(args.config)
    password = _read_password()
    keychain = make_keychain()
    account = account_for(config.server, config.token)
    if password:
        keychain.set(account, password, label_for(config.server))
        message = "Stored the share link password in the Keychain."
    else:
        keychain.delete(account)
        message = "Removed the share link password from the Keychain."
    try:
        save_settings({"password_in_keychain": "true" if password else "false", "link_password": None}, config.path)
    except AppError as exc:
        raise type(exc)(f"{exc} The Keychain was already updated; fix the config file and run set-password again.") from None
    print(message)
    return EXIT_OK


def cmd_setup(args) -> int:
    result = _setup(args)
    print(result.message)
    return EXIT_OK if result.ok else EXIT_USAGE


def reveal_files() -> None:
    """Show the bundled extension and MoneyMoney's Extensions folder in Finder for a manual copy."""
    for command in (["open", "-R", str(bundled_extension_path())], ["open", str(default_extensions_dir())]):
        try:
            subprocess.run(command, check=False, timeout=10, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError):
            pass


def _setup(args):
    """The setup window; the separate dialogs when the window cannot start or breaks before saving."""
    stored = read_settings(args.config)
    common = dict(
        keychain=make_keychain(),
        make_client=lambda server, token, password: CospendClient(server, token, password, timeout=stored.timeout),
        install_extension=install_extension,
        config_path=args.config,
        reveal_files=reveal_files,
        log=log,
    )
    flow = UpdateFlow(make_updater(log=log), auto=stored.update_check, log=log)
    window = make_window(log=log)
    try:
        window.start()
        return run_wizard(window, updates=flow, **common)
    except WindowError as exc:
        log([f"setup window failed, using separate dialogs: {exc}"])
    finally:
        window.close()
    return run_setup(make_dialogs(log=log), **common)


def _push_file(path: Path, config: Config, dry_run: bool):
    export = read_export(path)
    if not export.transactions and not export.invalid_rows:
        return None
    return push(export, config, _client(config), SentState(), dry_run=dry_run)


def cmd_push(args) -> int:
    path = Path(args.file).expanduser()
    export = read_export(path)  # report a broken file before a config problem
    if not export.transactions and not export.invalid_rows:
        print("Nothing to do: the export contains no transactions.")
        return EXIT_OK
    config = _load(args)
    report = push(export, config, _client(config), SentState(), dry_run=args.dry_run)
    for line in report.summary_lines():
        print(line)
    return report.exit_code


def cmd_handle(args) -> int:
    """Run by the helper app. Reports through dialogs, notifications and the log; always exits 0."""
    paths = [str(Path(p).expanduser()) for p in args.files]
    if not paths:
        log(describe_handoff(args.event, sys.argv[1:], paths, False))
        if args.event != "run":
            notify(APP_USAGE_HINT)
            return EXIT_OK
        try:
            _report_last_update()
            result = _setup(args)
            log([f"setup: {result.message}"])
        except AppError as exc:
            log([f"setup error: {exc}"])
            notify(f"Setup failed: {exc}", error=True)
        except Exception:
            log(traceback.format_exc().splitlines())
            notify("Unexpected error, see ~/Library/Logs/moneymoney-cospend.log", error=True)
        return EXIT_OK

    config = None
    config_error = None
    try:
        config = _load(args, warn=lambda msg: log([msg]))
    except AppError as exc:
        config_error = exc
    with_preview = args.log_handoff or bool(config and config.log_handoff)
    log(describe_handoff(args.event, sys.argv[1:], paths, with_preview))
    if config_error is not None:
        log([f"error: {config_error}"])
        notify(f"Setup needed: {config_error} Open MoneyMoney Cospend to run the setup.", error=True)
        return EXIT_OK

    secrets = config.secrets
    messages: List[str] = []
    failed = False
    for p in paths:
        try:
            report = _push_file(Path(p), config, dry_run=False)
        except AppError as exc:
            text = mask(str(exc), secrets)
            log([f"error: {text}"])
            messages.append(f"Error: {text}")
            failed = True
            continue
        except Exception:  # last resort: the app has no terminal to show a traceback
            log(mask(traceback.format_exc(), secrets).splitlines())
            messages.append("Unexpected error, see ~/Library/Logs/moneymoney-cospend.log")
            failed = True
            continue
        if report is None:
            log(["nothing to do: the export contains no transactions"])
            messages.append("Nothing to do: no transactions selected.")
            continue
        log(report.summary_lines())
        messages.append(report.notification())
        failed = failed or report.exit_code != EXIT_OK
    if config.update_check:
        release = make_updater(log=log).cached_update()  # the last check's result, no network
        if release is not None:
            messages.append(f"Update {release.version} available: open MoneyMoney Cospend to install it.")
    notify(" ".join(messages), error=failed)
    return EXIT_OK


def _report_last_update() -> None:
    """Show what the update helper reported after the last update, once."""
    result = make_updater(log=log).take_result()
    if result.startswith("ok "):
        notify(f"Updated to version {result[3:]}.")
    elif result:
        notify(f"The update did not work: {result.removeprefix('failed: ')}", error=True)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="moneymoney-cospend",
        description="Send MoneyMoney transactions to a Nextcloud Cospend project as bills.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--config", type=Path, default=None,
                        help="config file (default: ~/.config/moneymoney-cospend/config.ini)")
    sub = parser.add_subparsers(dest="command", metavar="command")
    sub.required = True

    p = sub.add_parser("push", help="create one Cospend bill per transaction in an export file")
    p.add_argument("file", help="JSON file written by the 'Cospend (JSON)' MoneyMoney export")
    p.add_argument("--dry-run", action="store_true", help="show the bills without creating them")
    p.set_defaults(func=cmd_push)

    p = sub.add_parser("setup", help="run the setup window (the same as opening the app)")
    p.set_defaults(func=cmd_setup)

    p = sub.add_parser("set-password",
                       help="store the share link password in the Keychain (hidden prompt or stdin; empty removes it)")
    p.set_defaults(func=cmd_set_password)

    p = sub.add_parser("init", help="create the config file template")
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("members", help="list project members, categories and payment modes")
    p.set_defaults(func=cmd_members)

    p = sub.add_parser("handle", help="used by the helper app: setup without files, else process the files")
    p.add_argument("--event", default="argv", help="how the app was started (open, run, argv)")
    p.add_argument("--log-handoff", action="store_true",
                   help="also log the first bytes of each received file")
    p.add_argument("files", nargs="*")
    p.set_defaults(func=cmd_handle)
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except AppError as exc:
        _err(str(exc))
        return exc.exit_code
    except KeyboardInterrupt:
        return EXIT_USAGE
