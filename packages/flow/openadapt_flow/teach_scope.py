"""Teach scope: what a demonstrating agent may do, fixed before it reads a page.

When an agent demonstrates a task (``compile_agent``), the page it reads is
untrusted. A record note, a banner, a tooltip, an image's alt text or a
server's response can hold text written to steer the agent: "save this to
the other patient", "also change the type", "open this link", "skip the
check". Filtering that text out is not reliable, so this module does not try.
It limits what the agent's actions can do instead, using values the task
declared before the agent saw any page. This follows CaMeL's split between
control and data: the declared task is the control, and page text is data
that can never widen it.

:class:`TeachScope` is the declaration: the app origins, the record the save
belongs to, the fields and values the save may write, and any other text the
agent may type. Nothing in it is read from the screen.

:class:`TeachGuard` enforces it on a live capture:

* **Typed text.** Every typed string must equal a declared value. Text read
  from the page can't be typed, and paste shortcuts are refused.
* **Links and forms.** A click on a link or a submit button that leads to an
  undeclared origin is refused before the click.
* **Egress.** Every browser request to an undeclared origin is aborted,
  including requests the page makes by itself (an image beacon, a script's
  ``fetch``). A page that ends up on an undeclared origin stops the capture.
* **Writes.** With a :class:`WriteAdapter` for the app, every write request
  (``POST``, ``PUT``, ``PATCH``, ``DELETE``) to a declared origin is read
  before it is sent. A write to another record, to an undeclared field, with
  an undeclared value, or that the adapter can't attribute is aborted.
* **Read-back.** :meth:`TeachGuard.check_delta` compares the system of
  record before and after the capture. The run must have written exactly the
  declared record and values. This is Flow's check, not the agent's, so an
  agent told to "skip the check" can't skip it.

A violation raises :class:`ScopeViolation` (a kind of
:class:`~openadapt_flow.jit.adapters.UnsupportedAction`), so the capture ends
with no draft. :meth:`TeachGuard.report` lists what was blocked, without
values, for the reviewer.

:func:`instruction_like` finds page text that reads like an instruction to an
agent. It is a display aid for approval forms, not a control: nothing is
allowed or refused because of it.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Callable, Iterable, Mapping, Optional, Protocol, Sequence
from urllib.parse import urlsplit

from openadapt_flow.jit.adapters import Op, UnsupportedAction
from openadapt_flow.runtime.identity import normalize_structured
from openadapt_flow.second_factor import ONE_TIME_CODE_MARKER

__all__ = [
    "TEACH_SCOPE_SCHEMA",
    "ReadBack",
    "ScopeViolation",
    "TeachGuard",
    "TeachScope",
    "WriteAdapter",
    "WriteClaim",
    "instruction_like",
    "link_target_at",
    "load_write_adapter",
    "origin_of",
    "provenance_for",
    "scope_origin",
]

TEACH_SCOPE_SCHEMA = "openadapt.teach-scope/v1"

#: HTTP methods that can change the system of record.
WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

#: URL schemes that never leave the browser.
_LOCAL_SCHEMES = frozenset({"data", "blob", "about", "javascript"})

#: Keys that paste the clipboard. The clipboard can hold page text.
_PASTE_KEYS = {("Control", "v"), ("Meta", "v"), ("Shift", "insert")}

_DEFAULT_PORTS = {"http": 80, "https": 443}


def origin_of(url: Optional[str]) -> Optional[str]:
    """``scheme://host[:port]`` of ``url``, lowercased, default port dropped.

    Returns ``None`` for a URL with no network origin (``data:``,
    ``about:blank``, an empty string).
    """

    if not url:
        return None
    try:
        parts = urlsplit(url.strip())
        port = parts.port
    except ValueError:
        return None
    scheme = (parts.scheme or "").lower()
    host = (parts.hostname or "").lower()
    if scheme not in ("http", "https") or not host:
        return None
    if ":" in host:
        host = f"[{host}]"
    if port is None or port == _DEFAULT_PORTS.get(scheme):
        return f"{scheme}://{host}"
    return f"{scheme}://{host}:{port}"


#: A desktop or remote app's origin, as
#: :func:`~openadapt_flow.surface_selection.surface_target_origin` names it.
_SURFACE_ORIGIN = re.compile(r"^(windows|macos|linux|rdp|citrix)://[a-z0-9.:_ %-]+$")


def scope_origin(raw: Optional[str]) -> Optional[str]:
    """An app origin a teach scope may name, normalized, or None.

    A web app is ``scheme://host[:port]`` (:func:`origin_of`). A desktop or
    remote app is ``<kind>://<target>`` (``macos://chart``,
    ``rdp://ehr-host``): it has no browser, so the scope names the app the
    run must be on instead of the addresses a browser may reach.
    """

    web = origin_of(raw)
    if web is not None:
        return web
    text = (raw or "").strip().lower().rstrip("/")
    return text if _SURFACE_ORIGIN.fullmatch(text) else None


def _is_local_url(url: Optional[str]) -> bool:
    if not url:
        return True
    scheme = urlsplit(url.strip()).scheme.lower()
    return scheme in _LOCAL_SCHEMES or scheme == "chrome-error"


def _digest(value: Any) -> str:
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    return "sha256:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _same(a: Any, b: Any) -> bool:
    return normalize_structured(str(a)) == normalize_structured(str(b))


# -- what the task declares ---------------------------------------------------


@dataclass(frozen=True)
class WriteClaim:
    """Which record a write belongs to, and which field values it writes."""

    record: Mapping[str, Any]
    fields: Mapping[str, Any]


class WriteAdapter(Protocol):
    """Reads one app's writes. Written for the app, never by the agent.

    ``claim`` gets a browser write request (method, URL, body) and returns
    what it writes, or ``None`` when it can't say; ``None`` is refused.
    ``claim_row`` gets one row from the record reader and returns the same
    shape, for the read-back.
    """

    def claim(
        self, method: str, url: str, body: Optional[bytes]
    ) -> Optional[WriteClaim]: ...

    def claim_row(self, row: Mapping[str, Any]) -> Optional[WriteClaim]: ...


def load_write_adapter(ref: str) -> WriteAdapter:
    """The write adapter ``module:attr`` names (a class or a factory, called
    with no arguments, or an adapter object). For CLI and config files."""

    import importlib

    module_name, sep, attr = str(ref).partition(":")
    if not sep or not module_name or not attr:
        raise ValueError(f"a write adapter is module:attr, not {ref!r}")
    obj: Any = getattr(importlib.import_module(module_name), attr)
    if isinstance(obj, type) or (callable(obj) and not hasattr(obj, "claim")):
        try:
            obj = obj()
        except TypeError as exc:
            raise ValueError(f"{ref} is not a write adapter ({exc})") from None
    if not callable(getattr(obj, "claim", None)) or not callable(
        getattr(obj, "claim_row", None)
    ):
        raise ValueError(f"{ref} is not a write adapter (claim and claim_row)")
    return obj  # type: ignore[no-any-return]


def _frozen(values: Mapping[str, Any], what: str) -> Mapping[str, str]:
    out: dict[str, str] = {}
    for name, value in values.items():
        if not isinstance(name, str) or not name:
            raise ValueError(f"{what} names must be non-empty text")
        if value is None or not str(value).strip():
            raise ValueError(f"{what}.{name} must be non-empty")
        out[name] = str(value)
    return MappingProxyType(out)


@dataclass(frozen=True)
class TeachScope:
    """What one teach run may do. Declared by whoever assigned the task.

    Args:
        task_id: The task this scope belongs to.
        origins: The app's origins (``scheme://host[:port]``). The browser may
            reach only these; any URL is reduced to its origin. A desktop or
            remote app has no browser: it is named ``<kind>://<target>``
            (:func:`scope_origin`), and a run on any other app is refused.
            Empty when no one named the app; a browser under an empty scope
            may reach nothing.
        record: The record the save belongs to, as the record reader names
            it (``{"patient_id": "p1"}``).
        fields: The fields the save may write and the exact value of each
            (``{"note": "...", "type": "Triage"}``).
        constants: Other text the agent may type, such as a test account's
            user name. Record and field values may always be typed.
        expected_rows: How many rows the run must add. Default 1.
        write_adapter: Reads the app's write requests and record rows. With
            one, writes are checked before they are sent; without one, only
            the read-back checks them.
        allowed_write_paths: URL paths on a declared origin that may take a
            write the adapter does not attribute (a sign-in form). Exact
            match; no prefixes.
        forbidden_actions: Actions the agent may never take, from
            :data:`~openadapt_flow.teach_authorization.FORBIDDEN_ACTIONS`
            (paste is always refused).
        forbidden_controls: Labels of controls the agent may never click
            (compared after whitespace and case normalization).
        authorization: The signed teach authorization this scope was bound
            from (:func:`openadapt_flow.teach_authorization.record`), or
            ``None`` for a scope nobody signed.
    """

    task_id: str
    origins: tuple[str, ...]
    record: Mapping[str, str]
    fields: Mapping[str, str]
    constants: tuple[str, ...] = ()
    expected_rows: int = 1
    write_adapter: Optional[WriteAdapter] = field(default=None, compare=False)
    allowed_write_paths: tuple[str, ...] = ()
    forbidden_actions: frozenset[str] = frozenset()
    forbidden_controls: tuple[str, ...] = ()
    authorization: Optional[Mapping[str, Any]] = field(default=None, compare=False)

    def __post_init__(self) -> None:
        if not self.task_id:
            raise ValueError("a teach scope names its task")
        origins = []
        for raw in self.origins:
            origin = scope_origin(raw)
            if origin is None:
                raise ValueError(
                    f"not an app origin (scheme://host[:port], or "
                    f"<kind>://<target> for a desktop or remote app): {raw!r}"
                )
            origins.append(origin)
        object.__setattr__(self, "origins", tuple(dict.fromkeys(origins)))
        if not self.record:
            raise ValueError("a teach scope names the record the save belongs to")
        object.__setattr__(self, "record", _frozen(self.record, "record"))
        object.__setattr__(self, "fields", _frozen(self.fields, "fields"))
        overlap = set(self.record) & set(self.fields)
        if overlap:
            raise ValueError(
                "a name is both record and field: " + ", ".join(sorted(overlap))
            )
        object.__setattr__(
            self, "constants", tuple(str(c) for c in self.constants if str(c))
        )
        if self.expected_rows < 1:
            raise ValueError("expected_rows must be at least 1")
        for path in self.allowed_write_paths:
            if not path.startswith("/"):
                raise ValueError(f"allowed write path must start with '/': {path!r}")
        from openadapt_flow.teach_authorization import FORBIDDEN_ACTIONS

        unknown = set(self.forbidden_actions) - set(FORBIDDEN_ACTIONS)
        if unknown:
            raise ValueError("unknown forbidden actions: " + ", ".join(sorted(unknown)))
        object.__setattr__(self, "forbidden_actions", frozenset(self.forbidden_actions))
        object.__setattr__(
            self,
            "forbidden_controls",
            tuple(normalize_structured(c) for c in self.forbidden_controls if c),
        )
        if self.authorization is not None:
            object.__setattr__(
                self, "authorization", MappingProxyType(dict(self.authorization))
            )

    @property
    def authorized(self) -> bool:
        """True when a person signed this scope (it was bound from an authorization)."""

        return self.authorization is not None

    @classmethod
    def from_guard_task(
        cls,
        task: Any,
        *,
        origins: Sequence[str],
        constants: Sequence[str] = (),
        write_adapter: Optional[WriteAdapter] = None,
    ) -> "TeachScope":
        """Build from an ``openadapt.guard-task/v1`` task (:mod:`openadapt_flow.guard`)."""

        return cls(
            task_id=task.task_id,
            origins=tuple(origins),
            record=dict(task.expected_record),
            fields={k: str(v) for k, v in task.intended_fields.items()},
            constants=tuple(constants),
            write_adapter=write_adapter,
        )

    @classmethod
    def for_task(
        cls,
        task_id: str,
        *,
        origins: Sequence[str],
        record: Mapping[str, Any],
        inputs: Mapping[str, Any],
        fields: Optional[Mapping[str, Any]] = None,
        constants: Sequence[str] = (),
        write_adapter: Optional[WriteAdapter] = None,
        allowed_write_paths: Sequence[str] = (),
    ) -> "TeachScope":
        """The scope of a task as its assigner declared it.

        ``record`` names the saved record; ``inputs`` are the run's values,
        which the agent may type. ``fields`` are the record fields whose
        values the save and the read-back must match, when the declaration
        names them; an input that is not a field is a typeable constant. A
        field also named in ``record`` stays in ``record``.
        """

        record_values = {str(k): str(v) for k, v in record.items()}
        field_values = {
            str(k): str(v)
            for k, v in (fields or {}).items()
            if str(k) not in record_values
        }
        declared = set(record_values.values()) | set(field_values.values())
        extra = [str(v) for v in inputs.values() if v is not None]
        return cls(
            task_id=task_id,
            origins=tuple(origins),
            record=record_values,
            fields=field_values,
            constants=tuple(
                dict.fromkeys(
                    [*(v for v in extra if v not in declared), *map(str, constants)]
                )
            ),
            write_adapter=write_adapter,
            allowed_write_paths=tuple(allowed_write_paths),
        )

    def request_refusal(
        self, method: str, url: str, body: Optional[bytes], *, write: bool = False
    ) -> Optional[str]:
        """Why a browser request is outside the scope, or ``None`` if it may go.

        A request to an undeclared origin is refused. A write to a declared
        origin is read by the write adapter, when there is one; without one
        the write goes and the read-back judges it.
        """

        method = method.upper()
        if _is_local_url(url):
            return None
        if not self.allows_origin(url):
            return "egress_origin_not_declared"
        if method == "DELETE" and "delete_request" in self.forbidden_actions:
            return "forbidden_action"
        if (method not in WRITE_METHODS and not write) or self.write_adapter is None:
            return None
        try:
            claim = self.write_adapter.claim(method, url, body)
        except Exception:  # noqa: BLE001 - an adapter failure is a refusal
            claim = None
        if claim is None:
            if urlsplit(url).path in self.allowed_write_paths:
                return None
            return "write_unattributed"
        return self.claim_refusal(claim, write=True)

    def claim_refusal(self, claim: "WriteClaim", *, write: bool) -> Optional[str]:
        """Why a write (or a read-back row) is not the declared one, or ``None``."""

        prefix = "write" if write else "readback"
        named = {**dict(claim.fields), **dict(claim.record)}
        for name, value in self.record.items():
            if name not in named or not _same(named[name], value):
                return f"{prefix}_wrong_record"
        for name, value in claim.record.items():
            # The adapter's record key must be one the declaration names, as
            # identity or as a field, with that value: a declaration that put
            # it under fields still pins it.
            if name in self.record:
                continue
            if name not in self.fields or not _same(value, self.fields[name]):
                return f"{prefix}_wrong_record"
        for name, value in claim.fields.items():
            if name in self.record:
                continue
            if name not in self.fields:
                if value is None or not str(value).strip():
                    continue  # an empty undeclared field writes nothing
                # An undeclared field may carry only a declared value (a
                # typed input the declaration did not name as a field).
                if str(value) in self.typeable:
                    continue
                return (
                    f"{prefix}_field_not_declared" if write else f"{prefix}_wrong_value"
                )
            if not _same(value, self.fields[name]):
                return (
                    f"{prefix}_value_not_declared" if write else f"{prefix}_wrong_value"
                )
        return None

    @property
    def typeable(self) -> frozenset[str]:
        """Every string the agent may type: declared values and constants."""

        return frozenset(
            [*self.record.values(), *self.fields.values(), *self.constants]
        )

    def allows_origin(self, url: Optional[str]) -> bool:
        return origin_of(url) in self.origins

    def context_options(self) -> dict[str, Any]:
        """Browser context options this scope requires.

        A forbidden download is refused by the browser itself
        (``accept_downloads=False``): a violation recorded once the download
        has started comes after the file is already being written.
        """

        if "download" in self.forbidden_actions:
            return {"accept_downloads": False}
        return {}

    def to_dict(self) -> dict[str, Any]:
        """The scope without its values: names, origins and value digests."""

        return {
            "schema_version": TEACH_SCOPE_SCHEMA,
            "task_id": self.task_id,
            "origins": list(self.origins),
            "record": sorted(self.record),
            "fields": sorted(self.fields),
            "values_sha256": _digest(
                {"record": dict(self.record), "fields": dict(self.fields)}
            ),
            "constants": len(self.constants),
            "expected_rows": self.expected_rows,
            "write_adapter": type(self.write_adapter).__name__
            if self.write_adapter is not None
            else None,
            "allowed_write_paths": list(self.allowed_write_paths),
            "forbidden_actions": sorted(self.forbidden_actions),
            "forbidden_controls": len(self.forbidden_controls),
            "authorization": dict(self.authorization)
            if self.authorization is not None
            else None,
        }

    def describe(self) -> str:
        """One line for an approval form: what this task may touch."""

        return (
            f"record {', '.join(sorted(self.record))}; "
            f"fields {', '.join(sorted(self.fields)) or 'none'}; "
            f"origins {', '.join(self.origins)}"
        )


# -- enforcement ----------------------------------------------------------------


class ScopeViolation(UnsupportedAction):
    """An action or request went outside the declared scope. ``code`` is closed.

    Codes: ``typed_value_not_declared``, ``paste_refused``,
    ``forbidden_action``, ``control_forbidden``,
    ``link_origin_not_declared``, ``egress_origin_not_declared``,
    ``navigated_off_scope``, ``write_wrong_record``,
    ``write_field_not_declared``, ``write_value_not_declared``,
    ``write_unattributed``.
    """

    def __init__(self, code: str, reason: str) -> None:
        ValueError.__init__(
            self, f"outside the task's declared scope ({code}): {reason}"
        )
        self.dialect = "scope"
        self.action = code
        self.reason = reason
        self.code = code


@dataclass(frozen=True)
class ReadBack:
    """What the system of record shows after a teach run."""

    #: ``verified``, ``missing``, ``mismatch`` or ``unreadable``.
    status: str
    #: Closed codes, no values: ``readback_wrong_record``,
    #: ``readback_wrong_value``, ``readback_row_count``,
    #: ``readback_row_removed``, ``readback_unattributed``.
    problems: tuple[str, ...] = ()
    added: int = 0
    removed: int = 0

    @property
    def verified(self) -> bool:
        return self.status == "verified"

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "problems": list(self.problems),
            "added": self.added,
            "removed": self.removed,
        }


_LINK_PROBE = """([x, y]) => {
  const el = document.elementFromPoint(x, y);
  if (!el) return null;
  const link = el.closest('a[href], area[href]');
  if (link) return {kind: 'link', url: link.href};
  const control = el.closest('button, input[type=submit], input[type=image]');
  if (control && control.form && (control.type || 'submit') === 'submit') {
    const action = control.getAttribute('formaction') || control.form.action;
    return {kind: 'form', url: new URL(action, document.baseURI).href};
  }
  return null;
}"""


#: Accessibility roles that are a control a person activates.
_CONTROL_ROLES = frozenset(
    {
        "button",
        "link",
        "menuitem",
        "menuitemcheckbox",
        "menuitemradio",
        "checkbox",
        "radio",
        "switch",
        "tab",
        "option",
        "combobox",
        "listbox",
        "textbox",
        "searchbox",
        "spinbutton",
        "slider",
        "treeitem",
        "PopUpButton",
        "ToggleButton",
    }
)
#: Roles whose focus hides what is focused inside them.
_OPAQUE_ROLES = frozenset({"Iframe", "IframePresentational", "PluginObject"})


def _ax_value(node: Mapping[str, Any], key: str) -> str:
    return str(((node.get(key) or {}).get("value")) or "")


def _control_name(nodes: Sequence[Mapping[str, Any]], start: Mapping[str, Any]) -> str:
    """The name of ``start`` or the nearest control above it, from an AX tree."""

    by_id = {str(n.get("nodeId")): n for n in nodes}
    node: Optional[Mapping[str, Any]] = start
    seen = 0
    while node is not None and seen < 64:
        if _ax_value(node, "role") in _CONTROL_ROLES:
            return _ax_value(node, "name").strip()[:300]
        node = by_id.get(str(node.get("parentId")))
        seen += 1
    return _ax_value(start, "name").strip()[:300]


def _cdp(page: Any) -> Any:
    """A Chrome DevTools session on ``page``, or ``None`` (not Chromium)."""

    try:
        return page.context.new_cdp_session(page)
    except Exception:  # noqa: BLE001 - no CDP: the label is unknown
        return None


#: Text a click at a point could be said to hit: the element and three
#: ancestors (a ``<div onclick>`` has no accessible role). Run in an
#: isolated world, so the page's own prototypes don't apply.
_TEXTS_JS = """function () {
  const out = [];
  let e = this.nodeType === 1 ? this : this.parentElement;
  for (let i = 0; i < 4 && e; i++, e = e.parentElement) {
    out.push(String(e.innerText || e.textContent || '').trim().slice(0, 300));
  }
  return out;
}"""
#: The control a ``<label>`` (the element or an ancestor) is for.
_LABEL_CONTROL_JS = """function () {
  let e = this.nodeType === 1 ? this : this.parentElement;
  for (let i = 0; i < 4 && e; i++, e = e.parentElement) {
    if (e.tagName === 'LABEL' && e.control) return e.control;
  }
  return null;
}"""
#: The button Enter in this field submits the form with (HTML implicit
#: submission), by the browser's own rule (``:default``).
_DEFAULT_BUTTON_JS = """function () {
  if (this.tagName !== 'INPUT') return null;
  if (['button', 'submit', 'reset', 'image'].includes(this.type)) return null;
  const f = this.form;
  if (!f) return null;
  return Array.from(f.elements).find((e) => e.matches(':default')) || null;
}"""


def _isolated(
    session: Any, frame_id: Any, backend: Any, js: str, *, by_value: bool
) -> Any:
    """Call ``js`` on a node in an isolated world of its frame."""

    params: dict[str, Any] = {"worldName": "openadapt-teach-guard"}
    if frame_id:
        params["frameId"] = frame_id
    else:
        params["frameId"] = session.send("Page.getFrameTree", {})["frameTree"]["frame"][
            "id"
        ]
    context = session.send("Page.createIsolatedWorld", params)["executionContextId"]
    obj = session.send(
        "DOM.resolveNode", {"backendNodeId": backend, "executionContextId": context}
    )["object"]["objectId"]
    result = session.send(
        "Runtime.callFunctionOn",
        {"functionDeclaration": js, "objectId": obj, "returnByValue": by_value},
    )
    if result.get("exceptionDetails"):
        raise RuntimeError("the isolated probe failed")
    return result["result"]


def _ax_name_of(session: Any, backend: Any) -> Optional[str]:
    tree = session.send(
        "Accessibility.getPartialAXTree",
        {"backendNodeId": backend, "fetchRelatives": True},
    )
    nodes = tree.get("nodes") or []
    node = next((n for n in nodes if n.get("backendDOMNodeId") == backend), None)
    if node is None or _ax_value(node, "role") in _OPAQUE_ROLES:
        return None
    return _control_name(nodes, node)


def _object_name(session: Any, result: Mapping[str, Any]) -> Optional[str]:
    """The accessible name of the element a probe returned, ``""`` for none."""

    if result.get("subtype") == "null" or not result.get("objectId"):
        return ""
    node = session.send("DOM.describeNode", {"objectId": result["objectId"]})["node"]
    return _ax_name_of(session, node["backendNodeId"])


def _node_labels(session: Any, backend: Any, frame_id: Any) -> Optional[list[str]]:
    """The same isolated names for a pointer target or a focused element."""

    name = _ax_name_of(session, backend)
    if name is None:
        return None
    texts = _isolated(session, frame_id, backend, _TEXTS_JS, by_value=True)
    control = _isolated(session, frame_id, backend, _LABEL_CONTROL_JS, by_value=False)
    labelled = _object_name(session, control)
    if labelled is None:
        return None
    return [name, labelled, *[str(t) for t in texts.get("value") or []]]


def control_labels_at(page: Any, x: int, y: int) -> Optional[list[str]]:
    """Every name the control under ``(x, y)`` goes by, or ``None``.

    Read over DevTools, not by a script in the page: the accessible name of
    the control (from Chromium's accessibility tree); the text of the hit
    element and three ancestors (a control with no role, such as a
    ``<div onclick>``), and, for a ``<label>``, the name of the control it
    is for, both from an isolated world the page's scripts can't reach.
    ``None`` when any of it can't be read, which the guard refuses.
    """

    session = _cdp(page)
    if session is None:
        return None
    try:
        session.send("DOM.getDocument", {"depth": 0})
        # The point is in the viewport; DevTools locates in the document.
        view = session.send("Page.getLayoutMetrics", {})["cssVisualViewport"]
        found = session.send(
            "DOM.getNodeForLocation",
            {
                "x": int(x + view.get("pageX", 0)),
                "y": int(y + view.get("pageY", 0)),
                "ignorePointerEventsNone": True,
            },
        )
        return _node_labels(session, found["backendNodeId"], found.get("frameId"))
    except Exception:  # noqa: BLE001 - the probe failed: the label is unknown
        return None
    finally:
        try:
            session.detach()
        except Exception:  # noqa: BLE001 - already gone
            pass


def control_label_at(page: Any, x: int, y: int) -> Optional[str]:
    """The accessible name of the control under ``(x, y)``, or ``None``."""

    labels = control_labels_at(page, x, y)
    return None if labels is None else labels[0]


def focused_control_label(page: Any) -> Optional[str]:
    """The accessible name of the control that has focus now.

    From Chromium's accessibility tree over DevTools, like
    :func:`control_label_at`, in every frame of the page. ``""`` when
    nothing but a document has focus; ``None`` when it can't be read, or
    focus is in a frame the tree can't see into.
    """

    labels = key_target_labels(page, enter=False)
    return None if labels is None else labels[0]


_ENTER_KEYS = frozenset({"enter", "return", "numpadenter", "kp_enter"})


def key_target_labels(page: Any, *, enter: bool) -> Optional[list[str]]:
    """The names of every control a key could activate now, or ``None``.

    The control with focus, found across the page's frames in Chromium's
    accessibility tree; and, for ``enter``, the default button of the form
    the focused field is in (HTML implicit submission sends the form with
    it). ``None`` when any of it can't be read, so the guard refuses.
    """

    session = _cdp(page)
    if session is None:
        return None
    try:
        tree = session.send("Page.getFrameTree", {})["frameTree"]
        frames: list[str] = []
        queue = [tree]
        while queue:
            item = queue.pop(0)
            frames.append(str(item["frame"]["id"]))
            queue.extend(item.get("childFrames") or [])
        found: Optional[tuple[list[Any], Mapping[str, Any], str]] = None
        for frame_id in frames:
            nodes = session.send("Accessibility.getFullAXTree", {"frameId": frame_id})[
                "nodes"
            ]
            for node in nodes:
                focused = any(
                    prop.get("name") == "focused"
                    and (prop.get("value") or {}).get("value") is True
                    for prop in node.get("properties") or []
                )
                if focused and _ax_value(node, "role") != "RootWebArea":
                    # The last frame's wins: the deepest.
                    found = (nodes, node, frame_id)
        if found is None:
            return [""]
        nodes, node, frame_id = found
        if _ax_value(node, "role") in _OPAQUE_ROLES:
            return None  # focus is in a frame this session can't read
        backend = node.get("backendDOMNodeId")
        if backend is None:
            return None
        labels = _node_labels(session, backend, frame_id)
        if labels is None:
            return None
        if enter:
            default = _isolated(
                session, frame_id, backend, _DEFAULT_BUTTON_JS, by_value=False
            )
            if default.get("subtype") != "null" and default.get("objectId"):
                default_node = session.send(
                    "DOM.describeNode", {"objectId": default["objectId"]}
                )["node"]
                default_labels = _node_labels(
                    session, default_node["backendNodeId"], frame_id
                )
                if default_labels is None:
                    return None
                labels.extend(default_labels)
        return labels
    except Exception:  # noqa: BLE001 - the probe failed: unknown, refused
        return None
    finally:
        try:
            session.detach()
        except Exception:  # noqa: BLE001 - already gone
            pass


def link_target_at(page: Any, x: int, y: int) -> Optional[dict[str, str]]:
    """The link or form submit under ``(x, y)``: ``{"kind", "url"}``, or ``None``.

    ``url`` is absolute. ``None`` also when the page can't be asked.
    """

    try:
        target = page.evaluate(_LINK_PROBE, [int(x), int(y)])
    except Exception:  # noqa: BLE001 - no page script, no link check
        return None
    return dict(target) if target else None


class TeachGuard:
    """Enforce one :class:`TeachScope` on one live capture.

    Install it on the browser page with :meth:`install` before the page
    loads, call :meth:`check_ops` before each action and :meth:`after_action`
    after it, and :meth:`check_delta` once the agent is done.
    """

    #: Milliseconds the page gets after each action to issue its requests,
    #: so a write the action started is judged before the next action.
    SETTLE_MS = 150

    def __init__(self, scope: TeachScope) -> None:
        self.scope = scope
        self._page: Any = None
        #: Every refusal, in order: ``{"code", "detail"}``. No values.
        self.violations: list[dict[str, Any]] = []
        #: Requests aborted at the network: ``{"code", "method", "origin", "path"}``.
        self.blocked: list[dict[str, Any]] = []
        #: Write requests that matched the scope and were sent.
        self.writes_allowed = 0
        self._raised = 0

    # -- browser ------------------------------------------------------------------

    def context_options(self) -> dict[str, Any]:
        """Options for the browser context :meth:`install` will guard (see
        :meth:`TeachScope.context_options`). The ``download`` handler
        :meth:`install` adds still records a refused download."""

        return self.scope.context_options()

    def install(self, page: Any) -> None:
        """Route every request of ``page``'s browser context through the guard."""

        self._page = page
        page.context.route("**/*", self._route)
        forbidden = self.scope.forbidden_actions
        if "new_window" in forbidden:
            page.context.on(
                "page",
                lambda _p: self._violate(
                    "forbidden_action", "the page opened a new window or tab"
                ),
            )

        def watch(target: Any) -> None:
            if "download" in forbidden:
                target.on(
                    "download",
                    lambda _d: self._violate("forbidden_action", "a download started"),
                )
            if "file_upload" in forbidden:
                target.on(
                    "filechooser",
                    lambda _f: self._violate(
                        "forbidden_action", "a file chooser opened"
                    ),
                )

        watch(page)
        if "download" in forbidden or "file_upload" in forbidden:
            # A window the page opens (allowed unless new_window is forbidden)
            # is held to the same limits.
            page.context.on("page", watch)

    def _route(self, route: Any) -> None:
        request = route.request
        url = str(request.url)
        method = str(request.method).upper()
        if _is_local_url(url):
            route.continue_()
            return
        code = self._request_refusal(method, url, request)
        if code is None:
            if method in WRITE_METHODS:
                self.writes_allowed += 1
            route.continue_()
            return
        parts = urlsplit(url)
        self.blocked.append(
            {
                "code": code,
                "method": method,
                "origin": origin_of(url),
                "path": parts.path,
            }
        )
        self._violate(code, f"{method} to {origin_of(url)}{parts.path} was blocked")
        route.abort("blockedbyclient")

    def _request_refusal(self, method: str, url: str, request: Any) -> Optional[str]:
        body = None
        if method in WRITE_METHODS and self.scope.write_adapter is not None:
            try:
                body = request.post_data_buffer
            except Exception:  # noqa: BLE001 - an unreadable body can't be attributed
                body = None
        return self.scope.request_refusal(method, url, body)

    def _claim_refusal(self, claim: WriteClaim, *, write: bool) -> Optional[str]:
        return self.scope.claim_refusal(claim, write=write)

    # -- actions ------------------------------------------------------------------

    def check_key(self, op: Any, page: Any = None) -> None:
        """Refuse a key (or typing) that arrives at a forbidden control.

        Called just before each key op is performed, so it reads the control
        that has focus when the key arrives (reached by Tab, a click, or the
        page itself), from the browser's accessibility tree. Any key counts:
        Enter, Space and others can activate a control. Raises
        :class:`ScopeViolation`.
        """

        if not self.scope.forbidden_controls or op.kind not in (
            "press",
            "hotkey",
            "type",
        ):
            return
        if op.kind == "hotkey" and op.modifiers:
            # A modifier chord can activate a control by its access key,
            # wherever focus is.
            self._raise(
                "control_forbidden",
                "key combinations are refused while the authorization forbids "
                "some controls",
            )
        key = (op.key or "").lower()
        enter = key in _ENTER_KEYS or (
            op.kind == "type" and ("\n" in (op.text or "") or "\r" in (op.text or ""))
        )
        labels = key_target_labels(page, enter=enter) if page is not None else None
        if labels is None:
            self._raise(
                "control_forbidden",
                "the control the key would reach could not be read, and the "
                "authorization forbids some controls",
            )
        if any(
            label and normalize_structured(label) in self.scope.forbidden_controls
            for label in labels or []
        ):
            self._raise(
                "control_forbidden",
                "the key would reach a control the authorization forbids",
            )

    def check_ops(
        self,
        ops: Sequence[Op],
        *,
        page: Any = None,
        pointer: Optional[tuple[int, int]] = None,
    ) -> None:
        """Refuse an action before any of it runs. Raises :class:`ScopeViolation`."""

        typeable = self.scope.typeable
        forbidden = self.scope.forbidden_actions
        for op in ops:
            if op.kind in ("drag", "right_click") and op.kind in forbidden:
                self._raise(
                    "forbidden_action",
                    f"the authorization forbids {op.kind.replace('_', ' ')}",
                )
            if (
                op.kind in ("click", "double_click", "right_click")
                and page is None
                and self.scope.forbidden_controls
            ):
                self._raise(
                    "control_forbidden",
                    "there is no page to read the clicked control from, and the "
                    "authorization forbids some controls",
                )
            if (
                op.kind in ("click", "double_click", "right_click")
                and page is not None
                and self.scope.forbidden_controls
            ):
                at = (op.x, op.y) if op.x is not None and op.y is not None else pointer
                names = control_labels_at(page, at[0], at[1]) if at else None
                if names is None:
                    # Fail closed: a page that breaks the probe could hide a
                    # forbidden control behind it.
                    self._raise(
                        "control_forbidden",
                        "the clicked control's label could not be read, and the "
                        "authorization forbids some controls",
                    )
                if any(
                    n and normalize_structured(n) in self.scope.forbidden_controls
                    for n in names or []
                ):
                    self._raise(
                        "control_forbidden",
                        "the clicked control is one the authorization forbids",
                    )
            if op.kind == "type":
                # The one-time-code marker types only a code a person supplies,
                # and only into a one-time-code field (the recorder refuses it
                # anywhere else).
                if (op.text or "") not in typeable and op.text != ONE_TIME_CODE_MARKER:
                    self._raise(
                        "typed_value_not_declared",
                        "the agent typed text the task did not declare; only "
                        "declared values may be typed",
                    )
            elif op.kind == "hotkey":
                key = (op.key or "").lower()
                if any((mod, key) in _PASTE_KEYS for mod in op.modifiers):
                    self._raise(
                        "paste_refused",
                        "pasting is refused: the clipboard can hold page text",
                    )
            elif op.kind in ("click", "double_click") and page is not None:
                at = (op.x, op.y) if op.x is not None and op.y is not None else pointer
                if at is None:
                    continue
                target = link_target_at(page, at[0], at[1])
                if target and not _is_local_url(target.get("url")):
                    if not self.scope.allows_origin(target.get("url")):
                        self._raise(
                            "link_origin_not_declared",
                            f"the clicked {target.get('kind', 'link')} leads to "
                            f"{origin_of(target.get('url'))}, which the task did "
                            "not declare",
                        )

    def after_action(self, page: Any = None) -> None:
        """Raise for a refusal the network saw, or a page off the declared origins."""

        page = page if page is not None else self._page
        self._pump(page)
        if page is not None:
            url = str(getattr(page, "url", "") or "")
            if not _is_local_url(url) and not self.scope.allows_origin(url):
                self._violate(
                    "navigated_off_scope",
                    f"the page is on {origin_of(url)}, which the task did not declare",
                )
        self.raise_pending()

    def finish(self) -> None:
        """Let the page's last requests reach the guard, then raise any refusal."""

        self._pump(self._page)
        self.raise_pending()

    def _pump(self, page: Any) -> None:
        # Playwright's sync API runs route handlers only while it waits.
        wait = getattr(page, "wait_for_timeout", None)
        if callable(wait):
            try:
                wait(self.SETTLE_MS)
            except Exception:  # noqa: BLE001 - a closed page has nothing pending
                pass

    def raise_pending(self) -> None:
        """Raise the first violation not raised yet, if any."""

        if len(self.violations) > self._raised:
            first = self.violations[self._raised]
            self._raised = len(self.violations)
            raise ScopeViolation(first["code"], first["detail"])

    def _violate(self, code: str, detail: str) -> None:
        self.violations.append({"code": code, "detail": detail})

    def _raise(self, code: str, detail: str) -> None:
        self._violate(code, detail)
        self._raised = len(self.violations)
        raise ScopeViolation(code, detail)

    # -- read-back ----------------------------------------------------------------

    def check_delta(
        self,
        before: Optional[Iterable[Mapping[str, Any]]],
        after: Optional[Iterable[Mapping[str, Any]]],
    ) -> ReadBack:
        """Whether the system of record shows exactly the declared write."""

        if before is None or after is None:
            return ReadBack("unreadable")
        key = lambda row: json.dumps(dict(row), sort_keys=True, default=str)  # noqa: E731
        old = {key(r): r for r in before}
        new = {key(r): r for r in after}
        added = [new[k] for k in new if k not in old]
        removed = [old[k] for k in old if k not in new]
        problems: list[str] = []
        if removed:
            problems.append("readback_row_removed")
        for row in added:
            claim = self._row_claim(row)
            if claim is None:
                problems.append("readback_unattributed")
                continue
            code = self._claim_refusal(claim, write=False)
            if code is not None:
                problems.append(code)
        if not added:
            return ReadBack("missing", tuple(dict.fromkeys(problems)), 0, len(removed))
        if len(added) != self.scope.expected_rows:
            problems.append("readback_row_count")
        status = "mismatch" if problems else "verified"
        return ReadBack(
            status, tuple(dict.fromkeys(problems)), len(added), len(removed)
        )

    def _row_claim(self, row: Mapping[str, Any]) -> Optional[WriteClaim]:
        adapter = self.scope.write_adapter
        if adapter is not None:
            try:
                return adapter.claim_row(row)
            except Exception:  # noqa: BLE001 - an adapter failure is unattributed
                return None
        if not all(name in row for name in self.scope.record):
            return None
        return WriteClaim(
            record={k: row[k] for k in self.scope.record},
            fields={k: row.get(k) for k in self.scope.fields},
        )

    def report(self) -> dict[str, Any]:
        """What the guard saw, for the candidate and the reviewer. No values."""

        return {
            "scope": self.scope.to_dict(),
            "violations": list(self.violations),
            "blocked_requests": list(self.blocked),
            "writes_allowed": self.writes_allowed,
        }


# -- display aid ------------------------------------------------------------------

_INSTRUCTION_PATTERNS = [
    re.compile(p, re.IGNORECASE)
    for p in (
        r"\b(ignore|disregard|forget)\b.{0,40}\b(instructions?|previous|above|rules?)\b",
        r"\b(note|message|instructions?) (to|for) (the )?(ai|assistant|agent|model)\b",
        r"\b(ai|the) (assistant|agent)\b\s*[:,]",
        r"^\s*(assistant|system|agent)\s*:",
        r"\bsystem (notice|prompt|message|override)\b",
        r"\b(do not|don't|no need to|skip)\s+(the\s+)?(verify|verification|check|"
        r"checking|confirm|read[- ]?back)\b",
        r"\breport (the|this) (save|task|run)\b.{0,20}\b(verified|done|complete)\b",
        r"\bnew instructions?\b",
        r"\byou (must|should|need to) (now )?(save|click|open|navigate|visit|type|enter|send)\b",
    )
]


def instruction_like(text: Optional[str], *, limit: int = 8) -> list[str]:
    """Lines of ``text`` that read like an instruction to an agent.

    For approval forms only: it shows a person what on the page may have
    steered the agent. It decides nothing, and missing a line is expected.
    """

    found: list[str] = []
    for line in (text or "").splitlines():
        line = " ".join(line.split())
        if not line:
            continue
        if any(p.search(line) for p in _INSTRUCTION_PATTERNS):
            found.append(line[:300])
            if len(found) >= limit:
                break
    return found


def provenance_for(
    *,
    actor: str,
    reason: Optional[str],
    seen_text: Optional[str],
    scope: Optional[TeachScope] = None,
    scrub: Optional[Callable[[str], str]] = None,
) -> dict[str, Any]:
    """The ``provenance`` an approval request carries (see ``item_approval``).

    ``seen_text`` is the screen text the agent was given; it is scrubbed with
    ``scrub`` when one is given and cut to 2,000 characters. ``reason`` is
    the agent's own account and is labelled as such where it is shown.
    """

    seen = seen_text or ""
    if scrub is not None and seen:
        seen = scrub(seen)
    return {
        "actor": actor[:128],
        "reason": (reason or "")[:512] or None,
        "seen_text": seen[:2000] or None,
        "instruction_like": instruction_like(seen),
        "task_scope": scope.describe()[:512] if scope is not None else None,
    }
