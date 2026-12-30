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

The run folder's lock and in-run writes live in ``_receipt_run_dir``, the
statement's lines in ``_receipt_statement``, and a resumed run's settlement in
``_receipt_settlement``; every name is re-exported here.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import stat
from dataclasses import replace
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    Any,
    Mapping,
    Optional,
    Sequence,
)

if TYPE_CHECKING:
    from openadapt_types.job_spec import JobBinding
    from openadapt_types.receipt import ReceiptVerification, RoleKey

    from openadapt_flow.ir import RunReport
    from openadapt_flow.runtime.durable.checkpoint import RunManifest
    from openadapt_flow.seal_keys import SealSigner

from openadapt_flow import _receipt_run_dir, _receipt_statement
from openadapt_flow._receipt_run_dir import (
    _HELD,
    LOCK_FILE,
    ReceiptRecordError,
    _check_pinned,
    _classify_pinned,
    _forget_inherited_holds,
    _held,
    _held_at,
    _pin_directory,
    _pin_once,
    _reentered,
    _run_identity,
    _sealed_pins,
    _spelling,
    _take_receipt_lock,
    held_directory,
    held_sealed,
    publish_file,
    read_in_run,
    read_in_run_with_stat,
    receipt_lock,
    rename_in_run,
    save_report_bytes,
    unlink_in_run,
)
from openadapt_flow._receipt_settlement import (
    SETTLEMENT_BARRIER,
    TERMINAL_CANDIDATE,
    _barrier,
    _check_settlement,
    _on_disk,
    _regular_on_disk,
    _require_attempt,
    _run_entry,
    _sha256_tag,
    correct_resumed_report,
    promote_report,
    publish_resumed_report,
    rebind_settlement,
    require_candidate,
    settle_resumed_report,
    settled_pause,
)
from openadapt_flow._receipt_statement import (
    _EVIDENCE_CHECK,
    _EVIDENCE_GLOBS,
    _SHA256,
    _approval,
    _evidence_scope,
    _line,
    _occurrences,
    _saves_from_results,
    _screen_read_every_field,
    _tally_lines,
    _verified_verdict,
    _write_lines,
    build_statement,
    evidence_lines,
    readback_block,
)

RECEIPT_FILE = "receipt.json"
PRIVATE_FILE = "receipt.private.json"
CARD_FILE = "receipt.card.json"
ENV_MODE = "OPENADAPT_RECEIPT"


def mode_enabled(env: Optional[Mapping[str, str]] = None) -> bool:
    """On by default; ``OPENADAPT_RECEIPT=off`` turns it off."""
    env = os.environ if env is None else env
    return env.get(ENV_MODE, "on").strip().lower() not in ("0", "off", "false", "no")


def _write(path: Path, payload: Mapping[str, Any], *, private: bool = False) -> None:
    """Publish a receipt file: in an encrypted run (the default) the receipt
    is a structural file of its set, the private openings and the card are
    sealed with it; in plaintext it is owner-only until it is complete."""
    data = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    _receipt_run_dir.publish_file(path, data, mode=0o600 if private else 0o644)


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
    job_binding: Optional["JobBinding | Mapping[str, Any]"] = None,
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

    ``job_binding`` (:class:`openadapt_types.job_spec.JobBinding`, or a mapping
    of its fields) signs the job, work item and attempt this run was onto the
    receipt. Its ids are signed in plain text and show on the public card, so
    they must be opaque.

    Idempotent: an existing receipt over the same report bytes is kept. A
    receipt over different bytes is never silently replaced, and neither is
    one that names another job, or none (``already_signed``); a call without
    ``job_binding`` keeps whatever job the receipt names. A receipt with
    handoff lines isn't kept this way yet: a second call refuses it
    (``already_signed``), because its confirmations' salts are drawn again.

    A receipt larger than a verifier reads (``MAX_PAYLOAD_BYTES``) is refused
    (``receipt_too_large``) before anything is signed or written.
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
        job_binding,
    )[0]


def _signed_receipt(run_dir: Path, *args: Any) -> tuple[dict[str, Any], bool]:
    """:func:`write_receipt_record`, and whether the demo key signed it: what
    the run's receipt line says, never re-read from its provenance."""
    with _receipt_run_dir.receipt_lock(run_dir) as pinned:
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
    job_binding: Optional["JobBinding | Mapping[str, Any]"] = None,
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
    statement, openings = _receipt_statement.build_statement(
        report,
        digest,
        flow_version=flow_version,
        run_dir=run_dir,
        evidence_key=evidence_key,
        job_binding=job_binding,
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
                if job_binding is None:
                    # This caller names no job: the signed one stands.
                    previous.pop("job_binding", None)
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
    # The whole statement, with its confirmations: a larger one would be signed
    # and written, and then refused by every verifier.
    size = len(r.statement_payload(statement))
    if size > r.MAX_PAYLOAD_BYTES:
        raise ReceiptRecordError(
            "receipt_too_large",
            f"{size} bytes; a receipt holds at most {r.MAX_PAYLOAD_BYTES}",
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


# Every name here and in the parts, so existing imports of any keep working.
__all__ = [
    "after_run_notes",
    "_approval",
    "_awaiting_counterparty",
    "AWAITING_REASON",
    "_barrier",
    "_both_absent",
    "build_statement",
    "CARD_FILE",
    "_check_pinned",
    "_check_settlement",
    "_classify_pinned",
    "correct_resumed_report",
    "ENV_MODE",
    "_EVIDENCE_CHECK",
    "_EVIDENCE_GLOBS",
    "evidence_lines",
    "_evidence_scope",
    "_finished_set",
    "_forget_inherited_holds",
    "_HELD",
    "_held",
    "_held_at",
    "held_directory",
    "held_sealed",
    "_line",
    "load_role_registry",
    "local_registry",
    "LOCK_FILE",
    "manifest_paths",
    "mode_enabled",
    "_occurrences",
    "_on_disk",
    "_pin_directory",
    "_pin_once",
    "_pinned_cloud_keys",
    "_plaintext_report",
    "post_command_notes",
    "PRIVATE_FILE",
    "promote_report",
    "public_reveal",
    "publish_file",
    "publish_resumed_report",
    "_read_existing",
    "read_in_run",
    "read_in_run_with_stat",
    "read_manifest",
    "readback_block",
    "rebind_settlement",
    "receipt_after_run",
    "RECEIPT_FILE",
    "receipt_lock",
    "_receipt_present",
    "ReceiptRecordError",
    "_reentered",
    "_refuse_other_seal",
    "refuse_unpublished_rejection",
    "_regular_on_disk",
    "rename_in_run",
    "_report_bytes",
    "report_bytes_or_refuse",
    "report_is_synthetic",
    "_require_attempt",
    "require_candidate",
    "_run_entry",
    "_run_identity",
    "save_report_bytes",
    "save_settled_report",
    "_saves_from_results",
    "_screen_read_every_field",
    "_sealed_pins",
    "settle_resumed_report",
    "settled_pause",
    "SETTLEMENT_BARRIER",
    "_SHA256",
    "_sha256_tag",
    "_signed_receipt",
    "_spelling",
    "_take_receipt_lock",
    "_tally_lines",
    "TERMINAL_CANDIDATE",
    "unlink_in_run",
    "_verified_verdict",
    "verify_run_receipt",
    "_with_anchor",
    "_write",
    "_write_lines",
    "_write_locked",
    "write_public_card",
    "write_receipt_record",
    "_writer_header_intact",
]
