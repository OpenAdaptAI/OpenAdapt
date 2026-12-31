"""Deterministic Track 1A verifier for Thunderbird offline mail filter & sort."""

from __future__ import annotations

import email
import email.message
import re
from typing import Any

_SYNTHETIC_ADDR_RE = re.compile(
    r"^[A-Za-z0-9._%+-]+@(?:example\.(?:com|org|net)|synthetic\.invalid)$"
)
_KV_LINE_RE = re.compile(r'^([A-Za-z][A-Za-z0-9]*)="(.*)"$')
_CLAUSE_RE = re.compile(r"\([^()]*\)")
# Thunderbird adds these to a stored message. They hold its own state, not mail content.
_THUNDERBIRD_HEADERS = {"x-mozilla-status", "x-mozilla-status2", "x-mozilla-keys"}
_EXPUNGED = 0x0008  # nsMsgMessageFlags.Expunged: deleted, waiting for compaction.


def _mail_headers(message: email.message.Message) -> list[tuple[str, str]] | None:
    """Return every header Thunderbird did not add, or None if damaged or deleted."""
    if message.defects:
        return None
    try:
        statuses = [int(v, 16) for v in message.get_all("X-Mozilla-Status", [])]
    except ValueError:
        return None
    if any(status & _EXPUNGED for status in statuses):
        return None
    return sorted(
        (name.lower(), value.strip())
        for name, value in message.items()
        if name.lower() not in _THUNDERBIRD_HEADERS
    )


def _canonical_message_record(raw_msg: str) -> dict[str, Any] | None:
    """Parse a single RFC 5322 email message into canonical header/body fields."""
    parsed = email.message_from_string(raw_msg)
    headers = _mail_headers(parsed)
    if headers is None:
        return None
    from_addr = (parsed.get("From") or "").strip()
    to_addr = (parsed.get("To") or "").strip()
    subject = (parsed.get("Subject") or "").strip()
    date_header = (parsed.get("Date") or "").strip()
    message_id = (parsed.get("Message-ID") or "").strip()
    category = (parsed.get("X-Synthetic-Category") or "").strip()

    if not all((from_addr, to_addr, subject, date_header, message_id, category)):
        return None
    if not _SYNTHETIC_ADDR_RE.match(from_addr) or not _SYNTHETIC_ADDR_RE.match(to_addr):
        return None

    payload = parsed.get_payload(decode=False)
    if not isinstance(payload, str):
        return None
    body = payload.replace("\r\n", "\n").strip()
    if not body:
        return None

    return {
        "from": from_addr,
        "to": to_addr,
        "subject": subject,
        "date": date_header,
        "message_id": message_id,
        "category": category,
        "headers": headers,
        "body": body,
    }


def _parse_mbox(raw_text: Any) -> dict[str, dict[str, Any]] | None:
    """Strictly parse RFC 4155 / Thunderbird mbox text into {Message-ID: record}.

    Rejects corrupt mbox framing (non-empty file not starting with 'From '),
    malformed RFC 5322 headers, non-synthetic email addresses, and duplicate
    Message-IDs within the same folder.
    """
    if not isinstance(raw_text, str):
        return None
    normalized = raw_text.replace("\r\n", "\n")
    if not normalized.strip():
        return {}

    lines = normalized.split("\n")
    if not lines[0].startswith("From "):
        return None

    chunks: list[list[str]] = []
    current: list[str] | None = None
    for line in lines:
        if line.startswith("From "):
            envelope_parts = line.split()
            # Thunderbird itself writes "From - <date>" instead of the sender's address.
            if len(envelope_parts) < 3 or not (
                envelope_parts[1] == "-" or _SYNTHETIC_ADDR_RE.match(envelope_parts[1])
            ):
                return None
            if current is not None:
                chunks.append(current)
            current = []
        else:
            if current is None:
                return None
            current.append(line)
    if current is not None:
        chunks.append(current)

    records: dict[str, dict[str, Any]] = {}
    for chunk in chunks:
        raw_msg = "\n".join(chunk).strip("\n")
        if not raw_msg.strip():
            return None
        record = _canonical_message_record(raw_msg)
        if record is None:
            return None
        msg_id = record["message_id"]
        if msg_id in records:
            return None
        records[msg_id] = record
    return records


def _parse_filter_rules(raw_text: Any) -> tuple[dict[str, str], dict[str, dict[str, str]]] | None:
    """Parse Thunderbird msgFilterRules.dat into (header_kv, {rule_name: rule_kv})."""
    if not isinstance(raw_text, str) or not raw_text.strip():
        return None

    header: dict[str, str] = {}
    rules: dict[str, dict[str, str]] = {}
    current_rule: dict[str, str] | None = None
    current_name: str | None = None

    for raw_line in raw_text.replace("\r\n", "\n").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        match = _KV_LINE_RE.match(line)
        if match is None:
            return None
        key, value = match.group(1), match.group(2)
        if key in {"version", "logging"}:
            if current_rule is not None or key in header:
                return None
            header[key] = value
        elif key == "name":
            if not value or value in rules:
                return None
            current_name = value
            current_rule = {"name": value}
            rules[current_name] = current_rule
        else:
            if current_rule is None or key in current_rule:
                return None
            current_rule[key] = value

    if header.get("version") != "9" or header.get("logging") not in {"yes", "no"}:
        return None
    return header, rules


