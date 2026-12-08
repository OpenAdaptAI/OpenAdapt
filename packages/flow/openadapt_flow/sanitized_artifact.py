"""Create, inspect, review, and approve sanitized artifact derivatives.

Sanitization is an egress transformation, not a claim that the source never
contained PHI.  The source is immutable; every supported file is transformed
on a copy, scrubbed a second time to verify a stable result, and recorded in a
manifest.  Approval binds the complete derivative content and manifest hashes.

The built-in local reviewer binds only to loopback and serves no remote assets.
It is intentionally small: deployments can replace it with a richer desktop UI
while retaining the manifest and approval contracts in this module.

A sealed source (an encrypted recording or bundle), or any source in strict
mode, gets a sealed derivative: a sealed set of kind ``sanitized``
(:mod:`openadapt_flow.sealed_set`) whose files are decrypted in memory for the
rescan, the review page and the upload, and an approved archive encrypted
beside it. The scrubbing and approval checks are the same for both forms.
"""

from __future__ import annotations

import base64
import binascii
import copy
import csv
import hashlib
import hmac
import html
import importlib.metadata
import json
import math
import mimetypes
import os
import re
import secrets
import shutil
import tempfile
import tomllib
import webbrowser
import zipfile
from collections.abc import Callable, Iterator
from contextlib import nullcontext
from datetime import datetime, timezone
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path, PurePosixPath
from typing import Any, Optional
from urllib.parse import parse_qs

from openadapt_flow import artifacts, crypto, privacy, sealed_set
from openadapt_flow.sanitization_policy import (
    POLICY_REVISION,
    identity_sha256,
    transformation_identity,
)

MANIFEST_NAME = ".openadapt-sanitization.json"
APPROVAL_NAME = ".openadapt-approval.json"
SCHEMA_VERSION = 1
POLICY_VERSION = POLICY_REVISION
POLICY_KEY_ID_ENV = "OPENADAPT_SANITIZATION_POLICY_KEY_ID"
POLICY_KEY_ENV = "OPENADAPT_SANITIZATION_POLICY_KEY"

_IMAGE_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".webp"})
_TEXT_SUFFIXES = frozenset(
    {
        ".json",
        ".jsonl",
        ".txt",
        ".md",
        ".csv",
        ".yaml",
        ".yml",
        ".toml",
        ".html",
        ".htm",
        ".xml",
        ".log",
        ".py",
    }
)
_SYSTEM_FILES = frozenset({MANIFEST_NAME, APPROVAL_NAME})


class SanitizationError(RuntimeError):
    """The derivative cannot be proven complete or internally consistent."""


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


#: Associated data of a sealed derivative's encrypted approved archive.
_ARCHIVE_AAD = b"openadapt-flow/sanitized-archive"


def _read(path: Path) -> bytes:
    """An artifact file's bytes, decrypted in memory when it is sealed."""
    return artifacts.open_read(path)


def _read_text(path: Path) -> str:
    """An artifact file's text, with the newline translation of
    :meth:`pathlib.Path.read_text` for sealed files too."""
    if not artifacts.is_sealed(path):
        return path.read_text(encoding="utf-8")
    text = artifacts.read_text(path)
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _write(path: Path, data: bytes) -> None:
    """Write a derivative file: encrypted inside a sealed derivative."""
    if not artifacts.is_sealed(path):
        path.parent.mkdir(parents=True, exist_ok=True)
    sealed_set.write_bytes(path, data)


def _seals_derivative(source: Path) -> bool:
    """A sealed source, or strict mode, makes a sealed derivative."""
    from openadapt_flow import at_rest

    return artifacts.is_sealed(source) or at_rest.strict()


def _derivative_key(destination: Path) -> str:
    passphrase = sealed_set.passphrase_for("sanitized")
    if not passphrase:
        raise SanitizationError(
            sealed_set.missing_key_message(destination, "sanitized")
        )
    return passphrase


def _sha256_file(path: Path) -> str:
    if artifacts.is_sealed(path):
        return _sha256_bytes(_read(path))
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _canonical_hash(rows: list[tuple[str, str]]) -> str:
    payload = json.dumps(sorted(rows), separators=(",", ":"), ensure_ascii=True)
    return _sha256_bytes(payload.encode("utf-8"))


def _manifest_hash(manifest: dict[str, Any]) -> str:
    payload = json.dumps(manifest, sort_keys=True, separators=(",", ":"))
    return _sha256_bytes(payload.encode("utf-8"))


def _scrubber_version() -> str:
    try:
        return importlib.metadata.version("openadapt-privacy")
    except importlib.metadata.PackageNotFoundError:
        scrubber = privacy.get_scrubber()
        return f"injected:{type(scrubber).__module__}.{type(scrubber).__name__}"


def current_transformation_identity(
    source_sha256: str, kind: str, *, manual_overrides: bool = False
) -> dict[str, Any]:
    """The shared current identity used by creation, reuse and approval."""
    if (
        not isinstance(source_sha256, str)
        or kind not in {"recording", "bundle"}
        or not re.fullmatch(r"[a-f0-9]{64}", source_sha256)
    ):
        raise SanitizationError("Invalid transformation source or artifact kind")
    provider = privacy.get_scrubber()
    if provider is None:
        raise SanitizationError(
            "No PHI scrubber is available to verify transformation freshness"
        )
    try:
        return transformation_identity(
            source_sha256=source_sha256,
            kind=kind,
            policy_revision=POLICY_VERSION,
            provider=provider,
            scrubber_version=_scrubber_version(),
            manual_overrides=manual_overrides,
        )
    except Exception as exc:  # noqa: BLE001 - provider errors must not expose private state
        raise SanitizationError(
            "Cannot establish sanitizer identity; scrubbers must declare complete non-secret sanitization_config()"
        ) from exc


def _require_current_transformation(manifest: dict[str, Any]) -> None:
    identity = manifest.get("transformation")
    if not isinstance(identity, dict) or not isinstance(
        identity.get("manual_overrides"), bool
    ):
        raise SanitizationError(
            "Sanitizer identity is stale or missing; regenerate from the original source, then review and approve the new generation"
        )
    expected = current_transformation_identity(
        manifest.get("source_tree_sha256", ""),
        manifest.get("kind", ""),
        manual_overrides=identity["manual_overrides"],
    )
    if (
        identity != expected
        or manifest.get("transformation_sha256") != identity_sha256(expected)
        or manifest.get("policy_version") != POLICY_VERSION
        or manifest.get("scrubber_version") != expected["scrubber"]["version"]
    ):
        raise SanitizationError(
            "Sanitizer identity changed; regenerate from the original source, then review and approve the new generation"
        )


def _source_files(src: Path) -> list[Path]:
    from openadapt_flow.evidence_files import is_publication_input_path_excluded

    if not src.is_dir():
        raise SanitizationError(f"Artifact is not a directory: {src}")
    if sealed_set.is_sealed(src):
        # Logical names from the authenticated index; content decrypts later.
        base = Path(os.path.abspath(src))
        sealed_files = [src / p.relative_to(base) for p in artifacts.list_files(base)]
        for path in sealed_files:
            if is_publication_input_path_excluded(path.relative_to(src)):
                raise SanitizationError(
                    "Artifact contains local key material or unclassified containers: "
                    f"{path.relative_to(src)}"
                )
        if not sealed_files:
            raise SanitizationError(f"Artifact has no files: {src}")
        return sealed_files
    files: list[Path] = []
    for path in sorted(src.rglob("*")):
        # Before any check that names the path: a link's name is unvalidated
        # and may itself be an identifier.
        if path.is_symlink():
            raise SanitizationError(
                "Artifact contains a symlink, which is not reviewable"
            )
        if is_publication_input_path_excluded(path.relative_to(src)):
            raise SanitizationError(
                "Artifact contains local key material or unclassified containers: "
                f"{path.relative_to(src)}"
            )
        if path.is_file():
            files.append(path)
    if not files:
        raise SanitizationError(f"Artifact has no files: {src}")
    return files


def _source_inventory(source: Path) -> list[tuple[str, str]]:
    """Each source file's relative path and SHA-256, from one read."""
    source = Path(source)
    return [
        (str(path.relative_to(source)), _sha256_file(path))
        for path in _source_files(source)
    ]


def source_tree_sha256(source: Path) -> str:
    """Hash an exact source inventory without exposing its names in a manifest."""
    return _canonical_hash(_source_inventory(source))


def ensure_current_derivative(
    source: Path,
    destination: Path,
    *,
    kind: str,
    redactions_file: Optional[Path] = None,
) -> tuple[Path, dict[str, Any]]:
    """Reuse only the current transformation, preserving every older generation.

    This never approves or changes an existing derivative. Explicit private
    redaction overrides conservatively request a fresh generation every time.
    """
    source, destination = Path(source), Path(destination)
    identity = current_transformation_identity(
        source_tree_sha256(source),
        kind,
        manual_overrides=redactions_file is not None,
    )
    stamp = identity_sha256(identity)
    candidate = destination
    generation = 0
    while (
        candidate.exists()
        or candidate.is_symlink()
        or approved_archive_path(candidate).exists()
    ):
        if candidate.is_symlink():
            raise SanitizationError("Derivative destination is a symbolic link")
        if redactions_file is None:
            try:
                manifest = load_and_verify_derivative(candidate)
                if manifest["transformation"] == identity:
                    _verify_original_source(source, manifest)
                    return candidate, manifest
            except (SanitizationError, OSError, ValueError):
                pass
        generation += 1
        suffix = "" if generation == 1 else f"-{generation}"
        candidate = destination.with_name(
            f"{destination.name}.generation-{stamp}{suffix}"
        )
    manifest = sanitize_artifact(
        source, candidate, kind=kind, redactions_file=redactions_file
    )
    return candidate, manifest


def _verify_original_source(
    source: Path, manifest: dict[str, Any]
) -> list[tuple[str, str]]:
    """Return the source inventory the manifest's tree hash was checked
    against, so later checks use these hashes and never read the source
    again (a file swapped between two reads would pass both)."""
    source = Path(source)
    inventory = _source_inventory(source)
    if _canonical_hash(inventory) != manifest.get("source_tree_sha256"):
        raise SanitizationError(
            "Original source changed after sanitization; create a new derivative"
        )
    if _sha256_bytes(source.name.encode("utf-8")) != manifest.get("source_name_sha256"):
        raise SanitizationError("Original source name changed after sanitization")
    return inventory


def _execution_semantics(kind: str, changed: bool) -> str:
    """The execution semantics sanitization records for a derivative.

    A bundle is executable input, so any byte or path change invalidates its
    semantics; a changed recording needs its parameterization validated."""
    if changed:
        return (
            "not-preserved"
            if kind == "bundle"
            else "requires-parameterization-validation"
        )
    return "preserved"


def _require_recorded_semantics(
    inventory: list[tuple[str, str]], manifest: dict[str, Any]
) -> None:
    """Refuse unless the manifest's per-file ``changed``/``renamed`` flags and
    ``execution_semantics`` are what the verified original inventory and the
    verified derivative hashes say they are.

    The manifest's own claims are never trusted: a derivative whose member
    was edited and re-hashed, with ``execution_semantics`` left
    ``preserved``, would otherwise be approved as running exactly like the
    original. ``inventory`` is the one ``_verify_original_source`` returned,
    so no source file is read twice, and the manifest's derivative hashes
    must have been checked against the files."""
    originals = {
        _sha256_bytes(Path(rel).as_posix().encode("utf-8")): (Path(rel).as_posix(), sha)
        for rel, sha in inventory
    }
    entries = manifest["files"]
    if len({entry["path"] for entry in entries}) != len(entries):
        raise SanitizationError("Derivative inventory names a file more than once")
    if len(originals) != len(entries) or {
        entry["source_path_sha256"] for entry in entries
    } != set(originals):
        raise SanitizationError(
            "Derivative inventory does not account for the original source; "
            "execution semantics cannot be verified"
        )
    any_changed = False
    for entry in entries:
        original_rel, original_sha = originals[entry["source_path_sha256"]]
        renamed = entry["path"] != original_rel
        changed = renamed or original_sha != entry["derivative_sha256"]
        if (
            entry["source_sha256"] != original_sha
            or entry["renamed"] is not renamed
            or entry["changed"] is not changed
        ):
            raise SanitizationError(
                "Derivative file records do not match the original source; "
                "execution semantics cannot be verified"
            )
        any_changed = any_changed or changed
    if manifest["execution_semantics"] != _execution_semantics(
        manifest["kind"], any_changed
    ):
        raise SanitizationError(
            "Recorded execution semantics do not match the derivative's changes "
            "to the original source"
        )


def _safe_component(
    component: str, scrubber: Any, *, preserve_extension: bool = False
) -> tuple[str, bool]:
    stem, ext = os.path.splitext(component) if preserve_extension else (component, "")
    scrubbed = scrubber.scrub_text(stem)
    if scrubber.scrub_text(scrubbed) != scrubbed:
        raise SanitizationError(
            "A sanitized filename still changes on a second scrub pass"
        )
    if scrubbed == stem:
        return component, False
    safe = re.sub(r"[^A-Za-z0-9._ -]+", "_", scrubbed).strip(" ._")
    if not safe:
        safe = "redacted"
    suffix = hashlib.sha256(component.encode("utf-8")).hexdigest()[:8]
    return f"{safe}-{suffix}{ext}", True


def _sanitized_relpath(rel: Path, scrubber: Any) -> tuple[Path, bool]:
    parts: list[str] = []
    changed = False
    last = len(rel.parts) - 1
    for index, component in enumerate(rel.parts):
        safe, part_changed = _safe_component(
            component, scrubber, preserve_extension=index == last
        )
        parts.append(safe)
        changed = changed or part_changed
    return Path(*parts), changed


def _is_plain_relative_path(rel: Any) -> bool:
    """A non-empty POSIX relative path with no ``.``/``..`` part, backslash
    or NUL, that is not a root sanitization system file."""
    if not isinstance(rel, str) or not rel or "\\" in rel or "\x00" in rel:
        return False
    pure = PurePosixPath(rel)
    return (
        not pure.is_absolute()
        and pure.as_posix() == rel
        and all(part not in {"", ".", ".."} for part in rel.split("/"))
        and rel not in _SYSTEM_FILES
    )


def _require_outbound_path(
    rel: str, kind: str, scrubber: Any, generated: Optional[frozenset[str]]
) -> None:
    """Refuse a derivative path unless it is one sanitization could write.

    A path leaves the machine as an archive member name, so it must be a
    plain relative path, never a key-shaped or unclassified-container name,
    and a fixed point of filename scrubbing. A generated frame or template
    name skips filename scrubbing only when ``generated`` (the names the
    artifact's own events or steps account for) holds it; any other
    generated-looking name is refused. Errors never quote the path."""
    from openadapt_flow.evidence_files import is_publication_input_path_excluded

    if not _is_plain_relative_path(rel):
        raise SanitizationError("A derivative path is not a plain relative path")
    if is_publication_input_path_excluded(rel):
        raise SanitizationError(
            "A derivative path is key-shaped or an unclassified container name"
        )
    if _is_generated_artifact_path(kind, Path(rel), generated):
        return
    if generated is not None and _looks_generated(kind, rel):
        raise SanitizationError(
            "A derivative path looks generated but matches no verified event or step"
        )
    if _sanitized_relpath(Path(rel), scrubber) != (Path(rel), False):
        raise SanitizationError(
            "A derivative path still changes under filename sanitization"
        )


