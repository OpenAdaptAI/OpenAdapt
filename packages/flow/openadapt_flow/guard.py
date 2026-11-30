"""Guarded save: Flow's transaction contract around one write by any agent.

A computer-use agent, a script, or a person does the typing and clicks Save.
The guard does three things around that one write and makes no model calls:

* :meth:`GuardedSave.begin` checks that the record the task names is the one
  open on the screen (identity gate), then reads the system of record so a new
  row can be told from an old one (the verify-run baseline).
* :meth:`Guard.commit` holds the write until a person approves it, when the
  approval mode says so, using the same ``item-approval`` files Desktop and
  the phone portal answer. It then records, once per task, that the write may
  now happen.
* :meth:`Guard.confirm` reads the system of record again, independently of the
  screen, through :func:`openadapt_flow.verify_run.verify_run`, and returns
  ``VERIFIED``, ``REFUTED`` or ``RECONCILIATION_REQUIRED`` with an
  ``openadapt.effect-receipt/v1`` receipt.

When the task says where its values came from (``provenance`` and the
``sources`` it cites), :meth:`GuardedSave.begin` reads the sources a second,
independent way. A value the second reading does not confirm sends the save
to a person, whatever the approval mode, and :meth:`Guard.confirm` compares
the saved record with the source document, not only with the task.

Once a task has been committed it is never committed again. ``VERIFIED`` means
it is done; any other verdict means a person must look at the record, and
:meth:`GuardedSave.begin` refuses the task until they do.

The task (which record, which values) comes from whoever assigned the work,
not from the agent: the agent can't choose what it is checked against.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Literal, Mapping, Optional

from openadapt_flow.runtime.effects.readback_values import (
    compare_value,
    normalize_value,
)
from openadapt_flow.runtime.identity import normalize_structured
from openadapt_flow.verify_run import (
    VerifyConfig,
    capture_baseline,
    load_verify_config,
    verify_run,
    write_result,
)

GUARD_TASK_SCHEMA = "openadapt.guard-task/v1"
GUARD_RECORD_SCHEMA = "openadapt.guarded-save/v1"
APPROVAL_MODES = ("each_item", "not_gated")
ApprovalSetting = Literal["each_item", "not_gated"]

_OPAQUE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$")
_TASK_KEYS = {"schema_version", "task_id", "expected_record", "intended_fields"}
_TASK_OPTIONAL = {"authorization_ref", "provenance", "sources"}


class GuardVerdict(str, Enum):
    """What the system of record shows after a committed write."""

    #: The intended record, exactly as declared, read from the system of record.
    VERIFIED = "VERIFIED"
    #: The store was read and shows a different write (a duplicate, a wrong
    #: value). Don't retry; a person fixes the record.
    REFUTED = "REFUTED"
    #: The store doesn't show the write, or couldn't be read. The write may
    #: still land, so a retry could save it twice. Don't retry; a person checks.
    RECONCILIATION_REQUIRED = "RECONCILIATION_REQUIRED"


class GuardRefused(Exception):
    """The guard refused a step. Nothing may be written. ``code`` is closed."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class GuardTask:
    """One write, as the person or system that assigned it describes it.

    ``expected_record`` names the record the write belongs to (a patient id,
    a name, a date of birth). Every value must be visible on the open record
    before the write. ``intended_fields`` holds the values the write saves.
    Both are bound by name into the effect contract in ``verify.yaml``.
    """

    task_id: str
    expected_record: Mapping[str, str]
    intended_fields: Mapping[str, Any]
    authorization_ref: str = ""
    #: Where each value came from (``openadapt.param-provenance/v1``).
    provenance: Optional[Any] = None
    #: The source documents the provenance cites, by ``sha256:`` of their bytes.
    documents: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.task_id, str) or not _OPAQUE.match(self.task_id):
            raise GuardRefused(
                "task_invalid", "task_id must be an opaque id (8-128 of A-Za-z0-9._:-)"
            )
        if not self.expected_record:
            raise GuardRefused("task_invalid", "expected_record names no field")
        for name, value in self.expected_record.items():
            if not isinstance(value, str) or not normalize_structured(value):
                raise GuardRefused(
                    "task_invalid", f"expected_record.{name} must be non-empty text"
                )
        overlap = set(self.expected_record) & set(self.intended_fields)
        if overlap:
            raise GuardRefused(
                "task_invalid",
                "a field is in both expected_record and intended_fields: "
                + ", ".join(sorted(overlap)),
            )

    @property
    def params(self) -> dict[str, Any]:
        return {**self.expected_record, **self.intended_fields}

    @property
    def authorization(self) -> str:
        return self.authorization_ref or self.task_id


