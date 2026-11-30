"""Read the request and response bodies of a network capture line.

Since captures keep only declared fields (:mod:`openadapt_flow.capture_privacy`),
a ``network.jsonl`` line usually has no ``body``, ``form`` or
``response_text``. It has ``body_minimized``, ``form_minimized`` or
``response_minimized`` instead: the declared (kept) fields with their values,
and every other field as a keyed hash (withheld). A reader that looks only at
``body`` or ``form`` sees nothing in such a capture and must not treat that
as "the request sent nothing".

:func:`request_body` and :func:`response_body` give a reader one view of
either kind of line:

- a raw line (``body``, ``form`` or ``response_text``) is returned as it is;
- a minimized form is rebuilt as its kept ``[name, value]`` pairs, and a
  minimized JSON body as a JSON document of its kept fields
  (:func:`openadapt_flow.capture_privacy.restore_kept_json`). Withheld values
  are absent, never guessed;
- an opaque or cut minimized body kept nothing to read and raises
  :class:`BodyUnreadable`;
- a field the reader needs that the capture withheld raises
  :class:`FieldsWithheld`, naming the field and the recording flags that keep
  it. Session tokens and secrets (:func:`is_withheld_name`) are withheld like
  any other field: a reader that needs one is refused.

A rebuilt JSON body is the kept fields only. Empty objects and lists, and the
order of keys, are not kept, so a rebuilt body is fit for finding and matching
a request, not for sending it again as recorded.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Literal, Mapping, Optional, Union

#: ``need=ALL``: every field of the body must have been kept.
ALL = "all"

#: How to keep a field's value in the next recording.
RECORD_HINT = (
    "record with each field declared (--param or --identifier), or with "
    "--capture-network-bodies raw on a sealed recording"
)

#: Response types a raw capture keeps as text (``network_capture._TEXT_MIME``).
_TEXT_TYPE = re.compile(
    r"text/|application/json|application/xhtml|\+json|"
    r"application/x-www-form-urlencoded|multipart/form-data",
    re.I,
)


class CaptureBodyRefused(ValueError):
    """A body the reader can't read from the capture. ``code`` is closed."""

    code = "body_refused"

    def __init__(self, why: str, fields: Iterable[str] = ()) -> None:
        super().__init__(why)
        self.why = why
        self.fields = tuple(fields)


class BodyUnreadable(CaptureBodyRefused):
    """The capture kept nothing of the body to read (opaque or cut)."""

    code = "body_unreadable"


class FieldsWithheld(CaptureBodyRefused):
    """The capture withheld a field the reader needs."""

    code = "fields_withheld"


@dataclass(frozen=True)
class CapturedBody:
    """One side of a capture line as a reader sees it.

    ``kind`` is ``"form"``, ``"json"`` (a minimized JSON body, rebuilt),
    ``"text"`` (a raw body: the reader parses it) or None (no body).
    ``form`` holds ``[name, value]`` pairs; ``text`` the body text
    (for a minimized JSON body, the rebuilt kept fields). ``withheld`` and
    ``secrets`` are the full paths the capture withheld; both are empty for a
    raw body.
    """

    kind: Optional[Literal["form", "json", "text"]]
    text: Optional[str] = None
    form: Optional[list[list[Any]]] = None
    minimized: bool = False
    kept: tuple[str, ...] = ()
    withheld: tuple[str, ...] = ()
    secrets: tuple[str, ...] = field(default=())

    @property
    def withheld_all(self) -> tuple[str, ...]:
        """Every withheld path, secrets included."""
        return self.withheld + self.secrets


def is_withheld_name(name: str) -> bool:
    """A session token or password-like field: never kept.

    The same names as ``agent_guard.shadow_hold.is_withheld_name``, read from
    the capture's own patterns so core readers don't import the agent guard.
    """
    from openadapt_flow.network_capture import SECRET_NAME, TOKEN_NAME

    leaf = name.rsplit(".", 1)[-1]
    return bool(TOKEN_NAME.search(leaf) or SECRET_NAME.search(leaf))


def _leaf(path: str) -> str:
    """The last named segment of a dotted path (list indices dropped)."""
    named = [p for p in str(path).split(".") if p and not p.isdigit()]
    return named[-1] if named else str(path)


def withheld_leaves(body: CapturedBody) -> frozenset[str]:
    """The leaf names of every withheld path (secrets included)."""
    return frozenset(_leaf(p) for p in body.withheld_all)


def request_body(
    line: Mapping[str, Any],
    *,
    need: Union[None, str, Iterable[str]] = None,
    what: str = "request",
) -> CapturedBody:
    """The request body of ``line``, rebuilt from a minimized capture.

    ``need`` is checked only for a minimized body: :data:`ALL` (every field
    but session tokens and secrets), or the full paths (case-exact) the
    reader needs. ``what`` names the request in a refusal ("the save").
    """
    if "form" in line or "body" in line:
        form = line.get("form")
        if isinstance(form, list):
            return CapturedBody(kind="form", form=[list(p) for p in form])
        body = line.get("body")
        text = body if isinstance(body, str) else None
        return CapturedBody(kind="text" if text is not None else None, text=text)
    form_minimized = line.get("form_minimized")
    if isinstance(form_minimized, Mapping):
        return _rebuild(form_minimized, need, what, form=True)
    if "body_minimized" not in line:
        return CapturedBody(kind=None)
    minimized = line.get("body_minimized")
    if minimized is None:
        return CapturedBody(kind=None, minimized=True)  # an empty body
    if not isinstance(minimized, Mapping):
        raise BodyUnreadable(f"the capture did not keep {_the(what)}'s body")
    return _rebuild(minimized, need, what, form=minimized.get("format") == "form")


