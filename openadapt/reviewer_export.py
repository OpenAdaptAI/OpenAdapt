"""A reviewer copy of one receipt: a short signed summary someone else can check offline.

A wrap receipt or a quickstart run's Seal stays on this computer, with the
record references and inputs it covers. A reviewer copy is a separate file
built from an allow-list of fields: the outcome, how the save was checked,
whether the record was reopened, the time, the source receipt's digest and
signer, and what the summary cannot tell the reader. It never carries a
pinned value, a typed input, a reason text, an action name, a path, a URL or
a screenshot. Before anything is written, every text value is scanned for
this computer's user name, host name and home folder, file paths, URLs,
email, IP and MAC addresses and key material; a hit stops the export instead
of being cut out.

The summary is signed on its own (Ed25519, its own domain string), because a
summary is not the original: the source receipt's signature covers fields
the summary leaves out. With no key the file says ``unsigned_summary`` and
:func:`verify_reviewer_export` refuses it.

Two files come out: ``reviewer-summary.json`` (the exact signed bytes) and
``reviewer-summary.html`` (a page to read, with no scripts and no outside
requests, holding the same bytes). Nothing is uploaded; sharing the files is
up to the person. Check either file with no network::

    python -m openadapt.reviewer_export verify reviewer-summary.json --key KEY

:func:`verify_reviewer_export` accepts a file only when its bytes are exactly
the form this module writes, its digest matches, and its signature verifies
against a key the caller supplies. The key named inside the file is never
trusted. Changing any byte of the file fails.
"""

from __future__ import annotations

import argparse
import base64
import getpass
import hashlib
import html
import json
import platform
import re
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional, Sequence

__all__ = [
    "FOOTER",
    "REVIEWER_SCHEMA",
    "ReviewerExport",
    "ReviewerExportCheck",
    "ReviewerExportError",
    "check_reviewer_export",
    "export_reviewer_summary",
    "verify_reviewer_export",
]

REVIEWER_SCHEMA = "openadapt.reviewer-summary/v1"
SIGNING_DOMAIN = b"openadapt.reviewer-summary/v1\n"
#: Under the evidence, outside the signed summary.
FOOTER = "Verify this receipt offline"
JSON_NAME = "reviewer-summary.json"
HTML_NAME = "reviewer-summary.html"

SIGNED = "ed25519"
UNSIGNED = "unsigned_summary"

_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_B64_SIG = re.compile(r"^[A-Za-z0-9+/]{86}==$")
_KEY_ID = re.compile(r"^seal-ed25519-[0-9a-f]{16}$")
_TIMESTAMP = re.compile(
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]{1,6})?Z$"
)
_RUN_OUTCOME = re.compile(r"^[A-Z][A-Z_]{0,31}$")
_CATEGORY = re.compile(r"^[a-z][a-z0-9_-]{0,47}$")

_WRAP_OUTCOMES = ("confirmed", "refuted", "uncertain", "blocked", "unchecked")
_REOPENED = ("reopened", "separate_session")

#: What each ``checked_how`` means, in words the HTML page shows.
CHECK_WORDS: Mapping[str, str] = {
    "caller_check": "The caller's own check ran. OpenAdapt did not see what it read.",
    "same_screen": "Read back on the same screen after saving.",
    "reopened": "The record was reopened and read back.",
    "separate_session": "Read back in a separate session.",
    "system_of_record": "Read back from the system of record.",
    "unchecked": "Not checked after the action.",
    "run_checks": "Each step's check ran on the screen during the run.",
    "not_recorded": "The receipt did not record how the result was checked.",
    "counterparty_confirmed": "The counterparty confirmed the result.",
}

#: What a summary cannot tell its reader, by code.
UNKNOWN_WORDS: Mapping[str, str] = {
    "check_declared_by_caller": (
        "How the check read the result is what the caller declared; "
        "the receipt holds no screen evidence of its own."
    ),
    "check_contents": "What the check read is not in this summary.",
    "not_reopened": "The record was not reopened after saving.",
    "reopen_not_recorded": "Whether the record was reopened is not in this summary.",
    "source_unsigned": "The source receipt was not signed.",
    "source_signer_trust": (
        "This summary does not say whether you trust the key that signed "
        "the source receipt. Ask for that key separately."
    ),
    "record_values": "Record values and inputs stay with the operator.",
}

#: A quickstart run's signed receipt (``receipt.json``, an in-toto statement).
RUN_RECEIPT_TYPE = "https://openadapt.ai/record/run/v1"
#: ``provenance`` a run summary may state; the bundled sample app is the only one.
_PROVENANCE = (None, "synthetic-tutorial")
_NOT_COVERED = re.compile(r"^[a-z][a-z0-9_]{0,63}$")

_SOURCE_KINDS = ("wrap_receipt", "quickstart_run", "quickstart_receipt")
_SOURCE_SCHEMAS = {
    "wrap_receipt": "openadapt.wrap_receipt/v1",
    "quickstart_run": "openadapt.local-seal/v1",
    "quickstart_receipt": RUN_RECEIPT_TYPE,
}
#: Values this module writes itself; the user and host name scan skips them.
_FIXED = frozenset(
    {REVIEWER_SCHEMA, SIGNED, UNSIGNED, FOOTER, *_SOURCE_KINDS, *_WRAP_OUTCOMES}
    | set(CHECK_WORDS)
    | set(UNKNOWN_WORDS)
    | set(_SOURCE_SCHEMAS.values())
    | {"synthetic-tutorial"}
)
#: Digests, signatures and keys; checked by shape, not scanned as text.
_OPAQUE = frozenset({"sha256", "signature", "public_key", "key_fingerprint", "key_id"})

_LEAKS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("a file path", re.compile(r"(^|[\s\"'=(])(/Users/|/home/|/root/|/var/|/tmp/|~/)")),
    ("a Windows path", re.compile(r"[A-Za-z]:\\|\\\\[A-Za-z0-9]")),
    ("a URL", re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://|www\.", re.I)),
    ("an email address", re.compile(r"[^\s@]+@[^\s@]+\.[A-Za-z]{2,}")),
    (
        "an IP address",
        re.compile(r"(?<![0-9.])(?:[0-9]{1,3}\.){3}[0-9]{1,3}(?![0-9.])"),
    ),
    (
        "a MAC address",
        re.compile(r"(?<![0-9A-Fa-f])(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}"),
    ),
    ("key material", re.compile(r"-----BEGIN|PRIVATE KEY", re.I)),
)
_IPV6 = re.compile(
    r"(?<![0-9A-Fa-f:])(?:[0-9A-Fa-f]{0,4}:){2,7}[0-9A-Fa-f]{1,4}(?![0-9A-Fa-f:])"
)