def _load_redactions(path: Optional[Path]) -> dict[str, list[dict[str, Any]]]:
    if path is None:
        return {"text": [], "images": []}
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SanitizationError(f"Cannot read manual redactions {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise SanitizationError("Manual redactions must be a JSON object")
    text = data.get("text", [])
    images = data.get("images", [])
    if not isinstance(text, list) or not isinstance(images, list):
        raise SanitizationError("Manual redaction 'text' and 'images' must be lists")
    return {"text": text, "images": images}


def _matching_redactions(
    redactions: list[dict[str, Any]], rel: str
) -> list[dict[str, Any]]:
    return [r for r in redactions if r.get("file", "*") in ("*", rel)]


def _apply_text_redactions(
    text: str, redactions: list[dict[str, Any]], rel: str
) -> tuple[str, list[dict[str, Any]]]:
    applied: list[dict[str, Any]] = []
    for item in _matching_redactions(redactions, rel):
        literal = item.get("find")
        replacement = str(item.get("replacement", "[REDACTED]"))
        if not isinstance(literal, str) or not literal:
            raise SanitizationError(
                f"Text redaction for {rel} needs a non-empty 'find'"
            )
        count = text.count(literal)
        text = text.replace(literal, replacement)
        applied.append(
            {
                "type": "text-literal",
                "literal_sha256": _sha256_bytes(literal.encode("utf-8")),
                "replacement_sha256": _sha256_bytes(replacement.encode("utf-8")),
                "matches": count,
            }
        )
    return text, applied


#: A compiler step id (``step_007``, compile.py) and its lifted program state
#: (``s::step_007``, ir.py), exactly as written. Never free text after a
#: prefix (``step:MRN-123``), another case (``STEP_007``) or a bare number.
_GENERATED_STEP_ID = re.compile(r"(?:s::)?step_[0-9]+")
#: A lowercase UUID, as ``str(uuid.uuid4())`` writes it.
_UUID_VALUE = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
#: A recording id: ``uuid.uuid4().hex`` (recorder.py, authoring.py), a UUID
#: or a SHA-256 digest. Never a digit run of another width.
_RECORDING_ID = re.compile(
    r"[0-9a-f]{32}|[0-9a-f]{64}|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
)
#: The observers Flow ships (qualify/environment.py, qualify/windows.py,
#: qualification_web_session.py; tests/test_sanitized_artifact.py checks
#: them against their owners) and the id
#: ``BackendQualificationEnvironmentObserver`` derives from a backend's class
#: path. Any other observer id is scrubbed.
_BUILTIN_ENVIRONMENT_OBSERVER_IDS = frozenset(
    {
        "openadapt.qualify.web-environment",
        "openadapt.qualify.windows-environment",
        "web-signed-in-session",
    }
)
_BACKEND_OBSERVER_ID = re.compile(
    r"backend:[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+"
)
#: The exact widths the writers emit: a perceptual hash of 64 bits
#: (image_hash.perceptual_hash), a salted structured-identity hash
#: (identity_template._DIGEST_HEX) and a 16-byte salt
#: (identity_template.new_salt_hex).
_WRITER_HEX_FIELDS = {
    "phash": re.compile(r"[0-9a-f]{16}"),
    "structured": re.compile(r"[0-9a-f]{16}"),
    "salt": re.compile(r"[0-9a-f]{32}"),
}
#: A salted identity token hash: exactly ``identity_template._DIGEST_HEX``
#: lowercase hex characters, so a longer decimal identifier is scrubbed.
_TOKEN_HASH = re.compile(r"[0-9a-f]{16}")
_RECORDING_STRUCTURAL_JSON_KEYS = frozenset(
    {
        "app_url",
        "automation_id",
        "created_at",
        "dom_fields_after",
        "dom_fields_before",
        "dx",
        "dy",
        "i",
        "id",
        "key",
        "kind",
        "name",
        "pages_after",
        "pages_before",
        "param",
        "params",
        "record_key",
        "role",
        "secret",
        "secret_params",
        "selector",
        "sor_after",
        "sor_before",
        "source",
        "structural",
        "structured_identity",
        "structured_ambiguous",
        "structured_row",
        "t",
        "task_description",
        "text",
        "title_after",
        "title_before",
        "url_after",
        "url_before",
        "viewport",
        "x",
        "y",
    }
)


def _json_key_is_structural(
    kind: str,
    key: str,
    parent: tuple[str | int, ...] = (),
    *,
    rel: str = "workflow.json",
) -> bool:
    if kind == "recording":
        return key in _RECORDING_STRUCTURAL_JSON_KEYS
    if kind == "bundle":
        # Only a field the object at ``parent`` declares: a key under
        # ``params`` or another data container, or in a file without a
        # declared layout, is application data even when it shares a schema
        # field's name.
        for branch, how in _declared_bundle_leaves(rel, parent):
            if how == "property" and parent[-1] == "signal_hashes":
                # The declared identity signal map: its slots are named by
                # identity_signals.signal_hash_key from a fixed grammar; the
                # captured text is only ever hashed.
                if _signal_hash_key_shape().fullmatch(key):
                    return True
            elif isinstance(branch.get("properties"), dict) and (
                key in branch["properties"]
            ):
                return True
        return False
    return False


@lru_cache(maxsize=1)
def _signal_hash_key_shape() -> re.Pattern[str]:
    from openadapt_flow.identity_signals import NORMALIZER_ORDER
    from openadapt_flow.qualification import IdentityEvidenceSource

    sources = "|".join(re.escape(item.value) for item in IdentityEvidenceSource)
    normalizer = "|".join(re.escape(item) for item in NORMALIZER_ORDER)
    return re.compile(
        rf"(?:{sources})\|(?:exact|normalized)\|(?:(?:{normalizer})"
        rf"(?:,(?:{normalizer}))*)?"
        r"(?:\|extract-sha256:[0-9a-f]{64}\|params-sha256:[0-9a-f]{64})?"
    )


@lru_cache(maxsize=1)
def _identifier_crop_missing_reasons() -> frozenset[str]:
    from openadapt_flow.compiler.compile import (
        IDCROP_REASON_MARKED_INVALID,
        IDCROP_REASON_NO_BAND_REGION,
        IDCROP_REASON_STRUCTURED,
        IDCROP_REASON_UNARMED,
    )

    return frozenset(
        {
            IDCROP_REASON_MARKED_INVALID,
            IDCROP_REASON_NO_BAND_REGION,
            IDCROP_REASON_STRUCTURED,
            IDCROP_REASON_UNARMED,
        }
    )


#: The bundle files whose JSON layout a Pydantic model declares, by
#: bundle-relative path. A sidecar ``manifest.json`` is a ``BundleManifest``.
_BUNDLE_SCHEMA_ROOTS = {"workflow.json": "Workflow", "manifest.json": "BundleManifest"}
#: Containers of application or person data. Nothing under one is exempt
#: from scrubbing, whatever its key is called or its schema says.
_DATA_CONTAINER_KEYS = frozenset(
    {
        "args",
        "arguments",
        "body",
        "body_template",
        "headers",
        "inputs",
        "metadata",
        "params",
        "payload",
        "query",
        "request_body",
        "values",
    }
)
#: Declared string maps whose values are generated digests; their keys are
#: checked separately (``_json_key_is_structural``).
_DIGEST_MAPS = frozenset({"signal_hashes", "file_hashes", "punctuation_body_keys"})


@lru_cache(maxsize=None)
def _bundle_json_schema(rel: str) -> Optional[dict[str, Any]]:
    from openadapt_flow.ir import BundleManifest, Workflow

    schemas = {
        "Workflow": Workflow.model_json_schema,
        "BundleManifest": BundleManifest.model_json_schema,
    }
    root = _BUNDLE_SCHEMA_ROOTS.get(rel)
    return None if root is None else schemas[root]()


def _schema_branches(
    node: Any, defs: dict[str, Any], seen: tuple[str, ...] = ()
) -> list[tuple[Optional[str], dict[str, Any]]]:
    """The concrete alternatives of a schema node, each with the ``$defs``
    name it was reached through (``$ref``, ``anyOf``, ``oneOf``, ``allOf``)."""
    if not isinstance(node, dict):
        return []
    ref = node.get("$ref")
    if isinstance(ref, str) and ref.startswith("#/$defs/"):
        name = ref[len("#/$defs/") :]
        if name in seen or name not in defs:
            return []
        return [
            (name if inner is None else inner, branch)
            for inner, branch in _schema_branches(defs[name], defs, (*seen, name))
        ]
    for combinator in ("anyOf", "oneOf", "allOf"):
        if isinstance(node.get(combinator), list):
            return [
                branch
                for child in node[combinator]
                for branch in _schema_branches(child, defs, seen)
            ]
    return [(None, node)]


def _typed_map_values(branch: dict[str, Any]) -> Optional[dict[str, Any]]:
    """A ``dict[str, Model]``'s value schema; None for an untyped mapping."""
    values = branch.get("additionalProperties")
    if isinstance(values, dict) and values and "properties" not in branch:
        return values
    return None


def _schema_child(
    branch: dict[str, Any], step: str | int
) -> Optional[tuple[dict[str, Any], str]]:
    """The schema of ``branch``'s child at ``step`` and how it was declared:
    ``"property"`` (a named field), ``"map"`` (a typed mapping's value) or
    ``"item"`` (a list element). None where the schema declares no child."""
    if isinstance(step, str):
        properties = branch.get("properties")
        if isinstance(properties, dict):
            child = properties.get(step)
            return None if child is None else (child, "property")
        values = _typed_map_values(branch)
        return None if values is None else (values, "map")
    prefix = branch.get("prefixItems")
    if isinstance(prefix, list) and 0 <= step < len(prefix):
        return prefix[step], "item"
    items = branch.get("items")
    if isinstance(items, dict) and items:
        return items, "item"
    return None


def _declared_child(
    branch: dict[str, Any], step: str | int
) -> Optional[tuple[dict[str, Any], str]]:
    """``_schema_child``, except that a declared field named for a data
    container (``_DATA_CONTAINER_KEYS``) has no declared children. A typed
    mapping's keys (a program state named ``inputs``) are names, not fields,
    and are never matched against that list."""
    child = _schema_child(branch, step)
    if child is not None and child[1] == "property" and step in _DATA_CONTAINER_KEYS:
        return None
    return child


def _declared_bundle_leaves(
    rel: str, path: tuple[str | int, ...]
) -> list[tuple[dict[str, Any], str]]:
    """Every schema alternative ``path`` (keys and indices from the document
    root) names in the declared layout of bundle file ``rel``, with how its
    last step was declared. Empty when ``rel`` has no declared layout, the
    path leaves the declared fields, or it passes through a data container.
    The empty path names the document root."""
    schema = _bundle_json_schema(rel)
    if schema is None:
        return []
    defs = schema.get("$defs", {})
    current: list[tuple[dict[str, Any], str]] = [(schema, "root")]
    for step in path:
        following: list[tuple[dict[str, Any], str]] = []
        for node, _ in current:
            for _, branch in _schema_branches(node, defs):
                child = _declared_child(branch, step)
                if child is not None:
                    following.append(child)
        if not following:
            return []
        current = following
    return [
        (branch, how)
        for node, how in current
        for _, branch in _schema_branches(node, defs)
    ]


def _iter_schema_instances(
    value: Any, rel: str, definition: str
) -> Iterator[dict[str, Any]]:
    """Every object in a bundle file that its declared layout types as
    ``definition``. Only declared fields are followed, never an untyped
    mapping (a request body, parameters, metadata), so an object shaped like
    a step inside application data is never mistaken for one."""
    schema = _bundle_json_schema(rel)
    if schema is None:
        return
    defs = schema.get("$defs", {})
    pending: list[tuple[Any, Any]] = [(value, schema)]
    while pending:
        node, node_schema = pending.pop()
        branches = _schema_branches(node_schema, defs)
        if isinstance(node, dict):
            if any(name == definition for name, _ in branches):
                yield node
            for key, child in node.items():
                for _, branch in branches:
                    declared = _declared_child(branch, key)
                    if declared is not None:
                        pending.append((child, declared[0]))
        elif isinstance(node, list):
            for index, child in enumerate(node):
                for _, branch in branches:
                    declared = _schema_child(branch, index)
                    if declared is not None:
                        pending.append((child, declared[0]))


#: The value forms behind the generated key suffixes of bundle metadata. A
#: ``*_sha256`` field holds exactly one SHA-256 digest; ``*_digest`` and
#: ``*_hash`` may carry the ``sha256:`` prefix. A declared field's own
#: ``pattern`` is enforced on top of these.
_SHA256_FIELD_VALUE = re.compile(r"[0-9a-f]{64}")
_DIGEST_VALUE = re.compile(r"(?:sha256:)?[0-9a-f]{64}")
#: A PEP 440 version (``4.2.0``, ``2.8.0.dev12+gabc1234``, ``v1.2.3rc1``).
_VERSION_VALUE = re.compile(
    r"v?[0-9]+(?:\.[0-9]+){1,3}"
    r"(?:(?:a|b|rc)[0-9]+)?(?:\.post[0-9]+)?(?:\.dev[0-9]+)?"
    r"(?:\+[a-z0-9]+(?:\.[a-z0-9]+)*)?"
)
#: An ISO-8601 date, or a date and time with an optional fraction and offset.
_TIMESTAMP_VALUE = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}"
    r"(?:[T ][0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?(?:Z|[+-][0-9]{2}:?[0-9]{2})?)?"
)


def _bundle_string_is_structural(
    path: tuple[str | int, ...], value: str, *, rel: str = "workflow.json"
) -> bool:
    """Return whether a bundle string is generated operational metadata.

    Unknown fields default to scrubbing. The allowlist covers values whose
    mutation would corrupt the executable schema without removing user data;
    user-derived fields such as names, intents, labels, parameter examples,
    postcondition text, effect values, and identity text are deliberately absent.

    ``path`` runs from the root of bundle file ``rel``. A value is only ever
    exempt at a field the file's model declares (``Workflow`` or
    ``BundleManifest``), never inside application data such as ``params`` or
    a request body, and only in the form that field declares: a key named
    ``scheduled_at`` there is not a timestamp field.
    """

    leaves = _declared_bundle_leaves(rel, path)
    strings = [branch for branch, _ in leaves if branch.get("type") == "string"]
    patterns = [branch["pattern"] for branch in strings if "pattern" in branch]
    if not strings or (
        patterns and not any(re.fullmatch(pattern, value) for pattern in patterns)
    ):
        return False
    declared = any(how == "property" for branch, how in leaves if branch in strings)
    mapped = any(how == "map" for branch, how in leaves if branch in strings)
    if mapped and len(path) >= 2 and path[-2] in _DIGEST_MAPS:
        return _digest_map_value_is_structural(path, value)
    if not declared:
        return False
    key = path[-1] if isinstance(path[-1], str) else ""
    # A key's suffix names the form its value must have; it never exempts a
    # value on its own, so free text in ``created_at`` is still scrubbed.
    if key.endswith("_sha256"):
        return bool(_SHA256_FIELD_VALUE.fullmatch(value))
    if key.endswith(("_digest", "_hash")):
        return bool(_DIGEST_VALUE.fullmatch(value))
    if key.endswith("_version"):
        return bool(_VERSION_VALUE.fullmatch(value))
    if key == "sha256" and re.fullmatch(r"[0-9a-f]{64}", value):
        return True
    if key.endswith("_at"):
        return bool(_TIMESTAMP_VALUE.fullmatch(value))
    if key in {"id", "step_id"}:
        return bool(_GENERATED_STEP_ID.fullmatch(value))
    if key == "recording_id":
        return bool(_RECORDING_ID.fullmatch(value))
    if key == "environment_observer_id":
        return value in _BUILTIN_ENVIRONMENT_OBSERVER_IDS or bool(
            _BACKEND_OBSERVER_ID.fullmatch(value)
        )
    if key.endswith("_id") and _UUID_VALUE.fullmatch(value):
        return True
    if key == "relation" and value in {"left_of", "right_of", "above", "below"}:
        return True
    if key == "punctuation_policy" and re.fullmatch(
        r"[a-z]+(?:-[a-z]+)*-v[0-9]+", value
    ):
        return True
    if (
        key == "identifier_crop_missing_reason"
        and value in _identifier_crop_missing_reasons()
    ):
        # The compiler's own degrade taxonomy, never app text.
        return True
    if key in {"c", "r"}:
        return bool(_TOKEN_HASH.fullmatch(value))
    if key in _WRITER_HEX_FIELDS:
        return bool(_WRITER_HEX_FIELDS[key].fullmatch(value))
    return False


def _digest_map_value_is_structural(path: tuple[str | int, ...], value: str) -> bool:
    """A value of a declared digest map (``_DIGEST_MAPS``) in its form."""
    owner, key = path[-2], path[-1]
    if owner in {"signal_hashes", "file_hashes"}:
        return bool(re.fullmatch(r"[0-9a-f]{64}", value))
    # The identity template's salted token hashes, keyed by token index: the
    # same generated shape as "c" and "r", never app text.
    return (
        isinstance(key, str)
        and bool(re.fullmatch(r"[0-9]+", key))
        and bool(_TOKEN_HASH.fullmatch(value))
    )


# -- declared fields of the generated files a wrap program carries -------------
#
# A wrap program uploads files Flow writes itself next to ``workflow.json``:
# its signed admission, the publish manifest, the confirmed read-back checks,
# the program map and the layout fingerprints. Their schemas are fixed, so the
# scrubber does not guess from token shapes which strings are syntax. Each
# file declares every field it carries:
#
# * a *content* field holds text from the app or the person (titles, field
#   names, parameter names, demonstrated literals, probe text, comments) and
#   is always scrubbed;
# * a *structural* field holds generated syntax (schema ids, step ids,
#   digests, signatures, timestamps, enumerations, origins). It is kept
#   byte-for-byte only while its value has the declared machine shape; any
#   other value is scrubbed like content, so free text placed in a structural
#   field is never let through;
# * a *derived* field holds text Flow renders from other fields of the same
#   file (a confirmed check's ``probe``). It is kept only while it equals that
#   rendering and every value it is rendered from is unchanged by the scrubber,
#   so it can never carry text its scrubbed sources do not;
# * a field the declaration does not name is scrubbed (fail closed).
#
# Comments in a declared YAML file are content unless they have one of the
# file's declared generated forms.
#
# A declared file is recognized by its bundle-relative path and, where it has
# one, its schema id; a file whose schema id differs is scrubbed under the
# general bundle rules. The paths and schema ids are spelled out here, not
# imported, so the sanitizer does not depend on the wrap or JIT packages;
# tests/test_sanitized_artifact.py checks them against their owners.

