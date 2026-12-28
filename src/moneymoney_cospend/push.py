"""Send the rows of one export to Cospend, skipping rows already sent."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, List, Tuple

from .config import Config
from .cospend import CospendClient, encode_json, mask
from .errors import BillError, EXIT_OK, EXIT_ROW_FAILURES
from .exportfile import ExportFile, Transaction
from .mapping import build_bill, resolve_participants
from .state import SentState


@dataclass
class Report:
    dry_run: bool = False
    project_name: str = ""
    created: int = 0
    already_sent: int = 0
    pending: int = 0
    income: int = 0
    zero: int = 0
    duplicates: int = 0
    invalid: List[str] = field(default_factory=list)
    failures: List[Tuple[str, str]] = field(default_factory=list)

    @property
    def skipped(self) -> int:
        return self.already_sent + self.pending + self.income + self.zero + self.duplicates

    @property
    def failed(self) -> int:
        return len(self.failures) + len(self.invalid)

    @property
    def exit_code(self) -> int:
        return EXIT_ROW_FAILURES if self.failed else EXIT_OK

    def summary_lines(self) -> List[str]:
        verb = "Would create" if self.dry_run else "Created"
        where = f' in Cospend project "{self.project_name}"' if self.project_name else ""
        lines = [f"{verb} {self.created} bill{'s' if self.created != 1 else ''}{where}."]
        reasons = [
            (self.already_sent, "already sent"),
            (self.pending, "pending (not booked yet)"),
            (self.income, "incoming money (expenses_only = true)"),
            (self.zero, "zero amount"),
            (self.duplicates, "listed twice in the export"),
        ]
        parts = [f"{n} {label}" for n, label in reasons if n]
        if parts:
            lines.append(f"Skipped {self.skipped}: " + ", ".join(parts) + ".")
        if self.failed:
            lines.append(f"Failed {self.failed}:")
            lines.extend(f"  {msg}" for msg in self.invalid)
            lines.extend(f"  transaction {mm_id}: {msg}" for mm_id, msg in self.failures)
        return lines

    def notification(self) -> str:
        verb = "Would create" if self.dry_run else "Created"
        text = f"{verb} {self.created}, skipped {self.skipped}"
        if self.failed:
            text += f", failed {self.failed}"
        return text + "."


def project_key(server: str, project_id: str) -> str:
    return f"{server.rstrip('/')}#{project_id}"


def push(
    export: ExportFile,
    config: Config,
    client: CospendClient,
    state: SentState,
    dry_run: bool = False,
    echo: Callable[[str], None] = print,
) -> Report:
    report = Report(dry_run=dry_run)
    report.invalid = [f"row {r.index + 1}: {r.reason}" for r in export.invalid_rows]
    if not export.transactions:
        return report

    project = client.get_project()
    report.project_name = project.name
    # Without an id, all projects on the server would share one key; the token is unique per link.
    key = project_key(config.server, project.id or client.token)

    to_send: List[Transaction] = []
    seen = set()
    for tx in export.transactions:
        if tx.id in seen:
            report.duplicates += 1
            continue
        seen.add(tx.id)
        if state.is_sent(key, tx.id):
            report.already_sent += 1
        elif not tx.booked and not config.include_pending:
            report.pending += 1
        elif tx.amount == 0:
            report.zero += 1
        elif tx.amount > 0 and config.expenses_only:
            report.income += 1
        else:
            to_send.append(tx)

    if not to_send:
        return report

    participants = resolve_participants(project.members, config.payer)
    for tx in to_send:
        bill = build_bill(tx, participants, config.category_id, config.payment_mode_id)
        if dry_run:
            echo(f"[dry-run] {encode_json(bill).decode('utf-8')}")
            report.created += 1
            continue
        try:
            bill_id = client.create_bill(bill)
        except BillError as exc:
            report.failures.append((tx.id, mask(str(exc), config.secrets)))
            continue
        state.mark_sent(key, tx.id, bill_id)
        report.created += 1
    return report
