"""Check for, download and install new versions of the app.

The feed is `appcast.xml` on the repo's main branch, one <item> per release;
the zips are attached to the GitHub releases. Each item carries an ECDSA P-256
signature over everything the updater reads from it (`FeedItem.payload`). The
updater fetches the feed over HTTPS, picks the item with the highest version
and verifies its signature with the public key bundled in the app (through the
system openssl). Nothing from the feed is shown, stored or downloaded before
that check. The zip's size and SHA-256 come from the signed item.

`scripts/appcast.py` writes the items with the functions in this module.

Installing never happens on its own: the setup window asks first. Python
downloads and checks the zip, extracts it next to the installed app, and
starts update_helper.sh detached. The helper waits until the app has quit,
swaps the two apps (rolling back on any failure), registers the new one with
Launch Services and opens it.
"""

from __future__ import annotations

import base64
import binascii
import errno
import hashlib
import http.client
import json
import os
import platform
import re
import shutil
import ssl
import subprocess
import tempfile
import threading
import time
import plistlib
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import Callable, List, Optional, Tuple
from urllib.parse import urlsplit
from xml.parsers import expat

from . import BUNDLE_ID, __version__
from .errors import AppError
from .state import default_state_path

FEED_URL = "https://raw.githubusercontent.com/iwan-uschka/moneymoney-cospend/main/appcast.xml"
FEED_ENV = "MONEYMONEY_COSPEND_UPDATE_URL"
KEY_ENV = "MONEYMONEY_COSPEND_UPDATE_KEY"
APP_ENV = "MONEYMONEY_COSPEND_APP_PATH"
OPENSSL_ENV = "MONEYMONEY_COSPEND_OPENSSL"
# Test only: lets the updater use plain http, for the local test servers. Never set it otherwise.
ALLOW_HTTP_ENV = "MONEYMONEY_COSPEND_TEST_ALLOW_HTTP"

APP_NAME = "MoneyMoney Cospend.app"
KEY_NAME = "update-public-key.pem"
CHECK_INTERVAL = 24 * 60 * 60
FEED_MAX = 1024 * 1024  # the feed keeps an item per release
SIG_MAX = 128  # base64 characters; a P-256 signature has at most 96
ZIP_MAX = 50 * 1024 * 1024
TIMEOUT = 15.0
LOCK_STALE = 15 * 60
HELPER = Path(__file__).with_name("update_helper.sh")

_VERSION_RE = re.compile(r"^\d{1,6}(\.\d{1,6}){0,3}$")
_ZIP_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,120}\.zip$")
_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
_SIZE_RE = re.compile(r"^[0-9]{1,12}$")

SPARKLE_NS = "http://www.andymatuschak.org/xml-namespaces/sparkle"
# This app's own attributes. The signature is ECDSA P-256, so it must not use Sparkle's edSignature.
MMC_NS = "https://github.com/iwan-uschka/moneymoney-cospend/appcast"


class UpdateError(AppError):
    """A check or an install failed. The message is meant for the user."""


def parse_version(text: str) -> Tuple[int, ...]:
    if not isinstance(text, str) or not _VERSION_RE.match(text):
        raise UpdateError(f"not a version number: {str(text)[:40]!r}")
    parts = tuple(int(p) for p in text.split("."))
    return parts + (0,) * (4 - len(parts))


def is_newer(candidate: str, current: str) -> bool:
    return parse_version(candidate) > parse_version(current)


@dataclass(frozen=True)
class Release:
    version: str
    zip: str
    url: str
    sha256: str
    size: int
    notes: Tuple[str, ...] = ()
    minimum_macos: str = ""

    def to_dict(self) -> dict:
        data = {"version": self.version, "zip": self.zip, "url": self.url, "sha256": self.sha256,
                "size": self.size, "notes": list(self.notes)}
        if self.minimum_macos:
            data["minimum_macos"] = self.minimum_macos
        return data


def _allow_http() -> bool:
    return os.environ.get(ALLOW_HTTP_ENV) == "1"


def check_url(url: str) -> str:
    """HTTPS only. Plain http only with the test-only override."""
    parts = urlsplit(url)
    if parts.scheme == "https" and parts.netloc:
        return url
    if parts.scheme == "http" and parts.netloc and _allow_http():
        return url
    raise UpdateError(f"refusing to download from {url[:100]!r}: only https:// is allowed")