_CONTENT = "content"
_PRINCIPAL_REDACTED = "<PRINCIPAL>"
#: Kept in step with ``openadapt_flow.jit.principal_ids.DISCLOSABLE_PRINCIPAL``
#: (tests/test_sanitized_artifact.py checks it).
_PRINCIPAL_PATTERN = (
    r"(?:(?:ci|agent|service):[a-z0-9._-]{1,120}"
    r"|(?:sha256|ed25519):[0-9a-f]{16,256}"
    r"|standard-change:[0-9a-f]{16,128}"
    r"|self-repair:probe"
    r"|hmac:[0-9a-f]{64})"
)
_SHAPES: dict[str, re.Pattern[str]] = {
    name: re.compile(pattern)
    for name, pattern in {
        "hex": r"[0-9a-f]{16,128}",
        "prefixed_digest": r"(?:sha256|ed25519):[0-9a-f]{16,256}",
        "schema": r"[a-z][a-z0-9_.-]*(?:/[a-z0-9_.-]+)*/v[0-9]+",
        "timestamp": (
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?"
            r"(?:Z|[+-][0-9]{2}:[0-9]{2})"
        ),
        "step_id": r"step_[0-9]+(?:[_.][0-9]+)*",
        "section_id": r"[a-z]+-step_[0-9]+(?:[_.][0-9]+)*",
        # A code-defined enumeration value: state, tier, policy, kind.
        "enum": r"[A-Za-z][A-Za-z0-9_-]{0,63}",
        # A number or a boolean. It matches no string: JSON numbers, booleans
        # and nulls are kept as they are, and any string there is replaced.
        "number": r"(?!)",
        # Exactly two numbers, such as a frame's width and height. It matches
        # no string: anything but a two-number list is replaced as a whole.
        "number_pair": r"(?!)",
        # A scale landmark (runtime/render_scale.py): a label digest and four
        # numbers, its centre and size. It matches no string: anything but
        # that five-item list is replaced as a whole.
        "landmark_row": r"(?!)",
        # A principal that may leave the machine: a namespaced machine handle
        # (``ci:release``, ``agent:generic``, ``service:intake``), a key
        # fingerprint, a repair's policy or probe approver, or the keyed HMAC
        # ``hmac:<hex>`` publish writes for anyone else
        # (openadapt_flow.jit.principal_ids). A person name, ``user:jane.doe``,
        # a phone number or a record number is scrubbed, and the program is
        # refused.
        "principal": _PRINCIPAL_PATTERN,
        "origin": r"https?://[A-Za-z0-9.-]+(?::[0-9]{1,5})?",
        # A base URL with a path of named segments: no query, no fragment, no
        # all-digit segment that could be a record number.
        "base_url": (
            r"https?://[A-Za-z0-9.-]+(?::[0-9]{1,5})?"
            r"(?:/(?![0-9]+(?:/|$))[A-Za-z0-9._~-]+)*/?"
        ),
        "url_path": r"(?:/(?![0-9]+(?:/|$))[A-Za-z0-9._~-]+)+/?",
        "bundle_path": r"[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)*\.[a-z]{1,5}",
        "env_source": r"env:[A-Z][A-Z0-9_]{0,63}",
        # AuthRef carries credential references, never resolved values.
        "env_name": r"[A-Z_][A-Z0-9_]{0,63}",
        "http_header": r"[A-Za-z][A-Za-z0-9_-]{0,63}",
        "task_key": r"skill-[0-9a-f]{8,64}(?:-[0-9a-f]{8,64})?",
        "workflow_id": r"wf_[0-9a-f]{16,64}",
        "opaque_id": r"[A-Za-z0-9_-]{1,128}",
        "surface_route": r"surface=[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}",
    }.items()
}


_AUTH_REFERENCE_SHAPES = frozenset({"env_name", "http_header"})
_AUTH_SECRET_PREFIX = re.compile(
    r"^(?:[sr]k[-_]|gh[pousr]_|github[-_]pat[-_]|xox[a-z]*[-_]|xapp[-_]|glpat[-_])",
    re.IGNORECASE,
)


def _auth_reference_is_identifier(value: str) -> bool:
    """Apply a conservative publication profile to declared reference names.

    The runtime accepts broader names; that is not a publication exemption.
    Keep fewer than twenty alphanumeric characters in nonempty words with
    one separator style. The bound applies after removing separators, so
    splitting an opaque value cannot earn the exemption. Known credential
    patterns still veto it independently of the PHI provider. This lexical
    profile is not proof that an arbitrary short name cannot be a literal.
    Broader or ambiguous names require corrected local wiring.
    """
    from openadapt_flow.report_redaction import redact_text

    if _AUTH_SECRET_PREFIX.match(value) or redact_text(value)[1]:
        return False
    joined = value.replace("_", "").replace("-", "")
    if len(joined) >= 20:
        return False
    if "_" in value and "-" in value:
        return False
    return all(
        re.fullmatch(r"[A-Za-z][A-Za-z0-9]*", word) is not None
        for word in re.split(r"[_-]", value)
    )


class _DeclaredFields:
    """The field declaration of one generated file (see the comment above)."""

    def __init__(
        self,
        fields: dict[str, str],
        *,
        keys: Optional[dict[str, str]] = None,
        recurse: tuple[str, ...] = (),
        reference_records: tuple[str, ...] = (),
        schema: Optional[tuple[str, frozenset[str]]] = None,
        derived: Optional[dict[str, str]] = None,
        comments: tuple[str, ...] = (),
    ) -> None:
        self.fields = [(tuple(p.split(".")), shape) for p, shape in fields.items()]
        self.keys = [(tuple(p.split(".")), shape) for p, shape in (keys or {}).items()]
        #: A dotted path under which the same declaration applies again (a
        #: repaired admission embeds the admission it replaced).
        self.recurse = tuple(tuple(p.split(".")) for p in recurse)
        self.reference_records = tuple(tuple(p.split(".")) for p in reference_records)
        self.schema = schema
        self.derived = [
            (tuple(p.split(".")), name) for p, name in (derived or {}).items()
        ]
        self.comments = tuple(re.compile(pattern) for pattern in comments)
        self.document: Any = None
        self.scrubber: Any = None

    def bind(self, document: Any, scrubber: Any) -> "_DeclaredFields":
        """This declaration applied to one parsed ``document``."""
        bound = copy.copy(self)
        bound.document = document
        bound.scrubber = scrubber
        return bound

    def keeps_comment(self, comment: str) -> bool:
        return any(pattern.fullmatch(comment) for pattern in self.comments)

    def _scrub_stable(self, value: Any) -> bool:
        if isinstance(value, dict):
            return all(
                self._scrub_stable(key) and self._scrub_stable(child)
                for key, child in value.items()
            )
        if isinstance(value, list):
            return all(self._scrub_stable(child) for child in value)
        if isinstance(value, str):
            return bool(self.scrubber.scrub_text(value) == value)
        return True

    def _derived_ok(self, name: str, path: tuple[str | int, ...], value: str) -> bool:
        node = self.document
        for part in path[:-1]:
            try:
                node = node[part]
            except (KeyError, IndexError, TypeError):
                return False
        if name != "new_record_probe" or not isinstance(node, dict):
            return False
        match = node.get("match")
        if not isinstance(match, dict) or not all(
            isinstance(item, dict) for item in match.values()
        ):
            return False
        from openadapt_flow.verify_run import new_record_probe

        route, sep, rest = value.partition("|")
        if sep and _SHAPES["surface_route"].fullmatch(route):
            value = rest
        _, marker, confirmer = value.rpartition(" (confirmed by ")
        if not marker or not confirmer.endswith(")"):
            return False
        confirmer = confirmer[:-1]
        return (
            bool(_SHAPES["principal"].fullmatch(confirmer))
            and new_record_probe(match, confirmer) == value
            and self._scrub_stable(match)
        )

    def applies_to(self, document: Any) -> bool:
        if self.schema is None:
            return isinstance(document, dict)
        key, values = self.schema
        return isinstance(document, dict) and document.get(key) in values

    @staticmethod
    def _match(pattern: tuple[str, ...], path: tuple[str | int, ...]) -> bool:
        return len(pattern) == len(path) and all(
            want == "*" or want == got for want, got in zip(pattern, path)
        )

    def _local(self, path: tuple[str | int, ...]) -> tuple[str | int, ...]:
        changed = True
        while changed:
            changed = False
            for prefix in self.recurse:
                if len(path) > len(prefix) and self._match(prefix, path[: len(prefix)]):
                    path = path[len(prefix) :]
                    changed = True
        return path

    def invalid_reference_record(self, path: tuple[str | int, ...], value: Any) -> bool:
        """Close a reference record before walking any unknown keys or values.

        Only declared reference leaves, each a public-profile string or null,
        belong in the record. Unknown keys (which may themselves hold
        credentials), invalid values and nested containers redact the whole
        record. A missing optional record remains null. No detector decides
        whether an extra field or ambiguous name is safe.
        """
        local = self._local(path)
        for record in self.reference_records:
            if not self._match(record, local):
                continue
            if value is None:
                return False
            allowed = {
                pattern[-1]: shape
                for pattern, shape in self.fields
                if len(pattern) == len(record) + 1
                and self._match(record, pattern[:-1])
                and shape in _AUTH_REFERENCE_SHAPES
            }
            return (
                not isinstance(value, dict)
                or not value
                or not allowed
                or any(
                    not isinstance(key, str)
                    or key not in allowed
                    or (
                        child is not None
                        and (
                            not isinstance(child, str)
                            or not _SHAPES[allowed[key]].fullmatch(child)
                            or not _auth_reference_is_identifier(child)
                        )
                    )
                    for key, child in value.items()
                )
            )
        return False

    def keeps_value(self, path: tuple[str | int, ...], value: str) -> bool:
        local = self._local(path)
        for pattern, name in self.derived:
            if self._match(pattern, local):
                return self.document is not None and self._derived_ok(name, path, value)
        for pattern, shape in self.fields:
            if self._match(pattern, local):
                return (
                    shape != _CONTENT
                    and bool(_SHAPES[shape].fullmatch(value))
                    and (
                        shape not in _AUTH_REFERENCE_SHAPES
                        or _auth_reference_is_identifier(value)
                    )
                )
        return False

    def shape_at(self, path: tuple[str | int, ...]) -> Optional[str]:
        """The declared shape (or derived name) of the value at ``path``."""
        local = self._local(path)
        for pattern, name in self.derived:
            if self._match(pattern, local):
                return name
        for pattern, shape in self.fields:
            if self._match(pattern, local):
                return shape
        return None

    def keeps_key(self, parent: tuple[str | int, ...], key: str) -> bool:
        local = self._local((*parent, key))
        parent, key = local[:-1], str(local[-1])
        for pattern, shape in self.keys:
            if self._match(pattern, parent):
                return shape != _CONTENT and bool(_SHAPES[shape].fullmatch(key))
        depth = len(parent)
        if any(
            len(pattern) > depth
            and pattern[depth] == key
            and self._match(pattern[:depth], parent)
            for pattern, _ in (*self.fields, *self.derived)
        ) or any(
            len(prefix) > depth
            and prefix[depth] == key
            and self._match(prefix[:depth], parent)
            for prefix in self.recurse
        ):
            # A field name the declaration spells out is schema syntax.
            return True
        return False


def _section_fields(prefix: str) -> dict[str, str]:
    return {
        f"{prefix}.*.id": "section_id",
        f"{prefix}.*.title": _CONTENT,
        f"{prefix}.*.title_source": "enum",
        f"{prefix}.*.kind": "enum",
        f"{prefix}.*.steps.*": "step_id",
        f"{prefix}.*.fields.*": _CONTENT,
        f"{prefix}.*.params.*": _CONTENT,
    }


@lru_cache(maxsize=1)
def _declared_bundle_files() -> dict[str, _DeclaredFields]:
    admission = _DeclaredFields(
        {
            "schema": "schema",
            "admission_mode": "enum",
            "state": "enum",
            "workflow_id": "workflow_id",
            "digest": "hex",
            "task.key": "task_key",
            "task.task_id": "task_key",
            "task.params.*": "enum",
            "params.*": _CONTENT,
            "policy": "enum",
            "admitted_by_principal_id": "principal",
            "admitted_at": "timestamp",
            "reviewed_by_principal_id": "principal",
            "reviewed_at": "timestamp",
            "reviewed_steps.*": "step_id",
            "canary.principal_id": "principal",
            "canary.ran_at": "timestamp",
            "canary.target_origin": "origin",
            "canary.outcome": "enum",
            "canary.model_calls": "enum",
            "canary.environment": "origin",
            "record_check_digest": "hex",
            "readback.*.step_id": "step_id",
            "readback.*.ok": "enum",
            "readback.*.effects.*.kind": "enum",
            "readback.*.effects.*.tier": "enum",
            "readback.*.effects.*.evidence": "enum",
            "recorded_by": "principal",
            "agent_principal_id": "principal",
            "dialect": "enum",
            "model_key.provider": "enum",
            "model_key.held_by": "enum",
            "model_key.source": "env_source",
            "model_key.fingerprint": "prefixed_digest",
            "signing_key": "prefixed_digest",
            "signature": "prefixed_digest",
            "admitter_public_key": "hex",
            "admitter_signature": "prefixed_digest",
            "require_distinct_reviewer_and_admitter": "enum",
            "teach_authorization.schema": "schema",
            "teach_authorization.method": "enum",
            "teach_authorization.authorizer": "principal",
            "teach_authorization.authorizer_public_key": "hex",
            "teach_authorization.approver_root": "hex",
            "teach_authorization.expires_at": "timestamp",
            "teach_authorization.purposes.*": "enum",
            "teach_authorization.record_kind": _CONTENT,
            "teach_authorization.sha256": "hex",
            "teach_authorization.signature_sha256": "hex",
            "teach_authorization.task_id": "task_key",
            "repair_of.candidate_id": "opaque_id",
            "repair_of.route": "enum",
            "repair_of.prior_digest": "hex",
            # The block a hosted copy adds (jit/hosted_authority.py).
            "hosted.readback_sha256": "hex",
            "hosted.principals": "enum",
        },
        keys={"task.params": _CONTENT},
        recurse=("repair_of.prior_manifest",),
        schema=("schema", frozenset({"openadapt-flow/jit-admission/v1"})),
    )
    publish = _DeclaredFields(
        {
            "schema": "schema",
            "parameters.*": _CONTENT,
            "input_schema.type": "enum",
            "input_schema.properties.*.type": "enum",
            "input_schema.required.*": _CONTENT,
            "input_schema.additionalProperties": "enum",
            "workflow_digest": "hex",
            "record_check_sha256": "hex",
            "saves": "enum",
            "readback.path": "bundle_path",
            "readback.sha256": "hex",
            "run_authorization.schema_version": "schema",
            "run_authorization.admission_sha256": "hex",
            "run_authorization.admitted_policy_contract_sha256": "hex",
            "run_authorization.admitted_policy_name": "enum",
            "run_authorization.bundle_content_digest": "hex",
            "run_authorization.execution_profile": "enum",
            "run_authorization.minimum_effect_tier": "enum",
            "run_authorization.qualified_effect_requirements.*": _CONTENT,
            "run_authorization.required_identity_step_ids.*": "step_id",
        },
        keys={"input_schema.properties": _CONTENT},
        schema=("schema", frozenset({"openadapt.wrap-publish/v1"})),
    )
    readback = _DeclaredFields(
        {
            "schema_version": "schema",
            "verifier.kind": "enum",
            "verifier.base_url": "base_url",
            "verifier.records_path": "url_path",
            "verifier.records_key": _CONTENT,
            "verifier.records_complete": "enum",
            "verifier.auth.header": "http_header",
            "verifier.auth.value_env": "env_name",
            "verifier.auth.bearer_env": "env_name",
            "verifier.auth.basic_env": "env_name",
            "effects.*.kind": "enum",
            "effects.*.match.*.literal": _CONTENT,
            "effects.*.match.*.param": _CONTENT,
            "effects.*.composite_key.*.literal": _CONTENT,
            "effects.*.composite_key.*.param": _CONTENT,
            "effects.*.count_new_only": "enum",
            "effects.*.expected_count": "enum",
            "effects.*.key_field": _CONTENT,
        },
        keys={"effects.*.match": _CONTENT, "effects.*.composite_key": _CONTENT},
        reference_records=("verifier.auth",),
        schema=("schema_version", frozenset({"openadapt.verify/v1"})),
        derived={"effects.*.probe": "new_record_probe"},
        # The attribution line ``openadapt wrap`` writes when a person
        # confirms the checks (compile_agent.pipeline).
        comments=(
            r" Confirmed by " + _PRINCIPAL_PATTERN + r" at "
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?"
            r"(?:Z|[+-][0-9]{2}:[0-9]{2}) from [A-Za-z0-9_.-]+\.yaml\.",
        ),
    )
    sections = _DeclaredFields(
        {
            "schema": "schema",
            "note": _CONTENT,
            "workflow_contract_sha256": "hex",
            **_section_fields("sections"),
            **_section_fields("compiled"),
            "edits.*.op": "enum",
            "edits.*.section": "section_id",
            "edits.*.title": _CONTENT,
            "edits.*.other": "section_id",
            "edits.*.at": "step_id",
            "context.*.container": _CONTENT,
            "context.*.kind": "enum",
            "context.*.header": "enum",
        },
        keys={"context": "step_id"},
        schema=("schema", frozenset({"openadapt.flow.sections/v1"})),
    )
    layout = _DeclaredFields(
        {
            "schema": "schema",
            "scale_landmarks.salt": "hex",
            "scale_landmarks.steps.*.*": "landmark_row",
            "scale_landmarks.steps.*.*.*": "hex",
            "steps.*.char_width": "number",
            "steps.*.lines": "number",
            "steps.*.text_height": "number",
            "steps.*.profile_sha256": "hex",
            "steps.*.viewport": "number_pair",
            "steps.*.viewport.*": "number",
        },
        keys={"scale_landmarks.steps": "step_id", "steps": "step_id"},
        schema=("schema", frozenset({"openadapt.layout-fingerprints/v1"})),
    )
    # The constellation grounder's per-step text neighbourhoods
    # (runtime/constellation_grounder.py, TargetConstellation and
    # ConstellationToken). The text the app showed is content. Every other
    # field is a number or a boolean, declared so its name isn't scrubbed as
    # text (NER reads ``dx_norm`` as an organization), and so a string placed
    # there is replaced.
    constellations = _DeclaredFields(
        {
            "schema": "schema",
            "steps.*.intent": "step_id",
            "steps.*.label": _CONTENT,
            "steps.*.row_constant_tokens.*": _CONTENT,
            "steps.*.tokens.*.text": _CONTENT,
            "steps.*.tokens.*.norm_text": _CONTENT,
            "steps.*.tokens.*.dx_norm": "number",
            "steps.*.tokens.*.dy_norm": "number",
            "steps.*.tokens.*.weight": "number",
            "steps.*.tokens.*.is_immediate_label": "number",
            "steps.*.median_token_height": "number",
            "steps.*.target_w_norm": "number",
            "steps.*.target_h_norm": "number",
            "steps.*.target_is_blank": "number",
            "steps.*.target_edge_density": "number",
            "steps.*.target_ink_density": "number",
            "steps.*.target_luma_std": "number",
            "steps.*.target_frame_contrast": "number",
            "steps.*.row_band_mode": "number",
        },
        keys={"steps": "step_id"},
        schema=("schema", frozenset({"openadapt.constellations/v1"})),
    )
    draft = _DeclaredFields({"note": _CONTENT, "state": "enum"})
    return {
        "admission.json": admission,
        "openadapt-wrap-publish.json": publish,
        "readback/verify.yaml": readback,
        "sections.json": sections,
        "templates/layout_fingerprint.json": layout,
        "templates/constellations.json": constellations,
        "jit_draft.json": draft,
    }


