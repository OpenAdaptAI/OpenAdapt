"""Independent cross-rail read-back oracles (SQLite RO, PDF content stream, cross-tab DOM).

Provides verifiable post-commit read-back channels without relying on same-screen
success banners:
  - read_sqlite_ro: opens a SQLite database strictly read-only (URI mode=ro) and
    verifies expected field values against queried rows.
  - extract_pdf_visible_text / verify_pdf_readback: pure-stdlib PDF content-stream
    extractor that filters invisible text render modes (3 Tr, 7 Tr) and checks
    expected fields via token-boundary matching.
  - verify_cross_tab_dom: reloads the target page and reads it, binding the
    proof to that one page (other open tabs never supply values).
"""

from __future__ import annotations

import re
import sqlite3
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence
from urllib.parse import urlparse

from openadapt_kernel._evidence import Verdict, evaluate_field, match_field
from openadapt_kernel.ledger import ReadBackProof

_STREAM_RE = re.compile(rb"stream\r?\n(.*?)\r?\nendstream", re.DOTALL)
_TOKEN_RE = re.compile(
    r"\((?:\\.|[^\\()])*\)|\[(?:\\.|[^\\\[\]])*\]\s*TJ|\b\d+\s+Tr\b"
)
_DOM_EXTRACT_JS = """() => {
  const bindings = [];
  const labelFor = (el) => {
    const aria = el.getAttribute && el.getAttribute('aria-label');
    if (aria) return aria.trim();
    if (el.id) {
      const l = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
      if (l) return (l.innerText || l.textContent || '').trim();
    }
    const p = el.closest && el.closest('label');
    return p ? (p.innerText || p.textContent || '').trim() : '';
  };
  for (const el of document.querySelectorAll('input,textarea,select')) {
    const opt = el.tagName === 'SELECT' && el.selectedOptions && el.selectedOptions[0];
    const alt = opt ? String(opt.text || '').trim() : '';
    const keys = [el.name, el.id, el.getAttribute('data-testid'), labelFor(el)].filter(Boolean);
    bindings.push({key: keys.join(' '), keys, val: String(el.value || ''), alt});
  }
  for (const dt of document.querySelectorAll('dt')) {
    const dd = dt.nextElementSibling;
    if (dd && dd.tagName === 'DD') bindings.push({key: (dt.innerText || '').trim(), val: (dd.innerText || '').trim()});
  }
  for (const tr of document.querySelectorAll('tr')) {
    const cells = tr.querySelectorAll('th,td');
    if (cells.length >= 2) bindings.push({key: (cells[0].innerText || '').trim(), val: (cells[1].innerText || '').trim()});
  }
  for (const el of document.querySelectorAll('[data-field],[data-testid]')) {
    const k = el.getAttribute('data-field') || el.getAttribute('data-testid') || '';
    const v = (el.innerText || el.textContent || '').trim();
    if (k && v) bindings.push({key: k, val: v});
  }
  return { text: (document.body && document.body.innerText) || '', bindings };
}"""


@dataclass
class OracleVerdict:
    verified: bool
    channel: str
    locator: str
    cited_substrings: List[str] = field(default_factory=list)
    missing_fields: List[str] = field(default_factory=list)
    external_ref: Optional[str] = None

    def to_proof(self) -> ReadBackProof:
        if not self.verified:
            raise ValueError("Cannot convert unverified OracleVerdict to ReadBackProof")
        if self.channel in ("active_dom", "caller_supplied"):
            raise ValueError(f"A {self.channel} read is not a read-back proof")
        return ReadBackProof(
            channel=self.channel,  # type: ignore[arg-type]
            url_or_locator=self.locator,
            cited_substrings=self.cited_substrings,
            external_ref=self.external_ref,
        )


def _key_aliases(key: str) -> List[str]:
    base = key.strip()
    parts = [p for p in re.split(r"[\s_-]+", base) if len(p) >= 3]
    out = [base, base.replace("_", " "), base.replace("-", " ")]
    for p in parts:
        if p.lower() not in {x.lower() for x in out}:
            out.append(p)
    return [a for a in out if a]


def _binding_key_score(key: str, binding_key: str) -> float:
    """How well a binding's key names ``key``.

    2 when its words are exactly the key's words (``member_id``, ``Member
    ID``). Otherwise, when every one of its words is one of the key's, the
    share of the key's words it has, if at least half (``State`` for
    ``state_code``). A word that isn't the key's names another field, before
    or after it: ``Previous Member ID``, ``member_id_old`` and ``Member ID
    (previous)`` are not ``member_id`` and score 0.
    """
    btoks = re.findall(r"[a-z0-9]+", binding_key.lower())
    ktoks = re.findall(r"[a-z0-9]+", key.lower())
    if not btoks or not ktoks:
        return 0.0
    if btoks == ktoks:
        return 2.0
    key_set = set(ktoks)
    if not set(btoks) <= key_set:
        return 0.0
    share = len(set(btoks)) / len(key_set)
    return share if share >= 0.5 else 0.0


