"""Install the bundled MoneyMoney export extension into MoneyMoney's Extensions folder.

The folder sits inside MoneyMoney's app container, which macOS protects. A
denied access shows up as PermissionError (EPERM or EACCES) on stat, read or
write. Path.is_dir()/exists() must not be used on the Extensions folder or the
installed file: from Python 3.14 on they return False for a denied stat, which
would read as "folder missing". The bundled-file lookup may use exists(), because
it stays inside the app's own bundle.
"""

from __future__ import annotations

import errno as errno_codes
import os
import re
import stat
import tempfile
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Optional

from .errors import AppError

FILENAME = "MoneyMoney-Cospend.lua"
EXTENSIONS_ENV = "MMC_EXTENSIONS_DIR"
BUNDLED_ENV = "MMC_BUNDLED_EXTENSION"
DEFAULT_EXTENSIONS_DIR = (
    "~/Library/Containers/com.moneymoney-app.retail/Data/Library/Application Support/MoneyMoney/Extensions"
)
_VERSION_RE = re.compile(r"Exporter\s*\{[^}]*?\bversion\s*=\s*([0-9]+(?:\.[0-9]+)?)", re.S)

MISSING = "missing"
NOT_PERMITTED = "not_permitted"
NOT_A_FOLDER = "not_a_folder"
OTHER = "other"


class ExtensionError(AppError):
    """Installing failed. ``reason`` is one of the constants above; ``errno`` and ``path`` go to the log."""

    def __init__(self, message: str, reason: str = OTHER, errno: Optional[int] = None, path: Optional[Path] = None):
        super().__init__(message)
        self.reason = reason
        self.errno = errno
        self.path = path

    def log_line(self) -> str:
        code = errno_codes.errorcode.get(self.errno, str(self.errno)) if self.errno is not None else "-"
        return f"extension install failed: reason={self.reason} errno={self.errno} ({code}) path={self.path}"


def _tilde(path: Path) -> str:
    home = str(Path.home())
    text = str(path)
    return "~" + text[len(home):] if text.startswith(home + os.sep) else text


def missing_folder_message(path: Path) -> str:
    return (f"MoneyMoney's Extensions folder does not exist yet:\n{_tilde(path)}\n\n"
            "Start MoneyMoney once, quit it, then open MoneyMoney Cospend again.")


def not_permitted_message(path: Path, code: Optional[int]) -> str:
    return (
        f"macOS did not let MoneyMoney Cospend into MoneyMoney's Extensions folder (error {code}):\n{_tilde(path)}\n\n"
        "To fix it, open System Settings > Privacy & Security > Full Disk Access, turn on MoneyMoney Cospend "
        "(add it with the + button if it is not listed), then open MoneyMoney Cospend again.\n\n"
        f"Or install the extension by hand: click \"Show files\" and drag {FILENAME} into the Extensions folder window."
    )


def default_extensions_dir() -> Path:
    return Path(os.environ.get(EXTENSIONS_ENV) or DEFAULT_EXTENSIONS_DIR).expanduser()


def bundled_extension_path() -> Path:
    """Inside the app: Resources/MoneyMoney-Cospend.lua; in the source tree: exporter/."""
    override = os.environ.get(BUNDLED_ENV)
    if override:
        return Path(override).expanduser()
    package = Path(__file__).resolve().parent
    in_app = package.parent.parent / FILENAME  # Resources/python/moneymoney_cospend -> Resources/
    if in_app.exists():  # inside our own bundle, not a protected container
        return in_app
    return package.parent.parent / "exporter" / FILENAME  # src/moneymoney_cospend -> repo root


def read_version(text: str) -> Optional[Decimal]:
    match = _VERSION_RE.search(text)
    if not match:
        return None
    try:
        return Decimal(match.group(1))
    except InvalidOperation:
        return None


def _denied(exc: OSError, path: Path) -> ExtensionError:
    return ExtensionError(not_permitted_message(path, exc.errno), NOT_PERMITTED, exc.errno, path)


def _check_folder(target_dir: Path) -> None:
    try:
        st = os.stat(target_dir)
    except FileNotFoundError as exc:
        raise ExtensionError(missing_folder_message(target_dir), MISSING, exc.errno, target_dir) from None
    except PermissionError as exc:
        raise _denied(exc, target_dir) from None
    except OSError as exc:
        raise ExtensionError(f"Cannot open MoneyMoney's Extensions folder {_tilde(target_dir)}: {exc.strerror or exc}",
                             OTHER, exc.errno, target_dir) from None
    if not stat.S_ISDIR(st.st_mode):
        raise ExtensionError(f"{_tilde(target_dir)} should be MoneyMoney's Extensions folder but is a file. "
                             "Move that file away, start MoneyMoney once, then open MoneyMoney Cospend again.",
                             NOT_A_FOLDER, errno_codes.ENOTDIR, target_dir)


def _installed_text(target: Path) -> Optional[str]:
    """Content of the installed extension, None if there is none."""
    try:
        with open(target, encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except FileNotFoundError:
        return None
    except PermissionError as exc:
        raise _denied(exc, target) from None


def install_extension(source: Optional[Path] = None, target_dir: Optional[Path] = None) -> str:
    """Copy the extension if it is missing or older than the bundled one.

    Returns "installed", "updated" or "current".
    """
    source = source or bundled_extension_path()
    target_dir = target_dir or default_extensions_dir()
    try:
        bundled = source.read_text(encoding="utf-8")
    except OSError as exc:
        raise ExtensionError(f"The app is missing its copy of {FILENAME}. Download the app again.",
                             OTHER, exc.errno, source) from None
    bundled_version = read_version(bundled)

    _check_folder(target_dir)
    target = target_dir / FILENAME
    try:
        installed = _installed_text(target)
        if installed is not None:
            installed_version = read_version(installed)
            newer = bundled_version is not None and (installed_version is None or bundled_version > installed_version)
            if not newer:
                return "current"
            status = "updated"
        else:
            status = "installed"
        fd, tmp = tempfile.mkstemp(prefix=".mmc-", suffix=".tmp", dir=str(target_dir))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(bundled)
            os.chmod(tmp, 0o644)
            os.replace(tmp, target)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        return status
    except PermissionError as exc:
        raise _denied(exc, target_dir) from None
    except OSError as exc:
        raise ExtensionError(f"Could not install {FILENAME} into {_tilde(target_dir)}: {exc.strerror or exc}",
                             OTHER, exc.errno, target_dir) from None
