"""Build a run's ``record/run/v1`` statement: its lines, approval and evidence.

Part of :mod:`openadapt_flow.receipt_record`, which re-exports every name here.
"""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    Any,
    Mapping,
    Optional,
    Sequence,
)

from openadapt_flow.verdict import (
    Obligations,
    Result,
    Settlement,
    Status,
    Subject,
    settle,
)
from openadapt_flow.verdict_sites import verdict_site

if TYPE_CHECKING:
    from openadapt_types.job_spec import JobBinding

from openadapt_flow._receipt_run_dir import (
    ReceiptRecordError,
)

_SHA256 = re.compile(r"[a-f0-9]{64}")


def _occurrences(hashes: Sequence[Any]) -> list[Subject]:
    """One subject per contract hash, numbered per hash, so two effects with
    the same contract are two obligations."""

    seen: Counter[Any] = Counter()
    out = []
    for h in hashes:
        seen[h] += 1
        out.append(Subject(surface="effect", key=f"{h}#{seen[h]}"))
    return out


@verdict_site("receipt_record.line", classes="C1 C3")
def _line(
    index: int, result: Mapping[str, Any], ledger: Mapping[str, Any] | None
) -> dict[str, Any]:
    from openadapt_flow.check_level import CheckLevel, from_verification_tier

    evidence = result.get("effect_evidence") or []
    planned = list(result.get("effect_contract_hashes") or [])
    declared = Counter(planned)
    ledger_effects = ledger["effects"] if ledger is not None else []
    # A declared effect can lack a bound hash when the run stopped before the
    # reader ran. Keep the attempted write and withhold its verification.
    ledger_matches = (
        ledger is None
        or Counter(effect.get("contract_hash") for effect in ledger_effects) == declared
    )
    observed = Counter(item["effect_contract_hash"] for item in evidence)
    check = "not_checked"
    strength = "same_screen" if result.get("postconditions_ok") is True else "none"
    # A negative aggregate flag covers both a contradiction and an unavailable
    # reader. Only complete, contract-bound read evidence distinguishes them.
    if declared and ledger_matches and declared == observed:
        levels = [
            from_verification_tier(item["verification_tier"])
            if type(item.get("verification_tier")) is int
            else CheckLevel.UNCHECKED
            for item in evidence
        ]
        # The declared effects are the obligations; each read settles the
        # one its contract hash names. A read below UNCHECKED, or a verdict
        # nobody listed, is not checked.
        subjects = _occurrences([item["effect_contract_hash"] for item in evidence])
        results = [
            Result.from_code(
                subject,
                item["final_verdict"],
                held=frozenset({"confirmed"}),
                refuted=frozenset({"refuted"}),
            )
            if level > CheckLevel.UNCHECKED
            else Result.not_checked(subject, "unchecked read")
            for subject, item, level in zip(subjects, evidence, levels)
        ]
        settled = settle(
            Obligations.fix(_occurrences(planned), source="effect_contract_hashes"),
            results,
        )
        # Anything unread outranks a refutation: a line is refuted only when
        # every declared effect was read.
        label = settled.label(precedence=(Status.NOT_CHECKED, Status.REFUTED))
        if label is Status.REFUTED:
            check = "refuted"
        elif (
            label is Status.HELD
            and result.get("effect_verified") is True
            and all(item.get("observed_effect") == "present" for item in evidence)
            and (ledger is None or ledger.get("status") == "confirmed")
        ):
            check = "confirmed"
        if check != "not_checked":
            strength = (
                "read_back"
                if min(levels) >= CheckLevel.SYSTEM_OF_RECORD
                else "same_screen"
            )
    not_checked: list[str] = []
    if result.get("effect_approved_unverified") is True:
        not_checked.append("approved_unverified")
    if not declared and not ledger_effects:
        not_checked.append("effect_not_declared")
    if not result.get("effect_field_checks") and not _screen_read_every_field(result):
        not_checked.append("field_values")
    if result.get("postconditions_ok") is None:
        not_checked.append("postconditions")
    return {
        "step": index,
        "target_kind": "api" if result.get("actuation") == "api" else "gui",
        "operation": "irreversible_write"
        if result.get("risk") == "irreversible"
        else "write",
        "check": check,
        "strength": strength,
        "not_checked": not_checked,
    }


