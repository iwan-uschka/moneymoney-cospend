"""The updater: feed signature and parsing, checks with throttle and cache, download, staging, the swap helper."""

from __future__ import annotations

import base64
import dataclasses
import errno
import hashlib
import http.client
import json
import os
import plistlib
import shutil
import ssl
import subprocess
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import support
from moneymoney_cospend import BUNDLE_ID, updater as upd
from moneymoney_cospend.updater import (ALLOW_HTTP_ENV, CHECK_INTERVAL, HELPER, FeedItem, Release, UpdateError,
                                        Updater, fetch, is_newer, notes_from_html, parse_feed, parse_version,
                                        verified_release, verify_item, verify_signature)

OPENSSL = "/usr/bin/openssl"
APP = "MoneyMoney Cospend.app"


def openssl(*args, cwd=None):
    subprocess.run([OPENSSL, *args], check=True, capture_output=True, cwd=cwd, timeout=60)


class Keys:
    """Two P-256 key pairs, created once in a temp dir."""

    def __init__(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        for name in ("good", "other"):
            openssl("ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", str(self.dir / f"{name}.pem"))
            openssl("ec", "-in", str(self.dir / f"{name}.pem"), "-pubout", "-out", str(self.dir / f"{name}.pub"))
        self.private, self.public = self.dir / "good.pem", self.dir / "good.pub"
        self.other_public = self.dir / "other.pub"

    def sign(self, data: bytes, private=None) -> bytes:
        src, sig = self.dir / "data.bin", self.dir / "data.sig"
        src.write_bytes(data)
        openssl("dgst", "-sha256", "-sign", str(private or self.private), "-out", str(sig), str(src))
        return sig.read_bytes()


KEYS = None


def setUpModule():
    global KEYS
    KEYS = Keys()


def tearDownModule():
    KEYS._tmp.cleanup()


class FeedServer:
    """A local HTTP server. routes: path -> (status, body bytes, extra headers, delay seconds)."""

    def __init__(self):
        self.routes = {}
        self.requests = []
        server = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                server.requests.append(self.path)
                status, body, headers, delay = server.routes.get(self.path, (404, b"not found", {}, 0))
                if delay:
                    time.sleep(delay)
                self.send_response(status)
                if "Content-Length" not in headers and not headers.get("no-length"):
                    self.send_header("Content-Length", str(len(body)))
                for k, v in headers.items():
                    if k != "no-length":
                        self.send_header(k, v)
                self.end_headers()
                try:
                    self.wfile.write(body)
                except OSError:
                    pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def url(self, path):
        return f"http://127.0.0.1:{self.httpd.server_address[1]}{path}"

    def put(self, path, body, status=200, headers=None, delay=0):
        self.routes[path] = (status, body, headers or {}, delay)

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


NOTES_HTML = "<h3>Added</h3>\n<ul>\n<li>One &amp; only.</li>\n<li>Two.</li>\n</ul>"


def feed_item(version="0.2.0", private=None, **over):
    """A signed item. `private` signs with another key."""
    values = dict(version=version, url=f"https://example.invalid/v{version}/MoneyMoney-Cospend-{version}.zip",
                  sha256="a" * 64, size=1234, description=NOTES_HTML)
    values.update(over)
    item = FeedItem(**values)
    return dataclasses.replace(item, signature=base64.b64encode(KEYS.sign(item.payload(), private)).decode())


def feed_xml(*items, head=""):
    """The feed as release.sh lays it out, from FeedItems or raw XML."""
    def xml(item):
        if isinstance(item, str):
            return item
        minimum = f"<sparkle:minimumSystemVersion>{item.minimum_macos}</sparkle:minimumSystemVersion>"
        return (f"<item><title>x</title><sparkle:version>{item.version}</sparkle:version>"
                f"{minimum if item.minimum_macos else ''}<description><![CDATA[\n{item.description}\n]]></description>"
                f'<enclosure url="{item.url}" length="{item.size}" type="application/zip" mmc:sha256="{item.sha256}" '
                f'mmc:ecdsaSignature="{item.signature}"/></item>')
    return (f'<?xml version="1.0" encoding="utf-8"?>\n{head}<rss version="2.0" xmlns:sparkle="{upd.SPARKLE_NS}" '
            f'xmlns:mmc="{upd.MMC_NS}"><channel><title>x</title>{"".join(map(xml, items))}</channel></rss>').encode()


class VersionTest(unittest.TestCase):
    def test_numeric_comparison(self):
        self.assertTrue(is_newer("0.10.0", "0.9.9"))
        self.assertTrue(is_newer("1.0.1", "1.0"))
        self.assertFalse(is_newer("1.0", "1.0.0"))
        self.assertFalse(is_newer("0.1.0", "0.2.0"))

    # breaks-if: a malformed version string is compared as text instead of rejected
    def test_rejects_malformed(self):
        for text in ("", "1.x", "v1.0", "1..2", "1.2.3.4.5", None, 3, "1.0-beta"):
            with self.subTest(text=text), self.assertRaises(UpdateError):
                parse_version(text)


class ParseFeedTest(unittest.TestCase):
    def test_valid(self):
        item, = parse_feed(feed_xml(feed_item(minimum_macos="12.0")))
        release = item.release()
        self.assertEqual((release.version, release.zip, release.size, release.notes, release.minimum_macos),
                         ("0.2.0", "MoneyMoney-Cospend-0.2.0.zip", 1234, ("One & only.", "Two."), "12.0"))

    # breaks-if: a feed value of the wrong shape reaches the installer
    def test_malformed_values(self):
        good = feed_item()
        for bad in ({"version": "1.x"}, {"version": ""}, {"size": 0}, {"size": upd.ZIP_MAX + 1}, {"size": "12a"},
                    {"size": -1}, {"size": ""}, {"sha256": "abc"}, {"sha256": "A" * 64}, {"minimum_macos": "new"},
                    {"url": ""}, {"url": "https://example.invalid/a.tar"}, {"url": "https://example.invalid/"},
                    {"url": "https://example.invalid/..zip"}):
            with self.subTest(bad=bad), self.assertRaises(UpdateError):
                parse_feed(feed_xml(dataclasses.replace(good, **bad)))

    def test_size_boundary(self):
        for size in (1, upd.ZIP_MAX):
            with self.subTest(size=size):
                self.assertEqual(parse_feed(feed_xml(feed_item(size=size)))[0].size, size)

    # breaks-if: the feed may point the download at plain http
    def test_http_url_refused(self):
        with self.assertRaisesRegex(UpdateError, "only https"):
            parse_feed(feed_xml(feed_item(url="http://example.invalid/x.zip")))

    # breaks-if: the enclosure count check in parse_feed is removed
    def test_an_item_needs_exactly_one_enclosure(self):
        for enclosures in ("", '<enclosure url="https://example.invalid/a.zip"/>' * 2):
            with self.subTest(enclosures=enclosures), self.assertRaisesRegex(UpdateError, "exactly one enclosure"):
                parse_feed(feed_xml(f"<item><sparkle:version>1.0</sparkle:version>{enclosures}</item>"))

    # breaks-if: broken XML escapes as an ExpatError or counts as an empty feed
    def test_not_xml(self):
        for data in (feed_xml(feed_item())[:-20], b"{}", b"\xff\xfe", b"",
                     b'<?xml version="1.0" encoding="nonsense"?><rss/>'):
            with self.subTest(data=data[-20:]), self.assertRaisesRegex(UpdateError, "not valid XML"):
                parse_feed(data)

    # breaks-if: the StartDoctypeDeclHandler in _parse_xml is removed, so entities in an unsigned feed get expanded
    def test_document_type_is_refused(self):
        bomb = '<!DOCTYPE rss [<!ENTITY a "aaaa"><!ENTITY b "&a;&a;&a;&a;">]>\n'
        with self.assertRaisesRegex(UpdateError, "document type"):
            parse_feed(feed_xml(feed_item(), head=bomb))

    # breaks-if: the caps in notes_from_html are removed, or empty entries become notes
    def test_notes_boundaries(self):
        self.assertEqual(notes_from_html(""), ())
        self.assertEqual(notes_from_html("<h3>Only a heading</h3><ul><li> </li></ul>"), ())
        self.assertEqual(notes_from_html("<p>Text\n  with <code>a&lt;b</code></p>"), ("Text with a<b",))
        self.assertEqual(notes_from_html("<ul><li>never closed"), ("never closed",))
        notes = notes_from_html("".join(f"<li>{'x' * 201}</li>" for _ in range(31)))
        self.assertEqual((len(notes), len(notes[0])), (30, 200))


class VerifiedReleaseTest(unittest.TestCase):
    def test_highest_version_wins_whatever_the_order(self):
        items = [feed_item("0.9.0"), feed_item("0.10.0"), feed_item("0.2.0")]
        for order in (items, items[::-1]):
            self.assertEqual(verified_release(feed_xml(*order), KEYS.public).version, "0.10.0")

    # breaks-if: a value is left out of FeedItem.payload, so it can be changed after signing
    def test_every_used_value_is_signed(self):
        good = feed_item(minimum_macos="12.0")
        verify_item(good, KEYS.public)
        for change in ({"version": "9.9.9"}, {"url": "https://evil.invalid/x.zip"}, {"sha256": "b" * 64},
                       {"size": 1235}, {"description": "<p>other</p>"}, {"minimum_macos": ""}):
            with self.subTest(change=change), self.assertRaisesRegex(UpdateError, "signature is not valid"):
                verified_release(feed_xml(dataclasses.replace(good, **change)), KEYS.public)

    # breaks-if: an item with a bad signature is skipped and an older one offered, or the item is trusted unsigned
    def test_bad_signature_on_the_newest_item_fails_the_check(self):
        old = feed_item("0.2.0")
        unsigned = dataclasses.replace(feed_item("0.3.0"), signature="")
        garbled = dataclasses.replace(unsigned, signature="not base64!")
        too_long = dataclasses.replace(unsigned, signature="A" * (upd.SIG_MAX + 4))
        borrowed = dataclasses.replace(unsigned, signature=old.signature)
        foreign = feed_item("0.3.0", private=KEYS.dir / "other.pem")
        for bad in (unsigned, garbled, too_long, borrowed, foreign):
            with self.subTest(signature=bad.signature[:12]), self.assertRaisesRegex(UpdateError, "signature"):
                verified_release(feed_xml(bad, old), KEYS.public)

    # breaks-if: the duplicate check in newest_item is removed
    def test_newest_version_listed_twice(self):
        with self.assertRaisesRegex(UpdateError, "twice"):
            verified_release(feed_xml(feed_item("1.0"), feed_item("1.0.0")), KEYS.public)

    # breaks-if: a feed without items crashes in max() or counts as up to date
    def test_no_items(self):
        with self.assertRaisesRegex(UpdateError, "lists no release"):
            verified_release(feed_xml(), KEYS.public)


PAYLOAD = b'{"version":"0.2.0"}'


class SignatureTest(unittest.TestCase):
    def test_good_signature(self):
        data = PAYLOAD
        verify_signature(data, KEYS.sign(data), KEYS.public)

    # breaks-if: a feed changed after signing (or truncated) still verifies
    def test_tampered_or_truncated_data(self):
        data = PAYLOAD
        sig = KEYS.sign(data)
        for changed in (data.replace(b"0.2.0", b"9.9.9"), data[:-5], data + b" "):
            with self.subTest(changed=changed[-20:]), self.assertRaisesRegex(UpdateError, "not valid"):
                verify_signature(changed, sig, KEYS.public)

    # breaks-if: a feed signed with another key verifies
    def test_wrong_key(self):
        data = PAYLOAD
        with self.assertRaisesRegex(UpdateError, "not valid"):
            verify_signature(data, KEYS.sign(data), KEYS.other_public)

    # breaks-if: a missing or garbled signature is treated as valid
    def test_missing_or_garbled_signature(self):
        data = PAYLOAD
        for sig in (b"", b"garbage", KEYS.sign(data)[:-4]):
            with self.subTest(sig=sig[:10]), self.assertRaises(UpdateError):
                verify_signature(data, sig, KEYS.public)

    # breaks-if: a missing openssl crashes instead of failing the check
    def test_openssl_missing(self):
        with self.assertRaisesRegex(UpdateError, "cannot run openssl"):
            verify_signature(b"x", b"y", KEYS.public, openssl="/nonexistent/openssl")


class ServerTest(support.TempEnv):
    def setUp(self):
        super().setUp()
        self.server = FeedServer()
        self.addCleanup(self.server.close)
        os.environ[ALLOW_HTTP_ENV] = "1"
        self.logged = []
        self.clock = [1_800_000_000.0]

    def publish(self, **over):
        self.server.put("/appcast.xml", feed_xml(feed_item(**over)))

    def updater(self, **kw):
        args = dict(feed_url=self.server.url("/appcast.xml"), key=KEYS.public, app=None, current="0.1.0",
                    state=self.tmp / "state", timeout=2, log=self.logged.extend, now=lambda: self.clock[0],
                    macos=lambda: "15.0")
        args.update(kw)
        return Updater(**args)


class CheckTest(ServerTest):
    def test_update_available_and_cached(self):
        self.publish()
        result = self.updater().check()
        self.assertEqual(result.status, "update")
        self.assertEqual(result.release.version, "0.2.0")
        # breaks-if: the export notification needs the network to know about the update
        self.server.close()
        cached = self.updater().cached_update()
        self.assertEqual((cached.version, cached.notes), ("0.2.0", ("One & only.", "Two.")))

    # breaks-if: the same version or an older one is offered (reinstall or downgrade)
    def test_same_and_older_versions_are_not_offered(self):
        for version in ("0.1.0", "0.0.9"):
            with self.subTest(version=version):
                self.publish(version=version)
                result = self.updater().check(force=True)
                self.assertEqual(result.status, "current")
                self.assertIsNone(self.updater().cached_update())

    # breaks-if: the minimum_macos comparison in Updater._judge is removed
    def test_minimum_macos_not_met(self):
        self.publish(minimum_macos="99.0")
        self.assertEqual(self.updater().check().status, "current")

    # breaks-if: the check runs more than once per 24 hours, or never again after that
    def test_throttle(self):
        self.publish()
        self.updater().check()
        self.clock[0] += CHECK_INTERVAL - 60
        self.assertEqual(self.updater().check().status, "throttled")
        self.assertEqual(self.updater().check(force=True).status, "update")
        self.clock[0] += CHECK_INTERVAL + 1
        self.assertTrue(self.updater().due())
        self.assertEqual(self.server.requests.count("/appcast.xml"), 2)

    # breaks-if: a clock set back makes the check never run again
    def test_clock_in_the_past_counts_as_due(self):
        self.publish()
        self.updater().check()
        self.clock[0] -= 3600
        self.assertTrue(self.updater().due())

    # breaks-if: an offline check raises, retries at once, or stays invisible in the log
    def test_offline_is_an_error_result_and_counts_as_attempt(self):
        result = self.updater(feed_url="http://127.0.0.1:9/appcast.xml").check()
        self.assertEqual(result.status, "error")
        self.assertIn("cannot reach", result.message)
        self.assertTrue(any("update check failed" in line for line in self.logged))
        self.assertFalse(self.updater().due())

    # breaks-if: a slow server blocks the check past its timeout
    def test_timeout(self):
        self.publish()
        self.server.put("/appcast.xml", feed_xml(feed_item()), delay=3)
        started = time.monotonic()
        result = self.updater(timeout=0.5).check()
        self.assertEqual(result.status, "error")
        self.assertLess(time.monotonic() - started, 2.5)

    # breaks-if: an oversized response is read into memory without limit
    def test_oversize_responses(self):
        big = b"x" * (upd.FEED_MAX + 10)
        self.server.put("/a", big)
        self.server.put("/b", big, headers={"no-length": True})
        for path in ("/a", "/b"):
            with self.subTest(path=path), self.assertRaisesRegex(UpdateError, "larger than expected"):
                fetch(self.server.url(path), upd.FEED_MAX, timeout=2)

    # breaks-if: fetch follows a redirect before checking its target, so a refused URL still gets a request
    def test_refused_redirect_target_is_never_requested(self):
        target = self.server.url("/target")
        self.server.put("/start", b"", status=302, headers={"Location": target})
        self.server.put("/target", b"data")
        real_check = upd.check_url

        def refuse_target(url):
            if url == target:
                raise UpdateError("refusing to download from the target: only https:// is allowed")
            return real_check(url)

        with mock.patch.object(upd, "check_url", refuse_target):
            with self.assertRaisesRegex(UpdateError, "only https"):
                fetch(self.server.url("/start"), upd.FEED_MAX, timeout=2)
        self.assertEqual(self.server.requests, ["/start"])

    def test_allowed_redirect_is_followed(self):
        self.server.put("/start", b"", status=302, headers={"Location": self.server.url("/target")})
        self.server.put("/target", b"data")
        self.assertEqual(fetch(self.server.url("/start"), upd.FEED_MAX, timeout=2), b"data")

    # breaks-if: an HTTP error status is parsed as a feed
    def test_http_error_status(self):
        self.server.put("/appcast.xml", b"gone", status=404)
        result = self.updater().check()
        self.assertEqual(result.status, "error")
        self.assertIn("HTTP 404", result.message)

    # breaks-if: FEED_URL leaves https or stops naming the feed on the main branch
    def test_default_feed_url(self):
        os.environ.pop(upd.FEED_ENV)
        self.assertEqual(Updater(key=None, app=None, state=self.tmp).feed_url,
                         "https://raw.githubusercontent.com/iwan-uschka/moneymoney-cospend/main/appcast.xml")

    # breaks-if: a feed with a bad signature is trusted or cached
    def test_bad_signature_is_not_cached(self):
        self.publish(private=KEYS.dir / "other.pem")
        self.assertEqual(self.updater().check().status, "error")
        self.assertIsNone(self.updater().cached_update())

    # breaks-if: a build without a key contacts the server
    def test_disabled_without_key(self):
        result = self.updater(key=None).check(force=True)
        self.assertEqual(result.status, "disabled")
        self.assertIn("no update key", result.message)
        self.assertEqual(self.server.requests, [])

    # breaks-if: plain http works without the test-only override
    def test_http_refused_without_override(self):
        os.environ.pop(ALLOW_HTTP_ENV)
        self.publish()
        result = self.updater().check()
        self.assertEqual(result.status, "error")
        self.assertIn("only https", result.message)
        self.assertEqual(self.server.requests, [])

    # breaks-if: a damaged check file breaks the check or the cache
    def test_damaged_check_file(self):
        (self.tmp / "state").mkdir()
        (self.tmp / "state" / "update-check.json").write_text("{nope")
        self.assertTrue(self.updater().due())
        self.assertIsNone(self.updater().cached_update())
        (self.tmp / "state" / "update-check.json").write_text('{"latest": {"version": 3}}')
        self.assertIsNone(self.updater().cached_update())

    # breaks-if: the `except UpdateError` around is_newer in cached_update is removed, so a cached entry with an
    # unparsable version crashes the export notification
    def test_cached_release_with_unparsable_version_is_ignored(self):
        (self.tmp / "state").mkdir()
        (self.tmp / "state" / "update-check.json").write_text(json.dumps({"latest": dict(feed_item().release().to_dict(), version="abc")}))
        self.assertIsNone(self.updater().cached_update())

    def test_take_result_once(self):
        u = self.updater()
        u.state.mkdir(parents=True)
        u.result_file.write_text("ok 0.2.0\n")
        self.assertEqual(u.take_result(), "ok 0.2.0")
        self.assertEqual(u.take_result(), "")

    # breaks-if: take_result raises on invalid UTF-8, or keeps the file so every start fails again
    def test_take_result_with_invalid_utf8_is_consumed(self):
        u = self.updater()
        u.state.mkdir(parents=True)
        u.result_file.write_bytes(b"failed: disk \xff\xfe")
        self.assertEqual(u.take_result(), "failed: disk ��")
        self.assertFalse(u.result_file.exists())


class HttpsTest(unittest.TestCase):
    # breaks-if: fetch lets an http.client.HTTPException (a garbled status line, a cut chunked body) escape unwrapped
    def test_garbled_http_answer_is_an_update_error(self):
        opener = mock.Mock()
        opener.open.side_effect = http.client.BadStatusLine("garbage")
        with mock.patch.object(upd.urllib.request, "build_opener", return_value=opener):
            with self.assertRaisesRegex(UpdateError, "cannot reach example.invalid"):
                fetch("https://example.invalid/appcast.xml", 1000)

    # breaks-if: the check_url call in _HttpsRedirects.redirect_request is removed, so a redirect may leave https
    def test_redirect_to_plain_http_is_refused(self):
        handler = upd._HttpsRedirects()
        request = upd.urllib.request.Request("https://example.invalid/appcast.xml")
        with mock.patch.dict(os.environ):
            os.environ.pop(ALLOW_HTTP_ENV, None)
            with self.assertRaisesRegex(UpdateError, "only https"):
                handler.redirect_request(request, None, 302, "Found", {}, "http://evil.invalid/x")
            follow = handler.redirect_request(request, None, 302, "Found", {}, "https://example.invalid/other")
        self.assertEqual(follow.full_url, "https://example.invalid/other")

    # breaks-if: certificate checks are switched off (a self-signed certificate is accepted)
    def test_self_signed_certificate_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            key, cert = Path(tmp) / "k.pem", Path(tmp) / "c.pem"
            openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(key), "-out", str(cert),
                    "-days", "1", "-subj", "/CN=127.0.0.1")
            server = FeedServer()
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(str(cert), str(key))
            server.httpd.socket = context.wrap_socket(server.httpd.socket, server_side=True)
            server.put("/appcast.xml", b"{}")
            try:
                with self.assertRaisesRegex(UpdateError, "(?i)certificate"):
                    fetch(f"https://127.0.0.1:{server.httpd.server_address[1]}/appcast.xml", 1000, timeout=5)
            finally:
                server.close()