class ReviewerExportError(ValueError):
    """The source can't be summarized, or the summary would carry an identifier."""


@dataclass(frozen=True)
class ReviewerExport:
    """One reviewer copy: the signed JSON bytes and the page that shows them."""

    summary: Mapping[str, Any]
    json_bytes: bytes
    html: str
    signed: bool
    key_id: Optional[str] = None
    written: tuple[Path, ...] = field(default=())

    def write(self, out_dir: str | Path) -> tuple[Path, Path]:
        """Write ``reviewer-summary.json`` and ``.html`` into ``out_dir``. No network."""
        folder = Path(out_dir)
        folder.mkdir(parents=True, exist_ok=True)
        json_path = folder / JSON_NAME
        html_path = folder / HTML_NAME
        json_path.write_bytes(self.json_bytes)
        # Bytes, not text: a text write on Windows turns \n into \r\n, and the
        # page must stay byte-for-byte the page drawn from the signed JSON.
        html_path.write_bytes(self.html.encode("utf-8"))
        return json_path, html_path

    def write_pdf(self, out_dir: str | Path) -> Path:
        """Print only the in-memory canonical page, never a path or remote URL."""
        try:
            from playwright.sync_api import sync_playwright

            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True)
                try:
                    page = browser.new_page(java_script_enabled=False, offline=True)
                    page.set_content(self.html)
                    pdf = page.pdf(format="Letter", print_background=True)
                finally:
                    browser.close()
        except Exception as exc:
            # Playwright can be installed without the matching Chromium binary.
            raise ReviewerExportError(
                "Could not print the PDF. Install Playwright with 'python -m pip "
                "install playwright' and 'python -m playwright install chromium', "
                "or open reviewer-summary.html in a browser and print to PDF."
            ) from exc
        path = Path(out_dir) / "reviewer-summary.pdf"
        path.write_bytes(pdf)
        return path


@dataclass(frozen=True)
class ReviewerExportCheck:
    """What :func:`check_reviewer_export` found.

    ``reason`` is ``signed`` (the signature verifies against a trusted key),
    ``unsigned``, ``unknown_signer``, ``revoked_key``, ``bad_signature``,
    ``bad_digest``, ``not_canonical`` (the bytes differ from the form this
    module writes) or ``malformed``.
    """

    ok: bool
    reason: str
    detail: str = ""
    key_id: Optional[str] = None
    summary: Optional[Mapping[str, Any]] = None


# -- building -----------------------------------------------------------------


def export_reviewer_summary(
    source: Any,
    *,
    out_dir: str | Path | None = None,
    task_category: Optional[str] = None,
    signing_key: Any = None,
    keys: Path | None = None,
    signer_factory: Callable[[], Any] | None = None,
    sign: bool = True,
    now: Optional[datetime] = None,
) -> ReviewerExport:
    """Build a reviewer copy of ``source``; write it to ``out_dir`` when given.

    ``source`` is a ``WrapReceipt`` (or its ``to_dict()``), a quickstart run
    folder, or a ``SealCard`` from that folder. A run's Seal and signed receipt
    must verify against the current report. ``keys`` pins a source registry
    as in ``openadapt verify``. A wrap receipt can also be checked against
    the signer's own public key. A digest-only wrap receipt can produce
    only an unsigned copy. ``task_category`` is an optional short label such as
    ``chart-note`` (lowercase letters, digits, ``-`` and ``_``).

    ``signing_key`` is an Ed25519 private key (object, 32-byte seed, hex
    seed or PEM path) or a Seal signer with ``sign()`` and ``public_raw()``.
    Without an explicit key, verified sample runs use the demo key. Other
    runs use ``signer_factory()`` if supplied, else the local trust key.
    With no key or ``sign=False``, the copy says ``unsigned_summary``.
    """
    if hasattr(source, "to_dict"):
        source = source.to_dict()
    if isinstance(source, Mapping):
        source = dict(source)
    body = _summary_body(source, task_category=task_category, now=now, keys=keys)
    if sign and signing_key is None:
        if body["source"]["provenance"] == "synthetic-tutorial":
            try:
                from openadapt_flow.offline_seal import demo_signer_for

                signing_key = demo_signer_for()
            except (ImportError, OSError, RuntimeError, ValueError) as exc:
                raise ReviewerExportError("Cannot sign with the demo key.") from exc
        elif signer_factory is not None:
            signing_key = signer_factory()
    signer = _signer(signing_key) if sign else None
    if isinstance(source, Mapping):
        _verify_wrap(source, keys, signer[1] if signer else None)
    if signer is None:
        body["integrity"] = UNSIGNED
        body["signer"] = None
    else:
        _, raw_public = signer
        key_id, fingerprint = _key_names(raw_public)
        body["integrity"] = SIGNED
        body["signer"] = {
            "key_id": key_id,
            "key_fingerprint": fingerprint,
            "public_key": raw_public.hex(),
        }
    _validate_summary(body)
    _refuse_identifiers(body)
    canonical = _canonical(body)
    envelope: dict[str, Any] = {
        "summary": body,
        "sha256": hashlib.sha256(canonical).hexdigest(),
        "signature": None,
        "footer": FOOTER,
    }
    if signer is not None:
        sign_fn, _ = signer
        envelope["signature"] = base64.b64encode(
            sign_fn(SIGNING_DOMAIN + canonical)
        ).decode("ascii")
    data = _file_bytes(envelope)
    signer_block = body["signer"]
    export = ReviewerExport(
        summary=body,
        json_bytes=data,
        html=_render_html(body, data),
        signed=signer is not None,
        key_id=signer_block["key_id"] if signer_block else None,
    )
    if out_dir is not None:
        export = replace(export, written=export.write(out_dir))
    return export