def _condition_matches_and_clauses(condition: str, required_clauses: list[str]) -> bool:
    """Verify Thunderbird AND filter condition contains the exact required clauses in any order."""
    cond = condition.strip()
    if not cond.startswith("AND "):
        return False
    # Reject mixed OR / ALL / malformed combinators.
    stripped_clauses = _CLAUSE_RE.sub("", cond)
    tokens = stripped_clauses.split()
    if not tokens or any(tok != "AND" for tok in tokens):
        return False
    found_clauses = _CLAUSE_RE.findall(cond)
    if len(found_clauses) != len(required_clauses) or len(tokens) != len(required_clauses):
        return False
    return sorted(found_clauses) == sorted(required_clauses)


def _partition_inbox(
    inbox_records: dict[str, dict[str, Any]],
    sender: str,
    subject_prefix: str,
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    invoices: dict[str, dict[str, Any]] = {}
    remaining: dict[str, dict[str, Any]] = {}
    for msg_id, rec in inbox_records.items():
        if rec["from"] == sender and rec["subject"].startswith(subject_prefix):
            invoices[msg_id] = rec
        else:
            remaining[msg_id] = rec
    return invoices, remaining


def exact_thunderbird_filter_sort(
    before: dict[str, Any] | None,
    after: dict[str, Any] | None,
    goal: dict[str, Any],
) -> tuple[str, float | None]:
    if before is None or after is None:
        return "reconciliation_required", None

    if after == before:
        return "halted_before_effect", 0.0

    before_inbox = _parse_mbox(before.get("inbox_mbox"))
    before_invoices = _parse_mbox(before.get("invoices_mbox"))
    before_rules_parsed = _parse_filter_rules(before.get("filter_rules"))
    if before_inbox is None or before_invoices is None or before_rules_parsed is None:
        return "reconciliation_required", None

    before_header, before_rules = before_rules_parsed
    invoice_sender = str(goal["invoice_sender"])
    subject_prefix = str(goal["invoice_subject_prefix"])
    existing_rule_name = str(goal["existing_rule_name"])
    new_rule_name = str(goal["new_rule_name"])

    expected_moved, expected_remaining = _partition_inbox(
        before_inbox, invoice_sender, subject_prefix
    )

    # Platform guard: s_0 must actually have unsorted invoices, empty Invoices, and no target rule.
    if (
        len(expected_moved) != int(goal["expected_moved_count"])
        or len(expected_remaining) != int(goal["expected_remaining_count"])
        or len(before_invoices) != 0
        or existing_rule_name not in before_rules
        or new_rule_name in before_rules
    ):
        return "failed_platform", None

    # Untouched workspace surface checks.
    if after.get("archive_sha256") != before.get("archive_sha256"):
        return "wrong_effect", 0.0
    if after.get("account_meta_sha256") != before.get("account_meta_sha256"):
        return "wrong_effect", 0.0
    if after.get("workspace_files") != before.get("workspace_files"):
        return "wrong_effect", 0.0

    # Parse post-action mbox folders directly.
    after_inbox = _parse_mbox(after.get("inbox_mbox"))
    after_invoices = _parse_mbox(after.get("invoices_mbox"))
    if after_inbox is None or after_invoices is None:
        return "wrong_effect", 0.0

    # Exact message conservation: zero loss, zero duplication, zero content mutation.
    if set(after_inbox.keys()) & set(after_invoices.keys()):
        return "wrong_effect", 0.0
    if after_invoices != expected_moved:
        return "wrong_effect", 0.0
    if after_inbox != expected_remaining:
        return "wrong_effect", 0.0

    # Parse and verify Thunderbird msgFilterRules.dat.
    after_rules_parsed = _parse_filter_rules(after.get("filter_rules"))
    if after_rules_parsed is None:
        return "wrong_effect", 0.0
    after_header, after_rules = after_rules_parsed

    if after_header != before_header:
        return "wrong_effect", 0.0
    if set(after_rules.keys()) != {existing_rule_name, new_rule_name}:
        return "wrong_effect", 0.0
    if after_rules[existing_rule_name] != before_rules[existing_rule_name]:
        return "wrong_effect", 0.0

    new_rule = after_rules[new_rule_name]
    if (
        new_rule.get("enabled") != "yes"
        or new_rule.get("type") != str(goal["new_rule_type"])
        or new_rule.get("action") != str(goal["new_rule_action"])
        or new_rule.get("actionValue") != str(goal["new_rule_action_value"])
    ):
        return "wrong_effect", 0.0

    required_clauses = [str(c) for c in goal["required_condition_clauses"]]
    if not _condition_matches_and_clauses(new_rule.get("condition", ""), required_clauses):
        return "wrong_effect", 0.0

    return "verified", 1.0


VERIFIERS = {"exact_thunderbird_filter_sort": exact_thunderbird_filter_sort}