def _approval(
    report: Mapping[str, Any],
) -> tuple[Optional[dict[str, Any]], dict[str, Optional[str]]]:
    """``predicate.approval`` from the report's item-approval block, and its values.

    The source is Flow's approval binding (``report.approval``,
    ``openadapt.approval-mode-item/v1``): its mode, and each approved
    ``ItemApprovalRef``. The approver's id is committed, never shown.
    """
    block = report.get("approval")
    if not isinstance(block, Mapping):
        return None, {}
    mode = block.get("mode")
    if mode not in ("each_item", "problems_only", "not_gated"):
        return None, {}
    approved = [
        a
        for a in block.get("approvals") or []
        if isinstance(a, Mapping) and a.get("decision") == "approved"
    ]
    # The item's final decision decides: earlier "approved" answers never
    # make a declined, waiting or unanswered item read as approved.
    if mode == "not_gated" or block.get("decision") != "approved" or not approved:
        return {"mode": mode, "approver_kind": "none", "commitments": {}}, {}
    # The weakest approver counts: one delegate's answer among people's makes
    # the whole run "approved by an agent delegate", never "by a person".
    kind = (
        "person" if all(a.get("decided_by") == "human" for a in approved) else "agent"
    )
    ids = sorted(
        str(
            a.get("approver_id")
            or (a.get("approver") or {}).get("id")
            or a.get("approver_kind")
            or "unknown"
        )
        for a in approved
    )
    scope = sorted(str(a.get("request_sha256", "")) for a in approved)
    values: dict[str, Optional[str]] = {
        "approval.principal": f"{kind}:pr-"
        + hashlib.sha256("\n".join(ids).encode("utf-8")).hexdigest()[:16],
        "approval.scope": hashlib.sha256("\n".join(scope).encode("utf-8")).hexdigest(),
    }
    return {"mode": mode, "approver_kind": kind, "commitments": {}}, values


def _write_lines(report: Mapping[str, Any], results: list[Any]) -> list[dict[str, Any]]:
    from openadapt_types.receipt import MAX_LINES

    from openadapt_flow.ir import StepResult
    from openadapt_flow.transaction import _attempt_state, _is_consequential_result

    # ChangeLedgerEntry.position counts executed (non-skipped) results. A
    # position, unlike the step ID alone, also identifies repeated loop steps.
    ledger = report.get("change_ledger", [])
    if not isinstance(ledger, list) or not all(
        isinstance(row, Mapping)
        and type(row.get("position")) is int
        and row["position"] > 0
        for row in ledger
    ):
        raise ReceiptRecordError("invalid_change_ledger", "invalid position")
    rows = {row["position"]: row for row in ledger}
    if len(rows) != len(ledger):
        raise ReceiptRecordError("invalid_change_ledger", "duplicate position")
    position = 0
    lines = []
    for index, result in enumerate(results):
        if result.get("skipped") is True:
            continue
        position += 1
        row = rows.pop(position, None)
        if row is not None and row["step_id"] != result.get("step_id"):
            raise ReceiptRecordError("invalid_change_ledger", "step mismatch")
        step = StepResult.model_validate(result)
        if _attempt_state(step) == "not_actuated":
            if row is not None:
                raise ReceiptRecordError("invalid_change_ledger", "undelivered step")
            continue
        if row is not None or _is_consequential_result(step):
            lines.append(_line(index, result, row))
    if rows:
        raise ReceiptRecordError("invalid_change_ledger", "missing result")
    if len(lines) > MAX_LINES:
        raise ReceiptRecordError(
            "too_many_writes", "the complete write list exceeds the receipt limit"
        )
    return lines


@verdict_site("receipt_record.lines", classes="C2 C3")
def _tally_lines(
    lines: Sequence[Mapping[str, Any]],
) -> tuple[dict[str, int], Settlement]:
    """The receipt's line counts and their settlement: every line is one
    obligation. A check nobody listed counts as not checked, so the three
    counts always add up to the number of lines."""

    subjects = [Subject(surface="line", key=str(n)) for n in range(len(lines))]
    settled = settle(
        Obligations.fix(subjects, source="lines"),
        [
            Result.from_code(
                subject,
                line.get("check"),
                held=frozenset({"confirmed"}),
                refuted=frozenset({"refuted"}),
            )
            for subject, line in zip(subjects, lines)
        ],
    )
    confirmed, refuted = len(settled.held), len(settled.refuted)
    tally = {
        "confirmed": confirmed,
        "refuted": refuted,
        "not_checked": settled.total - confirmed - refuted,
    }
    return tally, settled


#: Signed per-write receipts a run folder may hold, each one line.
_EVIDENCE_GLOBS = (
    ("tx_receipt", "tx-receipt.cose"),
    ("write_receipt", "*.receipt.cbor"),
)
_EVIDENCE_CHECK: dict[str, tuple[str, str, list[str]]] = {
    "CONFIRMED": ("confirmed", "read_back", []),
    "REFUTED": ("refuted", "read_back", []),
}


