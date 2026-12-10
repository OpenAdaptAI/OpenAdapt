"""Offline Seals: sign a run, record or file on this machine with a local key.

A Seal says who stated what about one run. The Cloud Seal
(``openadapt.seal-signature/v1``, see :mod:`openadapt_types.seal`) is
issued by OpenAdapt Cloud, which needs a network connection. An offline Seal
(``openadapt.local-seal/v1``) is issued by a key that never leaves the
customer's machine, so a site with no outbound traffic still gets a signed
statement for every run. It is the default: ``openadapt-flow run`` and
``replay`` with ``--run-dir`` write ``seal.json`` next to ``report.json``,
and the on-prem service seals every run it executes. Set
``OPENADAPT_LOCAL_SEAL=off`` to turn it off.

What an offline Seal states:

* the SHA-256 of the exact bytes of the subject (``report.json`` for a run,
  or any record, export or file);
* the run id and the run's recorded outcome, copied from the report;
* when it was issued and which key issued it.

What it does not state: it grants no authority, it does not grade the run
(the outcome is copied, never upgraded), and a statement signed by the same
machine that ran the work is weaker evidence than an independent party's.
For a third-party time and signature, add batched timestamps later with
:mod:`openadapt_flow.seal_batch`. Those are optional.

Verification is fail closed and uses pinned keys only. The public key inside
a Seal is informational; trust comes from the key registry the verifier
pinned, in the same JSON shape as the Cloud Seal key registry
(``key_id``, ``public_key``, ``status``, ``revoked_at``). A revoked key's
Seals are refused whatever their ``issued_at`` says: the holder of a revoked
key can write any ``issued_at``, so only an independent time (a transparency
log anchor) can show a Seal predates the revocation.

By default, signing uses the local Ed25519 key of
:mod:`openadapt_flow.execute.keys` (PKCS#8 PEM, mode 0600, under
``$OPENADAPT_SEAL_HOME/keys``; default ``~/.openadapt/seal``). A production
site names a key it controls with ``OPENADAPT_SEAL_KEY``: a key file, the OS
keychain, or a PKCS#11 token (:mod:`openadapt_flow.seal_keys`). A configured
key that cannot be used stops sealing with ``key_unavailable``; it never falls
back to a generated key. Nothing here touches the network or calls a model.
"""

from __future__ import annotations

import base64
import contextlib
import dataclasses
import hashlib
import json
import os
import re
import stat
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Final,
    Literal,
    Mapping,
    Optional,
    Sequence,
)

from openadapt_types.seal import (
    SealPublicKey,
    canonical_json,
    parse_key_registry,
    seal_key_id,
)
from pydantic import BaseModel, ConfigDict, Field, StrictStr

from openadapt_flow.private_file import (  # noqa: F401  (re-exported)
    _REPARSE_POINT,
    _regular_entry,
    read_regular_file,
)

if TYPE_CHECKING:
    from openadapt_flow.runtime.durable.checkpoint import RunManifest
    from openadapt_flow.seal_anchor import AnchorVerification, LogKey
    from openadapt_flow.seal_keys import SealSigner

LOCAL_SEAL_SCHEMA: Final = "openadapt.local-seal/v1"
LOCAL_SEAL_ISSUER: Final = "local"
SEAL_FILE = "seal.json"
ENV_HOME = "OPENADAPT_SEAL_HOME"
ENV_MODE = "OPENADAPT_LOCAL_SEAL"
_DOMAIN = (LOCAL_SEAL_SCHEMA + "\0").encode("utf-8")
_SHA256_HEX = r"^[a-f0-9]{64}$"
_KEY_ID = r"^seal-ed25519-[a-f0-9]{16}$"
# [0-9], not \d: pydantic's \d also matches non-ASCII digits.
_ISO_SECONDS = r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$"
_B64 = r"^[A-Za-z0-9+/]+={0,2}$"
_OUTCOME = r"^[A-Z][A-Z_]{0,31}$"
_RUN_ID = re.compile(r"[^A-Za-z0-9._:-]")
# A short label (one or two lower-case letters and up to three digits, "r3");
# never free text such
# as a record number. The authorization lists which labels are allowed.
_SCOPE_ITEM = r"^[a-z]{1,2}[0-9]{1,3}$"
_OPTIONAL_FIELDS = ("authorization_sha256", "scope_item")

# "public-card": the card of a public Seal (openadapt_flow.public_seal).
SubjectKind = Literal["run-report", "record", "export", "file", "public-card"]

LocalSealRefusal = Literal[
    "unsigned",
    "malformed",
    "subject_mismatch",
    # The run directory is encrypted and no key on this computer opens it.
    "report_locked",
    "unknown_key",
    "revoked_key",
    "key_mismatch",
    "bad_signature",
    "ambiguous_key",
    # With an anchor required (openadapt_flow.seal_anchor):
    "anchor_missing",
    "anchor_malformed",
    "anchor_mismatch",
    "anchor_key_mismatch",
    "anchor_bad_signature",
    "anchor_unknown_log",
    "anchor_bad_timestamp",
    "anchor_bad_inclusion",
    "anchor_bad_checkpoint",
    "anchor_live_mismatch",
    "anchor_live_unavailable",
    # With an authorization required (openadapt_flow.run_authorization):
    "auth_missing",
    "auth_malformed",
    "auth_unsigned",
    "auth_bad_signature",
    "auth_unknown_signer",
    "auth_not_on_github",
    "auth_live_unavailable",
    "auth_not_referenced",
    "auth_reference_mismatch",
    "auth_scope_mismatch",
    "auth_bundle_mismatch",
]


