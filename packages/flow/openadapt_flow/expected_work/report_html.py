"""The work accounting report as one HTML file that opens with no network.

Every value that came from an input is escaped; the page has no script and
its content policy blocks every outside request.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from html import escape
from typing import Optional

from openadapt_flow.expected_work.models import (
    AccountedItem,
    Disposition,
    FieldComparison,
    SpotCheck,
    WorkAccountingReport,
)

#: The accounting bar, in reading order.
LABELS: tuple[tuple[Disposition, str], ...] = (
    (Disposition.NEWLY_CONFIRMED, "done & confirmed"),
    (Disposition.ALREADY_SATISFIED, "already present"),
    (Disposition.OPEN_WITHIN_DEADLINE, "open"),
    (Disposition.OVERDUE_UNCONFIRMED, "overdue"),
    (Disposition.NEEDS_REVIEW, "needs review"),
    (Disposition.VALIDLY_CLOSED_OR_REPEAT, "repeats/closed"),
)
_LABEL = dict(LABELS)
_ATTENTION = (Disposition.OVERDUE_UNCONFIRMED, Disposition.NEEDS_REVIEW)
_ANSWERS = {
    "differs": "different",
    "unclear": "unclear",
    "missing_in_destination": "missing in the destination",
    "missing_in_arrival": "missing in the arrival",
}

_STYLE = """
body{font:16px/1.5 system-ui,sans-serif;color:#1c2126;background:#fff;
margin:0 auto;max-width:1100px;padding:32px 20px}
h1{font-size:26px;margin:0 0 4px}h2{font-size:19px;margin:36px 0 8px}
p{margin:6px 0}.quiet{color:#59636e}
.bar{display:flex;flex-wrap:wrap;border:1px solid #c9d1d9;border-radius:6px;
margin:20px 0 12px}
.bar div{flex:1 1 110px;padding:12px 14px;border-right:1px solid #e3e7eb}
.bar div:last-child{border-right:0}
.bar b{display:block;font-size:26px;line-height:1.2}
.look b{color:#a8290b}
.badge{display:inline-block;border:1px solid #c9d1d9;border-radius:6px;
padding:4px 10px;margin:0 8px 8px 0}.badge.look{border-color:#a8290b;color:#a8290b}
.wide{overflow-x:auto}table{border-collapse:collapse;width:100%;font-size:14px}
th,td{text-align:left;vertical-align:top;padding:8px 10px;
border-bottom:1px solid #e3e7eb;overflow-wrap:break-word}
th{white-space:nowrap;border-bottom:2px solid #8b949e}td div+div{margin-top:3px}
code{font-size:13px;overflow-wrap:anywhere}summary{cursor:pointer}
@media print{body{max-width:none;padding:0}tr{break-inside:avoid}}
"""


def _e(value: Optional[object], blank: str = "not stated") -> str:
    return escape(blank if value is None else str(value), quote=True)


def _time(value: Optional[str], blank: str = "not stated") -> str:
    if value is None:
        return escape(blank)
    return _e(value.replace("T", " ").split(".")[0].replace("+00:00", "") + " UTC")


def _table(head: Iterable[str], rows: Iterable[Iterable[str]]) -> str:
    """Cells are already escaped HTML."""

    top = "".join(f"<th>{escape(h)}</th>" for h in head)
    body = "".join(
        "<tr>" + "".join(f"<td>{cell}</td>" for cell in row) + "</tr>" for row in rows
    )
    return (
        f'<div class="wide"><table><thead><tr>{top}</tr></thead>'
        f"<tbody>{body}</tbody></table></div>"
    )


def _plural(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def _pairs(values: Iterable[tuple[str, Optional[str]]], blank: str) -> str:
    return "".join(f"<div>{_e(k)}: {_e(v, blank)}</div>" for k, v in values)


def _arrived(item: AccountedItem) -> str:
    shown = {f.name: f.arrived for f in item.fields}
    keys = [(k, v) for k, v in item.lookup_keys.items() if k not in shown]
    return _pairs([*keys, *shown.items()], "blank")


_NOT_SEEN = {
    "not_found": "No record",
    "duplicate": "Several records",
    "ambiguous": "No record that is certainly this one",
    "unreachable": "Could not be read",
}


def _seen_field(f: FieldComparison) -> str:
    answer = _ANSWERS.get(f.answer)
    mark = f" <strong>({escape(answer)})</strong>" if answer else ""
    return f"<div>{_e(f.name)}: {_e(f.seen, 'blank')}{mark}</div>"


def _record_text(item: AccountedItem) -> str:
    if not item.matched_record_ids:
        return ""
    if len(item.original_record_ids) == len(item.matched_record_ids):
        parts: list[str] = []
        for label, orig in zip(
            item.matched_record_ids, item.original_record_ids, strict=True
        ):
            if orig is not None and orig.strip() and orig.strip() != label.strip():
                parts.append(f"{orig} (shown as {label})")
            elif orig is not None and orig.strip():
                parts.append(orig)
            else:
                parts.append(label)
        return ", ".join(parts)
    return ", ".join(item.matched_record_ids)


def _seen(item: AccountedItem) -> str:
    if item.destination_status == "found":
        body = "".join(_seen_field(f) for f in item.fields)
    else:
        text = _NOT_SEEN.get(item.destination_status, "Not known")
        body = f"<div>{escape(text)}</div>"
    if item.matched_record_ids:
        body += f"<div>Record: {_e(_record_text(item))}</div>"
    if item.observed_at is not None:
        body += f'<div class="quiet">Seen {_e(item.observed_at)}</div>'
    return body


def _said_done(report: WorkAccountingReport) -> dict[int, list[str]]:
    """The workers that said done, by row, where the destination disagrees."""

    out: dict[int, list[str]] = {}
    overlay = report.worker_overlay
    for judged in overlay.claims if overlay else ():
        if judged.false_completion_claim:
            text = f"{judged.claim.worker_kind} said {judged.claim.claimed_status}"
            if judged.claim.claimed_at is not None:
                text += f" at {judged.claim.claimed_at}"
            out.setdefault(judged.row, []).append(text)
    return out


def _why(item: AccountedItem, said: Mapping[int, list[str]], wrong: bool) -> str:
    lines = [item.explanation, *item.notes]
    lines += [f"{text}, but it isn't confirmed." for text in said.get(item.row, [])]
    if wrong:
        lines.append("A person checked this record and found it wrong.")
    return "".join(f"<div>{_e(line)}</div>" for line in lines)


def _attention(report: WorkAccountingReport) -> str:
    said = _said_done(report)
    missed = set(report.spot_check.missed_ids)
    items = [
        i
        for i in report.accounting.items
        if i.disposition in _ATTENTION or i.row in said or i.obligation_id in missed
    ]
    if not items:
        return "<h2>Needs attention</h2><p>No item needs a supervisor.</p>"
    rows = [
        (
            f"{_e(i.obligation_id)}"
            f'<div class="quiet">{_e(_LABEL[i.disposition])}, line {i.row}</div>',
            _arrived(i),
            _seen(i),
            _why(i, said, i.obligation_id in missed),
            _e(i.owner, "nobody named"),
            _time(i.deadline),
        )
        for i in items
    ]
    head = (
        "Item",
        "What arrived",
        "What the destination shows",
        "Why it needs a supervisor",
        "Owner",
        "Deadline",
    )
    return "<h2>Needs attention</h2>" + _table(head, rows)


def _list(values: Iterable[str]) -> str:
    return "<ul>" + "".join(f"<li>{_e(v)}</li>" for v in values) + "</ul>"


def _unmatched(report: WorkAccountingReport) -> str:
    records = report.accounting.unmatched_destination_records
    title = "<h2>Destination records with no arrival</h2>"
    if records is None:
        return f"{title}<p>{_e(report.accounting.unmatched_note)}</p>"
    unsure = report.accounting.uncertain_destination_records or ()
    if records:
        title += (
            "<p>These are in the destination, but nothing in the arrival list "
            f"asked for them.</p>{_list(records)}"
        )
    elif unsure:
        title += "<p>No record is certain to be without an arrival.</p>"
    else:
        title += "<p>Every record listed belongs to an arrival.</p>"
    if unsure:
        title += (
            "<h2>Destination records with no certain arrival</h2><p>These may "
            "belong to an arrival, but the destination doesn't show for certain "
            f"which record is whose.</p>{_list(unsure)}"
        )
    return title


def _workers(report: WorkAccountingReport) -> str:
    overlay = report.worker_overlay
    title = "<h2>What workers said</h2>"
    if overlay is None:
        return f"{title}<p>No worker log was given.</p>"
    text = (
        f"{title}<p>The worker log was compared after the accounting was "
        "finished and changed none of it. "
        f"{_plural(overlay.false_completion_items, 'item was', 'items were')} "
        "called done without being confirmed.</p>"
    )
    if overlay.claims_without_arrival:
        text += "<p>The log also names items that never arrived:</p>" + _table(
            ("Item", "Worker", "Said", "When"),
            (
                (
                    _e(c.obligation_id),
                    _e(c.worker_kind),
                    _e(c.claimed_status),
                    _e(c.claimed_at),
                )
                for c in overlay.claims_without_arrival
            ),
        )
    return text


def _percent(value: Optional[float]) -> str:
    if value is None:
        return "not measured"
    # Rounded up, so a limit is never shown lower than it is.
    return f"{-(-value * 10_000 // 1) / 100:.2f}%"


def _spot_check(report: WorkAccountingReport) -> str:
    check: SpotCheck = report.spot_check
    text = "<h2>Spot-check audit</h2>"
    if not check.population:
        return f"{text}<p>Nothing was confirmed, so there is nothing to spot-check.</p>"
    if check.checked == 0:
        text += (
            "<p><strong>Unmeasured.</strong> No person has checked these results "
            "yet, so this report gives no error rate.</p>"
        )
    else:
        text += (
            f"<p>A person checked {check.checked} of the {check.population} "
            f"confirmed items and found "
            f"{_plural(check.misses, 'wrong one', 'wrong ones')} "
            f"({_percent(check.measured_miss_rate)} of those checked).</p>"
        )
        bound = check.upper_error_bound_95
        if check.spot_check_status == "measured" and bound is not None:
            text += (
                f"<p>With 95% confidence, at most {_percent(bound)} of this "
                "report's confirmed items are wrong. The limit weighs each group "
                "below by its size. It says nothing about other work or later "
                "reports.</p>"
            )
        else:
            text += (
                "<p>This report gives no limit for all confirmed items, because "
                "not every group below was fully checked.</p>"
            )
        if check.unresolved_ids:
            text += (
                f"<p><strong>Incomplete.</strong> "
                f"{_plural(len(check.unresolved_ids), 'item', 'items')} in the sample "
                "without an answer. An unanswered item could be wrong.</p>"
            )
        if check.missed_ids:
            text += f"<p>Found wrong: {_e(', '.join(check.missed_ids))}</p>"
    text += _table(
        ("Group", "Items", "In the sample", "Checked", "Wrong", "At most wrong (95%)"),
        (
            (
                _e(_LABEL[s.disposition]),
                str(s.population),
                str(s.sampled),
                str(s.checked),
                str(s.misses),
                _percent(s.upper_error_bound_95),
            )
            for s in check.strata
        ),
    )
    if check.sample_ids:
        text += (
            "<p>Open each of these records and compare it with what arrived. "
            f"They were picked at random (seed {check.seed}).</p>"
            f"<p>{_e(', '.join(check.sample_ids))}</p>"
        )
    return text


def _everything(report: WorkAccountingReport) -> str:
    rows = (
        (
            str(i.row),
            _e(i.obligation_id),
            _e(_LABEL[i.disposition]),
            _e(i.explanation) + "".join(f"<div>{_e(n)}</div>" for n in i.notes),
            _e(_record_text(i) or "none"),
        )
        for i in report.accounting.items
    )
    return (
        "<h2>Every item</h2><details><summary>Show all "
        f"{report.accounting.received} received</summary>"
        + _table(("Line", "Item", "Result", "Why", "Record"), rows)
        + "</details>"
    )


def summary_line(report: WorkAccountingReport) -> str:
    """``300 received | 274 done & confirmed | ...`` as plain text."""

    counts = report.counts_by_disposition
    parts = [f"{report.accounting.received} received"]
    parts += [f"{counts[d]} {label}" for d, label in LABELS]
    return " | ".join(parts)


def _bar(report: WorkAccountingReport) -> str:
    counts = report.counts_by_disposition
    cells = [f"<div><b>{report.accounting.received}</b>received</div>"]
    for place, label in LABELS:
        look = ' class="look"' if place in _ATTENTION and counts[place] else ""
        cells.append(f"<div{look}><b>{counts[place]}</b>{escape(label)}</div>")
    return f'<div class="bar">{"".join(cells)}</div>'


def _badges(report: WorkAccountingReport) -> str:
    records = report.accounting.unmatched_destination_records
    out = []
    if records is None:
        out.append(("Unmatched destination records: not checked", False))
    else:
        out.append((f"Unmatched destination records: {len(records)}", bool(records)))
    unsure = report.accounting.uncertain_destination_records
    if unsure:
        out.append((f"Records with no certain arrival: {len(unsure)}", True))
    if report.spot_check.misses:
        out.append((f"Found wrong by a person: {report.spot_check.misses}", True))
    if report.worker_overlay is None:
        out.append(("False worker completion claims: no worker log", False))
    else:
        n = report.false_completion_items
        out.append((f"False worker completion claims: {n}", bool(n)))
    return "".join(
        f'<span class="badge{" look" if look else ""}">{escape(text)}</span>'
        for text, look in out
    )


def render_html(report: WorkAccountingReport) -> str:
    accounting = report.accounting
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<meta http-equiv="Content-Security-Policy" '
        "content=\"default-src 'none'; style-src 'unsafe-inline'\">"
        f"<title>{_e(accounting.title)}: work accounting</title>"
        f"<style>{_STYLE}</style></head><body>"
        f"<h1>{_e(accounting.title)}</h1>"
        f'<p class="quiet">Every item that arrived, checked against the '
        f"destination. Judged as of {_time(accounting.judged_at)}.</p>"
        + _bar(report)
        + _badges(report)
        + _attention(report)
        + _unmatched(report)
        + _workers(report)
        + _spot_check(report)
        + _everything(report)
        + "<h2>Report fingerprint</h2><p>SHA-256 of this report's contents. The "
        "JSON file carries the same value.</p>"
        f"<p><code>{_e(report.report_sha256)}</code></p></body></html>\n"
    )