def _binding_keys(binding: Dict[str, Any]) -> List[str]:
    """A binding's key names: ``keys`` when the page gave each one apart (an
    input's name, id, test id and label), else ``key``."""
    keys = binding.get("keys")
    if isinstance(keys, (list, tuple)) and keys:
        return [str(k) for k in keys if k]
    return [str(binding.get("key") or "")]


def _binding_verdict(key: str, val: str, field_bindings: Sequence[Dict[str, str]]) -> Optional[Verdict]:
    """The verdict from structured key/value bindings, or None if none name ``key``.

    Each binding's value is one whole field: it matches only when it equals the
    expected value (a select's option text counts as its value). Two bindings
    for the key with different values are ``AMBIGUOUS``.
    """
    scored: List[tuple[float, List[str]]] = []
    for b in field_bindings:
        names = [k for k in _binding_keys(b) if k]
        candidates = [
            " ".join(str(c).split()) for c in (b.get("val"), b.get("alt")) if c is not None
        ]
        candidates = [c for c in candidates if c]
        score = max((_binding_key_score(key, k) for k in names), default=0.0)
        if candidates and score:
            scored.append((score, candidates))
    best = max((score for score, _ in scored), default=0.0)
    # Only the bindings that name the key best: "Claim Code", not "Member Code".
    chosen = [candidates for score, candidates in scored if score == best]
    seen = [candidates[0].lower() for candidates in chosen]
    verdicts = [
        Verdict.MATCH
        if any(match_field(val, c) is Verdict.MATCH for c in candidates)
        else Verdict.MISMATCH
        for candidates in chosen
    ]
    if not verdicts:
        return None
    if set(verdicts) == {Verdict.MATCH}:
        return Verdict.MATCH
    return Verdict.AMBIGUOUS if len(set(seen)) > 1 else Verdict.MISMATCH


def field_verdict(
    key: str,
    val: str,
    text: str,
    *,
    field_bindings: Sequence[Dict[str, str]] = (),
) -> Verdict:
    """Judge one expected field with the shared strict matcher (``_evidence``).

    Structured bindings decide first. Then the value bound to the key, or to
    one of its aliases (``state_code`` -> ``State``), in ``text``. Without a
    binding the whole text must equal the value; a value merely found in the
    text is ``AMBIGUOUS`` and never cited.
    """
    bound = _binding_verdict(key, val, field_bindings)
    if bound is not None:
        return bound
    results = [evaluate_field(val, text, label=alias) for alias in _key_aliases(key)]
    labelled = [r for r in results if r.basis == "label"]
    if labelled:
        if all(r.verdict is Verdict.MATCH for r in labelled):
            return Verdict.MATCH
        return Verdict.AMBIGUOUS if any(
            r.verdict is not Verdict.MISMATCH for r in labelled
        ) else Verdict.MISMATCH
    return evaluate_field(val, text).verdict


def token_boundary_check(
    expected_fields: Dict[str, str],
    text: str,
    *,
    field_bindings: Sequence[Dict[str, str]] = (),
) -> tuple[List[str], List[str]]:
    """Return (cited_values, missing_keys) under the shared strict matcher.

    A value is cited only on ``MATCH``: bound to its key or an alias
    (``State: CA``, ``quantity=1``), equal to a structured binding, or the
    whole text. A value found inside longer text, a key with two values, or a
    value inside a longer token (``250`` in ``$1,250.00``, ``John Smith`` in
    ``John Smith-Jones``) is missing.
    """
    raw = text or ""
    cited: List[str] = []
    missing: List[str] = []
    for key, val in expected_fields.items():
        v = str(val).strip()
        if not v:
            continue
        if field_verdict(key, v, raw, field_bindings=field_bindings) is Verdict.MATCH:
            cited.append(v)
        else:
            missing.append(key)
    return cited, missing


def verify_sqlite_ro(
    db_path: Path,
    query: str,
    params: Sequence[Any],
    expected_fields: Dict[str, str],
    *,
    ref_column: Optional[str] = None,
) -> OracleVerdict:
    """Query a local SQLite database strictly in read-only mode (URI mode=ro)."""
    uri = f"file:{db_path.resolve()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    try:
        cur = conn.execute(query, tuple(params))
        rows = [dict(r) for r in cur.fetchall()]
    finally:
        conn.close()

    if not rows:
        return OracleVerdict(
            verified=False,
            channel="sql_read",
            locator=f"sqlite://{db_path.name}",
            missing_fields=list(expected_fields.keys()),
        )

    latest = rows[-1]
    row_text = " ".join(f"{k}={v}" for k, v in latest.items() if v is not None)
    columns = [{"key": str(k), "val": str(v)} for k, v in latest.items() if v is not None]
    cited, missing = token_boundary_check(expected_fields, row_text, field_bindings=columns)
    ext_ref = str(latest[ref_column]) if ref_column and ref_column in latest and latest[ref_column] is not None else None
    return OracleVerdict(
        verified=(len(missing) == 0 and len(cited) > 0),
        channel="sql_read",
        locator=f"sqlite://{db_path.name}",
        cited_substrings=cited,
        missing_fields=missing,
        external_ref=ext_ref,
    )


