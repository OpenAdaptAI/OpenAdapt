"""One path for every kind of request: WorkRequest, proposal, run, proof report.

A *work request* is what someone sent: a support ticket, a referral, a denied
claim. This module reads it from pasted text or a document, finds which record
it is about, and turns a matched workflow into a proposal. It doesn't start
runs. The proposal goes through ``voice_intent_service``, with the same expiry,
single use and re-check as every other proposal, and carries every warning
found in the request.

:func:`build_receipt_proof_report` counts what the finished runs prove. Its run
counts come only from work items linked to the workspace and from the report
Flow kept for each run. Draft counts are shown apart and are never runs.

Which industry a request belongs to is data in ``vertical_packs``.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import html
import json
import re
import shutil
import tempfile
import time
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from openadapt_desktop.approval_mode import parse_stored
from openadapt_desktop.private_fs import ensure_private_dir, write_private_text
from openadapt_desktop.triage_service import _optional_flow_module
from openadapt_desktop.vertical_packs import VerticalPack
from openadapt_desktop.virality_ugc import scan_for_pii
from openadapt_desktop.work_items import public_item

MAX_REQUEST_CHARS = 100_000
MAX_DOCUMENT_BYTES = 10 * 1024 * 1024
DOCUMENT_SUFFIXES = frozenset({".pdf", ".txt", ".md", ".eml"})
PROOF_REPORT_SCHEMA = "openadapt.receipt-proof-report/v1"

_PERIOD = re.compile(r"^(\d{4})-(0[1-9]|1[0-2])$")


class WorkRequestError(ValueError):
    """The request can't be read. The message is safe to show."""


@dataclass(frozen=True)
class RecordScope:
    """Whose record a request is about."""

    tenant_id: str
    entity_type: str
    entity_id: str = ""
    sub_id: str = ""


@dataclass(frozen=True)
class WorkRequest:
    """One incoming request, whatever the industry."""

    request_id: str
    pack_id: str
    scope: RecordScope
    source_kind: str  # "text" or "document"
    raw_text: str
    document_path: str | None = None
    attachments: tuple[str, ...] = ()
    received_at: float = 0.0

    def reference(self) -> dict[str, Any]:
        """What may be stored about the request: never its text or file path."""

        return {
            "request_id": self.request_id,
            "pack_id": self.pack_id,
            "scope": asdict(self.scope),
            "source_kind": self.source_kind,
            "attachments": list(self.attachments),
            "received_at": self.received_at,
            "text_sha256": hashlib.sha256(self.raw_text.encode("utf-8")).hexdigest(),
        }


# ---------------------------------------------------------------- documents


def read_request_document(path: Path | str) -> str:
    """The text of a PDF, email or text file on this computer.

    Uses Flow's intake reader, which leaves scans and images to OCR. Here they
    are refused: OCR text is a guess, and this text can fill in a workflow.
    """

    document = Path(path).expanduser()
    suffix = document.suffix.lower()
    if suffix not in DOCUMENT_SUFFIXES:
        raise WorkRequestError("Use a PDF, .txt, .md or .eml file.")
    if document.is_symlink() or not document.is_file():
        raise WorkRequestError("OpenAdapt couldn't find that file.")
    if document.stat().st_size > MAX_DOCUMENT_BYTES:
        raise WorkRequestError("That file is larger than 10 MB.")
    try:
        if suffix in {".txt", ".md"}:
            text = document.read_text(encoding="utf-8", errors="replace")
        else:
            reader = _optional_flow_module("intake", "document")
            if reader is None:
                raise WorkRequestError(
                    "Reading this file needs OpenAdapt Flow. Paste the text instead."
                )
            text = reader.read_document(document, ocr=lambda _image: []).text
    except WorkRequestError:
        raise
    except Exception as exc:
        # A malformed PDF can fail in many ways. The message could quote it.
        raise WorkRequestError(
            "OpenAdapt couldn't read that file. Paste the text instead."
        ) from exc
    if not text.strip():
        raise WorkRequestError(
            "That file has no text OpenAdapt can read. A scan needs its text pasted in."
        )
    return text