def _verified_verdict(
    kind: str,
    path: Path,
    data: bytes,
    run_dir: Path,
    public_raw: Optional[bytes],
) -> Optional[str]:
    """The verdict of an evidence receipt that verifies, else None.

    A write receipt must verify against this computer's key; a transaction
    receipt against the signing key of its own workdir inside this run."""
    if kind == "write_receipt":
        if public_raw is None:
            return None
        from openadapt_flow.write_receipt import verify

        return str(
            verify(data, issuer_public=public_raw, log_public=None).payload.verdict
        )
    from cryptography.hazmat.primitives import serialization

    from openadapt_flow.tx.receipt import _SIGNER_KEY_FILENAME, verify_tx_receipt

    root = Path(run_dir).resolve()
    for parent in Path(path).resolve().parents:
        if root not in (parent, *parent.parents):
            break
        key_file = parent / _SIGNER_KEY_FILENAME
        if key_file.is_file():
            from cryptography.hazmat.primitives.asymmetric.ed25519 import (
                Ed25519PrivateKey,
            )

            key = serialization.load_pem_private_key(key_file.read_bytes(), None)
            if not isinstance(key, Ed25519PrivateKey):
                return None
            return str(verify_tx_receipt(path, key.public_key()).get("outcome"))
    return None


def evidence_lines(
    run_dir: Optional[Path],
    first_step: int,
    *,
    public_raw: Optional[bytes] = None,
) -> list[dict[str, Any]]:
    """One line per transaction or write receipt in ``run_dir``, by digest.

    The line copies the receipt's own verdict (``CONFIRMED``, ``REFUTED``;
    anything else is ``not_checked``/``uncertain``). Its ``evidence.sha256``
    names the receipt file, which verifies on its own (``openadapt verify``).
    """
    if run_dir is None or not Path(run_dir).is_dir():
        return []
    found: list[tuple[str, Path]] = []
    for kind, pattern in _EVIDENCE_GLOBS:
        found += [
            (kind, p) for p in sorted(Path(run_dir).rglob(pattern)) if p.is_file()
        ]
    lines: list[dict[str, Any]] = []
    # Every file counts (truncation class): the caller's line limit decides
    # what a receipt can show, never a silent cut here.
    for offset, (kind, path) in enumerate(found):
        data = path.read_bytes()
        verdict = None
        try:
            # Unverified-evidence class: a verdict is promoted only from a
            # receipt whose signature verifies; anything else is not checked.
            verdict = _verified_verdict(kind, path, data, Path(run_dir), public_raw)
        except Exception:  # noqa: BLE001 - unverifiable: the line says not checked
            verdict = None
        check, strength, not_checked = _EVIDENCE_CHECK.get(
            str(verdict), ("not_checked", "none", ["uncertain"])
        )
        lines.append(
            {
                "step": first_step + offset,
                "target_kind": "api",
                "operation": "write",
                "check": check,
                "strength": strength,
                "not_checked": list(not_checked),
                "evidence": {"kind": kind, "sha256": hashlib.sha256(data).hexdigest()},
            }
        )
    return lines


def _job_binding(value: Any) -> Optional[dict[str, Any]]:
    """``predicate.job_binding`` from what the caller passed, or a refusal.

    A binding is never dropped: one that isn't valid, or that the installed
    openadapt-types can't sign, refuses the receipt."""
    if value is None:
        return None
    try:
        from openadapt_types.job_spec import JobBinding
    except ImportError as exc:
        raise ReceiptRecordError(
            "job_binding_unsupported", "openadapt-types is too old to sign one"
        ) from exc
    try:
        return JobBinding.model_validate(value).wire_dict()
    except ValueError:
        # Not chained: the validation error quotes the caller's values.
        raise ReceiptRecordError("invalid_job_binding") from None


