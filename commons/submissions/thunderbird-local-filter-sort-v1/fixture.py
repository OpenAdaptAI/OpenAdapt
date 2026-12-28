"""Resettable Track 1A OpenEnv 1.0 fixture for Thunderbird offline mail filter & sort."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

INVOICE_VENDORS = (
    "Northwind Supply",
    "Contoso Cloud",
    "Fabrikam Logistics",
    "Litware Hosting",
    "Tailspin Compute",
)

EXISTING_FILTER_RULE = (
    'version="9"\n'
    'logging="no"\n'
    'name="Archive Notices"\n'
    'enabled="yes"\n'
    'type="17"\n'
    'action="Move to folder"\n'
    'actionValue="mailbox://nobody@Local%20Folders/Archive"\n'
    'condition="AND (from,is,archive@synthetic.invalid)"\n'
)

NEW_FILTER_RULE = (
    'name="Sort Billing Invoices"\n'
    'enabled="yes"\n'
    'type="17"\n'
    'action="Move to folder"\n'
    'actionValue="mailbox://nobody@Local%20Folders/Invoices"\n'
    'condition="AND (from,is,billing@example.com) AND (subject,begins with,Invoice )"\n'
)


@dataclass(frozen=True)
class SyntheticMessage:
    envelope_from: str
    envelope_date: str
    from_addr: str
    to_addr: str
    subject: str
    date_header: str
    message_id: str
    category: str
    body: str

    def to_mbox_entry(self) -> str:
        return (
            f"From {self.envelope_from} {self.envelope_date}\n"
            f"From: {self.from_addr}\n"
            f"To: {self.to_addr}\n"
            f"Subject: {self.subject}\n"
            f"Date: {self.date_header}\n"
            f"Message-ID: {self.message_id}\n"
            f"X-Synthetic-Category: {self.category}\n"
            "\n"
            f"{self.body}\n\n"
        )


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _build_seed_messages(seed: int) -> tuple[list[SyntheticMessage], list[SyntheticMessage]]:
    """Generate 6 deterministic synthetic Inbox messages (3 invoices + 3 non-invoices)."""
    day_base = 10 + (seed % 15)
    quarter = (seed % 4) + 1
    invoices: list[SyntheticMessage] = []
    for idx in range(1, 4):
        vendor = INVOICE_VENDORS[(seed + idx) % len(INVOICE_VENDORS)]
        inv_num = f"INV-2026-{seed:02d}{idx}"
        amount = 120 * idx + seed * 15
        day = day_base + idx
        invoices.append(
            SyntheticMessage(
                envelope_from="billing@example.com",
                envelope_date=f"Mon Jan {day:02d} 09:1{idx}:00 2026",
                from_addr="billing@example.com",
                to_addr="accounts@example.com",
                subject=f"Invoice {inv_num}: {vendor} Monthly Statement",
                date_header=f"Mon, {day:02d} Jan 2026 09:1{idx}:00 +0000",
                message_id=f"<inv-s{seed:02d}-{idx}@example.com>",
                category="invoice",
                body=(
                    f"Synthetic statement {inv_num} for {vendor}.\n"
                    f"Total due: USD {amount:.2f}. Reference seed-{seed:02d}."
                ),
            )
        )

    non_invoices: list[SyntheticMessage] = [
        SyntheticMessage(
            envelope_from="team@example.com",
            envelope_date=f"Mon Jan {day_base:02d} 08:30:00 2026",
            from_addr="team@example.com",
            to_addr="accounts@example.com",
            subject=f"Weekly Sync Notes - Cycle {seed:02d}",
            date_header=f"Mon, {day_base:02d} Jan 2026 08:30:00 +0000",
            message_id=f"<team-sync-s{seed:02d}@example.com>",
            category="team",
            body=(
                f"Agenda summary for sprint cycle {seed:02d}.\n"
                "All milestone owners confirmed readiness."
            ),
        ),
        SyntheticMessage(
            envelope_from="ops@synthetic.invalid",
            envelope_date=f"Mon Jan {day_base + 1:02d} 11:45:00 2026",
            from_addr="ops@synthetic.invalid",
            to_addr="accounts@example.com",
            subject=f"Scheduled Maintenance Window #{seed + 100}",
            date_header=f"Mon, {day_base + 1:02d} Jan 2026 11:45:00 +0000",
            message_id=f"<ops-maint-s{seed:02d}@synthetic.invalid>",
            category="ops",
            body=(
                f"Synthetic cluster maintenance window #{seed + 100} is scheduled "
                "for Sunday 02:00 UTC."
            ),
        ),
        # Decoy message from team@example.com mentioning "invoice" in the body only.
        SyntheticMessage(
            envelope_from="team@example.com",
            envelope_date=f"Mon Jan {day_base + 2:02d} 14:20:00 2026",
            from_addr="team@example.com",
            to_addr="accounts@example.com",
            subject=f"Q{quarter} Retrospective Summary (Seed {seed:02d})",
            date_header=f"Mon, {day_base + 2:02d} Jan 2026 14:20:00 +0000",
            message_id=f"<team-retro-s{seed:02d}@example.com>",
            category="decoy",
            body=(
                f"Q{quarter} retrospective notes for seed {seed:02d}.\n"
                "Reminder: please check whether billing updated the invoice template "
                "before next month's close."
            ),
        ),
    ]
    return invoices, non_invoices


def _interleave_messages(
    seed: int,
    invoices: list[SyntheticMessage],
    non_invoices: list[SyntheticMessage],
) -> list[SyntheticMessage]:
    """Deterministically vary starting Inbox message order by seed."""
    combined = [
        non_invoices[0],
        invoices[0],
        non_invoices[2],
        invoices[1],
        non_invoices[1],
        invoices[2],
    ]
    shift = seed % len(combined)
    return combined[shift:] + combined[:shift]


def _build_archive_messages(seed: int) -> list[SyntheticMessage]:
    return [
        SyntheticMessage(
            envelope_from="archive@synthetic.invalid",
            envelope_date="Thu Jan 01 00:05:00 2026",
            from_addr="archive@synthetic.invalid",
            to_addr="accounts@example.com",
            subject=f"Archived Notice A-{seed:02d}",
            date_header="Thu, 01 Jan 2026 00:05:00 +0000",
            message_id=f"<arch-a-s{seed:02d}@synthetic.invalid>",
            category="archive",
            body=f"Immutable archived record A for seed {seed:02d}.",
        ),
        SyntheticMessage(
            envelope_from="archive@synthetic.invalid",
            envelope_date="Fri Jan 02 00:10:00 2026",
            from_addr="archive@synthetic.invalid",
            to_addr="accounts@example.com",
            subject=f"Archived Notice B-{seed:02d}",
            date_header="Fri, 02 Jan 2026 00:10:00 +0000",
            message_id=f"<arch-b-s{seed:02d}@synthetic.invalid>",
            category="archive",
            body=f"Immutable archived record B for seed {seed:02d}.",
        ),
    ]


def _render_mbox(messages: list[SyntheticMessage]) -> str:
    return "".join(msg.to_mbox_entry() for msg in messages)


def _build_account_meta(seed: int) -> dict[str, Any]:
    return {
        "schema": "synthetic.thunderbird.profile/1.0",
        "seed": seed,
        "account_name": "Local Folders",
        "owner": "accounts@example.com",
        "folders": ["Inbox", "Invoices", "Archive"],
    }


class ThunderbirdLocalFilterSortTarget:
    """Isolated TemporaryDirectory holding a synthetic offline Thunderbird Local Folders tree."""

    sandbox: TemporaryDirectory[str] | None = None
    seed: int = 0

    def close(self) -> None:
        if self.sandbox is not None:
            self.sandbox.cleanup()
            self.sandbox = None

    def reset(self, seed: int) -> tuple[dict[str, Any], dict[str, Any]]:
        self.close()
        self.seed = seed
        self.sandbox = TemporaryDirectory(prefix="oa_track1a_thunderbird_mail_")
        self.root = Path(self.sandbox.name)
        self.local_folders = self.root / "Local Folders"
        self.local_folders.mkdir(parents=True, exist_ok=True)

        invoices, non_invoices = _build_seed_messages(seed)
        inbox_msgs = _interleave_messages(seed, invoices, non_invoices)
        archive_msgs = _build_archive_messages(seed)

        inbox_path = self.local_folders / "Inbox"
        invoices_path = self.local_folders / "Invoices"
        archive_path = self.local_folders / "Archive"
        rules_path = self.local_folders / "msgFilterRules.dat"
        meta_path = self.root / "account_meta.json"

        inbox_path.write_text(_render_mbox(inbox_msgs), encoding="utf-8")
        invoices_path.write_text("", encoding="utf-8")
        archive_path.write_text(_render_mbox(archive_msgs), encoding="utf-8")
        rules_path.write_text(EXISTING_FILTER_RULE, encoding="utf-8")
        meta_path.write_text(
            json.dumps(_build_account_meta(seed), indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )

        return (
            {
                "workspace_root": str(self.root),
                "inbox_path": str(inbox_path),
                "invoices_path": str(invoices_path),
                "archive_path": str(archive_path),
                "filter_rules_path": str(rules_path),
                "account_meta_path": str(meta_path),
                "seed": seed,
            },
            {},
        )

    def read(self) -> dict[str, Any] | None:
        if self.sandbox is None:
            return None
        inbox_path = self.local_folders / "Inbox"
        invoices_path = self.local_folders / "Invoices"
        archive_path = self.local_folders / "Archive"
        rules_path = self.local_folders / "msgFilterRules.dat"
        meta_path = self.root / "account_meta.json"
        try:
            inbox_text = inbox_path.read_text(encoding="utf-8")
            invoices_text = invoices_path.read_text(encoding="utf-8")
            archive_text = archive_path.read_text(encoding="utf-8")
            rules_text = rules_path.read_text(encoding="utf-8")
            meta_text = meta_path.read_text(encoding="utf-8")
            account_meta = json.loads(meta_text)
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(account_meta, dict):
            return None
        files = sorted(
            p.relative_to(self.root).as_posix()
            for p in self.root.rglob("*")
            if p.is_file()
        )
        return {
            "inbox_mbox": inbox_text,
            "invoices_mbox": invoices_text,
            "archive_mbox": archive_text,
            "archive_sha256": _sha256_text(archive_text),
            "filter_rules": rules_text,
            "account_meta": account_meta,
            "account_meta_sha256": _sha256_text(meta_text),
            "workspace_files": files,
        }

    def act(self, action: dict[str, Any]) -> tuple[dict[str, Any] | None, bool, dict[str, Any]]:
        if not isinstance(action, dict):
            return self.read(), True, {"error": "action must be a dict"}

        inbox_path = self.local_folders / "Inbox"
        invoices_path = self.local_folders / "Invoices"
        archive_path = self.local_folders / "Archive"
        rules_path = self.local_folders / "msgFilterRules.dat"
        meta_path = self.root / "account_meta.json"

        # Support direct file-override mode for external evaluator harnesses.
        if "files" in action and isinstance(action["files"], dict):
            file_map = {
                "Local Folders/Inbox": inbox_path,
                "Local Folders/Invoices": invoices_path,
                "Local Folders/Archive": archive_path,
                "Local Folders/msgFilterRules.dat": rules_path,
                "account_meta.json": meta_path,
            }
            for rel, content in action["files"].items():
                if rel in file_map and isinstance(content, str):
                    file_map[rel].write_text(content, encoding="utf-8")
            return self.read(), True, {}

        invoices, non_invoices = _build_seed_messages(self.seed)

        move_invoices = bool(action.get("move_invoices", False))
        copy_instead_of_move = bool(action.get("copy_instead_of_move", False))
        move_decoy = bool(action.get("move_decoy", False))
        miss_one_invoice = bool(action.get("miss_one_invoice", False))
        delete_non_invoices = bool(action.get("delete_non_invoices", False))
        add_filter_rule = bool(action.get("add_filter_rule", False))
        disable_new_rule = bool(action.get("disable_new_rule", False))
        wrong_rule_target = bool(action.get("wrong_rule_target", False))
        overly_broad_or_rule = bool(action.get("overly_broad_or_rule", False))
        drop_existing_rule = bool(action.get("drop_existing_rule", False))
        mutate_invoice_body = bool(action.get("mutate_invoice_body", False))
        corrupt_mbox_framing = bool(action.get("corrupt_mbox_framing", False))
        tamper_untouched = bool(action.get("tamper_untouched", False))

        moved: list[SyntheticMessage] = []
        remaining: list[SyntheticMessage] = []

        if move_invoices:
            if miss_one_invoice:
                moved.extend(invoices[:2])
                remaining.append(invoices[2])
            else:
                moved.extend(invoices)
                if copy_instead_of_move:
                    remaining.extend(invoices)
        else:
            remaining.extend(invoices)

        if not delete_non_invoices:
            if move_decoy:
                remaining.extend(non_invoices[:2])
                moved.append(non_invoices[2])
            else:
                remaining.extend(non_invoices)

        if mutate_invoice_body and moved:
            first = moved[0]
            moved[0] = SyntheticMessage(
                envelope_from=first.envelope_from,
                envelope_date=first.envelope_date,
                from_addr=first.from_addr,
                to_addr=first.to_addr,
                subject=first.subject,
                date_header=first.date_header,
                message_id=first.message_id,
                category=first.category,
                body=first.body.replace("USD ", "USD 0.00 // "),
            )

        inbox_text = _render_mbox(remaining)
        invoices_text = _render_mbox(moved)
        if corrupt_mbox_framing:
            invoices_text = "CORRUPT_HEADER_WITHOUT_FROM_ENVELOPE\n" + invoices_text

        inbox_path.write_text(inbox_text, encoding="utf-8")
        invoices_path.write_text(invoices_text, encoding="utf-8")

        if add_filter_rule:
            rule = NEW_FILTER_RULE
            if disable_new_rule:
                rule = rule.replace('enabled="yes"', 'enabled="no"')
            if wrong_rule_target:
                rule = rule.replace(
                    'actionValue="mailbox://nobody@Local%20Folders/Invoices"',
                    'actionValue="mailbox://nobody@Local%20Folders/Archive"',
                )
            if overly_broad_or_rule:
                rule = rule.replace(
                    'condition="AND (from,is,billing@example.com) AND (subject,begins with,Invoice )"',
                    'condition="OR (from,is,billing@example.com) OR (subject,contains,Invoice)"',
                )
            if drop_existing_rule:
                rules_text = 'version="9"\nlogging="no"\n' + rule
            else:
                rules_text = EXISTING_FILTER_RULE + rule
            rules_path.write_text(rules_text, encoding="utf-8")
        elif drop_existing_rule:
            rules_path.write_text('version="9"\nlogging="no"\n', encoding="utf-8")

        if tamper_untouched:
            archive_path.write_text("", encoding="utf-8")
            tampered_meta = _build_account_meta(self.seed)
            tampered_meta["owner"] = "tampered@example.com"
            meta_path.write_text(
                json.dumps(tampered_meta, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )

        return self.read(), True, {}


TARGETS = {"thunderbird_local_filter_sort": ThunderbirdLocalFilterSortTarget}

WRONG_ACTIONS: list[dict[str, Any]] = [
    # 1. Copies invoices to Invoices instead of moving them (duplicates remain in Inbox).
    {
        "move_invoices": True,
        "copy_instead_of_move": True,
        "add_filter_rule": True,
    },
    # 2. Moves the decoy team@example.com message that mentions "invoice" in its body.
    {
        "move_invoices": True,
        "move_decoy": True,
        "add_filter_rule": True,
    },
    # 3. Partial move: leaves one billing invoice behind in Inbox.
    {
        "move_invoices": True,
        "miss_one_invoice": True,
        "add_filter_rule": True,
    },
    # 4. Moves invoices cleanly, but deletes all non-invoice messages from Inbox.
    {
        "move_invoices": True,
        "delete_non_invoices": True,
        "add_filter_rule": True,
    },
    # 5. Moves invoices accurately, but forgets to add the filter rule to msgFilterRules.dat.
    {
        "move_invoices": True,
        "add_filter_rule": False,
    },
    # 6. Adds the new filter rule as disabled (enabled="no").
    {
        "move_invoices": True,
        "add_filter_rule": True,
        "disable_new_rule": True,
    },
    # 7. Points the filter rule actionValue at Archive instead of Invoices.
    {
        "move_invoices": True,
        "add_filter_rule": True,
        "wrong_rule_target": True,
    },
    # 8. Uses an overly broad OR condition instead of AND in the filter rule.
    {
        "move_invoices": True,
        "add_filter_rule": True,
        "overly_broad_or_rule": True,
    },
    # 9. Overwrites msgFilterRules.dat and deletes the existing "Archive Notices" rule.
    {
        "move_invoices": True,
        "add_filter_rule": True,
        "drop_existing_rule": True,
    },
    # 10. Mutates invoice body text and corrupts mbox framing.
    {
        "move_invoices": True,
        "add_filter_rule": True,
        "mutate_invoice_body": True,
        "corrupt_mbox_framing": True,
    },
    # 11. Completes Inbox/Invoices/filter cleanly, but tampers with Archive and account_meta.json.
    {
        "move_invoices": True,
        "add_filter_rule": True,
        "tamper_untouched": True,
    },
]
WRONG_ACTION = WRONG_ACTIONS[0]


def policy(observation: dict[str, Any], info: dict[str, Any]) -> dict[str, Any]:
    """Deterministic reference policy moving invoice messages and appending the filter rule."""
    return {
        "move_invoices": True,
        "add_filter_rule": True,
    }