def _declared_fields(
    kind: str, rel: str, document: Any, scrubber: Any
) -> Optional[_DeclaredFields]:
    if kind != "bundle":
        return None
    declared = _declared_bundle_files().get(rel)
    if declared is None or not declared.applies_to(document):
        return None
    return declared.bind(document, scrubber)


def _merge_applied_redactions(
    target: dict[tuple[str, str, str], dict[str, Any]],
    applied: list[dict[str, Any]],
) -> None:
    for item in applied:
        key = (
            item["type"],
            item["literal_sha256"],
            item["replacement_sha256"],
        )
        current = target.setdefault(key, {**item, "matches": 0})
        current["matches"] += item["matches"]


def _is_finite_number(value: Any) -> bool:
    """Whether ``value`` is a finite JSON number (no booleans, NaN or infinity)."""
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _is_number_pair(value: Any) -> bool:
    """Whether ``value`` is a list of exactly two finite numbers."""
    return (
        isinstance(value, list)
        and len(value) == 2
        and all(_is_finite_number(item) for item in value)
    )


#: A scale landmark's label digest: exactly the 16 lowercase hex characters
#: ``runtime.identity_template`` truncates its HMAC to. A wider hex-shaped
#: value (a 17-digit record number) is not a digest Flow wrote.
_LANDMARK_DIGEST = re.compile(r"[0-9a-f]{16}")


def _is_landmark_row(value: Any) -> bool:
    """Whether ``value`` is ``[digest, x, y, w, h]``: a 16-hex label digest
    and four finite numbers, as render_scale writes a scale landmark."""
    return (
        isinstance(value, list)
        and len(value) == 5
        and isinstance(value[0], str)
        and bool(_LANDMARK_DIGEST.fullmatch(value[0]))
        and all(_is_finite_number(item) for item in value[1:])
    )


def _unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """An ``object_pairs_hook`` that refuses a repeated key.

    ``json.loads`` keeps only the last value of a repeated key, so a
    discarded value (``{"x": "SENSITIVE", "x": 1}``) would never be scrubbed
    while the original bytes are kept when nothing else changes.
    """
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            # Never name the key: a key can itself be a patient identifier,
            # and this message reaches the terminal.
            raise SanitizationError("duplicate JSON object key")
        result[key] = value
    return result


def _reject_json_constant(name: str) -> Any:
    """A ``parse_constant`` hook: ``NaN``, ``Infinity`` and ``-Infinity`` are
    not JSON, and no field Flow writes holds one."""
    raise SanitizationError("non-finite JSON number")


def _parse_finite_float(text: str) -> float:
    """A ``parse_float`` hook: ``1e400`` is valid JSON syntax but parses to
    infinity, which ``parse_constant`` never sees."""
    value = float(text)
    if not math.isfinite(value):
        raise SanitizationError("non-finite JSON number")
    return value


def _load_json(text: str) -> Any:
    """Parse JSON, refusing a repeated key, a non-finite number or a NUL."""
    value = json.loads(
        text,
        object_pairs_hook=_unique_json_object,
        parse_constant=_reject_json_constant,
        parse_float=_parse_finite_float,
    )
    _reject_decoded_nul(value)
    return value


def _reject_decoded_nul(value: Any) -> None:
    """Refuse a NUL decoded from a ``\\u0000`` escape in any key or string.

    The raw text holds no ``0x00`` byte, so ``_member_text`` passes it, but
    the decoded NUL splits a word (``Ja\\u0000ne``) apart for every text
    detector. Sanitization and the approval rescan both parse through
    ``_load_json``, so neither ever exempts or scrubs such a string."""
    pending = [value]
    while pending:
        node = pending.pop()
        if isinstance(node, str):
            if "\x00" in node:
                # Never quote the string: it may hold the identifier it splits.
                raise SanitizationError("JSON text decodes to a NUL character")
        elif isinstance(node, dict):
            pending.extend(node.keys())
            pending.extend(node.values())
        elif isinstance(node, list):
            pending.extend(node)


def _json_equal(left: Any, right: Any) -> bool:
    """JSON equality that tells types apart: Python's ``==`` holds
    ``0 == False`` and ``1 == 1.0``, so ``"encrypted": 0`` would equal
    ``"encrypted": false``."""
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(
            _json_equal(left[key], right[key]) for key in left
        )
    if isinstance(left, list):
        return len(left) == len(right) and all(
            _json_equal(a, b) for a, b in zip(left, right)
        )
    return bool(left == right)


def _scrub_json_value(
    value: Any,
    *,
    scrubber: Any,
    redactions: list[dict[str, Any]],
    rel: str,
    kind: str,
    path_map: dict[str, str],
    known_paths: set[str],
    path: tuple[str | int, ...] = (),
    fields: Optional[_DeclaredFields] = None,
) -> tuple[Any, list[dict[str, Any]]]:
    """Scrub JSON string values without exposing keys or non-string scalars.

    Artifact-relative paths are transformed by the filename policy and then
    treated as already scrubbed. This prevents Presidio URL recognizers from
    corrupting safe ``*.png`` references while keeping path and file content
    transformations bound to the same derivative inventory.
    """

    if fields is not None and fields.invalid_reference_record(path, value):
        from openadapt_flow.report_redaction import REDACTED

        return REDACTED, []
    if fields is not None and (
        (fields.shape_at(path) == "number_pair" and not _is_number_pair(value))
        or (fields.shape_at(path) == "landmark_row" and not _is_landmark_row(value))
    ):
        # A string, an object, a null or a list of another length or type
        # there is replaced whole, whether or not the scrubber recognizes it.
        from openadapt_flow.report_redaction import REDACTED

        return REDACTED, []
    if (
        fields is not None
        and isinstance(value, (dict, list))
        and fields.shape_at(path) == "number"
    ):
        # A number field never holds a list or an object: nothing under it
        # has a shape, so it would be left to the scrubber.
        from openadapt_flow.report_redaction import REDACTED

        return REDACTED, []

    aggregate: dict[tuple[str, str, str], dict[str, Any]] = {}
    if isinstance(value, dict):
        transformed: dict[str, Any] = {}
        for raw_key, child in value.items():
            if not isinstance(raw_key, str):
                raise SanitizationError(f"JSON object key is not a string in {rel}")
            key = raw_key
            safe_key = path_map.get(key, key)
            if fields is not None:
                keep_key = fields.keeps_key(path, safe_key)
            else:
                keep_key = safe_key in known_paths or _json_key_is_structural(
                    kind, safe_key, path, rel=rel
                )
            if not keep_key:
                safe_key = scrubber.scrub_text(safe_key)
                safe_key, key_applied = _apply_text_redactions(
                    safe_key, redactions, rel
                )
                _merge_applied_redactions(aggregate, key_applied)
            if safe_key in transformed:
                raise SanitizationError(
                    f"Scrubbing produced a duplicate JSON key in {rel}"
                )
            updated, applied = _scrub_json_value(
                child,
                scrubber=scrubber,
                redactions=redactions,
                rel=rel,
                kind=kind,
                path_map=path_map,
                known_paths=known_paths,
                path=(*path, safe_key),
                fields=fields,
            )
            transformed[safe_key] = updated
            _merge_applied_redactions(aggregate, applied)
        return transformed, list(aggregate.values())
    if isinstance(value, list):
        transformed_list: list[Any] = []
        for index, child in enumerate(value):
            updated, applied = _scrub_json_value(
                child,
                scrubber=scrubber,
                redactions=redactions,
                rel=rel,
                kind=kind,
                path_map=path_map,
                known_paths=known_paths,
                path=(*path, index),
                fields=fields,
            )
            transformed_list.append(updated)
            _merge_applied_redactions(aggregate, applied)
        return transformed_list, list(aggregate.values())
    if not isinstance(value, str):
        return value, []

    mapped = path_map.get(value, value)
    if fields is not None:
        keep = fields.keeps_value(path, mapped)
    else:
        keep = mapped in known_paths or (
            kind == "bundle" and _bundle_string_is_structural(path, mapped, rel=rel)
        )
    shape = fields.shape_at(path) if fields is not None and not keep else None
    if keep:
        scrubbed = mapped
    elif shape in _AUTH_REFERENCE_SHAPES:
        # A rejected reference is not safe merely because the PHI provider
        # did not recognize its token. Never preserve an invalid or opaque
        # auth identifier, including credentials shaped like valid names.
        from openadapt_flow.report_redaction import REDACTED

        scrubbed = REDACTED
    elif shape == "number":
        # A number or boolean field never holds text, so a string placed there
        # is replaced whether or not the scrubber recognizes it ("Alvarez"
        # and a record number both read as plain text to it).
        from openadapt_flow.report_redaction import REDACTED

        scrubbed = REDACTED
    elif shape == "principal":
        # A principal is a machine handle, a fingerprint or ``hmac:<hex>``.
        # Anything else is replaced whether or not the scrubber recognizes
        # it: ``jane.doe`` or a record number reads as plain text to it.
        scrubbed = _PRINCIPAL_REDACTED
    elif shape == "new_record_probe":
        # A probe that is not the rendering of a scrub-stable match is
        # scrubbed, and its confirmer is replaced like any principal.
        head, marker, confirmer = mapped.rpartition(" (confirmed by ")
        if marker and confirmer.endswith(")"):
            mapped = f"{head}{marker}{_PRINCIPAL_REDACTED})"
        scrubbed = scrubber.scrub_text(mapped)
    else:
        scrubbed = scrubber.scrub_text(mapped)
    scrubbed, applied = _apply_text_redactions(scrubbed, redactions, rel)
    return scrubbed, applied


def _scrub_json_text(
    raw: str,
    *,
    suffix: str,
    scrubber: Any,
    redactions: list[dict[str, Any]],
    rel: str,
    kind: str,
    path_map: dict[str, str],
    known_paths: set[str],
) -> tuple[str, list[dict[str, Any]]]:
    """Parse, transform, and re-serialize JSON/JSONL without type corruption."""

    if suffix == ".json":
        parsed = _load_json(raw)
        transformed, applied = _scrub_json_value(
            parsed,
            scrubber=scrubber,
            redactions=redactions,
            rel=rel,
            kind=kind,
            path_map=path_map,
            known_paths=known_paths,
            fields=_declared_fields(kind, rel, parsed, scrubber),
        )
        if transformed == parsed:
            return raw, applied
        newline = "\n" if raw.endswith("\n") else ""
        return json.dumps(transformed, indent=2, ensure_ascii=False) + newline, applied

    aggregate: dict[tuple[str, str, str], dict[str, Any]] = {}
    output: list[str] = []
    for raw_line in raw.splitlines(keepends=True):
        content = raw_line.rstrip("\r\n")
        ending = raw_line[len(content) :]
        if not content.strip():
            output.append(raw_line)
            continue
        parsed = _load_json(content)
        transformed, applied = _scrub_json_value(
            parsed,
            scrubber=scrubber,
            redactions=redactions,
            rel=rel,
            kind=kind,
            path_map=path_map,
            known_paths=known_paths,
        )
        output.append(
            content
            if transformed == parsed
            else json.dumps(transformed, ensure_ascii=False, separators=(",", ":"))
        )
        output.append(ending)
        _merge_applied_redactions(aggregate, applied)
    return "".join(output), list(aggregate.values())


def _yaml_comments(raw: str) -> list[str]:
    """Every comment in ``raw``: the text YAML scalars do not cover."""
    import yaml

    spans: list[tuple[int, int]] = []
    for token in yaml.scan(raw, Loader=yaml.SafeLoader):
        if isinstance(token, yaml.ScalarToken):
            spans.append((token.start_mark.index, token.end_mark.index))
    residue: list[str] = []
    cursor = 0
    for start, end in sorted(spans):
        residue.append(raw[cursor:start])
        residue.append(" " * (end - start))
        cursor = max(cursor, end)
    residue.append(raw[cursor:])
    rest = "".join(residue)
    return [line[line.index("#") + 1 :] for line in rest.splitlines() if "#" in line]


def _load_reference_yaml(raw: str) -> Any:
    """A reference document must expose every field before any exemption.

    Duplicate/merged keys can hide a discarded value while byte preservation
    retains it in the outbound text. Reject that ambiguity instead of relying
    on the parsed last value or on a provider noticing the discarded scalar.
    """
    import yaml

    class ReferenceLoader(yaml.SafeLoader):
        pass

    def unique_mapping(loader: Any, node: Any) -> dict[Any, Any]:
        loader.flatten_mapping(node)
        result: dict[Any, Any] = {}
        for key, value in loader.construct_pairs(node):
            try:
                repeated = key in result
            except TypeError as exc:
                raise SanitizationError(
                    "Reference document has an invalid field"
                ) from exc
            if repeated:
                raise SanitizationError("Reference document repeats a field")
            result[key] = value
        return result

    ReferenceLoader.add_constructor("tag:yaml.org,2002:map", unique_mapping)
    return yaml.load(raw, Loader=ReferenceLoader)


def _scrub_declared_yaml_text(
    raw: str,
    *,
    fields: _DeclaredFields,
    scrubber: Any,
    redactions: list[dict[str, Any]],
    rel: str,
    kind: str,
    known_paths: set[str],
) -> tuple[str, list[dict[str, Any]]]:
    """Scrub a declared YAML file field by field, keeping its exact bytes.

    The comments are content too. When neither a field nor a comment changes
    the original text is kept; otherwise the file is re-serialized from the
    scrubbed values without its comments.
    """
    import yaml

    parsed = (
        _load_reference_yaml(raw) if fields.reference_records else yaml.safe_load(raw)
    )
    transformed, applied = _scrub_json_value(
        parsed,
        scrubber=scrubber,
        redactions=redactions,
        rel=rel,
        kind=kind,
        path_map={},
        known_paths=known_paths,
        fields=fields,
    )
    comments_clean = True
    aggregate: dict[tuple[str, str, str], dict[str, Any]] = {}
    _merge_applied_redactions(aggregate, applied)
    for comment in _yaml_comments(raw):
        if fields.keeps_comment(comment):
            continue
        if comment.startswith(" Confirmed by "):
            # An attribution line whose principal may not be shown: the file is
            # re-serialized without its comments.
            comments_clean = False
            continue
        scrubbed = scrubber.scrub_text(comment)
        scrubbed, comment_applied = _apply_text_redactions(scrubbed, redactions, rel)
        _merge_applied_redactions(aggregate, comment_applied)
        if scrubbed != comment:
            comments_clean = False
    if transformed == parsed and comments_clean:
        return raw, list(aggregate.values())
    return (
        yaml.safe_dump(transformed, sort_keys=False, allow_unicode=True),
        list(aggregate.values()),
    )


def _scrub_structured_text(
    raw: str,
    *,
    suffix: str,
    scrubber: Any,
    redactions: list[dict[str, Any]],
    rel: str,
    kind: str,
    path_map: dict[str, str],
    known_paths: set[str],
) -> Optional[tuple[str, list[dict[str, Any]]]]:
    """Scrub JSON, JSONL or a declared YAML file; ``None`` for plain text."""
    if suffix in {".json", ".jsonl"}:
        return _scrub_json_text(
            raw,
            suffix=suffix,
            scrubber=scrubber,
            redactions=redactions,
            rel=rel,
            kind=kind,
            path_map=path_map,
            known_paths=known_paths,
        )
    if suffix in {".yaml", ".yml"} and kind == "bundle":
        import yaml

        try:
            document = yaml.safe_load(raw)
        except yaml.YAMLError:
            return None
        fields = _declared_fields(kind, rel, document, scrubber)
        if fields is not None:
            return _scrub_declared_yaml_text(
                raw,
                fields=fields,
                scrubber=scrubber,
                redactions=redactions,
                rel=rel,
                kind=kind,
                known_paths=known_paths,
            )
    return None