def _read_upload(name: str, encoded: str, *, folder: Path) -> str:
    """Read a file the window sent as base64. The copy is removed right after."""

    if len(encoded) > MAX_DOCUMENT_BYTES * 4 // 3 + 4:
        raise WorkRequestError("That file is larger than 10 MB.")
    try:
        data = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError):
        raise WorkRequestError("OpenAdapt couldn't read that file.") from None
    ensure_private_dir(folder)
    temporary = Path(tempfile.mkdtemp(prefix=".intake-", dir=folder))
    try:
        copy = temporary / f"request{Path(name).suffix.lower()}"
        copy.write_bytes(data)
        return read_request_document(copy)
    finally:
        shutil.rmtree(temporary, ignore_errors=True)


def build_work_request(
    pack: VerticalPack,
    *,
    workspace_id: str,
    text: str = "",
    scope: Mapping[str, Any] | None = None,
    document_path: str | None = None,
    document_name: str | None = None,
    document_base64: str | None = None,
    upload_dir: Path | None = None,
    now: float | None = None,
) -> WorkRequest:
    """Read pasted text, a document, or both into one request."""

    parts = [text.strip()] if text.strip() else []
    attachments: tuple[str, ...] = ()
    if document_path:
        parts.append(read_request_document(document_path))
        attachments = (Path(document_path).name,)
    elif document_base64:
        if upload_dir is None:
            raise WorkRequestError("OpenAdapt couldn't read that file.")
        name = Path(str(document_name or "")).name
        parts.append(_read_upload(name, document_base64, folder=upload_dir))
        attachments = (name,)
    raw_text = "\n\n".join(parts)
    if not raw_text.strip():
        raise WorkRequestError("The request is empty. Paste its text or attach a file.")
    if len(raw_text) > MAX_REQUEST_CHARS:
        raise WorkRequestError("The request is too long. Paste only the part that matters.")
    given = scope or {}
    if not isinstance(given, Mapping):
        raise WorkRequestError("scope must be a set of named values.")
    unknown = set(given) - set(pack.scope_field_names[1:])
    if unknown:
        raise WorkRequestError("Unknown scope field: " + ", ".join(sorted(map(str, unknown))))
    _tenant, entity, sub = pack.scope_schema
    found = {
        item.name: str(given.get(item.name) or "").strip()[:200] or item.find(raw_text)[:200]
        for item in (entity, sub)
    }
    return WorkRequest(
        request_id=f"request-{uuid.uuid4().hex[:12]}",
        pack_id=pack.pack_id,
        # The workspace, never the request text, says whose request this is.
        scope=RecordScope(workspace_id, entity.name, found[entity.name], found[sub.name]),
        source_kind="document" if attachments else "text",
        raw_text=raw_text,
        document_path=document_path,
        attachments=attachments,
        received_at=time.time() if now is None else now,
    )


def scope_values(pack: VerticalPack, scope: RecordScope) -> dict[str, str]:
    """The scope under the pack's own field names."""

    return dict(
        zip(pack.scope_field_names, (scope.tenant_id, scope.entity_id, scope.sub_id), strict=True)
    )


# ------------------------------------------------------------ proof report


def _period_bounds(period: str) -> tuple[str, str]:
    match = _PERIOD.match(period)
    if match is None:
        raise WorkRequestError("Choose a month as YYYY-MM.")
    year, month = int(match.group(1)), int(match.group(2))
    following = f"{year + month // 12:04d}-{month % 12 + 1:02d}"
    return f"{period}-01", f"{following}-01"


