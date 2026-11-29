"""Salted-hash identity TEMPLATE: verify the wrong-patient guard without
storing plaintext PHI in the compiled bundle.

The OCR identity band (:mod:`openadapt_flow.runtime.identity`) verifies a
click's target by comparing the recorded band text (a patient's name / DOB /
MRN row) against the live band. Storing that recorded band *verbatim* in
``workflow.json`` makes the bundle unencrypted PHI-at-rest (the PHI audit's
REM-2). This module removes the plaintext: the compiler stores a **structural,
salted-hashed template** of the band instead — per-token salted hashes (of the
squashed raw form and of the OCR-canonical form) plus non-identifying SHAPE
flags (length, has-digit, name-plausible, identifier-shaped, glyph-vulnerable,
generational). That is enough to re-run the *same* token-level match at replay
(coverage / uncovered-run / contradiction / suspect / glyph budgets) WITHOUT
ever persisting a readable identifier.

Fidelity: this is a mechanical port of :func:`identity.band_match` into
"key space" — every equality the plaintext matcher does on a canonical/raw
string is done here on that string's salted hash instead, and every SHAPE
predicate is precomputed into a flag at build time. The ONE thing a one-way
hash cannot reproduce is the near-miss *ratio/containment* contradiction
(``difflib`` similarity between the recorded and live canonical STRINGS), so
that sub-signal is dropped in template mode. It is replaced by the STRICTER,
shape-based contradiction rules the plaintext matcher already has (an unmatched
name-/identifier-shaped recorded token with an unexplained same-shape observed
token is a replacement), so template mode can only ever be *stricter* than the
plaintext matcher — it never turns a plaintext ``mismatch``/``abstain`` into a
``verified`` (the never-false-accept invariant is preserved; the cost is a few
extra false-aborts on genuinely OCR-mangled true rows, disclosed in
docs/phi_at_rest.md and cross-checked against the real corpus in
tests/test_identity_template.py).

Threat model (be honest): a salted hash of a LOW-ENTROPY identifier (a name, a
DOB) is brute-forceable by anyone who holds BOTH the bundle and the in-bundle
salt. This module therefore removes *plaintext* PHI (grep-visible,
human-readable, log-leakable, git-committable) — it is NOT a cryptographic
control. The real at-rest protection is bundle encryption with deployment-time
key management (docs/phi_at_rest.md, deferred). To raise the bar meaningfully
today, set ``OPENADAPT_FLOW_IDENTITY_SALT`` at compile AND replay: the salt is
then NOT written to the bundle, so the hashes are one-way to anyone without the
external secret.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
from collections import Counter
from typing import Callable, Iterable, Optional, Sequence

from openadapt_flow.identity_signals import (
    normalize_signal_text,
    parameterize_identity_text,
    signal_hash_key,
    supported_normalizer_sets,
)
from openadapt_flow.ir import (
    ConcatTemplate,
    IdentityCheck,
    IdentityTemplate,
    TokenTemplate,
)
from openadapt_flow.runtime import identity as _id

# Env var supplying an EXTERNAL salt (kept out of the bundle). When set at
# compile time the per-bundle salt is not persisted; replay must supply the
# same value or identity verification abstains (fail-safe).
IDENTITY_SALT_ENV = "OPENADAPT_FLOW_IDENTITY_SALT"

# Truncated digest width (hex chars). 16 hex = 64 bits: collision-free within a
# single short band, compact in the JSON artifact.
_DIGEST_HEX = 16

# v1 could erase punctuation from identifiers before hashing. Those hashes
# cannot be repaired or safely upgraded without the original plaintext.
_OCR_TEMPLATE_VERSION = 2
_PUNCTUATION_POLICY = "strict-lexeme-punctuation-v2"
_NOISE_TEMPLATE_VERSION = 0


def _salt_bytes(salt_hex: str) -> bytes:
    """Decode a stored/loaded salt (hex) to bytes; env salt overrides it."""
    external = os.environ.get(IDENTITY_SALT_ENV)
    if external:
        return external.encode("utf-8")
    try:
        return bytes.fromhex(salt_hex) if salt_hex else b""
    except ValueError:
        return salt_hex.encode("utf-8")


def _hash(salt: bytes, text: str) -> str:
    """Salted one-way key for a string (HMAC-SHA256, truncated hex)."""
    return hmac.new(salt, text.encode("utf-8"), hashlib.sha256).hexdigest()[
        :_DIGEST_HEX
    ]


def _signal_hash(salt: bytes, text: str) -> str:
    """Full-width HMAC for a signal that can authorize an action."""

    return hmac.new(salt, text.encode("utf-8"), hashlib.sha256).hexdigest()


def salted_digest(salt_hex: str, text: str) -> str:
    """Full salted digest of ``text`` under a stored salt (the env salt wins),
    for identity evidence that is compared whole rather than per token."""

    return _signal_hash(_salt_bytes(salt_hex), text)


def new_salt_hex() -> str:
    """Fresh per-bundle salt (hex). Empty when an external env salt is set, so
    the bundle stores no salt and the hashes are one-way without the secret."""
    if os.environ.get(IDENTITY_SALT_ENV):
        return ""
    return os.urandom(16).hex()


# ---------------------------------------------------------------------------
# Build (compile time — has plaintext, emits hashes)
# ---------------------------------------------------------------------------


def _token_template(
    salt: bytes,
    squashed: str,
    bearing: Optional[bool] = None,
    label: Optional[bool] = None,
) -> TokenTemplate:
    return TokenTemplate(
        bearing=bearing,
        label=label,
        c=_hash(salt, _id.ocr_canonical(squashed)),
        r=_hash(salt, squashed),
        n=len(squashed),
        alpha=_id._alpha_dominated(squashed),
        name=_id._name_plausible(squashed),
        digit=_id._has_digit(squashed),
        idsh=_id._is_identifier_shaped(squashed),
        glyph=_id._is_glyph_vulnerable_identifier(squashed),
        gen=_id._is_generational_suffix(squashed),
    )


def _parameterize_structured(
    text: str,
    values: dict[str, str],
    *,
    names: Optional[list[str]] = None,
    case_sensitive: bool = False,
) -> tuple[str, list[str]]:
    """Replace exact structured parameter values with non-PHI sentinels.

    Structured DOM/a11y identity is exact evidence, so unlike OCR bands it
    needs no fuzzy matching.  Longer values are replaced first to avoid a
    shorter parameter claiming a substring of another.  The resulting string
    is only an intermediate input to the salted hash; it is never persisted.
    """
    return parameterize_identity_text(
        text,
        values,
        names=names,
        minimum_chars=_id.MIN_PARAM_CHARS,
        case_sensitive=case_sensitive,
    )


def _add_signal_hashes(
    tmpl: IdentityTemplate,
    *,
    source: str,
    text: str,
    param_examples: dict[str, str],
    names: Optional[list[str]] = None,
) -> list[str]:
    """Persist strict full-source hashes for every explicit comparison mode."""

    parameterized, used = _parameterize_structured(
        text,
        param_examples,
        names=names,
    )
    salt = _salt_bytes(tmpl.salt)
    tmpl.signal_hashes[signal_hash_key(source, "exact")] = _signal_hash(
        salt, parameterized
    )
    for normalizers in supported_normalizer_sets():
        key = signal_hash_key(source, "normalized", normalizers)
        tmpl.signal_hashes[key] = _signal_hash(
            salt,
            normalize_signal_text(parameterized, normalizers),
        )
    return used


def qualified_signal_hash(
    tmpl: IdentityTemplate,
    *,
    source: str,
    match: str,
    normalizers: Iterable[object],
    extract_pattern: str,
    recorded_value: str,
    param_examples: dict[str, str],
    parameter_names: list[str],
) -> tuple[str, str, list[str]]:
    """Build one PHI-free hash for an operator-selected identity field.

    ``recorded_value`` exists only in the caller's local qualification process.
    The returned key and HMAC contain neither that value nor the extractor
    itself; callers persist only those two strings after verifying every named
    workflow parameter was bound.
    """

    parameterized, used = _parameterize_structured(
        recorded_value,
        param_examples,
        names=parameter_names,
    )
    if match == "normalized":
        parameterized = normalize_signal_text(parameterized, normalizers)
    key = signal_hash_key(
        source,
        match,
        normalizers,
        extract_pattern=extract_pattern,
        parameter_names=parameter_names,
    )
    return key, _signal_hash(_salt_bytes(tmpl.salt), parameterized), used


def _populate_band(
    tmpl: IdentityTemplate,
    words: list[str],
    raw_words: list[str],
    band_len: int,
    *,
    extra_generic: frozenset[str] = frozenset(),
) -> None:
    """Hash one declared representation; no source text is retained."""
    salt = _salt_bytes(tmpl.salt)
    tmpl.band_len = band_len
    if len(raw_words) != len(words):
        raise ValueError("raw and comparison tokens must remain paired")
    tmpl.tokens = [
        _token_template(
            salt,
            token,
            _id.identity_bearing(raw, token, extra_generic=extra_generic)
            and not _id._is_clipped_placeholder_at(raw_words, words, idx),
            _id.generic_label_role(raw, token),
        )
        for idx, (raw, token) in enumerate(zip(raw_words, words))
    ]
    tmpl.sibling_generic_hashes = (
        sorted(_hash(salt, word) for word in extra_generic) if extra_generic else []
    )
    tmpl.punctuation_policy = _PUNCTUATION_POLICY
    tmpl.punctuation_indices = [
        i for i, t in enumerate(words) if _id._punctuation_token(t)
    ]
    tmpl.standalone_punctuation_indices = [
        i for i, t in enumerate(words) if _id._standalone_punctuation(t)
    ]
    tmpl.punctuation_body_keys = {
        i: _hash(salt, _id.ocr_canonical("".join(ch for ch in t if ch.isalnum())))
        for i, t in enumerate(words)
        if _id._punctuation_token(t) and not _id._has_digit(t)
    }
    for i in range(len(words)):
        for size in (2, 3, 4):
            if i + size > len(words):
                break
            raw = "".join(words[i : i + size])
            canonical = _id.ocr_canonical(raw)
            if len(canonical) < _id.MIN_BLOCK:
                continue
            tmpl.concats.append(
                ConcatTemplate(
                    i=i,
                    size=size,
                    c=_hash(salt, canonical),
                    r=_hash(salt, raw),
                    digit=_id._has_digit(raw),
                    name=_id._name_plausible(raw),
                    n=len(canonical),
                )
            )
    tmpl.rests_on_confusable_identifier = any(t.glyph for t in tmpl.tokens)


def _noise_template(
    text: str,
    salt_hex: str,
    *,
    extra_generic: frozenset[str] = frozenset(),
) -> IdentityTemplate:
    # Schema0 is deliberately rejected by all positive OCR-template APIs.
    noise = IdentityTemplate(schema_version=_NOISE_TEMPLATE_VERSION, salt=salt_hex)
    raw_words = [t for t in text.split() if _id.squash(t)]
    words = [_id.squash(t) for t in raw_words]
    _populate_band(
        noise, words, raw_words, len(_id.squash(text)), extra_generic=extra_generic
    )
    return noise


def _punctuation_metadata_complete(tmpl: IdentityTemplate) -> bool:
    if tmpl.punctuation_policy != _PUNCTUATION_POLICY:
        return False
    salt = _salt_bytes(tmpl.salt)
    label_keys = {_hash(salt, word) for word in _id._LABEL_CANON}
    for i, token in enumerate(tmpl.tokens):
        if type(token.label) is not bool or (
            token.bearing is not None and type(token.bearing) is not bool
        ):
            return False
        if (
            token.c in label_keys
            and not token.digit
            and (token.label is not True or token.bearing is True)
        ):
            return False
        if token.label and (
            token.digit
            or token.bearing is True
            or (
                token.c not in label_keys
                and tmpl.punctuation_body_keys.get(i) not in label_keys
            )
        ):
            return False
    indices = tmpl.punctuation_indices
    if (
        len(indices) != len(set(indices))
        or any(i < 0 or i >= len(tmpl.tokens) for i in indices)
        or any(i not in indices for i in tmpl.standalone_punctuation_indices)
    ):
        return False
    required = {i for i in indices if not tmpl.tokens[i].digit}
    return set(tmpl.punctuation_body_keys) == required and all(
        isinstance(key, str) and re.fullmatch(r"[0-9a-f]{16}", key) is not None
        for key in tmpl.punctuation_body_keys.values()
    )


def _strict_template_ready(tmpl: IdentityTemplate) -> bool:
    return (
        tmpl.schema_version == _OCR_TEMPLATE_VERSION
        and _punctuation_metadata_complete(tmpl)
    )


def _template_punctuation_agrees(tmpl: IdentityTemplate, obs: list[str]) -> bool:
    if not _punctuation_metadata_complete(tmpl):
        return False
    salt = _salt_bytes(tmpl.salt)
    keys = [token.c for token in tmpl.tokens]
    body_keys = [tmpl.punctuation_body_keys.get(i, key) for i, key in enumerate(keys)]
    static_generic_keys = {_hash(salt, word) for word in _id._GENERIC_IDENTITY_CANON}
    expected = _id._punctuation_signature(
        keys,
        body_keys,
        [token.digit for token in tmpl.tokens],
        tmpl.punctuation_indices,
        tmpl.standalone_punctuation_indices,
        [
            token.alpha
            and token.name
            and token.n >= _id.ID_CARRY_NAME_MIN
            and token.c not in static_generic_keys
            for token in tmpl.tokens
        ],
        [token.label is True for token in tmpl.tokens],
    )
    observed = _id._punctuation_signature(
        [_hash(salt, _id.ocr_canonical(t)) for t in obs],
        [
            _hash(salt, _id.ocr_canonical("".join(ch for ch in t if ch.isalnum())))
            for t in obs
        ],
        [_id._has_digit(t) for t in obs],
        [i for i, t in enumerate(obs) if _id._punctuation_token(t)],
        [i for i, t in enumerate(obs) if _id._standalone_punctuation(t)],
        [_id._is_discriminative_name(t) for t in obs],
        [_id.generic_label_role(t, t) for t in obs],
    )
    return expected is not None and expected == observed


def build_identity_template(
    context_text: Optional[str],
    *,
    structured_identity: Optional[str] = None,
    param_examples: Optional[dict[str, str]] = None,
    salt_hex: Optional[str] = None,
    record_key: Optional[str] = None,
    structured_row: Optional[bool] = None,
    structured_ambiguous: bool = False,
    sibling_rows: Sequence[str] = (),
    extra_generic: frozenset[str] = frozenset(),
) -> Optional[IdentityTemplate]:
    """Build a PHI-free identity template from the recorded plaintext band.

    Args:
        context_text: The recorded OCR context band (plaintext, compile-time
            only). May be None (no OCR band — e.g. structured-only anchors).
        structured_identity: Recorded structured (DOM/a11y) identity string,
            hashed into the template for the exact-match structured tier.
        param_examples: ``workflow.params`` (param name -> demo value), used to
            mark which band tokens were a parameter value (param-mode re-anchor).
        salt_hex: Reuse an existing per-bundle salt; a fresh one otherwise.
        record_key: The stable record id of the target's row at record time
            (``IdentityCandidatesBackend``). Hashed in only when the
            structured identity embeds no parameter: a parameterized row is a
            different record on every run, so the demonstrated id is not the
            run's.
        structured_row: Whether the structured identity came from a record
            row at teach time (None: unknown).
        structured_ambiguous: Teach time saw a look-alike row no record id
            separated.

    Returns:
        An :class:`IdentityTemplate`, or None when there is neither a usable
        band nor a structured identity (nothing to protect / verify).
    """
    param_examples = param_examples or {}
    salt_hex = salt_hex if salt_hex is not None else new_salt_hex()
    salt = _salt_bytes(salt_hex)

    tmpl = IdentityTemplate(schema_version=_OCR_TEMPLATE_VERSION, salt=salt_hex)

    if structured_identity:
        structured_form, structured_params = _parameterize_structured(
            structured_identity, param_examples
        )
        tmpl.structured = _hash(salt, _id.normalize_structured(structured_form))
        tmpl.structured_params = structured_params
        _add_signal_hashes(
            tmpl,
            source="structured",
            text=structured_identity,
            param_examples=param_examples,
            names=structured_params,
        )
        if record_key and not structured_params:
            tmpl.record_key = record_key_hash(salt, record_key)
        tmpl.structured_row = structured_row
        tmpl.teach_ambiguous = bool(structured_ambiguous)

    # Mirror the compiler's context_from_lines gate: a band shorter than
    # MIN_CONTEXT_CHARS is too generic to discriminate and is never stored (any
    # sibling row sharing the generic columns would otherwise verify).
    if context_text:
        context_text = _id.strip_param_caret(context_text, param_examples)
    if (
        context_text
        and len(_id.comparison_squash(context_text)) >= _id.MIN_CONTEXT_CHARS
    ):
        context_names = _id.embedded_params(context_text, param_examples)
        tmpl.context_params = _add_signal_hashes(
            tmpl,
            source="captured_context",
            text=context_text,
            param_examples=param_examples,
            names=context_names,
        )
        merged_generic = extra_generic | _id.derive_sibling_chrome_words(sibling_rows)
        squashed_tokens = _id.tokenize(context_text)
        raw_tokens = [t for t in context_text.split() if _id.comparison_squash(t)]
        _populate_band(
            tmpl,
            squashed_tokens,
            raw_tokens,
            len(_id.comparison_squash(context_text)),
            extra_generic=merged_generic,
        )
        # Which tokens were a parameter's demonstrated value (param re-anchor).
        # Use the plaintext matcher's whole-value embedding decision first.
        # A token shared with a longer parameter is not enough to make that
        # parameter part of the band (for example ``OpenAdapt`` as a first
        # name and inside ``openadapt@example.invalid``). Marking both would
        # require the unrelated full value during replay and create a false
        # identity halt, diverging from ``verify_target_identity``.
        tmpl.param_token_indices = _id.parameter_token_ownership(
            context_text, param_examples
        )
        tmpl.rests_on_confusable_identifier = any(t.glyph for t in tmpl.tokens)
        # Keep the classification-only representation separate. No parameter
        # ownership is guessed or transferred into its lossy token space.
        if not param_examples:
            tmpl.ocr_noise = _noise_template(
                context_text, tmpl.salt, extra_generic=merged_generic
            )

    if not tmpl.tokens and not tmpl.structured:
        return None
    return tmpl


# ---------------------------------------------------------------------------
# Match (replay time — has observed plaintext + recorded hashes)
# ---------------------------------------------------------------------------


def record_key_hash(salt: bytes, record_key: str) -> str:
    """Full-width salted hash of a row's stable record id."""

    return _signal_hash(salt, "record_key|" + record_key)