def load_task(path: str | Path) -> GuardTask:
    """Read an ``openadapt.guard-task/v1`` JSON file."""

    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise GuardRefused("task_unreadable", f"cannot read task {path}") from exc
    if not isinstance(raw, dict) or raw.get("schema_version") != GUARD_TASK_SCHEMA:
        raise GuardRefused("task_invalid", f"task must be an {GUARD_TASK_SCHEMA} file")
    if not _TASK_KEYS <= set(raw) <= _TASK_KEYS | _TASK_OPTIONAL:
        raise GuardRefused(
            "task_invalid", "task must hold exactly " + ", ".join(sorted(_TASK_KEYS))
        )
    if not isinstance(raw["expected_record"], dict) or not isinstance(
        raw["intended_fields"], dict
    ):
        raise GuardRefused(
            "task_invalid", "expected_record and intended_fields are objects"
        )
    provenance = None
    documents: dict[str, Any] = {}
    if "provenance" in raw:
        from openadapt_flow.provenance import ProvenanceFile, read_sources

        try:
            provenance = ProvenanceFile.model_validate(raw["provenance"])
            sources = raw.get("sources") or []
            if not isinstance(sources, list):
                raise ValueError("sources must be a list of paths")
            base = Path(path).resolve().parent
            documents = read_sources([base / str(p) for p in sources])
        except (OSError, ValueError) as exc:
            raise GuardRefused(
                "task_invalid", f"provenance or a source can't be read: {exc}"
            ) from exc
    elif "sources" in raw:
        raise GuardRefused("task_invalid", "sources needs provenance")
    task = GuardTask(
        task_id=raw["task_id"],
        expected_record=dict(raw["expected_record"]),
        intended_fields=dict(raw["intended_fields"]),
        authorization_ref=str(raw.get("authorization_ref") or ""),
        provenance=provenance,
        documents=documents,
    )
    if provenance is not None and provenance.matches(task.params):
        raise GuardRefused(
            "task_invalid",
            "the task's values differ from the values its provenance records: "
            + ", ".join(provenance.matches(task.params)),
        )
    return task


#: Punctuation that joins the characters on its two sides into one token:
#: ``Smith-Jones``, ``1,250``, ``250.00``, ``a/b``, ``jane@x``, ``O'Neil``.
#: A colon joins only two digits (``10:30``), so ``MRN:P1`` still reads.
_JOINERS = frozenset("-‐‑–,./\\'’@&+_")
#: Minus signs as people type them: hyphen-minus, minus, hyphen, non-breaking
#: hyphen, figure dash, en dash, em dash, and the small and full-width
#: hyphen-minus.
_MINUS = "-\u2212\u2010\u2011\u2012\u2013\u2014\ufe63\uff0d"
#: The same, escaped for a regex character class.
_MINUS_CLASS = re.escape(_MINUS)
#: A currency sign, a sign or a decimal point right before a number is part
#: of that number: ``250`` is not in ``$250``, ``-250``, ``\u2013250`` or
#: ``.250``.
_NUMBER_LEAD = frozenset("$€£¥+±.(" + _MINUS)
#: One number as written: currency, sign or parentheses, grouping (commas, or
#: spaces between groups of three: ``250 000``), decimals.
_NUMBER_TOKEN = re.compile(
    r"(?:[$€£¥]|usd|cad|eur|gbp)?[^\S\n]?\(?[+" + _MINUS_CLASS + r"]?"
    r"(?:\d{1,3}(?: \d{3}(?!\d))+(?:,\d+)?|\d(?:[\d,]*\d)?)(?:\.\d+)?\)?"
    r"(?:[^\S\n]?(?:usd|cad|eur|gbp)(?!\w))?"
)
#: A token that is only a number (``250``, ``$1,250.00``, ``-12``).
_PLAIN_NUMBER = re.compile(r"[$€£¥(+" + _MINUS_CLASS + r"]?\d[\d,.]*")
#: After a label: an explicit separator on the same line ...
_LABEL_SEPARATOR = re.compile(r"[^\S\n]*[:=#][^\S\n]*")
#: ... or only whitespace.
_LABEL_SPACE = re.compile(r"\s+")
#: A generational suffix: ``John Smith, Jr.`` is not ``John Smith``.
_NAME_SUFFIX = r"[^\S\n]*(?:jr|sr|ii|iii|iv|v|vi)\b"
#: What may follow a labelled text value on its line: the line's end, a
#: separator, or the next one-word label (``Name: Jane Sample DOB: ...``).
#: Anything else (``Name: John Smith Jones``, ``Name: John Smith, Jr.``)
#: means the label shows a longer value.
_VALUE_END = re.compile(
    r"[^\S\n]*(?:\n|$|[|;\u2013\u2014]|,(?!" + _NAME_SUFFIX + r")"
    r"|\((?!" + _NAME_SUFFIX + r")|-(?:\s|$)|[^\s:=#]+[^\S\n]*[:=#])"
)