def _redact_image_rectangles(
    data: bytes, redactions: list[dict[str, Any]], rel: str
) -> tuple[bytes, list[dict[str, Any]]]:
    matches = _matching_redactions(redactions, rel)
    if not matches:
        return data, []
    from io import BytesIO

    from PIL import Image, ImageDraw

    image = privacy.to_8bit(Image.open(BytesIO(data))).convert("RGB")
    draw = ImageDraw.Draw(image)
    applied: list[dict[str, Any]] = []
    for item in matches:
        try:
            x = int(item["x"])
            y = int(item["y"])
            width = int(item["width"])
            height = int(item["height"])
        except (KeyError, TypeError, ValueError) as exc:
            raise SanitizationError(
                f"Image redaction for {rel} needs integer x/y/width/height"
            ) from exc
        if x < 0 or y < 0 or width <= 0 or height <= 0:
            raise SanitizationError(f"Invalid image rectangle for {rel}")
        if x + width > image.width or y + height > image.height:
            raise SanitizationError(f"Image rectangle is outside {rel}'s bounds")
        draw.rectangle((x, y, x + width, y + height), fill="black")
        applied.append(
            {
                "type": "image-rectangle",
                "x": x,
                "y": y,
                "width": width,
                "height": height,
            }
        )
    return privacy.encode_pixel_only_png(image), applied


def _scrub_text_file(
    source: Path,
    rel: str,
    scrubber: Any,
    redactions: list[dict[str, Any]],
    *,
    kind: str,
    path_map: dict[str, str],
    known_paths: set[str],
) -> tuple[bytes, list[dict[str, Any]]]:
    raw = _member_text(_read(source), rel)
    suffix = source.suffix.lower()
    _validate_structured_text(suffix, raw, rel)
    structured = _scrub_structured_text(
        raw,
        suffix=suffix,
        scrubber=scrubber,
        redactions=redactions,
        rel=rel,
        kind=kind,
        path_map=path_map,
        known_paths=known_paths,
    )
    if structured is not None:
        scrubbed, applied = structured
        second = _scrub_structured_text(
            scrubbed,
            suffix=suffix,
            scrubber=scrubber,
            redactions=redactions,
            rel=rel,
            kind=kind,
            path_map={},
            known_paths=known_paths,
        )
        if second is None:
            raise SanitizationError(
                f"Scrubbing changed how {rel} is read; refusing the derivative"
            )
        rescanned = second[0]
    else:
        scrubbed = scrubber.scrub_text(raw)
        scrubbed, applied = _apply_text_redactions(scrubbed, redactions, rel)
        rescanned = scrubber.scrub_text(scrubbed)
        rescanned, _ = _apply_text_redactions(rescanned, redactions, rel)
    if rescanned != scrubbed:
        raise SanitizationError(
            f"Second scrub pass still changed {rel}; residual identifiers may remain"
        )
    _validate_structured_text(suffix, scrubbed, rel)
    return scrubbed.encode("utf-8"), applied


def _validate_structured_text(suffix: str, text: str, rel: str) -> None:
    """Ensure scrubbing did not corrupt a structured artifact's syntax."""
    try:
        if suffix == ".json":
            _load_json(text)
        elif suffix == ".jsonl":
            for line in text.splitlines():
                if line.strip():
                    _load_json(line)
        elif suffix == ".toml":
            tomllib.loads(text)
        elif suffix in {".yaml", ".yml"}:
            import yaml

            yaml.safe_load(text)
        elif suffix == ".csv":
            list(csv.reader(text.splitlines()))
        elif suffix == ".xml":
            import xml.etree.ElementTree as ET

            ET.fromstring(text)
    except SanitizationError:
        # A repeated JSON key keeps its own message.
        raise
    except Exception as exc:  # noqa: BLE001 - normalize parser-specific failures
        raise SanitizationError(
            f"Scrubbing made structured artifact invalid: {rel} ({exc})"
        ) from exc


def _forbidden_binary_type(path: Path) -> Optional[str]:
    if artifacts.is_sealed(path):
        head = _read(path)[:512]
    else:
        with path.open("rb") as fh:
            head = fh.read(512)
    return _binary_signature(head)


def _binary_signature(head: bytes) -> Optional[str]:
    """The kind of binary file ``head`` (a file's first bytes) starts, if any."""
    signatures = (
        (b"SQLite format 3\x00", "SQLite database"),
        (b"PK\x03\x04", "ZIP/archive"),
        (b"\x1f\x8b", "gzip/archive"),
        (b"%PDF", "PDF"),
        (b"\x7fELF", "executable"),
        (b"MZ", "executable"),
        (b"OggS", "audio/video"),
        (b"ID3", "audio"),
    )
    for signature, label in signatures:
        if head.startswith(signature):
            return label
    if len(head) >= 12 and head[4:8] == b"ftyp":
        return "MP4/QuickTime video"
    if head.startswith(b"RIFF") and head[8:12] in {b"WAVE", b"AVI "}:
        return "audio/video"
    if len(head) >= 262 and head[257:262] == b"ustar":
        return "TAR/archive"
    return None


def _scrub_image_file(
    source: Path,
    rel: str,
    redactions: list[dict[str, Any]],
    *,
    preserve_stable_bytes: bool = False,
) -> tuple[bytes, list[dict[str, Any]]]:
    original = _read(source)
    first = privacy.scrub_image_bytes(original, force=True)
    first, applied = _redact_image_rectangles(first, redactions, rel)
    second = privacy.scrub_image_bytes(first, force=True)
    second, _ = _redact_image_rectangles(second, redactions, rel)
    if not _image_pixels_equal(second, first):
        raise SanitizationError(
            f"Second image scrub pass still changed {rel}; residual identifiers may remain"
        )
    if (
        preserve_stable_bytes
        and _png_container_is_clean(original)
        and _image_pixels_equal(original, first)
        and _image_metadata_free(original)
    ):
        # Compiled templates are load-bearing evidence. A privacy provider may
        # re-encode an unchanged PNG, but encoding drift is not a redaction and
        # must not invalidate an otherwise exact executable bundle.
        return original, applied
    return first, applied


def _image_pixels_equal(left: bytes, right: bytes) -> bool:
    """Compare decoded pixels, ignoring harmless encoder byte differences."""
    from io import BytesIO

    from PIL import Image

    try:
        with (
            Image.open(BytesIO(left)) as left_image,
            Image.open(BytesIO(right)) as right_image,
        ):
            # 16-bit gray is scaled to 8 bits as the scrubber saw it, never
            # clamped: clamped, every 16-bit image compared equal to white.
            left_rgba = privacy.to_8bit(left_image).convert("RGBA")
            right_rgba = privacy.to_8bit(right_image).convert("RGBA")
            # Compare every channel's bytes. ``ImageChops.difference`` of two
            # opaque images has alpha 0 everywhere, and ``getbbox`` treats
            # alpha 0 as empty, so black and white compared equal.
            return (
                left_rgba.size == right_rgba.size
                and left_rgba.tobytes() == right_rgba.tobytes()
            )
    except Exception as exc:  # noqa: BLE001 - normalize decoder-specific failures
        raise SanitizationError(
            f"Cannot compare sanitized image pixels: {exc}"
        ) from exc


def _image_metadata_free(data: bytes) -> bool:
    """Only preserve exact bundle bytes when no ancillary metadata can carry PHI."""
    from io import BytesIO

    from PIL import Image

    try:
        with Image.open(BytesIO(data)) as image:
            return not image.info and not image.getexif()
    except Exception as exc:  # noqa: BLE001 - normalize decoder-specific failures
        raise SanitizationError(f"Cannot inspect image metadata: {exc}") from exc


#: The pixel-only PNG check lives with the encoder that must satisfy it.
_png_container_is_clean = privacy.png_is_pixel_only


def _manifest_bytes(manifest: dict[str, Any]) -> bytes:
    """The one serialization of a sanitization manifest: on disk and in the
    approved archive."""
    return (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")


def _write_manifest(dest: Path, manifest: dict[str, Any]) -> None:
    _write(dest / MANIFEST_NAME, _manifest_bytes(manifest))


def _derivative_files(dest: Path) -> list[Path]:
    """Every file of a derivative, sorted; logical names when it is sealed."""
    if artifacts.is_sealed(dest):
        base = Path(os.path.abspath(dest))
        return sorted(dest / p.relative_to(base) for p in artifacts.list_files(base))
    return sorted(path for path in dest.rglob("*") if path.is_file())


def _tree_rows(dest: Path) -> list[tuple[str, str]]:
    # Only the root manifest and approval are metadata. A file with either
    # name deeper in the tree is content: it is inventoried, hashed and
    # rescanned like any other.
    return [
        (path.relative_to(dest).as_posix(), _sha256_file(path))
        for path in _derivative_files(dest)
        if path.relative_to(dest).as_posix() not in _SYSTEM_FILES
    ]


def _require_sidecar_manifest(text: str, workflow: Any, context: str) -> None:
    """Refuse a bundle's ``manifest.json`` unless it parses strictly (no
    repeated key, no non-finite number) to the workflow's sealed manifest."""
    if workflow.manifest is None or not _json_equal(
        _load_json(text), workflow.manifest.model_dump(mode="json")
    ):
        raise SanitizationError(
            f"{context} found manifest.json does not match the sealed workflow manifest"
        )


def _reseal_sanitized_bundle(
    bundle: Path, verified_source: Any, source_bundle: Path
) -> None:
    """Rebuild generated bundle surfaces after a load-bearing transformation."""

    from openadapt_flow.compiler.codegen import render_workflow_py
    from openadapt_flow.ir import Workflow

    workflow = Workflow.load(bundle, verify_integrity=False)
    from openadapt_flow.bundle_validation import authorize_sanitized_derivative

    authorize_sanitized_derivative(workflow, verified_source, source_bundle)
    if workflow.manifest is not None:
        provenance = workflow.manifest.provenance
        provenance.policy_name = None
        provenance.certified = False
        provenance.certification_status = None
        provenance.certified_at = None
        provenance.expires_at = None
    workflow.save(bundle)
    workflow_py = bundle / "workflow.py"
    if artifacts.is_file(workflow_py):
        _write(workflow_py, render_workflow_py(workflow).encode("utf-8"))


_RECORDING_FRAME_PATH = re.compile(
    r"frames/[0-9]{4,}_(?:before|after)\.png", re.IGNORECASE
)
_BUNDLE_GENERATED_TEMPLATE_PATH = re.compile(
    r"templates/step_[0-9]+(?:_expect)?\.png(?:\.enc)?", re.IGNORECASE
)


_GENERATED_FIXED_PATHS = {
    "recording": frozenset({"meta.json", "events.jsonl"}),
    "bundle": frozenset(
        {"workflow.json", "workflow.json.enc", "workflow.py", "manifest.json"}
    ),
}
_STEP_ID = re.compile(r"step_[0-9]+")


def _looks_generated(kind: str, value: str) -> bool:
    """Whether ``value`` has the shape of a recorder frame or compiler template."""
    if kind == "recording":
        return bool(_RECORDING_FRAME_PATH.fullmatch(value))
    if kind == "bundle":
        return bool(_BUNDLE_GENERATED_TEMPLATE_PATH.fullmatch(value))
    return False


def _verified_generated_paths(
    kind: str, read: Callable[[str], Optional[bytes]]
) -> Optional[frozenset[str]]:
    """The frame or template names the artifact's own record accounts for.

    A recording's frames are named by the ``i`` of each event in
    ``events.jsonl``; a bundle's templates by the ids of the steps in
    ``workflow.json``. ``read`` returns a file's bytes, or None when the
    artifact has no such file. None means there is no record to check names
    against, so generated-looking names are scrubbed like any other."""
    name = {"recording": "events.jsonl", "bundle": "workflow.json"}.get(kind)
    if name is None:
        return None
    raw = read(name)
    if raw is None:
        return None
    found: set[str] = set()
    try:
        text = raw.decode("utf-8")
        if kind == "recording":
            for line in text.splitlines():
                if not line.strip():
                    continue
                event = _load_json(line)
                index = event.get("i") if isinstance(event, dict) else None
                if type(index) is int and index >= 0:
                    found.update(
                        f"frames/{index:04d}_{when}.png" for when in ("before", "after")
                    )
        else:
            # Only the step locations ``Workflow`` declares (``steps``, a
            # program state's ``step``, an undo's or halt cleanup's
            # ``steps``) name templates; a step-shaped object inside a
            # request body or parameters is application data.
            for step in _iter_schema_instances(_load_json(text), name, "Step"):
                step_id = step.get("id")
                if isinstance(step_id, str) and _STEP_ID.fullmatch(step_id):
                    found.update(
                        f"templates/{step_id}{tail}{sealed}"
                        for tail in ("", "_expect")
                        for sealed in (".png", ".png.enc")
                    )
    except (SanitizationError, UnicodeDecodeError, ValueError, RecursionError):
        return None
    return frozenset(found)


def _is_generated_artifact_path(
    kind: str, rel: Path, generated: Optional[frozenset[str]]
) -> bool:
    """Protect exact compiler/recorder schema paths from NLP false positives.

    A frame or template name is protected only when the artifact's verified
    events or steps account for it (see ``_verified_generated_paths``)."""

    value = rel.as_posix()
    if value in _GENERATED_FIXED_PATHS.get(kind, frozenset()):
        return True
    return (
        generated is not None and value in generated and _looks_generated(kind, value)
    )


def _sanitization_operation():
    provider = privacy.get_scrubber()
    operation = getattr(provider, "sanitization_operation", None)
    return operation() if callable(operation) else nullcontext()


def sanitize_artifact(
    source: Path,
    destination: Path,
    *,
    kind: str,
    redactions_file: Optional[Path] = None,
    overwrite: bool = False,
) -> dict[str, Any]:
    """Transform under one provider policy; approval is a separate operation."""
    with _sanitization_operation():
        return _sanitize_artifact(
            source,
            destination,
            kind=kind,
            redactions_file=redactions_file,
            overwrite=overwrite,
        )


def _sanitize_artifact(
    source: Path,
    destination: Path,
    *,
    kind: str,
    redactions_file: Optional[Path] = None,
    overwrite: bool = False,
) -> dict[str, Any]:
    """Create a verified sanitized derivative without modifying ``source``."""
    source = Path(source).resolve()
    destination = Path(destination).resolve()
    if kind not in ("recording", "bundle"):
        raise SanitizationError(f"Unsupported artifact kind: {kind!r}")
    if source == destination or source in destination.parents:
        raise SanitizationError("Destination must not be the source or inside it")
    files = _source_files(source)
    if kind == "bundle" and artifacts.is_file(source / "workflow.py"):
        try:
            from openadapt_flow.compiler.codegen import render_workflow_py
            from openadapt_flow.ir import Workflow

            expected = render_workflow_py(Workflow.load(source))
            actual = _read_text(source / "workflow.py")
        except Exception as exc:  # noqa: BLE001 - normalize bundle validation
            raise SanitizationError(
                f"Cannot validate generated workflow.py: {exc}"
            ) from exc
        if actual != expected:
            raise SanitizationError(
                "workflow.py is not the deterministic rendering of workflow.json"
            )
    canonical_bundle = kind == "bundle" and all(
        artifacts.is_file(source / name)
        for name in ("workflow.json", "workflow.py", "manifest.json")
    )
    verified_source = None
    embedded_manifest = False
    if canonical_bundle:
        from openadapt_flow.bundle_validation import BundleIntegrityError
        from openadapt_flow.ir import Workflow

        try:
            verified_source = Workflow.load(source)
        except (BundleIntegrityError, OSError, ValueError, TypeError) as exc:
            raise SanitizationError(
                f"Cannot verify source bundle before sanitizing: {exc}"
            ) from exc
        embedded_manifest = _embeds_manifest(_read(source / "workflow.json"))
    scrubber = privacy.get_scrubber()
    if scrubber is None:
        raise SanitizationError(
            "No PHI scrubber is available. Install 'openadapt-flow[privacy]' "
            "before creating an outbound derivative."
        )
    if destination.exists():
        if not overwrite:
            raise SanitizationError(f"Destination already exists: {destination}")
        shutil.rmtree(destination)
    redactions = _load_redactions(redactions_file)
    transformation = current_transformation_identity(
        source_tree_sha256(source),
        kind,
        manual_overrides=redactions_file is not None,
    )
    sealed = _seals_derivative(source)
    writer: Optional[sealed_set.SealedSetWriter] = None
    if sealed:
        # A sealed derivative is staged beside its destination as a sealed
        # set (0700), so only ciphertext reaches the disk, then renamed.
        destination.parent.mkdir(parents=True, exist_ok=True)
        staging_root = Path(
            tempfile.mkdtemp(
                prefix=f".{destination.name}.", dir=str(destination.parent)
            )
        )
        staging = staging_root / "artifact"
        writer = sealed_set.SealedSetWriter(
            staging, "sanitized", _derivative_key(destination)
        )
        sealed_set.register_writer(writer)
    else:
        destination.parent.mkdir(parents=True, exist_ok=True)
        staging_root = Path(
            tempfile.mkdtemp(
                prefix=f".{destination.name}.", dir=str(destination.parent)
            )
        )
        staging = staging_root / "artifact"
        staging.mkdir(parents=True)
    entries: list[dict[str, Any]] = []
    semantics = "preserved"
    try:
        path_plan: list[tuple[Path, Path, Path, bool]] = []
        path_map: dict[str, str] = {}
        seen_paths: set[str] = set()
        source_rels = {path.relative_to(source).as_posix() for path in files}
        generated = _verified_generated_paths(
            kind, lambda name: _read(source / name) if name in source_rels else None
        )
        for path in files:
            rel = path.relative_to(source)
            if _is_generated_artifact_path(kind, rel, generated):
                safe_rel, renamed = rel, False
            else:
                safe_rel, renamed = _sanitized_relpath(rel, scrubber)
            if (
                path.suffix.lower() in _IMAGE_SUFFIXES
                and safe_rel.suffix.lower() != ".png"
            ):
                safe_rel = safe_rel.with_suffix(".png")
                renamed = True
            safe_rel_str = safe_rel.as_posix()
            _require_outbound_path(safe_rel_str, kind, scrubber, generated)
            if safe_rel_str in seen_paths:
                raise SanitizationError(f"Sanitized filename collision: {safe_rel_str}")
            seen_paths.add(safe_rel_str)
            path_map[rel.as_posix()] = safe_rel_str
            path_plan.append((path, rel, safe_rel, renamed))

        known_paths = set(path_map.values())
        for index, (path, rel, safe_rel, renamed) in enumerate(path_plan):
            safe_rel_str = safe_rel.as_posix()
            suffix = path.suffix.lower()
            manual: list[dict[str, Any]]
            forbidden = _forbidden_binary_type(path)
            if forbidden is not None and suffix not in _IMAGE_SUFFIXES:
                raise SanitizationError(
                    f"Unsupported {forbidden} content in {rel}; extension cannot bypass policy"
                )
            if canonical_bundle and (
                rel.as_posix() == "workflow.py"
                or (rel.as_posix() == "manifest.json" and embedded_manifest)
            ):
                # Both files are deterministic derivatives of workflow.json.
                # Preserve them byte-for-byte when workflow data is unchanged;
                # a load-bearing transform reseals/regenerates them below.
                # A sidecar is only a derivative when workflow.json embeds the
                # manifest it repeats: otherwise the sidecar IS the manifest
                # and is scrubbed as text like any other file.
                output, manual = _read(path), []
                if rel.as_posix() == "manifest.json":
                    # The workflow loaded its embedded manifest and never read
                    # this sidecar: check it before its bytes are copied.
                    try:
                        text = output.decode("utf-8")
                    except UnicodeDecodeError as exc:
                        raise SanitizationError(
                            "Sanitization found manifest.json is not UTF-8"
                        ) from exc
                    _require_sidecar_manifest(text, verified_source, "Sanitization")
                handler = "utf8-text"
            elif suffix in _TEXT_SUFFIXES:
                output, manual = _scrub_text_file(
                    path,
                    rel.as_posix(),
                    scrubber,
                    redactions["text"],
                    kind=kind,
                    path_map=path_map,
                    known_paths=known_paths,
                )
                handler = "utf8-text"
            elif suffix in _IMAGE_SUFFIXES:
                output, manual = _scrub_image_file(
                    path,
                    rel.as_posix(),
                    redactions["images"],
                    preserve_stable_bytes=kind == "bundle",
                )
                handler = "image-ocr-redaction"
            else:
                raise SanitizationError(
                    f"Unsupported artifact type {rel}. Database, video, audio, "
                    "archive, encrypted, executable, and unknown files require a "
                    "deployment-specific sanitizer and remain local."
                )
            _write(staging / safe_rel, output)
            source_hash = _sha256_file(path)
            derivative_hash = _sha256_bytes(output)
            changed = renamed or source_hash != derivative_hash
            # A bundle is executable input. Unless a future versioned bundle
            # schema explicitly classifies non-runtime metadata, every file is
            # load-bearing and any byte/path change invalidates semantics.
            # Approval recomputes this from the files
            # (``_require_recorded_semantics``).
            if changed:
                semantics = _execution_semantics(kind, True)
            entries.append(
                {
                    "index": index,
                    "source_path_sha256": _sha256_bytes(rel.as_posix().encode("utf-8")),
                    "path": safe_rel_str,
                    "handler": handler,
                    "source_sha256": source_hash,
                    "derivative_sha256": derivative_hash,
                    "changed": changed,
                    "renamed": renamed,
                    "manual_redactions": manual,
                    "verification": "stable-second-pass",
                }
            )
        if canonical_bundle and semantics == "not-preserved":
            _reseal_sanitized_bundle(staging, verified_source, source)
            for entry in entries:
                derivative = staging / entry["path"]
                entry["derivative_sha256"] = _sha256_file(derivative)
                entry["changed"] = entry["renamed"] or (
                    entry["source_sha256"] != entry["derivative_sha256"]
                )
        source_rows = [
            (str(path.relative_to(source)), _sha256_file(path)) for path in files
        ]
        derivative_rows = _tree_rows(staging)
        if transformation != current_transformation_identity(
            _canonical_hash(source_rows),
            kind,
            manual_overrides=redactions_file is not None,
        ):
            raise SanitizationError(
                "Source or sanitizer identity changed during transformation"
            )
        manifest: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "policy_version": POLICY_VERSION,
            "scrubber_version": _scrubber_version(),
            "transformation": transformation,
            "transformation_sha256": identity_sha256(transformation),
            "created_at": _utc_now(),
            "source_name_sha256": _sha256_bytes(source.name.encode("utf-8")),
            "kind": kind,
            "source_file_count": len(files),
            "processed_file_count": len(entries),
            "coverage_complete": len(files) == len(entries),
            "source_tree_sha256": _canonical_hash(source_rows),
            "derivative_tree_sha256": _canonical_hash(derivative_rows),
            "execution_semantics": semantics,
            # Privacy transformation stability is not runtime validation. A
            # separate challenge-bound operator attestation carries lint,
            # certification, and successful replay evidence for hosted runs.
            "runtime_semantics_validated": False,
            "trusted_boundary_required_at_runtime": True,
            "review_required": True,
            "residual_findings": [],
            "files": entries,
            "limitations": list(_LIMITATIONS),
        }
        _write_manifest(staging, manifest)
        if writer is not None:
            writer.finalize()
            sealed_set.unregister_writer(writer)
            writer = None
            os.rename(staging, destination)
        else:
            # Stage on the same filesystem and install atomically. shutil.move
            # would nest into an existing generation if another process won.
            os.rename(staging, destination)
        return manifest
    finally:
        if writer is not None:
            sealed_set.unregister_writer(writer)
        shutil.rmtree(staging_root, ignore_errors=True)