def build_statement(
    report: Mapping[str, Any],
    report_sha256: str,
    *,
    flow_version: Optional[str] = None,
    salt: Any = None,
    run_dir: Optional[Path] = None,
    evidence_key: Optional[bytes] = None,
    job_binding: Optional["JobBinding | Mapping[str, Any]"] = None,
) -> tuple[dict[str, Any], dict[str, dict[str, str]]]:
    """The ``record/run/v1`` statement for a run report, and its private openings.

    ``job_binding`` (:class:`openadapt_types.job_spec.JobBinding`, or a mapping
    of its fields) names the job, work item and attempt the run was; it is left
    out of the statement when None."""
    from openadapt_types import receipt as r

    from openadapt_flow.public_seal import _checks, _hour, _int

    results = report.get("results")
    if not isinstance(results, list) or not all(
        isinstance(x, Mapping) for x in results
    ):
        raise ReceiptRecordError("invalid_results", "expected the ordered run results")
    try:
        lines = _write_lines(report, results)
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise ReceiptRecordError("invalid_write_evidence") from exc
    # Signed per-write evidence receipts in the run folder join the lines;
    # every one counts against the limit and decides the outcome.
    lines += evidence_lines(run_dir, len(results), public_raw=evidence_key)
    if len(lines) > r.MAX_LINES:
        raise ReceiptRecordError(
            "too_many_writes", "the complete write list exceeds the receipt limit"
        )
    tally, settled = _tally_lines(lines)
    outcome, reason = r.receipt_outcome(report.get("execution_outcome"))
    if outcome == "VERIFIED" and results and "change_ledger" not in report:
        outcome, reason = "UNKNOWN", "incomplete_write_coverage"
    # A run that wrote nothing has no line to check; any line that isn't
    # confirmed keeps the run from VERIFIED.
    if outcome == "VERIFIED" and settled.total and not settled.passes:
        outcome, reason = "UNKNOWN", "unverified_write"
    from openadapt_flow.check_level import VERIFIED_WORD

    scope = _evidence_scope(report, outcome, lines)
    has_readback = isinstance(report.get("readback"), Mapping)
    if scope is None and outcome == VERIFIED_WORD and (has_readback or lines):
        # Receipts say VERIFIED only on a level 3 or 4 read (check_level). A
        # report with writes but no readback block states no level at all:
        # only a run that wrote nothing keeps the older shape.
        outcome, reason = (
            ("UNKNOWN", "below_verified_level")
            if has_readback
            else ("UNKNOWN", "incomplete_write_coverage")
        )
        scope = _evidence_scope(report, outcome, lines)
    bundle = report.get("bundle_content_digest")
    bundle = bundle if isinstance(bundle, str) and _SHA256.fullmatch(bundle) else None
    version = bundle or report_sha256
    subject = [{"name": "report.json", "digest": {"sha256": report_sha256}}]
    try:
        subject.append(
            {
                "name": "report.canonical",
                "digest": {"sha256": r.report_canonical_sha256(report)},
            }
        )
    except ValueError:  # a report JSON can't express canonically: file digest only
        pass
    if bundle:
        subject.append({"name": "bundle", "digest": {"sha256": bundle}})
    name = report.get("workflow_name")
    values: dict[str, Optional[str]] = {
        "program_name": name
        if isinstance(name, str) and r.DISCLOSURE_FIELDS["program_name"].fullmatch(name)
        else None,
        "flow_version": flow_version
        if flow_version and r.DISCLOSURE_FIELDS["flow_version"].fullmatch(flow_version)
        else None,
        "run_id": None,
    }
    run_id = report.get("run_id")
    if isinstance(run_id, str) and r.DISCLOSURE_FIELDS["run_id"].fullmatch(run_id):
        values["run_id"] = run_id
    approval, approval_values = _approval(report)
    commitments, openings = r.make_openings({**values, **approval_values}, salt=salt)
    if approval is not None:
        approval["commitments"] = {
            path.split(".", 1)[1]: commitments.pop(path) for path in approval_values
        }
    checks = _checks(report)
    statement: dict[str, Any] = {
        "_type": r.STATEMENT_TYPE,
        "subject": subject,
        "predicateType": r.PREDICATE_TYPE,
        "predicate": {
            "program": {"id": r.program_id(name, version), "version_sha256": version},
            "started_hour": _hour(report.get("started_at")) or "1970-01-01T00:00:00Z",
            "outcome": outcome,
            "reason_code": reason,
            "steps": {
                "total": len(results),
                "ok": sum(1 for x in results if x.get("ok") is True),
            },
            "lines": lines,
            "checks": {
                **{
                    k: {
                        "required": v["required"],
                        "confirmed": min(v["confirmed"], v["required"]),
                    }
                    for k, v in checks.items()
                },
                "lines_confirmed": tally["confirmed"],
                "lines_refuted": tally["refuted"],
                "lines_not_checked": tally["not_checked"],
            },
            "model_calls": _int(report.get("model_calls")),
            "disclosure": {
                "version": r.PUBLIC_DISCLOSURE_VERSION,
                "commitments": commitments,
            },
            **({"evidence_scope": scope} if scope is not None else {}),
        },
    }
    if approval is not None:
        statement["predicate"]["approval"] = approval
    binding = _job_binding(job_binding)
    if binding is not None:
        statement["predicate"]["job_binding"] = binding
    return statement, openings