def make_app(path: Path, version: str, bundle_id: str = BUNDLE_ID, marker: str = "") -> Path:
    (path / "Contents" / "MacOS").mkdir(parents=True)
    with (path / "Contents" / "Info.plist").open("wb") as fh:
        plistlib.dump({"CFBundleIdentifier": bundle_id, "CFBundleShortVersionString": version}, fh)
    (path / "Contents" / "marker").write_text(marker or version)
    return path


class InstallTest(ServerTest):
    def setUp(self):
        super().setUp()
        self.apps = self.tmp / "Applications"
        self.installed = make_app(self.apps / APP, "0.1.0")
        self.helper_log = self.tmp / "helper-args.txt"
        self.fake_helper = self.tmp / "fake_helper.sh"
        self.fake_helper.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > "{self.helper_log}"\n')

    def release(self, version="0.2.0", bundle_id=BUNDLE_ID, sha=None, size=None):
        src = self.tmp / "build" / version
        make_app(src / APP, version, bundle_id)
        zip_path = self.tmp / "build" / f"MoneyMoney-Cospend-{version}.zip"
        subprocess.run(["ditto", "-c", "-k", "--keepParent", str(src / APP), str(zip_path)], check=True)
        data = zip_path.read_bytes()
        self.server.put(f"/{zip_path.name}", data)
        return Release(version, zip_path.name, self.server.url(f"/{zip_path.name}"),
                       sha or hashlib.sha256(data).hexdigest(), size or len(data))

    def updater(self, **kw):
        kw.setdefault("app", self.installed)
        kw.setdefault("helper", self.fake_helper)
        return super().updater(**kw)

    def wait_helper(self):
        for _ in range(50):
            if self.helper_log.exists() and self.helper_log.read_text():
                return self.helper_log.read_text().splitlines()
            time.sleep(0.1)
        self.fail("the helper was not started")

    def stages(self):
        return list(self.apps.glob(".MoneyMoney Cospend.update-*"))

    def test_install_stages_and_starts_helper(self):
        u = self.updater()
        progress = []
        stage = u.install(self.release(), progress=progress.append)
        args = self.wait_helper()
        self.assertEqual(args[0], str(os.getpid()))
        self.assertEqual(args[1:3], [str(self.installed), str(stage / "new" / APP)])
        self.assertEqual(args[6], "0.2.0")
        self.assertEqual((stage / "new" / APP / "Contents" / "marker").read_text(), "0.2.0")
        self.assertEqual((self.installed / "Contents" / "marker").read_text(), "0.1.0", "the swap is the helper's job")
        self.assertTrue(u.lock_file.exists(), "the lock stays for the helper")
        self.assertTrue(any(p.startswith("Downloading the update") for p in progress))

    # breaks-if: a download whose hash differs from the signed feed gets installed
    def test_tampered_zip_hash(self):
        u = self.updater()
        with self.assertRaisesRegex(UpdateError, "does not match the signed checksum"):
            u.install(self.release(sha="0" * 64))
        self.assert_untouched(u)

    # breaks-if: a download of the wrong size gets installed
    def test_size_mismatch(self):
        release = self.release()
        release = Release(release.version, release.zip, release.url, release.sha256, release.size + 10)
        u = self.updater()
        with self.assertRaisesRegex(UpdateError, "the signed feed says"):
            u.install(release)
        self.assert_untouched(u)

    # breaks-if: a zip holding another app than the feed says (a different bundle id) gets installed
    def test_extracted_app_must_have_our_bundle_id(self):
        with self.assertRaisesRegex(UpdateError, "different app"):
            self.updater().install(self.release("0.3.0", bundle_id="com.example.other"))
        self.assert_untouched(self.updater())

    # breaks-if: a zip holding another version than the feed says gets installed
    def test_extracted_app_must_have_the_announced_version(self):
        good = self.release("0.4.0")
        lying = Release("0.5.0", good.zip, good.url, good.sha256, good.size)
        with self.assertRaisesRegex(UpdateError, "contains version 0.4.0"):
            self.updater().install(lying)
        self.assert_untouched(self.updater())

    def assert_untouched(self, u):
        self.assertEqual((self.installed / "Contents" / "marker").read_text(), "0.1.0")
        self.assertEqual(self.stages(), [])
        self.assertFalse(u.lock_file.exists())
        self.assertFalse(self.helper_log.exists())

    # breaks-if: the app tries to replace itself on a disk image or a translocated path
    def test_read_only_places_refused(self):
        release = self.release()
        for path in (Path("/private/var/folders/x/AppTranslocation/ABC/d") / APP, Path("/Volumes/MoneyMoney Cospend") / APP):
            with self.subTest(path=path), mock.patch.object(Path, "is_file", return_value=True):
                with self.assertRaisesRegex(UpdateError, "disk image"):
                    self.updater(app=path).preflight(release)

    # breaks-if: an unwritable folder fails halfway instead of before anything happens
    @unittest.skipIf(os.geteuid() == 0, "root ignores directory permissions")
    def test_unwritable_folder_refused(self):
        release = self.release()
        os.chmod(self.apps, 0o555)
        try:
            with self.assertRaisesRegex(UpdateError, "not writable"):
                self.updater().install(release)
        finally:
            os.chmod(self.apps, 0o755)
        self.assertFalse(self.updater().lock_file.exists())

    # breaks-if: the app-is-None check in Updater.preflight is removed
    def test_not_running_from_an_app(self):
        with self.assertRaisesRegex(UpdateError, "does not run from the app"):
            self.updater(app=None).preflight(self.release())

    # breaks-if: the same or an older version can be installed through install()
    def test_install_refuses_same_version(self):
        with self.assertRaisesRegex(UpdateError, "not newer"):
            self.updater(current="0.2.0").install(self.release())

    # breaks-if: a full disk is found only halfway through the swap
    def test_disk_full(self):
        release = self.release()
        with mock.patch.object(upd.shutil, "disk_usage", return_value=shutil._ntuple_diskusage(1, 1, 10)):
            with self.assertRaisesRegex(UpdateError, "Not enough free disk space"):
                self.updater().install(release)
        real_open = Path.open

        def full_disk(path, mode="r", *a, **kw):
            if path.suffix == ".zip" and "w" in mode:
                raise OSError(errno.ENOSPC, "No space left on device")
            return real_open(path, mode, *a, **kw)
        with mock.patch.object(Path, "open", full_disk):
            with self.assertRaisesRegex(UpdateError, "Not enough free disk space"):
                self.updater().install(release)
        self.assert_untouched(self.updater())

    # breaks-if: a ditto failure from a full disk is shown as a generic unpack error instead of the documented message
    def test_disk_full_while_unpacking(self):
        release = self.release()
        failed = subprocess.CompletedProcess([], 1, "", "ditto: No space left on device")
        with mock.patch.object(upd.subprocess, "run", return_value=failed):
            with self.assertRaisesRegex(UpdateError, "Not enough free disk space"):
                self.updater().install(release)
        self.assert_untouched(self.updater())

    # breaks-if: a ditto failure other than a full disk loses its error text
    def test_unpack_failure_names_the_ditto_error(self):
        release = self.release()
        failed = subprocess.CompletedProcess([], 1, "", "ditto: corrupt archive")
        with mock.patch.object(upd.subprocess, "run", return_value=failed):
            with self.assertRaisesRegex(UpdateError, "Cannot unpack the update: ditto: corrupt archive"):
                self.updater().install(release)
        self.assert_untouched(self.updater())

    # breaks-if: a second update starts while one is running
    def test_second_update_refused_while_locked(self):
        u = self.updater()
        u.install(self.release())
        self.wait_helper()
        with self.assertRaisesRegex(UpdateError, "already running"):
            self.updater().install(self.release("0.3.0"))

    # breaks-if: _clean_old_stages removes the stage that holds the old app after a failed rollback
    def test_install_keeps_a_stage_holding_the_old_app(self):
        kept = make_app(self.apps / ".MoneyMoney Cospend.update-kept" / "old" / APP, "0.0.9").parent.parent
        leftover = self.apps / ".MoneyMoney Cospend.update-leftover"
        (leftover / "new").mkdir(parents=True)
        self.updater().install(self.release())
        self.wait_helper()
        self.assertEqual((kept / "old" / APP / "Contents" / "marker").read_text(), "0.0.9")
        self.assertFalse(leftover.exists())

    def test_stale_lock_is_replaced(self):
        u = self.updater()
        u.state.mkdir(parents=True)
        u.lock_file.write_text(f"{os.getpid()} {self.clock[0] - upd.LOCK_STALE - 1}\n")
        u.install(self.release())
        self.wait_helper()