class LocalSealError(RuntimeError):
    """A closed reason a Seal was not written."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code


class ManifestUnreadable(Exception):
    """A durable manifest is there but can't be read: whether the run was
    synthetic is unknown, so no machine key signs it."""

    code = "manifest_unreadable"


class LocalSealV1(BaseModel):
    """A statement about one subject, signed by a key on this machine."""

    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)

    schema_: Literal["openadapt.local-seal/v1"] = Field(
        default=LOCAL_SEAL_SCHEMA, alias="schema"
    )
    issuer: Literal["local"] = LOCAL_SEAL_ISSUER
    algorithm: Literal["ed25519"] = "ed25519"
    key_id: StrictStr = Field(pattern=_KEY_ID)
    public_key: StrictStr = Field(pattern=_B64)
    subject_kind: SubjectKind
    subject_sha256: StrictStr = Field(pattern=_SHA256_HEX)
    run_id: StrictStr = Field(min_length=1, max_length=128)
    outcome: Optional[StrictStr] = Field(default=None, pattern=_OUTCOME)
    issued_at: StrictStr = Field(pattern=_ISO_SECONDS)
    # Optional, signed: the run authorization this run was sealed under
    # (openadapt_flow.run_authorization) and the scope item it claims.
    authorization_sha256: Optional[StrictStr] = Field(default=None, pattern=_SHA256_HEX)
    scope_item: Optional[StrictStr] = Field(default=None, pattern=_SCOPE_ITEM)
    signature: StrictStr = Field(pattern=_B64)

    def wire(self) -> dict[str, Any]:
        out = self.model_dump(mode="json", by_alias=True)
        # Absent, not null: Seals without an authorization keep their bytes.
        for name in _OPTIONAL_FIELDS:
            if out.get(name) is None:
                out.pop(name, None)
        return out


@dataclass(frozen=True)
class LocalSealVerification:
    ok: bool
    key_id: Optional[str] = None
    reason: Optional[LocalSealRefusal] = None
    subject_file: Optional[str] = None
    anchor: Optional["AnchorVerification"] = None
    # Set with reason="revoked_key" once the signature itself has verified.
    revoked_at: Optional[str] = None
    # With an authorization: "before_run" only when both anchors are checked
    # and auth log time < the run's started_at <= the Seal's log time (a
    # started_at after the Seal was logged is not believed). "after_run" for
    # any other order with both anchors; "not_anchored" when either anchor is
    # missing or the run states no start time. Re-sealing never makes a later
    # authorization "before_run".
    authorization_timing: Optional[str] = None
    # Secondary: the authorization's log time against this Seal's log time,
    # "before_seal" / "after_seal" (None without both anchors).
    authorization_vs_seal: Optional[str] = None


def mode_enabled(env: Optional[Mapping[str, str]] = None) -> bool:
    """Offline Seals are on unless ``OPENADAPT_LOCAL_SEAL`` is ``off``/``0``."""
    env = os.environ if env is None else env
    return str(env.get(ENV_MODE, "on")).strip().lower() not in {
        "off",
        "0",
        "false",
        "no",
    }


def seal_home(env: Optional[Mapping[str, str]] = None) -> Path:
    env = os.environ if env is None else env
    value = env.get(ENV_HOME)
    return Path(value).expanduser() if value else Path.home() / ".openadapt" / "seal"


def signer_for(
    home: Optional[Path] = None,
    *,
    spec: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
) -> "SealSigner":
    """The Seal key to sign with: ``spec``, else ``OPENADAPT_SEAL_KEY``, else generated.

    Raises :class:`LocalSealError` (``key_unavailable`` and friends) when a
    configured key cannot be opened. Never substitutes another key.
    """
    from openadapt_flow.seal_keys import KeyUnavailable, configured_spec, resolve_signer

    try:
        chosen = spec if spec is not None else configured_spec(env)
        return resolve_signer(chosen, home=home or seal_home(env), env=env)
    except KeyUnavailable as exc:
        raise LocalSealError(exc.code, str(exc)) from exc


#: Where the demo key lives under the Seal home. It is a different key from
#: the Seal key, so a receiver that pins this computer's key never accepts a
#: receipt for a run on a synthetic app.
DEMO_KEY_DIR = "demo"


def demo_signer_for(home: Optional[Path] = None) -> "SealSigner":
    """The demo key that signs receipts for runs on synthetic apps.

    Generated on first use under ``<seal home>/demo``. It is never the Seal key
    and never a key from ``OPENADAPT_SEAL_KEY``: whoever pins it does so with
    the ``demo`` role, whose verdict says it checks only inside that demo.
    """
    from openadapt_flow.execute.keys import key_dir, load_or_create_private_key
    from openadapt_flow.seal_keys import SoftwareSigner

    base = home or seal_home()
    # The Seal key's own slot is checked too, before the demo role is bound.
    key = load_or_create_private_key(
        base / DEMO_KEY_DIR, demo=True, extra_key_dirs=(key_dir(base),)
    )
    return SoftwareSigner(key, "generated", "demo")


def _on_disk(path: Path) -> bool:
    """Whether ``os.lstat`` finds ``path``; a name it can't look at counts."""
    try:
        os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        pass
    return True


def refuse_two_reports(report_path: Path) -> None:
    """Raise :class:`ManifestUnreadable` when ``report.json`` and its sealed
    name ``report.json.enc`` are both on disk: two reports, so no one report
    to read, or to choose a signer by."""
    from openadapt_flow import sealed_set

    sealed = Path(f"{report_path}{sealed_set.SEALED_SUFFIX}")
    if _on_disk(report_path) and _on_disk(sealed):
        raise ManifestUnreadable(f"{report_path} and {sealed} are both present")


def parse_report(raw: bytes) -> dict[str, Any]:
    """``report.json``'s bytes as one JSON object; ``ValueError`` otherwise.

    Strict UTF-8 (a byte-order mark refuses), no repeated key, an object:
    every reader that signs, or picks a signer, parses a report this one way.
    Nested deeper than the parser goes is a ``ValueError`` too, and so is
    ``NaN``, ``Infinity`` or ``-Infinity``, which JSON doesn't have, and so
    is a ``synthetic_app`` that isn't ``true`` or ``false``: ``RunReport``
    refuses it too, so no reader guesses which key it means.
    """
    try:
        report = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_no_duplicate_keys,
            parse_constant=_reject_nonstandard_json_constant,
        )
    except RecursionError:
        raise ValueError("report.json is nested too deeply") from None
    if not isinstance(report, dict):
        raise ValueError("report.json is not an object")
    if not isinstance(report.get("synthetic_app", False), bool):
        raise ValueError("report.json's synthetic_app is not true or false")
    return report


def _reject_nonstandard_json_constant(name: str) -> Any:
    raise ValueError(f"report.json holds {name}, which is not JSON")


def is_synthetic_run_report(report_bytes: bytes) -> bool:
    """Whether a ``report.json``'s bytes say the run was on a synthetic app.

    The report carries it (``synthetic_app``), written with the report itself,
    so it holds in an encrypted run folder too. Unreadable bytes say no.
    """
    try:
        report = parse_report(report_bytes)
    except ValueError:
        return False
    return report.get("synthetic_app") is True


def _manifest_entry(path: Path) -> bool:
    """Whether a manifest path holds an entry; raises :class:`ManifestUnreadable`
    for one that isn't a readable regular file (or link to one), or that
    can't be looked at: only "no such file" means no manifest (a run path
    that is no directory, ``ENOTDIR``, is unreadable, never "no manifest")."""
    try:
        os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise ManifestUnreadable(str(path)) from exc
    try:
        regular = stat.S_ISREG(os.stat(path).st_mode)
    except OSError as exc:
        raise ManifestUnreadable(str(path)) from exc
    if not regular:
        raise ManifestUnreadable(str(path))
    return True


#: Written beside the report by Flow before #2832; read, never written.
LEGACY_SYNTHETIC_MARKER = ".synthetic_app"


