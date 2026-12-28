"""Minimal client for Cospend's public OCS API (share link token + optional link password)."""

from __future__ import annotations

import http.client
import json
import socket
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Dict, List, Optional
from urllib.parse import quote, urlsplit

from . import __version__
from .errors import BillError, CospendError
from .mapping import Member

API_PATH = "/ocs/v2.php/apps/cospend/api/v1/public/projects/{token}/{password}"
ACCESS_HINT = (
    "Check the share link and its password: open the MoneyMoney Cospend app to run the setup again. "
    "The share link needs access level 'Participant' or higher."
)


@dataclass
class ProjectInfo:
    id: str
    name: str
    members: List[Member]
    categories: Dict[int, str] = field(default_factory=dict)
    payment_modes: Dict[int, str] = field(default_factory=dict)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse redirects: a followed 301/302 turns a POST into a GET and sends the token on."""

    def redirect_request(self, *args, **kwargs):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def mask(text: str, secrets) -> str:
    """Replace every secret (and its URL-encoded form) with ***."""
    for secret in sorted((s for s in secrets if s), key=len, reverse=True):
        for variant in {secret, quote(secret, safe="")}:
            text = text.replace(variant, "***")
    return text


def encode_json(payload: dict) -> bytes:
    """JSON-encode a flat dict, writing Decimal values as exact JSON numbers."""
    parts = []
    for key, value in payload.items():
        if isinstance(value, Decimal):
            encoded = format(value, "f")
        else:
            encoded = json.dumps(value, ensure_ascii=False)
        parts.append(f"{json.dumps(key)}:{encoded}")
    return ("{" + ",".join(parts) + "}").encode("utf-8")


def _unwrap(body):
    """Return (data, message) from an OCS envelope or a plain JSON body."""
    if isinstance(body, dict) and isinstance(body.get("ocs"), dict):
        ocs = body["ocs"]
        data = ocs.get("data")
        meta = ocs.get("meta") if isinstance(ocs.get("meta"), dict) else {}
        message = meta.get("message") or ""
        if isinstance(data, dict):
            message = data.get("error") or data.get("message") or message
        return data, str(message)
    if isinstance(body, dict):
        return body, str(body.get("error") or body.get("message") or "")
    return body, ""


class CospendClient:
    def __init__(self, server: str, token: str, password: str, timeout: float = 30.0):
        self.server = server.rstrip("/")
        self.token = token
        self.password = password
        self.timeout = timeout
        self.base_url = self.server + API_PATH.format(
            token=quote(token, safe=""), password=quote(password, safe="")
        )
        self.host = urlsplit(self.server).netloc

    @property
    def secrets(self) -> list:
        return [self.token, self.password]

    def _request(self, method: str, path: str, payload: Optional[dict] = None):
        """Return (status, parsed JSON or None, raw text). Raises CospendError on transport failure."""
        data = encode_json(payload) if payload is not None else None
        req = urllib.request.Request(self.base_url + path, data=data, method=method)
        req.add_header("OCS-APIRequest", "true")
        req.add_header("Accept", "application/json")
        req.add_header("User-Agent", f"moneymoney-cospend/{__version__}")
        if data is not None:
            req.add_header("Content-Type", "application/json; charset=utf-8")
        try:
            with _OPENER.open(req, timeout=self.timeout) as resp:
                status, raw = resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            status = exc.code
            try:
                raw = exc.read()
            except (OSError, http.client.HTTPException):
                raw = b""
        except (socket.timeout, TimeoutError):
            raise CospendError(f"{self.host} did not answer within {self.timeout:g} seconds.") from None
        except urllib.error.URLError as exc:
            reason = exc.reason
            if isinstance(reason, (socket.timeout, TimeoutError)):
                raise CospendError(f"{self.host} did not answer within {self.timeout:g} seconds.") from None
            raise CospendError(
                mask(f"Cannot reach {self.host}: {getattr(reason, 'strerror', None) or reason}. "
                     "Check the server address and your internet connection.", self.secrets)
            ) from None
        except (OSError, ValueError, http.client.HTTPException) as exc:
            raise CospendError(mask(f"Cannot reach {self.host}: {exc}", self.secrets)) from None
        if 300 <= status < 400:
            raise CospendError(
                f"{self.host} redirected the request (HTTP {status}). "
                "Use the final https:// share link that the browser shows."
            )
        text = raw.decode("utf-8", errors="replace")
        try:
            body = json.loads(text) if text.strip() else None
        except ValueError:
            body = None
        return status, body, text

    def get_project(self) -> ProjectInfo:
        status, body, text = self._request("GET", "")
        data, message = _unwrap(body)
        if status in (401, 403):
            detail = f" ({message})" if message else ""
            raise CospendError(mask(f"{self.host} rejected the share link{detail}. {ACCESS_HINT}", self.secrets))
        if status == 404:
            raise CospendError(
                f"{self.host} has no Cospend project at this share link (HTTP 404). "
                "Check that Cospend is installed and the share link is complete."
            )
        if status != 200:
            detail = message or text.strip()[:200]
            raise CospendError(mask(f"{self.host} answered HTTP {status} when loading the project. {detail}".strip(), self.secrets))
        if not isinstance(data, dict) or not isinstance(data.get("members"), list):
            raise CospendError(f"{self.host} sent an unexpected answer (no member list). Is this a Cospend share link?")
        members = []
        for m in data["members"]:
            try:
                members.append(Member(id=int(m["id"]), name=str(m["name"]), activated=bool(m.get("activated", True))))
            except (KeyError, TypeError, ValueError):
                raise CospendError(f"{self.host} sent a member entry without id or name.") from None
        return ProjectInfo(
            id=str(data.get("id", "")),
            name=str(data.get("name", "")),
            members=members,
            categories=_named(data.get("categories")),
            payment_modes=_named(data.get("paymentmodes")),
        )

    def create_bill(self, bill: dict) -> int:
        """Create one bill and return its id.

        Raises BillError for a failure of this row only, and CospendError
        when the server refuses bill creation as such (HTTP 401/403), since
        every further row would fail the same way.
        """
        try:
            status, body, text = self._request("POST", "/bills", bill)
        except CospendError as exc:
            raise BillError(f"{exc} The bill may or may not exist in Cospend; check before sending again.") from None
        data, message = _unwrap(body)
        if status in (401, 403):
            raise CospendError(mask(f"{self.host} refused to create bills (HTTP {status}{', ' + message if message else ''}). {ACCESS_HINT}", self.secrets))
        if status != 200:
            detail = message or text.strip()[:200]
            raise BillError(mask(f"{self.host} answered HTTP {status}: {detail}".rstrip(": "), self.secrets))
        if isinstance(data, bool) or not isinstance(data, int):
            raise BillError(
                f"{self.host} answered HTTP 200 without a bill id. The bill may or may not exist in Cospend; "
                "check before sending again."
            )
        return data


def _named(entries) -> Dict[int, str]:
    """Map id -> name for Cospend's categories / payment modes (a dict keyed by id, or a list)."""
    result: Dict[int, str] = {}
    items = entries.values() if isinstance(entries, dict) else entries if isinstance(entries, list) else []
    for item in items:
        if isinstance(item, dict) and "id" in item:
            try:
                result[int(item["id"])] = str(item.get("name", ""))
            except (TypeError, ValueError):
                continue
    return result
