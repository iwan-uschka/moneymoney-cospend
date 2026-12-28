"""Load, create and update the INI settings file (no secrets: the link password lives in the Keychain)."""

from __future__ import annotations

import configparser
import os
import re
import stat
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Optional
from urllib.parse import urlsplit

from .errors import ConfigError

CONFIG_ENV = "MONEYMONEY_COSPEND_CONFIG"
DEFAULT_TIMEOUT = 30.0
NO_PASSWORD = "nopass"  # Cospend's own placeholder for a share link without password

_TOKEN_RE = re.compile(r"^[A-Za-z0-9]{4,64}$")
_SHARE_PATH_RE = re.compile(r"^(?P<prefix>.*?)(?:/index\.php)?/apps/cospend/s/(?P<token>[^/]+)/?$")

TEMPLATE = """\
# moneymoney-cospend settings. The setup window of the MoneyMoney Cospend app
# writes this file; you can also edit it by hand. Lines starting with # are
# comments. The share link password is not stored here but in the macOS
# Keychain.

[cospend]
# The Cospend share link of your project, with access level "Participant"
# or higher. It looks like
# https://nextcloud.example.com/index.php/apps/cospend/s/AbCdEf123456
share_link =

# Your member name in the Cospend project. Every bill is paid by this member
# and split between all active members.
payer =

# true when the share link has a password stored in the Keychain. Set by the
# setup window and by "moneymoney-cospend set-password".
password_in_keychain = false

[import]
# Optional Cospend category id and payment mode id for every new bill.
# "moneymoney-cospend members" lists the ids. Leave empty for none.
category_id =
payment_mode_id =

# true: skip incoming money (positive amounts). false (default): send
# incoming money too, as a bill with a negative amount.
expenses_only = false

# true: also send pending (not yet booked) transactions. Default false.
include_pending = false

# Seconds to wait for the server before giving up.
timeout = 30

[updates]
# true (default): when you open the app, it checks once a day whether a new
# version exists and offers it in the setup window. It never installs without
# your click. false: no automatic checks; "Check for updates" still works.
check_automatically = true

[debug]
# true: the helper app also writes the first bytes of each received file to
# ~/Library/Logs/moneymoney-cospend.log. That log then contains bank data.
log_handoff = false
"""


@dataclass(frozen=True)
class Config:
    path: Path
    server: str
    token: str
    payer: str
    password_in_keychain: bool = False
    legacy_password: str = ""  # deprecated plain-text link_password from the INI file
    password: str = ""  # the resolved link password, see keychain.resolve_password
    category_id: Optional[int] = None
    payment_mode_id: Optional[int] = None
    expenses_only: bool = False
    include_pending: bool = False
    timeout: float = DEFAULT_TIMEOUT
    log_handoff: bool = False
    update_check: bool = True

    @property
    def secrets(self) -> list:
        """Values that must never appear in output."""
        return [s for s in (self.token, self.legacy_password, self.password) if s]

    @property
    def url_password(self) -> str:
        return self.password or NO_PASSWORD


def default_config_path() -> Path:
    override = os.environ.get(CONFIG_ENV)
    if override:
        return Path(override).expanduser()
    return Path.home() / ".config" / "moneymoney-cospend" / "config.ini"


_INVISIBLE = dict.fromkeys(map(ord, "​‌‍⁠﻿"))


def normalize_share_link(text: str) -> str:
    """A pasted share link without any whitespace or invisible characters.

    A URL never contains a raw space or line break, so a link that a text area
    wrapped over several lines, or pasted with tabs or a trailing newline,
    becomes one line again. Validation stays in parse_share_link.
    """
    return "".join(text.translate(_INVISIBLE).split())


def parse_share_link(link: str) -> tuple:
    """Split a Cospend share link into (server base URL, token)."""
    link = link.strip()
    if not link:
        raise ConfigError("share_link is empty. Paste the Cospend share link of your project.")
    parts = urlsplit(link)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ConfigError(
            "share_link must start with https:// and look like "
            "https://nextcloud.example.com/index.php/apps/cospend/s/AbCdEf123456"
        )
    if parts.username or parts.password:
        raise ConfigError("share_link must not contain a user name or password.")
    try:
        parts.port
    except ValueError:
        raise ConfigError("share_link has an invalid port.") from None
    match = _SHARE_PATH_RE.match(parts.path)
    if not match:
        raise ConfigError(
            "share_link is not a Cospend share link. It must contain /apps/cospend/s/<token>, "
            "for example https://nextcloud.example.com/index.php/apps/cospend/s/AbCdEf123456"
        )
    token = match.group("token")
    if not _TOKEN_RE.match(token):
        raise ConfigError("share_link token must be 4 to 64 letters or digits.")
    server = f"{parts.scheme}://{parts.netloc}{match.group('prefix')}"
    return server, token