def _summary_body(
    source: Any,
    *,
    task_category: Optional[str],
    now: Optional[datetime],
    keys: Path | None,
) -> dict[str, Any]:
    if task_category is not None and not _CATEGORY.match(str(task_category)):
        raise ReviewerExportError(
            "task_category must be a short label: lowercase letters, digits, - and _"
        )
    from openadapt.quickstart.seal_link import SealCard

    try:
        if isinstance(source, (str, Path, SealCard)):
            card = source if isinstance(source, SealCard) else None
            run_dir = card.run_dir if card else Path(source)
            if run_dir is None:
                raise ReviewerExportError(
                    "Not verified: a Seal card needs its run folder."
                )
            parts = _from_run_dir(run_dir, keys, card)
        elif isinstance(source, Mapping):
            parts = _from_wrap_receipt(source)
        else:
            raise ReviewerExportError(
                "source must be a WrapReceipt, a receipt mapping or a quickstart run folder"
            )
    except ReviewerExportError:
        raise
    except Exception as exc:
        # Fail closed without printing paths, private openings or report values.
        raise ReviewerExportError(
            "Not verified: cannot check the source files or keys."
        ) from exc
    when = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    return {
        "schema": REVIEWER_SCHEMA,
        "exported_at": when.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "task_category": task_category,
        **parts,
    }


def _verify_wrap(
    data: Mapping[str, Any], keys: Path | None, signer: bytes | None
) -> None:
    from openadapt.receipt_verify import _wrap_registry
    from openadapt.wrap_sdk import check_wrap_receipt

    try:
        if keys is None and signer is None and data.get("signature") is None:
            checked = check_wrap_receipt(data, allow_digest_only=True)
        else:
            # A wrapper can sign its own reviewer copy. Never take a key
            # from the receipt, and always honor an explicit registry.
            own = signer is not None and data.get("key_id") == _key_names(signer)[0]
            trusted = [signer] if keys is None and own else _wrap_registry(keys)
            checked = check_wrap_receipt(data, trusted_keys=trusted)
    except (ImportError, OSError, TypeError, ValueError) as exc:
        raise ReviewerExportError(
            "Not verified: cannot check the wrap receipt."
        ) from exc
    if not checked.ok or checked.key_id != data.get("key_id"):
        raise ReviewerExportError("Not verified: invalid wrap receipt.")
    if checked.signed:
        _check_encoding(data["signature"])


def _from_wrap_receipt(data: Mapping[str, Any]) -> dict[str, Any]:
    from openadapt.wrap_sdk import RECEIPT_SCHEMA, wrap_receipt_word

    signature = data.get("signature")
    checked_how = data.get("checked_how")
    unknowns = ["record_values", "source_signer_trust"]
    if checked_how not in ("system_of_record",):
        unknowns.insert(0, "check_declared_by_caller")
    if checked_how in ("caller_check", "unchecked"):
        unknowns.append("check_contents")
    if checked_how not in _REOPENED:
        unknowns.append("not_reopened")
    if signature is None:
        unknowns.append("source_unsigned")
    return {
        "source": {
            "kind": "wrap_receipt",
            "schema": RECEIPT_SCHEMA,
            "sha256": data.get("sha256"),
            "signature": signature,
            "key_id": data.get("key_id") if signature else None,
            "timestamp": _seconds(data.get("timestamp")),
            "provenance": None,
        },
        "result": {
            "outcome": data.get("outcome"),
            "word": wrap_receipt_word(data),
            "dispatched": data.get("dispatched"),
            "replayed": data.get("replayed"),
        },
        "check": {
            "checked_how": checked_how,
            "reopened": checked_how in _REOPENED,
            "pinned_fields": len(data.get("identity") or {}),
        },
        "unknowns": sorted(set(unknowns)),
    }


def _check_encoding(value: str) -> None:
    """Reject changed base64 padding bits even if they decode to the same bytes."""
    if (
        base64.b64encode(base64.b64decode(value, validate=True)).decode("ascii")
        != value
    ):
        raise ReviewerExportError("Not verified: noncanonical base64.")


def _run_json(path: Path) -> dict[str, Any] | None:
    """Only absence permits another format. Null, duplicate keys and bad files refuse."""
    from openadapt_flow import sealed_set
    from openadapt_types.receipt import loads_strict

    try:
        raw = sealed_set.read_bytes(path)
    except FileNotFoundError:
        return None
    data = loads_strict(raw.decode("utf-8"))
    if not isinstance(data, dict):
        raise ReviewerExportError(f"Not verified: malformed {path.name}.")
    return data


def _from_run_dir(run_dir: Path, keys: Path | None, card: Any) -> dict[str, Any]:
    """Verify the same documents we summarize. Never fall back after a bad signature."""
    from openadapt_flow import sealed_set
    from openadapt_types import receipt as r

    from openadapt.quickstart.seal_link import RECEIPT_SCHEMA

    seal = _run_json(run_dir / "seal.json")
    envelope = _run_json(run_dir / "receipt.json")
    summary = _run_json(run_dir / "run-summary.json")
    if envelope is not None and envelope.get("schema_version") == RECEIPT_SCHEMA:
        # Before Flow 3.5 receipt.json held the unsigned run summary.
        if summary is not None and summary != envelope:
            raise ReviewerExportError("Not verified: conflicting run summaries.")
        summary, envelope = envelope, None
    if card is not None and (card.seal != seal or card.receipt != summary):
        raise ReviewerExportError("Not verified: the Seal card changed.")

    raw = sealed_set.read_bytes(run_dir / "report.json")
    digest = hashlib.sha256(raw).hexdigest()
    report = r.loads_strict(raw.decode("utf-8"))
    if (
        not isinstance(report, dict)
        or type(report.get("synthetic_app", False)) is not bool
    ):
        raise ReviewerExportError("Not verified: malformed report.json.")
    sample = report.get("synthetic_app", False)
    if summary is not None:
        from openadapt_flow.receipt import RunReceipt

        checked = RunReceipt.model_validate(summary)
        tutorial = checked.provenance == "synthetic-tutorial"
        if "synthetic_app" in report and sample != tutorial:
            raise ReviewerExportError("Not verified: conflicting run provenance.")
        sample = sample or tutorial
        # A summary's digest alone is unsigned. Cross-check its display fields
        # against the report covered by the Seal or the receipt below.
        facts = _report_facts(report)
        shown = {name: getattr(checked, name) for name in facts}
        if (
            checked.bundle_digest != report.get("bundle_content_digest")
            or shown != facts
        ):
            raise ReviewerExportError(
                "Not verified: the run summary differs from report.json."
            )

    if seal is not None:
        _verify_seal(seal, report, digest, keys)
    if envelope is not None:
        return _verified_receipt(run_dir, envelope, report, digest, sample, keys)
    if seal is None:
        raise ReviewerExportError("Not verified: no signed Seal or receipt.")
    return _from_seal(seal, _report_facts(report), sample)


