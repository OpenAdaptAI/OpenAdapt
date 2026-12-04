"""Run an agent once, then replay what it did with no agent and no YAML.

``auto_compile(agent, workflow_id=...)`` returns an ``AutoCompiler``. Its
``run(driver, params)`` does one of two things:

* **Run 1 (cold).** No program is cached for the workflow yet, so the agent
  does the task through a recording driver. Filling fields is never gated.
  The one save is held: ``on_before_commit(card)`` sees the staged values
  and may refuse, and then nothing is sent. The save is
  ``driver.submit(target)``, a step action of type ``submit``, or a
  ``driver.click(target)`` on a save control (see "Which clicks are saves"
  below). After the save the screen is read back and the record is reopened.
  When every typed value shows on both and no new error text appeared, the
  run is ``VERIFIED`` and the trace is compiled into a program: the steps
  with each typed value replaced by the parameter it came from, the post-save
  check to repeat, and the parameters that name the record. The program is a
  JSON file under ``cache_dir`` that carries its own SHA-256. The trace ends
  at the save: a step the agent tries after it is refused and not run, and
  the run is not compiled. A trace is compiled only when Run 2 can't type
  Run 1's data: every typed value must equal exactly one parameter (or its
  field is listed in ``constants``), every parameter that doesn't name the
  record must be typed somewhere, and no ``goto`` address may hold a
  parameter value.
* **Run 2..N (warm).** The program is replayed with the new parameters. The
  agent is never called (``agent_calls == 0``).

Both runs claim ``(app, item key)`` in a work lease before touching the form
and send the save through ``BoundedSettleAndReconcile``, so two workers or a
retry cannot save the same record twice. The lease is ``lease=`` when given;
else a ``RemoteWorkLease`` when ``OPENADAPT_LEASE_URL`` is set (with
``OPENADAPT_API_KEY`` as its key and ``OPENADAPT_LEASE_HMAC_KEY`` to turn
item keys into digests before they leave), so workers on several machines
share one;
else a ``SharedWorkLease`` SQLite file under ``cache_dir``. The lease carries the
idempotency: the settle step does not reopen the record before saving
(``check_before_submit=False``), because a post-save screen can't show a
record absent before it exists. After the save the settle step reads the
screen back until the check passes or its budget runs out.

Every run returns an ``AutoRunResult`` with one word:

* ``VERIFIED``: the save was sent once and the post-save check passed.
* ``DUPLICATE_SKIPPED``: the lease says this record was already saved, so
  nothing was done.
* ``STOPPED``: anything else. A step whose field is gone, parameters that
  don't match the program, a refused save card, or a post-save check that
  didn't pass all stop the run instead of guessing. A save that was sent but
  not confirmed leaves the lease held as uncertain, so a retry stops too until
  a person checks the record.

The result carries a ``WrapReceipt`` (the receipt ``openadapt.wrap`` writes).
As with ``wrap``, ``signing_key=`` signs it; the default ``None`` signs with
this computer's ``openadapt trust init`` key when there is one and otherwise
writes a digest-only receipt; ``False`` never signs. The receipt holds a
SHA-256 of the item key, not the key. ``verify_wrap_receipt(result.receipt,
trusted_keys=[...])`` checks a signed receipt offline.

**The post-save check reopens the record.** A success banner can repeat the
typed values while the store dropped one of them, so the screen after the
save is not enough for ``VERIFIED``. The driver must have
``reopen_text(params)`` (``PlaywrightDriver(page, reopen_url=...)`` opens the
record in a new tab), and the check runs on the post-save screen and on the
reopened record. A value missing from the reopened record stops the run and
leaves the lease held as uncertain. Each field needs its own showing: a value
found only inside a longer value (a record ID ``LOT-ALPHA-101`` holding the
name ``ALPHA``) does not count, and two fields with one value need it shown
twice. ``reopen_text`` may instead return a mapping of field selector to the
value the reopened record holds; then each field is compared with its own
entry only. A driver that can't reopen stops before
anything is typed, unless the caller passes ``require_reopen=False``; then
the check reads only the screen and the receipt says ``same_screen``. Values
are matched as whole words on case- and space-folded text; an empty value is
never taken as shown. Nothing here names an application.

**Which clicks are saves.** The agent gets a recording driver with only
``goto``, ``fill``, ``click``, ``submit`` and ``screen_text``; the raw page
is not reachable through it, and its methods return None, so no page or
navigation response leaks out. A ``click`` goes through the held save when
its target is in ``commit_targets`` or the driver reports a submit control
(``PlaywrightDriver`` asks the page whether the element submits its form).
Any other click must be listed in ``safe_clicks``, even before anything is
typed (a form may be prefilled, and a script can save from any element);
otherwise it is refused and the run stops with nothing sent. A compiled
program never clicks its save control as a step, and on replay each
recorded click is checked again: one the page now reports as a submit
control is not clicked and the run stops.

**Repairing a renamed field.** When a replayed ``fill`` step's selector no
longer matches, ``on_drift_repair(masked_dom, failed_selector)`` may propose
a new one. It sees the page's structure with every word that isn't a common
form word replaced by a placeholder (``mask_dom_for_repair``), so neither a
typed value nor other data on the page (other records, names, dates) leaves
the computer through it. Placeholders in the answer are turned back into
words on this computer. The proposed selector is used for that one run; the
program file is updated only when the run ends ``VERIFIED``, under a lock so
two workers can't both replace it. Clicks are never repaired, and a proposal
that is a save control (``commit_target``, ``commit_targets``, or an element
the page reports as a submit control) is refused.

``cloud_prepare_gate(base_url, api_key)`` builds an ``on_before_commit`` that
sends a zero-PHI copy of the staged card to a sign-off queue and waits for a
person to approve it. The card is checked on this computer before it is
queued; one that still shows a typed value is not sent. Rejected, unanswered,
late (an approval after ``timeout_s``) or unreachable means no save.
Neither HTTP client follows a redirect, so the API key goes only to the
configured server.

This is the in-process path for a Python agent. The governed path, with
admission, canary runs and an MCP tool, is ``openadapt flow wrap``.
"""

from __future__ import annotations

import dataclasses
import enum
import hashlib
import hmac
import html
import json
import os
import re
import tempfile
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.client import HTTPException
from pathlib import Path
from typing import Any, Protocol

from openadapt.transducer_concurrency import (
    BoundedSettleAndReconcile,
    ClaimDecision,
    LeaseClaim,
    LeaseUnavailable,
    ReadBack,
    RemoteWorkLease,
    SettleOutcome,
    SettleResult,
    SharedWorkLease,
    canonical_item_key,
    no_redirect_opener,
)

__all__ = [
    "AutoCompiler",
    "AutoRunOutcome",
    "AutoRunResult",
    "CommitRejected",
    "CompiledProgram",
    "PlaywrightDriver",
    "ProgramStep",
    "StagedCard",
    "auto_compile",
    "cloud_prepare_gate",
    "mask_dom_for_repair",
    "zero_phi_prepare_card",
]

PROGRAM_SCHEMA = "openadapt.auto_compile.program/v1"

#: Words that mean a save went wrong on most screens. A word already visible
#: before Run 1's save (a field label, say) is dropped from the program's list.
DEFAULT_ERROR_MARKERS: tuple[str, ...] = (
    "error",
    "invalid",
    "failed",
    "required",
    "could not",
    "unable to",
    "not saved",
    "try again",
)

#: Parameter names that look like a record's own identifier.
_ID_SUFFIXES: tuple[str, ...] = ("_id", "_code", "_key", "_no", "_num", "_number")
_ID_NAMES: frozenset[str] = frozenset({"id", "key", "code", "number"})
_TERMINAL_ACTION_TYPES: frozenset[str] = frozenset(
    {"done", "answer", "infeasible", "finish", "terminate"}
)


class AutoRunOutcome(str, enum.Enum):
    """The one word an ``AutoRunResult`` carries."""

    @staticmethod
    def _generate_next_value_(
        name: str, start: int, count: int, last_values: list[Any]
    ) -> str:
        return name

    VERIFIED = enum.auto()
    STOPPED = enum.auto()
    DUPLICATE_SKIPPED = enum.auto()


class Driver(Protocol):
    """What the compiler needs from a page.

    Optional: ``goto(url)``; ``reopen_text(params)``, the reopened record's
    text (required for ``VERIFIED`` unless ``require_reopen=False``);
    ``is_submit_control(target)``; and ``dom()``, the page HTML that drift
    repair masks.
    """

    def fill(self, target: str, value: str) -> Any: ...

    def click(self, target: str) -> Any: ...

    def screen_text(self) -> str: ...


_SUBMIT_CONTROL_JS = """el => {
  const tag = el.tagName.toLowerCase();
  const type = (el.getAttribute('type') || '').toLowerCase();
  if (tag === 'input') return type === 'submit' || type === 'image';
  if (tag === 'button') return (type === '' || type === 'submit') && !!el.form;
  return false;
}"""