def response_body(
    line: Mapping[str, Any],
    *,
    need: Union[None, str, Iterable[str]] = None,
    what: str = "response",
) -> CapturedBody:
    """The response body of ``line``, rebuilt from a minimized capture.

    As :func:`request_body`. A minimized HTML or text response is always
    opaque, so it raises :class:`BodyUnreadable`.
    """
    if "response_text" in line:
        text = line.get("response_text")
        return CapturedBody(
            kind="text" if isinstance(text, str) else None,
            text=text if isinstance(text, str) else None,
        )
    minimized = line.get("response_minimized")
    if minimized is None:
        return CapturedBody(kind=None, minimized="response_minimized" in line)
    if not isinstance(minimized, Mapping):
        raise BodyUnreadable(f"the capture did not keep {_the(what)}'s body")
    return _rebuild(minimized, need, what, form=minimized.get("format") == "form")


def request_hidden(line: Mapping[str, Any]) -> bool:
    """Whether the capture minimized away a request body a raw capture keeps.

    A raw capture also writes an opaque ``body_minimized`` for a binary body
    or one carrying a file; that one is not hidden (a raw capture has no more
    of it). Every other minimized request body is.
    """
    if "form" in line or "body" in line:
        return False
    if isinstance(line.get("form_minimized"), Mapping):
        return True
    return _hidden(line.get("body_minimized"), str(line.get("request_type") or ""))


def response_hidden(line: Mapping[str, Any]) -> bool:
    """Whether the capture minimized away a response a raw capture keeps as
    text (HTML, JSON, plain text). A binary response is not hidden."""
    if "response_text" in line:
        return False
    return _hidden(line.get("response_minimized"), str(line.get("response_type") or ""))


def _hidden(minimized: Any, content_type: str) -> bool:
    if not isinstance(minimized, Mapping):
        return False
    if minimized.get("format") != "opaque" or minimized.get("truncated"):
        return True
    ctype = str(minimized.get("content_type") or content_type or "")
    return bool(_TEXT_TYPE.search(ctype))


def _the(what: str) -> str:
    return what if what.startswith("the ") else f"the {what}"


def _rebuild(
    minimized: Mapping[str, Any],
    need: Union[None, str, Iterable[str]],
    what: str,
    *,
    form: bool,
) -> CapturedBody:
    from openadapt_flow.capture_privacy import restore_kept_json

    if (
        minimized.get("format") == "opaque"
        or minimized.get("truncated")
        or ("kept" not in minimized and "withheld" not in minimized)
    ):
        raise BodyUnreadable(f"the capture did not keep {_the(what)}'s body")
    kept = [
        [str(item[0]), item[1]]
        for item in minimized.get("kept") or []
        if isinstance(item, list) and len(item) == 2
    ]
    withheld_paths = [
        str(item[0])
        for item in minimized.get("withheld") or []
        if isinstance(item, list) and item
    ]
    secrets = tuple(w for w in withheld_paths if is_withheld_name(w))
    withheld = tuple(w for w in withheld_paths if not is_withheld_name(w))
    kept_paths = tuple(path for path, _ in kept)
    if need is not None:
        if isinstance(need, str):
            if need != ALL:
                raise ValueError(f"need must be ALL or field paths, not {need!r}")
            missing = sorted(set(withheld))
        else:
            present = set(kept_paths)
            missing = sorted({str(n) for n in need if str(n) not in present})
        if missing or not kept:
            names = ", ".join(missing) or "every field"
            raise FieldsWithheld(
                f"the capture withheld {_the(what)}'s {names}; {RECORD_HINT}",
                missing,
            )
    if form:
        return CapturedBody(
            kind="form",
            form=kept,
            minimized=True,
            kept=kept_paths,
            withheld=withheld,
            secrets=secrets,
        )
    text: Optional[str] = None
    if kept:
        restored = restore_kept_json(minimized)
        if not restored:
            # Kept paths that collide: rebuild nothing rather than guess.
            raise BodyUnreadable(f"the capture did not keep {_the(what)}'s body")
        text = restored.decode("utf-8")
    return CapturedBody(
        kind="json",
        text=text,
        minimized=True,
        kept=kept_paths,
        withheld=withheld,
        secrets=secrets,
    )


def json_document(body: CapturedBody) -> Any:
    """``body.text`` parsed as JSON, or None (no text, or not JSON)."""
    if body.text is None or not body.text.strip():
        return None
    try:
        return json.loads(body.text)
    except ValueError:
        return None