def _whole_token(text: str, start: int, end: int) -> bool:
    """Whether ``text[start:end]`` stands alone, not joined to a neighbour."""

    before = text[start - 1] if start > 0 else ""
    before2 = text[start - 2] if start > 1 else ""
    after = text[end] if end < len(text) else ""
    after2 = text[end + 1] if end + 1 < len(text) else ""
    first, last = text[start], text[end - 1]
    if before and (before.isalnum() or before == "_"):
        return False
    if after and (after.isalnum() or after == "_"):
        return False
    if before in _JOINERS and before2.isalnum():
        return False
    if after in _JOINERS and after2.isalnum():
        return False
    if before == ":" and before2.isdigit() and first.isdigit():
        return False
    if after == ":" and after2.isdigit() and last.isdigit():
        return False
    if first.isdigit() and before in _NUMBER_LEAD:
        return False
    # "250 000" and "1 250,00" are one number: a space between digit groups
    # of three joins them like a comma does.
    tokens = text[start:end].split()
    if (
        after == " "
        and _PLAIN_NUMBER.fullmatch(tokens[-1])
        and re.match(r" \d{3}(?!\d)", text[end:])
    ):
        return False
    if (
        before == " "
        and before2.isdigit()
        and re.match(r"\d{3}(?!\d)", tokens[0])
        and _PLAIN_NUMBER.fullmatch(tokens[0])
    ):
        return False
    # "250%" is a rate, not 250. "250." ending a sentence is still 250.
    return not (last.isdigit() and after == "%")


def _leading_zero(value: str) -> bool:
    return re.match(r"^[+-]?0\d", value) is not None


def _is_number(value: str) -> bool:
    return normalize_value(value, "currency") is not None and not _leading_zero(value)


def _is_date(value: str) -> bool:
    return compare_value(value, value, kind="date", source="structure") != "mismatch"


def _code_shape(value: str) -> Optional[re.Pattern[str]]:
    """For a code that mixes letters and digits (``MRN-104``, ``p1``,
    ``AC1042``, ``MRN 104``), a pattern for other codes of its shape: the
    same letters and punctuation, any digits. None for anything else,
    dates included."""

    if _is_date(value):
        return None
    if not (any(c.isalpha() for c in value) and any(c.isdigit() for c in value)):
        return None
    parts = re.split(r"(\d+|\s+)", value)
    return re.compile(
        "".join(
            r"\d+" if p.isdigit() else r"\s+" if p.isspace() else re.escape(p)
            for p in parts
            if p
        )
    )


def _occurrences(text: str, value: str) -> dict[int, int]:
    """Where ``value`` starts in ``text`` as whole tokens, and where it ends.

    Both are casefolded. A value that is a number also matches the same
    number written another way (``1,250.00`` for ``1250``), compared by
    :func:`compare_value`: sign, currency and grouping count, so ``250`` is
    not ``-250``, ``(250)`` or ``$1,250.00``. A value with a leading zero
    (``0012``) is an identifier and only matches as written.
    """

    pattern = r"\s+".join(re.escape(part) for part in value.split())
    found = {
        m.start(): m.start() + len(m.group(1))
        for m in re.finditer(rf"(?=({pattern}))", text)
        if _whole_token(text, m.start(), m.start() + len(m.group(1)))
    }
    if _is_number(value):
        for m in _NUMBER_TOKEN.finditer(text):
            token = m.group().strip()
            begin = m.start() + (len(m.group()) - len(m.group().lstrip()))
            if (
                not _leading_zero(token.lstrip("$€£¥(").lstrip())
                and _whole_token(text, begin, begin + len(token))
                and compare_value(token, value, kind="currency", source="structure")
                == "match"
            ):
                found.setdefault(begin, begin + len(token))
    return found


def _label_pattern(field_name: str) -> Optional[re.Pattern[str]]:
    """The field's name as a screen label: ``patient_id`` reads ``Patient
    ID``, ``patient-id`` or ``PatientID``; ``dateOfBirth`` reads ``Date of
    birth``. No synonyms: a field is only bound by its own name."""

    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", field_name)
    words = [w.casefold() for w in re.split(r"[\s_\-.]+", spaced) if w]
    if not words:
        return None
    joined = r"[\s_\-]*".join(re.escape(w) for w in words)
    return re.compile(rf"(?<!\w){joined}(?!\w)")


def _same_kind(candidate: str, value: str, shape: Optional[re.Pattern[str]]) -> bool:
    """Whether ``candidate`` is plainly another value of ``value``'s kind
    (another date, number or code of the same shape). Text is never judged
    this way: a label followed by a word may be a column heading."""

    if shape is not None:
        return shape.fullmatch(candidate) is not None
    if _is_date(value):
        return _is_date(candidate)
    if _is_number(value):
        return normalize_value(candidate, "currency") is not None
    return False