#: The fixed explanatory text of every sanitization manifest. Verification
#: requires exactly this list, so no other text rides along in it.
_LIMITATIONS: tuple[str, ...] = (
    "Automated OCR/NER scrubbing can miss contextual or non-textual PHI.",
    "Runtime observations can reintroduce PHI and remain subject to the execution boundary.",
    "Database, video, audio, archive, encrypted, executable, and unknown artifacts are unsupported.",
)
_MANIFEST_KEYS = frozenset(
    {
        "schema_version",
        "policy_version",
        "scrubber_version",
        "transformation",
        "transformation_sha256",
        "created_at",
        "source_name_sha256",
        "kind",
        "source_file_count",
        "processed_file_count",
        "coverage_complete",
        "source_tree_sha256",
        "derivative_tree_sha256",
        "execution_semantics",
        "runtime_semantics_validated",
        "trusted_boundary_required_at_runtime",
        "review_required",
        "residual_findings",
        "files",
        "limitations",
    }
)
#: Written by review (``updated_at``) and approval (``approval_verification``).
_OPTIONAL_MANIFEST_KEYS = frozenset({"updated_at", "approval_verification"})
_ENTRY_KEYS = frozenset(
    {
        "index",
        "source_path_sha256",
        "path",
        "handler",
        "source_sha256",
        "derivative_sha256",
        "changed",
        "renamed",
        "manual_redactions",
        "verification",
    }
)
_REDACTION_KEYS = {
    "text-literal": frozenset(
        {"type", "literal_sha256", "replacement_sha256", "matches"}
    ),
    "image-rectangle": frozenset({"type", "x", "y", "width", "height"}),
}
_APPROVAL_VERIFICATION_KEYS = frozenset(
    {"verified_at", "method", "file_count", "unresolved"}
)
_SHA256_HEX = re.compile(r"[0-9a-f]{64}")
_UTC_TIMESTAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?\+00:00"
)


def _is_count(value: Any) -> bool:
    """A non-negative JSON integer; ``true`` is not ``1``."""
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _is_sha256(value: Any) -> bool:
    return isinstance(value, str) and bool(_SHA256_HEX.fullmatch(value))


def _is_utc_timestamp(value: Any) -> bool:
    return isinstance(value, str) and bool(_UTC_TIMESTAMP.fullmatch(value))


def _valid_redaction(item: Any) -> bool:
    if not isinstance(item, dict):
        return False
    keys = _REDACTION_KEYS.get(item.get("type"))  # type: ignore[arg-type]
    if keys is None:
        return False
    extra = set(item) - keys
    if extra - {"reviewer_added"} or not keys <= set(item):
        return False
    if "reviewer_added" in item and item["reviewer_added"] is not True:
        return False
    if item["type"] == "text-literal":
        return (
            _is_sha256(item["literal_sha256"])
            and _is_sha256(item["replacement_sha256"])
            and _is_count(item["matches"])
        )
    return all(_is_count(item[key]) for key in ("x", "y", "width", "height"))


def _valid_entry(entry: Any) -> bool:
    return (
        isinstance(entry, dict)
        and set(entry) == _ENTRY_KEYS
        and _is_count(entry["index"])
        and _is_plain_relative_path(entry["path"])
        and entry["handler"] in {"utf8-text", "image-ocr-redaction"}
        and all(
            _is_sha256(entry[key])
            for key in ("source_path_sha256", "source_sha256", "derivative_sha256")
        )
        and isinstance(entry["changed"], bool)
        and isinstance(entry["renamed"], bool)
        and isinstance(entry["manual_redactions"], list)
        and all(_valid_redaction(item) for item in entry["manual_redactions"])
        and entry["verification"] == "stable-second-pass"
    )


def _require_manifest_schema(manifest: dict[str, Any]) -> None:
    """Refuse a sanitization manifest unless every field is one the sanitizer
    writes, with the type and form it writes.

    The manifest leaves the machine in the approved archive. An unknown key,
    a free-text field or edited ``limitations`` could carry PHI past every
    scrubber, so nothing here is free text: values are hashes, counts,
    booleans, timestamps, fixed enumerations or the fixed ``_LIMITATIONS``.
    The ``transformation`` identity is pinned exactly by
    ``_require_current_transformation``. Errors never quote a value.
    """
    keys = set(manifest)
    if not _MANIFEST_KEYS <= keys or keys - _MANIFEST_KEYS - _OPTIONAL_MANIFEST_KEYS:
        raise SanitizationError(
            "Invalid sanitization manifest: unexpected or missing fields"
        )
    files = manifest["files"]
    verification = manifest.get("approval_verification", {})
    valid = (
        type(manifest["schema_version"]) is int
        and manifest["schema_version"] == SCHEMA_VERSION
        and manifest["policy_version"] == POLICY_VERSION
        and isinstance(manifest["scrubber_version"], str)
        and _is_sha256(manifest["transformation_sha256"])
        and _is_utc_timestamp(manifest["created_at"])
        and ("updated_at" not in manifest or _is_utc_timestamp(manifest["updated_at"]))
        and _is_sha256(manifest["source_name_sha256"])
        and manifest["kind"] in {"recording", "bundle"}
        and _is_count(manifest["source_file_count"])
        and _is_count(manifest["processed_file_count"])
        and isinstance(files, list)
        and manifest["processed_file_count"] == len(files)
        and manifest["coverage_complete"] is True
        and manifest["source_file_count"] == manifest["processed_file_count"]
        and _is_sha256(manifest["source_tree_sha256"])
        and _is_sha256(manifest["derivative_tree_sha256"])
        and manifest["execution_semantics"]
        in {"preserved", "requires-parameterization-validation", "not-preserved"}
        and manifest["runtime_semantics_validated"] is False
        and manifest["trusted_boundary_required_at_runtime"] is True
        and manifest["review_required"] is True
        and type(manifest["residual_findings"]) is list
        and manifest["residual_findings"] == []
        and type(manifest["limitations"]) is list
        and manifest["limitations"] == list(_LIMITATIONS)
        and all(_valid_entry(entry) for entry in files)
        # Each derivative path and each source file appears once: entries
        # sharing a path would collapse in the inventory set and write one
        # name twice into the archive.
        and len({entry["path"] for entry in files}) == len(files)
        and len({entry["source_path_sha256"] for entry in files}) == len(files)
        and (
            "approval_verification" not in manifest
            or (
                isinstance(verification, dict)
                and set(verification) == _APPROVAL_VERIFICATION_KEYS
                and _is_utc_timestamp(verification["verified_at"])
                and verification["method"] == "full-stable-rescan"
                and _is_count(verification["file_count"])
                and type(verification["unresolved"]) is int
                and verification["unresolved"] == 0
            )
        )
    )
    if not valid:
        raise SanitizationError(
            "Invalid sanitization manifest: a field is not in the sanitizer's form"
        )


def load_and_verify_derivative(destination: Path) -> dict[str, Any]:
    """Verify that every derivative file is inventoried and hash-stable."""
    destination = Path(destination)
    for path in destination.rglob("*"):
        if path.is_symlink():
            # The link's name is unvalidated and may itself be an identifier.
            raise SanitizationError("Derivative contains an unreviewed symlink")
    manifest_path = destination / MANIFEST_NAME
    if not artifacts.is_file(manifest_path):
        raise SanitizationError(f"No {MANIFEST_NAME} in {destination}")
    try:
        manifest = _load_json(_read_text(manifest_path))
    except json.JSONDecodeError as exc:
        raise SanitizationError(f"Invalid sanitization manifest: {exc}") from exc
    if not isinstance(manifest, dict):
        raise SanitizationError("Invalid sanitization manifest: not an object")
    if manifest.get("schema_version") != SCHEMA_VERSION:
        raise SanitizationError("Unsupported sanitization manifest version")
    _require_current_transformation(manifest)
    entries = manifest.get("files")
    if not isinstance(entries, list) or not manifest.get("coverage_complete"):
        raise SanitizationError("Sanitization coverage is incomplete")
    expected = {(entry["path"], entry["derivative_sha256"]) for entry in entries}
    actual = set(_tree_rows(destination))
    if actual != expected:
        raise SanitizationError("Derivative files changed or are not fully inventoried")
    if _canonical_hash(list(actual)) != manifest.get("derivative_tree_sha256"):
        raise SanitizationError("Derivative tree hash does not match its manifest")
    _require_manifest_schema(manifest)
    _require_current_transformation(manifest)
    return manifest


def approval_path(destination: Path) -> Path:
    return Path(destination) / APPROVAL_NAME


def _rescan_derivative(destination: Path) -> dict[str, Any]:
    return _rescan_derivative_members(destination)[0]


def _rescan_derivative_members(
    destination: Path,
) -> tuple[dict[str, Any], list[tuple[str, bytes]]]:
    with _sanitization_operation():
        return _rescan_derivative_impl(destination)


def _verified_members(
    destination: Path, manifest: dict[str, Any]
) -> list[tuple[str, bytes]]:
    """Each inventoried file's bytes, read exactly once and checked against
    its verified hash. The rescan inspects these buffers and the archive
    writes these same buffers, so no later read can swap content in."""
    members: list[tuple[str, bytes]] = []
    for entry in manifest["files"]:
        raw = _read(destination / entry["path"])
        if _sha256_bytes(raw) != entry["derivative_sha256"]:
            raise SanitizationError(
                "Derivative files changed after verification; approve again"
            )
        members.append((entry["path"], raw))
    return members


def _member_text(raw: bytes, rel: str) -> str:
    """A text file's buffer as text, with the newline translation of
    ``_read_text``. Sanitization and the approval rescan both read text
    through here, so NUL bytes or a binary signature are refused on either
    side: a BOM-less UTF-16 file is valid UTF-8 whose NULs split every
    word apart, so no text detector would read it."""
    if b"\x00" in raw or _binary_signature(raw[:512]) is not None:
        raise SanitizationError(f"Text artifact contains NUL/binary data: {rel}")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SanitizationError(f"Text artifact is not valid UTF-8: {rel}") from exc
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _embeds_manifest(raw: Optional[bytes]) -> bool:
    """Whether a ``workflow.json`` buffer carries its own manifest. Without
    one, ``Workflow.load`` reads ``manifest.json``, so that sidecar is
    original content, not a rendering of scrubbed workflow data."""
    from openadapt_flow import bundle_validation as _bv

    if raw is None:
        return False
    try:
        document = _bv.parse_bundle_json(raw)
    except Exception as exc:  # noqa: BLE001 - never echo bundle content
        raise SanitizationError("Cannot read the bundle's workflow.json") from exc
    return isinstance(document, dict) and document.get("manifest") is not None


def _require_workflow_is_buffer(workflow: Any, raw: Optional[bytes]) -> None:
    """Refuse unless ``workflow`` (loaded from disk, to verify its seal) is
    the workflow the rescanned ``workflow.json`` buffer holds.

    ``workflow.py`` and ``manifest.json`` are checked against renderings of
    the loaded workflow, so a ``workflow.json`` swapped in only for the load
    would otherwise vouch for archived bytes the scrubber never read."""
    from openadapt_flow import bundle_validation as _bv
    from openadapt_flow.ir import BundleManifest, Workflow

    if raw is None:
        raise SanitizationError("Approval rescan found no inventoried workflow.json")
    embedded: Any = None
    try:
        document = _bv.parse_bundle_json(raw)
        buffered = Workflow.model_validate(_bv.migrate_bundle_dict(document))
        embedded = document.get("manifest")
        if embedded is not None:
            buffered.manifest = BundleManifest.model_validate(embedded)
    except SanitizationError:
        raise
    except Exception as exc:  # noqa: BLE001 - never echo bundle content
        raise SanitizationError(
            "Approval rescan cannot read the inventoried workflow.json"
        ) from exc
    exclude = None if embedded is not None else {"manifest"}
    if not _json_equal(
        buffered.model_dump(mode="json", exclude=exclude),
        workflow.model_dump(mode="json", exclude=exclude),
    ):
        raise SanitizationError(
            "Approval rescan found workflow.json changed during verification"
        )