def record_key_matches(tmpl: IdentityTemplate, live_key: Optional[str]) -> bool:
    """Whether a live row's record id is the one the template recorded."""

    if tmpl.record_key is None or not live_key:
        return False
    return hmac.compare_digest(
        tmpl.record_key, record_key_hash(_salt_bytes(tmpl.salt), live_key)
    )


def _keyfn(salt: bytes):
    def canon(squashed: str) -> str:
        return _hash(salt, _id.ocr_canonical(squashed))

    def raw(squashed: str) -> str:
        return _hash(salt, squashed)

    return canon, raw


_MAX_JOIN_TOKENS = 10


def _collapse_joined_spans(
    obs: list[str], joined_spans: list[tuple[int, int]]
) -> list[str]:
    """Collapse exact hash-matched multi-token joins for punctuation comparison.

    OCR frequently glues a multi-word banner into one token at 100% light theme
    (e.g. ``'Activerecord:AdaLovelaceMRN36428'``) and splits the exact same
    characters across 2-6 tokens in dark mode, scaled, or JPEG frames. Because
    ``comparison_squash`` preserves punctuation verbatim, collapsing only exact
    hash-matched spans that contain no standalone punctuation keeps every
    character and separator witness intact without relaxing punctuation safety.
    """
    if not joined_spans:
        return obs
    by_start: dict[int, int] = {}
    for start, end in sorted(joined_spans):
        if start < end and not any(
            start < prev_end and end > prev_start
            for prev_start, prev_end in by_start.items()
        ):
            by_start[start] = end
    out: list[str] = []
    idx = 0
    while idx < len(obs):
        span_end = by_start.get(idx)
        if span_end is not None:
            out.append("".join(obs[idx:span_end]))
            idx = span_end
        else:
            out.append(obs[idx])
            idx += 1
    return out


