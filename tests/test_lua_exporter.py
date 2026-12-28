"""Run the MoneyMoney export extension in a stand-alone Lua with a fake MoneyMoney host.

Skipped when no `lua` or `luajit` binary is on PATH.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

import support

EXPORTER = support.ROOT / "exporter" / "MoneyMoney-Cospend.lua"
LUA = shutil.which("lua") or shutil.which("luajit")
SPLIT = b"\n---SPLIT---\n"  # printed between two exports of one Lua session


def lua_str(value: str) -> str:
    """A Lua string literal with every byte escaped, so any content survives."""
    return '"' + "".join(f"\\{b}" for b in value.encode("utf-8")) + '"'


def lua_value(value) -> str:
    if value is None:
        return "nil"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, str) and value.startswith("lua:"):
        return value[4:]
    return lua_str(value)


def lua_table(fields: dict) -> str:
    return "{" + ", ".join(f"{k} = {lua_value(v)}" for k, v in fields.items()) + "}"


def tx(mm_id=1, **kw):
    base = {"id": mm_id, "name": "REWE", "purpose": "Einkauf", "amount": -12.34, "currency": "EUR",
            "bookingDate": 1764633600, "valueDate": 1764633600, "booked": True, "category": "Lebensmittel",
            "comment": ""}
    base.update(kw)
    return base


@unittest.skipUnless(LUA, "no lua or luajit binary on PATH; exporter not executed (see exporter/MoneyMoney-Cospend.lua)")
class LuaExporterTest(unittest.TestCase):
    def run_session(self, sessions, account=None):
        """Run the exports in ONE Lua process, so state survives from one export to the next.

        sessions: one entry per export; each is a list of lists of transaction dicts, one
        WriteTransactions call per inner list. Sets self.meta and self.raw (stdout of all exports).
        """
        if account is None:
            account = {"name": "Girokonto", "iban": "DE02120300000000202051"}
        lines = [
            "function Exporter(t) EXPORTER = t end",
            "MM = {productName = 'MoneyMoney', productVersion = '2.4'}",
            f"dofile({lua_str(str(EXPORTER))})",
            f"local account = {lua_table(account)}",
        ]
        for number, days in enumerate(sessions):
            if number:
                lines.append(f"io.write({lua_str(SPLIT.decode())})")
            count = sum(len(d) for d in days)
            lines.append(f"assert(WriteHeader(account, 0, 0, {count}) == nil)")
            for day in days:
                lines.append(f"assert(WriteTransactions(account, {{{', '.join(lua_table(t) for t in day)}}}) == nil)")
            lines.append("assert(WriteTail(account) == nil)")
        lines.append("io.stderr:write(EXPORTER.bundleIdentifier, '|', EXPORTER.fileExtension, '|', tostring(EXPORTER.version))")
        with tempfile.TemporaryDirectory() as d:
            script = Path(d) / "harness.lua"
            script.write_text("\n".join(lines), encoding="utf-8")
            proc = subprocess.run([LUA, str(script)], capture_output=True, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
        self.meta = proc.stderr.decode()
        self.raw = proc.stdout
        return [json.loads(part.decode("utf-8"), parse_float=Decimal) for part in proc.stdout.split(SPLIT)]

    def run_export(self, days, account=None):
        """One export in a fresh Lua process; days as in run_session. Returns the parsed document."""
        (doc,) = self.run_session([days], account)
        return doc

    # breaks-if: the exporter's version in the source and the version MoneyMoney would load drift apart
    def test_exporter_declares_bundle_id_extension_and_version(self):
        self.run_export([])
        bundle, extension, version = self.meta.split("|")
        self.assertEqual((bundle, extension), ("com.creativytool.moneymoney-cospend", "mmcospend"))
        declared = re.search(r"\bversion\s*=\s*([0-9.]+)", EXPORTER.read_text(encoding="utf-8")).group(1)
        self.assertEqual(Decimal(version), Decimal(declared))  # Lua prints 1.10 as 1.1

    def test_zero_transactions_is_valid_json(self):
        doc = self.run_export([])
        self.assertEqual(doc["transactions"], [])
        self.assertRegex(doc["exportedAt"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")

    def test_one_transaction_has_all_fields(self):
        (t,) = self.run_export([[tx(4711)]])["transactions"]
        self.assertEqual(t, {
            "id": 4711, "accountName": "Girokonto", "accountIban": "DE02120300000000202051",
            "bookingDate": 1764633600, "valueDate": 1764633600, "name": "REWE", "purpose": "Einkauf",
            "amount": Decimal("-12.34"), "currency": "EUR", "category": "Lebensmittel", "comment": "",
            "booked": True,
        })

    def test_many_transactions_over_several_days(self):
        days = [[tx(i * 10 + j) for j in range(3)] for i in range(4)] + [[]] + [[tx(99)]]
        ids = [t["id"] for t in self.run_export(days)["transactions"]]
        self.assertEqual(ids, [0, 1, 2, 10, 11, 12, 20, 21, 22, 30, 31, 32, 99])

    # breaks-if: WriteHeader no longer resets rowsWritten
    def test_two_exports_in_one_session_reset_the_comma_state(self):
        # MoneyMoney keeps the script loaded; a second export must not start with a comma.
        first, second = self.run_session([[[tx(1)]], [[tx(2)]]])
        self.assertEqual([t["id"] for t in first["transactions"]], [1])
        self.assertEqual([t["id"] for t in second["transactions"]], [2])

    # breaks-if: jsonString stops escaping quotes, backslashes or control characters
    def test_tricky_strings_round_trip(self):
        tricky = {
            "name": 'He said "hi" \\o/',
            "purpose": "line1\nline2\r\n\ttabbed\x01\x1f\x7f end",
            "comment": "Umlaute äöü ß, emoji 🍕, CJK 漢字, RTL שלום",
            "category": "Haushalt\\Lebensmittel",
        }
        (t,) = self.run_export([[tx(1, **tricky)]], account={"name": 'Konto "Ä"', "iban": ""})["transactions"]
        for key, value in tricky.items():
            self.assertEqual(t[key], value, key)
        self.assertEqual(t["accountName"], 'Konto "Ä"')
        # control characters must be escaped, never raw, in the file
        self.assertIsNone(re.search(rb"[\x00-\x1f]", self.raw.replace(b"\n", b"")))

    # breaks-if: jsonString/jsonInteger/jsonBool stop tolerating nil fields (a nil name, valueDate or booked raises or prints "nil")
    def test_missing_fields_become_empty_or_null(self):
        (t,) = self.run_export([[{"id": 5, "amount": -1, "bookingDate": 0}]], account={})["transactions"]
        self.assertEqual((t["name"], t["purpose"], t["comment"], t["accountName"], t["valueDate"], t["booked"]),
                         ("", "", "", "", None, False))

    # breaks-if: jsonNumber goes back to a fixed "%.10f" (1234567.89 turns into 1234567.8899999999) or emits nan/inf
    def test_number_formats(self):
        rows = [tx(1, amount=-0.01), tx(2, amount=1234567.89), tx(3, amount=0), tx(4, amount="lua:-0.0"),
                tx(5, amount=100), tx(6, amount="lua:0/0"), tx(7, amount="lua:math.huge"),
                tx(8, bookingDate=0), tx(9, bookingDate=-86400), tx(10, bookingDate="lua:1764633600.7"),
                tx(11, amount=0.0000000001)]
        out = {t["id"]: t for t in self.run_export([rows])["transactions"]}
        self.assertEqual([out[i]["amount"] for i in range(1, 8)],
                         [Decimal("-0.01"), Decimal("1234567.89"), 0, 0, 100, None, None])
        self.assertEqual([out[i]["bookingDate"] for i in (8, 9, 10)], [0, -86400, 1764633600])
        self.assertEqual(out[11]["amount"], Decimal("0.0000000001"))

    # breaks-if: the %.17g fallback in jsonNumber is removed or emits non-JSON text
    def test_number_beyond_twenty_decimals_is_still_valid_json(self):
        from moneymoney_cospend.exportfile import parse_export
        (t,) = self.run_export([[tx(1, amount=1e-25)]])["transactions"]
        self.assertEqual(float(t["amount"]), 1e-25)
        (parsed,) = parse_export(self.raw.decode("utf-8")).transactions
        self.assertEqual(float(parsed.amount), 1e-25)

    def test_output_is_accepted_by_the_python_reader(self):
        from moneymoney_cospend.exportfile import parse_export
        self.run_export([[tx(1, amount=-3.5), tx(2, booked=False)]])
        result = parse_export(self.raw.decode("utf-8"))
        self.assertEqual([(t.id, t.amount, t.booked) for t in result.transactions],
                         [("1", Decimal("-3.5"), True), ("2", Decimal("-12.34"), False)])


if __name__ == "__main__":
    unittest.main()