def _verify_seal(
    seal: dict[str, Any], report: dict[str, Any], digest: str, keys: Path | None
) -> None:
    from openadapt_flow import offline_seal

    registry = (
        offline_seal.load_registry(keys)
        if keys is not None
        else offline_seal.parse_key_registry([offline_seal.public_key_entry()])
    )
    verified = offline_seal.verify_local_seal(seal, digest, registry)
    if not verified.ok:
        raise ReviewerExportError(f"Not verified: seal.json ({verified.reason}).")
    _check_encoding(seal["signature"])
    if (
        seal.get("subject_kind") != "run-report"
        or seal.get("outcome") not in (None, report.get("execution_outcome"))
        or seal != offline_seal.LocalSealV1.model_validate(seal).wire()
    ):
        raise ReviewerExportError("Not verified: the Seal does not describe this run.")


def _report_facts(report: Mapping[str, Any]) -> dict[str, Any]:
    """The run summary fields that the signed report actually covers."""
    from openadapt_flow.public_seal import _checks

    results = report["results"]
    checks = _checks(report)
    return {
        "outcome": report["execution_outcome"],
        "steps_ok": sum(step["ok"] is True for step in results),
        "steps_total": len(results),
        "model_calls": report.get("model_calls", 0),
        "effects_confirmed": checks["effects"]["confirmed"],
        "effects_required": checks["effects"]["required"],
        "postconditions_confirmed": checks["postconditions"]["confirmed"],
        "postconditions_required": checks["postconditions"]["required"],
    }


def _verified_receipt(
    run_dir: Path,
    envelope: dict[str, Any],
    report: dict[str, Any],
    digest: str,
    sample: bool,
    keys: Path | None,
) -> dict[str, Any]:
    from openadapt_flow.receipt_record import (
        PRIVATE_FILE,
        _with_anchor,
        load_role_registry,
    )
    from openadapt_types import receipt as r

    from openadapt.receipt_verify import _registry

    if sample:
        from openadapt.quickstart.engine import demo_key_registry

        registry = (
            load_role_registry(keys)
            if keys is not None
            else r.parse_registry(demo_key_registry())
        )
    else:
        registry = _registry(keys)
    openings = _run_json(run_dir / PRIVATE_FILE)
    result = r.verify_receipt(envelope, registry, openings=openings)
    if result.ok:
        result = _with_anchor(run_dir, envelope, result, registry)
    if not result.ok or result.statement is None:
        raise ReviewerExportError(f"Not verified: receipt.json ({result.reason}).")
    _check_encoding(envelope["payload"])
    for signature in envelope["signatures"]:
        _check_encoding(signature["sig"])
    if sample and not result.demo:
        raise ReviewerExportError("Not verified: the sample needs a demo signature.")
    # Unlike folder verification, export cannot accept an older pre-seal
    # report or a canonical match in place of a changed file digest.
    subjects = {s["name"]: s["digest"]["sha256"] for s in result.statement["subject"]}
    if ("report.json" in subjects and subjects["report.json"] != digest) or (
        "report.canonical" in subjects
        and subjects["report.canonical"] != r.report_canonical_sha256(report)
    ):
        raise ReviewerExportError(
            "Not verified: receipt.json does not match report.json."
        )
    return _from_run_receipt(
        result.statement, envelope["signatures"][0], digest, result.demo
    )


def _from_run_receipt(
    statement: Mapping[str, Any],
    signature: Mapping[str, str],
    digest: str,
    sample: bool,
) -> dict[str, Any]:
    """Copy only allow-listed fields of the verified in-toto statement."""
    predicate = statement["predicate"]
    scope = predicate.get("evidence_scope", {})
    checks = predicate["checks"]
    level = scope.get("check_level", "not_recorded")
    parts = {
        "source": {
            "kind": "quickstart_receipt",
            "schema": RUN_RECEIPT_TYPE,
            "sha256": digest,
            "signature": signature["sig"],
            "key_id": signature["keyid"],
            "timestamp": predicate["started_hour"],
            "provenance": "synthetic-tutorial" if sample else None,
        },
        "result": {
            "outcome": predicate["outcome"],
            "word": scope.get("word", "RECORDED"),
            "steps_ok": predicate["steps"]["ok"],
            "steps_total": predicate["steps"]["total"],
            "model_calls": predicate["model_calls"],
        },
        "check": {
            "checked_how": level,
            "reopened": None if not scope else level in _REOPENED,
            "effects_confirmed": checks["effects"]["confirmed"],
            "effects_required": checks["effects"]["required"],
            "checks_confirmed": checks["postconditions"]["confirmed"],
            "checks_required": checks["postconditions"]["required"],
            "not_covered": sorted(set(scope.get("not_covered") or [])),
        },
    }
    unknowns = ["record_values", "source_signer_trust"]
    if not scope:
        unknowns.append("reopen_not_recorded")
    elif level not in _REOPENED:
        unknowns.append("not_reopened")
    parts["unknowns"] = sorted(unknowns)
    return parts


def _from_seal(
    seal: dict[str, Any], facts: dict[str, Any], sample: bool
) -> dict[str, Any]:
    from openadapt.quickstart.seal_link import SEAL_SCHEMA

    return {
        "source": {
            "kind": "quickstart_run",
            "schema": SEAL_SCHEMA,
            "sha256": seal["subject_sha256"],
            "signature": seal["signature"],
            "key_id": seal["key_id"],
            "timestamp": seal["issued_at"],
            "provenance": "synthetic-tutorial" if sample else None,
        },
        "result": {
            "outcome": facts["outcome"],
            "steps_ok": facts["steps_ok"],
            "steps_total": facts["steps_total"],
            "model_calls": facts["model_calls"],
        },
        "check": {
            "checked_how": "run_checks",
            "reopened": None,
            "effects_confirmed": facts["effects_confirmed"],
            "effects_required": facts["effects_required"],
            "checks_confirmed": facts["postconditions_confirmed"],
            "checks_required": facts["postconditions_required"],
        },
        "unknowns": sorted(
            ["record_values", "reopen_not_recorded", "source_signer_trust"]
        ),
    }


def _seconds(value: Any) -> Any:
    """``2026-12-14T10:00:00.123456Z`` as ``2026-12-14T10:00:00Z``; other values unchanged."""
    if isinstance(value, str) and _TIMESTAMP.match(value):
        return value[:19] + "Z"
    return value