def _run_report(db: Any, run_id: Any) -> dict[str, Any] | None:
    """The report Flow kept for a run, or None."""

    row = db.get_run(str(run_id)) if run_id else None
    if not row or not row.get("run_path"):
        return None
    try:
        report = json.loads((Path(row["run_path"]) / "report.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return report if isinstance(report, dict) else None


def _approval_stops(row: Mapping[str, Any], report: Mapping[str, Any] | None) -> int:
    """How many times this run stopped and waited for a person to approve a save."""

    approval = parse_stored(row.get("approval_json")) or {}
    decision = approval.get("decision")
    if decision not in {"approved", "declined", "approval_required"}:
        return 0
    block = (report or {}).get("approval")
    answered = block.get("approvals") if isinstance(block, Mapping) else None
    count = len(answered) if isinstance(answered, list) else 0
    return max(1, count + (1 if decision == "approval_required" else 0))


_PAUSES = {
    "call_active": "call_pauses",
    "human_yield": "human_yields",
    "manual_pause": "human_yields",
    "emergency_stop": "emergency_stops",
}


def _pauses(report: Mapping[str, Any]) -> dict[str, int]:
    """Runs handed back to a person, by the reason Flow wrote in the report."""

    found = dict.fromkeys(_PAUSES.values(), 0)
    for result in report.get("results") or []:
        if not isinstance(result, Mapping):
            continue
        if result.get("failure_category") != "continuation_preempted":
            continue
        reason = str(result.get("error") or "").split(":", 1)[0].strip()
        if reason in _PAUSES:
            found[_PAUSES[reason]] += 1
    return found


def build_receipt_proof_report(
    db: Any,
    *,
    workspace_id: str,
    display_name: str,
    period: str,
    reports_dir: Path,
    draft_activity: Mapping[str, Any] | None = None,
    show_openadapt_badge: bool = True,
    now: float | None = None,
) -> dict[str, Any]:
    """Count one workspace's runs for a month and save the report.

    A run counts as verified only when its work item reads "done and checked"
    with a verified transaction outcome, and no kept Flow report disagrees. A
    figure the records can't show is ``None``, never zero.
    """

    period = str(period or "").strip()
    try:
        since, until = _period_bounds(period)
    except WorkRequestError as exc:
        return {"ok": False, "error": str(exc)}
    rows = db.list_run_evidence(since=since, until=until)
    # A refused item never reached Flow, so it isn't a run.
    ran = [row for row in rows if row["execution_outcome"] != "refused"]
    linked = [row for row in ran if row.get("workspace_id") == workspace_id]

    verified = conflicts = approvals = kept = 0
    elapsed: list[float] = []
    pauses = dict.fromkeys(_PAUSES.values(), 0)
    evidence: list[dict[str, Any]] = []
    for row in linked:
        report = _run_report(db, row.get("run_id"))
        is_verified = (
            public_item(row)["result"] == "done_checked"
            and row.get("transaction_outcome") == "VERIFIED"
        )
        if report is not None:
            kept += 1
            if is_verified and report.get("transaction_outcome") != "VERIFIED":
                is_verified = False
                conflicts += 1
            for name, count in _pauses(report).items():
                pauses[name] += count
        verified += is_verified
        approvals += _approval_stops(row, report)
        if isinstance(row.get("duration_s"), (int, float)):
            elapsed.append(float(row["duration_s"]))
        evidence.append(
            {
                "item_id": row["item_id"],
                "verified": is_verified,
                "transaction_outcome": row.get("transaction_outcome"),
                "flow_report_sha256": (
                    hashlib.sha256(
                        json.dumps(report, sort_keys=True).encode("utf-8")
                    ).hexdigest()
                    if report is not None
                    else None
                ),
            }
        )

    total = len(linked)
    pause_note = ""
    if kept < total:
        pause_note = (
            f"Pauses aren't counted: {total - kept} of {total} runs have no kept Flow report."
        )
    elif total and _optional_flow_module("runtime", "human_yield") is None:
        pause_note = "Pauses aren't counted: this version of OpenAdapt Flow doesn't record them."
    drafts = draft_activity or {}
    summary: dict[str, Any] = {
        "schema_version": PROOF_REPORT_SCHEMA,
        "workspace": display_name,
        "period": period,
        "generated_at": time.time() if now is None else now,
        "runs": {
            "total": total,
            "verified": verified,
            "not_verified": total - verified,
            "evidence_conflicts": conflicts,
            "with_flow_report": kept,
            "approval_stops": approvals,
            **{name: None if pause_note else count for name, count in pauses.items()},
            "elapsed_seconds": round(sum(elapsed), 1) if elapsed else None,
            "with_elapsed_time": len(elapsed),
        },
        "pauses_note": pause_note,
        "other_runs_on_this_computer": len(ran) - total,
        "draft_activity": {
            name: max(0, int(drafts.get(name) or 0))
            for name in ("drafts_generated", "drafts_approved", "drafts_edited", "drafts_rejected")
        },
        "evidence": evidence,
    }
    # The evidence rows hold only generated ids and digests. A digest can look
    # like a card number by chance, so they aren't scanned.
    hits = scan_for_pii({key: value for key, value in summary.items() if key != "evidence"})
    if hits:
        return {
            "ok": False,
            "error": (
                "OpenAdapt didn't save this report, because it may hold a personal value or a "
                "secret. Check the workspace name."
            ),
            "pii_hits": hits,
        }
    rendered = _render_report(summary, badge=show_openadapt_badge)
    stem = f"proof-{period}-{uuid.uuid4().hex[:8]}"
    html_path, json_path = reports_dir / f"{stem}.html", reports_dir / f"{stem}.json"
    try:
        write_private_text(json_path, json.dumps(summary, indent=2) + "\n")
        write_private_text(html_path, rendered)
    except OSError:
        return {"ok": False, "error": "OpenAdapt couldn't save the report on this computer."}
    return {
        "ok": True,
        "summary": summary,
        "html": rendered,
        "path": str(html_path),
        "html_path": str(html_path),
        "json_path": str(json_path),
    }


def _elapsed(seconds: float | None) -> str:
    if seconds is None:
        return "Not recorded"
    minutes, rest = divmod(round(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours} h {minutes} min"
    return f"{minutes} min {rest} s" if minutes else f"{rest} s"


def _render_report(summary: Mapping[str, Any], *, badge: bool) -> str:
    runs, drafts = summary["runs"], summary["draft_activity"]

    def rows(pairs: Sequence[tuple[str, Any]]) -> str:
        return "".join(
            f"<tr><td>{html.escape(label)}</td>"
            f"<td>{html.escape('Not measured' if value is None else str(value))}</td></tr>"
            for label, value in pairs
        )

    notes = [
        "A run is verified when OpenAdapt checked the record after the save and the values "
        "matched.",
        f"OpenAdapt kept the full run report for {runs['with_flow_report']} of "
        f"{runs['total']} runs.",
        "This report doesn't estimate time saved.",
    ]
    if summary["pauses_note"]:
        notes.append(summary["pauses_note"])
    if runs["evidence_conflicts"]:
        notes.append(
            f"{runs['evidence_conflicts']} runs aren't counted as verified, because their kept "
            "report disagrees with the saved result."
        )
    if summary["other_runs_on_this_computer"]:
        notes.append(
            f"{summary['other_runs_on_this_computer']} other runs on this computer weren't "
            "started from this workspace's requests and aren't counted."
        )
    title = html.escape(str(summary["workspace"]))
    footer = (
        "<footer>Made on this computer by OpenAdapt Desktop. It holds counts and run "
        "references, with no request text, record values or screenshots.</footer>"
        if badge
        else ""
    )
    return (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        f"<title>{title}: proof report, {summary['period']}</title><style>"
        "body{font-family:system-ui,sans-serif;max-width:720px;margin:32px auto;padding:0 16px;"
        "color:#111827}table{width:100%;border-collapse:collapse}td{padding:8px 0;"
        "border-bottom:1px solid #e5e7eb}td:last-child{text-align:right;font-weight:600}"
        "li,footer{color:#4b5563;font-size:14px}footer{margin-top:24px}</style></head><body>"
        f"<h1>{title}</h1><p>Proof report for {summary['period']} (UTC)</p>"
        "<h2>Workflow runs</h2><table>"
        + rows(
            (
                ("Verified runs", f"{runs['verified']} of {runs['total']}"),
                ("Runs not verified", runs["not_verified"]),
                ("Stops for a person to approve a save", runs["approval_stops"]),
                ("Pauses for an active call", runs["call_pauses"]),
                ("Pauses when a person took over", runs["human_yields"]),
                ("Emergency stops", runs["emergency_stops"]),
                ("Time OpenAdapt spent running", _elapsed(runs["elapsed_seconds"])),
            )
        )
        + "</table><h2>Draft activity</h2><p>Drafts are text a person reviewed. They aren't "
        "workflow runs.</p><table>"
        + rows(
            (
                ("Drafts written", drafts["drafts_generated"]),
                ("Drafts approved", drafts["drafts_approved"]),
                ("Approved after edits", drafts["drafts_edited"]),
                ("Drafts rejected", drafts["drafts_rejected"]),
            )
        )
        + "</table><h2>How to read this</h2><ul>"
        + "".join(f"<li>{html.escape(note)}</li>" for note in notes)
        + f"</ul>{footer}</body></html>"
    )