def _match_tokens_template(
    tmpl: IdentityTemplate,
    salt: bytes,
    obs: list[str],
    *,
    joined_spans: Optional[list[tuple[int, int]]] = None,
) -> tuple[list[bool], list[bool], list[bool], list[bool], list[bool]]:
    """Key-space port of :func:`identity._match_tokens`.

    Recorded canonical/raw are salted hashes on the template; observed tokens
    are hashed with the same salt so equality is hash equality. Returns
    ``(matched, explained, raw_matched, suspect_evidence, glyph_ambiguous_id)``.
    """
    canon, raw = _keyfn(salt)
    toks = tmpl.tokens
    obs_c = [canon(o) for o in obs]
    obs_r = [raw(o) for o in obs]
    ne, no = len(toks), len(obs)
    matched = [False] * ne
    explained = [False] * no
    raw_matched = [False] * ne
    suspect_evidence = [False] * ne
    glyph_ambiguous_id = [False] * ne

    def mark(i: int, obs_raw_key: str, obs_squashed: str) -> None:
        matched[i] = True
        if toks[i].r == obs_raw_key:
            raw_matched[i] = True
        elif _suspicious_pair_flags(
            toks[i].digit, toks[i].name, toks[i].n, obs_squashed
        ):
            suspect_evidence[i] = True

    # single-token equivalence; a digit-bearing recorded token takes one
    # observed copy of its own (parity with identity._match_tokens).
    digit_used: set[int] = set()
    for i, t in enumerate(toks):
        if not t.digit:
            continue
        for j in range(no):
            if t.r == obs_r[j] and j not in digit_used:
                mark(i, obs_r[j], obs[j])
                explained[j] = True
                digit_used.add(j)
                break
    for i, t in enumerate(toks):
        if t.digit and matched[i]:
            continue
        for j in range(no):
            if t.c != obs_c[j] or (t.digit and j in digit_used):
                continue
            if (
                not t.digit
                and _id._has_digit(obs[j])
                and not _id._alpha_dominated(obs[j])
            ):
                continue
            mark(i, obs_r[j], obs[j])
            explained[j] = True
            if t.digit:
                digit_used.add(j)
                break

    # split: consecutive recorded tokens -> one observed token
    digit_glued: set[int] = set()
    for ct in tmpl.concats:
        if all(matched[ct.i : ct.i + ct.size]):
            continue
        window = toks[ct.i : ct.i + ct.size]
        glued = any(a.digit and b.digit for a, b in zip(window, window[1:]))
        for j in range(no):
            if obs_c[j] == ct.c:
                rawok = ct.r == obs_r[j]
                for m in range(ct.i, ct.i + ct.size):
                    if glued:
                        digit_glued.add(m)
                    matched[m] = True
                    if rawok:
                        raw_matched[m] = True
                    elif _suspicious_pair_flags(ct.digit, ct.name, ct.n, obs[j]):
                        suspect_evidence[m] = True
                explained[j] = True

    # join: one recorded token -> consecutive observed tokens
    for i, t in enumerate(toks):
        if matched[i] or t.n < _id.MIN_BLOCK:
            continue
        done = False
        for j in range(no):
            max_size = min(no - j, _MAX_JOIN_TOKENS)
            for size in range(2, max_size + 1):
                concat_raw = "".join(obs[j : j + size])
                if canon(concat_raw) == t.c:
                    mark(i, raw(concat_raw), concat_raw)
                    if _id._glues_digits(obs[j : j + size]):
                        digit_glued.add(i)
                    if joined_spans is not None and not any(
                        _id._standalone_punctuation(o) for o in obs[j : j + size]
                    ):
                        joined_spans.append((j, j + size))
                    for m in range(j, j + size):
                        explained[m] = True
                    done = True
                    break
            if done:
                break

    # Clipped static UI placeholder labels (e.g. "Middle Name" -> "Middle Ne"
    # or "Middle Na", or "Middle Na" -> "Middle Ne" inside a narrow input box).
    # Strictly limited to purely alphabetic static UI vocabulary words and
    # their clipped fragments (never digits, IDs, or patient names) when >= 75%
    # of the other static tokens in the band matched verbatim.
    static_indices = [
        k
        for k, tk in enumerate(toks)
        if tk.label is True and tk.bearing is False and not tk.digit
    ]
    label_by_raw: Optional[dict[str, str]] = None
    label_by_canon: Optional[dict[str, str]] = None
    frag_by_raw: Optional[dict[str, str]] = None
    frag_by_canon: Optional[dict[str, str]] = None
    for i, t in enumerate(toks):
        if matched[i] or t.bearing is not False or t.digit or t.n < 2:
            continue
        other_static = [k for k in static_indices if k != i]
        if (
            len(other_static) < 2
            or sum(1 for k in other_static if raw_matched[k]) / len(other_static) < 0.75
        ):
            continue
        label_word: Optional[str] = None
        if t.label is True and t.n >= 4:
            if label_by_raw is None or label_by_canon is None:
                alpha_labels = [
                    w for w in _id._LABEL_WORDS if len(w) >= 4 and w.isalpha()
                ]
                label_by_raw = {raw(w): w for w in alpha_labels}
                label_by_canon = {canon(w): w for w in alpha_labels}
            label_word = label_by_raw.get(t.r) or label_by_canon.get(t.c)
        elif i > 0 and toks[i - 1].label is True and not toks[i - 1].digit:
            if frag_by_raw is None or frag_by_canon is None:
                frag_by_raw = {}
                frag_by_canon = {}
                for word in _id._CLIPPABLE_LABEL_SUFFIXES:
                    for f in _id._clipped_label_fragments(word):
                        frag_by_raw.setdefault(raw(f), word)
                        frag_by_canon.setdefault(canon(f), word)
            label_word = frag_by_raw.get(t.r) or frag_by_canon.get(t.c)
        if label_word is None:
            continue
        for j, obs_tok in enumerate(obs):
            if explained[j]:
                continue
            if obs_tok == label_word or _id._is_clipped_label_fragment(
                label_word, obs_tok
            ):
                matched[i] = True
                raw_matched[i] = True
                explained[j] = True
                break

    # Unified glyph-vulnerable-identifier flag (raw match + recorded glyph shape)
    for i, t in enumerate(toks):
        if raw_matched[i] and t.glyph:
            glyph_ambiguous_id[i] = True
        if i in digit_glued:
            glyph_ambiguous_id[i] = True
    return matched, explained, raw_matched, suspect_evidence, glyph_ambiguous_id