def _signer(signing_key: Any) -> Optional[tuple[Any, bytes]]:
    """``(sign(bytes) -> bytes, raw public key)``, or None with no key."""
    if signing_key is not None and hasattr(signing_key, "public_raw"):
        return signing_key.sign, bytes(signing_key.public_raw())
    from openadapt.wrap_sdk import (
        _default_signing_key,
        _load_signing_key,
        _raw_public_bytes,
    )

    key = (
        _default_signing_key()
        if signing_key is None
        else _load_signing_key(signing_key)
    )
    if key is None:
        return None
    return key.sign, _raw_public_bytes(key.public_key())


def _key_names(raw_public: bytes) -> tuple[str, str]:
    from openadapt.wrap_sdk import _key_id_and_fingerprint

    return _key_id_and_fingerprint(raw_public)


# -- shape and privacy --------------------------------------------------------

_TOP_KEYS = {
    "schema",
    "exported_at",
    "task_category",
    "source",
    "result",
    "check",
    "unknowns",
    "integrity",
    "signer",
}
_SOURCE_KEYS = {
    "kind",
    "schema",
    "sha256",
    "signature",
    "key_id",
    "timestamp",
    "provenance",
}
_RESULT_KEYS = {
    "wrap_receipt": {"outcome", "word", "dispatched", "replayed"},
    "quickstart_run": {"outcome", "steps_ok", "steps_total", "model_calls"},
    "quickstart_receipt": {
        "outcome",
        "word",
        "steps_ok",
        "steps_total",
        "model_calls",
    },
}
_CHECK_KEYS = {
    "wrap_receipt": {"checked_how", "reopened", "pinned_fields"},
    "quickstart_run": {
        "checked_how",
        "reopened",
        "effects_confirmed",
        "effects_required",
        "checks_confirmed",
        "checks_required",
    },
    "quickstart_receipt": {
        "checked_how",
        "reopened",
        "effects_confirmed",
        "effects_required",
        "checks_confirmed",
        "checks_required",
        "not_covered",
    },
}
_WORDS = re.compile(r"^[A-Z][A-Z_]{0,31}$")


def _require(ok: bool, what: str) -> None:
    if not ok:
        raise ReviewerExportError(f"the summary's {what} is missing or not allowed")


def _count(value: Any) -> bool:
    return type(value) is int and 0 <= value < 1_000_000


def _validate_summary(body: Any) -> None:
    """Every field is one this module writes, in the shape it writes it."""
    _require(isinstance(body, dict) and set(body) == _TOP_KEYS, "field list")
    _require(body["schema"] == REVIEWER_SCHEMA, "schema")
    _require(
        isinstance(body["exported_at"], str)
        and bool(_TIMESTAMP.match(body["exported_at"])),
        "export time",
    )
    category = body["task_category"]
    _require(
        category is None
        or (isinstance(category, str) and bool(_CATEGORY.match(category))),
        "task category",
    )

    source = body["source"]
    _require(isinstance(source, dict) and set(source) == _SOURCE_KEYS, "source")
    kind = source["kind"]
    _require(kind in _SOURCE_KINDS, "source kind")
    _require(source["schema"] == _SOURCE_SCHEMAS[kind], "source schema")
    _require(source["provenance"] in _PROVENANCE, "provenance")
    _require(kind != "wrap_receipt" or source["provenance"] is None, "provenance")
    _require(
        isinstance(source["sha256"], str) and bool(_SHA256.match(source["sha256"])),
        "source digest",
    )
    sig = source["signature"]
    _require(
        sig is None or (isinstance(sig, str) and bool(_B64_SIG.match(sig))),
        "source signature",
    )
    kid = source["key_id"]
    _require(
        kid is None or (isinstance(kid, str) and bool(_KEY_ID.match(kid))),
        "source key id",
    )
    _require(sig is not None or kid is None, "source key id")
    stamp = source["timestamp"]
    _require(isinstance(stamp, str) and bool(_TIMESTAMP.match(stamp)), "source time")

    result = body["result"]
    _require(isinstance(result, dict) and set(result) == _RESULT_KEYS[kind], "result")
    check = body["check"]
    _require(isinstance(check, dict) and set(check) == _CHECK_KEYS[kind], "check")
    from openadapt.wrap_sdk import VALID_CHECKED_HOW

    if kind == "wrap_receipt":
        _require(result["outcome"] in _WRAP_OUTCOMES, "outcome")
        _require(
            isinstance(result["word"], str) and bool(_WORDS.match(result["word"])),
            "receipt word",
        )
        _require(type(result["dispatched"]) is bool, "dispatched flag")
        _require(type(result["replayed"]) is bool, "replayed flag")
        _require(check["checked_how"] in VALID_CHECKED_HOW, "checked_how")
        _require(
            check["reopened"] is (check["checked_how"] in _REOPENED), "reopened flag"
        )
        _require(_count(check["pinned_fields"]), "pinned field count")
    else:
        _require(
            isinstance(result["outcome"], str)
            and bool(_RUN_OUTCOME.match(result["outcome"])),
            "outcome",
        )
        for name in ("steps_ok", "steps_total", "model_calls"):
            _require(_count(result[name]), name)
        if kind == "quickstart_run":
            _require(check["checked_how"] == "run_checks", "checked_how")
            _require(check["reopened"] is None, "reopened flag")
        else:
            _require(
                isinstance(result["word"], str) and bool(_WORDS.match(result["word"])),
                "receipt word",
            )
            level = check["checked_how"]
            _require(
                level in (*VALID_CHECKED_HOW, "counterparty_confirmed", "not_recorded"),
                "checked_how",
            )
            _require(
                check["reopened"]
                is (None if level == "not_recorded" else level in _REOPENED),
                "reopened flag",
            )
            gaps = check["not_covered"]
            _require(
                isinstance(gaps, list)
                and len(gaps) <= 16
                and all(isinstance(g, str) and _NOT_COVERED.match(g) for g in gaps)
                and gaps == sorted(set(gaps)),
                "not-covered list",
            )
        for name in (
            "effects_confirmed",
            "effects_required",
            "checks_confirmed",
            "checks_required",
        ):
            _require(_count(check[name]), name)

    unknowns = body["unknowns"]
    _require(
        isinstance(unknowns, list)
        and all(u in UNKNOWN_WORDS for u in unknowns)
        and unknowns == sorted(set(unknowns)),
        "unknowns",
    )
    _require(body["integrity"] in (SIGNED, UNSIGNED), "integrity")
    signer = body["signer"]
    if body["integrity"] == UNSIGNED:
        _require(signer is None, "signer")
    else:
        _require(
            isinstance(signer, dict)
            and set(signer) == {"key_id", "key_fingerprint", "public_key"}
            and isinstance(signer["public_key"], str)
            and bool(re.fullmatch(r"[0-9a-f]{64}", signer["public_key"])),
            "signer",
        )
        kid, fp = _key_names(bytes.fromhex(signer["public_key"]))
        _require(signer["key_id"] == kid and signer["key_fingerprint"] == fp, "signer")


