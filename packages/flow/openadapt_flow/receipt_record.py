"""Write and verify a run's receipt (``record/run/v1``) in its run folder.

After every run, with any outcome, Flow writes:

* ``receipt.json``: a DSSE envelope over a ``record/run/v1`` statement,
  signed with this computer's key (the same key the older offline Seal used);
* ``receipt.private.json``: the salts and values behind the statement's
  commitments (mode 0600; never uploaded).

The statement holds digests, enums, counts and salted commitments only. It
never holds a screenshot, a typed value, a URL or page text; the report and
bundle appear only by SHA-256. Each write the run made is one line, with its
check, the check's strength and what it didn't check. Signing isn't grading:
a stopped run gets a receipt, and its outcome is copied, never upgraded.

The schema, verifier and vectors live in :mod:`openadapt_types.receipt`.
"""

from __future__ import annotations

import base64
import errno
import hashlib
import json
import os
import re
import stat
import threading
from collections import Counter
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Iterator,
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
    from openadapt_types.receipt import ReceiptVerification, RoleKey

    from openadapt_flow.ir import RunReport
    from openadapt_flow.runtime.durable.checkpoint import RunManifest
    from openadapt_flow.seal_keys import SealSigner

RECEIPT_FILE = "receipt.json"
PRIVATE_FILE = "receipt.private.json"
CARD_FILE = "receipt.card.json"
ENV_MODE = "OPENADAPT_RECEIPT"
_SHA256 = re.compile(r"[a-f0-9]{64}")


class ReceiptRecordError(RuntimeError):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code


def mode_enabled(env: Optional[Mapping[str, str]] = None) -> bool:
    """On by default; ``OPENADAPT_RECEIPT=off`` turns it off."""
    env = os.environ if env is None else env
    return env.get(ENV_MODE, "on").strip().lower() not in ("0", "off", "false", "no")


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


def build_statement(
    report: Mapping[str, Any],
    report_sha256: str,
    *,
    flow_version: Optional[str] = None,
    salt: Any = None,
    run_dir: Optional[Path] = None,
    evidence_key: Optional[bytes] = None,
) -> tuple[dict[str, Any], dict[str, dict[str, str]]]:
    """The ``record/run/v1`` statement for a run report, and its private openings."""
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
    if (
        scope is None
        and outcome == VERIFIED_WORD
        and isinstance(report.get("readback"), Mapping)
    ):
        # Receipts say VERIFIED only on a level 3 or 4 read (check_level).
        outcome, reason = "UNKNOWN", "below_verified_level"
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
    return statement, openings


def _saves_from_results(report: Mapping[str, Any]) -> list[dict[str, Any]]:
    """One ``{step_id, checked_how}`` per write result, from its own effect
    evidence and post-save screen check, by the same rule the run report's
    ``readback`` block uses (:func:`openadapt_flow.readback_ladder.summarize_report`)."""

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
    summary = summarize_report(
        SimpleNamespace(results=results), VerificationTier.IMMEDIATE_SCREEN
    )
    return [
        {"step_id": save["step_id"], "checked_how": save["checked_how"]}
        for save in (summary or {}).get("saves") or ()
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
    report with no ``readback`` block (made no save, or written before the
    block existed), which keeps its earlier receipt shape.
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


def _write(path: Path, payload: Mapping[str, Any], *, private: bool = False) -> None:
    """Publish a receipt file: in an encrypted run (the default) the receipt
    is a structural file of its set, the private openings and the card are
    sealed with it; in plaintext it is owner-only until it is complete."""
    data = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    publish_file(path, data, mode=0o600 if private else 0o644)


def write_receipt_record(
    run_dir: Path,
    *,
    signer: Optional["SealSigner"] = None,
    home: Optional[Path] = None,
    flow_version: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
    expected_report: Optional["RunReport"] = None,
    handoff_ledgers: Sequence[Any] = (),
    synthetic: bool = False,
) -> dict[str, Any]:
    """Write ``receipt.json`` and ``receipt.private.json`` for a finished run.

    ``handoff_ledgers`` (``openadapt_flow.handoffs.HandoffLedger``): the run's
    handoffs in them go on the receipt as counterparty confirmation lines.

    A run on a synthetic app (the tutorial, ``replay --demo-app``) says so in
    its own report (``synthetic_app``); ``synthetic`` says it too. Either way
    the receipt is signed with the demo key
    (:func:`openadapt_flow.offline_seal.demo_signer_for`), never this
    computer's Seal key, so it can't pass for proof about a real system. A
    ``signer`` can't be combined with it.

    Idempotent: an existing receipt over the same report bytes is kept. A
    receipt over different bytes is never silently replaced.
    """
    return _signed_receipt(
        Path(run_dir),
        signer,
        home,
        flow_version,
        env,
        expected_report,
        handoff_ledgers,
        synthetic,
    )[0]


#: The receipt locks this thread holds (run identity to depth and the
#: physical run the outermost hold pinned).
_HELD = threading.local()


def _forget_inherited_holds() -> None:
    """In a child just forked: forget the parent's receipt-lock holds (the
    lock descriptors themselves are closed by
    :func:`~.sealed_maintenance._drop_inherited_locks`)."""
    _HELD.__dict__.clear()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_forget_inherited_holds)


def _held() -> dict[Any, list[Any]]:
    """This thread's receipt-lock holds in this process alone: a child
    forked inside a hold inherits the thread's table, never its holds (it
    waits for the lock like any other process)."""
    tables: dict[int, dict[Any, list[Any]]] = _HELD.__dict__.setdefault("depth", {})
    return tables.setdefault(os.getpid(), {})


#: A plaintext run's receipt lock, inside the run directory itself.
LOCK_FILE = ".receipt.lock"


@contextmanager
def receipt_lock(run_dir: Path) -> Iterator[Path]:
    """The one per-run lock the receipt writer and
    :func:`~openadapt_flow.offline_seal.seal_run` both hold, so a receipt and
    a Seal are never published on one run by two signers at once.

    Gives the physical run directory it pinned: every read and write under
    the hold goes through it, never through the caller's name for the run,
    which may be a link retargeted at another run meanwhile. The caller's
    name is checked first as it was given (a symbolic link, junction or
    ``..`` inside a sealed set refuses, :class:`~.sealed_set.SealedSetError`),
    never after resolving it, which would erase the step that leaves the set.
    On POSIX the run directory is held open for the whole hold, and
    :func:`publish_file` writes through that handle: a run renamed away and
    replaced at its name meanwhile is never written into.

    A plaintext run's lock is :data:`LOCK_FILE` inside the run, so only the
    run directory need be writable (a read-only parent, a mount point); an
    encrypted run's is the file beside it
    (:func:`~.sealed_maintenance.run_lock_path`), never a file of its sealed
    set. Either is derived from the run alone, so two processes with
    different ``OPENADAPT_SEALED_LOCK_DIR``, at-rest homes, ``TMPDIR`` or
    ``HOME`` take the same one, on Windows too. Reentrant in one thread, by
    the run's device and inode (any spelling of it, another case on a
    case-insensitive disk included) or the physical path it pinned: a caller
    that holds it across a state change and the report it publishes (an
    attended rejection) saves that report under the same hold."""
    from openadapt_flow import sealed_set

    # The name is checked against sealed sets as given, before any
    # resolution and before reentry: a held run is never reached by a name
    # that leaves a set.
    sealed_set.sealed_root(Path(run_dir) / LOCK_FILE)
    # A run this thread holds is found by what the name given reaches on
    # disk (its device and inode, the kernel resolving every link and
    # ``..`` in turn), never by a lexical spelling; a name a hold was taken
    # or reentered by that now reaches another directory refuses
    # (``run_replaced``) while that context is active.
    entry = _reentered(Path(run_dir))
    if entry is not None:
        # The path given back is the hold's: it must still name the run held
        # (renamed away and another put at its name refuses, ``run_replaced``).
        _check_pinned(entry[1], entry[2], entry[5])
        spelling = _spelling(Path(run_dir))
        bound = spelling not in entry[4]
        entry[4].add(spelling)
        entry[0] += 1
        try:
            yield entry[1]
        finally:
            entry[0] -= 1
            if bound:
                entry[4].discard(spelling)
        return
    pinned = Path(os.path.realpath(os.fspath(run_dir)))
    held = _held()
    # Sealed or plaintext is decided once, on the directory the handle
    # holds, and the lock is chosen by it: a name switched between a sealed
    # run and a plaintext directory meanwhile refuses, and every locked
    # write reads the mode from the hold, never re-classified.
    late: list[Callable[[], Optional[int]]] = []
    with _pin_directory(pinned, late) as handle:
        # The identity taken now is the hold's: every later check (before
        # the lock file is made, after locking, on reentry) compares the
        # name against it, never against a fresh look at the pinned path
        # (which, without a handle, is whatever is at that name now).
        key = _run_identity(pinned, handle)
        if late and not isinstance(key, tuple):
            # Still missing when identified; one there now (a sealed run
            # renamed into place included) is pinned and identified through
            # its handle below, never held by its name alone.
            key = _run_identity(pinned)
        if late and isinstance(key, tuple):
            # Made after the first pin found nothing: pinned now (on POSIX
            # its handle is the hold's), and checked to be the run
            # identified, before anything else (``run_replaced``).
            handle = late[0]()
            if _run_identity(pinned, handle) != key:
                raise ReceiptRecordError(
                    "run_replaced", f"{pinned} changed before it was pinned"
                )
            _check_pinned(pinned, handle, key)
        sealed = _classify_pinned(pinned, handle, key)
        if late and sealed and not isinstance(key, tuple):
            # A sealed run that arrived after both looks found nothing is
            # never held by its name alone: pinned through its handle now
            # and checked to be the run identified, or refused.
            key = _run_identity(pinned)
            if not isinstance(key, tuple):
                raise ReceiptRecordError(
                    "run_replaced", f"{pinned} came and went before it was pinned"
                )
            handle = late[0]()
            if _run_identity(pinned, handle) != key:
                raise ReceiptRecordError(
                    "run_replaced", f"{pinned} changed before it was pinned"
                )
            sealed = _classify_pinned(pinned, handle, key)
        with _take_receipt_lock(pinned, sealed, handle, key):
            if _classify_pinned(pinned, handle, key) != sealed:
                raise ReceiptRecordError(
                    "run_replaced", f"{pinned} changed sealed or plaintext"
                )
            if not isinstance(key, tuple) and os.path.lexists(pinned):
                # Held as missing: a run there now arrived unpinned.
                raise ReceiptRecordError(
                    "run_replaced", f"{pinned} arrived after it was locked"
                )
            held[key] = [1, pinned, handle, sealed, {_spelling(Path(run_dir))}, key]
            try:
                yield pinned
            finally:
                del held[key]