class PlaywrightDriver:
    """A ``Driver`` over a Playwright ``Page`` (sync API).

    ``timeout_ms`` is short on purpose: a selector that no longer matches
    should stop the run quickly, not wait half a minute.

    ``reopen_url`` lets the post-save check reopen the saved record: a format
    string filled with the run's parameters (URL-quoted), such as
    ``"https://app.example/members/{member_id}"``, or a callable
    ``reopen_url(params) -> url``. The record is opened in a new tab of the
    same browser session, read, and the tab closed. ``reopen_fn(params) ->
    text`` replaces that with your own read. A subclass may also override
    ``reopen_text``. With none of these the driver can't reopen.
    """

    def __init__(
        self,
        page: Any,
        *,
        timeout_ms: float = 5000,
        reopen_url: str | Callable[[Mapping[str, Any]], str] | None = None,
        reopen_fn: Callable[[Mapping[str, Any]], str] | None = None,
    ) -> None:
        self.page = page
        self.timeout_ms = timeout_ms
        self.reopen_url = reopen_url
        self.reopen_fn = reopen_fn

    @property
    def can_reopen(self) -> bool:
        return (
            self.reopen_url is not None
            or self.reopen_fn is not None
            or type(self).reopen_text is not PlaywrightDriver.reopen_text
        )

    def reopen_text(self, params: Mapping[str, Any]) -> str:
        if self.reopen_fn is not None:
            return str(self.reopen_fn(dict(params)))
        if self.reopen_url is None:
            raise RuntimeError("this driver has no reopen_url or reopen_fn")
        if callable(self.reopen_url):
            url = str(self.reopen_url(dict(params)))
        else:
            quoted = {k: urllib.parse.quote(str(v), safe="") for k, v in params.items()}
            url = self.reopen_url.format(**quoted)
        tab = self.page.context.new_page()
        try:
            tab.goto(url, timeout=self.timeout_ms)
            return str(tab.inner_text("body", timeout=self.timeout_ms))
        finally:
            tab.close()

    def is_submit_control(self, target: str) -> bool:
        """True when ``target`` is a button or input that submits its form."""
        locator = self.page.locator(target).first
        return bool(locator.evaluate(_SUBMIT_CONTROL_JS, timeout=self.timeout_ms))

    def dom(self) -> str:
        return str(self.page.content())

    def goto(self, url: str) -> Any:
        return self.page.goto(url)

    def fill(self, target: str, value: str) -> Any:
        return self.page.fill(target, value, timeout=self.timeout_ms)

    def click(self, target: str) -> Any:
        return self.page.click(target, timeout=self.timeout_ms)

    def screen_text(self) -> str:
        return str(self.page.inner_text("body"))


class CommitRejected(Exception):
    """Raised inside Run 1 when the save may not be sent."""


@dataclass(frozen=True)
class StagedCard:
    """What ``on_before_commit`` sees before Run 1's save is sent."""

    workflow_id: str
    app: str
    item_key: str
    commit_target: str
    fields: Mapping[str, str]
    params: Mapping[str, Any]
    steps: tuple[ProgramStep, ...]


@dataclass(frozen=True)
class ProgramStep:
    """One replayable step. A ``fill`` takes its value from ``param`` when set."""

    op: str
    target: str
    value: str | None = None
    param: str | None = None
    check: bool = False

    def to_json(self) -> dict[str, Any]:
        return {
            "op": self.op,
            "target": self.target,
            "value": self.value,
            "param": self.param,
            "check": self.check,
        }

    @classmethod
    def from_json(cls, raw: Mapping[str, Any]) -> ProgramStep:
        return cls(
            op=str(raw["op"]),
            target=str(raw["target"]),
            value=None if raw.get("value") is None else str(raw["value"]),
            param=None if raw.get("param") is None else str(raw["param"]),
            check=bool(raw.get("check", False)),
        )


@dataclass(frozen=True)
class CompiledProgram:
    """A workflow compiled from one verified Run 1."""

    workflow_id: str
    app: str
    steps: tuple[ProgramStep, ...]
    commit_target: str
    params: tuple[str, ...]
    item_key_fields: tuple[str, ...]
    error_markers: tuple[str, ...]
    check_reopened: bool
    source_trace_sha256: str

    def body(self) -> dict[str, Any]:
        return {
            "schema": PROGRAM_SCHEMA,
            "workflow_id": self.workflow_id,
            "app": self.app,
            "steps": [s.to_json() for s in self.steps],
            "commit_target": self.commit_target,
            "params": list(self.params),
            "item_key_fields": list(self.item_key_fields),
            "error_markers": list(self.error_markers),
            "check_reopened": self.check_reopened,
            "source_trace_sha256": self.source_trace_sha256,
        }

    @property
    def sha256(self) -> str:
        return _sha256(self.body())

    def to_json(self) -> dict[str, Any]:
        return {**self.body(), "sha256": self.sha256}

    @classmethod
    def from_json(cls, raw: Mapping[str, Any]) -> CompiledProgram:
        """Load a program; a wrong schema or a SHA-256 that doesn't match raises."""
        if raw.get("schema") != PROGRAM_SCHEMA:
            raise ValueError(f"not an auto-compile program: {raw.get('schema')!r}")
        program = cls(
            workflow_id=str(raw["workflow_id"]),
            app=str(raw["app"]),
            steps=tuple(ProgramStep.from_json(s) for s in raw["steps"]),
            commit_target=str(raw["commit_target"]),
            params=tuple(str(p) for p in raw["params"]),
            item_key_fields=tuple(str(p) for p in raw["item_key_fields"]),
            error_markers=tuple(str(m) for m in raw["error_markers"]),
            check_reopened=bool(raw["check_reopened"]),
            source_trace_sha256=str(raw["source_trace_sha256"]),
        )
        if program.sha256 != raw.get("sha256"):
            raise ValueError("program file was changed after it was compiled")
        return program

    def item_key(self, params: Mapping[str, Any]) -> str:
        return canonical_item_key(*(params[k] for k in self.item_key_fields))


