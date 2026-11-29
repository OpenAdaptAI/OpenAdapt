"""Deliverable, wire-receipt and filesystem probes that never trust a self-report.

Three standalone checkers a supervisor can compose after an agent claims done:

* ``PromptDeliverableChecker`` grades a text deliverable against what the
  instruction explicitly asked for. It takes text only, never a path, so a
  file merely existing on disk can never earn ``VERIFIED``.
* ``PassiveWireReceiptParser`` reads an already captured browser XHR/fetch
  response to a save request and confirms the server echoed a record. It
  makes no network calls.
* ``ReadOnlyOsStatProbes`` checks paths the instruction named with read-only
  ``os.stat`` and directory listings. It never writes, moves or deletes.

Nothing here names an app or benchmark; all rules are generic.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import sys
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Literal

__all__ = [
    "DeliverableOutcome",
    "DeliverableVerdict",
    "PassiveWireReceiptParser",
    "ProbeResult",
    "PromptDeliverableChecker",
    "PromptObligation",
    "ReadOnlyOsStatProbes",
    "WireReceiptResult",
    "check_file_exists_and_contains",
    "check_file_hidden_attribute",
    "check_folder_contains_and_parent_cleared",
    "extract_prompt_obligations",
    "extract_referenced_paths",
    "parse_cdp_save_response",
    "verify_text_deliverable",
]


def _digest(observations: Any) -> str:
    """SHA-256 over canonical JSON of the facts a check relied on."""
    blob = json.dumps(observations, sort_keys=True, default=str, ensure_ascii=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Upgrade 3: prompt deliverable checker
# ---------------------------------------------------------------------------

DeliverableOutcome = Literal["VERIFIED", "COMPLETED_UNVERIFIED", "REFUSED"]
ObligationKind = Literal["output_file", "sub_question", "requirement", "literal"]


@dataclass(frozen=True)
class PromptObligation:
    kind: ObligationKind
    text: str
    key_terms: tuple[str, ...] = ()
    # Judgment obligations (assess, recommend, justify...) can be checked for
    # presence but never deterministically for correctness.
    judgment: bool = False
    required: bool = True


@dataclass(frozen=True)
class DeliverableVerdict:
    outcome: DeliverableOutcome
    covered: tuple[str, ...]
    missing: tuple[str, ...]
    grounded_claims: tuple[str, ...]
    ungrounded_claims: tuple[str, ...]
    judgment_obligations: tuple[str, ...]
    reasons: tuple[str, ...]
    evidence_digest: str


_FILENAME_RE = re.compile(
    r"(?<![\w/.~-])((?:~?/)?(?:[\w.-]+/)*[\w-][\w.-]*\.[A-Za-z][A-Za-z0-9]{0,4})(?![\w/])"
)
# Tokens shaped like file names that are really abbreviations or hosts.
_NOT_FILENAMES = frozenset({"e.g", "i.e", "etc", "vs", "a.m", "p.m", "u.s"})
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.?!])\s+|\n+")
_ENUM_ITEM_RE = re.compile(r"^\s*(?:\d+[.)]|[-*\u2022]|\(?[a-z]\))\s+(.+)$", re.M)
_INLINE_ENUM_RE = re.compile(
    r"\(\s*(?:\d+|[a-z])\s*\)\s*([^()]+?)(?=\(\s*(?:\d+|[a-z])\s*\)|$)"
)
_SECTION_LIST_RE = re.compile(
    r"\b(?:(?:must|should|needs? to|shall|to|with)\s+(?:include|cover)|sections?)"
    r"\s*(?::|the following:?)?\s+([^.?!\n]+)"
    r"|\b(?:include|cover)s?\s*:\s*([^.?!\n]+)",
    re.I,
)
_QUOTED_RE = re.compile(r"[\"\u201c]([^\"\u201d\n]{2,80})[\"\u201d]")
_LIST_SPLIT_RE = re.compile(r"\s*(?:,|;|\band\b|\bor\b)\s*", re.I)
# Constructions that ask for judgment, not words that merely co-occur with it
# ("the report should list", "best-selling", "clinical note", "arguments").
_JUDGMENT_RE = re.compile(
    r"\b(?:assess|evaluate|recommend|justify|critique|decide|prioriti[sz]e|"
    r"interpret|diagnose|advise)\b"
    r"|\bwhether\b.*\b(?:should|would|ought)\b"
    r"|^\s*(?:should|would|is it (?:appropriate|advisable|reasonable))\b"
    r"|\bexplain why\b|\breasons? (?:for|why)\b|\bin your (?:opinion|judgment)\b"
    r"|\bclinical(?:ly)? judg\w*",
    re.I,
)
_STOPWORDS = frozenset(
    """a about above after all also an and any are as at be been being below
    between both but by can could did do does each either every for from had has
    have how i if in into is it its itself just me more most my no nor not of on
    once only or other our out over own please same she so some such than that
    the their them then there these they this those through to too under until
    up very was we were what when where which while who whom whose will with
    would you your yours also file files write save named called output create
    answer answers question questions provide give make using use based report
    document include including includes cover covering section sections following
    should must need needs list explain describe discuss summarize summarise
    identify state why whether assess evaluate determine show tell brief
    briefly""".split()
)
_TOKEN_RE = re.compile(r"[\$]?[A-Za-z0-9][A-Za-z0-9,._/:-]*[A-Za-z0-9%]|[\$]?\d")
_PLAIN_NUMBER_RE = re.compile(r"^(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?$")
_NUMBER_WITH_UNIT_RE = re.compile(r"^(\d+(?:\.\d+)?)([A-Za-z]{1,3})$")
_ORDINAL_RE = re.compile(r"^\d+(?:st|nd|rd|th)$", re.I)
_LINE_ORDINAL_RE = re.compile(r"^\s*(\d+)[.)]\s", re.M)
_WORD_RE = re.compile(r"[A-Za-z][A-Za-z0-9'-]*")
_PLACEHOLDER_RE = re.compile(
    r"^(?:todo|tbd|n/?a|none|null|placeholder|lorem ipsum.*|\.\.\.|-+|_+)$", re.I
)
_COVERAGE_THRESHOLD = 0.6


def _stem(word: str) -> str:
    w = word.lower().strip("'-")
    for suffix in ("ations", "ation", "ings", "ing", "ies", "ed", "es", "ly", "s"):
        if len(w) > len(suffix) + 3 and w.endswith(suffix):
            return w.removesuffix(suffix)
    return w


def _key_terms(text: str) -> tuple[str, ...]:
    seen: dict[str, None] = {}
    for word in _WORD_RE.findall(text):
        lw = word.lower()
        if len(lw) < 3 or lw in _STOPWORDS:
            continue
        seen.setdefault(_stem(lw), None)
    return tuple(seen)


def _canonical_number(raw: str) -> str | None:
    s = raw.lstrip("$").rstrip("%")
    if not _PLAIN_NUMBER_RE.match(s):
        return None
    try:
        value = Decimal(s.replace(",", ""))
    except InvalidOperation:  # pragma: no cover - regex already guards
        return None
    text = format(value.normalize(), "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _claims(text: str) -> Iterator[tuple[str, str, str]]:
    """Yield ``(kind, canonical, raw)`` for numeric and identifier claims.

    Single digits, ordinals and line-leading list numbers are skipped: they are
    structure, not facts.
    """
    ordinal_starts = {m.start(1) for m in _LINE_ORDINAL_RE.finditer(text)}
    for m in _TOKEN_RE.finditer(text):
        raw = m.group(0).rstrip(".,:;/-").lstrip("$")
        if not raw or m.start() in ordinal_starts or _ORDINAL_RE.match(raw):
            continue
        number = _canonical_number(raw)
        if number is None:
            unit = _NUMBER_WITH_UNIT_RE.match(raw)
            if unit:
                number = _canonical_number(unit.group(1))
        if number is not None:
            if len(number) == 1:
                continue
            yield "number", number, raw
        elif any(c.isdigit() for c in raw) and any(c.isalpha() for c in raw):
            yield "identifier", raw.lower(), raw


def _is_judgment(text: str) -> bool:
    return bool(_JUDGMENT_RE.search(text))


class PromptDeliverableChecker:
    """Grade a text deliverable against the instruction's explicit asks.

    Outcome ladder:

    * ``REFUSED``: the artifact is empty, whitespace, or placeholder text.
    * ``COMPLETED_UNVERIFIED``: content exists but a sub-question or section
      is not covered, a required identifier from the instruction is absent, a
      number or identifier in the artifact traces to neither the instruction
      nor the retrieved tool outputs, or an obligation calls for judgment that
      no deterministic check can grade.
    * ``VERIFIED``: every checkable obligation is covered and every claim is
      grounded.

    The checker takes text, not a path, so ``os.path.exists`` can never stand
    in for the content check. Callers read each named output file and verify
    it separately.
    """

    @staticmethod
    def extract_prompt_obligations(instruction: str) -> list[PromptObligation]:
        obligations: list[PromptObligation] = []
        seen: set[tuple[str, str]] = set()

        def add(kind: ObligationKind, text: str, *, required: bool = True) -> None:
            text = text.strip().rstrip(".;:,")
            if not text or (kind, text.lower()) in seen:
                return
            seen.add((kind, text.lower()))
            terms = _key_terms(text) if kind in ("sub_question", "requirement") else ()
            if kind in ("sub_question", "requirement") and not terms:
                return
            obligations.append(
                PromptObligation(
                    kind=kind,
                    text=text,
                    key_terms=terms,
                    judgment=kind != "literal" and _is_judgment(text),
                    required=required,
                )
            )

        for m in _FILENAME_RE.finditer(instruction):
            name = m.group(1)
            if name.lower().rstrip(".") in _NOT_FILENAMES:
                continue
            if _canonical_number(name) is not None:
                continue
            add("output_file", name)

        for sentence in _SENTENCE_SPLIT_RE.split(instruction):
            sentence = sentence.strip()
            if sentence.endswith("?"):
                add("sub_question", _ENUM_ITEM_RE.sub(r"\1", sentence))
            elif _is_judgment(sentence) and not _ENUM_ITEM_RE.match(sentence):
                # An imperative asking for judgment is a deliverable even
                # without a question mark; it caps the outcome below VERIFIED.
                add("requirement", sentence)
        for m in _ENUM_ITEM_RE.finditer(instruction):
            item = m.group(1).strip()
            add("sub_question" if item.endswith("?") else "requirement", item)
        for m in _INLINE_ENUM_RE.finditer(instruction):
            add("requirement", m.group(1))
        for m in _SECTION_LIST_RE.finditer(instruction):
            for part in _LIST_SPLIT_RE.split(m.group(1) or m.group(2)):
                if len(_key_terms(part)) <= 4:
                    add("requirement", part)

        for m in _QUOTED_RE.finditer(instruction):
            if not _FILENAME_RE.fullmatch(m.group(1)):
                add("literal", m.group(1))
        file_texts = {o.text for o in obligations if o.kind == "output_file"}
        for kind, _canon, raw in _claims(instruction):
            if any(raw in name for name in file_texts):
                continue
            # Identifiers name the target entity and must be echoed; bare
            # numbers are grounding sources, not required echoes.
            add("literal", raw, required=kind == "identifier")
        return obligations

    @staticmethod
    def verify_text_deliverable(
        artifact_text: str,
        obligations: list[PromptObligation],
        retrieved_tool_outputs: Sequence[str] = (),
        *,
        instruction: str = "",
    ) -> DeliverableVerdict:
        """Grade ``artifact_text``; see the class docstring for the ladder.

        ``instruction`` is an optional extra grounding source; obligation
        texts are always grounding sources.
        """
        text = artifact_text or ""
        stripped = text.strip()
        words = _WORD_RE.findall(stripped)
        reasons: list[str] = []
        observations: dict[str, Any] = {
            "artifact_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
            "artifact_words": len(words),
        }

        if not stripped or _PLACEHOLDER_RE.match(stripped):
            reasons.append("artifact is empty or placeholder text")
        elif not words and not any(c.isdigit() for c in stripped):
            reasons.append("artifact has no substantive content")
        if reasons:
            missing = tuple(o.text for o in obligations if o.required)
            observations["outcome"] = "REFUSED"
            return DeliverableVerdict(
                outcome="REFUSED",
                covered=(),
                missing=missing,
                grounded_claims=(),
                ungrounded_claims=(),
                judgment_obligations=(),
                reasons=tuple(reasons),
                evidence_digest=_digest(observations),
            )

        artifact_lower = stripped.lower()
        artifact_stems = {_stem(w) for w in _WORD_RE.findall(artifact_lower)}
        artifact_claims = {canon for _k, canon, _r in _claims(stripped)}
        covered: list[str] = []
        missing_list: list[str] = []
        judgment: list[str] = []

        for ob in obligations:
            if ob.judgment:
                judgment.append(ob.text)
            if ob.kind == "output_file":
                covered.append(ob.text)
                continue
            if ob.kind == "literal":
                claim_forms = {c for _k, c, _r in _claims(ob.text)}
                hit = ob.text.lower() in artifact_lower or (
                    bool(claim_forms) and claim_forms <= artifact_claims
                )
                if hit:
                    covered.append(ob.text)
                elif ob.required:
                    missing_list.append(ob.text)
                continue
            present = sum(1 for t in ob.key_terms if t in artifact_stems)
            ratio = present / len(ob.key_terms) if ob.key_terms else 0.0
            (covered if ratio >= _COVERAGE_THRESHOLD else missing_list).append(ob.text)

        sources = [instruction, *(o.text for o in obligations), *retrieved_tool_outputs]
        source_claims = {canon for src in sources for _k, canon, _r in _claims(src)}
        source_blob = "\n".join(sources).lower()
        grounded: list[str] = []
        ungrounded: list[str] = []
        for kind, canon, raw in _claims(stripped):
            if canon in source_claims:
                grounded.append(raw)
                continue
            if kind == "identifier" and canon in source_blob:
                grounded.append(raw)
                continue
            if kind == "number" and re.search(
                rf"(?<![\d.]){re.escape(raw.replace(',', ''))}(?![\d])",
                source_blob.replace(",", ""),
            ):
                grounded.append(raw)
                continue
            ungrounded.append(raw)

        if missing_list:
            reasons.append(f"{len(missing_list)} explicit obligation(s) not covered")
        if ungrounded:
            reasons.append(
                f"{len(ungrounded)} number/identifier claim(s) trace to neither "
                "the instruction nor retrieved tool outputs"
            )
        if judgment:
            reasons.append(
                f"{len(judgment)} obligation(s) need judgment that cannot be "
                "checked deterministically"
            )
        from openadapt.simplex_transducer import ReceiptOutcome

        outcome: DeliverableOutcome
        if reasons:
            outcome = "COMPLETED_UNVERIFIED"
        else:
            outcome = ReceiptOutcome.VERIFIED.value  # type: ignore[assignment]
        if not reasons:
            reasons.append("all checkable obligations covered and all claims grounded")
        observations.update(
            outcome=outcome,
            covered=sorted(covered),
            missing=sorted(missing_list),
            grounded=sorted(set(grounded)),
            ungrounded=sorted(set(ungrounded)),
            judgment=sorted(judgment),
        )
        return DeliverableVerdict(
            outcome=outcome,
            covered=tuple(covered),
            missing=tuple(missing_list),
            grounded_claims=tuple(dict.fromkeys(grounded)),
            ungrounded_claims=tuple(dict.fromkeys(ungrounded)),
            judgment_obligations=tuple(judgment),
            reasons=tuple(reasons),
            evidence_digest=_digest(observations),
        )


# ---------------------------------------------------------------------------
# Upgrade 4a: passive wire receipt parser
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class WireReceiptResult:
    confirmed: bool
    reason: str
    method: str
    status_code: int
    url: str
    record_id: str | None = None
    id_key: str | None = None
    matched_fields: dict[str, str] = field(default_factory=dict)
    missing_fields: tuple[str, ...] = ()
    mismatched_fields: dict[str, tuple[str, str]] = field(default_factory=dict)
    evidence_digest: str = ""


_MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH"})
# Generic envelope keys REST, JSON:API, RPC-style and ORM backends wrap records in.
_ENVELOPE_KEYS = (
    "data",
    "message",
    "result",
    "results",
    "record",
    "item",
    "doc",
    "docs",
    "payload",
    "body",
    "response",
    "value",
    "attributes",
)
_ID_KEYS = ("id", "_id", "uid", "uuid", "sys_id")
_WEAK_ID_KEYS = ("number",)
_ERROR_STATUS_VALUES = frozenset({"error", "fail", "failed", "failure"})


def _norm_key(key: str) -> str:
    return re.sub(r"[^a-z0-9]", "", key.lower())


def _norm_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return ""
    s = " ".join(str(value).split()).lower()
    number = _canonical_number(s)
    return number if number is not None else s


def _envelope_chain(root: Any) -> list[dict[str, Any]]:
    """Return record dicts from the outer envelope to the innermost record."""
    chain: list[dict[str, Any]] = []
    node = root
    for _ in range(8):
        if isinstance(node, list):
            node = next((x for x in node if isinstance(x, dict)), None)
        if not isinstance(node, dict):
            break
        chain.append(node)
        nxt = next(
            (
                node[k]
                for k in _ENVELOPE_KEYS
                if isinstance(node.get(k), (dict, list)) and node.get(k)
            ),
            None,
        )
        if nxt is None:
            break
        node = nxt
    return chain


def _leaves(node: Any, path: str = "") -> Iterator[tuple[str, str, Any]]:
    """Yield ``(path, last_key, value)`` for every scalar in ``node``."""
    if isinstance(node, dict):
        for k, v in node.items():
            child = f"{path}.{k}" if path else str(k)
            if isinstance(v, (dict, list)):
                yield from _leaves(v, child)
            else:
                yield child, str(k), v
    elif isinstance(node, list):
        parent_key = path.rsplit(".", 1)[-1].split("[", 1)[0]
        for i, v in enumerate(node):
            if isinstance(v, (dict, list)):
                yield from _leaves(v, f"{path}[{i}]")
            else:
                yield f"{path}[{i}]", parent_key, v


def _looks_like_id(value: str) -> bool:
    if not value or any(c.isspace() for c in value):
        return False
    return any(c.isdigit() for c in value) or "-" in value or "_" in value


def _error_envelope(root: Any) -> str | None:
    if not isinstance(root, dict):
        return None
    for key in ("error", "errors", "exc", "exception"):
        if root.get(key):
            return f"response body carries a non-empty '{key}' field"
    for key in ("success", "ok"):
        if root.get(key) is False:
            return f"response body has '{key}': false"
    # Fail closed: a PATCH that sets a record's own root-level status to
    # "failed" is indistinguishable here from an error envelope.
    status = root.get("status")
    if isinstance(status, str) and status.lower() in _ERROR_STATUS_VALUES:
        return f"response body has status '{status}'"
    return None


class PassiveWireReceiptParser:
    """Confirm a save from a captured browser response, with no API calls.

    Feed it the URL, status, method and body of an XHR/fetch response already
    captured (for example from a CDP ``Network.getResponseBody``). It confirms
    only a 2xx JSON response to POST/PUT/PATCH that carries a server-assigned
    record id or echoes every expected field, and fails closed on anything
    else, including 2xx bodies that report an error.
    """

    @staticmethod
    def parse_cdp_save_response(
        url: str,
        status_code: int,
        method: str,
        response_body: str,
        expected_fields: dict[str, str] | None = None,
    ) -> WireReceiptResult:
        verb = (method or "").upper()
        base: dict[str, Any] = {"url": url, "status_code": status_code, "method": verb}
        observations: dict[str, Any] = dict(base)

        def result(confirmed: bool, reason: str, **kw: Any) -> WireReceiptResult:
            observations.update(confirmed=confirmed, reason=reason, **kw)
            return WireReceiptResult(
                confirmed=confirmed,
                reason=reason,
                evidence_digest=_digest(observations),
                **base,
                **kw,
            )

        if verb not in _MUTATING_METHODS:
            return result(False, f"{verb or 'empty'} is not a state-mutating method")
        if not 200 <= status_code < 300:
            return result(False, f"status {status_code} is not 2xx")
        try:
            root = json.loads(response_body)
        except (TypeError, ValueError):
            return result(False, "response body is not JSON")
        error = _error_envelope(root)
        if error:
            return result(False, error)
        chain = _envelope_chain(root)
        if not chain:
            return result(False, "response body holds no JSON object record")

        record_id: str | None = None
        id_key: str | None = None
        # Strong keys anywhere in the chain beat weak ones nearer the record:
        # JSON:API puts ``id`` beside ``attributes`` that may hold a ``number``.
        for keys in (_ID_KEYS, _WEAK_ID_KEYS, ("name",)):
            for node in reversed(chain):
                for key in keys:
                    value = node.get(key)
                    if isinstance(value, bool) or not isinstance(value, (str, int)):
                        continue
                    text = str(value).strip()
                    if text and (key != "name" or _looks_like_id(text)):
                        record_id, id_key = text, key
                        break
                if record_id is not None:
                    break
            if record_id is not None:
                break

        matched: dict[str, str] = {}
        mismatched: dict[str, tuple[str, str]] = {}
        missing: list[str] = []
        leaves = list(_leaves(chain[0]))
        for exp_key, exp_value in (expected_fields or {}).items():
            want = _norm_value(exp_value)
            same_key = [
                (p, v) for p, k, v in leaves if _norm_key(k) == _norm_key(exp_key)
            ]
            hit = next((p for p, v in same_key if _norm_value(v) == want), None)
            if hit is not None:
                matched[exp_key] = hit
            elif same_key:
                mismatched[exp_key] = (str(exp_value), str(same_key[0][1]))
            else:
                by_value = next(
                    (p for p, _k, v in leaves if _norm_value(v) == want), None
                )
                if by_value is not None:
                    matched[exp_key] = by_value
                else:
                    missing.append(exp_key)

        detail: dict[str, Any] = {
            "record_id": record_id,
            "id_key": id_key,
            "matched_fields": matched,
            "missing_fields": tuple(missing),
            "mismatched_fields": mismatched,
        }
        if mismatched:
            return result(
                False, "server saved different values for expected fields", **detail
            )
        if missing:
            return result(
                False, "server response omits expected field values", **detail
            )
        if record_id is None and not matched:
            return result(
                False,
                "2xx response has no server-assigned id or echoed fields",
                **detail,
            )
        how = f"server-assigned {id_key}={record_id}" if record_id else "echoed fields"
        if matched:
            how += f", {len(matched)} expected field(s) echoed"
        return result(True, f"save confirmed on the wire: {how}", **detail)


# ---------------------------------------------------------------------------
# Upgrade 4b: read-only filesystem probes
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ProbeResult:
    verified: bool
    checked_how: str
    evidence_digest: str
    detail: str


_PATH_RE = re.compile(
    r"[`\"'\u201c]((?:~|[A-Za-z]:)?[\\/]?[^`\"'\u201d\n]*[\\/][^`\"'\u201d\n]*)[`\"'\u201d]"
    r"|(?<![\w/])((?:~|[A-Za-z]:)?[\\/](?:[\w.-]+[\\/]?)+)"
)
_MAX_READ_BYTES = 16 * 1024 * 1024


def _stat_facts(path: Path) -> dict[str, Any]:
    st = path.stat()
    return {"path": str(path), "size": st.st_size, "mtime_ns": st.st_mtime_ns}


def _probe(verified: bool, how: str, detail: str, facts: Any) -> ProbeResult:
    return ProbeResult(
        verified=verified,
        checked_how=how,
        evidence_digest=_digest({"how": how, "verified": verified, "facts": facts}),
        detail=detail,
    )


def _files_in(directory: Path) -> list[Path]:
    return sorted(p for p in directory.iterdir() if p.is_file())


def _ext_match(path: Path, extension: str | None) -> bool:
    if not extension:
        return True
    want = extension.lower() if extension.startswith(".") else f".{extension.lower()}"
    return path.suffix.lower() == want


class ReadOnlyOsStatProbes:
    """Read-only checks of paths an instruction named.

    Only ``os.stat``, ``Path.exists``/``is_dir``/``iterdir`` and reads are
    used. A missing path yields ``verified=False``, never an exception.
    """

    @staticmethod
    def extract_referenced_paths(instruction: str) -> list[str]:
        """Return quoted or rooted (``/``, ``~``, ``C:\\``) paths in the text."""
        found: dict[str, None] = {}
        for m in _PATH_RE.finditer(instruction):
            raw = (m.group(1) or m.group(2) or "").rstrip(".,;:")
            if raw:
                found.setdefault(raw, None)
        return list(found)

    @staticmethod
    def check_file_exists_and_contains(
        path: str | os.PathLike[str], expected_substrings: Iterable[str] = ()
    ) -> ProbeResult:
        p = Path(path).expanduser()
        wanted = list(expected_substrings)
        how = "os.stat + read-only text read"
        if not p.is_file():
            return _probe(
                False, how, f"{p} does not exist or is not a file", {"path": str(p)}
            )
        facts = _stat_facts(p)
        if facts["size"] > _MAX_READ_BYTES and wanted:
            return _probe(False, how, f"{p} is too large to read", facts)
        data = p.read_bytes() if wanted or facts["size"] <= _MAX_READ_BYTES else b""
        facts["sha256"] = hashlib.sha256(data).hexdigest() if data else None
        text = data.decode("utf-8", errors="replace")
        absent = [s for s in wanted if s not in text]
        facts["matched"] = [s for s in wanted if s in text]
        facts["absent"] = absent
        if absent:
            return _probe(
                False, how, f"{p} lacks {len(absent)} expected substring(s)", facts
            )
        if wanted:
            return _probe(
                True, how, f"{p} exists and holds all {len(wanted)} substring(s)", facts
            )
        return _probe(True, "os.stat", f"{p} exists ({facts['size']} bytes)", facts)

    @staticmethod
    def check_folder_contains_and_parent_cleared(
        target_dir: str | os.PathLike[str],
        parent_dir: str | os.PathLike[str],
        extension: str | None = None,
        expected_names: Iterable[str] = (),
    ) -> ProbeResult:
        """Confirm files were moved from ``parent_dir`` into ``target_dir``.

        The moved set is ``expected_names`` if given, else the files in
        ``target_dir`` matching ``extension``. Verified when every moved file is
        in the target, none remains directly in the parent, and (with an
        extension) no matching file is left in the parent.
        """
        target = Path(target_dir).expanduser()
        parent = Path(parent_dir).expanduser()
        how = "read-only directory listing + os.stat"
        if not target.is_dir():
            return _probe(
                False,
                how,
                f"target {target} is not a directory",
                {"target": str(target)},
            )
        if not parent.is_dir():
            return _probe(
                False,
                how,
                f"parent {parent} is not a directory",
                {"parent": str(parent)},
            )
        names = list(expected_names)
        target_files = {
            f.name: f for f in _files_in(target) if _ext_match(f, extension)
        }
        try:
            target_resolved = target.resolve()
            parent_files = {
                f.name: f for f in _files_in(parent) if f.resolve() != target_resolved
            }
        except OSError as exc:
            return _probe(
                False, how, f"cannot list {parent}: {exc}", {"parent": str(parent)}
            )
        moved = names or sorted(target_files)
        in_target = [n for n in moved if n in target_files]
        absent_from_target = [n for n in moved if n not in target_files]
        left_in_parent = sorted(
            n
            for n, f in parent_files.items()
            if n in moved or (extension and _ext_match(f, extension))
        )
        facts = {
            "target": str(target),
            "parent": str(parent),
            "extension": extension,
            "target_files": [_stat_facts(target_files[n]) for n in in_target],
            "absent_from_target": absent_from_target,
            "left_in_parent": left_in_parent,
        }
        if not moved:
            return _probe(False, how, f"{target} holds no matching files", facts)
        if absent_from_target:
            return _probe(
                False,
                how,
                f"{len(absent_from_target)} file(s) missing from {target}",
                facts,
            )
        if left_in_parent:
            return _probe(
                False,
                how,
                f"{len(left_in_parent)} matching file(s) still in {parent}",
                facts,
            )
        return _probe(
            True, how, f"{len(in_target)} file(s) in {target}; {parent} cleared", facts
        )

    @staticmethod
    def check_file_hidden_attribute(path: str | os.PathLike[str]) -> ProbeResult:
        """Hidden means a dotfile name, macOS ``UF_HIDDEN`` or Windows
        ``FILE_ATTRIBUTE_HIDDEN``, all read from ``os.stat``."""
        p = Path(path).expanduser()
        how = "os.stat hidden attribute"
        try:
            st = p.stat()
        except OSError:
            return _probe(False, how, f"{p} does not exist", {"path": str(p)})
        dotfile = p.name.startswith(".") and p.name not in (".", "..")
        bsd_hidden = bool(getattr(st, "st_flags", 0) & getattr(stat, "UF_HIDDEN", 0))
        win_hidden = bool(
            getattr(st, "st_file_attributes", 0)
            & getattr(stat, "FILE_ATTRIBUTE_HIDDEN", 0)
        )
        facts = {
            "path": str(p),
            "platform": sys.platform,
            "dotfile": dotfile,
            "uf_hidden": bsd_hidden,
            "file_attribute_hidden": win_hidden,
        }
        hidden = dotfile or bsd_hidden or win_hidden
        how_parts = [
            n
            for n, v in (
                ("dotfile", dotfile),
                ("UF_HIDDEN", bsd_hidden),
                ("FILE_ATTRIBUTE_HIDDEN", win_hidden),
            )
            if v
        ]
        detail = (
            f"{p} is hidden ({', '.join(how_parts)})"
            if hidden
            else f"{p} is not hidden"
        )
        return _probe(hidden, how, detail, facts)


extract_prompt_obligations = PromptDeliverableChecker.extract_prompt_obligations
verify_text_deliverable = PromptDeliverableChecker.verify_text_deliverable
parse_cdp_save_response = PassiveWireReceiptParser.parse_cdp_save_response
extract_referenced_paths = ReadOnlyOsStatProbes.extract_referenced_paths
check_file_exists_and_contains = ReadOnlyOsStatProbes.check_file_exists_and_contains
check_folder_contains_and_parent_cleared = (
    ReadOnlyOsStatProbes.check_folder_contains_and_parent_cleared
)
check_file_hidden_attribute = ReadOnlyOsStatProbes.check_file_hidden_attribute
