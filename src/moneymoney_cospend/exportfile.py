"""Read the JSON file the MoneyMoney exporter writes."""

from __future__ import annotations

import json
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import List, Optional

from .errors import ExportFileError

MAX_FILE_BYTES = 50 * 1024 * 1024


@dataclass(frozen=True)
class Transaction:
    id: str
    booking_date: int
    amount: Decimal
    name: str = ""
    purpose: str = ""
    currency: str = ""
    category: str = ""
    comment: str = ""
    booked: bool = True
    account_name: str = ""
    account_iban: str = ""


@dataclass(frozen=True)
class InvalidRow:
    index: int
    reason: str


@dataclass(frozen=True)
class ExportFile:
    transactions: List[Transaction]
    invalid_rows: List[InvalidRow]


def _decode_documents(text: str) -> list:
    """Decode one or more concatenated JSON documents.

    One export normally yields one document. If MoneyMoney ever runs the
    header/tail pair once per account into the same file, the file holds
    several documents back to back; this reads all of them.
    """
    decoder = json.JSONDecoder(parse_float=Decimal)
    docs = []
    pos = 0
    length = len(text)
    while True:
        while pos < length and text[pos] in " \t\r\n":
            pos += 1
        if pos >= length:
            break
        doc, pos = decoder.raw_decode(text, pos)
        docs.append(doc)
    return docs


MAX_EXPONENT = 18  # int() of a Decimal such as 1e999999999 would build a huge integer


def _text(value) -> str:
    return value if isinstance(value, str) else ""


def _parse_row(index: int, row) -> object:
    if not isinstance(row, dict):
        return InvalidRow(index, "row is not an object")
    raw_id = row.get("id")
    if isinstance(raw_id, bool) or not isinstance(raw_id, (int, str, Decimal)) or str(raw_id).strip() == "":
        return InvalidRow(index, "row has no MoneyMoney id")
    if isinstance(raw_id, Decimal):
        if raw_id != raw_id.to_integral_value():
            return InvalidRow(index, f"row id {raw_id} is not a whole number")
        if raw_id.adjusted() > MAX_EXPONENT:
            return InvalidRow(index, f"row id {raw_id} is out of range")
        raw_id = int(raw_id)
    amount = row.get("amount")
    if isinstance(amount, bool) or not isinstance(amount, (int, Decimal, str)):
        return InvalidRow(index, f"row {raw_id} has no amount")
    try:
        amount = Decimal(str(amount))
    except InvalidOperation:
        return InvalidRow(index, f"row {raw_id} has an invalid amount {amount!r}")
    if not amount.is_finite():
        return InvalidRow(index, f"row {raw_id} has an invalid amount {amount}")
    booking = row.get("bookingDate")
    if isinstance(booking, bool) or not isinstance(booking, (int, Decimal)):
        return InvalidRow(index, f"row {raw_id} has no bookingDate")
    if isinstance(booking, Decimal) and booking.adjusted() > MAX_EXPONENT:
        return InvalidRow(index, f"row {raw_id} has an invalid bookingDate")
    booked = row.get("booked", True)
    return Transaction(
        id=str(raw_id).strip(),
        booking_date=int(booking),
        amount=amount,
        name=_text(row.get("name")),
        purpose=_text(row.get("purpose")),
        currency=_text(row.get("currency")),
        category=_text(row.get("category")),
        comment=_text(row.get("comment")),
        booked=booked is not False,
        account_name=_text(row.get("accountName")),
        account_iban=_text(row.get("accountIban")),
    )


def parse_export(text: str, source: str = "export") -> ExportFile:
    try:
        docs = _decode_documents(text)
    except (ValueError, RecursionError) as exc:  # RecursionError: JSON nested thousands of levels deep
        raise ExportFileError(f"{source} is not valid JSON ({exc}). Export it again with the 'Cospend (JSON)' format.") from None
    if not docs:
        raise ExportFileError(f"{source} is empty. Export it again with the 'Cospend (JSON)' format.")
    rows: list = []
    for doc in docs:
        if not isinstance(doc, dict) or not isinstance(doc.get("transactions"), list):
            raise ExportFileError(
                f"{source} is JSON but not a MoneyMoney Cospend export (no 'transactions' list). "
                "Export it again with the 'Cospend (JSON)' format."
            )
        rows.extend(doc["transactions"])
    transactions: List[Transaction] = []
    invalid: List[InvalidRow] = []
    for index, row in enumerate(rows):
        parsed = _parse_row(index, row)
        (invalid if isinstance(parsed, InvalidRow) else transactions).append(parsed)
    return ExportFile(transactions, invalid)


def read_export(path: Path) -> ExportFile:
    try:
        size = path.stat().st_size
        if size > MAX_FILE_BYTES:
            raise ExportFileError(f"{path} is larger than {MAX_FILE_BYTES // (1024 * 1024)} MB. Export fewer transactions.")
        data = path.read_bytes()
    except OSError as exc:
        raise ExportFileError(f"Cannot read {path}: {exc.strerror or exc}") from None
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ExportFileError(f"{path} is not UTF-8 text. Export it again with the 'Cospend (JSON)' format.") from None
    return parse_export(text, source=str(path))


def first_line(text: Optional[str]) -> str:
    for line in (text or "").splitlines():
        line = " ".join(line.split())
        if line:
            return line
    return ""