def _suspicious_pair_flags(
    exp_has_digit: bool, exp_name_plausible: bool, exp_len: int, observed_squashed: str
) -> bool:
    """Shape-only port of :func:`identity._suspicious_pair` (recorded side is
    known only by flags; observed side is plaintext)."""
    if exp_has_digit:
        return True
    return (
        exp_len >= _id.MIN_BLOCK
        and exp_name_plausible
        and _id._name_plausible(observed_squashed)
    )


def _contradicted_template(
    tmpl: IdentityTemplate,
    obs: list[str],
    matched: list[bool],
    explained: list[bool],
) -> list[bool]:
    """Shape-based port of :func:`identity._contradicted`.

    Drops the ratio/containment near-miss (needs recorded plaintext) and keeps
    the STRICTER shape rules: generational suffix, alphabetic replacement, and
    — added for identity parity — identifier replacement. Any residual the
    dropped fuzzy tier would have caught is caught here as a replacement or, in
    :func:`_band_match_template`, as an absent-name/uncovered-run failure.
    """
    toks = tmpl.tokens
    contradicted = [False] * len(toks)
    unexplained_alpha = any(
        not explained[j] and len(o) >= 2 and _id._alpha_dominated(o)
        for j, o in enumerate(obs)
    )
    unexplained_ident = any(
        not explained[j] and _id._is_identifier_shaped(o) for j, o in enumerate(obs)
    )
    obs_suffix_unexplained = any(
        not explained[j] and _id._is_generational_suffix(o) for j, o in enumerate(obs)
    )
    unexplained_digit = any(
        not explained[j] and _id._has_digit(o) for j, o in enumerate(obs)
    )
    for i, t in enumerate(toks):
        if matched[i]:
            continue
        if t.gen:
            contradicted[i] = True
            continue
        if t.digit and unexplained_digit:
            # Parity with identity._contradicted: an unmatched digit-bearing
            # recorded token (id, date, age) of any length, with another
            # digit-bearing token unexplained in the live band.
            contradicted[i] = True
            continue
        if t.n < _id.MIN_BLOCK:
            continue
        if unexplained_alpha and t.alpha:
            contradicted[i] = True
            continue
        if unexplained_ident and t.idsh:
            contradicted[i] = True
            continue
    if obs_suffix_unexplained:
        for i in range(len(toks)):
            if not matched[i]:
                contradicted[i] = True
    return contradicted


