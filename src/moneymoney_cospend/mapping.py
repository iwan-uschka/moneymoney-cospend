"""Turn MoneyMoney transactions into Cospend bill payloads."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import List, Optional

from .errors import PayerError
from .exportfile import Transaction, first_line

WHAT_MAX = 100
FALLBACK_WHAT = "MoneyMoney transaction"
TAG_PREFIX = "moneymoney-id:"


@dataclass(frozen=True)
class Member:
    id: int
    name: str
    activated: bool


@dataclass(frozen=True)
class Participants:
    payer_id: int
    payed_for: str  # comma-separated active member ids


def resolve_participants(members: List[Member], payer_name: str) -> Participants:
    """Find the payer by name (case-insensitive) and collect all active members."""
    wanted = payer_name.strip().casefold()
    matches = [m for m in members if m.name.strip().casefold() == wanted]
    active = [m for m in members if m.activated]
    valid = ", ".join(sorted(m.name for m in active)) or "(none)"
    if not matches:
        raise PayerError(f"payer {payer_name!r} is not a member of the Cospend project. Active members: {valid}")
    if len(matches) > 1:
        raise PayerError(f"payer {payer_name!r} matches {len(matches)} members. Rename one of them in Cospend.")
    if not active:
        raise PayerError("The Cospend project has no active members to split bills between.")
    return Participants(
        payer_id=matches[0].id,
        payed_for=",".join(str(m.id) for m in sorted(active, key=lambda m: m.id)),
    )


def bill_what(tx: Transaction) -> str:
    """Counterparty name, plus the first purpose line when it adds something."""
    name = " ".join(tx.name.split())
    line = first_line(tx.purpose)
    if name and line and line.casefold() not in name.casefold():
        what = f"{name} - {line}"
    else:
        what = name or line or FALLBACK_WHAT
    if len(what) > WHAT_MAX:
        what = what[: WHAT_MAX - 1].rstrip() + "…"
    return what


def bill_amount(tx: Transaction) -> Decimal:
    """Money going out (negative in MoneyMoney) is a positive bill; money coming in a negative one."""
    return -tx.amount


def bill_comment(tx: Transaction) -> str:
    tag = f"{TAG_PREFIX}{tx.id}"
    note = tx.comment.strip()
    return f"{tag}\n{note}" if note else tag


def build_bill(
    tx: Transaction,
    participants: Participants,
    category_id: Optional[int] = None,
    payment_mode_id: Optional[int] = None,
) -> dict:
    bill = {
        "what": bill_what(tx),
        "amount": bill_amount(tx),
        "payer": participants.payer_id,
        "payedFor": participants.payed_for,
        "timestamp": tx.booking_date,
        "comment": bill_comment(tx),
        "repeat": "n",
    }
    if category_id is not None:
        bill["categoryId"] = category_id
    if payment_mode_id is not None:
        bill["paymentModeId"] = payment_mode_id
    return bill