def _legacy_marker_present(marker: Path) -> bool:
    """Whether the legacy marker is there (any entry, a dangling link
    included). Only "no such file" means it is absent; a marker that can't
    be looked at (``EIO``, ``EACCES``, or ``ENOTDIR`` under a run path that
    is no directory) raises :class:`ManifestUnreadable`, so unknown
    provenance never falls through to the machine key."""
    try:
        os.lstat(marker)
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise ManifestUnreadable(str(marker)) from exc
    return True


def anchor_present(path: Path) -> bool:
    """Whether a public-log anchor is at ``path``: anything on disk there (a
    FIFO, a link, a directory, a file this reader can't open), a file of its
    sealed set, or a name the set's authenticated index records though it is
    gone (a partial restore that dropped it). Only an anchor absent from all
    of them is none; a set that can't be opened counts as one."""
    from openadapt_flow import sealed_set

    try:
        return _on_disk(path) or recorded_in_index(path) or sealed_set.exists(path)
    except (ManifestUnreadable, OSError, sealed_set.SealedSetError):
        return True


def recorded_in_index(path: Path) -> bool:
    """Whether the authenticated index of the sealed set ``path`` lies in
    lists it, there or not: a partial restore can drop a file the index still
    names, and that file gone is not "no such file". False outside a sealed
    set. A set that can't be opened raises :class:`ManifestUnreadable`: it
    may record the file."""
    from openadapt_flow import at_rest, sealed_set
    from openadapt_flow.crypto import CryptoError

    try:
        root, rel, writer = sealed_set.resolve(path)
        if writer is not None:
            return writer.recorded(rel)
        if root is None:
            return False
        return sealed_set.open_set(root).recorded(rel)
    except (OSError, ValueError, CryptoError, at_rest.AtRestRefused) as exc:
        raise ManifestUnreadable(str(path)) from exc


def run_is_synthetic(
    run_dir: Path | str,
    report_bytes: Optional[bytes] = None,
    *,
    manifest: Optional["RunManifest"] = None,
    report: Optional[Mapping[str, Any]] = None,
) -> bool:
    """Whether a run folder was a run on a synthetic app. Read-only.

    Any one says so: the report's ``synthetic_app`` (``report_bytes`` when
    given), the legacy ``.synthetic_app`` marker (a link counts), or the
    durable manifest's ``synthetic_app``, which is written when the run starts
    and so holds for a paused run whose report was never saved. An absent
    manifest says no; the report and the marker still decide, unless the
    sealed set's authenticated index records one, which gone is unreadable. A manifest that
    is there but can't be read, decrypted or validated raises
    :class:`ManifestUnreadable`: it may be the only record that the run was
    synthetic, so it never stands for "not synthetic". ``manifest``: one the
    caller already read with the run's key, used instead of reading it here.
    ``report``: the report already parsed with :func:`parse_report`, so the
    caller's parse and this one can't disagree. Both manifest names are
    looked at: two at once, or one that isn't a regular file, is unreadable.
    """
    from openadapt_flow.crypto import CryptoError
    from openadapt_flow.runtime.durable.checkpoint import (
        ENC_SUFFIX,
        MANIFEST_FILENAME,
        CheckpointStore,
    )

    run = Path(run_dir)
    store = CheckpointStore(run)
    path = store.checkpoints_dir / MANIFEST_FILENAME
    present = [p for p in (path, Path(f"{path}{ENC_SUFFIX}")) if _manifest_entry(p)]
    if len(present) > 1:
        # The reader prefers one; the other may be the record that says so.
        # A manifest the caller read is one of them, so this holds for it too,
        # and it comes first: a run that reads as synthetic still has one.
        raise ManifestUnreadable(str(path))
    if report is not None and report.get("synthetic_app") is True:
        return True
    if report_bytes is not None and is_synthetic_run_report(report_bytes):
        return True
    if _legacy_marker_present(run / LEGACY_SYNTHETIC_MARKER):
        return True
    if manifest is not None:
        return bool(getattr(manifest, "synthetic_app", False))
    if not present:
        if any(recorded_in_index(p) for p in (path, Path(f"{path}{ENC_SUFFIX}"))):
            # The authenticated index says the run had a manifest (a partial
            # restore, say): gone is not "no manifest".
            raise ManifestUnreadable(str(path))
        return False  # no manifest here: the report and the marker decided
    try:
        manifest = store.read_manifest()
    except (OSError, ValueError, RuntimeError, CryptoError) as exc:
        raise ManifestUnreadable(str(path)) from exc
    if manifest is None:  # JSON null, or gone since it was looked at
        raise ManifestUnreadable(str(path))
    return manifest.synthetic_app


def public_key_entry(
    home: Optional[Path] = None, *, signer: Optional["SealSigner"] = None
) -> dict[str, str]:
    """The Seal key as one key-registry entry, for a verifier to pin."""
    from openadapt_flow.seal_keys import KeyUnavailable

    try:
        return (signer or signer_for(home)).registry_entry()
    except KeyUnavailable as exc:
        raise LocalSealError(exc.code, str(exc)) from exc


def signing_payload(seal: Mapping[str, Any]) -> bytes:
    unsigned = {k: v for k, v in seal.items() if k != "signature"}
    return _DOMAIN + canonical_json(unsigned).encode("utf-8")


def seal_sha256(seal: Mapping[str, Any]) -> str:
    """Digest of a whole Seal (signature included); the batch leaf value."""
    return hashlib.sha256(canonical_json(dict(seal)).encode("utf-8")).hexdigest()


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError(f"duplicate JSON key {key!r}")
        out[key] = value
    return out


def loads_strict(text: str | bytes) -> Any:
    """``json.loads`` that refuses an object with a repeated key.

    ``{"outcome": "FAILED", "outcome": "VERIFIED"}`` means different things
    to different parsers, so a Seal or registry written that way is malformed.
    """
    return json.loads(text, object_pairs_hook=_no_duplicate_keys)


def _utc_seconds(now: Optional[datetime]) -> str:
    when = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    return when.strftime("%Y-%m-%dT%H:%M:%SZ")


def sign_subject(
    subject_kind: SubjectKind,
    subject_sha256: str,
    run_id: str,
    *,
    outcome: Optional[str] = None,
    home: Optional[Path] = None,
    now: Optional[datetime] = None,
    signer: Optional["SealSigner"] = None,
    authorization_sha256: Optional[str] = None,
    scope_item: Optional[str] = None,
) -> LocalSealV1:
    """Sign a statement about one subject digest with the configured Seal key."""
    from openadapt_flow.seal_keys import KeyUnavailable

    signer = signer or signer_for(home)
    try:
        raw = signer.public_raw()
    except KeyUnavailable as exc:
        raise LocalSealError(exc.code, str(exc)) from exc
    unsigned = {
        "schema": LOCAL_SEAL_SCHEMA,
        "issuer": LOCAL_SEAL_ISSUER,
        "algorithm": "ed25519",
        "key_id": seal_key_id(raw),
        "public_key": base64.b64encode(raw).decode("ascii"),
        "subject_kind": subject_kind,
        "subject_sha256": subject_sha256,
        "run_id": run_id,
        "outcome": outcome,
        "issued_at": _utc_seconds(now),
    }
    if authorization_sha256 is not None:
        unsigned["authorization_sha256"] = authorization_sha256
        unsigned["scope_item"] = scope_item
    # Validate before signing so a malformed statement is never signed.
    LocalSealV1.model_validate({**unsigned, "signature": "AA=="})
    try:
        signed = signer.sign(signing_payload(unsigned))
    except KeyUnavailable as exc:
        raise LocalSealError(exc.code, str(exc)) from exc
    signature = base64.b64encode(signed).decode("ascii")
    return LocalSealV1.model_validate({**unsigned, "signature": signature})