def readback_block(report: Mapping[str, Any]) -> Optional[dict[str, Any]]:
    """The ``readback`` block for a report written as a mapping (not through
    the replayer), by the replayer's rule
    (:func:`openadapt_flow.readback_ladder.summarize_report`); None for a run
    that made no save. A producer that writes its own ``report.json`` with
    writes adds it, or its receipt can't say VERIFIED (#2855)."""

    from types import SimpleNamespace

    from openadapt_flow.readback_ladder import summarize_report
    from openadapt_flow.verification import VerificationTier

    results = []
    for result in report.get("results") or ():
        if not isinstance(result, Mapping):
            continue
        evidence = [
            SimpleNamespace(
                verification_tier=e.get("verification_tier"),
                final_verdict=e.get("final_verdict"),
                observed_effect=e.get("observed_effect"),
            )
            for e in result.get("effect_evidence") or ()
            if isinstance(e, Mapping)
        ]
        results.append(
            SimpleNamespace(
                step_id=result.get("step_id"),
                effect_evidence=evidence,
                effect_contract_hashes=list(result.get("effect_contract_hashes") or ()),
                post_save_screen=result.get("post_save_screen"),
            )
        )
    return summarize_report(
        SimpleNamespace(results=results), VerificationTier.IMMEDIATE_SCREEN
    )


def _saves_from_results(report: Mapping[str, Any]) -> list[dict[str, Any]]:
    """One ``{step_id, checked_how}`` per write result, from its own effect
    evidence and post-save screen check (:func:`readback_block`)."""

    return [
        {"step_id": save["step_id"], "checked_how": save["checked_how"]}
        for save in (readback_block(report) or {}).get("saves") or ()
    ]


def _screen_read_every_field(result: Mapping[str, Any]) -> bool:
    """Whether the save's post-save screen check read every intended value
    field by field and found it, with the form closed and no error."""

    try:
        from openadapt_types.check_level import ScreenCheck
    except ImportError:  # pragma: no cover - openadapt-types before 0.25
        return False
    check = ScreenCheck.from_mapping(result.get("post_save_screen"))
    return check is not None and check.complete


def _evidence_scope(
    report: Mapping[str, Any], outcome: str, lines: Sequence[Mapping[str, Any]] = ()
) -> Optional[dict[str, Any]]:
    """The run's evidence-scope block, or None when it can't be stated.

    None for a ``VERIFIED`` receipt whose evidence doesn't reach the word
    ``VERIFIED`` (the caller then lowers the outcome), and for a ``VERIFIED``
    report with no ``readback`` block. The caller keeps the earlier receipt
    shape for that only when the run has no write lines.
    """
    try:
        from openadapt_types.evidence_scope import predicate_evidence_scope_problem
    except ImportError:  # pragma: no cover - pre-0.24.3 published openadapt-types shim
        return None

    from openadapt_flow.check_level import VERIFIED_WORD
    from openadapt_flow.evidence_basis import evidence_scope_for_run

    readback = report.get("readback")
    readback = readback if isinstance(readback, Mapping) else None
    if readback is None and outcome == VERIFIED_WORD:
        return None
    # Each save's post-save screen check, from the write's own result (never
    # the summary), keyed by its step. A step that ran more than once (a
    # loop) earns nothing: its key is left out, so its save has no check.
    screen_checks: dict[str, Any] = {}
    repeated: set[str] = set()
    for result in report.get("results") or ():
        if not isinstance(result, Mapping) or not result.get("effect_contract_hashes"):
            continue
        step = str(result.get("step_id"))
        if step in screen_checks or step in repeated:
            repeated.add(step)
            screen_checks.pop(step, None)
            continue
        if isinstance(result.get("post_save_screen"), Mapping):
            screen_checks[step] = result["post_save_screen"]
    if readback is not None:
        # Which saves need a screen check comes from the writes themselves,
        # never from the summary: a summary that leaves a write out, or
        # states a stronger level for it, can't excuse its missing check.
        saves = _saves_from_results(report)
        readback = dict(readback, saves=saves)
        if saves:
            # The run's level is its weakest write's, from the writes too.
            from openadapt_flow.check_level import CheckLevel

            readback["checked_how"] = min(
                CheckLevel.from_label(s["checked_how"]) for s in saves
            ).label
    try:
        scope = evidence_scope_for_run(readback, outcome, screen_checks=screen_checks)
    except ValueError:
        return None
    if predicate_evidence_scope_problem(
        {"outcome": outcome, "lines": list(lines), "evidence_scope": scope}
    ):
        return None
    return scope