def _bindings(
    text: str,
    label: re.Pattern[str],
    value: str,
    occurrences: Mapping[int, int],
    shape: Optional[re.Pattern[str]],
) -> set[str]:
    """What the field's label shows on screen.

    ``bound``: the label, an explicit separator and the expected value on
    one line (``MRN: MRN-104``). Only this marks the open record's own value.
    ``other``: the label shows a different value. A label followed only by
    whitespace, or by its value on the next line, may show ``other`` but
    never ``bound``: a search echo (``Results for MRN MRN-104``) or a column
    heading reads the same way. It shows ``other`` only for a value of the
    same kind (a date, number or code), never a word.
    """

    found: set[str] = set()
    width = len(value.split())
    is_text = shape is None and not _is_date(value) and not _is_number(value)
    for m in label.finditer(text):
        sep = _LABEL_SEPARATOR.match(text, m.end())
        if sep is not None:
            at = sep.end()
            if at < len(text) and text[at] not in "\n|":
                # "MRN: MRN-104": whatever is on the line is the bound value.
                end = occurrences.get(at)
                if end is None:
                    found.add("other")
                elif is_text and not _VALUE_END.match(text, end):
                    found.add("other")  # "Name: John Smith Jones"
                else:
                    found.add("bound")
                continue
            if at >= len(text) or text[at] == "|":
                continue  # "MRN: |": a blank field
            # "DOB:" then a line break: the value is on the next line, or the
            # field is blank (innerText leaves out a form input's value) and
            # the next line is another label. Judge the next line like a
            # label followed only by whitespace.
            at = _LABEL_SPACE.match(text, at).end()  # type: ignore[union-attr]
        else:
            space = _LABEL_SPACE.match(text, m.end())
            if space is None:
                continue  # "MRN-104": the label is part of a token
            at = space.end()
        if at in occurrences:
            continue
        candidate = " ".join(text[at:].split()[:width]).strip(".,;:)")
        if candidate and _same_kind(candidate, value, shape):
            found.add("other")  # "DOB 1975-05-05" when 1980-01-01 is expected
    return found


def _conflicting_code(text: str, value: str, shape: re.Pattern[str]) -> bool:
    """Whether another code of the value's shape stands alone on screen."""

    return any(
        m.group() != value and _whole_token(text, m.start(), m.end())
        for m in shape.finditer(text)
    )


def check_identity(
    expected_record: Mapping[str, str], screen_text: Optional[str]
) -> tuple[Literal["verified", "mismatch", "unreadable"], list[str]]:
    """Whether every expected value is on the open record's screen text.

    ``screen_text`` is the structured text of what is open (an accessibility
    tree, the DOM's text, or OCR), read by the agent's harness, not described
    by the model. Case and runs of whitespace are ignored
    (:func:`normalize_structured`, no OCR folding). Anything unsure is a
    mismatch, never verified. For each field:

    * The value must appear as whole tokens. A neighbouring letter or digit
      ends the match, and so does punctuation that joins it to one
      (``Smith-Jones``, ``1,250``, ``250.00``, ``MRN-104``): ``p1`` does not
      match ``p12``, ``Jane Sample`` does not match ``Jane Sampleton`` or
      ``Jane Sample-Jones``, and ``250`` does not match ``$1,250.00``.
    * A number matches only the same number, sign and currency included
      (:func:`readback_values.compare_value`): ``1250`` matches
      ``$1,250.00`` but ``250`` does not match ``-250``, ``\u2013250`` (an en
      dash as minus) or ``(250)``. A space between digit groups of three
      joins them, so ``250`` does not match ``250 000`` (a no-break or narrow
      no-break space counts too), and space-grouped amounts such as
      ``1 250,00`` never match. A value with a leading zero (``0012``)
      matches only as written.
    * The field's name is its label (``patient_id`` reads ``Patient ID:``).
      A label that shows another value is a mismatch, wherever else the
      expected value appears. With an explicit separator (``MRN: MRN-104``,
      ``MRN = ...``, ``MRN # ...``), whatever follows on the line is the
      shown value; for a name or other text it must end where the expected
      value ends (the line's end, a separator, or the next ``Label:``), so
      ``Name: John Smith Jones`` and ``Name: John Smith, Jr.`` refuse ``John
      Smith``. A label followed only by whitespace, or by its separator and
      a line break (``DOB:`` above ``1975-05-05``), shows another value only
      when that value is of the same kind (another date, number or code),
      never a word, which may be a column heading or the next label.
    * A code that mixes letters and digits (``MRN-104``, ``p1``, ``MRN 104``)
      is a mismatch when another code of its shape (``MRN-207``) also stands
      on screen, as in a worklist row beside the open chart. Only the field's
      label with an explicit separator and the expected code on the same
      line (``MRN: MRN-104``) overrides this; a search echo (``Results for
      MRN MRN-104``) or a column heading does not.

    Limits: text is not bound to fields without a label, so in flattened
    text ``John Smith`` still matches ``John Smith Jones``, and two plain
    numbers or two names for one field are told apart only by their labels.
    An explicit label on something other than the open record still wins:
    ``Results for MRN: MRN-104`` above an open chart for ``MRN-207``
    verifies ``MRN-104``. Any word followed by a colon ends a labelled
    name (``Name: John Smith Jones: ...`` verifies ``John Smith``). A code
    written with a hyphen and one written with a space (``MRN-207``,
    ``MRN 104``) are different shapes. A credit or debit marker after a
    number (``250 CR``) is not read as a sign.

    Returns the status and the names of the fields that were not found.
    Values are never returned.
    """

    if not normalize_structured(screen_text or ""):
        return "unreadable", sorted(expected_record)
    # Casefold without collapsing line breaks: a line ends a labelled value.
    text = "\n".join(
        " ".join(line.split()) for line in (screen_text or "").casefold().splitlines()
    )
    missing = []
    for name, raw in expected_record.items():
        value = normalize_structured(raw)
        occurrences = _occurrences(text, value)
        if not occurrences:
            missing.append(name)
            continue
        shape = _code_shape(value)
        label = _label_pattern(name)
        bound = _bindings(text, label, value, occurrences, shape) if label else set()
        if "other" in bound:
            missing.append(name)
        elif "bound" not in bound and shape and _conflicting_code(text, value, shape):
            missing.append(name)
    return ("mismatch" if missing else "verified"), sorted(missing)