def sign_file(
    path: Path,
    *,
    subject_kind: SubjectKind = "file",
    run_id: Optional[str] = None,
    home: Optional[Path] = None,
    now: Optional[datetime] = None,
    signer: Optional["SealSigner"] = None,
) -> LocalSealV1:
    """Seal the exact bytes of ``path`` (a record, an export, an audit report)."""
    digest = hashlib.sha256(Path(path).read_bytes()).hexdigest()
    return sign_subject(
        subject_kind,
        digest,
        _safe_run_id(run_id or Path(path).name),
        home=home,
        now=now,
        signer=signer,
    )


def _safe_run_id(value: str) -> str:
    cleaned = _RUN_ID.sub("_", value)[:128]
    return cleaned or "run"


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def enqueue_for_batch(seal: LocalSealV1, home: Optional[Path] = None) -> Path:
    """Queue a Seal for the next optional timestamp batch. Local disk only."""
    pending = (home or seal_home()) / "batch" / "pending"
    pending.mkdir(parents=True, exist_ok=True)
    wire = seal.wire()
    path = pending / f"{seal_sha256(wire)}.json"
    if not path.exists():
        _atomic_write_json(path, wire)
    return path


def _refuse_unredacted(report: Mapping[str, Any]) -> None:
    from openadapt_flow import report_redaction

    try:
        policy = report_redaction.load_policy()
    except report_redaction.RedactionPolicyError as exc:
        raise LocalSealError("redaction_policy_unreadable", str(exc)) from exc
    try:
        found = report_redaction.find_unredacted(report, policy)
    except RecursionError:  # nested deeper than the walk goes: not a report
        raise LocalSealError(
            "report_unreadable", "report.json is nested too deeply"
        ) from None
    if found:
        from openadapt_flow.cli_hints import command

        raise LocalSealError(
            "unredacted",
            f"report.json still holds {len(found)} session token or credential "
            f"value(s): {report_redaction.describe(found)}. Run "
            f"`{command('redact-report RUN_DIR')}` and seal again, or pass "
            "--allow-unredacted to seal the report as it is",
        )


def seal_run(
    run_dir: Path,
    *,
    home: Optional[Path] = None,
    now: Optional[datetime] = None,
    enqueue: bool = True,
    signer: Optional["SealSigner"] = None,
    authorization: Optional[tuple[str, str]] = None,
    replace_unanchored: bool = False,
    allow_unredacted: bool = False,
    expected_report_sha256: Optional[str] = None,
    signer_factory: Optional[Callable[[], "SealSigner"]] = None,
    written_here: bool = False,
) -> LocalSealV1:
    """Write ``run_dir/seal.json`` over the exact bytes of ``report.json``.

    Idempotent for an unchanged report. Refuses to overwrite a Seal that
    covers different bytes: a report that changed after it was sealed is a
    question for a person, not something to re-sign silently.

    ``authorization`` is ``(authorization_sha256, scope_item)``; check it
    with :mod:`openadapt_flow.run_authorization` first. With
    ``replace_unanchored``, a Seal over the same bytes that names no (or
    another) authorization is re-signed, but only while it has no
    transparency-log anchor: an anchored Seal is public and never replaced.
    Refuses (``unredacted``) a report that still holds a session token or
    credential (:mod:`openadapt_flow.report_redaction`), unless
    ``allow_unredacted``: a Seal makes a report shareable.

    Refuses (``synthetic_run``) a report that says it was a run on a synthetic
    app: only the demo key signs those. ``expected_report_sha256``: the bytes
    read here must be exactly those (``report_changed`` otherwise), so a report
    another process replaced after the caller checked it is never sealed.
    ``written_here``: those bytes must also be ones this invocation wrote in
    the very directory the lock holds (:mod:`~.report_writes`, by device and
    inode), checked under the hold (``report_changed`` otherwise), so a
    folder swapped in with byte-identical report bytes is never sealed.
    ``signer_factory`` opens the key only once the run is known to be
    sealable by it (``signer`` given wins), so a refused run never opens or
    makes one. A durable manifest that can't be read refuses
    (``manifest_unreadable``); a run with no report, ``report_missing``.
    """
    from openadapt_flow.receipt_record import receipt_lock
    from openadapt_flow.sealed_maintenance import MaintenanceError

    run_dir = Path(run_dir)
    # Read and classified once before the lock, so a refused run never waits
    # for it, and again under it: what is sealed is what is there then.
    before = _sealable_report(run_dir, expected_report_sha256)
    with contextlib.ExitStack() as stack:
        try:
            # The receipt writer's own lock: no receipt is written between
            # the check of it below and the Seal's publication, and a receipt
            # writer checks a Seal published here against its own signer.
            pinned = stack.enter_context(receipt_lock(run_dir))
        except MaintenanceError as exc:
            raise LocalSealError("run_busy", str(exc)) from exc
        except OSError as exc:  # the run's lock can't be taken (EACCES)
            raise LocalSealError("run_lock_unreadable", str(exc)) from exc
        raw, report, digest = _sealable_report(pinned, expected_report_sha256)
        if raw != before[0]:
            raise LocalSealError(
                "report_changed", "report.json changed while waiting for the run"
            )
        from openadapt_flow import report_writes

        if written_here and not report_writes.written_here(pinned, raw):
            raise LocalSealError(
                "report_changed", "report.json is not in the folder this run wrote"
            )
        return _seal_locked(
            pinned,
            raw,
            report,
            digest,
            home=home,
            now=now,
            enqueue=enqueue,
            signer=signer,
            authorization=authorization,
            replace_unanchored=replace_unanchored,
            allow_unredacted=allow_unredacted,
            signer_factory=signer_factory,
        )


def _refuse_unsettled(run_dir: Path, report: Mapping[str, Any]) -> None:
    """The receipt writer's settlement check, for a Seal: no run that can
    still continue, and no rejected run's pre-rejection report."""
    from openadapt_flow.receipt_record import (
        ReceiptRecordError,
        refuse_unpublished_rejection,
        settled_pause,
    )

    try:
        refuse_unpublished_rejection(settled_pause(run_dir), report)
    except ReceiptRecordError as exc:
        detail = str(exc).removeprefix(f"{exc.code}: ")
        raise LocalSealError(exc.code, detail) from exc