def _rescan_derivative_impl(
    destination: Path,
) -> tuple[dict[str, Any], list[tuple[str, bytes]]]:
    """Re-run every handler immediately before approval.

    This catches identifiers introduced through a reviewer-supplied replacement
    and proves that manual edits did not skip the automatic second-pass gate.
    It returns the verified manifest and the exact buffers it rescanned.
    """
    manifest = load_and_verify_derivative(destination)
    scrubber = privacy.get_scrubber()
    if scrubber is None:
        raise SanitizationError(
            "Cannot approve without the manifest's scrubbing capability"
        )
    members = _verified_members(destination, manifest)
    buffers = dict(members)
    # Generated names are checked against the frozen buffers the rescan reads
    # and the archive writes, never a second read of the record.
    generated = _verified_generated_paths(manifest["kind"], buffers.get)
    for entry in manifest["files"]:
        _require_outbound_path(entry["path"], manifest["kind"], scrubber, generated)
        suffix = PurePosixPath(entry["path"]).suffix.lower()
        if (entry["handler"] == "utf8-text" and suffix not in _TEXT_SUFFIXES) or (
            entry["handler"] == "image-ocr-redaction" and suffix != ".png"
        ):
            raise SanitizationError(
                "A derivative path's type does not match its verification handler"
            )
    known_paths = {entry["path"] for entry in manifest["files"]}
    bundle_workflow: Any = None
    for entry in manifest["files"]:
        path = destination / entry["path"]
        raw = buffers[entry["path"]]
        if entry["handler"] == "utf8-text":
            current_text = _member_text(raw, entry["path"])
            if manifest["kind"] == "bundle" and (
                entry["path"] == "workflow.py"
                or (
                    entry["path"] == "manifest.json"
                    and _embeds_manifest(buffers.get("workflow.json"))
                )
            ):
                from openadapt_flow.compiler.codegen import render_workflow_py
                from openadapt_flow.ir import Workflow

                if bundle_workflow is None:
                    bundle_workflow = Workflow.load(destination)
                    _require_workflow_is_buffer(
                        bundle_workflow, buffers.get("workflow.json")
                    )
                if entry["path"] == "workflow.py":
                    expected = render_workflow_py(bundle_workflow)
                    if current_text != expected:
                        raise SanitizationError(
                            "Approval rescan found workflow.py is not the "
                            "deterministic rendering of workflow.json"
                        )
                else:
                    _require_sidecar_manifest(
                        current_text, bundle_workflow, "Approval rescan"
                    )
                continue
            suffix = path.suffix.lower()
            _validate_structured_text(suffix, current_text, entry["path"])
            structured = _scrub_structured_text(
                current_text,
                suffix=suffix,
                scrubber=scrubber,
                redactions=[],
                rel=entry["path"],
                kind=manifest["kind"],
                path_map={},
                known_paths=known_paths,
            )
            if structured is not None:
                rescanned_text = structured[0]
            else:
                rescanned_text = scrubber.scrub_text(current_text)
            if rescanned_text != current_text:
                raise SanitizationError(
                    f"Approval rescan found a remaining identifier in {entry['path']}"
                )
        elif entry["handler"] == "image-ocr-redaction":
            if not _png_container_is_clean(raw):
                raise SanitizationError(
                    f"Approval rescan found {entry['path']} carries bytes "
                    "outside its pixels (metadata, unknown chunks or trailing data)"
                )
            rescanned_bytes = privacy.scrub_image_bytes(raw, force=True)
            if not _image_pixels_equal(rescanned_bytes, raw):
                raise SanitizationError(
                    f"Approval rescan found remaining image text in {entry['path']}"
                )
        else:
            raise SanitizationError(
                f"Approval has no verification handler for {entry['path']}"
            )
    _require_current_transformation(manifest)
    return manifest, members


def approved_archive_path(destination: Path) -> Path:
    destination = Path(destination)
    return destination.parent / f"{destination.name}.approved.zip"


def read_approved_archive(destination: Path) -> bytes:
    """The approved archive's bytes, decrypted in memory for a sealed
    derivative. These are the bytes the approval hashes and push uploads."""
    destination = Path(destination)
    raw = approved_archive_path(destination).read_bytes()
    if not sealed_set.is_sealed(destination):
        return raw
    if not crypto.is_encrypted(raw):
        raise SanitizationError(
            "The approved archive of an encrypted derivative is not encrypted"
        )
    try:
        return crypto.decrypt_bytes(raw, _derivative_key(destination), aad=_ARCHIVE_AAD)
    except crypto.CryptoError as exc:
        raise SanitizationError(f"Approved archive cannot be opened: {exc}") from exc


def _approved_members(
    manifest: dict[str, Any], members: list[tuple[str, bytes]]
) -> list[tuple[str, bytes]]:
    """The archive's members: the exact rescanned buffers of the inventory,
    and the root manifest regenerated from its validated fields (never its
    bytes on disk). Nothing else in the directory reaches the archive."""
    if [rel for rel, _ in members] != [entry["path"] for entry in manifest["files"]]:
        raise SanitizationError("Archive members do not match the inventory")
    for (_, data), entry in zip(members, manifest["files"]):
        if _sha256_bytes(data) != entry["derivative_sha256"]:
            raise SanitizationError(
                "Derivative files changed after verification; approve again"
            )
    _require_manifest_schema(manifest)
    outbound = [*members, (MANIFEST_NAME, _manifest_bytes(manifest))]
    return sorted(outbound, key=lambda member: Path(member[0]))


