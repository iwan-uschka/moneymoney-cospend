"""Row-to-bill mapping and export file parsing."""

from __future__ import annotations

import json
import unittest
from decimal import Decimal

import support  # noqa: F401  (sets sys.path)
from moneymoney_cospend.cospend import encode_json
from moneymoney_cospend.errors import ExportFileError, PayerError
from moneymoney_cospend.exportfile import Transaction, parse_export
from moneymoney_cospend.mapping import (
    FALLBACK_WHAT, WHAT_MAX, Member, Participants, bill_what, build_bill, resolve_participants,
)

MEMBERS = [Member(1, "Alice", True), Member(2, "Bob", True), Member(3, "Carol", False), Member(4, "Dan", True)]
PARTS = Participants(payer_id=1, payed_for="1,2,4")


def tx(**kw):
    base = dict(id="1", booking_date=1764633600, amount=Decimal("-12.34"), name="REWE", purpose="Einkauf")
    base.update(kw)
    return Transaction(**base)


class WhatTest(unittest.TestCase):
    def test_name_and_first_purpose_line(self):
        self.assertEqual(bill_what(tx(purpose="Einkauf Markt 42\nEREF: 123\nMREF: x")), "REWE - Einkauf Markt 42")

    def test_skips_blank_leading_purpose_lines_and_collapses_spaces(self):
        self.assertEqual(bill_what(tx(name="  REWE   Markt ", purpose="\n\n   Karte   1234  \nmore")), "REWE Markt - Karte 1234")

    def test_purpose_repeating_the_name_is_not_appended(self):
        self.assertEqual(bill_what(tx(name="Amazon EU", purpose="amazon")), "Amazon EU")

    def test_empty_purpose_uses_name_only(self):
        self.assertEqual(bill_what(tx(purpose="")), "REWE")

    def test_empty_name_uses_purpose(self):
        self.assertEqual(bill_what(tx(name="", purpose="Bargeld")), "Bargeld")

    def test_both_empty_uses_fallback(self):
        self.assertEqual(bill_what(tx(name="", purpose=" \n ")), FALLBACK_WHAT)

    def test_unicode_kept(self):
        self.assertEqual(bill_what(tx(name="Café Müller", purpose="Kuchen 🍰 für alle")), "Café Müller - Kuchen 🍰 für alle")

    def test_very_long_is_cut_to_limit_with_ellipsis(self):
        what = bill_what(tx(purpose="x" * 1000))
        self.assertEqual(len(what), WHAT_MAX)
        self.assertTrue(what.endswith("…"))

    def test_exactly_at_limit_is_not_cut(self):
        name = "n" * WHAT_MAX
        self.assertEqual(bill_what(tx(name=name, purpose="")), name)

    def test_one_over_limit_is_cut(self):
        what = bill_what(tx(name="n" * (WHAT_MAX + 1), purpose=""))
        self.assertEqual(what, "n" * (WHAT_MAX - 1) + "…")

    # breaks-if: the rstrip() before the ellipsis in bill_what is removed
    def test_cut_at_a_space_drops_trailing_space_before_ellipsis(self):
        what = bill_what(tx(name="a" * (WHAT_MAX - 2) + " b" * 5, purpose=""))
        self.assertEqual(what, "a" * (WHAT_MAX - 2) + "…")