def _sealable_report(
    run_dir: Path, expected_report_sha256: Optional[str]
) -> tuple[bytes, dict[str, Any], str]:
    """The run's report bytes, their parse and digest, once they are known to
    be sealable by a machine key: one report, readable, the expected bytes
    where given, and a run not on a synthetic app."""
    from openadapt_flow.receipt_record import report_bytes_or_refuse

    report_path = run_dir / "report.json"
    try:
        refuse_two_reports(report_path)
    except ManifestUnreadable as exc:
        raise LocalSealError(exc.code, str(exc)) from exc
    try:
        # The receipt covers the plaintext report bytes, in an encrypted run
        # directory too (docs/phi_at_rest.md, "Receipts"), read only through
        # a writer whose header is still the one on disk; another store's
        # ciphertext is never the report, so never signed as one.
        raw = report_bytes_or_refuse(run_dir)
    except ManifestUnreadable as exc:
        raise LocalSealError("report_unreadable", str(report_path)) from exc
    if raw is None:
        raise LocalSealError("report_missing", str(report_path))
    try:
        report = parse_report(raw)
    except ValueError as exc:
        raise LocalSealError("report_unreadable", str(report_path)) from exc
    _refuse_unsettled(run_dir, report)
    digest = hashlib.sha256(raw).hexdigest()
    if expected_report_sha256 is not None and digest != expected_report_sha256:
        raise LocalSealError(
            "report_changed", "report.json is not the report this run wrote"
        )
    try:
        synthetic = run_is_synthetic(run_dir, raw, report=report)
    except ManifestUnreadable as exc:
        raise LocalSealError(exc.code, str(exc)) from exc
    if synthetic:
        raise LocalSealError("synthetic_run", "a run on a synthetic app")
    return raw, report, digest


def _seal_locked(
    run_dir: Path,
    raw: bytes,
    report: Mapping[str, Any],
    digest: str,
    *,
    home: Optional[Path],
    now: Optional[datetime],
    enqueue: bool,
    signer: Optional["SealSigner"],
    authorization: Optional[tuple[str, str]],
    replace_unanchored: bool,
    allow_unredacted: bool,
    signer_factory: Optional[Callable[[], "SealSigner"]],
) -> LocalSealV1:
    """:func:`seal_run` from the receipt check on, under the run's receipt
    lock."""
    # Before the idempotent return too: a Seal already here never vouches for
    # a run whose receipt another key signed, or that covers other bytes.
    try:
        signer = _check_receipt_provenance(run_dir, raw, signer, signer_factory, home)
    except ManifestUnreadable as exc:
        raise LocalSealError("receipt_unreadable", str(exc)) from exc
    if not allow_unredacted:
        _refuse_unredacted(report)
    seal_path = run_dir / SEAL_FILE
    try:
        # A Seal the sealed index records that is gone (a partial restore)
        # may be another key's: it is never taken for none.
        indexed_gone = not _on_disk(seal_path) and recorded_in_index(seal_path)
    except ManifestUnreadable as exc:
        raise LocalSealError("existing_seal_unreadable", str(seal_path)) from exc
    if indexed_gone:
        raise LocalSealError("existing_seal_unreadable", f"{seal_path} is gone")
    if _on_disk(seal_path):
        try:
            stored = read_regular_file(seal_path)
            existing = LocalSealV1.model_validate(loads_strict(stored.decode("utf-8")))
        except Exception as exc:
            raise LocalSealError("existing_seal_unreadable", str(seal_path)) from exc
        wanted = authorization or (None, None)
        same_ref = (existing.authorization_sha256, existing.scope_item) == wanted
        if existing.subject_sha256 != digest:
            raise LocalSealError(
                "already_sealed", "seal.json covers different report bytes"
            )
        if same_ref:
            # A retry still opens the key it would sign with (the receipt's,
            # where there is one), so it returns only a Seal that key signed
            # and that verifies: never another key's, nor a damaged one.
            if signer is None:
                signer = signer_factory() if signer_factory else signer_for(home)
            _check_stored_seal(existing, digest, signer)
            _index_stored_seal(seal_path, stored)
            return existing
        if not replace_unanchored:
            raise LocalSealError(
                "already_sealed", "seal.json names another authorization"
            )
        from openadapt_flow.receipt_record import RECEIPT_FILE
        from openadapt_flow.seal_anchor import anchor_path

        # On disk, in the set, or recorded by its index though dropped by a
        # partial restore: either anchor makes the run public.
        if any(
            anchor_present(anchor_path(run_dir / name))
            for name in (SEAL_FILE, RECEIPT_FILE)
        ):
            raise LocalSealError(
                "already_anchored", "an anchored Seal is public and is never replaced"
            )
    from openadapt_flow.seal_anchor import anchor_path

    # With or without a seal.json: a partial restore that brought back the
    # report and its Seal's public anchor, never the Seal, is public too.
    if anchor_present(anchor_path(seal_path)):
        raise LocalSealError(
            "already_anchored", "an anchored Seal is public and is never replaced"
        )
    if signer is None:
        # Only now, with the run known to be this key's to seal.
        signer = signer_factory() if signer_factory else signer_for(home)
    outcome = report.get("execution_outcome")
    if not (isinstance(outcome, str) and re.match(_OUTCOME, outcome)):
        outcome = None
    run_id = report.get("run_id")
    seal = sign_subject(
        "run-report",
        digest,
        _safe_run_id(run_id if isinstance(run_id, str) and run_id else run_dir.name),
        outcome=outcome,
        home=home,
        now=now,
        signer=signer,
        authorization_sha256=authorization[0] if authorization else None,
        scope_item=authorization[1] if authorization else None,
    )
    _publish_seal(seal_path, seal.wire())
    if enqueue:
        enqueue_for_batch(seal, home)
    return seal


def _publish_seal(path: Path, payload: Mapping[str, Any]) -> None:
    """Write ``seal.json``; in an encrypted run through its sealed set, so the
    authenticated index records it (as it does ``receipt.json``) and a
    partial restore that drops it is never read as "not sealed"."""
    from openadapt_flow.receipt_record import publish_file

    # In plaintext owner-only until complete, through the handle the
    # receipt lock holds on the run.
    data = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    publish_file(path, data.encode("utf-8"))


