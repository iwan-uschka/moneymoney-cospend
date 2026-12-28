"""The Cospend HTTP client against a local fake server."""

from __future__ import annotations

import json
import socket
import unittest
from decimal import Decimal

import support  # noqa: F401  (sets sys.path)
from support import PASSWORD, TOKEN, TRUNCATED, FakeCospend, ocs
from moneymoney_cospend.cospend import CospendClient, _named, mask
from moneymoney_cospend.errors import BillError, CospendError

BILL = {"what": "REWE", "amount": Decimal("12.34"), "payer": 1, "payedFor": "1,2,4", "timestamp": 1764633600,
        "comment": "moneymoney-id:1", "repeat": "n"}


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class ClientTest(unittest.TestCase):
    def setUp(self):
        self.fake = FakeCospend().__enter__()
        self.addCleanup(self.fake.__exit__)

    def client(self, token=TOKEN, password=PASSWORD, timeout=2.0, server=None):
        return CospendClient(server or self.fake.base, token, password, timeout=timeout)

    def assert_no_secret(self, text):
        for secret in (PASSWORD, TOKEN, "s3cret"):
            self.assertNotIn(secret, text)

    def test_get_project_parses_members_categories_payment_modes(self):
        project = self.client().get_project()
        self.assertEqual((project.id, project.name), ("wg-kasse", "WG Kasse"))
        self.assertEqual([(m.id, m.name, m.activated) for m in project.members],
                         [(1, "Alice", True), (2, "Bob", True), (3, "Carol", False), (4, "Dan", True)])
        self.assertEqual((project.categories, project.payment_modes), ({5: "Groceries"}, {7: "Card"}))
        _, path, headers, _ = self.fake.requests[0]
        self.assertEqual(path, f"/ocs/v2.php/apps/cospend/api/v1/public/projects/{TOKEN}/s3cret%20pass%2Fword")
        self.assertEqual({k.lower(): v for k, v in headers.items()}.get("ocs-apirequest"), "true")

    def test_create_bill_sends_json_and_returns_id(self):
        self.assertEqual(self.client().create_bill(BILL), 101)
        _, path, headers, body = self.fake.requests[-1]
        self.assertTrue(path.endswith("/bills"))
        self.assertTrue(headers["Content-Type"].startswith("application/json"))
        self.assertIn(b'"amount":12.34,', body)
        self.assertEqual(json.loads(body)["payedFor"], "1,2,4")

    def test_no_password_uses_nopass_placeholder(self):
        self.fake.password = ""
        self.assertEqual(self.client(password="nopass").get_project().name, "WG Kasse")
        self.assertTrue(self.fake.requests[0][1].endswith(f"/{TOKEN}/nopass"))

    # breaks-if: _named drops the list form, or lets an entry with a non-numeric or missing id crash get_project
    def test_named_entries_accept_lists_and_skip_malformed_ones(self):
        entries = [{"id": 5, "name": "Groceries"}, {"id": "x", "name": "Bad id"}, {"name": "No id"},
                   {"id": "6", "name": "Rent"}, "not a dict", {"id": None}]
        self.assertEqual(_named(entries), {5: "Groceries", 6: "Rent"})
        self.assertEqual(_named({"7": {"id": 7, "name": "Card"}, "8": {"id": "y"}}), {7: "Card"})
        self.assertEqual((_named(None), _named("text"), _named(3)), ({}, {}, {}))

    # breaks-if: get_project treats a 401 for an unknown token as success or hides the server message
    def test_unknown_token_401(self):
        with self.assertRaisesRegex(CospendError, r"rejected the share link \(Project not found\).*Participant") as cm:
            self.client(token="WrongToken1").get_project()
        self.assert_no_secret(str(cm.exception))

    # breaks-if: the wrong-password 401 is not reported as a share link rejection (the generic HTTP branch shows the same text)
    def test_wrong_password_401(self):
        with self.assertRaisesRegex(CospendError, r"rejected the share link \(Project password is invalid\)") as cm:
            self.client(password="wrong-" + PASSWORD).get_project()
        self.assert_no_secret(str(cm.exception))

    # breaks-if: mask() is dropped from the 401 error text, so a server message that echoes the secrets reaches the user
    def test_server_message_echoing_secrets_is_masked(self):
        self.fake.project_response = (401, {"message": f"bad {PASSWORD} / s3cret%20pass%2Fword / {TOKEN}"})
        with self.assertRaises(CospendError) as cm:
            self.client().get_project()
        self.assert_no_secret(str(cm.exception))
        self.assertIn("***", str(cm.exception))

    # breaks-if: mask() is dropped from the bill error text, so a 500 body that echoes the secrets reaches the user
    def test_bill_error_echoing_secrets_is_masked(self):
        self.fake.bill_responses = [("raw", 500, f"boom {TOKEN} {PASSWORD}")]
        with self.assertRaises(BillError) as cm:
            self.client().create_bill(BILL)
        self.assert_no_secret(str(cm.exception))
        self.assertIn("***", str(cm.exception))

    # breaks-if: 403 is no longer mapped to a share link error
    def test_403(self):
        self.fake.project_response = (403, {"message": "Insufficient access level"})
        with self.assertRaisesRegex(CospendError, "rejected the share link.*Insufficient access level"):
            self.client().get_project()

    # breaks-if: a 404 (no Cospend, wrong path) is reported as a generic error
    def test_404(self):
        self.fake.project_response = (404, "<html>Not Found</html>")
        with self.assertRaisesRegex(CospendError, "no Cospend project at this share link"):
            self.client().get_project()

    # breaks-if: a 5xx on the project request is ignored
    def test_500_on_project(self):
        self.fake.project_response = (500, "Internal Server Error")
        with self.assertRaisesRegex(CospendError, "HTTP 500 when loading the project"):
            self.client().get_project()

    # breaks-if: a 200 HTML page (captive portal, login page) is accepted as a project
    def test_malformed_project_response(self):
        for body in ("<html>login</html>", json.dumps(ocs({"name": "x"})), json.dumps(ocs({"members": [{"name": "no id"}]}))):
            self.fake.project_response = (200, body)
            with self.assertRaises(CospendError, msg=body):
                self.client().get_project()

    # breaks-if: connection errors escape as URLError tracebacks
    def test_connection_refused(self):
        client = self.client(server=f"http://127.0.0.1:{free_port()}")
        with self.assertRaisesRegex(CospendError, r"Cannot reach 127\.0\.0\.1:\d+") as cm:
            client.get_project()
        self.assert_no_secret(str(cm.exception))

    # breaks-if: the timeout argument is not passed to urlopen (the call would hang)
    def test_timeout(self):
        self.fake.project_delay = 1.5
        with self.assertRaisesRegex(CospendError, "did not answer within 0.3 seconds"):
            self.client(timeout=0.3).get_project()

    # breaks-if: create_bill accepts a 500 as success
    def test_bill_500(self):
        self.fake.bill_responses = [500]
        with self.assertRaisesRegex(BillError, "HTTP 500: simulated failure"):
            self.client().create_bill(BILL)

    # breaks-if: Cospend's 400 error text is dropped from the message
    def test_bill_400_shows_cospend_error(self):
        with self.assertRaisesRegex(BillError, "HTTP 400: amount is required"):
            self.client().create_bill(dict(BILL, amount=None))

    # breaks-if: a 401 or 403 on bill creation (viewer-only link) only fails one row instead of stopping the run
    def test_bill_401_and_403_stop_the_run(self):
        for status in (401, 403):
            self.fake.bill_responses = [("raw", status, json.dumps({"message": "Insufficient access level"}))]
            with self.subTest(status=status), self.assertRaisesRegex(
                    CospendError, "refused to create bills.*Insufficient access level.*Participant") as cm:
                self.client().create_bill(BILL)
            self.assert_no_secret(str(cm.exception))

    # breaks-if: a 200 without a bill id is counted as created (and recorded as sent)
    def test_bill_200_without_id(self):
        for body in ("OK", json.dumps(ocs({"id": 5})), json.dumps(ocs(True))):
            self.fake.bill_responses = [("raw", 200, body)]
            with self.assertRaisesRegex(BillError, "without a bill id.*may or may not exist", msg=body):
                self.client().create_bill(BILL)

    # breaks-if: a timeout on POST is raised as CospendError (aborting the run) instead of a row failure
    def test_bill_timeout_is_row_failure(self):
        self.fake.bill_responses = [("sleep", 1.5)]
        with self.assertRaisesRegex(BillError, "did not answer.*may or may not exist"):
            self.client(timeout=0.3).create_bill(BILL)

    # breaks-if: a redirect on GET is followed (the token and password travel to the new location)
    def test_redirect_on_project_is_not_followed(self):
        self.fake.project_redirect = "/elsewhere"
        with self.assertRaisesRegex(CospendError, "redirected the request \\(HTTP 302\\)"):
            self.client().get_project()
        self.assertEqual(len(self.fake.requests), 1)

    # breaks-if: a redirect on POST is followed (urllib re-sends it as a GET and the bill is never created)
    def test_redirect_on_bill_is_a_row_failure_without_following(self):
        self.fake.bill_responses = [("redirect", 302, "/elsewhere")]
        with self.assertRaisesRegex(BillError, "redirected the request"):
            self.client().create_bill(BILL)
        self.assertEqual([r[0] for r in self.fake.requests], ["POST"])

    # breaks-if: http.client.HTTPException is not mapped to CospendError (a cut-off answer escapes as a traceback)
    def test_truncated_answer_is_a_cospend_error(self):
        self.fake.project_response = (200, TRUNCATED)
        with self.assertRaisesRegex(CospendError, "Cannot reach"):
            self.client().get_project()

    # breaks-if: a cut-off answer to a bill POST escapes as a raw exception instead of a row failure
    def test_truncated_bill_answer_is_a_row_failure(self):
        self.fake.bill_responses = [("raw", 200, TRUNCATED)]
        with self.assertRaisesRegex(BillError, "may or may not exist"):
            self.client().create_bill(BILL)

    # breaks-if: get_project drops the raw answer text when the server sends no JSON message
    def test_project_error_without_json_shows_raw_text(self):
        self.fake.project_response = (502, "upstream proxy failed")
        with self.assertRaisesRegex(CospendError, "HTTP 502 when loading the project. upstream proxy failed"):
            self.client().get_project()

    # breaks-if: the fake server crashes its handler on a body that is not a JSON object (the client sees a reset)
    def test_fake_server_answers_400_to_a_malformed_body(self):
        import urllib.error
        import urllib.request
        for body in (b"not json", b"[1]", b""):
            req = urllib.request.Request(self.client().base_url + "/bills", data=body, method="POST")
            with self.subTest(body=body), self.assertRaises(urllib.error.HTTPError) as cm:
                urllib.request.urlopen(req, timeout=2)
            self.assertEqual(cm.exception.code, 400)

    # breaks-if: mask() stops replacing the URL-encoded form of a secret, or starts treating "" / None as a secret
    def test_mask_replaces_plain_and_url_encoded_secrets(self):
        text = f"x {PASSWORD} y s3cret%20pass%2Fword z {TOKEN}"
        self.assertEqual(mask(text, [TOKEN, PASSWORD]), "x *** y *** z ***")
        self.assertEqual(mask("abc", ["", None]), "abc")


if __name__ == "__main__":
    unittest.main()