def _optional_int(section: configparser.SectionProxy, key: str) -> Optional[int]:
    raw = section.get(key, fallback="").strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        raise ConfigError(f"{key} must be a whole number, got {raw!r}.") from None


def _bool(section: configparser.SectionProxy, key: str, default: bool) -> bool:
    raw = section.get(key, fallback="").strip()
    if not raw:
        return default
    try:
        return section.getboolean(key)
    except ValueError:
        raise ConfigError(f"{key} must be true or false, got {raw!r}.") from None


def _read_parser(path: Path) -> configparser.ConfigParser:
    parser = configparser.ConfigParser(interpolation=None)
    try:
        with path.open(encoding="utf-8") as fh:
            parser.read_file(fh)
    except configparser.Error as exc:
        # The parser's message quotes file lines, which can hold the token or password.
        raise ConfigError(f"Cannot read config file {path}: not valid INI (line {getattr(exc, 'lineno', '?')}).") from None
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"Cannot read config file {path}: {exc}") from None
    return parser


def load_config(path: Optional[Path] = None, warn=None) -> Config:
    path = path or default_config_path()
    warn = warn or (lambda msg: print(msg, file=sys.stderr))
    if not path.exists():
        raise ConfigError(
            f"No config file at {path}. Open the MoneyMoney Cospend app to run the setup, "
            "or run 'moneymoney-cospend init' and fill it in."
        )
    parser = _read_parser(path)
    if not parser.has_section("cospend"):
        raise ConfigError(f"Config file {path} has no [cospend] section. Compare it with 'moneymoney-cospend init'.")
    cospend = parser["cospend"]
    server, token = parse_share_link(cospend.get("share_link", fallback=""))
    payer = cospend.get("payer", fallback="").strip()
    if not payer:
        raise ConfigError("payer is empty. Set it to your member name; 'moneymoney-cospend members' lists them.")
    legacy_password = cospend.get("link_password", fallback="").strip()
    if legacy_password:
        warn("Warning: link_password in the config file is deprecated and stored in plain text. "
             "Open the MoneyMoney Cospend app and run the setup, or run 'moneymoney-cospend set-password', "
             "to move it to the Keychain.")

    if not parser.has_section("import"):
        parser.add_section("import")
    imp = parser["import"]
    raw_timeout = imp.get("timeout", fallback="").strip()
    timeout = DEFAULT_TIMEOUT
    if raw_timeout:
        try:
            timeout = float(raw_timeout)
        except ValueError:
            raise ConfigError(f"timeout must be a number of seconds, got {raw_timeout!r}.") from None
        if not 0 < timeout <= 600:
            raise ConfigError("timeout must be between 0 and 600 seconds.")

    debug = parser["debug"] if parser.has_section("debug") else None
    log_handoff = _bool(debug, "log_handoff", False) if debug is not None else False
    updates = parser["updates"] if parser.has_section("updates") else None
    update_check = _bool(updates, "check_automatically", True) if updates is not None else True

    if server.startswith("http://"):
        warn("Warning: share_link uses http://, so bank data travels unencrypted. Use https:// if your server supports it.")
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
    except OSError:
        mode = 0
    if mode & 0o077:
        warn(f"Warning: {path} is readable by other users. Run: chmod 600 '{path}'")

    return Config(
        path=path,
        server=server,
        token=token,
        payer=payer,
        password_in_keychain=_bool(cospend, "password_in_keychain", False),
        legacy_password=legacy_password,
        password=legacy_password,
        category_id=_optional_int(imp, "category_id"),
        payment_mode_id=_optional_int(imp, "payment_mode_id"),
        expenses_only=_bool(imp, "expenses_only", False),
        include_pending=_bool(imp, "include_pending", False),
        timeout=timeout,
        log_handoff=log_handoff,
        update_check=update_check,
    )