def _index_stored_seal(path: Path, stored: bytes) -> None:
    """Record a verified ``seal.json`` (its bytes ``stored``) in an encrypted
    run's authenticated index when that index doesn't name it yet (a Seal
    written before Seals were indexed, or a crash between its write and the
    set's finalize), so a retry leaves it where a partial restore that drops
    it is never read as "not sealed". Held under the run's receipt lock."""
    from openadapt_flow import at_rest, sealed_set
    from openadapt_flow.crypto import CryptoError

    try:
        root, rel, writer = sealed_set.resolve(path)
        # An open writer indexes every file it holds when it finalizes; a
        # finished set's own index is read, never what its open adopted.
        if root is None or writer is not None:
            return
        if rel in sealed_set.open_set(root).indexed:
            return
        from openadapt_flow.receipt_record import publish_file

        publish_file(path, stored)  # once the run is checked to be the one held
    except (OSError, ValueError, CryptoError, at_rest.AtRestRefused) as exc:
        raise LocalSealError("existing_seal_unreadable", str(path)) from exc


def _check_stored_seal(seal: LocalSealV1, digest: str, signer: "SealSigner") -> None:
    """Refuse a stored Seal that ``signer``'s key (the one in scope) didn't
    sign over ``digest``, or whose signature doesn't verify under it."""
    from openadapt_flow.seal_keys import KeyUnavailable

    try:
        keys = parse_key_registry([signer.registry_entry()])
    except KeyUnavailable as exc:
        raise LocalSealError(exc.code, str(exc)) from exc
    if seal.subject_kind != "run-report":
        # A file Seal over the same bytes is not a run's Seal: the public
        # reader refuses it, so it is never kept as one.
        raise LocalSealError("existing_seal_unreadable", "seal.json is not a run Seal")
    if seal.key_id != signer.key_id:
        raise LocalSealError("already_sealed", "seal.json was signed by another key")
    if not verify_local_seal(seal, digest, keys).ok:
        raise LocalSealError(
            "existing_seal_unreadable", "seal.json's signature doesn't verify"
        )


def _check_receipt_provenance(
    run_dir: Path,
    report_bytes: bytes,
    signer: Optional["SealSigner"],
    signer_factory: Optional[Callable[[], "SealSigner"]],
    home: Optional[Path],
) -> Optional["SealSigner"]:
    """Refuse a run whose ``receipt.json`` is not this key's alone; return the signer.

    No receipt: nothing to compare, and no key is opened. Every check that
    needs no key runs before ``signer_factory`` (or this machine's key) is
    opened, so a receipt those refuse never opens or makes one. A dangling
    ``receipt.json`` link, or a receipt that is unreadable, not an envelope or
    not a valid run receipt, refuses (``receipt_unreadable``); one signed by
    any other key, by more than one key, or whose signature doesn't verify
    under this key refuses (``receipt_signed_elsewhere``); one this key signed
    over other report bytes than ``report_bytes`` refuses
    (``receipt_report_mismatch``). Only "no such file" is no receipt: a
    ``receipt.json`` that can't be looked at, in a sealed set that can't be
    opened, or that the set's authenticated index records but that is gone,
    raises :class:`ManifestUnreadable`.
    """
    from openadapt_flow import at_rest, sealed_set
    from openadapt_flow.crypto import CryptoError

    path = Path(run_dir) / "receipt.json"
    unreadable = (OSError, ValueError, CryptoError, at_rest.AtRestRefused)
    try:
        # One reader, opened inside this boundary, answers every question
        # below: a set that can't be opened may hide a receipt.
        root, rel, writer = sealed_set.resolve(path)
        reader = writer or (sealed_set.open_set(root) if root is not None else None)
        if reader is None:
            present, recorded = os.path.exists(path), False
        else:
            present = reader.is_file(rel) or reader.is_dir(rel)
            recorded = reader.recorded(rel)
    except unreadable as exc:
        raise ManifestUnreadable(str(path)) from exc
    if not present:
        if recorded:
            # The authenticated index says the run had a receipt (a partial
            # restore, say): gone is not "no receipt".
            raise ManifestUnreadable(str(path))
        # Only "no such file" is no receipt; a name that can't be looked at
        # (``EIO``, ``EACCES``, ``ENOTDIR``) may hide one, so the run is
        # never sealed as if it had none.
        try:
            os.lstat(path)
        except FileNotFoundError:
            return signer
        except OSError as exc:
            raise ManifestUnreadable(str(path)) from exc
        # A link to nowhere is not "no receipt": something was put there.
        raise LocalSealError("receipt_unreadable", f"{path} is a dangling link")
    try:
        raw = read_regular_file(path) if reader is None else reader.read_bytes(rel)
        envelope = loads_strict(raw.decode("utf-8"))
    except (
        OSError,
        UnicodeDecodeError,
        ValueError,
        RecursionError,  # nested deeper than the parser goes
        sealed_set.SealedSetError,
    ) as exc:
        raise LocalSealError("receipt_unreadable", str(path)) from exc
    if not (
        isinstance(envelope, dict)
        and isinstance(envelope.get("payloadType"), str)
        and isinstance(envelope.get("payload"), str)
        and isinstance(envelope.get("signatures"), list)
    ):
        raise LocalSealError("receipt_unreadable", "receipt.json is not an envelope")
    _check_receipt_shape(envelope, report_bytes)
    if signer is None:
        signer = signer_factory() if signer_factory else signer_for(home)
    statement = receipt_statement_by(envelope, signer)
    from openadapt_types.receipt import report_subject_match

    if report_subject_match(statement, file_bytes=report_bytes) != "report.json":
        # This key's receipt, but over another report: a stale receipt never
        # stands in for the bytes sealed here.
        raise LocalSealError(
            "receipt_report_mismatch", "receipt.json covers other report bytes"
        )
    return signer


def _check_receipt_shape(envelope: Mapping[str, Any], report_bytes: bytes) -> None:
    """The receipt checks no key is needed for; refuse like the keyed ones would.

    Any refusal of :func:`openadapt_types.receipt.receipt_structure` (the same
    checks :func:`~openadapt_types.receipt.verify_receipt` makes around the
    signatures, :mod:`~openadapt_flow.receipt_shape` on a release without it)
    is ``receipt_unreadable``; a structurally valid receipt with more than one
    signature is not this key's alone (``receipt_signed_elsewhere``); a statement whose ``report.json`` subject
    is other bytes is ``receipt_report_mismatch``. The signature itself is
    verified later, under the key.
    """
    from openadapt_types.receipt import report_subject_match

    from openadapt_flow.receipt_shape import receipt_statement

    try:
        # Every entry is checked first, so a damaged co-signed receipt is
        # unreadable (the sweep reports it), not another key's.
        statement = receipt_statement(envelope)
    except ValueError as exc:
        # Fixed text: the refusal's detail can repeat the receipt's own fields.
        raise LocalSealError(
            "receipt_unreadable", "receipt.json is not a valid run receipt"
        ) from exc
    if len(envelope["signatures"]) > 1:
        raise LocalSealError(
            "receipt_signed_elsewhere", "receipt.json is not signed by this key alone"
        )
    if report_subject_match(statement.wire(), file_bytes=report_bytes) != "report.json":
        raise LocalSealError(
            "receipt_report_mismatch", "receipt.json covers other report bytes"
        )