def _band_match_template_normalized(
    tmpl: IdentityTemplate,
    observed_text: str,
    *,
    normalizer: Callable[[str], str],
    punctuation_witness: bool,
) -> _id.BandMatch:
    """Key-space port of :func:`identity.band_match` (recorded side hashed)."""
    toks = tmpl.tokens
    if not toks:
        return _id.BandMatch(0.0, 0, 0)
    salt = _salt_bytes(tmpl.salt)
    obs_raw = [tok for tok in observed_text.split() if normalizer(tok)]
    obs = [normalizer(tok) for tok in obs_raw]

    joined_spans: list[tuple[int, int]] = []
    matched, explained, raw_matched, suspect_evidence, glyph_ambiguous_id = (
        _match_tokens_template(tmpl, salt, obs, joined_spans=joined_spans)
    )
    contradicted = _contradicted_template(tmpl, obs, matched, explained)

    matched_chars = 0
    total_chars = 0
    contradicted_chars = 0
    suspect_chars = 0
    glyph_id_chars = 0
    max_absent_alpha = 0
    uncovered_runs: list[int] = []
    current_run = 0
    frag_keys: Optional[set[str]] = None
    for i, t in enumerate(toks):
        total_chars += t.n
        if matched[i]:
            matched_chars += t.n
            if not raw_matched[i] and suspect_evidence[i]:
                suspect_chars += t.n
            if glyph_ambiguous_id[i]:
                glyph_id_chars += t.n
            if current_run:
                uncovered_runs.append(current_run)
                current_run = 0
        else:
            current_run += t.n
            if contradicted[i]:
                contradicted_chars += t.n
            if t.alpha and t.name:
                is_clipped_placeholder = False
                if (
                    t.bearing is False
                    and t.label is False
                    and not t.digit
                    and i > 0
                    and toks[i - 1].label is True
                    and not toks[i - 1].digit
                ):
                    if frag_keys is None:
                        canon_fn, raw_fn = _keyfn(salt)
                        frag_keys = set()
                        for word in _id._CLIPPABLE_LABEL_SUFFIXES:
                            for f in _id._clipped_label_fragments(word):
                                frag_keys.add(raw_fn(f))
                                frag_keys.add(canon_fn(f))
                    is_clipped_placeholder = t.r in frag_keys or t.c in frag_keys
                if not is_clipped_placeholder:
                    max_absent_alpha = max(max_absent_alpha, t.n)
    if current_run:
        uncovered_runs.append(current_run)

    # Unexplained observed generational suffix (whole band matched otherwise).
    if contradicted_chars == 0 and any(
        not explained[j] and _id._is_generational_suffix(o) for j, o in enumerate(obs)
    ):
        contradicted_chars = max(
            (len(o) for o in obs if _id._is_generational_suffix(o)), default=2
        )

    # Short-token replacement, multiset accounting (key space): a missing short
    # recorded token AND an excess short observed token of the same length.
    canon, _raw = _keyfn(salt)
    exp_short = Counter(
        t.c
        for i, t in enumerate(toks)
        if t.n < _id.MIN_BLOCK and t.alpha and not (matched[i] and t.bearing is False)
    )
    # length lookup by canonical-hash key for the same-length pairing.
    exp_short_len = {t.c: t.n for t in toks if t.n < _id.MIN_BLOCK and t.alpha}
    obs_short = Counter(
        canon(o)
        for j, o in enumerate(obs)
        if len(o) < _id.MIN_BLOCK
        and o.isalpha()
        and not (explained[j] and _id._clipped_label_parent(o) is not None)
    )
    obs_short_len = {
        canon(o): len(o) for o in obs if len(o) < _id.MIN_BLOCK and o.isalpha()
    }
    missing_short = exp_short - obs_short
    excess_short = obs_short - exp_short
    replaced = [
        exp_short_len[a]
        for a in missing_short
        for b in excess_short
        if exp_short_len.get(a) == obs_short_len.get(b)
    ]
    if replaced:
        contradicted_chars += max(replaced)

    unexplained_names = sum(
        1
        for j, raw_tok in enumerate(obs_raw)
        if not explained[j] and _id._name_shaped(raw_tok, obs[j])
    )

    extra_generic_keys = frozenset(tmpl.sibling_generic_hashes)
    aligned_obs = _collapse_joined_spans(obs, joined_spans)
    evidence_short = (
        (punctuation_witness and not _template_punctuation_agrees(tmpl, aligned_obs))
        or _id.identity_evidence_shortfall(
            [_template_identity_kind(t, canon, extra_generic_keys) for t in toks],
            matched,
            raw_matched,
            # No plaintext to inspect: every token counts as look-alike, the
            # conservative side of identity_evidence_shortfall's rule.
            [True] * len(toks),
        )
        or any(not m and t.digit for t, m in zip(toks, matched))
        or (
            any(t.digit for t in toks)
            and any(not explained[j] and _id._has_digit(o) for j, o in enumerate(obs))
        )
        or (
            any(not m and t.alpha for t, m in zip(toks, matched))
            and any(
                not explained[j] and _id._alpha_dominated(o) for j, o in enumerate(obs)
            )
        )
    )
    coverage, no_bearing = _id.identity_coverage(
        [t.n for t in toks],
        matched,
        [True if t.bearing is None else t.bearing for t in toks],
    )
    if no_bearing or not _id._digit_floor_met([t.digit for t in toks], raw_matched):
        evidence_short = True

    coverage, no_bearing = _id.identity_coverage(
        [t.n for t in toks],
        matched,
        [True if t.bearing is None else t.bearing for t in toks],
    )
    if any(t.bearing is None for t in toks):
        # Missing optional weights keep the old count-every-token share.
        # Conjoin, never replace it with, a conservative possible-identity
        # witness. Explicit generic-label roles cannot supply that witness.
        # This can only tighten the old fallback, including mixed weights.
        legacy_coverage, legacy_no_bearing = _id.identity_coverage(
            [t.n for t in toks],
            matched,
            [t.label is False and (t.digit or (t.alpha and t.name)) for t in toks],
        )
        coverage = min(coverage, legacy_coverage)
        no_bearing = no_bearing or legacy_no_bearing
    if no_bearing or not _id._digit_floor_met([t.digit for t in toks], raw_matched):
        evidence_short = True
    return _id.BandMatch(
        coverage,
        max(uncovered_runs, default=0),
        contradicted_chars,
        suspect_chars,
        unexplained_names,
        max_absent_alpha,
        glyph_id_chars,
        evidence_short,
    )


