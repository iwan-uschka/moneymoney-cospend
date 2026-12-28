"""Shared test helpers: import path, temp environment, fake Cospend server."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

TOKEN = "AbCdEf123456"
PASSWORD = "s3cret pass/word"
MEMBERS = [
    {"id": 1, "name": "Alice", "activated": True, "weight": 1},
    {"id": 2, "name": "Bob", "activated": True, "weight": 1},
    {"id": 3, "name": "Carol", "activated": False, "weight": 1},
    {"id": 4, "name": "Dan", "activated": True, "weight": 1},
]
API_PREFIX = "/ocs/v2.php/apps/cospend/api/v1/public/projects/"


def ocs(data, status=200, message="OK"):
    return {"ocs": {"meta": {"status": "ok" if status == 200 else "failure", "statuscode": status, "message": message}, "data": data}}


TRUNCATED = object()  # body marker: announce 200 bytes, send 6, close (the client sees IncompleteRead)


class FakeCospend:
    """A local HTTP server answering like Cospend's public OCS API.

    ``bill_responses`` is a list consumed per POST: each entry is None (normal
    success), an int status code, ("raw", status, body_text), ("redirect", status,
    location) or ("sleep", seconds). A body of ``TRUNCATED`` cuts the answer short.
    """

    def __init__(self, token=TOKEN, password=PASSWORD, members=None):
        self.token = token
        self.password = password
        self.members = members if members is not None else MEMBERS
        self.project_response = None  # override for GET: (status, body_text)
        self.project_redirect = None  # GET answers 302 with this Location
        self.project_delay = 0.0
        self.bill_responses = []
        self.bills = []  # successfully created bill bodies
        self.requests = []  # (method, path, headers, body)
        self.next_bill_id = 100
        self.lock = threading.Lock()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, status, body, location=None):
                if body is TRUNCATED:
                    data = b'{"ocs"'
                    announced = 200
                    self.close_connection = True
                else:
                    text = body if isinstance(body, str) else json.dumps(body)
                    data = text.encode("utf-8")
                    announced = len(data)
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                if location is not None:
                    self.send_header("Location", location)
                self.send_header("Content-Length", str(announced))
                self.end_headers()
                try:
                    self.wfile.write(data)
                except OSError:
                    pass

            def _auth(self):
                if not self.path.startswith(API_PREFIX):
                    self._send(404, "<html>not found</html>")
                    return None
                parts = self.path[len(API_PREFIX):].split("/")
                token, password = parts[0], unquote(parts[1]) if len(parts) > 1 else ""
                if token != fake.token:
                    self._send(401, {"message": "Project not found"})
                    return None
                expected = fake.password or "nopass"
                if fake.password and password != expected:
                    self._send(401, {"message": "Project password is invalid"})
                    return None
                return parts[2:]

            def do_GET(self):
                with fake.lock:
                    fake.requests.append(("GET", self.path, dict(self.headers), b""))
                if fake.project_delay:
                    time.sleep(fake.project_delay)
                if fake.project_redirect is not None:
                    self._send(302, "", location=fake.project_redirect)
                    return
                if fake.project_response is not None:
                    status, text = fake.project_response
                    self._send(status, text)
                    return
                rest = self._auth()
                if rest is None:
                    return
                if rest not in ([], [""]):
                    self._send(404, {"message": "no route"})
                    return
                self._send(200, ocs({
                    "id": "wg-kasse", "name": "WG Kasse",
                    "members": fake.members,
                    "active_members": [m for m in fake.members if m["activated"]],
                    "categories": {"5": {"id": 5, "name": "Groceries"}},
                    "paymentmodes": {"7": {"id": 7, "name": "Card"}},
                }))

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length)
                with fake.lock:
                    fake.requests.append(("POST", self.path, dict(self.headers), body))
                rest = self._auth()
                if rest is None:
                    return
                if rest != ["bills"]:
                    self._send(404, {"message": "no route"})
                    return
                with fake.lock:
                    action = fake.bill_responses.pop(0) if fake.bill_responses else None
                if isinstance(action, tuple) and action[0] == "sleep":
                    time.sleep(action[1])
                    action = None
                if isinstance(action, tuple) and action[0] == "raw":
                    self._send(action[1], action[2])
                    return
                if isinstance(action, tuple) and action[0] == "redirect":
                    self._send(action[1], "", location=action[2])
                    return
                if isinstance(action, int):
                    self._send(action, ocs({"error": "simulated failure"}, status=action))
                    return
                try:
                    payload = json.loads(body)
                    if not isinstance(payload, dict):
                        raise ValueError("not an object")
                except ValueError:
                    self._send(400, ocs({"error": "invalid JSON body"}, status=400))
                    return
                for required in ("amount", "payer", "payedFor", "timestamp"):
                    if payload.get(required) in (None, ""):
                        self._send(400, ocs({"error": f"{required} is required"}, status=400))
                        return
                with fake.lock:
                    fake.next_bill_id += 1
                    bill_id = fake.next_bill_id
                    fake.bills.append(payload)
                self._send(200, ocs(bill_id))

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)

    @property
    def base(self):
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    @property
    def share_link(self):
        return f"{self.base}/index.php/apps/cospend/s/{self.token}"

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()


class FakeSecurity:
    """Puts tests/fake_security.py first on PATH as `security`, with its own item store."""

    def __init__(self, tmp: Path):
        self.bin = tmp / "fakebin"
        self.bin.mkdir(exist_ok=True)
        self.db = tmp / "keychain.json"
        self.log = tmp / "security-calls.jsonl"
        wrapper = self.bin / "security"
        wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{ROOT / "tests" / "fake_security.py"}" "$@"\n')
        wrapper.chmod(0o755)
        # A fake osascript too, so no test can open a real dialog.
        self.osa_answers = tmp / "osa-answers.json"
        self.osa_log = tmp / "osa-calls.jsonl"
        osa = self.bin / "osascript"
        osa.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{ROOT / "tests" / "fake_osascript.py"}" "$@"\n')
        osa.chmod(0o755)
        # And a fake `open`, so "Show files" never opens Finder windows during tests.
        self.open_log = tmp / "open-calls.txt"
        opener = self.bin / "open"
        opener.write_text(f'#!/bin/sh\necho "$@" >> "{self.open_log}"\n')
        opener.chmod(0o755)
        self.env = {"PATH": f"{self.bin}{os.pathsep}{os.environ.get('PATH', '')}",
                    "FAKE_SECURITY_DB": str(self.db), "FAKE_SECURITY_LOG": str(self.log),
                    "FAKE_SECURITY_MODE": "", "FAKE_OSA_ANSWERS": str(self.osa_answers),
                    "FAKE_OSA_LOG": str(self.osa_log), "FAKE_WIZARD_LOG": str(tmp / "wizard-calls.jsonl"),
                    "FAKE_WIZARD_ACTIONS": str(tmp / "wizard-actions.json")}
        self.wizard_log = tmp / "wizard-calls.jsonl"
        self.wizard_actions = tmp / "wizard-actions.json"

    def items(self) -> dict:
        return json.loads(self.db.read_text()) if self.db.exists() else {}

    def put(self, account: str, value: str) -> None:
        items = self.items()
        items[f"moneymoney-cospend|{account}"] = value
        self.db.write_text(json.dumps(items))

    def calls(self, log=None) -> list:
        log = log or self.log
        if not log.exists():
            return []
        return [json.loads(line) for line in log.read_text().splitlines()]

    def script_dialogs(self, answers: list) -> None:
        """Queue fake osascript answers: str = stdout, None = cancel, dict = raw entry."""
        entries = []
        for a in answers:
            if a is None:
                entries.append({"rc": 1, "err": "execution error: User canceled. (-128)"})
            elif isinstance(a, str):
                entries.append({"out": a + "\n"})
            else:
                entries.append(a)
        self.osa_answers.write_text(json.dumps(entries))

    def dialog_calls(self) -> list:
        return self.calls(self.osa_log)

    def script_window(self, actions: list) -> None:
        """Queue actions for the fake setup window (see tests/fake_osascript.py)."""
        self.wizard_actions.write_text(json.dumps(actions))

    def window_commands(self) -> list:
        """Every command Python sent to the fake window; the first entry is {"argv": [...]}."""
        return self.calls(self.wizard_log)


ENV_KEYS = ("MONEYMONEY_COSPEND_CONFIG", "MONEYMONEY_COSPEND_STATE", "MONEYMONEY_COSPEND_LOG",
            "MMC_EXTENSIONS_DIR", "MMC_BUNDLED_EXTENSION",
            "PATH", "FAKE_SECURITY_DB", "FAKE_SECURITY_LOG", "FAKE_SECURITY_MODE",
            "FAKE_OSA_ANSWERS", "FAKE_OSA_LOG", "FAKE_WIZARD_LOG", "FAKE_WIZARD_ACTIONS",
            "MONEYMONEY_COSPEND_UPDATE_KEY", "MONEYMONEY_COSPEND_UPDATE_URL", "MONEYMONEY_COSPEND_APP_PATH",
            "MONEYMONEY_COSPEND_TEST_ALLOW_HTTP")


class TempEnv(unittest.TestCase):
    """Test base: config, state, log, Extensions folder and Keychain (a fake `security`) in a temp dir."""

    def setUp(self):
        # Cleanups, not tearDown: unittest skips tearDown when setUp raises, which would leak the
        # environment changes and the temp dir into the next test.
        self._env = {k: os.environ.get(k) for k in ENV_KEYS}
        self.addCleanup(self._restore_env)
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.config_path = self.tmp / "config.ini"
        self.state_path = self.tmp / "state" / "sent.json"
        self.log_path = self.tmp / "logs" / "moneymoney-cospend.log"
        self.extensions = self.tmp / "Extensions"
        self.security = FakeSecurity(self.tmp)
        os.environ.update(self.security.env)
        os.environ["MONEYMONEY_COSPEND_CONFIG"] = str(self.config_path)
        os.environ["MONEYMONEY_COSPEND_STATE"] = str(self.state_path)
        os.environ["MONEYMONEY_COSPEND_LOG"] = str(self.log_path)
        os.environ["MMC_EXTENSIONS_DIR"] = str(self.extensions)
        os.environ.pop("MMC_BUNDLED_EXTENSION", None)
        # No test may reach the real update server: without a key the updater is off, and the
        # feed URL points at a closed local port in case a test sets a key.
        os.environ["MONEYMONEY_COSPEND_UPDATE_KEY"] = str(self.tmp / "no-update-key.pem")
        os.environ["MONEYMONEY_COSPEND_UPDATE_URL"] = "https://127.0.0.1:9/appcast.xml"
        os.environ.pop("MONEYMONEY_COSPEND_APP_PATH", None)
        os.environ.pop("MONEYMONEY_COSPEND_TEST_ALLOW_HTTP", None)

    def _restore_env(self):
        for key, value in self._env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def write_config(self, share_link, password=PASSWORD, payer="Alice", extra="", mode=0o600, legacy=False):
        """Settings file; the password goes into the fake Keychain unless legacy=True (plain-text INI key)."""
        from moneymoney_cospend.config import parse_share_link
        from moneymoney_cospend.keychain import account_for, encode_value
        cospend = f"share_link = {share_link}\npayer = {payer}\n"
        if password and legacy:
            cospend += f"link_password = {password}\n"
        elif password:
            server, token = parse_share_link(share_link)
            self.security.put(account_for(server, token), encode_value(password))
            cospend += "password_in_keychain = true\n"
        self.config_path.write_text(f"[cospend]\n{cospend}[import]\ntimeout = 2\n{extra}\n", encoding="utf-8")
        os.chmod(self.config_path, mode)
        return self.config_path

    def raw_config(self, text, mode=0o600):
        self.config_path.write_text(text, encoding="utf-8")
        os.chmod(self.config_path, mode)
        return self.config_path

    def write_export(self, rows, name="export.json"):
        path = self.tmp / name
        path.write_text(json.dumps({"exportedAt": "2026-12-02T10:00:00Z", "transactions": rows}), encoding="utf-8")
        return path


def row(mm_id=1, amount="-12.34", name="REWE", purpose="Einkauf", booked=True, booking=1764633600, comment=""):
    return {
        "id": mm_id, "accountName": "Giro", "accountIban": "DE00", "bookingDate": booking,
        "name": name, "purpose": purpose, "amount": amount if not isinstance(amount, str) else float(amount),
        "currency": "EUR", "category": "", "comment": comment, "booked": booked,
    }