class _NotesParser(HTMLParser):
    """Collects the text of each <li> and <p>; headings and all markup are dropped."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.notes: List[str] = []
        self._open = False

    def handle_starttag(self, tag, attrs):
        if tag in ("li", "p"):
            self.notes.append("")
            self._open = True

    def handle_endtag(self, tag):
        if tag in ("li", "p"):
            self._open = False

    def handle_data(self, data):
        if self._open:
            self.notes[-1] += data


def notes_from_html(html: str) -> Tuple[str, ...]:
    """The entries of an item's description as plain text, capped in number and length."""
    parser = _NotesParser()
    parser.feed(html)
    parser.close()
    notes = (" ".join(note.split()) for note in parser.notes)
    return tuple(note[:200] for note in notes if note)[:30]


@dataclass(frozen=True)
class FeedItem:
    """One <item> of the feed. Its values are untrusted until `payload` matches `signature`."""

    version: str
    url: str
    sha256: str
    size: int
    description: str
    minimum_macos: str = ""
    signature: str = ""

    def payload(self) -> bytes:
        """The bytes the release key signs: every value the updater uses, in one fixed form."""
        return json.dumps({"app": BUNDLE_ID, "version": self.version, "url": self.url, "sha256": self.sha256,
                           "size": self.size, "minimum_macos": self.minimum_macos, "description": self.description},
                          sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode("ascii")

    def release(self) -> Release:
        return Release(self.version, _zip_name(self.url), self.url, self.sha256, self.size,
                       notes_from_html(self.description), self.minimum_macos)


def _zip_name(url: str) -> str:
    name = urlsplit(url).path.rsplit("/", 1)[-1]
    if not _ZIP_RE.match(name):
        raise UpdateError("the update feed names an unsafe zip file")
    return name


def _refuse_doctype(*args) -> None:
    raise UpdateError("the update feed contains a document type declaration")


def _parse_xml(data: bytes) -> ET.Element:
    try:
        # A document type can declare entities that expand to gigabytes, so it is refused before
        # ElementTree builds anything.
        guard = expat.ParserCreate()
        guard.StartDoctypeDeclHandler = _refuse_doctype
        guard.Parse(data, True)
        return ET.fromstring(data)
    except (expat.ExpatError, ET.ParseError, LookupError, ValueError):
        raise UpdateError("the update feed is not valid XML") from None


def parse_feed(data: bytes) -> List[FeedItem]:
    """Every item of the feed, checked for form but not for its signature."""
    items = []
    for node in _parse_xml(data).findall("channel/item"):
        version = (node.findtext(f"{{{SPARKLE_NS}}}version") or "").strip()
        parse_version(version)
        enclosures = node.findall("enclosure")
        if len(enclosures) != 1:
            raise UpdateError(f"the update feed's item {version} needs exactly one enclosure")
        enclosure = enclosures[0]
        url = check_url(enclosure.get("url", ""))
        _zip_name(url)
        sha = enclosure.get(f"{{{MMC_NS}}}sha256", "")
        if not _SHA_RE.match(sha):
            raise UpdateError("the update feed has no valid 'sha256'")
        length = enclosure.get("length", "")
        if not _SIZE_RE.match(length) or not 0 < int(length) <= ZIP_MAX:
            raise UpdateError(f"the update feed has an implausible size: {length[:20]!r}")
        minimum = (node.findtext(f"{{{SPARKLE_NS}}}minimumSystemVersion") or "").strip()
        if minimum and not _VERSION_RE.match(minimum):
            raise UpdateError("the update feed has no valid minimum macOS version")
        items.append(FeedItem(version, url, sha, int(length), (node.findtext("description") or "").strip(), minimum,
                              enclosure.get(f"{{{MMC_NS}}}ecdsaSignature", "")))
    return items


def newest_item(items: List[FeedItem]) -> FeedItem:
    if not items:
        raise UpdateError("the update feed lists no release")
    newest = max(items, key=lambda item: parse_version(item.version))
    if sum(parse_version(item.version) == parse_version(newest.version) for item in items) > 1:
        raise UpdateError(f"the update feed lists version {newest.version} twice")
    return newest


def verify_item(item: FeedItem, key: Path) -> None:
    """Raise UpdateError unless the item's signature covers its values."""
    if len(item.signature) > SIG_MAX:
        raise UpdateError("the update feed's signature is not valid")
    try:
        signature = base64.b64decode(item.signature, validate=True)
    except (binascii.Error, ValueError):
        raise UpdateError("the update feed's signature is not valid") from None
    verify_signature(item.payload(), signature, key)


def verified_release(data: bytes, key: Path) -> Release:
    """The feed's newest release. A bad signature on it fails; an older item is never used instead."""
    item = newest_item(parse_feed(data))
    verify_item(item, key)
    return item.release()


class _HttpsRedirects(urllib.request.HTTPRedirectHandler):
    """Checks a redirect target before urllib sends the request to it."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        check_url(newurl)  # a redirect must not leave https
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch(url: str, limit: int, timeout: float = TIMEOUT, progress: Optional[Callable[[int], None]] = None,
          sink=None) -> bytes:
    """GET with certificate checks, a timeout and a size cap. Writes to `sink` if given, else returns the bytes."""
    check_url(url)
    request = urllib.request.Request(url, headers={"User-Agent": f"moneymoney-cospend/{__version__}"})
    context = ssl.create_default_context()
    chunks: List[bytes] = []
    got = 0
    opener = urllib.request.build_opener(_HttpsRedirects, urllib.request.HTTPSHandler(context=context))
    try:
        with opener.open(request, timeout=timeout) as response:
            final = response.geturl()
            if final != url:
                check_url(final)  # _HttpsRedirects already checked it; keep the final URL checked too
            length = response.headers.get("Content-Length")
            if length and length.isdigit() and int(length) > limit:
                raise UpdateError(f"{url} is larger than expected ({length} bytes)")
            while True:
                chunk = response.read(65536)
                if not chunk:
                    break
                got += len(chunk)
                if got > limit:
                    raise UpdateError(f"{url} is larger than expected (more than {limit} bytes)")
                if sink is not None:
                    sink.write(chunk)
                else:
                    chunks.append(chunk)
                if progress is not None:
                    progress(got)
    except urllib.error.HTTPError as exc:
        exc.close()
        raise UpdateError(f"{url} answered HTTP {exc.code}") from None
    except urllib.error.URLError as exc:
        raise UpdateError(f"cannot reach {urlsplit(url).netloc}: {exc.reason}") from None
    except (TimeoutError, OSError, http.client.HTTPException) as exc:
        if isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
            raise UpdateError("not enough free disk space for the update") from None
        raise UpdateError(f"cannot reach {urlsplit(url).netloc}: {exc}") from None
    return b"".join(chunks)


def verify_signature(data: bytes, signature: bytes, key: Path, openssl: Optional[str] = None) -> None:
    """Raise UpdateError unless `signature` is a valid ECDSA P-256 SHA-256 signature of `data`."""
    openssl = openssl or os.environ.get(OPENSSL_ENV) or "/usr/bin/openssl"
    if not signature:
        raise UpdateError("the update feed has no signature")
    with tempfile.TemporaryDirectory(prefix="mmc-verify-") as tmp:
        data_path, sig_path = Path(tmp) / "payload", Path(tmp) / "payload.sig"
        data_path.write_bytes(data)
        sig_path.write_bytes(signature)
        try:
            proc = subprocess.run([openssl, "dgst", "-sha256", "-verify", str(key), "-signature", str(sig_path),
                                   str(data_path)], capture_output=True, timeout=30)
        except (OSError, subprocess.SubprocessError) as exc:
            raise UpdateError(f"cannot run openssl to check the update: {exc}") from None
    if proc.returncode != 0 or b"Verified OK" not in proc.stdout:
        raise UpdateError("the update feed's signature is not valid")


def bundled_key() -> Optional[Path]:
    """The public key bundled in the app (or in assets/ when run from the source folder)."""
    override = os.environ.get(KEY_ENV)
    if override:
        path = Path(override).expanduser()
        return path if path.is_file() else None
    here = Path(__file__).resolve().parent
    for path in (here.parent.parent / KEY_NAME, here.parent.parent / "assets" / KEY_NAME):
        if path.is_file():
            return path
    return None


def running_app() -> Optional[Path]:
    """The .app this code runs from, or None when it runs from the source folder."""
    override = os.environ.get(APP_ENV)
    if override:
        return Path(override)
    app = Path(__file__).resolve().parents[4]
    return app if app.suffix == ".app" else None


def macos_version() -> str:
    return platform.mac_ver()[0] or ""


# state ------------------------------------------------------------------

def state_dir() -> Path:
    return default_state_path().parent


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".update-", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=1, sort_keys=True)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _release_from(data) -> Optional[Release]:
    if not isinstance(data, dict):
        return None
    try:
        return Release(str(data["version"]), str(data["zip"]), str(data["url"]), str(data["sha256"]),
                       int(data["size"]), tuple(str(n) for n in data.get("notes", [])), str(data.get("minimum_macos", "")))
    except (KeyError, TypeError, ValueError):
        return None


@dataclass
class CheckResult:
    status: str  # "update", "current", "disabled", "throttled", "error"
    message: str = ""
    release: Optional[Release] = None


@dataclass
class Updater:
    """All paths and clocks are injectable, so tests run in temp dirs."""

    feed_url: str = field(default_factory=lambda: os.environ.get(FEED_ENV) or FEED_URL)
    key: Optional[Path] = field(default_factory=bundled_key)
    app: Optional[Path] = field(default_factory=running_app)
    current: str = __version__
    state: Path = field(default_factory=state_dir)
    timeout: float = TIMEOUT
    log: Callable[[list], None] = lambda lines: None
    now: Callable[[], float] = time.time
    macos: Callable[[], str] = macos_version
    helper: Path = HELPER

    @property
    def enabled(self) -> bool:
        return self.key is not None

    @property
    def disabled_reason(self) -> str:
        return "Updates are switched off in this build: it contains no update key."

    @property
    def check_file(self) -> Path:
        return self.state / "update-check.json"

    @property
    def lock_file(self) -> Path:
        return self.state / "update.lock"

    @property
    def result_file(self) -> Path:
        return self.state / "update-result.txt"

    # checking -----------------------------------------------------------

    def due(self) -> bool:
        last = _read_json(self.check_file).get("checked_at")
        if not isinstance(last, (int, float)) or isinstance(last, bool):
            return True
        return not 0 <= self.now() - last < CHECK_INTERVAL

    def check(self, force: bool = False) -> CheckResult:
        """Fetch and verify the feed. Without `force`, at most once per 24 hours."""
        if not self.enabled:
            return CheckResult("disabled", self.disabled_reason)
        if not force and not self.due():
            return CheckResult("throttled", "checked less than 24 hours ago")
        record = _read_json(self.check_file)
        record["checked_at"] = self.now()
        try:
            self._save_record(record)
            release = self._fetch_release()
        except UpdateError as exc:
            self.log([f"update check failed: {exc}"])
            return CheckResult("error", str(exc))
        record["latest"] = release.to_dict()
        try:
            self._save_record(record)
        except UpdateError as exc:
            self.log([f"update check: {exc}"])
        return self._judge(release)

    def _save_record(self, record: dict) -> None:
        try:
            _write_json(self.check_file, record)
        except OSError as exc:
            raise UpdateError(f"cannot write {self.check_file}: {exc.strerror or exc}") from None

    def _fetch_release(self) -> Release:
        return verified_release(fetch(self.feed_url, FEED_MAX, self.timeout), self.key)

    def _judge(self, release: Release) -> CheckResult:
        if not is_newer(release.version, self.current):
            self.log([f"update check: {release.version} is not newer than {self.current}"])
            return CheckResult("current", f"MoneyMoney Cospend {self.current} is the latest version.", release)
        mac = self.macos()
        if release.minimum_macos and mac and parse_version(mac) < parse_version(release.minimum_macos):
            self.log([f"update check: {release.version} needs macOS {release.minimum_macos}, this is {mac}"])
            return CheckResult("current", f"Version {release.version} needs macOS {release.minimum_macos} or newer.", release)
        self.log([f"update check: {release.version} is available"])
        return CheckResult("update", f"Version {release.version} is available (installed: {self.current}).", release)

    def cached_update(self) -> Optional[Release]:
        """The newer release from the last successful check, without any network access."""
        if not self.enabled:
            return None
        release = _release_from(_read_json(self.check_file).get("latest"))
        try:
            return release if release and is_newer(release.version, self.current) else None
        except UpdateError:
            return None

    def take_result(self) -> str:
        """What the last helper run reported ("ok <version>" or "failed: ..."), once."""
        try:
            # A truncated write can leave invalid UTF-8; replace it so the file is still removed.
            text = self.result_file.read_bytes().decode("utf-8", errors="replace").strip()
            self.result_file.unlink()
        except OSError:
            return ""
        return text[:300]

    # installing ---------------------------------------------------------

    def preflight(self, release: Release) -> Path:
        """The installed app's path, or UpdateError when this copy cannot be replaced."""
        if not self.enabled:
            raise UpdateError(self.disabled_reason)
        if not is_newer(release.version, self.current):
            raise UpdateError(f"{release.version} is not newer than the installed {self.current}")
        app = self.app
        if app is None or not (app / "Contents" / "Info.plist").is_file():
            raise UpdateError("This copy does not run from the app, so it cannot update itself.")
        if "/AppTranslocation/" in str(app) or str(app).startswith("/Volumes/"):
            raise UpdateError("The app runs from a disk image or a quarantined download. Move "
                              "MoneyMoney Cospend into your Applications folder, open it from there, then update.")
        parent = app.parent
        if _read_only(parent) or not os.access(parent, os.W_OK) or not os.access(app, os.W_OK):
            raise UpdateError(f"Cannot replace the app: {parent} is not writable for you. Move MoneyMoney Cospend "
                              "into your Applications folder or ~/Applications, then update.")
        try:
            free = shutil.disk_usage(parent).free
        except OSError:
            free = None
        if free is not None and free < release.size * 4 + 20 * 1024 * 1024:
            raise UpdateError("Not enough free disk space for the update.")
        return app

    def install(self, release: Release, progress: Optional[Callable[[str], None]] = None) -> Path:
        """Download, check and stage the release, then start the helper. Returns the stage dir.

        The caller must quit right after: the helper swaps the apps once this process has exited.
        """
        progress = progress or (lambda text: None)
        app = self.preflight(release)
        self._lock()
        handed_over = False
        stage = None
        try:
            _clean_old_stages(app)
            try:
                stage = Path(tempfile.mkdtemp(prefix=f".{app.stem}.update-", dir=str(app.parent)))
            except OSError as exc:
                raise UpdateError(f"Cannot write next to the app: {exc.strerror or exc}") from None
            zip_path = stage / release.zip
            self._download(release, zip_path, progress)
            progress("Checking the update…")
            new_app = self._extract(release, zip_path, stage / "new")
            helper = stage / "update_helper.sh"
            try:
                shutil.copyfile(self.helper, helper)
            except OSError as exc:
                raise _disk_error(exc, "Cannot prepare the update") from None
            command = ["/bin/sh", str(helper), str(os.getpid()), str(app), str(new_app), str(stage),
                       str(self.lock_file), str(self.result_file), release.version]
            self.log([f"update: staged {release.version} in {stage}, starting the helper"])
            try:
                proc = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                        stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True)
            except OSError as exc:
                raise UpdateError(f"Cannot start the update helper: {exc.strerror or exc}") from None
            # Reaps the helper if this process lives longer than it (tests); the app quits right away.
            threading.Thread(target=proc.wait, daemon=True).start()
            handed_over = True
            return stage
        finally:
            if not handed_over:
                if stage is not None:
                    shutil.rmtree(stage, ignore_errors=True)
                self._unlock()

    def _lock(self) -> None:
        self.state.mkdir(parents=True, exist_ok=True)
        for _ in range(2):
            try:
                fd = os.open(str(self.lock_file), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                if self._lock_is_stale():
                    try:
                        self.lock_file.unlink()
                    except OSError:
                        pass
                    continue
                raise UpdateError("Another update is already running. Wait a minute, then open the app again.") from None
            except OSError as exc:
                raise UpdateError(f"Cannot start the update: {exc.strerror or exc}") from None
            with os.fdopen(fd, "w") as fh:
                fh.write(f"{os.getpid()} {int(self.now())}\n")
            return
        raise UpdateError("Another update is already running. Wait a minute, then open the app again.")

    def _lock_is_stale(self) -> bool:
        try:
            pid_text, stamp_text = self.lock_file.read_text().split()[:2]
            pid, stamp = int(pid_text), float(stamp_text)
        except (OSError, ValueError):
            return True
        if self.now() - stamp > LOCK_STALE:
            return True
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            # The process that took the lock is gone, but its helper may still be swapping.
            return self.now() - stamp > 180
        except PermissionError:
            pass
        return False

    def _unlock(self) -> None:
        try:
            self.lock_file.unlink()
        except OSError:
            pass

    def _download(self, release: Release, target: Path, progress: Callable[[str], None]) -> None:
        state = {"shown": -1}

        def report(got: int) -> None:
            percent = min(100, got * 100 // release.size)
            if percent // 10 != state["shown"] // 10:
                state["shown"] = percent
                progress(f"Downloading the update… {percent}%")

        progress("Downloading the update…")
        digest = hashlib.sha256()

        class Sink:
            def __init__(self, fh):
                self.fh = fh

            def write(self, chunk):
                digest.update(chunk)
                self.fh.write(chunk)

        try:
            with target.open("wb") as fh:
                fetch(release.url, release.size, self.timeout, report, Sink(fh))
                fh.flush()
                os.fsync(fh.fileno())
        except OSError as exc:
            raise _disk_error(exc, "Cannot save the download") from None
        size = target.stat().st_size
        if size != release.size:
            raise UpdateError(f"The download has {size} bytes, the signed feed says {release.size}.")
        if digest.hexdigest() != release.sha256:
            raise UpdateError("The download does not match the signed checksum; nothing was installed.")

    def _extract(self, release: Release, zip_path: Path, dest: Path) -> Path:
        try:
            proc = subprocess.run(["ditto", "-x", "-k", str(zip_path), str(dest)], capture_output=True, text=True,
                                  timeout=300)
        except (OSError, subprocess.SubprocessError) as exc:
            raise UpdateError(f"Cannot unpack the update: {exc}") from None
        if proc.returncode != 0:
            detail = proc.stderr.strip().splitlines()[-1:] or ["no error output"]
            if "No space left on device" in proc.stderr:
                raise UpdateError("Not enough free disk space for the update.")
            raise UpdateError(f"Cannot unpack the update: {detail[0][:200]}")
        new_app = dest / APP_NAME
        try:
            with (new_app / "Contents" / "Info.plist").open("rb") as fh:
                info = plistlib.load(fh)
        except (OSError, plistlib.InvalidFileException, ValueError):
            raise UpdateError(f"The update does not contain {APP_NAME}.") from None
        if info.get("CFBundleIdentifier") != BUNDLE_ID:
            raise UpdateError(f"The update is a different app ({str(info.get('CFBundleIdentifier'))[:60]}).")
        if info.get("CFBundleShortVersionString") != release.version:
            raise UpdateError(f"The update contains version {str(info.get('CFBundleShortVersionString'))[:20]}, "
                              f"the feed says {release.version}.")
        return new_app


def _read_only(path: Path) -> bool:
    try:
        return bool(os.statvfs(str(path)).f_flag & os.ST_RDONLY)
    except OSError:
        return False


def _disk_error(exc: OSError, what: str) -> UpdateError:
    if exc.errno == errno.ENOSPC:
        return UpdateError("Not enough free disk space for the update.")
    return UpdateError(f"{what}: {exc.strerror or exc}")


def _clean_old_stages(app: Path) -> None:
    """Remove leftovers of updates that never reached the helper (the caller holds the lock).

    A stage with an `old/` folder is kept: after a failed rollback the helper
    leaves the previous app there and tells the user where it is.
    """
    for leftover in app.parent.glob(f".{app.stem}.update-*"):
        if (leftover / "old").exists():
            continue
        shutil.rmtree(leftover, ignore_errors=True)