def _band_match_template(tmpl: IdentityTemplate, observed_text: str) -> _id.BandMatch:
    """Strict positive path; legacy/unknown/noise templates provide no credit."""
    if not _strict_template_ready(tmpl):
        return _id.BandMatch(0.0, 0, 0, identity_evidence_short=True)
    return _band_match_template_normalized(
        tmpl,
        observed_text,
        normalizer=_id.comparison_squash,
        punctuation_witness=True,
    )


def _noise_band_match_template(
    tmpl: IdentityTemplate,
    observed_text: str,
) -> Optional[_id.BandMatch]:
    noise = tmpl.ocr_noise
    if (
        noise is None
        or noise.schema_version != _NOISE_TEMPLATE_VERSION
        or noise.salt != tmpl.salt
        or noise.ocr_noise is not None
        or noise.param_token_indices
        or noise.context_params
        or noise.structured
        or noise.signal_hashes
    ):
        return None
    return _band_match_template_normalized(
        noise,
        observed_text,
        normalizer=_id.squash,
        punctuation_witness=False,
    )


def _template_identity_kind(
    t, canon, extra_generic_keys: frozenset[str] = frozenset()
) -> Optional[_id.IdentityKind]:
    """Key-space port of :func:`identity.identity_kind` from shape flags.

    A template stores no date flag, so a date is a token with a digit that is
    neither identifier-shaped nor alphabetic and is at least as long as the
    shortest written date (``1/1/80``). Generic column words (and any opt-in
    sibling-derived chrome hashes) are excluded from names by hashing them with
    the bundle salt, as the plaintext path does.
    """
    if t.digit and not t.idsh and not t.alpha and t.n >= 6:
        return "date"
    if t.idsh:
        return "id"
    if (
        t.alpha
        and t.name
        and t.n >= _id.ID_CARRY_NAME_MIN
        and t.c not in {canon(w) for w in _id._GENERIC_IDENTITY_CANON}
        and t.c not in extra_generic_keys
    ):
        return "name"
    return None