def _sha256_hex(value: Any) -> str:
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _write_json(
    path: Path, payload: Mapping[str, Any], *, exclusive: bool = False
) -> None:
    """Write 0600 JSON. ``exclusive`` raises FileExistsError if it exists."""

    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(payload, indent=2, sort_keys=True).encode("utf-8")
    if exclusive:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        return
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
    os.replace(tmp, path)


@dataclass
class CommitResult:
    """``go``: the write may happen now. ``waiting_for_approval``: not yet."""

    status: Literal["go", "waiting_for_approval"]
    guard_id: str
    #: Set while waiting: what a person answers with
    #: ``openadapt-flow item-approval approve RUN_DIR --request-id ...``.
    approval_request_id: Optional[str] = None
    approval_request_sha256: Optional[str] = None
    approval_run_dir: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return {k: v for k, v in self.__dict__.items() if v is not None}


@dataclass
class GuardResult:
    """The verdict on one committed write. Never says to retry."""

    verdict: GuardVerdict
    guard_id: str
    task_id: str
    #: The receipt's ``outcome`` (``verified``, ``reconciliation_required``),
    #: or None when the store could not be read at all.
    outcome: Optional[str]
    receipt_path: Optional[str]
    receipt: Optional[dict[str, Any]] = None
    reason: Optional[str] = None
    retry_allowed: bool = False

    @property
    def what_to_do(self) -> str:
        if self.verdict is GuardVerdict.VERIFIED:
            return "Saved, and the system of record shows it. Nothing else to do."
        if self.verdict is GuardVerdict.REFUTED:
            return (
                "The system of record shows a different write than intended. "
                "Don't retry. A person must correct the record."
            )
        return (
            "The system of record doesn't show this save, or couldn't be read. "
            "It may still land. Don't retry. A person must check the record."
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict.value,
            "guard_id": self.guard_id,
            "task_id": self.task_id,
            "outcome": self.outcome,
            "receipt_path": self.receipt_path,
            "reason": self.reason,
            "retry_allowed": self.retry_allowed,
            "what_to_do": self.what_to_do,
        }