class BillTest(unittest.TestCase):
    def test_expense_becomes_positive_bill_for_all_active_members(self):
        bill = build_bill(tx(id="4711", comment=""), PARTS)
        self.assertEqual(bill, {
            "what": "REWE - Einkauf", "amount": Decimal("12.34"), "payer": 1, "payedFor": "1,2,4",
            "timestamp": 1764633600, "comment": "moneymoney-id:4711", "repeat": "n",
        })

    def test_income_becomes_negative_bill(self):
        self.assertEqual(build_bill(tx(amount=Decimal("50.00")), PARTS)["amount"], Decimal("-50.00"))

    def test_note_is_appended_to_tag(self):
        self.assertEqual(build_bill(tx(id="9", comment="  Pizza night \n"), PARTS)["comment"], "moneymoney-id:9\nPizza night")

    def test_optional_category_and_payment_mode(self):
        bill = build_bill(tx(), PARTS, category_id=5, payment_mode_id=7)
        self.assertEqual((bill["categoryId"], bill["paymentModeId"]), (5, 7))
        self.assertNotIn("categoryId", build_bill(tx(), PARTS))

    def test_timestamps_pass_through_unchanged(self):
        # epoch; Berlin midnight and 03:00 on 2026-03-29 (CET->CEST); midnight 2026-10-25 (CEST->CET); before 1970
        for ts in (0, 1774738800, 1774746000, 1792879200, -86400):
            self.assertEqual(build_bill(tx(booking_date=ts), PARTS)["timestamp"], ts)

    def test_amount_json_keeps_exact_decimals(self):
        for raw, expected in (("-0.01", "0.01"), ("-123456789012345.67", "123456789012345.67"),
                              ("-0.0000000001", "0.0000000001"), ("1E+3", "-1000")):
            body = encode_json(build_bill(tx(amount=Decimal(raw)), PARTS))
            self.assertIn(f'"amount":{expected},', body.decode())
            self.assertEqual(json.loads(body, parse_float=Decimal)["amount"], Decimal(expected))


class ParticipantsTest(unittest.TestCase):
    def test_payer_found_case_insensitively_and_inactive_excluded(self):
        self.assertEqual(resolve_participants(MEMBERS, " alice "), PARTS)

    # breaks-if: resolve_participants falls back to the first member for an unknown payer
    def test_unknown_payer_lists_active_names(self):
        with self.assertRaisesRegex(PayerError, r"'Eve' is not a member.*Active members: Alice, Bob, Dan"):
            resolve_participants(MEMBERS, "Eve")

    # breaks-if: the duplicate-name check is removed and the first match wins
    def test_ambiguous_payer_rejected(self):
        with self.assertRaisesRegex(PayerError, "matches 2 members"):
            resolve_participants(MEMBERS + [Member(9, "ALICE", True)], "Alice")

    # breaks-if: an empty payedFor list is sent to Cospend
    def test_no_active_members_rejected(self):
        with self.assertRaisesRegex(PayerError, "no active members"):
            resolve_participants([Member(1, "Alice", False)], "Alice")