def recorded_identifier_matches(tmpl: IdentityTemplate, member: str) -> bool:
    """Whether ``member`` is, exactly, an identifier token of the recorded band.

    ``member`` is a known-ID list entry in ``known_ids.id_core`` form. This
    compares the raw-token hash, not the OCR-canonical one, so a look-alike of
    the recorded identifier does not match.
    """

    if not _strict_template_ready(tmpl):
        return False
    digest = _hash(_salt_bytes(tmpl.salt), member)
    return any(t.idsh and t.r == digest for t in tmpl.tokens)


def _reanchor_template(
    tmpl: IdentityTemplate,
    names: list[str],
    params: dict[str, str],
    examples: dict[str, str],
) -> Optional[IdentityTemplate]:
    """Transform exact tokens and every positional witness together."""
    salt = _salt_bytes(tmpl.salt)
    owned = {name: tmpl.param_token_indices[name] for name in names}
    plan = _id.parameter_projection(
        [token.r for token in tmpl.tokens],
        owned,
        {
            name: [_hash(salt, word) for word in _id.tokenize(examples.get(name, ""))]
            for name in names
        },
        [
            i in tmpl.punctuation_indices and not token.digit
            for i, token in enumerate(tmpl.tokens)
        ],
        {
            name: any(
                _id._punctuation_token(word)
                for word in _id.tokenize(params.get(name, examples.get(name, "")))
            )
            for name in names
        },
    )
    if plan is None:
        return None
    spans, fallback = plan
    replacements: dict[str, IdentityTemplate] = {}
    for name in names:
        value = params.get(name, examples.get(name, ""))
        raw = [word for word in value.split() if _id.comparison_squash(word)]
        words = [_id.comparison_squash(word) for word in raw]
        if not words:
            return None
        replacement = IdentityTemplate(
            schema_version=tmpl.schema_version, salt=tmpl.salt
        )
        _populate_band(replacement, words, raw, len(_id.comparison_squash(value)))
        replacements[name] = replacement
    dropped = {i for indices in owned.values() for i in indices}
    starts = {start: (end, name) for start, end, name in spans}
    tokens: list[TokenTemplate] = []
    positions: dict[int, int] = {}
    inserted: list[tuple[int, str]] = []
    i = 0
    while i < len(tmpl.tokens):
        if i in starts:
            end, name = starts[i]
            inserted.append((len(tokens), name))
            tokens.extend(replacements[name].tokens)
            i = end
        elif i in dropped:
            i += 1
        else:
            positions[i] = len(tokens)
            tokens.append(tmpl.tokens[i])
            i += 1
    for name in fallback:
        inserted.append((len(tokens), name))
        tokens.extend(replacements[name].tokens)
    result = IdentityTemplate(
        schema_version=tmpl.schema_version,
        salt=tmpl.salt,
        band_len=tmpl.band_len,
        tokens=tokens,
        punctuation_policy=tmpl.punctuation_policy,
    )
    result.punctuation_indices = [
        positions[i] for i in tmpl.punctuation_indices if i in positions
    ]
    result.standalone_punctuation_indices = [
        positions[i] for i in tmpl.standalone_punctuation_indices if i in positions
    ]
    result.punctuation_body_keys = {
        positions[i]: key
        for i, key in tmpl.punctuation_body_keys.items()
        if i in positions
    }
    for offset, name in inserted:
        replacement = replacements[name]
        result.punctuation_indices.extend(
            offset + j for j in replacement.punctuation_indices
        )
        result.standalone_punctuation_indices.extend(
            offset + j for j in replacement.standalone_punctuation_indices
        )
        result.punctuation_body_keys.update(
            {offset + j: key for j, key in replacement.punctuation_body_keys.items()}
        )
        result.concats.extend(
            concat.model_copy(update={"i": offset + concat.i})
            for concat in replacement.concats
        )
    # Only unchanged, still-contiguous residue windows keep old concat keys.
    for concat in tmpl.concats:
        window = list(range(concat.i, concat.i + concat.size))
        if all(j in positions for j in window):
            mapped = [positions[j] for j in window]
            if mapped == list(range(mapped[0], mapped[0] + concat.size)):
                result.concats.append(concat.model_copy(update={"i": mapped[0]}))
    result.punctuation_indices.sort()
    result.standalone_punctuation_indices.sort()
    if not _punctuation_metadata_complete(result):
        return None
    return result


def verify_template_identity(
    tmpl: IdentityTemplate,
    observed_text: str,
    *,
    params: Optional[dict[str, str]] = None,
    param_examples: Optional[dict[str, str]] = None,
) -> IdentityCheck:
    """PHI-free counterpart to :func:`identity.verify_target_identity`.

    Same three-way OCR-tier verdict (verified / mismatch / abstain /
    unreadable) computed from the salted-hash template instead of the recorded
    plaintext band. ``expected`` on the returned check is a NON-PHI descriptor
    (the plaintext is gone); ``observed`` is the live band (run-dir artifact,
    scrubbed by the report layer when the privacy extra is active).
    """
    params = params or {}
    param_examples = param_examples or {}
    # The live field shows the run's value with the text caret drawn after it
    # ("Grace" + caret -> "Gracel"); drop that one glyph exactly as the
    # recorded band's caret is dropped at compile time.
    run_values = {k: str(v) for k, v in params.items() if isinstance(v, str)}
    if run_values:
        observed_text = _id.strip_param_caret(observed_text, run_values)
    hay = _id.comparison_squash(observed_text)
    marker = "<identity template>"

    if not _strict_template_ready(tmpl):
        return IdentityCheck(status="abstain", expected=marker, observed=observed_text)

    if tmpl.band_len < _id.MIN_CONTEXT_CHARS or not tmpl.tokens:
        return IdentityCheck(
            status="unreadable", expected=marker, observed=observed_text
        )

    in_band = [
        n for n in tmpl.param_token_indices if n in param_examples or n in params
    ]
    unknown_ownership = [
        name
        for name in tmpl.context_params
        if (name in params or name in param_examples)
        and name not in tmpl.param_token_indices
    ]
    if unknown_ownership:
        return IdentityCheck(
            status="abstain", mode="param", expected=marker, observed=observed_text
        )
    if in_band:
        if not hay:
            return IdentityCheck(status="unreadable", mode="param", expected=marker)
        sub_tmpl = _reanchor_template(tmpl, in_band, params, param_examples)
        if sub_tmpl is None:
            return IdentityCheck(
                status="abstain", mode="param", expected=marker, observed=observed_text
            )

        # The run's value must actually appear in the live band (contiguous run).
        for name in in_band:
            value = _id.comparison_squash(
                params.get(name, param_examples.get(name, ""))
            )
            run = _id.longest_run(value, hay)
            need = _id.required_run(len(value))
            if run < need:
                return IdentityCheck(
                    status="mismatch",
                    mode="param",
                    coverage=(run / need) if need else 0.0,
                    expected=marker,
                    observed=observed_text,
                    param=name,
                )
        match = _band_match_template(sub_tmpl, observed_text)
        return IdentityCheck(
            status=_id.band_verdict(match),
            abstain_reason=_id.band_abstain_reason(match),
            mode="param",
            coverage=round(match.coverage, 4),
            expected=marker,
            observed=observed_text,
            param=in_band[0],
        )

    if not hay:
        return IdentityCheck(status="unreadable", expected=marker)
    match = _band_match_template(tmpl, observed_text)
    noise = (
        _noise_band_match_template(tmpl, observed_text)
        if not params and not param_examples
        else None
    )
    status, reason = _id._status_with_punctuation_noise(match, noise)
    return IdentityCheck(
        status=status,
        abstain_reason=reason,
        coverage=round(match.coverage, 4),
        expected=marker,
        observed=observed_text,
    )