def _local_names() -> list[str]:
    """This computer's user name, host name and home folder, to keep out of the file."""
    names: list[str] = []
    try:
        names.append(getpass.getuser())
    except (OSError, KeyError, ImportError):
        pass
    node = platform.node()
    names += [node, node.split(".")[0]]
    try:
        home = str(Path.home())
        names += [home, Path(home).name]
    except (RuntimeError, OSError):
        pass
    return sorted({n for n in names if n and len(n) >= 3})


def _strings(value: Any, key: str = "") -> list[tuple[str, str]]:
    if isinstance(value, Mapping):
        out: list[tuple[str, str]] = []
        for k, v in value.items():
            out += _strings(v, str(k))
        return out
    if isinstance(value, list):
        return [pair for item in value for pair in _strings(item, key)]
    return [(key, value)] if isinstance(value, str) else []


def _refuse_identifiers(body: Mapping[str, Any]) -> None:
    """Raise when a text value looks like a path, address, secret or this computer's names."""
    local = [
        re.compile(rf"(?<![A-Za-z0-9]){re.escape(n)}(?![A-Za-z0-9])", re.I)
        for n in _local_names()
    ]
    for key, text in _strings(body):
        if key in _OPAQUE or text in _FIXED:
            continue
        for what, pattern in _LEAKS:
            if pattern.search(text):
                raise ReviewerExportError(f"the summary's {key} holds {what}")
        if not _TIMESTAMP.match(text) and _IPV6.search(text):
            raise ReviewerExportError(f"the summary's {key} holds an IP address")
        if any(p.search(text) for p in local):
            raise ReviewerExportError(
                f"the summary's {key} holds this computer's user, host or home folder name"
            )


# -- bytes and page -----------------------------------------------------------


def _canonical(value: Any) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode("utf-8")


def _file_bytes(envelope: Mapping[str, Any]) -> bytes:
    """The exact file: sorted keys, two-space indent, ASCII, one closing newline."""
    return (
        json.dumps(envelope, sort_keys=True, indent=2, ensure_ascii=True) + "\n"
    ).encode("ascii")


_PRE_OPEN = '<pre id="signed-summary">'
# Keep the original v1 renderer frozen so existing signed pages still
# verify byte for byte, including every byte outside the embedded JSON.
_LEGACY_CSS = (
    "body{font:15px/1.5 system-ui,sans-serif;max-width:44rem;margin:2rem auto;"
    "padding:0 1rem;color:#1d1d1f;background:#fff}"
    "table{border-collapse:collapse;width:100%}"
    "th,td{text-align:left;padding:.35rem .5rem;border-bottom:1px solid #ddd;"
    "vertical-align:top}th{width:40%;font-weight:600}"
    "pre{background:#f5f5f7;padding:.75rem;overflow:auto;font-size:12px}"
    ".unsigned{border:2px solid #b00020;padding:.5rem .75rem}"
    "footer{margin-top:2rem;color:#666;font-size:13px}"
)


def _legacy_html(body: Mapping[str, Any], data: bytes) -> str:
    esc = html.escape
    source, result, check = body["source"], body["result"], body["check"]
    rows: list[tuple[str, str]] = [
        ("Outcome", str(result["outcome"])),
        (
            "How it was checked",
            CHECK_WORDS.get(check["checked_how"], check["checked_how"]),
        ),
    ]
    if check["reopened"] is not None:
        rows.append(("Record reopened", "yes" if check["reopened"] else "no"))
    for name in (
        "word",
        "steps_ok",
        "steps_total",
        "effects_confirmed",
        "effects_required",
        "checks_confirmed",
        "checks_required",
        "model_calls",
        "pinned_fields",
    ):
        value = result.get(name, check.get(name))
        if value is not None:
            rows.append((name.replace("_", " ").capitalize(), str(value)))
    if body["task_category"]:
        rows.append(("Task category", body["task_category"]))
    if source["provenance"] == "synthetic-tutorial":
        rows.append(("App", "The bundled sample app, with synthetic data"))
    rows += [
        ("Source", f"{source['kind'].replace('_', ' ')} ({source['schema']})"),
        ("Source time", source["timestamp"]),
        ("Source SHA-256", source["sha256"]),
        ("Source signed by", source["key_id"] or "not signed"),
        ("Summary made", body["exported_at"]),
    ]
    signer = body["signer"]
    if signer:
        rows += [
            ("Summary signed by", signer["key_id"]),
            ("Signer key fingerprint (SHA-256)", signer["key_fingerprint"]),
        ]
    table = "".join(f"<tr><th>{esc(k)}</th><td>{esc(v)}</td></tr>" for k, v in rows)
    unknowns = "".join(f"<li>{esc(UNKNOWN_WORDS[u])}</li>" for u in body["unknowns"])
    unknowns += "".join(
        f"<li>Not covered by the check: {esc(gap.replace('_', ' '))}.</li>"
        for gap in check.get("not_covered", [])
    )
    banner = (
        ""
        if signer
        else '<p class="unsigned"><strong>Unsigned summary.</strong> No key signed '
        "this file, so it can't be checked against anyone's key.</p>"
    )
    return (
        '<!doctype html>\n<html lang="en"><head><meta charset="utf-8">'
        '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; '
        "style-src 'unsafe-inline'\">"
        '<meta name="referrer" content="no-referrer">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>Reviewer summary</title><style>{_LEGACY_CSS}</style></head><body>"
        f"<h1>Reviewer summary</h1>{banner}<table>{table}</table>"
        f"<h2>What this summary can't tell you</h2><ul>{unknowns}</ul>"
        "<h2>Signed summary</h2>"
        "<p>The exact bytes of reviewer-summary.json. The signature covers the "
        "<code>summary</code> section; a change to any byte fails the check.</p>"
        f"{_PRE_OPEN}{esc(data.decode('ascii'))}</pre>"
        f"<footer>{esc(FOOTER)}: <code>python -m openadapt.reviewer_export verify "
        "reviewer-summary.json --key KEY</code>, with the signer's public key "
        "obtained from them directly, not from this file.</footer>"
        "</body></html>\n"
    )