#: ``verify_receipt`` refusals that mean another key signed (or co-signed)
#: the receipt. Any other refusal is a receipt this key can't read as one.
#: An envelope with no signature (``unsigned``) is a broken receipt, not
#: another key's, so it refuses ``receipt_unreadable`` and the sweep reports it.
_SIGNED_ELSEWHERE = frozenset(
    {
        "unknown_signer",
        "unknown_role",
        "revoked_key",
        "bad_signature",
        "mixed_demo",
    }
)


def receipt_statement_by(
    envelope: Mapping[str, Any], signer: "SealSigner"
) -> dict[str, Any]:
    """The envelope's run-receipt statement, verified as ``signer``'s alone.

    Verified as a record/run/v1 receipt under that one key (signature,
    statement type and shape), never trusted by keyid. Another key's or a
    second signature refuses ``receipt_signed_elsewhere`` (the demo key of a
    run on a synthetic app: a Seal would vouch for it); a receipt that doesn't
    verify as a run receipt for any other reason refuses ``receipt_unreadable``.
    """
    from openadapt_types.receipt import RoleKey, verify_receipt

    from openadapt_flow.seal_keys import KeyUnavailable

    signatures = envelope.get("signatures")
    if isinstance(signatures, list) and len(signatures) > 1:
        raise LocalSealError(
            "receipt_signed_elsewhere", "receipt.json is not signed by this key alone"
        )
    try:
        public = base64.b64encode(signer.public_raw()).decode("ascii")
    except KeyUnavailable as exc:
        raise LocalSealError(exc.code, str(exc)) from exc
    result = verify_receipt(envelope, [RoleKey(signer.key_id, public, "this_computer")])
    if result.ok and result.statement is not None:
        return result.statement
    if result.reason in _SIGNED_ELSEWHERE:
        raise LocalSealError(
            "receipt_signed_elsewhere", "receipt.json is not signed by this key alone"
        )
    raise LocalSealError(
        "receipt_unreadable", f"receipt.json is not a run receipt ({result.reason})"
    )


def seal_after_run(
    run_dir: Optional[Path],
    env: Optional[Mapping[str, str]] = None,
    *,
    expected_report_sha256: Optional[str] = None,
    written_here: bool = False,
) -> Optional[str]:
    """CLI hook: seal a finished run by default. Never raises, never changes the exit code.

    Returns a one-line status for stderr, or ``None`` when there is nothing to do.
    ``expected_report_sha256`` and ``written_here`` go to :func:`seal_run`.
    """
    if run_dir is None or not mode_enabled(env):
        return None
    from openadapt_flow import sealed_set

    try:
        # Inside the boundary: an unfinished encrypted set refuses here too.
        if not sealed_set.is_file(Path(run_dir) / "report.json"):
            return None
        home = seal_home(env)
        seal = seal_run(
            Path(run_dir),
            home=home,
            signer_factory=lambda: signer_for(home, env=env),
            expected_report_sha256=expected_report_sha256,
            written_here=written_here,
        )
    except LocalSealError as exc:
        if exc.code in ("synthetic_run", "receipt_signed_elsewhere"):
            return None  # the demo key's run, not this key's: nothing to say
        if exc.code == "unredacted":
            return f"offline seal not written: {exc}"
        return f"offline seal not written: {exc.code}"
    except Exception as exc:  # a Seal failure must never change the run's result
        return f"offline seal not written: {type(exc).__name__}"
    return f"offline seal: {Path(run_dir) / SEAL_FILE} ({seal.key_id})"


def load_registry(path: Path) -> list[SealPublicKey]:
    """Load pinned keys: a JSON list, or an object with a ``keys`` list.

    Refuses a registry that lists one key ID twice, so "active" in one entry
    can't outvote "revoked" in another.
    """
    data = loads_strict(Path(path).read_text(encoding="utf-8"))
    entries = data.get("keys") if isinstance(data, dict) else data
    if not isinstance(entries, list):
        raise ValueError('a key registry is a list of keys or {"keys": [...]}')
    keys = parse_key_registry(entries)
    ids = [k.key_id for k in keys]
    if len(set(ids)) != len(ids):
        raise ValueError("a key registry lists the same key_id more than once")
    return keys


def verify_local_seal(
    seal: Any, subject_sha256: str, registry: Sequence[SealPublicKey]
) -> LocalSealVerification:
    """Verify an offline Seal over ``subject_sha256`` against pinned keys."""
    if seal is None:
        return LocalSealVerification(False, reason="unsigned")
    try:
        parsed = (
            seal if isinstance(seal, LocalSealV1) else LocalSealV1.model_validate(seal)
        )
    except Exception:
        return LocalSealVerification(False, reason="malformed")
    if parsed.subject_sha256 != subject_sha256:
        return LocalSealVerification(False, reason="subject_mismatch")
    matches = [k for k in registry if k.key_id == parsed.key_id]
    if not matches:
        return LocalSealVerification(False, reason="unknown_key")
    if len(matches) > 1:
        return LocalSealVerification(False, reason="ambiguous_key")
    key = matches[0]
    if parsed.public_key != key.public_key:
        return LocalSealVerification(False, reason="key_mismatch")
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    try:
        Ed25519PublicKey.from_public_bytes(base64.b64decode(key.public_key)).verify(
            base64.b64decode(parsed.signature), signing_payload(parsed.wire())
        )
    except (InvalidSignature, ValueError):
        return LocalSealVerification(False, reason="bad_signature")
    if key.status == "revoked":
        # issued_at is the signer's own claim; a revoked key can backdate it.
        # Only a transparency-log time before revoked_at (check_anchor) helps.
        return LocalSealVerification(
            False, key_id=key.key_id, reason="revoked_key", revoked_at=key.revoked_at
        )
    return LocalSealVerification(True, key_id=key.key_id)


def _epoch(iso_seconds: str) -> int:
    when = datetime.strptime(iso_seconds, "%Y-%m-%dT%H:%M:%SZ")
    return int(when.replace(tzinfo=timezone.utc).timestamp())