def _remap_residue_concats(
    tmpl: IdentityTemplate, drop: set[int]
) -> list[ConcatTemplate]:
    """Remap concat windows whose recorded tokens all survive substitution.

    The recorded plaintext is deliberately unavailable at replay, so a concat
    hash cannot be recomputed from the per-token hashes.  It also does not need
    to be: a recorded window that contains no substituted parameter token has
    identical content in the residue.  Preserve that exact salted hash and
    shift only its start index.  Any window touching a dropped token is omitted
    because carrying it across substitution could bind to the demonstration's
    value instead of the run's value.

    This restores safe OCR split tolerance such as ``Postal`` + ``Code:``
    matching ``PostalCode:`` without weakening parameter identity.
    """
    remapped: list[ConcatTemplate] = []
    for concat in tmpl.concats:
        window = range(concat.i, concat.i + concat.size)
        if any(index in drop for index in window):
            continue
        new_i = sum(1 for index in range(concat.i) if index not in drop)
        remapped.append(concat.model_copy(update={"i": new_i}))
    return remapped


def token_in_template(tmpl: IdentityTemplate, token: str) -> bool:
    """Whether a plaintext token is present in the band template (by hash).

    A non-leaking membership probe for tests / audits: it hashes the token the
    same way the template stored its band tokens and checks for the canonical
    key. Returns False for a token the recorded band did not contain. Does NOT
    expose any stored identifier — it only answers a yes/no about a token the
    caller already holds.
    """
    if tmpl is None or not _strict_template_ready(tmpl) or not tmpl.tokens:
        return False
    salt = _salt_bytes(tmpl.salt)
    key = _hash(salt, _id.ocr_canonical(_id.comparison_squash(token)))
    return any(t.c == key for t in tmpl.tokens)


def verify_structured_template(
    tmpl: Optional[IdentityTemplate],
    live: Optional[str],
    *,
    params: Optional[dict[str, str]] = None,
    param_examples: Optional[dict[str, str]] = None,
) -> Optional[IdentityCheck]:
    """Structured-tier verdict from a hashed template (tier 1, PHI-free).

    Compares the salted hash of the recorded structured identity against the
    salted hash of the live structured text. Exact-match semantics are
    preserved (a one-glyph MRN difference hashes differently => mismatch), with
    no plaintext stored. Returns None when the tier is unavailable (no recorded
    structured hash, or no live structured text) so the ladder falls through.
    """
    if tmpl is None or not tmpl.structured or not live:
        return None
    salt = _salt_bytes(tmpl.salt)
    live_form = live
    if tmpl.structured_params:
        values = {**(param_examples or {}), **(params or {})}
        live_form, used = _parameterize_structured(
            live, values, names=tmpl.structured_params
        )
        if set(used) != set(tmpl.structured_params):
            missing = next(
                name for name in tmpl.structured_params if name not in set(used)
            )
            return IdentityCheck(
                status="mismatch",
                mode="structured",
                coverage=0.0,
                expected="<structured identity template>",
                observed=live,
                param=missing,
            )
    ok = tmpl.structured == _hash(salt, _id.normalize_structured(live_form))
    return IdentityCheck(
        status="verified" if ok else "mismatch",
        mode="structured",
        coverage=1.0 if ok else 0.0,
        expected="<structured identity template>",
        observed=live,
        param=tmpl.structured_params[0] if tmpl.structured_params else None,
    )


def verify_signal_template(
    tmpl: Optional[IdentityTemplate],
    *,
    source: str,
    match: str,
    normalizers: Iterable[object],
    live: Optional[str],
    params: Optional[dict[str, str]] = None,
    param_examples: Optional[dict[str, str]] = None,
    parameter_names: Optional[list[str]] = None,
    extract_pattern: Optional[str] = None,
) -> Optional[bool]:
    """Verify one strict signal hash without exposing its value.

    ``None`` means the bundle predates the requested signal hash or the live
    source was not observed. ``False`` is a definitive comparison conflict.
    """

    if tmpl is None or live is None:
        return None
    key = signal_hash_key(
        source,
        match,
        normalizers,
        extract_pattern=extract_pattern,
        parameter_names=parameter_names or (),
    )
    expected = tmpl.signal_hashes.get(key)
    if expected is None:
        return None
    source_names = (
        tmpl.structured_params if source == "structured" else tmpl.context_params
    )
    if extract_pattern is not None:
        names = parameter_names or []
    else:
        names = source_names
        if parameter_names is not None and set(parameter_names) != set(names):
            return None
    live_form = live
    if names:
        values = {**(param_examples or {}), **(params or {})}
        live_form, used = _parameterize_structured(
            live,
            values,
            names=names,
            case_sensitive=not (
                match == "normalized"
                and "casefold" in {getattr(item, "value", item) for item in normalizers}
            ),
        )
        if set(used) != set(names):
            return False
    if match == "normalized":
        live_form = normalize_signal_text(live_form, normalizers)
    return hmac.compare_digest(
        expected, _signal_hash(_salt_bytes(tmpl.salt), live_form)
    )