_PAGE_CSS = """
@page { size: letter; margin: 0.5in; }
* { box-sizing: border-box }
body { max-width: 48rem; margin: 2rem auto; padding: 0 1rem; color: #152f42;
       background: white; font: 15px/1.4 system-ui,sans-serif }
header { border-top: 4px solid #08756c; padding-top: 12px }
header b, h2 { color: #08675f; font-size: .85em; letter-spacing: .08em;
               text-transform: uppercase }
h1 { margin: 0 0 12px; font-size: 2em; letter-spacing: -.025em }
h2 { border-bottom: 1px solid #aec6ca; margin: 18px 0 7px; padding-bottom: 4px }
table { width: 100%; table-layout: fixed; border-collapse: collapse }
th, td { padding: 6px 10px; text-align: left; vertical-align: top; overflow-wrap: anywhere }
th { font-size: .84em; font-weight: 500; color: #415767; padding-bottom: 0 }
td { font-weight: 600; padding-top: 1px }
tr:first-child, tr:nth-child(2) { background: #e9f5f4 }
p, ul { margin: 6px 0 }
ul { padding-left: 1.2em }
code, pre { font: .92em/1.35 ui-monospace,monospace; overflow-wrap: anywhere }
pre { background: #f3f6f8; padding: 12px; overflow: auto }
.signature code, footer code { display: block }
.signature b { font-size: .86em; color: #415767; font-weight: 500 }
.unsigned { border: 2px solid #aa1531; padding: 8px }
footer { border-left: 3px solid #08756c; background: #f3f6f8; margin-top: 16px; padding: 10px }
footer code { margin: 4px 0 }
.limits, footer { font-size: .9em }
@media print {
  body { max-width: none; margin: 0; padding: 0; font: 10pt/1.25 Arial,sans-serif;
         print-color-adjust: exact; -webkit-print-color-adjust: exact }
  .payload { display: none }
  th, td { padding-left: 6pt; padding-right: 6pt }
  code { font: 8.5pt/1.3 monospace }
  .limits { font-size: 9pt }
  .gaps { font: 8pt/1.2 monospace; word-break: break-all }
  footer { break-inside: avoid }
}
"""


def _render_html(body: Mapping[str, Any], data: bytes) -> str:
    """Show only validated summary fields. Keep the full envelope on screen."""
    esc = html.escape
    source, result, check = body["source"], body["result"], body["check"]
    level = check["checked_how"]
    outcome = result["outcome"]
    reopened = {True: "Yes", False: "No", None: "Not recorded"}[check["reopened"]]
    rows = [
        (
            "Transaction category",
            body["task_category"] or "Not specified",
            "Execution outcome",
            outcome,
        ),
        (
            "Verification tier",
            level.replace("_", " ").capitalize(),
            "Record reopened",
            reopened,
        ),
        (
            "Source time (UTC)",
            source["timestamp"],
            "Summary issued (UTC)",
            body["exported_at"],
        ),
    ]
    if "steps_total" in result:
        rows.append(
            (
                "Steps completed",
                f"{result['steps_ok']} of {result['steps_total']}",
                "Model calls",
                str(result["model_calls"]),
            )
        )
        rows.append(
            (
                "Effects confirmed",
                f"{check['effects_confirmed']} of {check['effects_required']}",
                "Checks confirmed",
                f"{check['checks_confirmed']} of {check['checks_required']}",
            )
        )
    else:
        rows.append(
            (
                "Receipt word",
                result["word"],
                "Pinned fields",
                str(check["pinned_fields"]),
            )
        )
    table = "".join(
        f"<tr><th>{esc(a)}</th><th>{esc(b)}</th></tr>"
        f"<tr><td>{esc(x)}</td><td>{esc(y)}</td></tr>"
        for a, x, b, y in rows
    )
    unknowns = "".join(f"<li>{esc(UNKNOWN_WORDS[u])}</li>" for u in body["unknowns"])
    gaps = ", ".join(g.replace("_", " ") for g in check.get("not_covered", []))
    uncovered = (
        f'<p class="gaps">Not covered by the check: {esc(gaps)}.</p>' if gaps else ""
    )
    sample = (
        "<p><strong>The bundled sample app, with synthetic data</strong></p>"
        if source["provenance"] == "synthetic-tutorial"
        else ""
    )
    signer = body["signer"]
    signature = '<p class="unsigned"><strong>Unsigned summary.</strong> No key signed this file.</p>'
    if signer:
        encoded = json.loads(data)["signature"]
        signature = (
            f"<p><b>Summary signer key ID</b> <code>{esc(signer['key_id'])}</code></p>"
            f"<p><b>Signer fingerprint (SHA-256)</b><code>{esc(signer['key_fingerprint'])}</code></p>"
            f"<p><b>Ed25519 signature of the summary</b><code>{esc(str(encoded))}</code></p>"
        )
    digest = "Receipt" if source["kind"] == "wrap_receipt" else "Report"
    return (
        '<!doctype html>\n<html lang="en"><head><meta charset="utf-8">'
        '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; '
        "style-src 'unsafe-inline'\">"
        '<meta name="referrer" content="no-referrer">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>Case audit summary</title><style>{_PAGE_CSS}</style></head><body>"
        "<header><b>OpenAdapt &nbsp; / &nbsp; Reviewer copy</b><h1>Case audit summary</h1></header>"
        f"{sample}<table>{table}</table><p>{esc(CHECK_WORDS[level])}</p>"
        '<section class="signature"><h2>Source and signature</h2>'
        f"<p><b>{digest} SHA-256</b><code>{esc(source['sha256'])}</code></p>"
        f"<p><b>Source signer key ID</b><code>{esc(source['key_id'] or 'Not signed')}</code></p>"
        f'{signature}</section><section class="limits"><h2>Scope and limits</h2>'
        f"<ul>{unknowns}</ul>{uncovered}</section>"
        f"<footer><strong>{esc(FOOTER)}</strong>"
        "<code>python -m openadapt.reviewer_export verify reviewer-summary.json --key KEY</code>"
        "Use a public key obtained independently. The PDF is a print copy. "
        "Keep the signed JSON or HTML for verification.</footer>"
        '<section class="payload"><h2>Signed summary</h2>'
        "<p>These are the exact bytes of reviewer-summary.json.</p>"
        f"{_PRE_OPEN}{esc(data.decode('ascii'))}</pre></section>"
        "</body></html>\n"
    )


# -- verifying ----------------------------------------------------------------


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError(f"duplicate JSON key {key!r}")
        out[key] = value
    return out