class HelperTest(unittest.TestCase):
    """update_helper.sh in temp dirs, with fake open and lsregister."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.target = make_app(self.tmp / "Applications" / APP, "0.1.0")
        self.stage = self.tmp / "Applications" / ".MoneyMoney Cospend.update-x"
        self.new = make_app(self.stage / "new" / APP, "0.2.0")
        self.lock = self.tmp / "update.lock"
        self.lock.write_text("1 1\n")
        self.result = self.tmp / "update-result.txt"
        self.calls = self.tmp / "calls.txt"
        for name in ("open", "lsregister"):
            path = self.tmp / name
            path.write_text(f'#!/bin/sh\necho "{name} $*" >> "{self.calls}"\n')
            path.chmod(0o755)
        self.env = dict(os.environ, MMC_OPEN=str(self.tmp / "open"), MMC_LSREGISTER=str(self.tmp / "lsregister"),
                        MONEYMONEY_COSPEND_LOG=str(self.tmp / "log.txt"), MMC_UPDATE_WAIT="10")

    def run_helper(self, pid, wait=True, **env):
        command = ["/bin/sh", str(HELPER), str(pid), str(self.target), str(self.new), str(self.stage),
                   str(self.lock), str(self.result), "0.2.0"]
        proc = subprocess.Popen(command, env=dict(self.env, **env))
        if wait:
            proc.wait(timeout=30)
        return proc

    def marker(self):
        return (self.target / "Contents" / "marker").read_text()

    def calls_made(self):
        return self.calls.read_text().splitlines() if self.calls.exists() else []

    # breaks-if: the helper swaps while the app still runs
    def test_waits_for_the_app_then_swaps(self):
        app = subprocess.Popen(["sleep", "1.5"])
        self.addCleanup(lambda: (app.kill(), app.wait()))
        helper = self.run_helper(app.pid, wait=False)
        time.sleep(0.7)
        self.assertEqual(self.marker(), "0.1.0")
        self.assertIsNone(helper.poll())
        app.wait()
        self.assertEqual(helper.wait(timeout=20), 0)
        self.assertEqual(self.marker(), "0.2.0")
        self.assertEqual(self.result.read_text().strip(), "ok 0.2.0")
        self.assertFalse(self.lock.exists())
        self.assertFalse(self.stage.exists())
        self.assertEqual(self.calls_made(), [f"lsregister -f {self.target}", f"open {self.target}"])

    # breaks-if: a failed move of the new app leaves no app installed
    def test_rollback_when_the_new_app_cannot_move_in(self):
        shutil.rmtree(self.stage / "new")
        self.assertEqual(self.run_helper(999999).returncode, 1)
        self.assertEqual(self.marker(), "0.1.0")
        self.assertIn("previous version is restored", self.result.read_text())
        self.assertFalse(self.lock.exists())
        self.assertFalse(self.stage.exists())
        self.assertEqual(self.calls_made(), [f"open {self.target}"])

    # breaks-if: a broken new app (no Info.plist) stays installed
    def test_rollback_when_the_new_app_is_broken(self):
        (self.new / "Contents" / "Info.plist").unlink()
        self.assertEqual(self.run_helper(999999).returncode, 1)
        self.assertEqual(self.marker(), "0.1.0")
        self.assertTrue(self.result.read_text().startswith("failed:"))

    # breaks-if: an app that never quits blocks the helper forever or gets replaced while running
    def test_gives_up_when_the_app_does_not_quit(self):
        app = subprocess.Popen(["sleep", "30"])
        self.addCleanup(lambda: (app.kill(), app.wait()))
        started = time.monotonic()
        self.assertEqual(self.run_helper(app.pid, MMC_UPDATE_WAIT="1").returncode, 1)
        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual(self.marker(), "0.1.0")
        self.assertIn("did not quit", self.result.read_text())
        self.assertFalse(self.lock.exists())
        self.assertEqual(self.calls_made(), [])

    # breaks-if: a folder that cannot be written leaves a half-swapped app
    @unittest.skipIf(os.geteuid() == 0, "root ignores directory permissions")
    def test_unwritable_folder_changes_nothing(self):
        os.chmod(self.target.parent, 0o555)
        self.addCleanup(os.chmod, self.target.parent, 0o755)
        self.assertEqual(self.run_helper(999999).returncode, 1)
        self.assertEqual(self.marker(), "0.1.0")
        self.assertIn("unchanged", self.result.read_text())

    # breaks-if: the mkdir guard for the stage dir is removed
    @unittest.skipIf(os.geteuid() == 0, "chmod does not stop root")
    def test_cannot_create_the_stage_folder_changes_nothing(self):
        shutil.rmtree(self.stage)  # the stage dir is gone and its parent is read-only
        os.chmod(self.target.parent, 0o555)
        self.addCleanup(os.chmod, self.target.parent, 0o755)
        self.assertEqual(self.run_helper(999999).returncode, 1)
        self.assertEqual(self.marker(), "0.1.0")
        self.assertIn("cannot write next to the app", self.result.read_text())
        self.assertEqual(self.calls_made(), [])

    # breaks-if: a log redirection on mkdir or mv lets an unwritable log file fail the update
    def test_unwritable_log_file_does_not_fail_the_update(self):
        proc = self.run_helper(999999, MONEYMONEY_COSPEND_LOG=str(self.tmp / "missing" / "log.txt"))
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(self.marker(), "0.2.0")
        self.assertEqual(self.result.read_text().strip(), "ok 0.2.0")

    def shim(self, name, script):
        """A fake <name> first on PATH for the helper; returns the env override."""
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir(exist_ok=True)
        path = bin_dir / name
        path.write_text("#!/bin/sh\n" + script)
        path.chmod(0o755)
        return {"PATH": f"{bin_dir}:{os.environ.get('PATH', '')}"}

    def assert_failed_rollback_keeps_old_app(self):
        old = self.stage / "old" / APP
        self.assertEqual((old / "Contents" / "marker").read_text(), "0.1.0")
        text = self.result.read_text()
        self.assertIn("could not be put back", text)
        self.assertIn(str(old), text)
        self.assertFalse(self.lock.exists())
        self.assertEqual(self.calls_made(), [])

    # breaks-if: the failed-rollback branch deletes the stage dir or stops naming where the old app is
    def test_failed_rollback_keeps_the_old_app_and_names_it(self):
        (self.new / "Contents" / "Info.plist").unlink()
        env = self.shim("mv", f'case "$1" in "{self.stage}/old/"*) exit 1;; esac\nexec /bin/mv "$@"\n')
        self.assertEqual(self.run_helper(999999, **env).returncode, 1)
        self.assert_failed_rollback_keeps_old_app()

    # breaks-if: rollback moves the old app into a target that could not be removed and reports success
    def test_rollback_does_not_move_into_a_leftover_target(self):
        (self.new / "Contents" / "Info.plist").unlink()
        env = self.shim("rm", f'[ "$1" = "-rf" ] && [ "$2" = "{self.target}" ] && exit 1\nexec /bin/rm "$@"\n')
        self.assertEqual(self.run_helper(999999, **env).returncode, 1)
        self.assertFalse((self.target / APP).exists())
        self.assert_failed_rollback_keeps_old_app()

    def start_from_app_binary(self, seconds):
        """A process whose command line names <app>/Contents/MacOS/, as the app's own processes do."""
        proc = subprocess.Popen(["/bin/sh", "-c", f"sleep {seconds}; true",
                                 str(self.target / "Contents" / "MacOS" / "x")])
        self.addCleanup(lambda: (proc.kill(), proc.wait()))
        return proc

    # breaks-if: the pgrep check on <app>/Contents/MacOS/ is removed from running()
    def test_waits_for_a_process_running_from_the_app_binary(self):
        app = self.start_from_app_binary(1.5)
        helper = self.run_helper(999999, wait=False)
        time.sleep(0.7)
        self.assertEqual(self.marker(), "0.1.0")
        self.assertIsNone(helper.poll())
        app.wait()
        self.assertEqual(helper.wait(timeout=20), 0)
        self.assertEqual(self.marker(), "0.2.0")

    # breaks-if: a process running from the app binary is ignored once the pid is gone
    def test_gives_up_when_a_process_from_the_app_binary_does_not_quit(self):
        self.start_from_app_binary(30)
        self.assertEqual(self.run_helper(999999, MMC_UPDATE_WAIT="1").returncode, 1)
        self.assertEqual(self.marker(), "0.1.0")
        self.assertIn("did not quit", self.result.read_text())

    # breaks-if: a failing lsregister or open turns the update into a failed result
    def test_failing_lsregister_and_open_do_not_fail_the_update(self):
        for name in ("open", "lsregister"):
            (self.tmp / name).write_text("#!/bin/sh\nexit 1\n")
        self.assertEqual(self.run_helper(999999).returncode, 0)
        self.assertEqual(self.marker(), "0.2.0")
        self.assertEqual(self.result.read_text().strip(), "ok 0.2.0")
        log = (self.tmp / "log.txt").read_text()
        self.assertIn("note: lsregister failed", log)
        self.assertIn("note: could not reopen the app", log)


if __name__ == "__main__":
    unittest.main()