@dataclass(frozen=True)
class StoredSettings:
    """Raw [cospend] values for prefilling the setup, plus the update and timeout settings. Never fails."""

    share_link: str = ""
    payer: str = ""
    legacy_password: str = ""
    update_check: bool = True
    timeout: float = DEFAULT_TIMEOUT  # [import] timeout; the default when missing or invalid


def _stored_timeout(parser: configparser.ConfigParser) -> float:
    raw = parser.get("import", "timeout", fallback="").strip()
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_TIMEOUT
    return value if 0 < value <= 600 else DEFAULT_TIMEOUT


def read_settings(path: Optional[Path] = None) -> StoredSettings:
    path = path or default_config_path()
    try:
        parser = _read_parser(path)
    except ConfigError:
        return StoredSettings()
    try:
        update_check = _bool(parser["updates"], "check_automatically", True) if parser.has_section("updates") else True
    except ConfigError:
        update_check = True
    timeout = _stored_timeout(parser)
    if not parser.has_section("cospend"):
        return StoredSettings(update_check=update_check, timeout=timeout)
    section = parser["cospend"]
    return StoredSettings(
        share_link=section.get("share_link", fallback="").strip(),
        payer=section.get("payer", fallback="").strip(),
        legacy_password=section.get("link_password", fallback="").strip(),
        update_check=update_check,
        timeout=timeout,
    )


_KEY_RE = re.compile(r"^(?P<key>[^#;\s=:\[][^=:]*?)\s*[=:]")  # keys start in column 0


def update_ini(text: str, section: str, values: Dict[str, Optional[str]]) -> str:
    """Set (or, for None, remove) keys in one section, keeping comments and order.

    Keys missing from the section are added right below its header; a missing
    section is appended. Indented lines after a key continue its value, as in
    configparser: they are kept with an untouched key and dropped with a
    rewritten or removed one.
    """
    lines = text.splitlines()
    pending = dict(values)
    out = []
    in_section = False
    found_section = False
    in_value = False  # the previous line was a key or one of its continuation lines
    dropping = False  # ... of a key that was rewritten or removed
    for line in lines:
        stripped = line.strip()
        if in_value and stripped and line[:1].isspace():
            if not dropping:
                out.append(line)
            continue
        in_value = dropping = False
        if stripped.startswith("[") and stripped.endswith("]"):
            in_section = stripped[1:-1].strip() == section
            out.append(line)
            if in_section:
                found_section = True
                header_index = len(out)
            continue
        match = _KEY_RE.match(line)
        in_value = match is not None
        if in_section and match and match.group("key").lower() in {k.lower() for k in values}:
            key = next(k for k in values if k.lower() == match.group("key").lower())
            if key in pending:
                value = pending.pop(key)
                if value is not None:
                    out.append(f"{key} = {value}")
            dropping = True
            continue  # a removed key, or a duplicate of one already written
        out.append(line)
    additions = [f"{k} = {v}" for k, v in pending.items() if v is not None]
    if found_section:
        out[header_index:header_index] = additions
    elif additions:
        if out and out[-1].strip():
            out.append("")
        out.append(f"[{section}]")
        out.extend(additions)
    return "\n".join(out) + "\n"


def _clean_value(value: str) -> str:
    """INI values are single lines; fold line breaks into spaces."""
    return " ".join(value.splitlines()).strip()


def save_settings(values: Dict[str, Optional[str]], path: Optional[Path] = None) -> Path:
    """Write [cospend] values into the config file (template if new), atomically, mode 0600."""
    path = path or default_config_path()
    try:
        text = path.read_text(encoding="utf-8") if path.exists() else TEMPLATE
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"Cannot read config file {path}: {exc}") from None
    cleaned = {k: (None if v is None else _clean_value(v)) for k, v in values.items()}
    text = update_ini(text, "cospend", cleaned)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".config-", suffix=".tmp", dir=str(path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(text)
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    except OSError as exc:
        raise ConfigError(f"Cannot write config file {path}: {exc.strerror or exc}") from None
    return path


def write_template(path: Optional[Path] = None) -> tuple:
    """Create the config template with mode 0600. Returns (path, created)."""
    path = path or default_config_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        created = False
        if not path.exists():
            fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(TEMPLATE)
            created = True
        os.chmod(path, 0o600)
    except OSError as exc:
        raise ConfigError(f"Cannot write config file {path}: {exc.strerror or exc}") from None
    return path, created