def check_anchor(
    seal: Mapping[str, Any],
    seal_path: Path,
    result: LocalSealVerification,
    registry: Sequence[SealPublicKey],
    *,
    log_keys: Optional[Sequence["LogKey"]] = None,
    log_url: Optional[str] = None,
    fetch: Any = None,
) -> LocalSealVerification:
    """Require a transparency-log anchor next to a Seal that already verified.

    The anchor must be signed by the same pinned key that verified the Seal.
    A Seal from a revoked key passes only when the log recorded it before the
    key's ``revoked_at``: the log's time is independent of the key's holder.
    ``fetch`` reads the entry back from ``log_url``, the verifier's pinned
    log, never from a URL in the anchor file.
    """
    from openadapt_flow.seal_anchor import load_anchor, verify_anchor

    revoked = result.reason == "revoked_key" and result.revoked_at is not None
    if not (result.ok or revoked):
        return result
    key = next(k for k in registry if k.key_id == result.key_id)
    anchor = verify_anchor(
        LocalSealV1.model_validate(seal).wire(),
        load_anchor(seal_path),
        base64.b64decode(key.public_key),
        log_keys=log_keys,
        log_url=log_url,
        fetch=fetch,
    )
    refused = LocalSealVerification(
        False,
        key_id=result.key_id,
        reason=anchor.reason or "revoked_key",
        subject_file=result.subject_file,
        anchor=anchor,
        revoked_at=result.revoked_at,
    )
    if not anchor.ok:
        return refused
    if revoked and not (
        anchor.integrated_time is not None
        and anchor.integrated_time < _epoch(str(result.revoked_at))
    ):
        return refused
    return LocalSealVerification(
        True, key_id=result.key_id, subject_file=result.subject_file, anchor=anchor
    )


def _check_authorization(
    found: LocalSealVerification, seal: Mapping[str, Any], report_path: Path, auth: Any
) -> LocalSealVerification:
    from openadapt_flow.run_authorization import check_run

    try:
        # The bytes the receipt covers: the plaintext, decrypted in memory.
        report = loads_strict(_report_bytes(report_path))
    except (OSError, ValueError):
        return dataclasses.replace(found, ok=False, reason="malformed")
    problem = check_run(LocalSealV1.model_validate(seal).wire(), report, auth)
    if problem:
        return dataclasses.replace(found, ok=False, reason=problem)  # type: ignore[arg-type]
    timing, vs_seal = "not_anchored", None
    auth_time = getattr(auth.anchor, "integrated_time", None) if auth.anchor else None
    seal_time = found.anchor.integrated_time if found.anchor is not None else None
    if auth_time is not None and seal_time is not None:
        vs_seal = "before_seal" if auth_time <= seal_time else "after_seal"
        started = _started_epoch(report.get("started_at"))
        if started is not None:
            timing = "before_run" if auth_time < started <= seal_time else "after_run"
    return dataclasses.replace(
        found, authorization_timing=timing, authorization_vs_seal=vs_seal
    )


def _started_epoch(value: Any) -> Optional[int]:
    if not isinstance(value, str):
        return None
    try:
        when = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if when.tzinfo is None:
        return None
    return int(when.timestamp())


def _report_bytes(path: Path) -> bytes:
    """A run report's plaintext bytes, decrypted in memory when the run
    directory is encrypted (:func:`read_run_file`)."""
    from openadapt_flow import sealed_set

    try:
        return read_run_file(path)
    except sealed_set.SealedSetError as exc:
        raise OSError(str(exc)) from exc


def read_run_file(path: Path) -> bytes:
    """A file in a run read to sign, or check a signature over: through its
    sealed set when the run is encrypted, else from a regular file only and
    without blocking (:func:`read_regular_file`), so a FIFO or a link put in
    its place never stalls a signer holding the run's lock."""
    from openadapt_flow import sealed_set

    if sealed_set.is_sealed_path(path):
        return sealed_set.read_bytes(path)
    return read_regular_file(path)


def sealed_set_is_file(path: Path) -> bool:
    """Whether ``path`` exists, opening an encrypted run directory to tell
    (raises when no key here opens it)."""
    from openadapt_flow import sealed_set

    return sealed_set.is_file(path)


def _report_is_file(path: Path) -> bool:
    from openadapt_flow import sealed_set

    try:
        return sealed_set.is_file(path)
    except sealed_set.SealedSetError:
        return path.is_file()


def _anchor_readable(
    seal_path: Path, found: LocalSealVerification
) -> LocalSealVerification:
    """``found``, unless an anchor is at ``seal_path``'s anchor name that
    can't be read as a regular file (a FIFO, a link, a directory, one gone
    though its sealed index records it): never skipped because no anchor
    was required. It is read without following a link or blocking."""
    from openadapt_flow.seal_anchor import anchor_path, load_anchor

    if not anchor_present(anchor_path(seal_path)):
        return found
    anchor = load_anchor(seal_path)
    if anchor is not None and anchor.get("schema") != "unreadable":
        return found
    return dataclasses.replace(found, ok=False, reason="anchor_malformed")


def verify_run(
    run_dir: Path,
    registry: Sequence[SealPublicKey],
    *,
    strict: bool = False,
    require_anchor: bool = False,
    log_keys: Optional[Sequence["LogKey"]] = None,
    log_url: Optional[str] = None,
    fetch: Any = None,
    authorization: Any = None,
) -> LocalSealVerification:
    """Verify ``run_dir/seal.json`` against the run's report.

    The Seal must match ``report.json``, or ``report.pre-seal.json`` when a
    Cloud receipt was attached afterwards (``attach-seal`` keeps the report
    as it was before attaching). ``subject_file`` names the file that
    matched. With ``strict``, only ``report.json`` counts: a run whose
    ``report.json`` changed after sealing is refused even if a
    ``report.pre-seal.json`` matches.
    With ``require_anchor``, ``seal.anchor.json`` must also prove the Seal
    was logged in the transparency log, and ``strict`` is implied. With
    ``authorization`` (a verified
    :class:`openadapt_flow.run_authorization.AuthorizationVerification`), the
    Seal must name it, and the run must fit its scope and bundle digest.
    """
    run_dir = Path(run_dir)
    try:
        # A regular file only, read without following a link or blocking.
        seal = loads_strict(read_regular_file(run_dir / SEAL_FILE).decode("utf-8"))
    except FileNotFoundError:
        return LocalSealVerification(False, reason="unsigned")
    except (OSError, ValueError):
        return LocalSealVerification(False, reason="malformed")
    result = LocalSealVerification(False, reason="subject_mismatch")
    strict = strict or require_anchor
    for name in ("report.json",) if strict else ("report.json", "report.pre-seal.json"):
        path = run_dir / name
        try:
            present = sealed_set_is_file(path)
            raw = _report_bytes(path) if present else None
        except (OSError, ValueError):
            # Encrypted, and no key here opens it: say so, never "mismatch".
            return LocalSealVerification(False, reason="report_locked")
        if raw is None:
            continue
        digest = hashlib.sha256(raw).hexdigest()
        result = verify_local_seal(seal, digest, registry)
        if result.reason == "subject_mismatch":
            continue
        found = dataclasses.replace(result, subject_file=name)
        if not require_anchor and found.ok:
            found = _anchor_readable(run_dir / SEAL_FILE, found)
        if require_anchor:
            found = check_anchor(
                seal,
                run_dir / SEAL_FILE,
                found,
                registry,
                log_keys=log_keys,
                log_url=log_url,
                fetch=fetch,
            )
        if not found.ok or authorization is None:
            return found
        return _check_authorization(found, seal, path, authorization)
    return result