def _unescape_pdf_string(raw: str) -> str:
    return (
        raw.replace(r"\(", "(")
        .replace(r"\)", ")")
        .replace(r"\\", "\\")
        .replace(r"\n", " ")
        .replace(r"\r", " ")
    )


def extract_pdf_visible_text(pdf_bytes: bytes) -> str:
    """Extract visible text from raw or FlateDecode PDF streams, filtering 3 Tr / 7 Tr invisible text."""
    chunks: List[str] = []
    streams = _STREAM_RE.findall(pdf_bytes)
    payloads: List[bytes] = list(streams) if streams else [pdf_bytes]

    for raw_stream in payloads:
        decoded_bytes = raw_stream
        try:
            decoded_bytes = zlib.decompress(raw_stream)
        except zlib.error:
            pass
        text = decoded_bytes.decode("latin-1", errors="ignore")
        render_mode = 0
        for match in _TOKEN_RE.finditer(text):
            tok = match.group(0)
            if tok.endswith("Tr"):
                try:
                    render_mode = int(tok.split()[0])
                except ValueError:
                    render_mode = 0
                continue
            # Render mode 3 (invisible) and 7 (clip-only) are excluded to block hidden-text spoofing
            if render_mode in (3, 7):
                continue
            if tok.startswith("(") and tok.endswith(")"):
                chunks.append(_unescape_pdf_string(tok[1:-1]))
            elif tok.startswith("["):
                inner = re.findall(r"\((?:\\.|[^\\()])*\)", tok)
                chunks.append("".join(_unescape_pdf_string(s[1:-1]) for s in inner))
    return " ".join(c for c in chunks if c.strip())


def verify_pdf_readback(
    pdf_path: Path,
    expected_fields: Dict[str, str],
    *,
    ref_pattern: Optional[str] = None,
) -> OracleVerdict:
    """Verify expected fields against visible text extracted from a confirmation PDF."""
    visible = extract_pdf_visible_text(pdf_path.read_bytes())
    cited, missing = token_boundary_check(expected_fields, visible)
    ext_ref: Optional[str] = None
    if ref_pattern:
        m = re.search(ref_pattern, visible)
        if m:
            ext_ref = m.group(1) if m.groups() else m.group(0)
    return OracleVerdict(
        verified=(len(missing) == 0 and len(cited) > 0),
        channel="pdf_stream",
        locator=f"pdf://{pdf_path.name}",
        cited_substrings=cited,
        missing_fields=missing,
        external_ref=ext_ref,
    )


def _origin_of(url: str) -> str:
    p = urlparse(url or "")
    return f"{p.scheme.lower()}://{p.netloc.lower()}" if p.scheme and p.netloc else ""


def _origin_matches(tab_url: str, target_origin: str) -> bool:
    tp, op = urlparse(tab_url or ""), urlparse(target_origin or "")
    if not tp.scheme or not tp.netloc or not op.scheme or not op.netloc:
        return False
    if op.port is not None:
        return tp.scheme.lower() == op.scheme.lower() and tp.netloc.lower() == op.netloc.lower()
    return tp.scheme.lower() == op.scheme.lower() and (tp.hostname or "").lower() == (op.hostname or "").lower()


def verify_cross_tab_dom(
    page: Any,
    expected_fields: Dict[str, str],
    *,
    reload_active: bool = True,
    target_origin: Optional[str] = None,
    structured_bindings: Optional[Dict[str, str]] = None,
) -> OracleVerdict:
    """Verify expected fields on the target page, read after a reload.

    The proof is bound to the one page that supplied the values: the active
    page, reloaded. Other open tabs are never pooled in, since an untouched
    sibling tab can show the values without the save having kept them. The
    verdict's channel is ``fresh_reload`` only when the reload ran; without
    it (``reload_active=False``, the pre-commit check) or with values the
    caller supplied (``structured_bindings``) the channel is one the receipt
    bridge doesn't grade, so it can never become a proof.
    """
    if reload_active:
        page.reload(wait_until="domcontentloaded")
        page.wait_for_timeout(120)
    if structured_bindings:
        channel = "caller_supplied"
    else:
        channel = "fresh_reload" if reload_active else "active_dom"

    active_url = str(getattr(page, "url", "") or "")
    active_origin = _origin_of(active_url)
    if target_origin and active_origin and not _origin_matches(active_url, target_origin):
        return OracleVerdict(
            verified=False,
            channel=channel,
            locator=active_url,
            missing_fields=list(expected_fields.keys()),
        )

    text = ""
    bindings: List[Dict[str, str]] = [
        {"key": k, "val": str(v)} for k, v in (structured_bindings or {}).items()
    ]
    try:
        if not page.is_closed():
            snap = page.evaluate(_DOM_EXTRACT_JS) or {}
            text = str(snap.get("text") or "")
            bindings.extend(snap.get("bindings") or [])
    except Exception:
        text = ""

    cited, missing = token_boundary_check(expected_fields, text, field_bindings=bindings)
    return OracleVerdict(
        verified=(len(missing) == 0 and len(cited) > 0),
        channel=channel,
        locator=active_url,
        cited_substrings=cited,
        missing_fields=missing,
    )