@dataclass
class GuardedSave:
    """Wraps one write at a time in the identity, approval and read-back checks.

    ``verify`` is the ``verify.yaml`` verify-run reads: the system-of-record
    verifier and the effect contract the write must produce. ``state_dir``
    holds each guard's files (its private baseline, approval request and
    receipt) and the per-task ledger that stops a second commit. When it is
    the runs folder the console watches, or a folder directly inside it, the
    phone portal shows its approval requests.
    """

    verify: VerifyConfig
    state_dir: Path
    approval: ApprovalSetting = "each_item"
    #: Where the approver roster (``approvers.json``) is read to check a
    #: person's signed answer. ``None``: ``$OPENADAPT_JIT_KEY_DIR`` or
    #: ``~/.openadapt/jit``. Keep it away from the agent this guard governs.
    key_dir: Optional[Path] = None
    #: The approver root this guard pins (approval_mode/approver_roster).
    #: ``config_only`` (the agent's guard server): it came from the deployment
    #: config and nothing the agent sets (the environment) can replace it.
    approver_root: Optional[str] = None
    config_only: bool = False
    #: A roster head from the deployment config the roster must extend.
    config_head: Optional[tuple[int, str]] = None
    #: Show each field's value now, the value saved and its source on the
    #: approval card (:mod:`openadapt_flow.agent_guard.approval_fields`).
    approval_fields: bool = True

    def __post_init__(self) -> None:
        if self.approval not in APPROVAL_MODES:
            raise ValueError("approval must be each_item or not_gated")
        self.state_dir = Path(self.state_dir)
        if self.key_dir is not None:
            self.key_dir = Path(self.key_dir)

    @classmethod
    def from_file(
        cls, verify_yaml: str | Path, state_dir: str | Path, **kwargs: Any
    ) -> "GuardedSave":
        return cls(load_verify_config(verify_yaml), Path(state_dir), **kwargs)

    def _ledger(self, task_id: str) -> Path:
        return self.state_dir / "tasks" / f"{task_id}.json"

    def task_state(self, task_id: str) -> Optional[dict[str, Any]]:
        """The ledger entry for a committed task, or None if never committed."""

        try:
            return json.loads(self._ledger(task_id).read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            # Unreadable: treat as committed with an unknown result.
            return {"state": "unknown"}

    def begin(
        self,
        task: GuardTask,
        *,
        screen_text: Optional[str],
        agent_id: str = "unidentified-agent",
    ) -> "Guard":
        """Check the open record and read the baseline. Raises :class:`GuardRefused`."""

        prior = self.task_state(task.task_id)
        if prior is not None:
            if prior.get("verdict") == GuardVerdict.VERIFIED.value:
                raise GuardRefused(
                    "already_saved", "this task was already saved and verified"
                )
            raise GuardRefused(
                "needs_reconciliation",
                "this task was already committed and its result is not verified; "
                "a person must check the record before anything else is written",
            )
        guard_id = f"guard-{secrets.token_hex(16)}"
        guard = Guard(self, task, guard_id, agent_id=agent_id)
        if task.provenance is not None and task.provenance.has_documents():
            # A second, independent reading of the sources. A value it does
            # not confirm goes to a person before anything is written.
            from openadapt_flow.provenance import cross_check, default_extractor

            check = cross_check(
                task.provenance, task.documents, default_extractor(task.provenance)
            )
            guard.source_check = check.status
            guard.source_held_fields = check.disagreements
        status, missing = check_identity(task.expected_record, screen_text)
        guard.identity = status
        if status != "verified":
            guard._save("refused_identity", reason=f"identity_{status}")
            raise GuardRefused(
                f"identity_{status}",
                "the open record does not match the task"
                + (f" (not found: {', '.join(missing)})" if missing else "")
                + "; nothing may be written",
            )
        try:
            baseline = capture_baseline(
                self.verify, task.params, guard.dir / "baseline.json"
            )
            reachable = bool(baseline["state"].get("reachable"))
            problem = "" if reachable else "unreachable"
        except Exception as exc:  # a bad config, or a store that can't be reached
            problem = type(exc).__name__
        if problem:
            # Without a baseline, a new row can't be told from an old one, so
            # the write could never be verified. Refuse before it happens.
            guard._save("refused_baseline", reason="baseline_unreadable")
            raise GuardRefused(
                "baseline_unreadable",
                f"the system of record could not be read before the write ({problem})",
            )
        guard._save("begun")
        return guard


@dataclass
class Guard:
    """One guarded write: ``begun`` -> ``committed`` -> ``confirmed``."""

    owner: GuardedSave
    task: GuardTask
    guard_id: str
    agent_id: str = "unidentified-agent"
    state: str = "new"
    identity: str = "unchecked"
    approval: Optional[dict[str, str]] = None
    #: ``agree`` | ``hold`` | ``instruction``, or None without provenance.
    source_check: Optional[str] = None
    source_held_fields: list[str] = field(default_factory=list)
    result: Optional[GuardResult] = None
    #: The approval card's rows (``approval_fields.ApprovalCard``); built at
    #: the first approval request when unset.
    approval_card: Any = field(default=None, repr=False)
    _request: Any = field(default=None, repr=False)
    _approver: Optional[dict[str, str]] = field(default=None, repr=False)
    _policy_ref: str = field(default="", repr=False)

    @property
    def dir(self) -> Path:
        return self.owner.state_dir / self.guard_id

    # -- records ---------------------------------------------------------------
    def _record(self, reason: Optional[str] = None) -> dict[str, Any]:
        # PHI-free: ids, states, codes and digests only.
        return {
            "schema_version": GUARD_RECORD_SCHEMA,
            "guard_id": self.guard_id,
            "task_id": self.task.task_id,
            "state": self.state,
            "identity": self.identity,
            "approval_mode": self.owner.approval,
            "approval": self.approval,
            "source_check": self.source_check,
            "source_held_fields": list(self.source_held_fields),
            "params_sha256": _sha256_hex(self.task.params),
            "verdict": self.result.verdict.value if self.result else None,
            "outcome": self.result.outcome if self.result else None,
            "reason": reason,
            "model_calls": 0,
        }

    def _save(self, state: str, reason: Optional[str] = None) -> None:
        self.state = state
        _write_json(self.dir / "guard.json", self._record(reason))

    # -- commit ----------------------------------------------------------------
    def commit(
        self,
        *,
        screenshot_png: Optional[bytes] = None,
        screen_text: Optional[str] = None,
        wait_s: float = 0.0,
        reason: Optional[str] = None,
    ) -> CommitResult:
        """Allow the write, once, after approval when the mode asks for it.

        ``screen_text``, when given, re-checks the open record right before
        the write. ``screenshot_png`` is what a person approving sees; it is
        required under ``each_item``. ``wait_s`` is how long to wait for the
        answer; call again with the same guard to keep waiting. ``reason``
        is the agent's own account of why it is saving; the person sees it,
        labelled as the agent's words, with the screen text it was given and
        any of that text that reads like an instruction to an agent.
        """

        if self.state not in ("begun", "waiting_for_approval"):
            raise GuardRefused(
                "wrong_state", f"commit needs a begun guard; this one is {self.state}"
            )
        if screen_text is not None:
            status, missing = check_identity(self.task.expected_record, screen_text)
            if status != "verified":
                self.identity = status
                self._save("refused_identity", reason=f"identity_{status}")
                raise GuardRefused(
                    f"identity_{status}",
                    "the open record changed and no longer matches the task"
                    + (f" (not found: {', '.join(missing)})" if missing else "")
                    + "; nothing may be written",
                )
        if self.owner.approval == "each_item" or self.source_check == "hold":
            waiting = self._await_approval(
                screenshot_png, wait_s, reason=reason, screen_text=screen_text
            )
            if waiting is not None:
                return waiting
        try:
            _write_json(
                self.owner._ledger(self.task.task_id),
                {"guard_id": self.guard_id, "state": "committed", "verdict": None},
                exclusive=True,
            )
        except FileExistsError:
            self._save("refused_duplicate", reason="already_committed")
            raise GuardRefused(
                "already_committed",
                "another guard already committed this task; it is never written twice",
            ) from None
        self._save("committed")
        return CommitResult(status="go", guard_id=self.guard_id)

    def _await_approval(
        self,
        screenshot_png: Optional[bytes],
        wait_s: float,
        *,
        reason: Optional[str] = None,
        screen_text: Optional[str] = None,
    ) -> Optional[CommitResult]:
        from openadapt_flow.agent_guard.approval_fields import write_sources
        from openadapt_flow.approval_mode.approver import DEFAULT_APPROVER_POLICY
        from openadapt_flow.approval_mode.item_approval import (
            ItemApprovalRefused,
            ItemApprovalStore,
            wait_for_answer,
        )
        from openadapt_flow.approval_mode.model import ApprovalMode
        from openadapt_flow.approval_mode.switch import canonical_json

        pin: dict[str, Any] = (
            {
                "config_root": self.owner.approver_root,
                "config_only": True,
                "config_head": self.owner.config_head,
            }
            if self.owner.config_only
            else {"approver_root": self.owner.approver_root}
        )
        store = ItemApprovalStore(self.dir, key_dir=self.owner.key_dir, **pin)
        if self._request is None:
            card = self._card()
            if card is not None and card.nothing_visible(screenshot_png):
                # No value read from the request or the screen, and no picture:
                # nobody could see what they would approve, so nothing is asked.
                self._save("refused_approval", reason="values_unread")
                raise GuardRefused(
                    "values_unread",
                    "nobody can see what this save would write (no values read "
                    "and no screenshot); a person checks the record",
                )
            if not screenshot_png:
                raise GuardRefused(
                    "screenshot_required",
                    "a person approves this save; commit needs the screenshot "
                    "they will be shown",
                )
            try:
                # Person-only, pinned before anything is asked; the agent that
                # started this guard is recorded so it can never answer it.
                store.write_policy(DEFAULT_APPROVER_POLICY)
                store.write_initiator(f"agent:{self.agent_id}")
                # The pin every answer to this save is checked against.
                store.write_approver_root()
                self._request = store.open_request(
                    run_id=self.guard_id,
                    workflow_name="guarded-save",
                    step_id="save",
                    step_index=0,
                    step_intent=(
                        "Save "
                        + ", ".join(sorted(self.task.intended_fields))
                        + (
                            ". A second reading of the source did not confirm: "
                            + ", ".join(self.source_held_fields)
                            + ". Compare them with the source document"
                            if self.source_check == "hold"
                            else ""
                        )
                        + (card.intent_note() if card is not None else "")
                    ),
                    mode=ApprovalMode.EACH_ITEM,
                    bundle_content_digest=None,
                    runtime_inputs_digest=_sha256_hex(self.task.params),
                    frame_png=screenshot_png,
                    form_state=("dom", "sha256:" + _sha256_hex(self.task.params)),
                    provenance=self._provenance(reason, screen_text),
                    fields=card.fields if card is not None else None,
                )
                if card is not None:
                    write_sources(self.dir, self._request, card)
            except ItemApprovalRefused as exc:
                self._save("refused_approval", reason=exc.code)
                raise GuardRefused(exc.code, str(exc)) from exc
            self._policy_ref = (
                "sha256:"
                + hashlib.sha256(
                    canonical_json(DEFAULT_APPROVER_POLICY.model_dump(mode="json"))
                ).hexdigest()
            )
        request = self._request
        answer, code = wait_for_answer(store, request, timeout_s=max(0.0, wait_s))
        if code == "approval_wait_timed_out":
            self._save("waiting_for_approval")
            return CommitResult(
                status="waiting_for_approval",
                guard_id=self.guard_id,
                approval_request_id=request.request_id,
                approval_request_sha256=request.digest(),
                approval_run_dir=str(self.dir),
            )
        if answer is not None:
            # A verified answer, either way: who decided goes on the record
            # (and the ledger row), a decline as much as an approval.
            self._approver = {
                "kind": "person",
                "id": answer.approver_id
                or (answer.attestation.signer if answer.attestation else None)
                or "unauthenticated-person",
                "policy_ref": self._policy_ref,
            }
        if answer is None or answer.decision != "approve":
            reason = code or "declined"
            self._save("declined", reason=reason)
            raise GuardRefused(
                reason, "the save was not approved; nothing may be written"
            )
        if not store.consume(request.request_id):
            self._save("refused_approval", reason="approval_already_used")
            raise GuardRefused(
                "approval_already_used", "this approval was already used"
            )
        self.approval = {
            "request_sha256": request.digest(),
            "answer_sha256": answer.digest(),
            "decided_by": answer.decided_by,
            "route": answer.route,
        }
        return None

    def _card(self) -> Any:
        if self.approval_card is None and self.owner.approval_fields:
            from openadapt_flow.agent_guard.approval_fields import build_card

            self.approval_card = build_card(self.task, self.owner.verify)
        return self.approval_card

    def _provenance(
        self, reason: Optional[str], screen_text: Optional[str]
    ) -> dict[str, Any]:
        # Local only, like the screenshot; inside the request digest.
        from openadapt_flow.teach_scope import provenance_for

        prov = provenance_for(
            actor=f"agent:{self.agent_id}",
            reason=reason,
            seen_text=screen_text,
        )
        prov["task_scope"] = (
            f"record {', '.join(sorted(self.task.expected_record))}; "
            f"fields {', '.join(sorted(self.task.intended_fields)) or 'none'}"
        )[:512]
        return prov

    # -- confirm ---------------------------------------------------------------
    def confirm(self) -> GuardResult:
        """Read the system of record and rule on the write. Never retries it."""

        if self.result is not None:
            return self.result
        if self.state != "committed":
            raise GuardRefused(
                "wrong_state",
                f"confirm needs a committed guard; this one is {self.state}",
            )
        receipt_doc: Optional[dict[str, Any]] = None
        receipt_path: Optional[str] = None
        reason: Optional[str] = None
        try:
            receipt_doc = verify_run(
                self.owner.verify,
                params=self.task.params,
                run_record={"executor_kind": "agent", "executor_id": self.agent_id},
                authorization_ref=self.task.authorization,
                baseline_path=self.dir / "baseline.json",
                private_dir=self.dir,
                approver=self._approver,
                correlation_id=self.guard_id,
                write_attempted=True,
                provenance=self.task.provenance,
                documents=self.task.documents,
            )
            receipt_path = str(write_result(receipt_doc, self.dir))
        except Exception as exc:  # unreadable store, timeout, bad config
            reason = "readback_failed:" + type(exc).__name__
        verdict = _verdict(receipt_doc)
        self.result = GuardResult(
            verdict=verdict,
            guard_id=self.guard_id,
            task_id=self.task.task_id,
            outcome=receipt_doc["receipt"]["outcome"] if receipt_doc else None,
            receipt_path=receipt_path,
            receipt=receipt_doc,
            reason=reason,
        )
        _write_json(
            self.owner._ledger(self.task.task_id),
            {"guard_id": self.guard_id, "state": "confirmed", "verdict": verdict.value},
        )
        self._save("confirmed", reason)
        return self.result


def _verdict(doc: Optional[Mapping[str, Any]]) -> GuardVerdict:
    if doc is None:
        return GuardVerdict.RECONCILIATION_REQUIRED
    receipt = doc["receipt"]
    if receipt["outcome"] == "verified":
        return GuardVerdict.VERIFIED
    rows = doc["evidence"]["readback"]["effects"]
    # REFUTED only when the store shows a write; absent or unknown is uncertain.
    if receipt["effect_verdict"] == "REFUTED" and any(
        row["observed_effect"] in ("present", "conflicting") for row in rows
    ):
        return GuardVerdict.REFUTED
    return GuardVerdict.RECONCILIATION_REQUIRED


__all__ = [
    "GUARD_TASK_SCHEMA",
    "CommitResult",
    "Guard",
    "GuardRefused",
    "GuardResult",
    "GuardTask",
    "GuardVerdict",
    "GuardedSave",
    "check_identity",
    "load_task",
]