class ParseExportTest(unittest.TestCase):
    def doc(self, rows):
        return json.dumps({"exportedAt": "x", "transactions": rows})

    def test_zero_rows(self):
        result = parse_export(self.doc([]))
        self.assertEqual((result.transactions, result.invalid_rows), ([], []))

    def test_one_row_with_exact_decimal(self):
        text = '{"transactions":[{"id":7,"amount":-0.1,"bookingDate":1764633600,"booked":true}]}'
        (t,) = parse_export(text).transactions
        self.assertEqual((t.id, t.amount, t.booking_date, t.booked), ("7", Decimal("-0.1"), 1764633600, True))

    def test_huge_and_tiny_amounts_stay_exact(self):
        text = '{"transactions":[{"id":1,"amount":-99999999999999999.99,"bookingDate":0},' \
               '{"id":2,"amount":0.0000000001,"bookingDate":0}]}'
        amounts = [t.amount for t in parse_export(text).transactions]
        self.assertEqual(amounts, [Decimal("-99999999999999999.99"), Decimal("0.0000000001")])

    def test_many_rows_and_concatenated_documents(self):
        rows = [{"id": i, "amount": -1, "bookingDate": 0} for i in range(500)]
        text = self.doc(rows[:250]) + "\n" + self.doc(rows[250:])
        self.assertEqual(len(parse_export(text).transactions), 500)

    def test_missing_booked_means_booked(self):
        (t,) = parse_export('{"transactions":[{"id":1,"amount":-1,"bookingDate":0}]}').transactions
        self.assertTrue(t.booked)

    # breaks-if: parse_export stops rejecting non-JSON input
    def test_invalid_json_rejected(self):
        with self.assertRaisesRegex(ExportFileError, "not valid JSON"):
            parse_export('{"transactions": [', source="x.json")

    # breaks-if: a truncated file followed by garbage is accepted
    def test_trailing_garbage_rejected(self):
        with self.assertRaisesRegex(ExportFileError, "not valid JSON"):
            parse_export(self.doc([]) + " nonsense")

    # breaks-if: an empty file is treated as zero transactions instead of an error
    def test_empty_file_rejected(self):
        with self.assertRaisesRegex(ExportFileError, "is empty"):
            parse_export("  \n")

    # breaks-if: the transactions-list check is removed
    def test_json_without_transactions_rejected(self):
        for text in ('{"rows": []}', "[1,2]", '{"transactions": {}}'):
            with self.assertRaisesRegex(ExportFileError, "not a MoneyMoney Cospend export"):
                parse_export(text)

    # breaks-if: rows without id/amount/bookingDate are accepted or crash the parser
    def test_invalid_rows_reported_not_dropped(self):
        rows = [
            {"amount": -1, "bookingDate": 0},
            {"id": "", "amount": -1, "bookingDate": 0},
            {"id": 3, "bookingDate": 0},
            {"id": 4, "amount": "abc", "bookingDate": 0},
            {"id": 5, "amount": -1},
            {"id": 6.5, "amount": -1, "bookingDate": 0},
            {"id": True, "amount": -1, "bookingDate": 0},
            "not an object",
            {"id": 9, "amount": -1, "bookingDate": 0},
        ]
        result = parse_export(self.doc(rows))
        self.assertEqual([t.id for t in result.transactions], ["9"])
        self.assertEqual([r.index for r in result.invalid_rows], [0, 1, 2, 3, 4, 5, 6, 7])
        reasons = [r.reason for r in result.invalid_rows]
        self.assertIn("no MoneyMoney id", reasons[0])
        self.assertIn("no MoneyMoney id", reasons[1])
        self.assertIn("no amount", reasons[2])
        self.assertIn("invalid amount", reasons[3])
        self.assertIn("no bookingDate", reasons[4])
        self.assertIn("not a whole number", reasons[5])
        self.assertIn("no MoneyMoney id", reasons[6])  # a boolean is not an id
        self.assertIn("not an object", reasons[7])

    # breaks-if: a whole-number id written as 7.0 or a string id is rejected instead of kept as text
    def test_whole_number_and_string_ids_are_accepted(self):
        rows = [{"id": 7.0, "amount": -1, "bookingDate": 0}, {"id": "abc", "amount": -1, "bookingDate": 0}]
        result = parse_export(self.doc(rows))
        self.assertEqual([t.id for t in result.transactions], ["7", "abc"])
        self.assertEqual(result.invalid_rows, [])

    # breaks-if: NaN or Infinity amounts reach Cospend
    def test_non_finite_amount_rejected(self):
        result = parse_export(
            '{"transactions":[{"id":1,"amount":"NaN","bookingDate":0},'
            '{"id":2,"amount":"Infinity","bookingDate":0},'
            '{"id":3,"amount":"-Infinity","bookingDate":0},'
            '{"id":4,"amount":NaN,"bookingDate":0}]}'
        )
        self.assertEqual(result.transactions, [])
        self.assertEqual(len(result.invalid_rows), 4)
        for invalid in result.invalid_rows[:3]:  # the strings reach the is_finite guard
            self.assertIn("invalid amount", invalid.reason)
        self.assertIn("no amount", result.invalid_rows[3].reason)  # the bare NaN literal is a float, rejected by type

    # breaks-if: an id or bookingDate such as 1e999999999 reaches int() and builds a billion-digit integer
    def test_huge_exponent_in_id_or_booking_date_rejected(self):
        text = ('{"transactions":[{"id":1e999999999,"amount":-1,"bookingDate":0},'
                '{"id":2,"amount":-1,"bookingDate":1e999999999},{"id":3,"amount":-1,"bookingDate":0}]}')
        result = parse_export(text)
        self.assertEqual([t.id for t in result.transactions], ["3"])
        self.assertIn("out of range", result.invalid_rows[0].reason)
        self.assertIn("invalid bookingDate", result.invalid_rows[1].reason)

    # breaks-if: deeply nested JSON raises RecursionError out of parse_export instead of ExportFileError
    def test_deeply_nested_json_rejected(self):
        with self.assertRaisesRegex(ExportFileError, "not valid JSON"):
            parse_export("[" * 100000)


if __name__ == "__main__":
    unittest.main()