def _spelling(given: Path) -> str:
    """``given`` as the caller spelled it, made absolute but never collapsed
    (``link/..`` is not ``.`` when ``link`` is a link)."""
    raw = os.fspath(given)
    return os.path.normcase(
        raw if os.path.isabs(raw) else os.path.join(os.getcwd(), raw)
    )


def _classify_pinned(pinned: Path, handle: Optional[int], identity: Any = None) -> bool:
    """Whether the run the handle holds (without one, the run whose device
    and inode are ``identity``) is written through a sealed set, classified
    by its name and checked, before and after, to be about that very
    directory (``run_replaced`` once the name is another)."""
    from openadapt_flow import sealed_set

    _check_pinned(pinned, handle, identity)
    sealed = sealed_set.is_sealed_path(pinned) or bool(sealed_set.active_writer(pinned))
    _check_pinned(pinned, handle, identity)
    return sealed


def _reentered(given: Path) -> Optional[list[Any]]:
    """This thread's hold on the directory ``given`` reaches on disk (its
    device and inode, matched against each hold's open handle), else None.
    A name a hold was taken by, or the run it pinned, that now reaches
    another directory (a parent or the run retargeted, the run renamed
    away) refuses (``run_replaced``), never locked as that other run."""
    held = _held()
    if not held:
        return None
    try:
        found: Optional[os.stat_result] = os.stat(given)
    except OSError:
        found = None
    reached = None if found is None else (found.st_dev, found.st_ino)
    spelling = _spelling(given)
    # A name a hold was taken by stays bound to that hold: reaching another
    # run (another held one included) refuses, never re-enters it.
    for entry in held.values():
        if spelling in entry[4] or spelling == _spelling(entry[1]):
            if reached is None or entry[5] != reached:
                raise ReceiptRecordError(
                    "run_replaced", f"{given} is no longer the run directory locked"
                )
            return entry
    for entry in held.values():
        if reached is not None and entry[5] == reached:
            return entry
    return None


def _held_at(pinned: Path) -> Optional[list[Any]]:
    """This thread's hold whose pinned run is ``pinned`` (by path: the run
    may have been renamed away, and its name now another directory)."""
    held = _held()
    return next((e for e in held.values() if e[1] == pinned), None)


@contextmanager
def _pin_directory(
    run: Path, late: Optional[list[Callable[[], Optional[int]]]] = None
) -> Iterator[Optional[int]]:
    """An open handle on the run directory ``run`` (POSIX; None elsewhere,
    or when it isn't there yet), never through a link. On Windows the run
    is held open instead without delete sharing
    (:func:`~.private_file.pin_windows_directory`), so it can't be renamed
    away or replaced for the whole hold; that handle is no ``dir_fd``, so
    None is given. A run not there yet puts in ``late`` the call that pins
    it for the rest of the context once it is, and gives its handle (one
    that is gone again, or can't be pinned, refuses ``run_replaced`` on
    either platform)."""
    from openadapt_flow.private_file import _windows

    with ExitStack() as stack:
        found, handle = _pin_once(run, stack)
        if not found and late is not None:

            def pin_now() -> Optional[int]:
                try:
                    again, pinned = _pin_once(run, stack)
                except OSError as exc:  # PrivateFileError, a link, no directory
                    raise ReceiptRecordError(
                        "run_replaced", f"{run} can't be pinned: {exc}"
                    ) from exc
                if not again:
                    raise ReceiptRecordError(
                        "run_replaced", f"{run} is gone before it was pinned"
                    )
                return pinned

            late.append(pin_now)
        yield None if _windows() else handle