def _write_deterministic_archive(
    destination: Path,
    manifest: dict[str, Any],
    members: list[tuple[str, bytes]],
) -> bytes:
    """Freeze the reviewed bytes with stable names, order, metadata, and time.

    Only the rescanned inventory buffers and the regenerated root manifest
    are archived; nothing is read from disk here. The zip is built in
    memory. A sealed derivative's archive is encrypted before it is written;
    the approval hashes the zip bytes either way."""
    archive = approved_archive_path(destination)
    buffer = BytesIO()
    with zipfile.ZipFile(
        buffer, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9
    ) as zf:
        for rel, data in _approved_members(manifest, members):
            info = zipfile.ZipInfo(rel, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o100600 << 16
            info.create_system = 3
            zf.writestr(
                info,
                data,
                compress_type=zipfile.ZIP_DEFLATED,
                compresslevel=9,
            )
    data = buffer.getvalue()
    stored = data
    if sealed_set.is_sealed(destination):
        stored = crypto.encrypt_bytes(
            data, _derivative_key(destination), aad=_ARCHIVE_AAD
        )
    tmp = archive.with_suffix(".zip.tmp")
    tmp.write_bytes(stored)
    os.replace(tmp, archive)
    return data


def approve_derivative(
    destination: Path,
    *,
    source: Path,
    reviewer: str,
    automatic: bool = False,
) -> dict[str, Any]:
    """Approve the currently verified derivative and exact manifest hashes."""
    if not reviewer.strip():
        raise SanitizationError("Reviewer identity must not be empty")
    destination = Path(destination)
    manifest, members = _rescan_derivative_members(destination)
    inventory = _verify_original_source(Path(source), manifest)
    _require_recorded_semantics(inventory, manifest)
    if automatic and not manifest.get("coverage_complete"):
        raise SanitizationError("Automatic approval requires complete type coverage")
    existing_verification = manifest.get("approval_verification")
    try:
        load_valid_approval(destination)
        prior_approval_valid = True
    except SanitizationError:
        prior_approval_valid = False
    if not (
        prior_approval_valid
        and isinstance(existing_verification, dict)
        and existing_verification.get("method") == "full-stable-rescan"
        and existing_verification.get("file_count") == len(manifest["files"])
        and existing_verification.get("unresolved") == 0
        and isinstance(existing_verification.get("verified_at"), str)
    ):
        existing_verification = {
            "verified_at": _utc_now(),
            "method": "full-stable-rescan",
            "file_count": len(manifest["files"]),
            "unresolved": 0,
        }
        manifest["approval_verification"] = existing_verification
        _write_manifest(destination, manifest)
    archive_bytes = _write_deterministic_archive(destination, manifest, members)
    archive_hash = _sha256_bytes(archive_bytes)
    approval = {
        "schema_version": SCHEMA_VERSION,
        "approved_at": _utc_now(),
        "reviewer": reviewer.strip(),
        "automatic": automatic,
        "policy_version": manifest["policy_version"],
        "transformation_sha256": manifest["transformation_sha256"],
        "manifest_sha256": _manifest_hash(manifest),
        "derivative_tree_sha256": manifest["derivative_tree_sha256"],
        "approved_derivative_sha256": archive_hash,
        "approved_archive_size_bytes": len(archive_bytes),
        "verification": {
            "verified_at": existing_verification["verified_at"],
            "method": "full-stable-rescan",
            "source_tree_verified": True,
            "file_count": len(manifest["files"]),
            "unresolved": 0,
        },
    }
    _write(
        approval_path(destination),
        (json.dumps(approval, indent=2, sort_keys=True) + "\n").encode("utf-8"),
    )
    return approval


def load_valid_approval(destination: Path) -> dict[str, Any]:
    destination = Path(destination)
    manifest = load_and_verify_derivative(destination)
    path = approval_path(destination)
    if not artifacts.is_file(path):
        archive = approved_archive_path(destination)
        if archive.is_file():
            # The approval binds the archive's SHA-256, so `approve-sanitized`
            # never writes the approval into the archive it is hashing.
            # Extracting that archive therefore rebuilds the reviewed bytes
            # without the review.
            raise SanitizationError(
                f"{destination} has not been approved: {APPROVAL_NAME} is missing "
                f"even though {archive.name} is beside it. Extracting an approved "
                "archive does not restore its approval. Copy the reviewed "
                f"directory with its {APPROVAL_NAME}, or review and approve this "
                "copy here."
            )
        raise SanitizationError(
            f"{destination} has not been approved (no {APPROVAL_NAME}). Review it "
            "locally, then approve it."
        )
    try:
        approval = _load_json(_read_text(path))
    except json.JSONDecodeError as exc:
        raise SanitizationError(f"Invalid approval: {exc}") from exc
    if not isinstance(approval, dict):
        raise SanitizationError("Invalid approval: not an object")
    if approval.get("transformation_sha256") != manifest["transformation_sha256"]:
        raise SanitizationError("Approval is stale: transformation identity changed")
    if approval.get("manifest_sha256") != _manifest_hash(manifest):
        raise SanitizationError("Approval is stale: the sanitization manifest changed")
    if approval.get("derivative_tree_sha256") != manifest.get("derivative_tree_sha256"):
        raise SanitizationError("Approval is stale: the derivative content changed")
    archive = approved_archive_path(destination)
    if not archive.is_file():
        raise SanitizationError("Approved immutable archive is missing")
    archive_bytes = read_approved_archive(destination)
    if approval.get("approved_derivative_sha256") != _sha256_bytes(archive_bytes):
        raise SanitizationError("Approved immutable archive changed")
    if approval.get("approved_archive_size_bytes") != len(archive_bytes):
        raise SanitizationError("Approved immutable archive size changed")
    _require_current_transformation(manifest)
    return approval


def _policy_signature_message(envelope: dict[str, Any], key_id: str) -> str:
    """Canonicalize the policy-approval MAC input for one ingest envelope."""
    return json.dumps(
        [
            "openadapt.sanitization-policy/v1",
            envelope["artifact"]["kind"],
            envelope["artifact"]["sha256"],
            envelope["artifact"]["size_bytes"],
            envelope["artifact"]["execution_semantics"],
            envelope["artifact"]["runtime_semantics_validated"],
            envelope["artifact"]["trusted_boundary_required_at_runtime"],
            envelope["scrubber"]["name"],
            envelope["scrubber"]["version"],
            envelope["scrubber"]["policy"],
            sorted(envelope["coverage"]["media_types"]),
            envelope["approval"]["approved_at"],
            envelope["approval"]["approved_by"],
            key_id,
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    )


def _extract_approved_archive(archive: Path, destination: Path) -> None:
    """Extract an approved archive without trusting any member name."""
    root = Path(os.path.realpath(destination))
    try:
        handle = zipfile.ZipFile(archive)
    except (OSError, zipfile.BadZipFile) as exc:
        raise SanitizationError(f"Approved archive is unreadable: {exc}") from exc
    with handle as zf:
        for info in zf.infolist():
            # Never name a member in an error: its name is unvalidated and
            # may itself be an identifier. A symlink is refused before any
            # check on its name.
            if (info.external_attr >> 16) & 0o170000 == 0o120000:
                raise SanitizationError("Approved archive holds a symlink")
            name = info.filename
            rel = PurePosixPath(name)
            if (
                info.is_dir()
                or rel.is_absolute()
                or "\\" in name
                or not rel.parts
                or any(part in {"", ".", ".."} for part in rel.parts)
            ):
                raise SanitizationError("Approved archive holds an unsafe path")
            # Only the root approval is metadata; a nested file of that name
            # is inventoried content, archived like any other (_tree_rows).
            if rel == PurePosixPath(APPROVAL_NAME):
                raise SanitizationError(
                    "Approved archive must not carry its own approval"
                )
            target = root.joinpath(*rel.parts)
            if os.path.commonpath([str(root), str(target)]) != str(root):
                raise SanitizationError("Approved archive holds an unsafe path")
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info) as src, open(target, "wb") as dst:
                shutil.copyfileobj(src, dst)
            target.chmod(0o600)


def _approval_from_ingest_envelope(
    envelope: dict[str, Any], manifest: dict[str, Any]
) -> dict[str, Any]:
    """Rebuild the reviewer's approval record from the persisted envelope.

    A cloud deployment stores ``openadapt.sanitization/v1`` -- the public
    envelope that ``build_ingest_manifest`` derives from an approval -- and not
    the private approval file itself. Every field that carries authority
    (archive SHA-256, archive size, reviewer, approval time, method) comes from
    that stored envelope. The two tree hashes are functions of the extracted
    bytes, which the archive SHA-256 already binds, so they are recomputed here
    rather than transported.
    """
    if envelope.get("schema") != "openadapt.sanitization/v1":
        raise SanitizationError("Unsupported approval record schema")
    sections: dict[str, dict[str, Any]] = {}
    for section in ("artifact", "approval", "scrubber", "coverage"):
        value = envelope.get(section)
        if not isinstance(value, dict):
            raise SanitizationError(f"Ingest envelope has no {section} section")
        sections[section] = value
    artifact = sections["artifact"]
    approval = sections["approval"]
    scrubber = sections["scrubber"]
    coverage = sections["coverage"]
    if approval.get("status") != "approved":
        raise SanitizationError("Ingest envelope does not record an approval")
    method = approval.get("method")
    if method not in {"human", "policy"}:
        raise SanitizationError("Approval method must be human or policy")
    reviewer = str(approval.get("approved_by", "")).strip()
    if not reviewer:
        raise SanitizationError("Reviewer identity must not be empty")
    approved_at = approval.get("approved_at")
    if not isinstance(approved_at, str) or not approved_at.strip():
        raise SanitizationError("Approval time must not be empty")
    archive_sha256 = artifact.get("sha256")
    if not isinstance(archive_sha256, str) or not re.fullmatch(
        r"[a-f0-9]{64}", archive_sha256
    ):
        raise SanitizationError("Ingest envelope has no artifact SHA-256")
    if approval.get("artifact_sha256") != archive_sha256:
        raise SanitizationError("Approval is not bound to the envelope's artifact")
    size_bytes = artifact.get("size_bytes")
    if not isinstance(size_bytes, int) or isinstance(size_bytes, bool):
        raise SanitizationError("Ingest envelope has no artifact size")

    # Bind the envelope to this exact derivative, beyond the archive digest.
    if artifact.get("kind") != manifest["kind"]:
        raise SanitizationError("Ingest envelope describes a different artifact kind")
    if scrubber.get("policy") != manifest["policy_version"]:
        raise SanitizationError("Ingest envelope records a different policy version")
    if artifact.get("execution_semantics") != manifest["execution_semantics"]:
        raise SanitizationError("Ingest envelope records different execution semantics")
    if bool(coverage.get("complete")) != bool(manifest["coverage_complete"]):
        raise SanitizationError("Ingest envelope records different coverage")

    if method == "policy":
        _verify_policy_approval_signature(envelope)

    verification = manifest.get("approval_verification")
    if not (
        isinstance(verification, dict)
        and verification.get("method") == "full-stable-rescan"
        and verification.get("file_count") == len(manifest["files"])
        and verification.get("unresolved") == 0
        and isinstance(verification.get("verified_at"), str)
    ):
        raise SanitizationError(
            "Derivative carries no approval rescan; it was never approved"
        )
    return {
        "schema_version": SCHEMA_VERSION,
        "approved_at": approved_at,
        "reviewer": reviewer,
        "automatic": method == "policy",
        "policy_version": manifest["policy_version"],
        "transformation_sha256": manifest["transformation_sha256"],
        "manifest_sha256": _manifest_hash(manifest),
        "derivative_tree_sha256": manifest["derivative_tree_sha256"],
        "approved_derivative_sha256": archive_sha256,
        "approved_archive_size_bytes": size_bytes,
        "verification": {
            "verified_at": verification["verified_at"],
            "method": "full-stable-rescan",
            "source_tree_verified": True,
            "file_count": len(manifest["files"]),
            "unresolved": 0,
        },
    }


def _verify_policy_approval_signature(envelope: dict[str, Any]) -> None:
    """Check the MAC that an automatic approval must carry.

    The deployment that stored the envelope verified this MAC at ingest. The
    key is not present on every consumer, so the structural requirement is
    unconditional and the cryptographic check runs wherever the key is
    configured.
    """
    approval = envelope["approval"]
    key_id = approval.get("policy_key_id")
    signature = approval.get("policy_signature")
    if not isinstance(key_id, str) or not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9._:+-]{0,99}", key_id
    ):
        raise SanitizationError("A policy approval must carry a valid policy key id")
    if not isinstance(signature, str) or not re.fullmatch(r"[a-f0-9]{64}", signature):
        raise SanitizationError("A policy approval must carry its approval signature")
    local_key_id = os.environ.get(POLICY_KEY_ID_ENV, "").strip()
    encoded_key = os.environ.get(POLICY_KEY_ENV, "").strip()
    if not encoded_key:
        return
    if local_key_id != key_id:
        raise SanitizationError(
            f"A policy approval names key {key_id!r}, which {POLICY_KEY_ID_ENV} "
            "does not configure"
        )
    try:
        key = base64.b64decode(encoded_key, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise SanitizationError(f"{POLICY_KEY_ENV} must be base64") from exc
    expected = hmac.new(
        key,
        _policy_signature_message(envelope, key_id).encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(expected, signature):
        raise SanitizationError("The policy approval signature does not verify")


def materialize_approved_derivative(
    archive: Path,
    *,
    approval: Path,
    destination: Path,
    expected_archive_sha256: Optional[str] = None,
) -> dict[str, Any]:
    """Rebuild an approved derivative from its archive and its approval record.

    ``approve_derivative`` computes the approval over the archive's own bytes,
    so the archive cannot contain it. Unzipping the archive somewhere else
    therefore produces the reviewed bytes without the review, and ``compile``,
    ``validate-hosted``, and ``push`` correctly read that copy as unapproved.
    This carries the approval record beside the archive, restores the exact
    on-disk shape the gate expects, and then runs the unchanged
    ``load_valid_approval``.

    Nothing here approves anything. ``approval`` must already exist, as either
    the ``.openadapt-approval.json`` record or the
    ``openadapt.sanitization/v1`` ingest envelope a deployment persists, and it
    must match the extracted bytes. Pass ``expected_archive_sha256`` to pin the
    archive against a digest the caller trusts, independently of the record.
    """
    archive = Path(archive)
    record_path = Path(approval)
    destination = Path(destination)
    if not archive.is_file():
        raise SanitizationError(f"Approved archive is missing: {archive}")
    if not record_path.is_file():
        raise SanitizationError(f"Approval record is missing: {record_path}")
    if expected_archive_sha256 is not None:
        expected = expected_archive_sha256.strip().lower()
        if not re.fullmatch(r"[a-f0-9]{64}", expected):
            raise SanitizationError(
                "The expected sha256 must be 64 hexadecimal characters"
            )
        if _sha256_file(archive) != expected:
            raise SanitizationError(
                "The approved archive does not match the expected sha256"
            )
    try:
        record = json.loads(record_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SanitizationError(f"Invalid approval: {exc}") from exc
    if not isinstance(record, dict):
        raise SanitizationError("An approval record must be a JSON object")
    if destination.exists():
        if not destination.is_dir():
            raise SanitizationError(
                f"Materialization destination is not a directory: {destination}"
            )
        if any(destination.iterdir()):
            raise SanitizationError(
                f"Materialization destination is not empty: {destination}"
            )
    target_archive = approved_archive_path(destination)
    copied_archive = os.path.realpath(target_archive) != os.path.realpath(archive)
    if copied_archive and target_archive.exists():
        raise SanitizationError(
            f"An archive already sits beside the destination: {target_archive}"
        )
    destination.mkdir(parents=True, exist_ok=True)
    destination.chmod(0o700)
    try:
        _extract_approved_archive(archive, destination)
        if copied_archive:
            shutil.copyfile(archive, target_archive)
            target_archive.chmod(0o600)
        if "schema" in record:
            manifest = load_and_verify_derivative(destination)
            record = _approval_from_ingest_envelope(record, manifest)
        approval_path(destination).write_text(
            json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        approval_path(destination).chmod(0o600)
        return load_valid_approval(destination)
    except SanitizationError:
        approval_path(destination).unlink(missing_ok=True)
        if copied_archive:
            target_archive.unlink(missing_ok=True)
        raise


def build_ingest_manifest(destination: Path) -> dict[str, Any]:
    """Build the public ``openadapt.sanitization/v1`` cloud ingest envelope."""
    destination = Path(destination)
    local = load_and_verify_derivative(destination)
    approval = load_valid_approval(destination)
    media_types = sorted(
        {
            "image" if entry["handler"] == "image-ocr-redaction" else "text"
            for entry in local["files"]
        }
    )
    envelope: dict[str, Any] = {
        "schema": "openadapt.sanitization/v1",
        "artifact": {
            "kind": local["kind"],
            "sha256": approval["approved_derivative_sha256"],
            "size_bytes": approval["approved_archive_size_bytes"],
            "execution_semantics": local["execution_semantics"],
            "runtime_semantics_validated": local["runtime_semantics_validated"],
            "trusted_boundary_required_at_runtime": local[
                "trusted_boundary_required_at_runtime"
            ],
        },
        "scrubber": {
            "name": "openadapt-privacy",
            "version": local["scrubber_version"],
            "policy": local["policy_version"],
        },
        "coverage": {
            "complete": bool(local["coverage_complete"]),
            "media_types": media_types,
        },
        "findings": {"unresolved": len(local.get("residual_findings", []))},
        "approval": {
            "status": "approved",
            "method": "policy" if approval["automatic"] else "human",
            "artifact_sha256": approval["approved_derivative_sha256"],
            "approved_at": approval["approved_at"],
            "approved_by": approval["reviewer"],
        },
    }
    if approval["automatic"]:
        key_id = os.environ.get(POLICY_KEY_ID_ENV, "").strip()
        encoded_key = os.environ.get(POLICY_KEY_ENV, "").strip()
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:+-]{0,99}", key_id):
            raise SanitizationError(
                f"Automatic approval requires a valid {POLICY_KEY_ID_ENV}"
            )
        try:
            key = base64.b64decode(encoded_key, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise SanitizationError(
                f"Automatic approval requires a base64 {POLICY_KEY_ENV}"
            ) from exc
        if len(key) < 32:
            raise SanitizationError(
                f"Automatic approval requires {POLICY_KEY_ENV} to decode to at least 32 bytes"
            )
        envelope["approval"]["policy_key_id"] = key_id
        message = _policy_signature_message(envelope, key_id)
        envelope["approval"]["policy_signature"] = hmac.new(
            key, message.encode("utf-8"), hashlib.sha256
        ).hexdigest()
    return envelope


def _update_entry(destination: Path, rel: str, redaction: dict[str, Any]) -> None:
    manifest_path = destination / MANIFEST_NAME
    try:
        manifest = _load_json(_read_text(manifest_path))
    except (OSError, json.JSONDecodeError) as exc:
        raise SanitizationError(f"Cannot update sanitization manifest: {exc}") from exc
    entry = next((item for item in manifest["files"] if item["path"] == rel), None)
    if entry is None:
        raise SanitizationError(f"File is not in the derivative manifest: {rel}")
    path = destination / rel
    entry["derivative_sha256"] = _sha256_file(path)
    entry["changed"] = entry["renamed"] or (
        entry["source_sha256"] != entry["derivative_sha256"]
    )
    entry.setdefault("manual_redactions", []).append(redaction)
    manifest["derivative_tree_sha256"] = _canonical_hash(_tree_rows(destination))
    manifest["review_required"] = True
    manifest["updated_at"] = _utc_now()
    # The rule sanitization applies, so approval's recomputation agrees.
    manifest["execution_semantics"] = _execution_semantics(
        manifest["kind"], any(item["changed"] for item in manifest["files"])
    )
    manifest["runtime_semantics_validated"] = False
    manifest["trusted_boundary_required_at_runtime"] = True
    manifest.pop("approval_verification", None)
    sealed_set.unlink(approval_path(destination), missing_ok=True)
    approved_archive_path(destination).unlink(missing_ok=True)
    _write_manifest(destination, manifest)


def _authorized_review_path(
    destination: Path, rel: str, *, handler: str
) -> tuple[Path, dict[str, Any]]:
    """Authorize a reviewer-supplied path against the verified manifest first."""
    destination = Path(destination).resolve()
    manifest = load_and_verify_derivative(destination)
    entry = next(
        (
            item
            for item in manifest["files"]
            if item["path"] == rel and item["handler"] == handler
        ),
        None,
    )
    if entry is None:
        raise SanitizationError(f"File is not an authorized {handler} artifact: {rel}")
    path = (destination / entry["path"]).resolve()
    if destination not in path.parents or not artifacts.is_file(path):
        raise SanitizationError(f"Review path escapes the derivative: {rel}")
    return path, entry


def add_manual_text_redaction(
    destination: Path, rel: str, literal: str, replacement: str = "[REDACTED]"
) -> None:
    if not literal:
        raise SanitizationError("Manual text redaction cannot be empty")
    destination = Path(destination)
    path, _ = _authorized_review_path(destination, rel, handler="utf8-text")
    text = _read_text(path)
    count = text.count(literal)
    if count == 0:
        raise SanitizationError(f"Manual redaction text was not found in {rel}")
    _write(path, text.replace(literal, replacement).encode("utf-8"))
    _update_entry(
        destination,
        rel,
        {
            "type": "text-literal",
            "literal_sha256": _sha256_bytes(literal.encode("utf-8")),
            "replacement_sha256": _sha256_bytes(replacement.encode("utf-8")),
            "matches": count,
            "reviewer_added": True,
        },
    )


def add_manual_image_redaction(
    destination: Path, rel: str, *, x: int, y: int, width: int, height: int
) -> None:
    destination = Path(destination)
    path, _ = _authorized_review_path(destination, rel, handler="image-ocr-redaction")
    output, applied = _redact_image_rectangles(
        _read(path),
        [{"file": rel, "x": x, "y": y, "width": width, "height": height}],
        rel,
    )
    _write(path, output)
    redaction = dict(applied[0])
    redaction["reviewer_added"] = True
    _update_entry(destination, rel, redaction)


def render_review_html(source: Path, destination: Path, csrf_token: str) -> str:
    """Render a self-contained original-vs-sanitized review page."""
    source = Path(source)
    destination = Path(destination)
    manifest = load_and_verify_derivative(destination)
    originals = _source_files(source)
    source_rows = [
        (str(path.relative_to(source)), _sha256_file(path)) for path in originals
    ]
    if _canonical_hash(source_rows) != manifest.get("source_tree_sha256"):
        raise SanitizationError(
            "Original source changed after sanitization; create a new derivative before review"
        )
    sections: list[str] = []
    for entry in manifest["files"]:
        original = originals[int(entry["index"])]
        sanitized = destination / entry["path"]
        rel = html.escape(entry["path"])
        if entry["handler"] == "utf8-text":
            before = html.escape(_read_text(original)[:200_000])
            after = html.escape(_read_text(sanitized)[:200_000])
            preview = f"<div class='pair'><pre>{before}</pre><pre>{after}</pre></div>"
            form = f"""
              <form method='post' action='/redact-text'>
                <input type='hidden' name='csrf' value='{csrf_token}'>
                <input type='hidden' name='path' value='{rel}'>
                <input name='literal' required placeholder='Additional text to redact'>
                <input name='replacement' value='[REDACTED]'>
                <button>Add text redaction</button>
              </form>"""
        else:
            mime = mimetypes.guess_type(sanitized.name)[0] or "image/png"
            before = base64.b64encode(_read(original)).decode("ascii")
            after = base64.b64encode(_read(sanitized)).decode("ascii")
            preview = (
                "<div class='pair'>"
                f"<img src='data:{mime};base64,{before}' alt='original {rel}'>"
                f"<img src='data:image/png;base64,{after}' alt='sanitized {rel}'>"
                "</div>"
            )
            form = f"""
              <form method='post' action='/redact-image'>
                <input type='hidden' name='csrf' value='{csrf_token}'>
                <input type='hidden' name='path' value='{rel}'>
                <input name='x' type='number' min='0' required placeholder='x'>
                <input name='y' type='number' min='0' required placeholder='y'>
                <input name='width' type='number' min='1' required placeholder='width'>
                <input name='height' type='number' min='1' required placeholder='height'>
                <button>Add rectangle</button>
              </form>"""
        sections.append(f"<section><h2>{rel}</h2>{preview}{form}</section>")
    semantic = html.escape(str(manifest["execution_semantics"]))
    return f"""<!doctype html>
<html><head><meta charset='utf-8'><meta name='referrer' content='no-referrer'>
<meta http-equiv='Content-Security-Policy' content="default-src 'none'; img-src data:; style-src 'unsafe-inline'; form-action 'self'; base-uri 'none'">
<title>OpenAdapt local sanitization review</title><style>
body{{font:16px Georgia,serif;margin:2rem;background:#f4efe6;color:#18201d}}.pair{{display:grid;grid-template-columns:1fr 1fr;gap:1rem}}pre,img{{box-sizing:border-box;width:100%;max-height:28rem;overflow:auto;background:white;border:1px solid #9a8f7a;padding:1rem}}section{{margin:2rem 0;border-top:2px solid #18201d}}input,button{{margin:.4rem;padding:.55rem}}.warning{{background:#fff1c7;padding:1rem}}@media(max-width:800px){{.pair{{grid-template-columns:1fr}}}}
</style></head><body><h1>Local sanitized-artifact review</h1>
<p class='warning'>This page is served only on 127.0.0.1 and loads no remote assets. Automated scrubbing can miss contextual or non-textual PHI. Review every file. Execution semantics: <strong>{semantic}</strong>.</p>
<div class='pair'><strong>Original</strong><strong>Sanitized derivative</strong></div>
{"".join(sections)}
<form method='post' action='/approve'><input type='hidden' name='csrf' value='{csrf_token}'><input name='reviewer' required placeholder='Reviewer identity'><button>Approve exact derivative hash</button></form>
</body></html>"""


def _valid_review_host(value: Optional[str], port: int) -> bool:
    return value in {f"127.0.0.1:{port}", f"localhost:{port}"}


def _review_content_length(value: Optional[str]) -> int:
    if value is None:
        raise SanitizationError("Missing Content-Length")
    try:
        length = int(value)
    except ValueError as exc:
        raise SanitizationError("Invalid Content-Length") from exc
    if length < 0 or length > 1_000_000:
        raise SanitizationError("Review request length must be between 0 and 1000000")
    return length


def serve_review(
    source: Path,
    destination: Path,
    *,
    port: int = 0,
    open_browser: bool = True,
) -> str:
    """Serve the local reviewer until interrupted; return its loopback URL."""
    source = Path(source).resolve()
    destination = Path(destination).resolve()
    token = secrets.token_urlsafe(24)

    class Handler(BaseHTTPRequestHandler):
        def _send(self, status: int, body: str) -> None:
            encoded = body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(encoded)

        def do_GET(self) -> None:  # noqa: N802
            if not _valid_review_host(
                self.headers.get("Host"), int(getattr(self.server, "server_port"))
            ):
                self._send(421, "Invalid loopback Host header")
                return
            if self.path != "/":
                self._send(404, "Not found")
                return
            self._send(200, render_review_html(source, destination, token))

        def do_POST(self) -> None:  # noqa: N802
            try:
                if not _valid_review_host(
                    self.headers.get("Host"), int(getattr(self.server, "server_port"))
                ):
                    self._send(421, "Invalid loopback Host header")
                    return
                length = _review_content_length(self.headers.get("Content-Length"))
                form = {
                    key: values[-1]
                    for key, values in parse_qs(
                        self.rfile.read(length).decode("utf-8")
                    ).items()
                }
                if not secrets.compare_digest(form.get("csrf", ""), token):
                    self._send(403, "Invalid review token")
                    return
                if self.path == "/redact-text":
                    add_manual_text_redaction(
                        destination,
                        form["path"],
                        form["literal"],
                        form.get("replacement", "[REDACTED]"),
                    )
                elif self.path == "/redact-image":
                    add_manual_image_redaction(
                        destination,
                        form["path"],
                        x=int(form["x"]),
                        y=int(form["y"]),
                        width=int(form["width"]),
                        height=int(form["height"]),
                    )
                elif self.path == "/approve":
                    approve_derivative(
                        destination, source=source, reviewer=form["reviewer"]
                    )
                else:
                    self._send(404, "Not found")
                    return
                self.send_response(303)
                self.send_header("Location", "/")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
            except (KeyError, ValueError, SanitizationError) as exc:
                self._send(400, html.escape(str(exc)))

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    url = f"http://127.0.0.1:{server.server_port}/"
    print(f"Local review viewer: {url}")
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return url