@dataclass(frozen=True)
class AutoRunResult:
    """What one ``AutoCompiler.run`` did."""

    outcome: AutoRunOutcome
    mode: str
    workflow_id: str
    app: str
    item_key: str
    agent_calls: int
    submits: int
    reason: str
    receipt: Any
    compiled: bool = False
    program_path: Path | None = None
    program_sha256: str | None = None
    settle: SettleResult | None = None
    repaired: tuple[tuple[str, str], ...] = ()

    @property
    def verified(self) -> bool:
        return self.outcome is AutoRunOutcome.VERIFIED


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _sha256(payload: Any) -> str:
    data = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def _fold(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def _shows(value: str, text: str) -> bool:
    """True when ``value`` appears in ``text`` as whole words."""
    needle = _fold(value)
    if not needle:
        return False
    return re.search(rf"(?<!\w){re.escape(needle)}(?!\w)", _fold(text)) is not None


def _own_showings(value: str, text: str, others: Any) -> int:
    """How often ``value`` appears in ``text`` as whole words outside every
    longer string in ``others`` that contains it.

    A record ID ``LOT-ALPHA-101`` shows the word ``ALPHA``, but it is not
    evidence that a name field holding ``ALPHA`` was stored.
    """
    needle = _fold(value)
    if not needle:
        return 0
    folded = _fold(text)
    covering = sorted(
        {o for o in (_fold(str(x)) for x in others) if needle in o and o != needle},
        key=len,
        reverse=True,
    )
    for other in covering:
        folded = re.sub(rf"(?<!\w){re.escape(other)}(?!\w)", "  ", folded)
    return len(re.findall(rf"(?<!\w){re.escape(needle)}(?!\w)", folded))


def _markers_in(text: str, markers: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(m for m in markers if _shows(m, text))


def _key_fields(
    params: Mapping[str, Any], key: tuple[str, ...] | None
) -> tuple[str, ...]:
    """The parameters that name the record: ``key`` when given, else the
    id-like ones, else all of them."""
    if key is not None:
        missing = [k for k in key if k not in params]
        if missing:
            raise KeyError(f"key fields not in params: {missing}")
        return tuple(key)
    idish = tuple(
        k
        for k in sorted(params)
        if k.casefold() in _ID_NAMES or k.casefold().endswith(_ID_SUFFIXES)
    )
    return idish or tuple(sorted(params))


def _reopener(driver: Any, params: Mapping[str, Any]) -> Callable[[], Any] | None:
    """A no-argument read of the reopened record, or None when the driver
    can't reopen (no ``reopen_text``, or ``can_reopen`` is False)."""
    reopen = getattr(driver, "reopen_text", None)
    if not callable(reopen) or getattr(driver, "can_reopen", True) is False:
        return None
    frozen = dict(params)
    return lambda: reopen(dict(frozen))


#: Form words a repair agent may read: the TypeScript package's list
#: (``packages/wrap-ts/src/driftRepair.ts``), itself the kernel's UI vocabulary.
_UI_VOCAB: frozenset[str] = frozenset(
    (
        "add advanced all amount and apply auth authorization back bind body button "
        "cancel categories category check checkbox choose claim clear close code "
        "confirm continue cookbook cookbooks coverage create date days deductible "
        "delete description detail details dialog disabled dob due edit email enable "
        "enabled error field filter filters first form hide home households id in "
        "inbox input is item items label labels last list login main member memo menu "
        "modal name new next no note notes number of ok one open option options or "
        "other outpatient overview page password phone plan policy previous primary "
        "priority project projects public publish query quote radio recipe recipes "
        "ref reference remove request required reset review row rule rules save "
        "search select send set settings show sign slug state status step submit tab "
        "tag tags task tasks team teams text textarea tier title to toggle type up "
        "upcoming update user username value view yes"
    ).split()
)
_PLACEHOLDER = re.compile(r"SYM_[0-9A-F]{8}")
_WORD = re.compile(r"SYM_[0-9A-F]{8}|\w+")
_DROPPED = re.compile(
    r"<!--.*?-->|<(script|style)\b[^>]*>.*?</\1\s*>", re.IGNORECASE | re.DOTALL
)
_TAG = re.compile(r"<[^>]*>")
_TAG_NAME = re.compile(r"^</?\s*[A-Za-z][\w:-]*")
_ATTR_VALUE = re.compile(r"""(=\s*)(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+))""")


class _RepairMask:
    """One page's word placeholders (``SYM_1A2B3C4D``) for drift repair.

    Every word in text and attribute values becomes a placeholder unless it
    is a common form word, and a word from any of ``values`` always does.
    Tag and attribute names stay, so the structure stays. The placeholders
    come from an HMAC under a key made for this one mask.
    """

    def __init__(self, values: Any) -> None:
        self.values = sorted(
            {str(v) for v in values if v is not None and str(v).strip()},
            key=lambda v: (-len(v), v),
        )
        self._key = os.urandom(32)
        self._secret = {w.casefold() for v in self.values for w in _WORD.findall(v)}
        self._to_sym: dict[str, str] = {}
        self.tokens: dict[str, str] = {}

    def _symbol(self, match: re.Match[str]) -> str:
        word = match.group(0)
        if word in self.tokens:
            return word
        low = word.casefold()
        if low in _UI_VOCAB and low not in self._secret:
            return word
        known = self._to_sym.get(word)
        if known is not None:
            return known
        digest = hmac.new(self._key, word.encode("utf-8"), hashlib.sha256)
        sym = "SYM_" + digest.hexdigest()[:8].upper()
        if sym in self.tokens:
            raise ValueError("placeholder collision; refusing to mask this page")
        self._to_sym[word] = sym
        self.tokens[sym] = word
        return sym

    def text(self, text: str) -> str:
        return _WORD.sub(self._symbol, text)

    def _tag(self, tag: str) -> str:
        name = _TAG_NAME.match(tag)
        head = name.group(0) if name else "<"

        def value(m: re.Match[str]) -> str:
            eq, dq, sq, bare = m.groups()
            if dq is not None:
                return f'{eq}"{self.text(dq)}"'
            if sq is not None:
                return f"{eq}'{self.text(sq)}'"
            return eq + self.text(bare or "")

        return head + _ATTR_VALUE.sub(value, tag[len(head) :])

    def html(self, page: str) -> str:
        stripped = _DROPPED.sub("", page)
        out: list[str] = []
        last = 0
        for m in _TAG.finditer(stripped):
            out.append(self.text(stripped[last : m.start()]))
            out.append(self._tag(m.group(0)))
            last = m.end()
        out.append(self.text(stripped[last:]))
        masked = "".join(out)
        self.check(masked)
        return masked

    def check(self, masked: str) -> None:
        """Raise ``ValueError`` when a value can still be read from ``masked``,
        also after HTML-unescaping and URL-unquoting it."""
        readable = html.unescape(urllib.parse.unquote_plus(masked))
        for value in self.values:
            if _shows(value, readable):
                raise ValueError("a typed value can still be read after masking")

    def unmask(self, text: str) -> str:
        return _PLACEHOLDER.sub(lambda m: self.tokens.get(m.group(0), m.group(0)), text)


def mask_dom_for_repair(html_text: str, raw_values: Any) -> tuple[str, dict[str, str]]:
    """``html_text`` with every word that isn't a common form word replaced.

    Returns ``(masked, tokens)``. ``tokens`` maps each ``SYM_XXXXXXXX``
    placeholder back to its word and stays on this computer. Tag names,
    attribute names and nesting stay, so a repair agent can still find a
    control by its ``id`` or label ("email", "save"). Every other word in
    text and attribute values is replaced, so the page's own data (other
    records, names, dates) is hidden as well as the typed values. A word that
    is part of any value in ``raw_values`` is always replaced, even a common
    form word. Scripts, styles and comments are dropped.

    After masking, the text is unescaped and unquoted and searched again; if
    any value can still be read from it, ``ValueError`` is raised and nothing
    should be sent.
    """
    mask = _RepairMask(raw_values)
    return mask.html(html_text), dict(mask.tokens)


def _action_field(action: Any, *names: str) -> Any:
    for name in names:
        value = (
            action.get(name)
            if isinstance(action, Mapping)
            else getattr(action, name, None)
        )
        if value is not None:
            return value
    return None


@contextmanager
def _file_lock(
    lock: Path, *, timeout_s: float = 10.0, stale_s: float = 60.0
) -> Iterator[None]:
    """Hold ``lock`` (a file made with ``O_EXCL``) across processes.

    Raises ``TimeoutError`` when another holder keeps it past ``timeout_s``.
    A lock file older than ``stale_s`` is taken to belong to a dead process.
    """
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            break
        except FileExistsError:
            try:
                if time.time() - lock.stat().st_mtime > stale_s:
                    lock.unlink()
                    continue
            except FileNotFoundError:
                continue
            except OSError:
                pass
            if time.monotonic() >= deadline:
                raise TimeoutError(f"{lock} is held by another process") from None
            time.sleep(0.01)
    try:
        yield
    finally:
        os.close(fd)
        try:
            lock.unlink()
        except OSError:
            pass


def _quietly(call: Callable[[], Any]) -> Any:
    """Run a best-effort lease call; an error is not a crash after a save."""
    from openadapt_flow.verdict import observe

    return observe(call)


@dataclass
class _ScreenCheck:
    """The post-save check: these values on screen, none of these markers.

    ``context`` holds the run's other values (its parameters): a field's
    value found only inside one of them, or inside another field's value,
    is not evidence for that field. A reopened read may return a mapping of
    field to value instead of text; then each field is judged on its own
    entry only.
    """

    app: str
    run_id: str
    expected: Mapping[str, str]
    markers: tuple[str, ...]
    reopen: Callable[[], Any] | None
    context: tuple[str, ...] = ()
    passed: bool = False
    refuted: bool = False
    reason: str = "not run"

    @property
    def checked_how(self) -> str:
        return "reopened" if self.reopen is not None else "same_screen"

    def read(self, screen: Callable[[], Any]) -> ReadBack:
        """One read of the screen (and the reopened record), folded by the
        verdict kernel: PRESENT only when every obligation holds."""
        from openadapt_flow.verdict import (
            Missing,
            Obligations,
            Observed,
            Result,
            Status,
            Subject,
            observe,
            settle,
        )

        surfaces: list[tuple[str, Callable[[], Any]]] = [("post_save_screen", screen)]
        if self.reopen is not None:
            surfaces.append(("reopened", self.reopen))
        subjects: list[Any] = []
        results: list[Any] = []
        for surface, read in surfaces:
            obs = observe(read)
            if isinstance(obs, Observed) and not isinstance(obs.value, (str, Mapping)):
                obs = Missing(f"{surface} read returned {type(obs.value).__name__}")

            def subject(name: str, surface: str = surface) -> Any:
                return Subject(
                    run_id=self.run_id, system=self.app, surface=surface, field=name
                )

            for name, value in self.expected.items():

                def judge(seen: object, name: str = name, value: str = value) -> Any:
                    if not _fold(value):
                        return Status.NOT_CHECKED, "an empty value can't be seen"
                    if isinstance(seen, Mapping):
                        # The read gave each field's own value: compare that one.
                        if name not in seen:
                            return Status.NOT_CHECKED, "the field was not read"
                        if _fold(str(seen[name])) == _fold(value):
                            return Status.HELD, "field holds the value"
                        return Status.REFUTED, "field holds another value"
                    # Each field needs its own showing: not inside a longer
                    # value (a record ID holding the name), and one per field
                    # when two fields hold the same value.
                    need = sum(_fold(v) == _fold(value) for v in self.expected.values())
                    others = (*self.expected.values(), *self.context)
                    if _own_showings(value, str(seen), others) >= need:
                        return Status.HELD, "value shown"
                    return Status.REFUTED, "value not shown on its own"

                subjects.append(subject(name))
                results.append(Result.from_observation(subject(name), obs, judge))

            def no_error(seen: object) -> tuple[Any, str]:
                text = (
                    " ".join(str(v) for v in seen.values())
                    if isinstance(seen, Mapping)
                    else str(seen)
                )
                found = _markers_in(text, self.markers)
                if found:
                    return Status.REFUTED, "error text: " + ", ".join(found)
                return Status.HELD, "no error text"

            subjects.append(subject("error_text"))
            results.append(
                Result.from_observation(subject("error_text"), obs, no_error)
            )
        if not self.expected:
            # No typed value to look for: "no error text" alone proves nothing.
            nothing = Subject(run_id=self.run_id, system=self.app, field="typed_values")
            subjects.append(nothing)
            results.append(Result.not_checked(nothing, "no typed value to look for"))
        settled = settle(Obligations.fix(subjects, source="auto_compile"), results)
        self.passed = settled.passes
        self.refuted = bool(settled.refuted)
        problems = [
            f"{s.surface}:{s.field}" for s in (*settled.refuted, *settled.not_checked)
        ]
        self.reason = f"{len(settled.held)}/{settled.total} checks held" + (
            f"; failed: {', '.join(problems)}" if problems else ""
        )
        # A screen that refutes the check doesn't show the record is absent:
        # the save may have landed wrong. Only PRESENT or UNKNOWN, so the settle
        # step can never call a refuted save safe to retry.
        return ReadBack.PRESENT if self.passed else ReadBack.UNKNOWN


class _Recorder:
    """The driver an agent gets in Run 1: records every step, holds the save.

    It has no ``__getattr__``: the agent can't reach the raw page or driver
    through it, so it can't save around the held save. ``goto``, ``fill``,
    ``click`` and ``submit`` return None, so no page object or navigation
    response leaks out either. A click must be a save (held) or listed in
    ``safe_clicks``; any other click is refused, typed or not, because a
    script on the page can save from any element. Once the save is sent
    (``sealed``), every further step is refused, so the trace ends at it.
    """

    def __init__(
        self,
        driver: Any,
        on_submit: Callable[[str], None],
        *,
        commit_targets: tuple[str, ...] = (),
        safe_clicks: tuple[str, ...] = (),
    ) -> None:
        self._driver = driver
        self._on_submit = on_submit
        self._commit_targets = frozenset(commit_targets)
        self._safe_clicks = frozenset(safe_clicks)
        self.steps: list[ProgramStep] = []
        self.rejected = False
        self.sealed = False
        self.refusal: str | None = None

    def __getattr__(self, name: str) -> Any:
        raise AttributeError(
            f"the recording driver has no {name!r}: an agent gets only goto, "
            "fill, click, submit and screen_text, so every save goes through "
            "the held save"
        )

    def _closed(self) -> None:
        if self.rejected:
            raise CommitRejected("the save was refused; the run is over")
        if self.sealed:
            self._refuse(
                "the agent acted after the save; that step was not run, so the "
                "trace ends at the save"
            )

    def _refuse(self, why: str) -> None:
        self.rejected = True
        self.refusal = why
        raise CommitRejected(why)

    def _is_save(self, target: str) -> bool:
        if target in self._commit_targets:
            return True
        if target in self._safe_clicks:
            return False
        from openadapt_flow.verdict import Observed, observe

        probe = getattr(self._driver, "is_submit_control", None)
        if not callable(probe):
            return False
        # A probe that fails proves nothing; the click is then refused.
        answer = observe(lambda: probe(target))
        return isinstance(answer, Observed) and answer.value is True

    def goto(self, url: str) -> None:
        self._closed()
        self._driver.goto(url)
        self.steps.append(ProgramStep("goto", str(url)))

    def fill(self, target: str, value: str) -> None:
        self._closed()
        self._driver.fill(target, value)
        self.steps.append(ProgramStep("fill", str(target), value=str(value)))

    def click(self, target: str) -> None:
        self._closed()
        target = str(target)
        if self._is_save(target):
            self.submit(target)
            return
        if target not in self._safe_clicks:
            self._refuse(
                f"click {target} might save outside the held save; name the "
                "save control in commit_targets=, list clicks that never save "
                "in safe_clicks=, or call driver.submit()"
            )
        self._driver.click(target)
        self.steps.append(ProgramStep("click", target))

    def submit(self, target: str) -> None:
        self._closed()
        self._on_submit(str(target))

    def screen_text(self) -> str:
        return str(self._driver.screen_text())


# ---------------------------------------------------------------------------
# the compiler
# ---------------------------------------------------------------------------


@dataclass
class AutoCompiler:
    """Run 1 with the agent, compile, then Run 2..N with no agent.

    ``agent`` is either a callable ``agent(driver, params)`` (a Playwright
    script, a Browser Use wrapper) or a step agent with
    ``act(observation, task, history)`` returning actions like
    ``{"type": "fill", "target": "#name", "value": "Ada"}``; types are
    ``goto``, ``fill``, ``click``, ``submit`` and ``done``. Each ``act`` call is
    one agent call; a plain callable counts as one.

    ``require_reopen`` (default True) means ``VERIFIED`` needs the reopened
    record; ``commit_targets`` and ``safe_clicks`` say which clicks are saves
    and which never save; ``constants`` lists fill selectors whose typed value
    is the same on every run; ``on_drift_repair`` may propose a selector for
    a renamed field. The module docstring explains each.
    """

    agent: Any
    workflow_id: str
    app: str = "app"
    cache_dir: str | Path = Path(".openadapt") / "auto_compile"
    key: tuple[str, ...] | None = None
    on_before_commit: Callable[[StagedCard], bool] | None = None
    signing_key: Any = None
    error_markers: tuple[str, ...] = DEFAULT_ERROR_MARKERS
    max_agent_steps: int = 50
    lease: Any = None
    lease_ttl_s: float = 60.0
    lease_wait_s: float = 30.0
    lease_poll_s: float = 0.25
    settle_options: Mapping[str, Any] = field(default_factory=dict)
    require_reopen: bool = True
    commit_targets: tuple[str, ...] = ()
    safe_clicks: tuple[str, ...] = ()
    on_drift_repair: Callable[[str, str], str | None] | None = None
    constants: tuple[str, ...] = ()
    _key: list[Any] = field(default_factory=list, init=False, repr=False)

    def __post_init__(self) -> None:
        if not self.workflow_id.strip():
            raise ValueError("workflow_id must not be empty")
        self.cache_dir = Path(self.cache_dir).expanduser()
        # The same three ways as wrap(): None uses this computer's
        # `openadapt trust init` key when there is one (looked up before the
        # first run touches the form), False never signs, anything else is
        # loaded now so a bad key fails here and not after a save.
        if self.signing_key is not None and self.signing_key is not False:
            from openadapt.wrap_sdk import _load_signing_key

            self._key.append(_load_signing_key(self.signing_key))
        elif self.signing_key is False:
            self._key.append(None)
        for name in ("commit_targets", "safe_clicks", "constants"):
            value = getattr(self, name)
            if isinstance(value, str):
                raise TypeError(f"{name} must be a tuple of selectors, not a string")
            setattr(self, name, tuple(str(t) for t in value))
        both = set(self.commit_targets) & set(self.safe_clicks)
        if both:
            raise ValueError(f"in both commit_targets and safe_clicks: {sorted(both)}")

    def _receipt_key(self) -> Any:
        if not self._key:
            from openadapt.wrap_sdk import _default_signing_key

            self._key.append(_default_signing_key())
        return self._key[0]

    # -- storage ------------------------------------------------------------
    @property
    def program_path(self) -> Path:
        name = hashlib.sha256(f"{self.app}\n{self.workflow_id}".encode()).hexdigest()
        return Path(self.cache_dir) / "programs" / f"{name[:32]}.json"

    def load_program(self) -> CompiledProgram | None:
        """The cached program, or None. A damaged or changed file raises."""
        path = self.program_path
        if not path.is_file():
            return None
        return CompiledProgram.from_json(json.loads(path.read_text("utf-8")))

    def _save_program(
        self, program: CompiledProgram, *, replacing: CompiledProgram | None = None
    ) -> Path | None:
        """Write ``program`` atomically. With ``replacing``, write only if the
        file still holds that program (another worker may have changed it)."""
        path = self.program_path
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with _file_lock(path.with_suffix(".lock")):
                if replacing is not None:
                    try:
                        current = self.load_program()
                    except (OSError, ValueError, KeyError, TypeError):
                        return None
                    if current is None or current.sha256 != replacing.sha256:
                        return None
                fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(program.to_json(), fh, indent=2, sort_keys=True)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp, path)
        except TimeoutError:
            return None
        return path

    def _lease(self) -> Any:
        if self.lease is not None:
            return self.lease
        # One worker id per run: two runs in one process must not share a claim.
        url = os.environ.get("OPENADAPT_LEASE_URL", "").strip()
        if url:
            # The HMAC key comes from OPENADAPT_LEASE_HMAC_KEY; without it the
            # constructor raises LeaseConfigurationError and the run stops.
            return RemoteWorkLease(
                url,
                api_key=os.environ.get("OPENADAPT_API_KEY") or None,
                worker_id=f"{os.getpid()}-{uuid.uuid4().hex[:12]}",
                ttl_s=self.lease_ttl_s,
            )
        return SharedWorkLease(
            Path(self.cache_dir) / "lease.sqlite3",
            worker_id=f"{os.getpid()}-{uuid.uuid4().hex[:12]}",
            ttl_s=self.lease_ttl_s,
        )

    def _settler(self, check: _ScreenCheck, driver: Any) -> BoundedSettleAndReconcile:
        options = {"initial_delay_s": 0.5, "max_polls": 4, "budget_s": 15.0}
        options.update(self.settle_options)
        return BoundedSettleAndReconcile(
            read_back=lambda: check.read(driver.screen_text),
            check_before_submit=False,
            **options,
        )

    # -- entry point --------------------------------------------------------
    def run(self, driver: Any, params: Mapping[str, Any]) -> AutoRunResult:
        """Run 2..N when a program is cached for this workflow, else Run 1."""
        try:
            import openadapt_flow.verdict  # noqa: F401
        except ImportError as exc:
            raise ImportError(
                "auto_compile checks saves with openadapt-flow's verdict kernel. "
                "Install with: pip install 'openadapt-flow>=4.1' (Python 3.11 or 3.12)"
            ) from exc
        self._receipt_key()  # before the form, so a key problem changes nothing
        params = dict(params)
        try:
            program = self.load_program()
        except (OSError, ValueError, KeyError, TypeError) as exc:
            return self._result(
                AutoRunOutcome.STOPPED,
                "warm",
                item_key="",
                reason=f"cached program can't be used: {exc}",
                params=params,
            )
        if program is None:
            return self._cold(driver, params)
        return self._warm(driver, params, program)

    # -- lease --------------------------------------------------------------
    def _claim(self, lease: Any, item_key: str) -> LeaseClaim:
        claim = lease.claim(self.app, item_key)
        # Another worker holds the record, maybe with its save in flight. Wait
        # for it to end: a commit means skip, a release means ours to do. A
        # save left uncertain by a worker that died keeps it held until a
        # person resolves it, so the wait runs out and this run stops.
        if claim.decision in (ClaimDecision.WAIT, ClaimDecision.HELD_UNCERTAIN):
            lease.wait(
                self.app,
                item_key,
                timeout_s=self.lease_wait_s,
                poll_s=self.lease_poll_s,
            )
            claim = lease.claim(self.app, item_key)
        return claim

    def _cannot_reopen(
        self,
        mode: str,
        item_key: str,
        params: Mapping[str, Any],
        program: CompiledProgram | None = None,
    ) -> AutoRunResult:
        return self._result(
            AutoRunOutcome.STOPPED,
            mode,
            item_key=item_key,
            reason=(
                "this driver can't reopen the saved record, and a success screen "
                "alone can't show a value the store dropped; give the driver "
                "reopen_text (PlaywrightDriver(page, reopen_url=...)) or pass "
                "require_reopen=False; nothing was done"
            ),
            params=params,
            program=program,
        )

    def _no_lease(
        self, exc: Exception, mode: str, item_key: str, params: Mapping[str, Any]
    ) -> AutoRunResult:
        return self._result(
            AutoRunOutcome.STOPPED,
            mode,
            item_key=item_key,
            reason=f"the work lease could not be reached ({exc}); nothing was done",
            params=params,
        )

    def _not_granted(
        self, claim: LeaseClaim, mode: str, item_key: str, params: Mapping[str, Any]
    ) -> AutoRunResult:
        if claim.decision is ClaimDecision.SKIP_COMMITTED:
            return self._result(
                AutoRunOutcome.DUPLICATE_SKIPPED,
                mode,
                item_key=item_key,
                reason="this record was already saved; nothing was done",
                params=params,
            )
        holder = claim.record.holder if claim.record is not None else "?"
        return self._result(
            AutoRunOutcome.STOPPED,
            mode,
            item_key=item_key,
            reason=f"record is held by {holder} ({claim.decision.value}); nothing was done",
            params=params,
        )

    # -- Run 1 --------------------------------------------------------------
    def _cold(self, driver: Any, params: dict[str, Any]) -> AutoRunResult:
        from openadapt_flow.verdict import Errored, Observed, observe

        try:
            key_fields = _key_fields(params, self.key)
        except KeyError as exc:
            return self._result(
                AutoRunOutcome.STOPPED,
                "cold",
                item_key="",
                reason=str(exc),
                params=params,
            )
        item_key = canonical_item_key(*(params[k] for k in key_fields))
        reopen = _reopener(driver, params)
        if self.require_reopen and reopen is None:
            return self._cannot_reopen("cold", item_key, params)
        try:
            lease = self._lease()
            claim = self._claim(lease, item_key)
        except LeaseUnavailable as exc:
            return self._no_lease(exc, "cold", item_key, params)
        if not claim.granted:
            return self._not_granted(claim, "cold", item_key, params)

        run_id = uuid.uuid4().hex
        state: dict[str, Any] = {}
        recorder: _Recorder

        def on_submit(target: str) -> None:
            if "check" in state:
                recorder.rejected = True
                raise CommitRejected("a second save in one run is not compiled")
            if any(s.op == "click" and s.target == target for s in recorder.steps):
                # The control now named as the save was already clicked as a
                # plain step, so it may have saved once already.
                state["clicked_before"] = True
                recorder._refuse(
                    f"{target} was already clicked as a step before the save; "
                    "it may have saved, so the record is held for a person"
                )
            fields = {s.target: s.value or "" for s in recorder.steps if s.op == "fill"}
            card = StagedCard(
                workflow_id=self.workflow_id,
                app=self.app,
                item_key=item_key,
                commit_target=target,
                fields=fields,
                params=dict(params),
                steps=tuple(recorder.steps),
            )
            hook = self.on_before_commit
            if hook is not None and hook(card) is not True:
                recorder.rejected = True
                raise CommitRejected("on_before_commit refused the save")
            before = observe(driver.screen_text)
            if not isinstance(before, Observed) or not isinstance(before.value, str):
                recorder.rejected = True
                raise CommitRejected("the screen could not be read before the save")
            already = _markers_in(before.value, self.error_markers)
            markers = tuple(m for m in self.error_markers if m not in already)
            check = _ScreenCheck(
                app=self.app,
                run_id=run_id,
                expected={k: v for k, v in fields.items() if _fold(v)},
                markers=markers,
                reopen=reopen,
                context=tuple(str(v) for v in params.values()),
            )
            state["check"] = check
            state["commit_target"] = target
            recorder.sealed = True

            def send() -> Any:
                # Recorded before the click, so a lease call that fails after
                # it can't make the receipt say nothing was sent.
                state["dispatched"] = True
                return driver.click(target)

            state["settle"] = self._settler(check, driver).run(
                send,
                app=self.app,
                item_key=item_key,
                lease=lease,
                claim=claim,
            )

        recorder = _Recorder(
            driver,
            on_submit,
            commit_targets=self.commit_targets,
            safe_clicks=self.safe_clicks,
        )
        calls = {"n": 0}
        with lease.keep_alive(claim):
            outcome = observe(lambda: self._drive_agent(recorder, params, calls))
        settled: SettleResult | None = state.get("settle")
        if settled is None and (state.get("clicked_before") or state.get("dispatched")):
            # A save may have reached the app but its outcome is unknown: the
            # plain click on the save control, or a held save whose settle
            # step failed (a lease answer cut off, say). Keep the record held.
            _quietly(
                lambda: lease.mark_uncertain(
                    claim,
                    note="save_clicked_as_step"
                    if state.get("clicked_before")
                    else "settle_failed",
                )
            )
            why = (
                f"{recorder.refusal}; the save was not sent again"
                if state.get("clicked_before")
                else (
                    "the save was sent but its outcome could not be settled ("
                    + (
                        f"{outcome.exc_type}: {outcome.reason}"
                        if isinstance(outcome, Errored)
                        else "no settle result"
                    )
                    + "); the record is held for a person"
                )
            )
            return self._result(
                AutoRunOutcome.STOPPED,
                "cold",
                item_key=item_key,
                reason=why,
                params=params,
                agent_calls=calls["n"],
                submits=1,
            )
        if settled is None:
            _quietly(lambda: lease.release(claim, note="run1_no_save"))
            if recorder.refusal:
                reason = f"{recorder.refusal}; nothing was sent"
            elif recorder.rejected:
                reason = "the save was refused before it was sent"
            elif isinstance(outcome, Errored):
                reason = (
                    f"agent stopped before a save: {outcome.exc_type}: {outcome.reason}"
                )
            else:
                reason = "agent finished without a save"
            return self._result(
                AutoRunOutcome.STOPPED,
                "cold",
                item_key=item_key,
                reason=reason,
                params=params,
                agent_calls=calls["n"],
            )
        check = state["check"]
        if not self._confirmed(settled, check):
            return self._unconfirmed(
                settled, check, "cold", item_key, params, agent_calls=calls["n"]
            )
        if recorder.rejected or isinstance(outcome, Errored):
            # The save landed and was checked, but the agent tried more after
            # it (a second save, another step, an error). Those steps were not
            # run; don't compile a trace that isn't one save.
            why = (
                recorder.refusal or "a second save was refused"
                if recorder.rejected
                else outcome.reason
            )
            return self._result(
                AutoRunOutcome.VERIFIED,
                "cold",
                item_key=item_key,
                reason=f"saved and checked ({check.reason}); not compiled: {why}",
                params=params,
                agent_calls=calls["n"],
                submits=settled.submits,
                checked_how=check.checked_how,
                settle=settled,
            )
        program, why_not = self._compile(
            recorder.steps, state["commit_target"], params, key_fields, check
        )
        path = self._save_program(program) if program is not None else None
        if program is not None and path is None:
            program, why_not = None, "the program file is locked by another worker"
        return self._result(
            AutoRunOutcome.VERIFIED,
            "cold",
            item_key=item_key,
            reason=f"saved and checked ({check.reason}); "
            + ("compiled" if program is not None else f"not compiled: {why_not}"),
            params=params,
            agent_calls=calls["n"],
            submits=settled.submits,
            checked_how=check.checked_how,
            settle=settled,
            compiled=program is not None,
            program=program,
            program_path=path,
        )

    def _drive_agent(
        self, recorder: _Recorder, params: dict[str, Any], calls: dict[str, int]
    ) -> None:
        act = getattr(self.agent, "act", None)
        if not callable(act):
            calls["n"] += 1
            self.agent(recorder, dict(params))
            return
        task = {
            "workflow_id": self.workflow_id,
            "app": self.app,
            "params": dict(params),
        }
        history: list[Any] = []
        for step in range(self.max_agent_steps):
            observation = {"screen_text": recorder.screen_text(), "step": step}
            calls["n"] += 1
            action = act(observation, task, list(history))
            kind = str(_action_field(action, "type", "action") or "").lower()
            if kind in _TERMINAL_ACTION_TYPES:
                return
            target = _action_field(action, "target", "selector", "url")
            if target is None:
                raise ValueError(f"action {kind!r} has no target")
            if kind in ("goto", "navigate"):
                recorder.goto(str(target))
            elif kind in ("fill", "type"):
                recorder.fill(
                    str(target), str(_action_field(action, "value", "text") or "")
                )
            elif kind == "submit" or (
                kind == "click" and _action_field(action, "commit")
            ):
                recorder.submit(str(target))
            elif kind == "click":
                recorder.click(str(target))
            else:
                raise ValueError(f"unknown action type {kind!r}")
            history.append(action)
        raise RuntimeError(f"agent did not finish in {self.max_agent_steps} steps")

    def _compile(
        self,
        steps: list[ProgramStep],
        commit_target: str,
        params: Mapping[str, Any],
        key_fields: tuple[str, ...],
        check: _ScreenCheck,
    ) -> tuple[CompiledProgram | None, str]:
        """The program for a verified trace, or ``(None, why not)``.

        Every typed value must come from exactly one parameter, or its field
        must be listed in ``constants``; otherwise Run 2 would type Run 1's
        data. Every parameter must be typed somewhere unless it names the
        record, or Run 2 would ignore its value. A ``goto`` URL that holds a
        parameter value would open Run 1's record, so it is not compiled.
        """
        saves = {commit_target, *self.commit_targets}
        for step in steps:
            if step.op == "click" and step.target in saves:
                return None, (
                    f"the trace clicks the save control {step.target} as a step; "
                    "replaying it would save twice"
                )
        values = {k: str(v) for k, v in params.items()}
        out: list[ProgramStep] = []
        bound: set[str] = set()
        for step in steps:
            if step.op == "goto":
                url = urllib.parse.unquote_plus(step.target)
                inside = sorted(k for k, v in values.items() if _shows(v, url))
                if inside:
                    return None, (
                        f"a goto address holds the value of {', '.join(inside)}, "
                        "so Run 2 would open Run 1's record"
                    )
                out.append(step)
                continue
            if step.op != "fill":
                out.append(step)
                continue
            value = step.value or ""
            sources = sorted(k for k, v in values.items() if v == value)
            if len(sources) > 1:
                return None, (
                    f"the value typed into {step.target} matches several "
                    f"parameters ({', '.join(sources)})"
                )
            if sources:
                bound.add(sources[0])
                out.append(
                    ProgramStep(
                        "fill", step.target, param=sources[0], check=bool(_fold(value))
                    )
                )
                continue
            if step.target in self.constants:
                out.append(
                    ProgramStep(
                        "fill", step.target, value=value, check=bool(_fold(value))
                    )
                )
                continue
            inside = sorted(
                k for k, v in values.items() if _fold(v) and _shows(v, value)
            )
            return None, (
                f"the value typed into {step.target} is "
                + (
                    f"built from {', '.join(inside)} but is not equal to it"
                    if inside
                    else "no parameter"
                )
                + "; pass it as its own parameter, or list the field in "
                "constants= when it is the same on every run"
            )
        unused = sorted(k for k in values if k not in bound and k not in key_fields)
        if unused:
            return None, (
                f"parameter(s) {', '.join(unused)} were not typed into any field "
                "(an empty value can't show which field it belongs to), so Run 2 "
                "would ignore them"
            )
        trace = [s.to_json() for s in steps] + [
            {"op": "submit", "target": commit_target}
        ]
        program = CompiledProgram(
            workflow_id=self.workflow_id,
            app=self.app,
            steps=tuple(out),
            commit_target=commit_target,
            params=tuple(sorted(params)),
            item_key_fields=key_fields,
            error_markers=check.markers,
            check_reopened=check.reopen is not None,
            source_trace_sha256=_sha256(trace),
        )
        return program, ""

    # -- Run 2..N -----------------------------------------------------------
    def _warm(
        self, driver: Any, params: dict[str, Any], program: CompiledProgram
    ) -> AutoRunResult:
        from openadapt_flow.verdict import Errored

        if set(params) != set(program.params):
            return self._result(
                AutoRunOutcome.STOPPED,
                "warm",
                item_key="",
                reason=(
                    f"params {sorted(params)} don't match the program's "
                    f"{list(program.params)}; nothing was done"
                ),
                params=params,
                program=program,
            )
        item_key = program.item_key(params)
        if any(
            s.op == "click" and s.target == program.commit_target for s in program.steps
        ):
            return self._result(
                AutoRunOutcome.STOPPED,
                "warm",
                item_key=item_key,
                reason="the program clicks its save control as a step; nothing was done",
                params=params,
                program=program,
            )
        reopen = _reopener(driver, params)
        if (self.require_reopen or program.check_reopened) and reopen is None:
            return self._cannot_reopen("warm", item_key, params, program)
        try:
            lease = self._lease()
            claim = self._claim(lease, item_key)
        except LeaseUnavailable as exc:
            return self._no_lease(exc, "warm", item_key, params)
        if not claim.granted:
            return self._not_granted(claim, "warm", item_key, params)

        steps = list(program.steps)
        repaired: list[tuple[str, str]] = []
        for index, step in enumerate(steps):
            if step.op == "goto" and not callable(getattr(driver, "goto", None)):
                _quietly(lambda: lease.release(claim, note="driver_has_no_goto"))
                return self._result(
                    AutoRunOutcome.STOPPED,
                    "warm",
                    item_key=item_key,
                    reason=f"step {index}: this driver can't open the address",
                    params=params,
                    program=program,
                )
            done = self._replay_step(driver, step, params, program)
            note = ""
            # Only fills are repaired: a new click target could be a save
            # control and save outside the lease.
            if isinstance(done, Errored) and not repaired and step.op == "fill":
                proposed, note = self._repair(driver, step.target, params, program)
                taken = {s.target for i, s in enumerate(steps) if i != index}
                if proposed is not None and proposed in taken:
                    note = "; drift repair proposed a selector another step uses"
                    proposed = None
                if proposed is not None:
                    fixed = dataclasses.replace(step, target=proposed)
                    done = self._replay_step(driver, fixed, params, program)
                    if isinstance(done, Errored):
                        note = f"; repair {proposed} failed too"
                    else:
                        repaired.append((step.target, proposed))
                        steps[index] = fixed
            if isinstance(done, Errored):
                _quietly(lambda: lease.release(claim, note="step_failed_before_save"))
                return self._result(
                    AutoRunOutcome.STOPPED,
                    "warm",
                    item_key=item_key,
                    reason=(
                        f"step {index} ({step.op} {step.target}) failed: "
                        f"{done.exc_type}: {done.reason}{note}; nothing was saved"
                    ),
                    params=params,
                    program=program,
                )

        expected = {
            s.target: str(params[s.param]) if s.param else (s.value or "")
            for s in steps
            if s.op == "fill" and s.check
        }
        check = _ScreenCheck(
            app=self.app,
            run_id=uuid.uuid4().hex,
            expected=expected,
            markers=program.error_markers,
            reopen=reopen,
            context=tuple(str(v) for v in params.values()),
        )
        sent: dict[str, bool] = {}

        def send() -> Any:
            sent["dispatched"] = True
            return driver.click(program.commit_target)

        ran = _quietly(
            lambda: self._settler(check, driver).run(
                send,
                app=self.app,
                item_key=item_key,
                lease=lease,
                claim=claim,
            )
        )
        if isinstance(ran, Errored):
            # The settle step failed (a lease answer cut off, say). If the
            # save was clicked, its outcome is unknown: keep the record held.
            if sent:
                _quietly(lambda: lease.mark_uncertain(claim, note="settle_failed"))
            else:
                _quietly(lambda: lease.release(claim, note="settle_failed"))
            return self._result(
                AutoRunOutcome.STOPPED,
                "warm",
                item_key=item_key,
                reason=(
                    f"the save step failed: {ran.exc_type}: {ran.reason}; "
                    + (
                        "the save was sent, so the record is held for a person"
                        if sent
                        else "nothing was saved"
                    )
                ),
                params=params,
                submits=1 if sent else 0,
                program=program,
            )
        settled: SettleResult = ran.value
        if not self._confirmed(settled, check):
            # A repaired selector that didn't verify is never kept.
            return self._unconfirmed(
                settled, check, "warm", item_key, params, program=program
            )
        used = program
        path: Path | None = self.program_path
        reason = f"replayed with no agent; {check.reason}"
        if repaired:
            used = dataclasses.replace(
                program, steps=tuple(steps), check_reopened=reopen is not None
            )
            path = self._save_program(used, replacing=program)
            changes = ", ".join(f"{old} -> {new}" for old, new in repaired)
            reason += f"; repaired {changes}; " + (
                "program updated"
                if path is not None
                else "program not updated: the file changed during the run"
            )
        return self._result(
            AutoRunOutcome.VERIFIED,
            "warm",
            item_key=item_key,
            reason=reason,
            params=params,
            submits=settled.submits,
            checked_how=check.checked_how,
            settle=settled,
            program=used,
            program_path=path,
            repaired=tuple(repaired),
        )

    def _replay_step(
        self,
        driver: Any,
        step: ProgramStep,
        params: Mapping[str, Any],
        program: CompiledProgram,
    ) -> Any:
        from openadapt_flow.verdict import Observed, observe

        if step.op == "goto":
            return observe(lambda: driver.goto(step.target))
        if step.op == "fill":
            value = str(params[step.param]) if step.param else (step.value or "")
            return observe(lambda: driver.fill(step.target, value))

        def refuse(why: str) -> Any:
            def stop() -> None:
                raise RuntimeError(why)

            return observe(stop)

        # A recorded click is checked again before it is sent: the page may
        # have changed so the element now saves the form.
        if step.target == program.commit_target or step.target in self.commit_targets:
            return refuse(f"{step.target} is a save control; it is never a step")
        probe = getattr(driver, "is_submit_control", None)
        if callable(probe):
            role = observe(lambda: probe(step.target))
            if not isinstance(role, Observed) or role.value is not False:
                return refuse(
                    f"{step.target} now submits its form, or its role could not "
                    "be read; it was not clicked"
                )
        return observe(lambda: driver.click(step.target))

    def _repair(
        self,
        driver: Any,
        failed: str,
        params: Mapping[str, Any],
        program: CompiledProgram,
    ) -> tuple[str | None, str]:
        """Ask ``on_drift_repair`` for a new selector, showing it only the
        masked page. Returns ``(selector or None, note for the reason)``."""
        from openadapt_flow.verdict import Observed, observe

        hook = self.on_drift_repair
        if hook is None:
            return None, ""
        dom = getattr(driver, "dom", None)
        if not callable(dom):
            return None, "; no drift repair: the driver can't read the page"
        page = observe(dom)
        if not isinstance(page, Observed) or not isinstance(page.value, str):
            return None, "; no drift repair: the page could not be read"
        raw = [*params.values(), *(s.value for s in program.steps if s.value)]
        mask = _RepairMask(raw)
        try:
            twin = mask.html(page.value)
            masked_failed = mask.text(failed)
            mask.check(masked_failed)
        except ValueError as exc:
            return None, f"; no drift repair: {exc}"
        answer = observe(lambda: hook(twin, masked_failed))
        if not isinstance(answer, Observed) or not isinstance(answer.value, str):
            return None, "; drift repair proposed no selector"
        proposed = mask.unmask(answer.value.strip())
        if not proposed or proposed == failed:
            return None, "; drift repair proposed no new selector"
        if any(_shows(str(v), proposed) for v in raw if _fold(str(v))):
            return None, "; drift repair proposed a selector that names a typed value"
        if proposed == program.commit_target or proposed in self.commit_targets:
            return None, "; drift repair proposed the save control"
        probe = getattr(driver, "is_submit_control", None)
        if callable(probe):
            role = observe(lambda: probe(proposed))
            if isinstance(role, Observed) and role.value is True:
                return None, "; drift repair proposed a control that submits the form"
        return proposed, ""

    # -- outcomes -----------------------------------------------------------
    @staticmethod
    def _confirmed(settled: SettleResult, check: _ScreenCheck) -> bool:
        return (
            settled.outcome is SettleOutcome.COMMITTED
            and settled.lease_committed
            and check.passed
        )

    def _unconfirmed(
        self,
        settled: SettleResult,
        check: _ScreenCheck,
        mode: str,
        item_key: str,
        params: Mapping[str, Any],
        *,
        agent_calls: int = 0,
        program: CompiledProgram | None = None,
    ) -> AutoRunResult:
        return self._result(
            AutoRunOutcome.STOPPED,
            mode,
            item_key=item_key,
            reason=(
                f"save {settled.outcome.value}: {settled.reason}; "
                f"post-save check: {check.reason}"
            ),
            params=params,
            agent_calls=agent_calls,
            submits=settled.submits,
            refuted=check.refuted,
            checked_how=check.checked_how if check.refuted else "unchecked",
            settle=settled,
            program=program,
        )

    def _result(
        self,
        outcome: AutoRunOutcome,
        mode: str,
        *,
        item_key: str,
        reason: str,
        params: Mapping[str, Any],
        agent_calls: int = 0,
        submits: int = 0,
        checked_how: str = "unchecked",
        refuted: bool = False,
        settle: SettleResult | None = None,
        compiled: bool = False,
        program: CompiledProgram | None = None,
        program_path: Path | None = None,
        repaired: tuple[tuple[str, str], ...] = (),
    ) -> AutoRunResult:
        from openadapt.wrap_sdk import WrapOutcome, _build_receipt, _sha256_hex

        if outcome is AutoRunOutcome.VERIFIED:
            wrap_outcome = WrapOutcome.CONFIRMED
        elif submits and refuted:
            wrap_outcome = WrapOutcome.REFUTED
        elif submits:
            wrap_outcome = WrapOutcome.UNCERTAIN
        else:
            wrap_outcome = WrapOutcome.BLOCKED
            checked_how = "unchecked"
        program_sha = program.sha256 if program is not None else None
        receipt = _build_receipt(
            outcome=wrap_outcome,
            checked_how=checked_how,
            action=f"auto_compile:{self.workflow_id}",
            request_key=_sha256_hex({"app": self.app, "item_key": item_key}),
            arguments_sha256=_sha256_hex(dict(params)),
            dispatched=submits > 0,
            identity={
                "workflow_id": self.workflow_id,
                "app": self.app,
                # A digest: the key is built from the record's own values.
                "item_key_sha256": _sha256_hex({"item_key": item_key}),
                "mode": mode,
                "result": outcome.value,
                "agent_calls": agent_calls,
                "submits": submits,
                "program_sha256": program_sha,
            },
            declared_by={
                "workflow_id": "caller",
                "app": "caller",
                "item_key_sha256": "auto_compile",
            },
            reason=reason,
            contract_receipt_sha256=program_sha,
            signing_key=self._receipt_key(),
        )
        return AutoRunResult(
            outcome=outcome,
            mode=mode,
            workflow_id=self.workflow_id,
            app=self.app,
            item_key=item_key,
            agent_calls=agent_calls,
            submits=submits,
            reason=reason,
            receipt=receipt,
            compiled=compiled,
            program_path=program_path,
            program_sha256=program_sha,
            settle=settle,
            repaired=repaired,
        )


def auto_compile(agent: Any, *, workflow_id: str, **options: Any) -> AutoCompiler:
    """``auto_compile(agent, workflow_id="new-contact").run(driver, params)``.

    See ``AutoCompiler`` for the options (``app``, ``cache_dir``, ``key``,
    ``on_before_commit``, ``signing_key``, ``lease``, ``settle_options``,
    ``require_reopen``, ``commit_targets``, ``safe_clicks``, ``constants``,
    ``on_drift_repair``). ``openadapt.wrap(agent, auto_compile={...})`` builds
    the same thing.
    """
    return AutoCompiler(agent, workflow_id, **options)


# ---------------------------------------------------------------------------
# sign-off before the save
# ---------------------------------------------------------------------------

_VAR_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_NOT_SENT = "(not sent)"


def _card_secrets(card: StagedCard) -> list[str]:
    """Every value the card must not carry: parameters, typed values (also
    those that match no parameter) and values in the recorded steps."""
    raw = [
        *card.params.values(),
        *card.fields.values(),
        *(s.value for s in card.steps if s.value),
    ]
    return sorted({str(v) for v in raw if _fold(str(v))}, key=len, reverse=True)


#: The card fields this computer writes from data; the rest are fixed words,
#: a random id and a timestamp.
_CARD_TEXT_FIELDS = (
    "portal_origin",
    "staged_bindings",
    "control_labels",
    "control_selectors",
    "workflow_summary",
)


def _card_leaks(payload: Mapping[str, Any], secrets: list[str]) -> bool:
    """True when any text field of ``payload`` shows a value from ``secrets``."""
    texts: list[str] = []
    for name in _CARD_TEXT_FIELDS:
        value = payload.get(name)
        if isinstance(value, Mapping):
            texts += [str(k) for k in value] + [str(v) for v in value.values()]
        else:
            texts.append(str(value))
    blob = "\n".join(texts)
    return any(
        _shows(v, blob) or _shows(v, urllib.parse.unquote_plus(blob)) for v in secrets
    )


def zero_phi_prepare_card(
    card: StagedCard, *, card_id: str | None = None
) -> dict[str, Any]:
    """The sign-off card for ``card`` with no typed value in it.

    Each filled field is bound to the parameter it came from (``$name``), or
    to ``(not sent)`` when its value matches no single parameter. Any other
    text that contains a parameter value or a typed value (a selector, the
    app name, the workflow id) is replaced by ``(not sent)`` too. The origin
    is the scheme, host and port only, never a user name or password in the
    URL. The card id is random, so it says nothing about the record.

    The finished card is checked again: if any text field still shows one of
    those values, ``ValueError`` is raised and nothing should be sent.
    """
    secrets = _card_secrets(card)
    folded = [_fold(v) for v in secrets]

    def scrub(text: str) -> str:
        low = _fold(text)
        return _NOT_SENT if any(v in low for v in folded) else text

    bindings: dict[str, str] = {}
    labels: dict[str, str] = {}
    selectors: dict[str, str] = {}
    for index, (target, value) in enumerate(card.fields.items()):
        sources = [k for k, v in card.params.items() if str(v) == value]
        if len(sources) == 1 and _fold(value) and _VAR_NAME.match(sources[0]):
            bindings[str(index)] = f"${sources[0]}"
        else:
            bindings[str(index)] = _NOT_SENT
        labels[str(index)] = scrub(target)
        selectors[str(index)] = scrub(target)
    origin = ""
    for step in card.steps:
        if step.op == "goto":
            url = urllib.parse.urlsplit(step.target)
            host = url.hostname or ""
            if url.scheme and host:
                port = f":{url.port}" if url.port else ""
                origin = f"{url.scheme}://{host}{port}"
            break
    origin = scrub(origin or f"app:{card.app}")
    summary = scrub(
        f"{card.workflow_id}: {len(card.fields)} field(s) staged, "
        f"saved by {card.commit_target}"
    )
    payload = {
        "card_id": card_id or f"ac_{uuid.uuid4().hex}",
        "portal_origin": origin if origin != _NOT_SENT else "app",
        "staged_bindings": bindings,
        "unresolved_slots": [],
        "control_labels": labels,
        "control_selectors": selectors,
        "created_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "workflow_summary": summary,
        "commit_mode": "DRAFT_TO_COMMIT",
        "redacted_preview": True,
    }
    if _card_leaks(payload, secrets):
        raise ValueError("the sign-off card still shows a typed value; not sent")
    return payload


class _CloudPrepareGate:
    """The callable ``cloud_prepare_gate`` returns."""

    def __init__(
        self,
        base_url: str,
        api_key: str | None,
        *,
        timeout_s: float,
        poll_s: float,
        request_timeout_s: float,
        sleep: Callable[[float], None],
        clock: Callable[[], float],
    ) -> None:
        self.url = base_url.rstrip("/") + "/api/prepare"
        self.api_key = api_key or None
        self.timeout_s = timeout_s
        self.poll_s = poll_s
        self.request_timeout_s = request_timeout_s
        self.sleep = sleep
        self.clock = clock
        self.last_card_id: str | None = None
        self.last_status: str = "not sent"
        self._opener = no_redirect_opener()

    def _call(
        self, url: str, body: Mapping[str, Any] | None = None, *, timeout_s: float
    ) -> Any:
        headers = {"Accept": "application/json"}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        req = urllib.request.Request(
            url, data=data, headers=headers, method="POST" if data else "GET"
        )
        # Redirects are refused, so the API key goes only to base_url.
        with self._opener.open(req, timeout=timeout_s) as resp:
            return json.loads(resp.read() or b"null")

    def __call__(self, card: StagedCard) -> bool:
        try:
            payload = zero_phi_prepare_card(card)
        except ValueError as exc:
            self.last_status = f"not queued: {exc}"
            return False
        card_id = payload["card_id"]
        self.last_card_id = card_id
        deadline = self.clock() + max(0.0, self.timeout_s)
        try:
            sent = self._call(
                self.url,
                {"type": "enqueue", "card": payload},
                timeout_s=self.request_timeout_s,
            )
        except (urllib.error.URLError, OSError, ValueError, HTTPException) as exc:
            self.last_status = f"not queued: {exc}"
            return False
        if not isinstance(sent, Mapping) or sent.get("accepted") is not True:
            self.last_status = f"not queued: {sent!r}"
            return False
        query = self.url + "?" + urllib.parse.urlencode({"card_id": card_id})
        while True:
            left = deadline - self.clock()
            if left <= 0:
                self.last_status = "timed out while pending"
                return False
            try:
                answer = self._call(
                    query, timeout_s=max(0.001, min(self.request_timeout_s, left))
                )
            except (urllib.error.URLError, OSError, ValueError, HTTPException) as exc:
                self.last_status = f"status unreadable: {exc}"
                return False
            status = answer.get("status") if isinstance(answer, Mapping) else None
            if not isinstance(answer, Mapping) or answer.get("card_id") != card_id:
                self.last_status = f"status for another card: {answer!r}"
                return False
            # An approval that arrives after the deadline is not accepted.
            if self.clock() >= deadline:
                self.last_status = "timed out while pending"
                return False
            self.last_status = str(status)
            if status == "approved":
                return True
            if status != "pending":
                return False
            self.sleep(max(0.0, min(self.poll_s, deadline - self.clock())))


def cloud_prepare_gate(
    base_url: str,
    api_key: str | None = None,
    *,
    timeout_s: float = 600.0,
    poll_s: float = 2.0,
    request_timeout_s: float = 10.0,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> Callable[[StagedCard], bool]:
    """An ``on_before_commit`` that waits for a person to sign off the save.

    It posts ``{"type": "enqueue", "card": zero_phi_prepare_card(card)}`` to
    ``<base_url>/api/prepare`` (``Authorization: Bearer <api_key>``), then
    polls ``GET <base_url>/api/prepare?card_id=<id>`` every ``poll_s``. It
    returns True only when the status is ``approved``. ``rejected``,
    ``not_found``, an answer for a different card, any HTTP or network error,
    and ``timeout_s`` passing while ``pending`` all return False, and then
    ``auto_compile`` sends nothing.

    The returned callable keeps ``last_card_id`` and ``last_status`` for logs.
    """
    return _CloudPrepareGate(
        base_url,
        api_key,
        timeout_s=timeout_s,
        poll_s=poll_s,
        request_timeout_s=request_timeout_s,
        sleep=sleep,
        clock=clock,
    )