def _pin_once(run: Path, stack: ExitStack) -> tuple[bool, Optional[int]]:
    """Pin ``run`` for the rest of ``stack`` (:func:`_pin_directory`):
    whether it was there, and its POSIX handle."""
    from openadapt_flow.private_file import _windows, pin_windows_directory

    if _windows():
        return bool(stack.enter_context(pin_windows_directory(run))), None
    directory = getattr(os, "O_DIRECTORY", 0)
    if os.name != "posix" or not directory:
        return True, None
    try:
        handle = os.open(run, os.O_RDONLY | directory | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        return False, None
    stack.callback(os.close, handle)
    return True, handle


def _check_pinned(run: Path, handle: Optional[int], identity: Any = None) -> None:
    """Refuse (``run_replaced``) when ``run`` no longer names the directory
    the hold pinned: it was renamed away and another put at its name.
    Without a handle (Windows) ``run`` is checked against the device and
    inode the hold took, ``identity``, when it has one."""
    if handle is None and not isinstance(identity, tuple):
        return
    try:
        found = os.stat(run)
        if handle is None:
            same = (found.st_dev, found.st_ino) == identity
        else:
            same = os.path.samestat(found, os.fstat(handle))
    except OSError:
        same = False
    if not same:
        raise ReceiptRecordError(
            "run_replaced", f"{run} is no longer the run directory locked"
        )


def held_directory(run: Path) -> Optional[int]:
    """The open handle this thread's :func:`receipt_lock` holds on ``run``
    (the physical run it gave), else None; refused (``run_replaced``) once
    ``run`` names another directory, so nothing is classified, read or
    written by a name that has left the run. A write through the handle
    still lands in the run held, never in a replacement, if the run is
    replaced after this check."""
    entry = _held_at(Path(run))
    if entry is None:
        return None
    _check_pinned(Path(run), entry[2], entry[5])
    return entry[2]


def held_sealed(run: Path) -> bool:
    """Whether the run ``run`` is written through its sealed set: as bound
    when this thread's :func:`receipt_lock` took it (checked first to still
    be the run held), else classified now."""
    from openadapt_flow import sealed_set

    entry = _held_at(Path(run))
    if entry is None:
        return sealed_set.is_sealed_path(Path(run))
    _check_pinned(Path(run), entry[2], entry[5])
    return bool(entry[3])


def publish_file(
    path: Path,
    data: bytes,
    *,
    mode: int = 0o600,
    overwrite: bool = True,
    before_replace: Optional[Callable[[], None]] = None,
    expected: Optional[bytes] = None,
    exchange: Optional[Callable[[str, Optional[int]], None]] = None,
    after_replace: Optional[Callable[[], None]] = None,
) -> bool:
    """Publish ``data`` as ``path``, a file of a run, whole or not at all
    (:func:`~.private_file.write_private_atomically`): through the run's
    sealed set when it is encrypted, once the run is checked to be the one
    locked; in plaintext through the handle :func:`receipt_lock` holds on
    it, so a run renamed away and replaced meanwhile is never written into.
    With ``overwrite=False`` an existing file is kept (False), checked as
    the bytes take the name (in a sealed run inside the writer's own
    mutation-lock hold), never by a look before it.
    ``before_replace`` runs right before the bytes take the name (staged and
    fsynced first in plaintext; inside the sealed writer's mutation lock,
    right before the file and index are committed, when encrypted); when it
    raises, nothing is published.

    Encrypted, the set's directory must still be the run this thread's
    :func:`receipt_lock` holds, checked inside the writer's hold before
    anything is staged and again right before the index is written
    (``run_replaced``: nothing is written into a run put at its name), and
    ``expected`` replaces only a file still holding exactly those bytes
    (False otherwise). In plaintext ``exchange`` swaps the bytes in and
    checks the file displaced, swapping it back when the check raises
    (nothing is replaced where there is no swap); ``after_replace`` checks
    something else once the bytes take the name by a swap, swapped back
    when it raises (nothing is replaced where there is no swap either)
    (:func:`~.private_file.write_private_atomically`)."""
    from openadapt_flow import sealed_set
    from openadapt_flow.private_file import write_private_atomically

    handle = held_directory(path.parent)
    if held_sealed(path.parent):
        entry = _held_at(path.parent)
        identity = entry[5] if entry is not None else None
        root_identity, check, parent_identity = _sealed_pins(
            path,
            identity if isinstance(identity, tuple) else None,
            handle,
            before_replace,
        )
        # Never plaintext; the checks run inside the set's mutation lock.
        try:
            return sealed_set.write_bytes(
                path,
                data,
                sealed_only=True,
                before_replace=check,
                overwrite=overwrite,
                expected=expected,
                root_identity=root_identity,
                parent_identity=parent_identity,
            )
        except sealed_set.SealedSetReplaced as exc:
            raise ReceiptRecordError("run_replaced", str(exc)) from exc
    if expected is not None:
        raise ValueError("expected bytes are checked in an encrypted run only")
    return write_private_atomically(
        path.parent,
        path.name,
        data,
        dir_fd=handle,
        mode=mode,
        overwrite=overwrite,
        before_replace=before_replace,
        exchange=exchange,
        after_replace=after_replace,
    )


def _sealed_pins(
    path: Path,
    identity: Optional[tuple[int, int]],
    handle: Optional[int],
    before: Optional[Callable[[], None]],
) -> tuple[
    Optional[tuple[int, int]],
    Optional[Callable[[], None]],
    Optional[tuple[int, int]],
]:
    """The identity the sealed set holding ``path`` is checked against, the
    check to run in its writer's hold, and the identity ``path``'s own
    directory is checked against, for a run (``path.parent``) pinned with
    ``identity``: the run's when the run is the set's own directory; when
    the run lies inside the set (a bundle's qualification report), the
    set's directory's own identity, the run checked against its pin now
    and again in the hold (``run_replaced``), and the run's pin for the
    directory the writer writes into through its handle."""
    from openadapt_flow import sealed_set

    if identity is None:
        return None, before, None
    root, rel = sealed_set._locate(path)
    if root is None or "/" not in rel:
        return identity, before, None
    run = path.parent
    _check_pinned(run, handle, identity)
    try:
        found = os.lstat(root)
    except OSError as exc:
        raise ReceiptRecordError("run_replaced", f"{root} is gone: {exc}") from exc

    def check() -> None:
        _check_pinned(run, handle, identity)
        if before is not None:
            before()

    return (found.st_dev, found.st_ino), check, identity


def rename_in_run(run: Path, source: str, target: str) -> None:
    """Rename ``source`` to ``target`` in the plaintext run ``run`` (no
    subdirectory) through the handle :func:`receipt_lock` holds on it."""
    handle = held_directory(run)
    if handle is None:
        os.replace(run / source, run / target)
        return
    os.replace(source, target, src_dir_fd=handle, dst_dir_fd=handle)


def unlink_in_run(path: Path) -> None:
    """Remove ``path``, a file of a plaintext run, if it is there, through
    the handle :func:`receipt_lock` holds on the run."""
    handle = held_directory(path.parent)
    try:
        if handle is None:
            os.unlink(path)
        else:
            os.unlink(path.name, dir_fd=handle)
    except FileNotFoundError:
        pass


def _run_identity(run: Path, handle: Optional[int] = None) -> Any:
    """``run``'s device and inode (through ``handle`` when given) while it
    exists, else its case-folded path."""
    try:
        found = os.stat(run) if handle is None else os.fstat(handle)
    except OSError:
        return os.path.normcase(os.fspath(run))
    return (found.st_dev, found.st_ino)


@contextmanager
def _take_receipt_lock(
    run: Path, sealed: bool, handle: Optional[int] = None, identity: Any = None
) -> Iterator[None]:
    from openadapt_flow import sealed_set
    from openadapt_flow.sealed_maintenance import file_lock, mutation_lock

    # An encrypted run's writes go through its sealed writer, which takes the
    # set's own lock per write: receipts serialize on the side lock alone. A
    # plaintext run's is taken with it (whose directory lock is POSIX only).
    # ``sealed`` is the hold's own classification, never taken again here.
    # The plaintext lock file is made through the held handle, never by the
    # run's name: a sealed set put at that name meanwhile gets no file.
    if sealed:
        with sealed_set.side_lock(run, "receipt"):
            yield
        return
    if handle is None and not isinstance(identity, tuple):
        # The run was not there when the hold looked: no lock file is made in
        # a directory that arrived unidentified (and, on Windows, unpinned).
        raise FileNotFoundError(errno.ENOENT, "the run directory is not there", run)
    if handle is None and _classify_pinned(run, None, identity):
        # No handle to make it through (Windows, where the run is pinned
        # against renames instead): the name is checked to still be the
        # plaintext run classified right before the lock file is made by it.
        raise ReceiptRecordError("run_replaced", f"{run} changed sealed or plaintext")
    with file_lock(run / LOCK_FILE, dir_fd=handle), mutation_lock(run):
        yield


def save_report_bytes(run: Path, path: Path, payload: bytes) -> None:
    """Write ``payload`` as ``path``, a report in ``run`` (``RunReport.save``),
    under :func:`receipt_lock`: a Seal or receipt reads, signs and publishes
    under it too, so a report saved meanwhile (a replay into the same folder)
    waits, and what they signed is still ``report.json`` when they publish.
    The run's name is checked against sealed sets before the run directory
    is made, so a link or ``..`` out of one never makes a plaintext one."""
    from openadapt_flow import report_writes, sealed_set

    sealed_set.sealed_root(Path(run) / LOCK_FILE)
    Path(run).mkdir(parents=True, exist_ok=True)
    with receipt_lock(run) as pinned:
        path = pinned / path.name
        if held_sealed(pinned):  # as bound by the hold, never re-classified
            publish_file(path, payload)  # the run of a sealed bundle
        else:
            report_writes.write_atomically(pinned, path, payload)
        # Once on disk, keyed by the directory held: signed later only if ours.
        report_writes.note(pinned, payload)


#: A durable resume's terminal report, saved before it is installed as
#: ``report.json``: while it is in the run, ``report.json`` is not the
#: run's outcome.
TERMINAL_CANDIDATE = ".report.terminal-candidate.json"


def promote_report(run: Path, candidate: Path) -> None:
    """Install ``candidate``, a report already saved in ``run``, as its
    ``report.json`` (a durable resume's terminal report), under
    :func:`receipt_lock` like every other replacement of ``report.json``, so
    a Seal or receipt never publishes over a report replaced after it read
    it. In an encrypted run the rename is a sealed rewrite."""
    from openadapt_flow import sealed_set

    with receipt_lock(run) as pinned:
        candidate = pinned / candidate.name
        if held_sealed(pinned):
            publish_file(pinned / "report.json", sealed_set.read_bytes(candidate))
            sealed_set.unlink(candidate)
        else:
            rename_in_run(pinned, candidate.name, "report.json")


#: A durable resume's settlement barrier: written before its terminal report
#: is installed and removed only once the pause is consumed and the ledger
#: projection (or its fail-closed correction) is bound. While it is in the
#: run, ``report.json`` may still change (a ``FAILED`` correction) or no
#: longer match the durable state (a failed commit): nothing signs it.
SETTLEMENT_BARRIER = ".settlement.pending"


def publish_resumed_report(
    run: Path,
    candidate: Path,
    complete: Callable[[Path], None],
    *,
    attempt: str,
    report_sha256: str,
) -> None:
    """Settle a durable resume: raise its :data:`SETTLEMENT_BARRIER`, install
    its terminal ``candidate`` as ``report.json`` (the verified bytes read
    once, never the candidate re-read or renamed), then ``complete`` (consume the pause, in the run pinned), in one
    :func:`receipt_lock` hold. The pause is never cleared while the
    pre-resume report is still ``report.json``, and no Seal or receipt reads
    between the two; a crash between them leaves the pause, which refuses
    signing (``restartable_run``). The barrier stays (refusing signing,
    ``settlement_pending``) after a failed commit or a crash, until
    :func:`settle_resumed_report` lowers it. It names the run held (device
    and inode), the continuation ``attempt`` and ``report_sha256``, the
    digest the terminal commit prepared, so it is lowered only for that
    report. A candidate that is no longer those bytes refuses
    (``settlement_mismatch``) before anything is installed or consumed: the
    pause stays and ``report.json`` is untouched."""
    from openadapt_flow import sealed_set

    _require_attempt(attempt)
    with receipt_lock(run) as pinned:
        # Read once: these verified bytes are what is installed, never the
        # candidate's name again (a file restored there meanwhile).
        data = require_candidate(pinned / candidate.name, report_sha256)
        publish_file(
            pinned / SETTLEMENT_BARRIER, _barrier(pinned, attempt, report_sha256)
        )
        save_report_bytes(pinned, pinned / "report.json", data)
        if held_sealed(pinned):
            sealed_set.unlink(pinned / candidate.name, missing_ok=True)
        else:
            unlink_in_run(pinned / candidate.name)
        complete(pinned)


def require_candidate(candidate: Path, report_sha256: str) -> bytes:
    """``candidate``'s bytes, read once under :func:`receipt_lock`, refused
    (``settlement_mismatch``) unless their digest is ``report_sha256``: a
    terminal candidate another writer saved over the one prepared is never
    fenced or installed."""
    with receipt_lock(candidate.parent) as pinned:
        try:
            data = read_in_run(pinned / candidate.name)
        except OSError as exc:
            raise ReceiptRecordError("settlement_mismatch", str(exc)) from exc
        # Compared under the hold: a caller that keeps holding it (terminal
        # preparation) fences these bytes before another writer can save.
        if _sha256_tag(data) != report_sha256:
            raise ReceiptRecordError(
                "settlement_mismatch",
                f"{candidate.name} is not the terminal report prepared",
            )
    return data


def _require_attempt(attempt: Optional[str]) -> None:
    """Refuse (``settlement_mismatch``) a settlement with no attempt: every
    barrier names the continuation attempt that raised it."""
    if not isinstance(attempt, str) or not attempt:
        raise ReceiptRecordError(
            "settlement_mismatch", "a settlement names its continuation attempt"
        )


def _sha256_tag(raw: bytes) -> str:
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def _barrier(pinned: Path, attempt: str, report_sha256: str) -> bytes:
    """A settlement barrier's bytes: the run held, its attempt, its report."""
    run = list(_run_identity(pinned, held_directory(pinned)))
    record = {"run": run, "attempt": attempt, "report_sha256": report_sha256}
    return (json.dumps(record, sort_keys=True) + "\n").encode("utf-8")


def _check_settlement(pinned: Path, attempt: str, report_sha256: str, now: str) -> None:
    """Refuse (``settlement_mismatch``) unless the held run's barrier names
    this run (device and inode), ``attempt`` (never none) and ``report_sha256``,
    and ``report.json`` is now the report whose digest is ``now``: a report
    saved meanwhile by another writer is never settled as this one."""
    try:
        record = json.loads(read_in_run(pinned / SETTLEMENT_BARRIER))
        report = _sha256_tag(read_in_run(pinned / "report.json"))
    except (OSError, ValueError) as exc:
        raise ReceiptRecordError("settlement_mismatch", str(exc)) from exc
    held = list(_run_identity(pinned, held_directory(pinned)))
    if (
        not isinstance(record, dict)
        or record.get("run") != held
        or not attempt
        or record.get("attempt") != attempt
        or record.get("report_sha256") != report_sha256
        or report != now
    ):
        raise ReceiptRecordError(
            "settlement_mismatch",
            "the settlement barrier or report.json is not the report settled",
        )


def rebind_settlement(
    run: Path,
    *,
    attempt: str,
    report_sha256: str,
    previous_sha256: Optional[str] = None,
) -> None:
    """Check a raised :data:`SETTLEMENT_BARRIER` names its continuation
    ``attempt`` (the terminal commit's), or, with ``previous_sha256``, move
    it from that report to its fail-closed ``FAILED`` correction
    ``report_sha256``, which must be ``report.json`` now
    (``settlement_mismatch`` otherwise; the barrier is kept)."""
    _require_attempt(attempt)
    with receipt_lock(run) as pinned:
        _check_settlement(
            pinned, attempt, previous_sha256 or report_sha256, report_sha256
        )
        publish_file(
            pinned / SETTLEMENT_BARRIER, _barrier(pinned, attempt, report_sha256)
        )


def correct_resumed_report(
    run: Path, *, attempt: str, original_sha256: str, corrected: bytes
) -> str:
    """Install ``corrected``, a durable resume's fail-closed ``FAILED``
    correction, as ``report.json`` and move its :data:`SETTLEMENT_BARRIER`
    to it, in one :func:`receipt_lock` hold, and give its digest. Before a
    byte is written the barrier must name ``attempt`` and
    ``original_sha256`` and ``report.json`` still be that report: one saved
    over it meanwhile (even one newline apart) refuses
    (``settlement_mismatch``), left as it is with the barrier kept."""
    _require_attempt(attempt)
    corrected_sha256 = _sha256_tag(corrected)
    with receipt_lock(run) as pinned:
        _check_settlement(pinned, attempt, original_sha256, original_sha256)
        save_report_bytes(pinned, pinned / "report.json", corrected)
        rebind_settlement(
            pinned,
            attempt=attempt,
            report_sha256=corrected_sha256,
            previous_sha256=original_sha256,
        )
    return corrected_sha256


def settle_resumed_report(run: Path, *, report_sha256: str, attempt: str) -> None:
    """Lower a durable resume's :data:`SETTLEMENT_BARRIER` (under
    :func:`receipt_lock`) once its pause is consumed and its final report's
    ledger projection or fail-closed correction is bound: only when the
    barrier names the run held, ``attempt`` and ``report_sha256``, and
    ``report.json`` is still that report (``settlement_mismatch`` otherwise,
    the barrier kept and signing still refused). ``attempt`` is required."""
    from openadapt_flow import sealed_set

    _require_attempt(attempt)
    with receipt_lock(run) as pinned:
        _check_settlement(pinned, attempt, report_sha256, report_sha256)
        if held_sealed(pinned):
            sealed_set.unlink(pinned / SETTLEMENT_BARRIER, missing_ok=True)
        else:
            unlink_in_run(pinned / SETTLEMENT_BARRIER)


def read_in_run(path: Path) -> bytes:
    """``path``, a file of a run, read through its sealed set when the run
    is encrypted (as the hold bound it), else from a regular file only,
    without following a link or blocking, through the handle
    :func:`receipt_lock` holds on the run when this thread holds it."""
    return read_in_run_with_stat(path)[0]


def read_in_run_with_stat(path: Path) -> tuple[bytes, Optional[os.stat_result]]:
    """:func:`read_in_run`, and in plaintext the file as the descriptor
    that read it saw it (None encrypted): the identity of the very bytes
    read, never of a file renamed over ``path`` since."""
    from openadapt_flow import sealed_set
    from openadapt_flow.private_file import read_regular_file_with_stat

    if held_sealed(path.parent):
        return sealed_set.read_bytes(path), None
    handle = held_directory(path.parent)
    if handle is None:
        return read_regular_file_with_stat(path)
    return read_regular_file_with_stat(Path(path.name), dir_fd=handle)


def _signed_receipt(run_dir: Path, *args: Any) -> tuple[dict[str, Any], bool]:
    """:func:`write_receipt_record`, and whether the demo key signed it: what
    the run's receipt line says, never re-read from its provenance."""
    with receipt_lock(run_dir) as pinned:
        return _write_locked(pinned, *args)


def _refuse_other_seal(run_dir: Path, digest: str, chosen: "SealSigner") -> None:
    """Refuse a receipt by ``chosen`` on a run whose ``seal.json`` another key
    signed, over other report bytes, or that doesn't verify under it (held
    under :func:`receipt_lock`, which :func:`~.offline_seal.seal_run` holds
    too): a run's receipt and Seal are one key's."""
    from openadapt_flow.offline_seal import (
        SEAL_FILE,
        LocalSealError,
        LocalSealV1,
        ManifestUnreadable,
        _check_stored_seal,
        loads_strict,
        read_regular_file,
        recorded_in_index,
    )

    path = run_dir / SEAL_FILE
    try:
        os.lstat(path)
    except FileNotFoundError:
        # Gone is "no Seal" only where the sealed index never recorded one
        # (a partial restore can drop another key's Seal).
        try:
            recorded = recorded_in_index(path)
        except ManifestUnreadable as exc:
            raise ReceiptRecordError("existing_seal_unreadable", str(path)) from exc
        if recorded:
            raise ReceiptRecordError("existing_seal_unreadable", f"{path} is gone")
        return
    except OSError as exc:
        raise ReceiptRecordError("existing_seal_unreadable", str(path)) from exc
    try:
        # Only a regular file is read, without blocking: a FIFO there would
        # stall this writer under the run's lock.
        seal = LocalSealV1.model_validate(
            loads_strict(read_regular_file(path).decode("utf-8"))
        )
    except (OSError, ValueError, RecursionError) as exc:
        raise ReceiptRecordError("existing_seal_unreadable", str(path)) from exc
    if seal.subject_sha256 != digest:
        raise ReceiptRecordError(
            "sealed_elsewhere", "seal.json covers other report bytes"
        )
    try:
        _check_stored_seal(seal, digest, chosen)
    except LocalSealError as exc:
        raise ReceiptRecordError("sealed_elsewhere", str(exc)) from exc


def _receipt_present(path: Path) -> bool:
    """Whether a receipt file is in the run. In plaintext, only "no such
    file" is absent: a FIFO, a link (one to nowhere included) or a
    directory there is never overwritten as if there were none, and
    refuses (``existing_unreadable``)."""
    from openadapt_flow import sealed_set

    if held_sealed(path.parent):
        return sealed_set.is_file(path)
    try:
        found = os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise ReceiptRecordError("existing_unreadable", str(path)) from exc
    if not stat.S_ISREG(found.st_mode):
        raise ReceiptRecordError("existing_unreadable", f"{path} is no regular file")
    return True


def _read_existing(path: Path) -> bytes:
    """A receipt file already in the run, read for comparison: through its
    sealed set, or, in plaintext, from a regular file only and without
    blocking (a FIFO there would stall the writer under the run's lock)."""
    from openadapt_flow.offline_seal import read_run_file

    return read_run_file(path)


def settled_pause(run_dir: Path) -> Any:
    """The run's durable pause (None when it has none), refused while the
    run can still continue (``restartable_run``), while its state can't be
    read (``settlement_unknown``), while a durable resume's terminal report
    is saved but not yet ``report.json`` (``resume_unpublished``), or while
    its settlement is not yet bound (``settlement_pending``): only a settled
    run's report is signed.

    No pause is "none" only when nothing is at either name of the pause
    record (``ENOENT``) and no sealed index records one. Either name is read
    as a regular file only, never through a link and without blocking,
    before its record is believed: a link (to a valid record included), a
    directory, a FIFO, a record that reads as JSON ``null`` or anything
    unreadable there is unknown state, never "settled"."""
    from openadapt_flow.runtime.durable.checkpoint import (
        ENC_SUFFIX,
        PENDING_FILENAME,
        CheckpointStore,
    )

    try:
        # Written and removed on disk, never through a sealed writer (a set
        # only adopts it), so judged by what is on disk alone.
        names = (PENDING_FILENAME, PENDING_FILENAME + ENC_SUFFIX)
        present = [name for name in names if _on_disk(run_dir / name)]
        for name in present:
            _regular_on_disk(run_dir / name)
        pending = CheckpointStore(run_dir).bound_to(run_dir).read_pending()
        if pending is None and present:
            raise ValueError("the durable pause record is unreadable")
    except Exception as exc:
        raise ReceiptRecordError(
            "settlement_unknown", "cannot read durable run state"
        ) from exc
    if pending is not None and pending.status in {"pending", "approved", "continuing"}:
        raise ReceiptRecordError(
            "restartable_run", "the durable run can still continue"
        )
    try:
        unpublished = _run_entry(run_dir / TERMINAL_CANDIDATE)
        unsettled = _run_entry(run_dir / SETTLEMENT_BARRIER)
    except Exception as exc:
        raise ReceiptRecordError(
            "settlement_unknown", "cannot read durable run state"
        ) from exc
    if unpublished:
        raise ReceiptRecordError(
            "resume_unpublished",
            "a durable resume's terminal report is not yet report.json",
        )
    if unsettled:
        raise ReceiptRecordError(
            "settlement_pending",
            "a durable resume's terminal commit or ledger projection is unbound",
        )
    return pending


def _regular_on_disk(path: Path) -> None:
    """Refuse (``OSError``) unless ``path`` is a regular file, opened without
    following a link or blocking (through the held run's handle when this
    thread holds its lock)."""
    from openadapt_flow.private_file import read_regular_file

    handle = held_directory(path.parent)
    if handle is None:
        read_regular_file(path)
    else:
        read_regular_file(Path(path.name), dir_fd=handle)


def _on_disk(path: Path) -> bool:
    """Whether any entry (a dangling link or a directory included) is at
    ``path``; only "no such file" is absent, anything else raises."""
    try:
        os.lstat(path)
    except FileNotFoundError:
        return False
    return True


def _run_entry(path: Path) -> bool:
    """Whether anything is at ``path`` in a run: any entry (a dangling link
    or a directory included), or a file its sealed set holds or its index
    records. Only "no such file" is absent; anything that can't be looked
    at raises."""
    from openadapt_flow import sealed_set
    from openadapt_flow.offline_seal import recorded_in_index

    if _on_disk(path):
        return True
    if not held_sealed(path.parent):
        return False
    return sealed_set.is_file(path) or recorded_in_index(path)


def refuse_unpublished_rejection(pending: Any, report: Mapping[str, Any]) -> None:
    """Refuse (``rejection_unpublished``) the report of a run an operator
    rejected unless it records that rejection (``canceled``). The rejection
    commits the pause's ``status="rejected"`` before it saves the terminal
    report, so a crash or failed save between the two leaves the old report
    on disk under a terminal pause: that report is never signed as the
    run's outcome, by a receipt or a Seal."""
    if (
        getattr(pending, "status", None) == "rejected"
        and report.get("canceled") is not True
    ):
        raise ReceiptRecordError(
            "rejection_unpublished",
            "report.json predates the operator's rejection of this run",
        )


def _write_locked(
    run_dir: Path,
    signer: Optional["SealSigner"],
    home: Optional[Path],
    flow_version: Optional[str],
    env: Optional[Mapping[str, str]],
    expected_report: Optional["RunReport"],
    handoff_ledgers: Sequence[Any] = (),
    synthetic: bool = False,
) -> tuple[dict[str, Any], bool]:
    from openadapt_types import receipt as r

    from openadapt_flow import sealed_set
    from openadapt_flow.offline_seal import signer_for
    from openadapt_flow.seal_keys import KeyUnavailable

    # In an encrypted run the private openings are sealed in its set.
    pending = settled_pause(run_dir)
    from openadapt_flow.offline_seal import (
        ManifestUnreadable,
        parse_report,
        refuse_two_reports,
        run_is_synthetic,
    )

    path = run_dir / "report.json"
    try:
        refuse_two_reports(path)  # before a signer is chosen by either one
    except ManifestUnreadable as exc:
        raise ReceiptRecordError(exc.code, str(exc)) from exc
    try:
        # Read only through a writer whose header is still the one on disk,
        # before any key is opened.
        raw = report_bytes_or_refuse(run_dir)
        if raw is None:
            raise ValueError("no report.json")
        report = parse_report(raw)  # the one parse the signer choice reads
    except (OSError, ValueError, ManifestUnreadable) as exc:
        raise ReceiptRecordError("report_unreadable", str(path)) from exc
    refuse_unpublished_rejection(pending, report)
    if expected_report is not None and expected_report.report_bytes() != raw:
        raise ReceiptRecordError(
            "report_changed", "the saved report differs from this run"
        )
    # The report's own word, in an encrypted run too, and on a settled resume;
    # or the durable manifest's, or the legacy marker's.
    try:
        synthetic = synthetic or run_is_synthetic(run_dir, raw, report=report)
    except ManifestUnreadable as exc:
        # It may be the only record that the run was synthetic.
        raise ReceiptRecordError(exc.code, str(exc)) from exc
    if synthetic and signer is not None:
        raise ReceiptRecordError(
            "synthetic_signer", "a synthetic run is signed only with the demo key"
        )
    awaiting = report.get("transaction_outcome") == "SAVED_AWAITING_CHECK"
    if awaiting and not handoff_ledgers:
        raise ReceiptRecordError("readback_pending")
    digest = hashlib.sha256(raw).hexdigest()
    if flow_version is None:
        from openadapt_flow import __version__ as flow_version
    if synthetic:
        from openadapt_flow.offline_seal import demo_signer_for, seal_home

        chosen = demo_signer_for(home or seal_home(env))
    else:
        chosen = signer or signer_for(home, env=env)
    try:
        evidence_key = chosen.public_raw()
    except KeyUnavailable as exc:
        raise ReceiptRecordError(exc.code, str(exc)) from exc
    _refuse_other_seal(run_dir, digest, chosen)
    statement, openings = build_statement(
        report,
        digest,
        flow_version=flow_version,
        run_dir=run_dir,
        evidence_key=evidence_key,
    )
    placed: list[Any] = []
    if handoff_ledgers:
        from openadapt_flow.handoffs.line import (
            attach_confirmations,
            handoffs_for_run,
            place,
        )

        handoffs = handoffs_for_run(report, list(handoff_ledgers), run_dir)
        if handoffs:
            try:
                placed = place(statement, handoffs)
                statement, openings = attach_confirmations(
                    statement, openings, handoffs
                )
            except ValueError as exc:
                raise ReceiptRecordError("handoff_unplaceable", str(exc)) from exc
    if awaiting:
        statement = _awaiting_counterparty(statement, placed)
    kid = r.key_id(chosen.public_raw())
    entry = chosen.registry_entry()
    role = "demo" if synthetic else "this_computer"
    registry = [r.RoleKey(kid, entry["public_key"], role)]
    out = run_dir / RECEIPT_FILE
    private = run_dir / PRIVATE_FILE
    legacy = None
    _receipt_present(private)  # refuses one that isn't a file, never replaced
    present = _receipt_present(out)
    if not present:
        from openadapt_flow.offline_seal import recorded_in_index

        try:
            # A receipt the sealed index records that is gone (a partial
            # restore) is never re-signed as if the run had none.
            recorded = recorded_in_index(out)
        except ManifestUnreadable as exc:
            raise ReceiptRecordError("receipt_unreadable", str(out)) from exc
        if recorded:
            raise ReceiptRecordError("receipt_unreadable", f"{out} is gone")
    if present:
        try:
            existing = r.loads_strict(_read_existing(out))
            if r.is_receipt_envelope(existing):
                checked = r.verify_receipt(
                    existing,
                    registry,
                    openings=r.loads_strict(_read_existing(private)),
                )
                if (
                    not checked.ok
                    or len(checked.signers) != 1
                    or checked.statement is None
                ):
                    raise ReceiptRecordError("existing_unverified", str(checked.reason))
                if {s["name"]: s["digest"] for s in checked.statement["subject"]} != {
                    s["name"]: s["digest"] for s in statement["subject"]
                }:
                    raise ReceiptRecordError(
                        "already_signed",
                        "receipt subjects differ from the settled report",
                    )
                previous = checked.statement["predicate"]
                expected = statement["predicate"]
                # The verifier already bound every supplied opening to the
                # signed commitments. New random salts cannot be compared.
                for facts in (previous, expected):
                    facts["disclosure"].pop("commitments")
                    if facts.get("approval") is not None:
                        facts["approval"].pop("commitments")
                expected_values = {
                    name: value["value"] for name, value in openings.items()
                }
                if previous != expected or checked.disclosed != expected_values:
                    raise ReceiptRecordError(
                        "already_signed", "receipt facts differ from the settled report"
                    )
                write_public_card(
                    run_dir,
                    existing,
                    r.loads_strict(_read_existing(private))["openings"],
                )
                return existing, synthetic
        except (OSError, ValueError) as exc:
            raise ReceiptRecordError("existing_unreadable", str(out)) from exc
        if (
            not isinstance(existing, dict)
            or existing.get("schema_version") != "openadapt.run-receipt/v2"
        ):
            raise ReceiptRecordError("existing_unreadable", "unrecognized receipt file")
        legacy = run_dir / "run-summary.json"
        if sealed_set.is_file(legacy) and _read_existing(legacy) != _read_existing(out):
            raise ReceiptRecordError(
                "legacy_summary_conflict", "both summary files exist and differ"
            )
    try:
        envelope = r.sign_statement(statement, [(kid, chosen.sign)])
    except KeyUnavailable as exc:
        raise ReceiptRecordError(exc.code, str(exc)) from exc
    try:
        # Read as before signing: from a regular file only, without blocking.
        after = report_bytes_or_refuse(run_dir)
    except ManifestUnreadable as exc:
        raise ReceiptRecordError(
            "report_changed", "report unreadable after signing"
        ) from exc
    if after != raw:
        raise ReceiptRecordError("report_changed", "report changed while signing")
    if legacy is not None and not sealed_set.is_file(legacy):
        # Preserve the original bytes; an error before envelope installation
        # leaves the legacy file and any earlier summary readable.
        if held_sealed(out.parent):
            sealed_set.write_bytes(legacy, sealed_set.read_bytes(out))
        else:
            os.link(out, legacy)
    _write(private, r.private_openings(envelope, openings), private=True)
    _write(out, envelope)
    write_public_card(run_dir, envelope, openings)
    if placed:
        from openadapt_flow.handoffs.followup import record_signed

        record_signed(run_dir, RECEIPT_FILE, placed)
    return envelope, synthetic


def public_reveal(run_dir: Path) -> list[str]:
    """What a run's public card opens: the Flow version; the program name only
    for the synthetic tutorial (a program name can be a person's name).

    Unbound-evidence class: the unsigned summary's marker alone never opens
    the name; the signed report must carry the tutorial's approval source."""
    from openadapt_flow.offline_seal import loads_strict
    from openadapt_flow.receipt import read_run_summary

    summary = read_run_summary(run_dir) or {}
    reveal = ["flow_version"]
    try:
        # Through the sealed set, so an encrypted run's card opens the same
        # fields as a plaintext run's.
        from openadapt_flow.offline_seal import ManifestUnreadable

        report = loads_strict((report_bytes_or_refuse(run_dir) or b"{}").decode())
    except (OSError, ValueError, ManifestUnreadable):
        report = {}
    if (
        summary.get("provenance") == "synthetic-tutorial"
        and isinstance(report, Mapping)
        and report.get("governed_approval_source") == "openadapt-flow-tutorial"
    ):
        reveal.append("program_name")
    return reveal


def write_public_card(
    run_dir: Path,
    envelope: Mapping[str, Any],
    openings: Mapping[str, Mapping[str, str]],
) -> Path:
    """Write ``receipt.card.json``: the same signed envelope, allow-listed openings only.

    Never re-signed, so the card can't say anything the receipt doesn't. It
    holds no screenshot, typed value, URL or page text.
    """
    from openadapt_types import receipt as r

    statement = r.loads_strict(base64.b64decode(str(envelope["payload"])))
    commitments = (
        statement.get("predicate", {}).get("disclosure", {}).get("commitments", {})
    )
    reveal = public_reveal(Path(run_dir))
    for field_path in reveal:
        opening = openings.get(field_path)
        if opening is not None and commitments.get(field_path) != r.commitment(
            field_path, str(opening["salt"]), str(opening["value"])
        ):
            # Unbound-evidence class: a card opens only what the receipt
            # committed to.
            raise ReceiptRecordError("opening_mismatch", f"{field_path} for the card")
    card = r.public_card(envelope, openings, reveal=reveal)
    path = Path(run_dir) / CARD_FILE
    _write(path, card)
    return path


AWAITING_REASON = "awaiting_counterparty"


def _awaiting_counterparty(
    statement: dict[str, Any], placed: Sequence[Any]
) -> dict[str, Any]:
    """A receipt for a run whose only unsettled writes are handoffs that went
    out and await the other party (permissive-default guarded).

    Allowed only when every unverified write line is a declared handoff line
    still in the ``sent`` state; anything else refuses ``readback_pending``.
    The outcome is never VERIFIED: it is UNKNOWN with reason
    ``awaiting_counterparty``, and follow-ups record the settlement."""
    lines = statement["predicate"].get("lines", [])
    pending = [line for line in lines if line["check"] != "confirmed"]
    sent_steps = {h.step for h in placed if h.step is not None and h.state == "sent"}
    if (
        not pending
        or any(line["check"] == "refuted" for line in pending)
        or any(line["step"] not in sent_steps for line in pending)
    ):
        raise ReceiptRecordError("readback_pending")
    predicate = statement["predicate"]
    return {
        **statement,
        "predicate": {
            **predicate,
            "outcome": "UNKNOWN",
            "reason_code": AWAITING_REASON,
        },
    }


def save_settled_report(run_dir: Path, report: "RunReport") -> "RunReport":
    """Save the final read-back before issuing the pooled item's opted-in receipt."""
    report.save(run_dir)
    receipt_after_run(run_dir, require_opt_in=True, expected_report=report)
    return report


def receipt_after_run(
    run_dir: Optional[Path],
    env: Optional[Mapping[str, str]] = None,
    *,
    require_opt_in: bool = False,
    expected_report: Optional["RunReport"] = None,
    synthetic: bool = False,
) -> Optional[str]:
    """CLI hook: write the run's receipt. Never raises, never changes the exit code.

    ``synthetic`` signs with the demo key (see :func:`write_receipt_record`),
    as a report that says ``synthetic_app`` does on its own.
    """
    env = os.environ if env is None else env
    off = not mode_enabled(env) or (
        require_opt_in
        and env.get(ENV_MODE, "").strip().lower() not in {"1", "on", "true", "yes"}
    )
    if run_dir is None or off:
        return None
    from openadapt_flow import sealed_set

    try:
        from openadapt_flow.offline_seal import (
            ManifestUnreadable,
            refuse_two_reports,
            seal_home,
        )

        try:  # both report names on disk refuse, whatever either one is
            refuse_two_reports(Path(run_dir) / "report.json")
            # Inside the boundary: an unfinished encrypted set refuses here
            # too, and a report a finished set recorded is never "none".
            if (
                not sealed_set.is_file(Path(run_dir) / "report.json")
                and report_bytes_or_refuse(Path(run_dir)) is None
            ):
                return None
        except ManifestUnreadable as exc:
            raise ReceiptRecordError(exc.code, str(exc)) from exc
        from openadapt_flow.handoffs.registry import ledgers_for

        _, demo_signed = _signed_receipt(
            Path(run_dir),
            None,
            seal_home(env),
            None,
            env,
            expected_report,
            ledgers_for(env),
            synthetic,
        )
    except ImportError:
        return "receipt not written: openadapt-types is older than 0.25"
    except ReceiptRecordError as exc:
        return f"receipt not written: {exc.code}"
    except Exception as exc:  # a receipt failure must never change the run's result
        return f"receipt not written: {type(exc).__name__}"
    if demo_signed:  # the key that signed, not the provenance read again
        return (
            f"receipt (demo key, synthetic app; it proves nothing about a real "
            f"system): {Path(run_dir) / RECEIPT_FILE}"
        )
    return f"receipt: {Path(run_dir) / RECEIPT_FILE}"


def _report_bytes(run_dir: Optional[str | Path]) -> Optional[bytes]:
    """``run_dir/report.json``'s bytes, or None when there is none (or no one
    readable report: :func:`report_bytes_or_refuse` refuses it)."""
    from openadapt_flow import at_rest
    from openadapt_flow.crypto import CryptoError
    from openadapt_flow.offline_seal import ManifestUnreadable, refuse_two_reports

    if not isinstance(run_dir, (str, Path)) or not run_dir:
        return None
    try:
        refuse_two_reports(Path(run_dir) / "report.json")
        raw = report_bytes_or_refuse(run_dir)
    except (OSError, ValueError, CryptoError, at_rest.AtRestRefused):
        return None  # unreadable: nothing to sign
    except ManifestUnreadable:
        return None  # two reports, or one that can't be read: none to sign
    return raw


def _plaintext_report(raw: bytes, path: Path) -> bytes:
    """``raw``, unless it is still ciphertext (an ``external`` entry is
    returned as stored): its JSON envelope is never the report."""
    from openadapt_flow import crypto
    from openadapt_flow.offline_seal import ManifestUnreadable

    if crypto.is_encrypted(raw):
        raise ManifestUnreadable(str(path))
    return raw


def report_bytes_or_refuse(
    run_dir: Path | str, key: Optional[str] = None
) -> Optional[bytes]:
    """``run_dir/report.json``'s bytes; None only when there is none.

    A report whose bytes are on disk but can't be read or decrypted, with the
    configured key or then with ``key``, raises
    :class:`~.offline_seal.ManifestUnreadable`: it may be the only record that
    the run was synthetic, so it never stands for "no report".
    """
    from openadapt_flow import at_rest, sealed_set
    from openadapt_flow.crypto import CryptoError
    from openadapt_flow.offline_seal import (
        ManifestUnreadable,
        read_regular_file,
        refuse_two_reports,
    )

    path = Path(run_dir) / "report.json"
    sealed = Path(f"{path}{sealed_set.SEALED_SUFFIX}")
    refuse_two_reports(path)  # plaintext beside ciphertext: no one report
    unreadable = (OSError, ValueError, CryptoError, at_rest.AtRestRefused)
    # One registry lookup: the writer checked is the one read through.
    root, rel, writer = sealed_set.resolve(path)
    if writer is not None:
        _writer_header_intact(writer, path, unreadable)
    try:
        if writer is not None:
            raw = writer.read_bytes(rel)
        elif root is not None:
            raw = sealed_set.open_set(root).read_bytes(rel)
        else:
            # Without blocking, and from a regular file only: a FIFO there
            # would stall the caller (the receipt hook, under the run's lock).
            raw = read_regular_file(path)
        return _plaintext_report(raw, path)
    except unreadable as exc:
        error = exc
    # A finished set's authenticated index (or the writer reopened on it)
    # says whether it recorded a report; one it recorded that can't be read,
    # for any reason, gone included, is never "none".
    opened = (
        writer if writer is not None else _finished_set(root, path, key, unreadable)
    )
    if opened is not None and opened.recorded(rel):
        try:
            raw = opened.read_bytes(rel)
        except unreadable as exc:
            raise ManifestUnreadable(str(path)) from exc
        return _plaintext_report(raw, path)
    # Only both names confirmed absent mean no report (e.g. a paused run's
    # set, not finished, or a finished one whose index has none). A dangling
    # link, a directory, a name that can't be looked at, or ciphertext no set
    # header names is a report that can't be read.
    if _both_absent(path, sealed):
        return None
    raise ManifestUnreadable(str(path)) from error


def _writer_header_intact(writer: Any, path: Path, unreadable: tuple) -> None:
    """Refuse, as :class:`~.offline_seal.ManifestUnreadable`, a read through
    ``writer``, open in this process on ``path``'s set, once the header on
    disk is no longer the one that writer holds (corrupted, or stripped of
    its index after a reopen): a fresh open would refuse it too."""
    from openadapt_flow import sealed_set
    from openadapt_flow.offline_seal import ManifestUnreadable
    from openadapt_flow.private_file import read_regular_file

    try:
        raw = read_regular_file(writer.root / sealed_set.HEADER)
        sealed_set.parse_header_bytes(raw)
    except unreadable as exc:
        raise ManifestUnreadable(str(path)) from exc
    if hashlib.sha256(raw).hexdigest() != writer._header_revision:
        raise ManifestUnreadable(str(path))


def _finished_set(
    root: Optional[Path], path: Path, key: Optional[str], unreadable: tuple
) -> Any:
    """The finished sealed set at ``root`` (which holds ``path`` and has no
    writer open in this process), opened and authenticated with the
    configured key or then with ``key``; None when ``path`` is in no set,
    or one never finished. Raises :class:`~.offline_seal.ManifestUnreadable`
    when no key opens it, or its header says finished but holds no index:
    whether it recorded a report is unknown."""
    from openadapt_flow import sealed_set
    from openadapt_flow.offline_seal import ManifestUnreadable

    if root is None:
        return None
    try:  # one authenticated header snapshot, classified as read
        header = sealed_set.authenticate_header(root)
    except unreadable as exc:
        raise ManifestUnreadable(str(path)) from exc
    # A version 2 header without its index never gets here: read_header
    # refuses it (only rotating a finished set writes version 2).
    if not isinstance(header.get("index"), str):
        if "index" in header or "set_digest" in header:
            raise ManifestUnreadable(str(path))  # finished, but no index
        return None
    for candidate in (None, key) if key else (None,):
        try:
            return sealed_set.open_set(root, candidate)
        except unreadable as exc:
            error = exc
    raise ManifestUnreadable(str(path)) from error


def _both_absent(*paths: Path) -> bool:
    """Whether ``os.lstat`` says no such file for every one of ``paths``."""
    for path in paths:
        try:
            os.lstat(path)
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError:
            pass  # can't be looked at: not known to be absent
        return False
    return True


def manifest_paths(run_dir: Path) -> tuple[Path, Path]:
    """The durable manifest's plaintext and encrypted names in ``run_dir``,
    for :func:`~.offline_seal.run_is_synthetic`."""
    from openadapt_flow.runtime.durable.checkpoint import (
        ENC_SUFFIX,
        MANIFEST_FILENAME,
        CheckpointStore,
    )

    path = CheckpointStore(run_dir).checkpoints_dir / MANIFEST_FILENAME
    return path, Path(f"{path}{ENC_SUFFIX}")


def read_manifest(run_dir: Path) -> Optional["RunManifest"]:
    """``run_dir``'s durable manifest, read as the run's store reads it."""
    from openadapt_flow.runtime.durable.checkpoint import CheckpointStore

    return CheckpointStore(run_dir).read_manifest()


def report_is_synthetic(run_dir: Optional[str | Path]) -> bool:
    """Whether ``run_dir`` was a run on a synthetic app: its report, durable
    manifest or legacy marker says so (:func:`~.offline_seal.run_is_synthetic`).
    Raises :class:`~.offline_seal.ManifestUnreadable` like it does."""
    from openadapt_flow.offline_seal import run_is_synthetic

    if not isinstance(run_dir, (str, Path)) or not run_dir:
        return False
    return run_is_synthetic(run_dir, _report_bytes(run_dir))


def after_run_notes(
    run_dir: Optional[str | Path],
    *,
    include_receipt: bool = True,
    demo: bool = False,
    expected_report_sha256: Optional[str] = None,
    written_here: bool = False,
) -> list[str]:
    """Return the legacy Seal note and, when requested, the signed receipt note.

    ``demo``, or a report that says ``synthetic_app``: the run was on a
    synthetic app. The legacy Seal has only this computer's Seal key, so it is
    not written (nor opened); the receipt carries the demo key. Nor does
    :func:`openadapt_flow.offline_seal.seal_run` write it over such a report
    or one whose receipt another key signed. ``expected_report_sha256``: the
    Seal covers only those exact report bytes, with ``written_here`` only as
    written by this invocation in the folder the Seal's hold pins (see
    ``seal_run``).
    """
    from openadapt_flow.offline_seal import ManifestUnreadable, seal_after_run

    folder = Path(run_dir) if isinstance(run_dir, (str, Path)) and run_dir else None
    try:
        demo = demo or report_is_synthetic(folder)
    except ManifestUnreadable as exc:
        from openadapt_flow import offline_seal

        # Only for what is on: a mode that's off says nothing, as before.
        refused = []
        if offline_seal.mode_enabled():
            refused.append(f"offline seal not written: {exc.code}")
        if include_receipt and mode_enabled():
            refused.append(f"receipt not written: {exc.code}")
        return refused
    notes = []
    if not demo:
        notes.append(
            seal_after_run(
                folder,
                expected_report_sha256=expected_report_sha256,
                written_here=written_here,
            )
        )
    if include_receipt:
        notes.append(receipt_after_run(folder, synthetic=demo))
    return [note for note in notes if note]


def post_command_notes(args: Any) -> list[str]:
    """The legacy Seal note after ``run`` or ``replay``; nothing for other commands.

    Only over report bytes this process wrote (:mod:`openadapt_flow.report_writes`):
    a command refused before it dispatched anything wrote none, so it never
    signs a report another process wrote into the same folder meanwhile. The
    Seal is bound to the digest checked here, and checked again under its
    hold to be this invocation's in the directory held, so a report or
    folder replaced after this check (byte-identical bytes in another
    directory included) is never sealed. ``--demo-app`` never gets the Seal key, refused or not.
    """
    from openadapt_flow import report_writes

    if getattr(args, "command", None) not in ("run", "replay"):
        return []
    run_dir = getattr(args, "run_dir", None)
    raw = _report_bytes(run_dir)
    if raw is None or not isinstance(run_dir, (str, Path)):
        return []  # triage plan's --run-dir is a list: not a run folder
    if not report_writes.written_here(run_dir, raw):
        return []
    # after_run_notes reads the manifest too, and refuses one it can't read.
    demo = bool(getattr(args, "demo_app", False))
    return after_run_notes(
        run_dir,
        include_receipt=False,
        demo=demo,
        expected_report_sha256=hashlib.sha256(raw).hexdigest(),
        written_here=True,
    )


# -- verifying -------------------------------------------------------------------


def local_registry(
    home: Optional[Path] = None,
    *,
    env: Optional[Mapping[str, str]] = None,
    extra: Sequence["RoleKey"] = (),
) -> list["RoleKey"]:
    """This computer's key as ``this_computer``, plus pinned Cloud keys, plus ``extra``.

    Demo keys are never trusted by default.
    """
    from openadapt_types.receipt import RoleKey

    from openadapt_flow.offline_seal import public_key_entry, seal_home, signer_for

    keys: list[RoleKey] = list(extra)
    try:
        home = home or seal_home(env)
        entry = public_key_entry(home, signer=signer_for(home, env=env))
        if entry["key_id"] not in {k.key_id for k in keys}:
            keys.append(RoleKey(entry["key_id"], entry["public_key"], "this_computer"))
    except Exception:  # noqa: BLE001 - no key on this computer: trust nothing local
        pass
    # Lost-revocation class: a key listed twice keeps the revoked entry, so a
    # revocation from any source survives the merge.
    for k in _pinned_cloud_keys(home):
        same = [i for i, x in enumerate(keys) if x.key_id == k.key_id]
        if not same:
            keys.append(k)
        elif k.status == "revoked":
            for i in same:
                if keys[i].status != "revoked":
                    keys[i] = replace(
                        keys[i], status="revoked", revoked_at=k.revoked_at
                    )
    return keys


def _pinned_cloud_keys(home: Optional[Path]) -> list["RoleKey"]:
    """Cloud keys pinned with ``openadapt receipt keys pin`` (``seal keys pin``).

    The same file the older Cloud Seal check reads
    (:func:`openadapt_flow.agent.seal.load_pinned_registry`).
    """
    from openadapt_types.receipt import RoleKey

    try:
        from openadapt_flow.agent.seal import load_pinned_registry

        entries = load_pinned_registry()
    except Exception:  # noqa: BLE001 - nothing pinned: trust no Cloud key
        return []
    return [
        RoleKey(
            str(k["key_id"]),
            base64.b64encode(k["raw"]).decode("ascii"),
            "openadapt_cloud",
            k["status"],
            k.get("revoked_at"),
        )
        for k in entries
    ]


def load_role_registry(path: Path) -> list["RoleKey"]:
    from openadapt_types.receipt import parse_registry

    from openadapt_flow.offline_seal import loads_strict

    return parse_registry(loads_strict(Path(path).read_text(encoding="utf-8")))


def verify_run_receipt(
    run_dir: Path, registry: Sequence["RoleKey"]
) -> "ReceiptVerification":
    """Verify ``run_dir/receipt.json`` and check it covers the run's report bytes."""
    from openadapt_types import receipt as r

    from openadapt_flow import sealed_set
    from openadapt_flow.offline_seal import loads_strict

    run_dir = Path(run_dir)
    try:
        if not sealed_set.is_file(run_dir / RECEIPT_FILE):
            raise FileNotFoundError(RECEIPT_FILE)
        envelope = loads_strict(_read_existing(run_dir / RECEIPT_FILE))
    except FileNotFoundError:
        return r._refuse("unsigned", "no receipt.json")
    except (OSError, ValueError):
        return r._refuse("malformed", "receipt.json is not JSON")
    openings = None
    private = run_dir / PRIVATE_FILE
    if sealed_set.is_file(private):
        try:
            openings = loads_strict(_read_existing(private))
        except (OSError, ValueError):
            return r._refuse("malformed", "receipt.private.json is not JSON")
    result = r.verify_receipt(envelope, registry, openings=openings)
    if not result.ok or result.statement is None:
        return result
    # ``attach-seal`` keeps the signed bytes as report.pre-seal.json. The
    # file digest is checked against ``report.json`` and the canonical digest
    # against ``report.canonical``, never one against the other.
    for name in ("report.json", "report.pre-seal.json"):
        path = run_dir / name
        if not sealed_set.is_file(path):
            continue
        try:
            data = _read_existing(path)
        except (OSError, sealed_set.SealedSetError):
            return r._refuse("malformed", "the covered report is unreadable")
        try:
            canonical = r.report_canonical_sha256(loads_strict(data.decode("utf-8")))
        except (UnicodeDecodeError, ValueError):
            canonical = None
        if r.report_subject_match(
            result.statement, file_bytes=data, canonical_sha256=canonical
        ):
            if name != "report.json" and (run_dir / "report.json").is_file():
                # Say which bytes it covers: never a silent pass for a
                # report.json that changed after signing.
                result = replace(
                    result,
                    detail="covers report.pre-seal.json; report.json changed after signing",
                )
            return _with_anchor(run_dir, envelope, result, registry)
    if not sealed_set.is_file(run_dir / "report.json"):
        # A run folder's receipt is checked against its report: without the
        # signed bytes there is nothing to verify it over.
        return r._refuse("malformed", "the run folder has no report.json")
    return r._refuse("bad_signature", "report.json changed after it was signed")


def _with_anchor(
    run_dir: Path,
    envelope: Mapping[str, Any],
    result: "ReceiptVerification",
    registry: Sequence["RoleKey"],
) -> "ReceiptVerification":
    """Add "Logged publicly at <time>" when ``receipt.anchor.json`` verifies.

    The anchor must be signed by a key that signed the receipt and is pinned
    here. An anchor file that doesn't verify refuses the receipt.
    """
    import dataclasses
    from datetime import datetime, timezone

    from openadapt_types import receipt as r

    from openadapt_flow.offline_seal import anchor_present
    from openadapt_flow.seal_anchor import (
        anchor_path,
        load_anchor,
        verify_receipt_anchor,
    )

    path = anchor_path(run_dir / RECEIPT_FILE)
    # Absent only when nothing is at the name and no sealed index records
    # it: a FIFO, link or directory there, or an anchor a partial restore
    # dropped, is an anchor that doesn't verify.
    if not anchor_present(path):
        return result
    anchor = load_anchor(run_dir / RECEIPT_FILE) or {"schema": "unreadable"}
    for check in result.signers:
        key = next((k for k in registry if k.key_id == check.key_id), None)
        if key is None:
            continue
        found = verify_receipt_anchor(
            envelope, anchor, base64.b64decode(key.public_key)
        )
        if found.ok and found.integrated_time is not None:
            when = datetime.fromtimestamp(found.integrated_time, timezone.utc)
            line = f"Logged publicly at {when.strftime('%Y-%m-%dT%H:%M:%SZ')}"
            return dataclasses.replace(
                result, signer_lines=(*result.signer_lines, line)
            )
    return r._refuse("inconsistent", f"{path.name} doesn't verify for this receipt")
