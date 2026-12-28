"""Store the share link password in the macOS Keychain through the `security` tool.

Writing: the password never appears in a process argument list. The command
goes to `security -i` (interactive mode) on stdin, and the stored value is
"mmc1:" plus the hex of the UTF-8 password, so it has no spaces or quotes
that the interactive mode would have to parse. Reading uses
`find-generic-password -w`, whose output then is plain ASCII.
"""

from __future__ import annotations

import dataclasses
import hashlib
import re
import shutil
import subprocess
from typing import Optional
from urllib.parse import urlsplit

from .config import Config
from .errors import AppError

SERVICE = "moneymoney-cospend"
VALUE_PREFIX = "mmc1:"
NOT_FOUND_EXIT = 44  # errSecItemNotFound as security's exit status
_SAFE_TOKEN = re.compile(r"[A-Za-z0-9._:/\[\]-]+")  # use fullmatch: `$` would accept a trailing newline


class KeychainError(AppError):
    pass


def account_for(server: str, token: str) -> str:
    """Keychain account for one share link: host plus a hash of server and token.

    Several projects get separate items; the token itself is not stored in
    the account name, which shows up in Keychain Access and in `ps`.
    """
    parts = urlsplit(server)
    host = parts.hostname or "server"
    if parts.port:
        host = f"{host}:{parts.port}"
    digest = hashlib.sha256(f"{server.rstrip('/')}\n{token}".encode("utf-8")).hexdigest()[:16]
    account = f"{host}/{digest}"
    return account if _SAFE_TOKEN.fullmatch(account) else digest


def encode_value(password: str) -> str:
    return VALUE_PREFIX + password.encode("utf-8").hex()


def decode_value(value: str) -> str:
    if not value.startswith(VALUE_PREFIX):
        return value  # an item someone added by hand holds the password itself
    try:
        return bytes.fromhex(value[len(VALUE_PREFIX):]).decode("utf-8")
    except ValueError:
        raise KeychainError(
            "The Keychain item for this share link is damaged. Run the setup again to store the password anew."
        ) from None


def _first_line(text: str) -> str:
    for line in text.splitlines():
        if line.strip():
            return line.strip()[:200]
    return ""


class Keychain:
    def __init__(self, security: Optional[str] = None):
        self._security = security

    def _binary(self) -> str:
        # The first `security` on PATH (tests put a fake there), else the system one.
        return self._security or shutil.which("security") or "/usr/bin/security"

    def _run(self, args, stdin: Optional[str] = None) -> subprocess.CompletedProcess:
        try:
            return subprocess.run([self._binary(), *args], input=stdin, capture_output=True, text=True, timeout=120)
        except FileNotFoundError:
            raise KeychainError("The macOS 'security' tool was not found, so the Keychain cannot be used.") from None
        except subprocess.TimeoutExpired:
            raise KeychainError("The Keychain did not answer within 2 minutes. Unlock it and try again.") from None
        except OSError as exc:
            raise KeychainError(f"Cannot run the macOS 'security' tool: {exc.strerror or exc}") from None

    def _access_error(self, proc: subprocess.CompletedProcess, action: str) -> KeychainError:
        detail = _first_line(proc.stderr) or f"exit status {proc.returncode}"
        return KeychainError(
            f"The Keychain refused to {action} the share link password ({detail}). "
            "Unlock the login keychain, choose Allow if macOS asks, and try again."
        )

    def get(self, account: str) -> Optional[str]:
        """The stored password, or None when there is no item."""
        proc = self._run(["find-generic-password", "-s", SERVICE, "-a", account, "-w"])
        if proc.returncode == NOT_FOUND_EXIT or (proc.returncode and "could not be found" in proc.stderr):
            return None
        if proc.returncode != 0:
            raise self._access_error(proc, "read")
        value = proc.stdout[:-1] if proc.stdout.endswith("\n") else proc.stdout
        return decode_value(value)

    def set(self, account: str, password: str, label: str = SERVICE) -> None:
        if not _SAFE_TOKEN.fullmatch(account) or not _SAFE_TOKEN.fullmatch(label):
            raise KeychainError("Internal error: unsafe Keychain account or label.")
        command = f"add-generic-password -U -s {SERVICE} -a {account} -l {label} -w {encode_value(password)}\n"
        proc = self._run(["-i"], stdin=command)
        # Interactive mode may exit 0 even when the command failed, so read the item back.
        try:
            stored = self.get(account)
        except KeychainError:
            stored = None
        if stored != password:
            detail = _first_line(proc.stderr.replace(encode_value(password), "***"))
            raise KeychainError(
                "Could not store the share link password in the Keychain"
                + (f" ({detail})" if detail else "")
                + ". Unlock the login keychain, choose Allow if macOS asks, and try again."
            )

    def delete(self, account: str) -> None:
        proc = self._run(["delete-generic-password", "-s", SERVICE, "-a", account])
        if proc.returncode in (0, NOT_FOUND_EXIT) or "could not be found" in proc.stderr:
            return
        raise self._access_error(proc, "delete")


def label_for(server: str) -> str:
    host = urlsplit(server).hostname or "server"
    label = f"{SERVICE}:{host}"
    return label if _SAFE_TOKEN.fullmatch(label) else SERVICE


def resolve_password(config: Config, keychain: Keychain) -> Config:
    """Fill in config.password: Keychain first, then the deprecated INI value, else none."""
    if config.password_in_keychain:
        stored = keychain.get(account_for(config.server, config.token))
        if stored is not None:
            return dataclasses.replace(config, password=stored)
        if config.legacy_password:
            return config
        raise KeychainError(
            "The config says the share link has a password, but the Keychain has none for this link. "
            "Open the MoneyMoney Cospend app to run the setup again, or run 'moneymoney-cospend set-password'."
        )
    return config