def _json_from(data: bytes) -> tuple[bytes, bool]:
    """``(signed JSON bytes, came from the HTML page)``."""
    if not data.startswith(b"<!doctype html"):
        return data, False
    text = data.decode("utf-8")
    start = text.find(_PRE_OPEN)
    end = text.find("</pre>", start)
    if start < 0 or end < 0 or text.find(_PRE_OPEN, start + 1) >= 0:
        raise ValueError("the page holds no single signed summary")
    return html.unescape(text[start + len(_PRE_OPEN) : end]).encode("utf-8"), True


def check_reviewer_export(
    summary_bytes: bytes, trusted_public_keys: Any
) -> ReviewerExportCheck:
    """Check a reviewer copy (JSON or HTML bytes) against keys you trust. No network.

    ``trusted_public_keys`` is one Ed25519 public key or a list of them
    (key objects, raw bytes, hex, base64 or PEM, or key-registry entries
    with ``public_key`` and ``status``). Get them from the signer, not from
    the file: the key a file names is never trusted.
    """
    try:
        data = bytes(summary_bytes)
        raw, from_page = _json_from(data)
        envelope = json.loads(raw.decode("ascii"), object_pairs_hook=_no_duplicate_keys)
    except (ValueError, UnicodeDecodeError, TypeError) as exc:
        return ReviewerExportCheck(False, "malformed", f"not a reviewer summary: {exc}")
    if not isinstance(envelope, dict) or set(envelope) != {
        "summary",
        "sha256",
        "signature",
        "footer",
    }:
        return ReviewerExportCheck(False, "malformed", "not a reviewer summary")
    if envelope["footer"] != FOOTER:
        return ReviewerExportCheck(False, "malformed", "the footer was changed")
    body = envelope["summary"]
    try:
        _validate_summary(body)
    except ReviewerExportError as exc:
        return ReviewerExportCheck(False, "malformed", str(exc))
    # Every byte counts: the JSON must be exactly what this module writes, and
    # a page must be exactly the page drawn from it, so the table a person
    # reads can't say something the signed bytes don't.
    if _file_bytes(envelope) != raw or (
        from_page
        and _render_html(body, raw).encode("utf-8") != data
        and _legacy_html(body, raw).encode("utf-8") != data
    ):
        return ReviewerExportCheck(
            False, "not_canonical", "the file's bytes were changed after it was written"
        )
    canonical = _canonical(body)
    if hashlib.sha256(canonical).hexdigest() != envelope["sha256"]:
        return ReviewerExportCheck(
            False, "bad_digest", "the digest doesn't match the summary"
        )
    signature = envelope["signature"]
    if body["integrity"] == UNSIGNED or signature is None:
        return ReviewerExportCheck(
            False, "unsigned", "an unsigned summary; nothing to check it against"
        )
    if not isinstance(signature, str):
        return ReviewerExportCheck(False, "malformed", "the signature isn't text")
    try:
        sig_bytes = base64.b64decode(signature, validate=True)
    except ValueError:
        return ReviewerExportCheck(False, "malformed", "the signature isn't base64")
    return _check_signature(body, canonical, sig_bytes, trusted_public_keys)


def _check_signature(
    body: Mapping[str, Any], canonical: bytes, sig_bytes: bytes, trusted: Any
) -> ReviewerExportCheck:
    from cryptography.exceptions import InvalidSignature

    from openadapt.wrap_sdk import _trusted_entry

    if trusted is None:
        entries: list[Any] = []
    elif isinstance(trusted, (str, bytes, bytearray, Mapping)) or not hasattr(
        trusted, "__iter__"
    ):
        entries = [trusted]
    else:
        entries = list(trusted)
    keys = [t for e in entries if (t := _trusted_entry(_as_text(e))) is not None]
    revoked = {raw for _, raw, active in keys if not active}
    message = SIGNING_DOMAIN + canonical
    named = body["signer"]["key_fingerprint"]
    revoked_hit = named_but_failed = False
    for pub, raw, active in keys:
        kid, fingerprint = _key_names(raw)
        try:
            pub.verify(sig_bytes, message)
        except InvalidSignature:
            named_but_failed = named_but_failed or fingerprint == named
            continue
        if not active or raw in revoked:
            revoked_hit = True
            continue
        if fingerprint != named:
            return ReviewerExportCheck(
                False, "bad_signature", "the summary names a different signer"
            )
        return ReviewerExportCheck(True, "signed", "", key_id=kid, summary=body)
    if revoked_hit:
        return ReviewerExportCheck(False, "revoked_key", "the signing key was revoked")
    if named_but_failed:
        return ReviewerExportCheck(
            False, "bad_signature", "the signature doesn't match the trusted key"
        )
    return ReviewerExportCheck(
        False, "unknown_signer", f"key {body['signer']['key_id']} isn't one you trust"
    )


def _as_text(entry: Any) -> Any:
    """A key file's bytes (hex, base64 or PEM text) as text; raw 32-byte keys unchanged."""
    if isinstance(entry, (bytes, bytearray)) and len(entry) != 32:
        try:
            return bytes(entry).decode("ascii").strip()
        except UnicodeDecodeError:
            return entry
    return entry


def verify_reviewer_export(summary_bytes: bytes, trusted_public_keys: Any) -> bool:
    """True only when the copy is unchanged and signed by a key you trust.

    See :func:`check_reviewer_export` for the reason behind a False.
    """
    return check_reviewer_export(summary_bytes, trusted_public_keys).ok


# -- command line -------------------------------------------------------------


def _read_key(value: str) -> Any:
    path = Path(value)
    return path.read_text(encoding="ascii").strip() if path.is_file() else value


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m openadapt.reviewer_export",
        description="Check a reviewer summary offline against keys you trust.",
        allow_abbrev=False,
    )
    sub = parser.add_subparsers(dest="command", required=True)
    verify = sub.add_parser(
        "verify",
        help="check a reviewer-summary.json or .html",
        allow_abbrev=False,
    )
    verify.add_argument("file")
    verify.add_argument(
        "--key",
        action="append",
        required=True,
        help="a trusted Ed25519 public key: PEM file, hex or base64 (repeatable)",
    )
    args = parser.parse_args(argv)
    result = check_reviewer_export(
        Path(args.file).read_bytes(), [_read_key(k) for k in args.key]
    )
    if result.ok:
        print(f"Verified: signed by {result.key_id}, unchanged.")
        return 0
    print(f"Not verified ({result.reason}): {result.detail}", file=sys.stderr)
    return 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
