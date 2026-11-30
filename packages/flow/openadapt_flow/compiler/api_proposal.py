"""Propose an API step for a recorded web save (``record --capture-network``).

When a web recording carries ``network.jsonl``, ``compile`` looks for the one
form request that did the save and tries to explain every field it sent:

- ``param``: the value a recorded parameter typed into the form;
- ``select_label``: a select whose option the person chose by its label (the
  value is looked up in the live form each run);
- ``session``: a CSRF or session value the server issued (withheld at
  capture as ``<session:NAME>``; read from the live form each run);
- ``form_default``: the form's own default value.

If any field can't be explained, nothing is proposed and the program stays on
the GUI. Read-only requests that a folded step made, and whose response
carries text the GUI program checks on screen before saving (for example a
duplicate search that must say "No matches were found."), become pre-checks
the API step runs before it sends the save. So the right-record check before
the save and the record check after it both stay.

The proposal is an ``ApiBinding(kind="web_form", on_unavailable="gui")`` on
the save step with no admission. It does nothing until a person admits it
(:func:`admit_api_step`, ``openadapt-flow api admit``), the same rule as a
demonstrated record check. The binding copies the save step's record check
(``effects``); admitting refuses a save that has none.

What is not proposed (the reasons are returned):

- no captured form POST carries the recorded values (a JSON or script-built
  request, a save done over a websocket, a desktop app);
- the form page was not captured (start the recording before opening the
  form);
- the capture kept only declared fields of the save's request (the default,
  ``--capture-network-bodies minimized``): the API step would send again
  fields it can't see, so it needs ``--capture-network-bodies raw``;
- the save sends a secret field, or a field the compiler can't explain;
- the save is not the program's last step (steps after it would expect the
  page the save left);
- a folded step checks record identity on a region the person marked
  (``record --identifier``), or has a guard or wait rule;
- a folded step made a read whose response must show text the GUI checks,
  and that text is in no response.

Page script on the form (field handlers, an ``onsubmit`` validator, a submit
listener, validate.js rules such as ``pastDate``) is not a reason to refuse:
it is listed in ``client_scripts`` and the runtime runs it on the run's
values before each save, with writes blocked; when it can't, the GUI steps
run.

Model-free and deterministic.
"""

from __future__ import annotations

import getpass
import json
import re
import urllib.parse as up
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, Optional

from openadapt_flow import network_capture as nc
from openadapt_flow import sealed_set as _sealed
from openadapt_flow.bundle_validation import derive_authored_workflow
from openadapt_flow.capture_bodies import request_hidden, response_hidden
from openadapt_flow.ir import (
    ActionKind,
    ApiAdmission,
    ApiBinding,
    ApiIdentityBinding,
    Step,
    WebFormField,
    WebFormPrecheck,
    WebFormSpec,
    WebFormWrite,
    Workflow,
)
from openadapt_flow.runtime.actuators.web_form import (
    client_rules,
    folded_checks_digest,
    form_parts,
    forms_of,
    page_scripts,
    submitter_button,
    web_form_effects,
)

#: Why a save from a capture that kept only declared fields gets no API step.
MINIMIZED_SAVE = (
    "the capture kept only the declared fields of the save's request ({what}); "
    "an API step sends again every field the save sent, and a form save also "
    "needs the form page, so record with --capture-network-bodies raw"
)


class ApiProposalError(ValueError):
    """The API step can't be admitted (or the proposal input is malformed)."""


def _guard_carried_by_precheck(step: Step, folded: list[Step]) -> bool:
    """Whether ``step``'s only rule is an exact text guard an earlier step checks.

    The compiler puts a dialog's empty search result ("No matches were found.")
    on the opener as a postcondition and again as a guard on the Confirm click
    (``compiler.empty_result_guard``). The opener's check becomes the API
    step's pre-check read, which runs right before the save, so the guard adds
    nothing the API step lacks. Any other guard or wait rule still refuses.
    """

    guard = step.guard
    if step.wait_until is not None or guard is None or guard.on_unmet != "halt":
        return False
    predicate = guard.predicate
    if (
        getattr(predicate.kind, "value", predicate.kind) != "text_present"
        or not predicate.exact
        or not predicate.text
    ):
        return False
    from openadapt_flow.vision.ocr import text_key

    key = text_key(predicate.text)
    earlier = folded[: folded.index(step)]
    return any(
        getattr(p.kind, "value", p.kind) == "text_present"
        and p.text
        and text_key(p.text) == key
        for s in earlier
        for p in s.expect
    )


def _event_index(step: Step) -> Optional[int]:
    prefix, _, number = step.id.rpartition("_")
    return int(number) if prefix == "step" and number.isdigit() else None


def _events(recording: Path) -> list[dict[str, Any]]:
    path = recording / "events.jsonl"
    return [
        json.loads(line)
        for line in _sealed.read_text(path).splitlines()
        if line.strip()
    ]


def _path(url: str) -> str:
    return up.urlsplit(url).path


def _templated(value: str, by_value: dict[str, list[str]]) -> Optional[str]:
    names = by_value.get(value) or []
    return "{" + names[0] + "}" if len(names) == 1 else None


def _origin(url: str) -> str:
    parts = up.urlsplit(url)
    return f"{parts.scheme.lower()}://{parts.netloc.lower()}"


def _url_template(url: str, by_value: dict[str, list[str]]) -> tuple[str, list[str]]:
    """``url``'s path and query, with input values as ``{param}``.

    A path segment or query value that equals exactly one input's
    demonstration value becomes that parameter (a record identifier such as
    ``record_id=17``); the rest is kept as recorded. A value equal to two
    inputs is ambiguous and reported.
    """

    parts = up.urlsplit(url)
    problems: list[str] = []

    def bind(value: str, where: str) -> str:
        names = by_value.get(value) or []
        if len(names) > 1:
            problems.append(
                f"{where} {value!r} equals {', '.join('{' + n + '}' for n in names)}; "
                "the binding is ambiguous"
            )
            return value
        return "{" + names[0] + "}" if names else value

    segments = [
        bind(up.unquote(seg), "the URL path segment") if seg else seg
        for seg in parts.path.split("/")
    ]
    path = "/".join(
        seg if seg.startswith("{") else up.quote(seg, safe=":@!$&'()*+,;=-._~")
        for seg in segments
    )
    query = [
        (k, bind(v, f"the URL query value {k}=") if v else v)
        for k, v in up.parse_qsl(parts.query, keep_blank_values=True)
    ]
    if query:
        # Placeholders stay readable; fill_url encodes the run's values.
        path += "?" + "&".join(
            up.quote(k) + "=" + (v if v.startswith("{") else up.quote(v))
            for k, v in query
        )
    return path, problems


_ID_SELECTOR = re.compile(r"^#([A-Za-z_][\w:.-]*)$")
_NAME_SELECTOR = re.compile(r"""^(?:[a-z]+)?\[name=["']?([^"'\]]+)["']?\]$""")


def _control_for(target: Any, controls: dict[str, Any]) -> Optional[str]:
    """The form control a recorded click target is, by id, name or label."""

    if not isinstance(target, dict):
        return None
    selector = str(target.get("selector") or "")
    by_id = _ID_SELECTOR.match(selector)
    if by_id:
        hits = [n for n, c in controls.items() if c.get("id") == by_id.group(1)]
        hits = hits or ([by_id.group(1)] if by_id.group(1) in controls else [])
        return hits[0] if len(hits) == 1 else None
    by_name = _NAME_SELECTOR.match(selector)
    if by_name:
        return by_name.group(1) if by_name.group(1) in controls else None
    name = target.get("name")
    return name if isinstance(name, str) and name in controls else None


def _typed_fields(
    steps: list[Step], events: list[dict[str, Any]], controls: dict[str, Any]
) -> tuple[dict[str, Optional[str]], list[str]]:
    """Which form field each folded step typed into, and with which parameter.

    Provenance, not values: a TYPE step types into the field the click before
    it targeted (the compiled anchor, else the recorded event's structural
    target). Returns ``{field: param}`` (``None`` for literal text) and the
    problems that make the binding ambiguous.
    """

    typed: dict[str, Optional[str]] = {}
    problems: list[str] = []
    current: Optional[str] = None
    for step in steps:
        if step.action in (ActionKind.CLICK, ActionKind.DOUBLE_CLICK):
            target = None
            if step.anchor is not None and step.anchor.structural is not None:
                target = step.anchor.structural.model_dump()
            else:
                i = _event_index(step)
                if i is not None and i < len(events):
                    target = events[i].get("structural")
            current = _control_for(target, controls)
            continue
        if step.action is not ActionKind.TYPE:
            continue
        param = step.param or _placeholder(step.text)
        if current is None:
            if param is not None:
                problems.append(
                    f"{step.id} types {{{param}}} but the field it types into "
                    "isn't a control of the form"
                )
            continue
        if current in typed and typed[current] != param:
            problems.append(
                f"{current!r} is typed twice with different values "
                f"({step.id}); the binding is ambiguous"
            )
            continue
        typed[current] = param
    return typed, problems


def _placeholder(text: Optional[str]) -> Optional[str]:
    match = re.fullmatch(r"\{([A-Za-z_][A-Za-z0-9_]*)\}", text or "")
    return match.group(1) if match else None


def _success_pattern(line: dict[str, Any]) -> Optional[str]:
    """Where the accepted save sent the browser, with record numbers generalized."""

    target = line.get("location")
    if not target:
        m = re.search(
            r"""(?:window\.)?location(?:\.href)?\s*=\s*['"]([^'"]+)['"]""",
            line.get("response_text") or "",
        )
        target = m.group(1) if m else None
    if not target:
        return None
    path = up.urlsplit(target).path
    leaf = path.rsplit("/", 1)[-1]
    if leaf.isdigit() or not leaf:
        # A record's own address (``/ticket/17``, ``/ipam/ip-addresses/3/``):
        # the record number alone matches almost anything, so the path is
        # kept, with each number generalized.
        pieces = [
            "/".join(
                r"\d+" if seg.isdigit() else re.escape(seg) for seg in path.split("/")
            )
        ]
    else:
        pieces = [re.escape(leaf)]
    for name, value in up.parse_qsl(up.urlsplit(target).query, keep_blank_values=True):
        if value.isdigit():
            pattern = r"\d+"
        elif _is_token(value):
            # A value the server makes per record (a hash, a nonce): the
            # name must be there, the value can't be known in advance.
            pattern = r"[^&#\s]+"
        else:
            pattern = re.escape(value)
        pieces.append(re.escape(name) + "=" + pattern)
    return r".*?".join(pieces)


def _is_token(value: str) -> bool:
    """A long run of letters and digits mixing both, such as a hash."""

    return (
        len(value) >= 16
        and re.fullmatch(r"[A-Za-z0-9_-]+", value) is not None
        and re.search(r"\d", value) is not None
        and re.search(r"[A-Za-z]", value) is not None
    )


def _button_selector(button: dict[str, Any]) -> str:
    """A selector for one submit button of the form being evaluated."""

    if button.get("id"):
        return "#" + button["id"]
    sel = f"form[data-openadapt-eval] [name={json.dumps(button['name'])}]"
    if button.get("value") is not None and button.get("value") != "":
        sel += f"[value={json.dumps(button['value'])}]"
    return sel


def _script_form(
    lines: list[dict[str, Any]], post: dict[str, Any]
) -> tuple[Optional[dict[str, Any]], Optional[dict[str, Any]], Optional[str]]:
    """The form whose fields a page script sent to another endpoint.

    The last captured page, before the save, whose form names every field the
    save sent (as a control, an empty file input or a submit button). Two
    such forms on that page are ambiguous.
    """

    names = {n for n, _ in post["form"]}
    best: tuple[Optional[dict[str, Any]], Optional[dict[str, Any]], Optional[str]] = (
        None,
        None,
        None,
    )
    for ln in lines:
        if float(ln["t"]) >= float(post["t"]):
            break
        if not (
            ln["method"] == "GET"
            and ln.get("status") == 200
            and ln.get("resource_type") == "document"
            and "<form" in (ln.get("response_text") or "")
        ):
            continue
        hits = [
            f
            for f in forms_of(ln["response_text"])
            if names
            <= set(f["controls"])
            | {x["name"] for x in f["files"]}
            | {b["name"] for b in f["buttons"] if b.get("name")}
        ]
        if len(hits) > 1:
            best = (None, None, "two forms on the page name every field the save sent")
        elif hits:
            best = (ln, hits[0], None)
    return best


def _in_page(selector: str, html: str) -> bool:
    """Whether a recorded ``#id`` or ``[name="..."]`` selector names a control
    of ``html`` that can start a submit (a ``<button>``, or an ``<input>`` of
    type submit, button or image)."""

    m = re.fullmatch(r"#([A-Za-z][\w:.-]*)", selector)
    attr, value = ("id", m.group(1)) if m else (None, None)
    if attr is None:
        m = re.fullmatch(r"""\[name=["']?([^"'\]]+)["']?\]""", selector)
        attr, value = ("name", m.group(1)) if m else (None, None)
    if attr is None or value is None:
        return False
    tag = re.search(
        r"""<(button|input)\b[^>]*\b%s\s*=\s*["']%s["'][^>]*>"""
        % (attr, re.escape(value)),
        html,
        re.I,
    )
    if tag is None:
        return False
    if tag.group(1).lower() == "button":
        return True
    kind = re.search(r"""\btype\s*=\s*["']?(\w+)""", tag.group(0), re.I)
    return kind is not None and kind.group(1).lower() in ("submit", "button", "image")


def _selector(step: Step, events: list[dict[str, Any]]) -> Optional[str]:
    """The CSS selector a recorded click targeted, when it has one."""

    if step.anchor is not None and step.anchor.structural is not None:
        return step.anchor.structural.selector
    i = _event_index(step)
    if i is not None and i < len(events):
        return (events[i].get("structural") or {}).get("selector")
    return None


def _submitter(
    folded: list[Step],
    events: list[dict[str, Any]],
    lines: list[dict[str, Any]],
    form_html: str,
    post: dict[str, Any],
) -> tuple[Optional[str], list[str]]:
    """The last folded click on a control of the form page, and what it requested.

    A recorded event is stamped once the screen has settled, so the requests
    a click made fall between the previous event and the next one. Requests
    from the save on belong to the save, so only the save step itself (when
    it is the control) counts the save request.
    """

    for step in reversed(folded):
        if step.action not in (ActionKind.CLICK, ActionKind.DOUBLE_CLICK):
            continue
        i = _event_index(step)
        selector = _selector(step, events)
        if not selector or not _in_page(selector, form_html) or i is None:
            continue
        lo = float(events[i - 1]["t"]) if 0 < i <= len(events) else float("-inf")
        hi = float(events[i + 1]["t"]) if i + 1 < len(events) else float("inf")
        made = {
            f"{ln['method']} {_path(ln['url'])}"
            for ln in lines
            if lo < float(ln["t"]) < min(hi, float(post["t"]))
        }
        if step is folded[-1]:
            made.add(f"POST {_path(post['url'])}")
        return selector, sorted(made)
    return None, []


def _span_writes(
    lines: list[dict[str, Any]],
    post: dict[str, Any],
    form_line: dict[str, Any],
    folded: list[Step],
    events: list[dict[str, Any]],
    controls: dict[str, Any],
    typed: dict[str, Optional[str]],
    params: dict[str, str],
) -> tuple[list[WebFormWrite], list[str]]:
    """Every other write sent while the replaced steps ran, each with its role.

    ``ambient`` when the page sent it on its own: a script request (fetch or
    XHR) from another document than the form, one loaded before the form
    opened, to an endpoint the form page's source doesn't name. ``step``
    otherwise: sent in its recorded place before the save, rebuilt from a
    form-encoded body whose every field is a typed parameter (by provenance,
    as for the save), a session value or an unchanged form default, and read
    back by the record check of the step it was sent during. Returns the
    problems that refuse the proposal.
    """

    form_t, post_t = float(form_line["t"]), float(post["t"])
    form_doc = _path(form_line["url"])
    form_html = form_line.get("response_text") or ""
    loaded_before = {
        ln["url"]
        for ln in lines
        if ln["method"] == "GET"
        and ln.get("resource_type") == "document"
        and float(ln["t"]) < form_t
    }
    stamps = [
        (float(events[i]["t"]), s.id)
        for s in folded
        if (i := _event_index(s)) is not None and i < len(events)
    ]
    out: list[WebFormWrite] = []
    problems: list[str] = []
    for ln in lines:
        if (
            ln["method"] in ("GET", "HEAD", "OPTIONS")
            or ln is post
            or not form_t < float(ln["t"]) < post_t
        ):
            continue
        method, path = ln["method"], _path(ln["url"])
        sender = ln.get("frame_url") or ""
        leaf = path.rsplit("/", 1)[-1]
        if (
            ln.get("resource_type") in ("fetch", "xhr")
            and sender
            and _path(sender) != form_doc
            and sender in loaded_before
            and leaf
            and leaf not in form_html
        ):
            out.append(
                WebFormWrite(
                    role="ambient",
                    method=method,
                    path=path,
                    sent_by=_path(sender),
                    evidence=(
                        f"sent by a script of {_path(sender)}, a page loaded before "
                        "the form opened; the form page doesn't name it"
                    ),
                )
            )
            continue
        during = [sid for t, sid in stamps if t <= float(ln["t"])]
        from_step = during[-1] if during else None
        what = f"{method} {path}"
        if from_step is None:
            problems.append(
                f"{what} was sent before any replaced step; its cause is unknown"
            )
            continue
        if _origin(ln["url"]) != _origin(post["url"]):
            problems.append(f"the steps also sent {what} to another origin")
            continue
        if up.urlsplit(ln["url"]).query:
            problems.append(f"{from_step} also sent {what} with values in its URL")
            continue
        if (
            ln.get("form") is None
            or (ln.get("request_type") or "application/x-www-form-urlencoded")
            != "application/x-www-form-urlencoded"
        ):
            problems.append(
                f"{from_step} also sent {what} with a body the API step can't rebuild "
                f"({ln.get('body_omitted') or ln.get('request_type') or 'not form-encoded'})"
            )
            continue
        status = ln.get("status")
        if not isinstance(status, int) or not 200 <= status < 400:
            problems.append(
                f"{from_step} also sent {what}, and it wasn't accepted ({status})"
            )
            continue
        fields: list[WebFormField] = []
        for name, value in ln["form"]:
            ctl = controls.get(name)
            param = typed.get(name)
            if param is not None and params.get(param) == value:
                fields.append(WebFormField(name=name, source="param", param=param))
            elif (
                value.startswith("<session:")
                and ctl is not None
                and ctl.get("default") == value
            ):
                fields.append(WebFormField(name=name, source="session"))
            elif ctl is not None and (ctl.get("default") or "") == value:
                fields.append(
                    WebFormField(name=name, source="form_default", value=value)
                )
            else:
                problems.append(
                    f"{from_step} also sent {what}; its field {name!r} is not a typed "
                    "value, a form default or a session value"
                )
                break
        else:
            out.append(
                WebFormWrite(
                    role="step",
                    method=method,
                    path=path,
                    sent_by=_path(sender),
                    from_step=from_step,
                    fields=fields,
                    expected_status=[status],
                    evidence=f"sent while {from_step} ran",
                )
            )
    return out, problems


def propose_api_step(
    workflow: Workflow, recording_dir: Path | str, *, replace: bool = False
) -> tuple[Workflow, Optional[Step], list[str]]:
    """Attach a proposed ``web_form`` binding to the save step, or say why not.

    Returns the workflow (unchanged when nothing is proposed), the save step
    that got the proposal, and the reasons when there is none. ``replace``
    proposes again over an earlier ``web_form`` proposal (its admission is
    dropped), for example after a check was added to a folded step.
    """

    recording = Path(recording_dir)
    lines = nc.load(recording)
    if not lines:
        return workflow, None, ["the recording has no network capture"]
    raw_capture = nc.bodies_mode(recording) == "raw"
    if workflow.program is not None:
        return (
            workflow,
            None,
            ["the program has branches; API steps cover linear programs only"],
        )
    meta = json.loads(_sealed.read_text(recording / "meta.json"))
    params = {k: str(v) for k, v in (meta.get("params") or {}).items()}
    if not params:
        return workflow, None, ["the recording has no parameters to map into a request"]
    events = _events(recording)
    by_value: dict[str, list[str]] = {}
    for name, value in params.items():
        if value:
            by_value.setdefault(value, []).append(name)

    steps = list(workflow.steps)
    save = steps[-1]
    save_i = _event_index(save)
    if (
        save_i is None
        or save_i >= len(events)
        or save.action
        not in (ActionKind.CLICK, ActionKind.DOUBLE_CLICK, ActionKind.KEY)
    ):
        return (
            workflow,
            None,
            ["the last step is not a recorded click or key that could be the save"],
        )
    if save.api_binding is not None and not (
        replace and save.api_binding.kind == "web_form"
    ):
        return workflow, None, ["the save step already has an API binding"]
    # The save is the last step, so its request may finish after the
    # recorder stamped the event: take anything after the previous event.
    t_end = float("inf")
    t_prev = float(events[save_i - 1]["t"]) if save_i > 0 else float("-inf")

    def carried(line: dict[str, Any]) -> int:
        return sum(1 for _, v in line.get("form") or [] if v in by_value)

    # An API step sends again every field the save sent, and a form save
    # also needs the form page: a capture that kept only declared fields
    # holds neither, so it proposes nothing rather than guess.
    hidden = [
        ln
        for ln in lines
        if ln["method"] in ("POST", "PUT", "PATCH")
        and t_prev < float(ln["t"]) <= t_end
        and not ln.get("failed")
        and request_hidden(ln, raw_capture=raw_capture)
    ]
    if hidden:
        what = f"{hidden[0]['method']} {_path(hidden[0]['url'])}"
        return workflow, None, [MINIMIZED_SAVE.format(what=what)]

    posts = [
        ln
        for ln in lines
        if ln["method"] == "POST"
        and ln.get("form") is not None
        and t_prev < float(ln["t"]) <= t_end
        and not ln.get("failed")
    ]
    if not posts:
        json_saves = [
            ln
            for ln in lines
            if ln["method"] in ("POST", "PUT", "PATCH")
            and _is_json(ln)
            and t_prev < float(ln["t"]) <= t_end
            and not ln.get("failed")
        ]
        if json_saves:
            return _propose_json(
                workflow,
                steps,
                save,
                events,
                lines,
                params,
                by_value,
                json_saves,
                raw_capture=raw_capture,
            )
        return workflow, None, ["no form request was sent by the save step"]
    # The save is the last request that carries the most recorded values: a
    # page script may post the same fields earlier (a live preview).
    post = max(posts, key=lambda ln: (carried(ln), float(ln["t"])))
    if carried(post) < max(1, len(by_value) // 2):
        return workflow, None, ["the save's request does not carry the recorded values"]
    action, url_problems = _url_template(post["url"], by_value)
    if url_problems:
        return workflow, None, url_problems
    if any(v == nc.SECRET for _, v in post["form"]):
        return workflow, None, ["the save sends a secret field; it stays on the GUI"]
    request_type = post.get("request_type") or "application/x-www-form-urlencoded"
    encoding: Literal["urlencoded", "multipart"]
    if request_type == "multipart/form-data":
        encoding = "multipart"
    elif request_type == "application/x-www-form-urlencoded":
        encoding = "urlencoded"
    else:
        return workflow, None, [f"the save is sent as {request_type}"]
    empty_files = set(post.get("multipart_files") or [])

    # The page that served the form: the last captured document with that form.
    form_line, form = None, None
    for ln in lines:
        if float(ln["t"]) >= float(post["t"]):
            break
        if (
            ln["method"] == "GET"
            and ln.get("status") == 200
            and "<form" in (ln.get("response_text") or "")
        ):
            found = form_parts(
                ln["response_text"], _path(post["url"]), _path(ln["url"])
            )
            if found is not None:
                form_line, form = ln, found
    form_action: Optional[str] = None
    if form_line is None and post.get("resource_type") in ("xhr", "fetch"):
        # The page's script sent the form's fields somewhere other than the
        # form's action: the form is the one whose controls name every field.
        form_line, form, problem = _script_form(lines, post)
        if problem:
            return workflow, None, [problem]
        if form is not None and form_line is not None:
            form_action = up.urlsplit(
                up.urljoin(form_line["url"], form["action"] or form_line["url"])
            ).path
    if form_line is None or form is None:
        return (
            workflow,
            None,
            [
                "the page that serves the form is not in the capture; start recording before opening it"
                if post.get("resource_type") not in ("xhr", "fetch")
                else "the save was sent by a page script, and no captured form has "
                "every field it sent"
            ],
        )
    controls = form["controls"]
    if (
        encoding == "multipart"
        and form_action is None
        and form.get("enctype") != ("multipart/form-data")
    ):
        return (
            workflow,
            None,
            ["the save is multipart, but the form doesn't post as multipart"],
        )
    form_t = float(form_line["t"])
    if _origin(form_line["url"]) != _origin(post["url"]):
        return (
            workflow,
            None,
            [
                "the save posts to another origin than the page that served the "
                "form; the API step sends only to the form's own origin"
            ],
        )
    form_path, url_problems = _url_template(form_line["url"], by_value)
    if url_problems:
        return workflow, None, url_problems
    # A browser runs the page's validation and script before it submits. What
    # reading the form can't evaluate (handlers, submit listeners, custom
    # validate.js rules) the API step runs itself before each save, in a
    # scratch page with every write blocked (runtime/actuators/form_eval.py).
    client_scripts = page_scripts(
        form_line["response_text"],
        form_action or _path(post["url"]),
        [n for n, _ in post["form"]],
        client_rules(form_line["response_text"]),
        _path(form_line["url"]),
    )
    if form_action is not None and not client_scripts:
        return (
            workflow,
            None,
            [
                "the save went elsewhere than the form's action, and the page has no script"
            ],
        )

    # Steps the API step stands in for: those recorded on the form page.
    folded: list[Step] = []
    for step in steps:
        i = _event_index(step)
        if i is not None and i < len(events) and float(events[i]["t"]) > form_t:
            folded.append(step)
    if not folded or folded[-1] is not save:
        return (
            workflow,
            None,
            ["the save is not part of the steps recorded on the form page"],
        )

    # Bind each field from what the steps typed into it, never from a value
    # that merely matches: a blank or repeated demonstration value would bind
    # the wrong field, or none (a later run's value silently dropped).
    typed, problems = _typed_fields(folded, events, controls)
    if problems:
        return workflow, None, problems
    sent = {name for name, _ in post["form"]}
    for name, param in typed.items():
        if param is not None and name not in sent:
            return (
                workflow,
                None,
                [f"{{{param}}} is typed into {name!r} but the save doesn't send it"],
            )

    fields: list[WebFormField] = []
    submitter_pair: Optional[tuple[str, str]] = None
    file_names = [f["name"] for f in form.get("files") or []]
    if encoding == "multipart" and form_action is None:
        if sorted(empty_files) != sorted(file_names):
            return (
                workflow,
                None,
                [
                    "the save's file inputs aren't the form's own (a file may have been attached)"
                ],
            )
    for name, value in post["form"]:
        ctl = controls.get(name)
        if name in empty_files:
            if value or file_names.count(name) != 1 or name in controls:
                return (
                    workflow,
                    None,
                    [f"field {name!r} is a file input the API step can't send empty"],
                )
            fields.append(WebFormField(name=name, source="empty_file", value=""))
            continue
        if (
            ctl is None
            and submitter_pair is None
            and submitter_button(form, name, value) is not None
        ):
            # The browser adds the clicked submit button's own name=value.
            submitter_pair = (name, value)
            fields.append(WebFormField(name=name, source="submitter", value=value))
            continue
        if name in typed and typed[name] is not None:
            param = typed[name]
            demo = params.get(param, "")
            if value == demo:
                fields.append(WebFormField(name=name, source="param", param=param))
                continue
            label = next(
                (
                    o["label"]
                    for o in ((ctl or {}).get("options") or [])
                    if o["value"] == value
                ),
                None,
            )
            if label is not None and label == demo:
                fields.append(
                    WebFormField(name=name, source="select_label", param=param)
                )
                continue
            return (
                workflow,
                None,
                [
                    f"field {name!r} is typed with {{{param}}} but the save sent "
                    "another value"
                ],
            )
        url_bound = [
            n for n in by_value.get(value, []) if "{" + n + "}" in action + form_path
        ]
        if (
            value
            and len(by_value.get(value, [])) == 1
            and url_bound
            and (ctl or {}).get("kind") == "hidden"
        ):
            # The record's identifier, echoed by the form for the record the
            # URL names (an update form's hidden pid): the same parameter.
            fields.append(WebFormField(name=name, source="param", param=url_bound[0]))
            continue
        if value and value in by_value:
            return (
                workflow,
                None,
                [
                    f"field {name!r} carries the value of "
                    f"{', '.join('{' + n + '}' for n in by_value[value])} but no "
                    "recorded step typed it there"
                ],
            )
        if (
            value.startswith("<session:")
            and ctl is not None
            and (
                ctl.get("default") == value
                or (
                    # The page's script put the session's own token in the
                    # form's token field as it submitted (a per-form token
                    # swapped for the page's); the live form's token is sent.
                    ctl.get("kind") == "hidden"
                    and nc.TOKEN_NAME.search(name) is not None
                    and bool(ctl.get("default"))
                )
            )
        ):
            fields.append(WebFormField(name=name, source="session"))
            continue
        if value and ctl is not None and ctl.get("options"):
            label = next(
                (o["label"] for o in ctl["options"] if o["value"] == value), None
            )
            if label is not None and label in by_value:
                return (
                    workflow,
                    None,
                    [
                        f"field {name!r} shows the value of "
                        f"{', '.join('{' + n + '}' for n in by_value[label])} but "
                        "no recorded step chose it there"
                    ],
                )
        if ctl is not None and (ctl.get("default") or "") == value:
            fields.append(WebFormField(name=name, source="form_default", value=value))
            continue
        return (
            workflow,
            None,
            [
                f"field {name!r} of the save is not a recorded value, a form default or a session value"
            ],
        )

    carried_guards: list[Step] = []
    for step in folded:
        if _guard_carried_by_precheck(step, folded):
            # Confirmed below, once the pre-check reads are known.
            carried_guards.append(step)
        elif step.guard is not None or step.wait_until is not None:
            return (
                workflow,
                None,
                [f"{step.id} has a guard or wait rule; the API step can't carry it"],
            )
        i = _event_index(step)
        if i is not None and events[i].get("identifier_region"):
            # The person marked a record-identifying region (record
            # --identifier): the GUI checks which record it is on screen.
            return (
                workflow,
                None,
                [f"{step.id} checks record identity on screen; keep the GUI program"],
            )

    # Checks the GUI program makes on screen before saving, carried as reads.
    prechecks: list[WebFormPrecheck] = []
    screen_only: list[str] = []
    for step in folded[:-1]:
        kinds = {getattr(p.kind, "value", p.kind) for p in step.expect}
        texts = [
            p.text
            for p in step.expect
            if getattr(p.kind, "value", p.kind) == "text_present" and p.text
        ]
        i = _event_index(step)
        if i is None or not step.expect:
            continue
        lo = float(events[i - 1]["t"]) if i > 0 else form_t
        # A read the step caused can finish just after its event was stamped.
        hi = float(events[i + 1]["t"]) if i + 1 < len(events) else float("inf")
        reads = [
            ln
            for ln in lines
            if ln["method"] == "GET"
            and lo < float(ln["t"]) <= hi
            and ln is not post
            and float(ln["t"]) < float(post["t"])
        ]
        if not reads or not texts:
            if reads and "text_absent" in kinds:
                return (
                    workflow,
                    None,
                    [
                        f"{step.id} checks that text is absent after a request; the API step can't carry it"
                    ],
                )
            screen_only.append(
                f"{step.id}: " + ", ".join(sorted(str(k) for k in kinds))
            )
            continue  # a screen-only change; nothing the server said
        hit = next(
            (
                ln
                for ln in reads
                if all(t in (ln.get("response_text") or "") for t in texts)
            ),
            None,
        )
        if hit is None:
            return (
                workflow,
                None,
                [
                    f"{step.id} checks {texts!r} on screen and no response it caused carries it"
                ],
            )
        if _origin(hit["url"]) != _origin(form_line["url"]):
            return (
                workflow,
                None,
                [f"the check at {step.id} reads another origin than the form's"],
            )
        query = []
        for k, v in up.parse_qsl(up.urlsplit(hit["url"]).query, keep_blank_values=True):
            if v.startswith("<session:"):
                return (
                    workflow,
                    None,
                    [f"the check at {step.id} sends a session value in its URL"],
                )
            query.append((k, _templated(v, by_value) or v))
        prechecks.append(
            WebFormPrecheck(
                path=_path(hit["url"]),
                query=query,
                require_text=texts,
                from_step=step.id,
            )
        )

    from openadapt_flow.vision.ocr import text_key

    read_keys = {text_key(t) for check in prechecks for t in check.require_text}
    for step in carried_guards:
        assert step.guard is not None
        if text_key(step.guard.predicate.text or "") not in read_keys:
            return (
                workflow,
                None,
                [f"{step.id} has a guard or wait rule; the API step can't carry it"],
            )

    writes, write_problems = _span_writes(
        lines, post, form_line, folded, events, controls, typed, params
    )
    if write_problems:
        return workflow, None, write_problems
    submitter, submitter_requests = _submitter(
        folded, events, lines, form_line["response_text"], post
    )
    confirm = _selector(save, events) if submitter is not None else None
    if confirm == submitter:
        confirm = None
    if submitter_pair is not None:
        button = submitter_button(form, *submitter_pair)
        assert button is not None
        own = _button_selector(button)
        if submitter is None:
            # The recording names the button only by what it sent: running
            # the page's script clicks that button, so the page sends it too.
            submitter = own
        elif submitter != own and not (
            button.get("id") and submitter == "#" + button["id"]
        ):
            return (
                workflow,
                None,
                [
                    f"the save sent the {submitter_pair[0]!r} button's value, but the "
                    f"person clicked {submitter}"
                ],
            )
    spec = WebFormSpec(
        form_path=form_path,
        fields=fields,
        controls=sorted(controls),
        encoding=encoding,
        form_action=form_action,
        client_rules=client_rules(form_line["response_text"]),
        client_scripts=client_scripts,
        submitter=submitter,
        submitter_requests=submitter_requests,
        confirm=confirm,
        prechecks=prechecks,
        success_pattern=_success_pattern(post),
        replaces_steps=[s.id for s in folded],
        writes=writes,
        screen_only_checks=screen_only,
        folded_checks_digest=folded_checks_digest(folded),
    )
    binding = ApiBinding(
        kind="web_form",
        on_unavailable="gui",
        method="POST",
        url_template=action,
        expected_status=[int(post["status"])] if post.get("status") else [],
        timeout_s=30.0,
        effects=list(save.effects),
        web_form=spec,
    )
    new_steps = [
        s.model_copy(update={"api_binding": binding}) if s is save else s for s in steps
    ]
    workflow = derive_authored_workflow(workflow, update={"steps": new_steps})
    return workflow, workflow.steps[-1], []


_UUID = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I
)
_DATETIME = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}")


def _is_json(line: dict[str, Any]) -> bool:
    kind = line.get("request_type") or ""
    return (kind == "application/json" or kind.endswith("+json")) and isinstance(
        line.get("body"), str
    )


def _graphql_read(line: dict[str, Any]) -> bool:
    """A GraphQL request whose every operation is a query: a read, though POSTed."""

    if not _is_json(line):
        return False
    try:
        doc = json.loads(line["body"])
    except ValueError:
        return False
    ops = doc if isinstance(doc, list) else [doc]
    return bool(ops) and all(
        isinstance(op, dict)
        and isinstance(op.get("query"), str)
        and re.match(r"\s*(#[^\n]*\n\s*)*(query\b|\{)", op["query"]) is not None
        for op in ops
    )


def _leaves(
    value: Any, path: tuple[str, ...] = ()
) -> list[tuple[tuple[str, ...], Any]]:
    if isinstance(value, dict):
        return [x for k, v in value.items() for x in _leaves(v, path + (str(k),))]
    if isinstance(value, list):
        return [x for i, v in enumerate(value) for x in _leaves(v, path + (str(i),))]
    return [(path, value)]


def _pointer(path: tuple[str, ...]) -> str:
    return "/".join(t.replace("~", "~0").replace("/", "~1") for t in path)


def _same(leaf: Any, demo: str) -> bool:
    if isinstance(leaf, bool) or leaf is None:
        return False
    if isinstance(leaf, str):
        return leaf == demo
    try:
        return float(demo) == float(leaf)
    except ValueError:
        return False


def _propose_json(
    workflow: Workflow,
    steps: list[Step],
    save: Step,
    events: list[dict[str, Any]],
    lines: list[dict[str, Any]],
    params: dict[str, str],
    by_value: dict[str, list[str]],
    candidates: list[dict[str, Any]],
    *,
    raw_capture: bool = False,
) -> tuple[Workflow, Optional[Step], list[str]]:
    """A save the page's script sent as JSON (a GraphQL mutation included).

    Every value the person typed must be in the body exactly once, and is
    bound there by its JSON pointer; everything else is sent as recorded.
    A body is refused when it carries a session or secret value, a value
    the page makes on each save (an id, a time), a value typed nowhere, or
    a typed value it doesn't carry. Headers the page's script added are
    sent with the values the app's script sends in the run's session.
    """

    def refuse(reason: str) -> tuple[Workflow, Optional[Step], list[str]]:
        return workflow, None, [reason]

    def carried(line: dict[str, Any]) -> int:
        try:
            doc = json.loads(line["body"])
        except ValueError:
            return -1
        return sum(1 for _, v in _leaves(doc) if isinstance(v, str) and v in by_value)

    post = max(candidates, key=lambda ln: (carried(ln), float(ln["t"])))
    if post.get("request_truncated"):
        return refuse("the save's JSON body was cut at capture")
    try:
        doc = json.loads(post["body"])
    except ValueError:
        return refuse("the save's body is not valid JSON")
    # A GraphQL client may batch: a list holding one operation is that one.
    batch_of_one = (
        isinstance(doc, list)
        and len(doc) == 1
        and isinstance(doc[0], dict)
        and isinstance(doc[0].get("query"), str)
    )
    if not isinstance(doc, dict) and not batch_of_one:
        return refuse("the save's JSON body is not an object (a batch of requests?)")
    op: dict[str, Any] = doc[0] if batch_of_one else doc
    query_path: tuple[str, ...] = ("0", "query") if batch_of_one else ("query",)
    if "request_headers" not in post:
        return refuse(
            "the recording doesn't say which headers the save carried; record it again"
        )
    status = post.get("status")
    if not isinstance(status, int) or not 200 <= status < 300:
        return refuse(f"the recorded save wasn't accepted ({status})")
    action, url_problems = _url_template(post["url"], by_value)
    if url_problems:
        return refuse(url_problems[0])
    # The page the person saved from. A single-page app may have moved to the
    # new record's address by the time the request is logged, so the save
    # step's own event says where it was.
    save_i = _event_index(save)
    sender = str(
        (events[save_i].get("url_before") if save_i is not None else None)
        or post.get("frame_url")
        or ""
    )
    page_lines = [
        ln
        for ln in lines
        if ln["method"] == "GET"
        and ln.get("resource_type") == "document"
        and _path(ln["url"]) == _path(sender)
        and float(ln["t"]) < float(post["t"])
    ]
    if page_lines:
        page_url, page_t = page_lines[-1]["url"], float(page_lines[-1]["t"])
    else:
        # A single-page app opens a form by changing its route, not by
        # loading a document. Every recorded step must then be on that page:
        # the API step stands in for all of them.
        page_url, page_t = up.urldefrag(sender).url, float("-inf")
        on_page = [
            _path(str(e.get("url_before") or "")) == _path(sender)
            and _origin(str(e.get("url_before") or "")) == _origin(sender)
            for e in events[: (_event_index(save) or 0) + 1]
        ]
        if not sender or not on_page or not all(on_page):
            return refuse(
                "the page that sent the save is not in the capture; start recording before opening it"
            )
    api_origin: Optional[str] = None
    if _origin(page_url) != _origin(post["url"]):
        if not post.get("request_headers"):
            return refuse(
                "the save goes to another origin than its page, with no header the "
                "app's script added to it"
            )
        # The app's API has its own host; its script signs each request.
        api_origin = _origin(post["url"])
    form_path, url_problems = _url_template(page_url, by_value)
    if url_problems:
        return refuse(url_problems[0])
    folded = [
        s
        for s in steps
        if (i := _event_index(s)) is not None
        and i < len(events)
        and float(events[i]["t"]) > page_t
    ]
    if not folded or folded[-1] is not save:
        return refuse("the save is not part of the steps recorded on its page")
    for step in folded:
        if step.guard is not None or step.wait_until is not None:
            return refuse(
                f"{step.id} has a guard or wait rule; the API step can't carry it"
            )
        i = _event_index(step)
        if i is not None and events[i].get("identifier_region"):
            return refuse(
                f"{step.id} checks record identity on screen; keep the GUI program"
            )
    others = [
        ln
        for ln in lines
        if ln["method"] not in ("GET", "HEAD", "OPTIONS")
        and ln is not post
        and not _graphql_read(ln)
        # Sent while the page loaded, before any recorded step.
        and float(ln["t"]) >= 0
        # The save is the final step. Its consequences include writes
        # captured after its own response, not just earlier requests.
        and page_t < float(ln["t"])
    ]
    if others:
        what = f"{others[0]['method']} {_path(others[0]['url'])}"
        return refuse(f"the steps also sent {what}; a JSON save is repeated alone")
    screen_only: list[str] = []
    for step in folded[:-1]:
        if not step.expect:
            continue
        kinds = {getattr(p.kind, "value", p.kind) for p in step.expect}
        i = _event_index(step)
        lo = float(events[i - 1]["t"]) if i else page_t
        hi = (
            float(events[i + 1]["t"])
            if i is not None and i + 1 < len(events)
            else float("inf")
        )
        texts = [
            p.text
            for p in step.expect
            if getattr(p.kind, "value", p.kind) in ("text_present", "text_absent")
            and p.text
        ]
        reads = [
            ln
            for ln in lines
            if lo < float(ln["t"]) <= hi
            and (ln["method"] == "GET" or _graphql_read(ln))
        ]
        if texts and any(response_hidden(ln, raw_capture=raw_capture) for ln in reads):
            # Whether the server answered the check can't be told.
            return refuse(
                f"{step.id} checks text on screen, and the capture kept only "
                "declared fields of the responses read during it; record with "
                "--capture-network-bodies raw"
            )
        if any(t in (ln.get("response_text") or "") for t in texts for ln in reads):
            # The server answered the check (a duplicate search, a lookup):
            # the API step would skip it, so the save stays on the GUI.
            return refuse(
                f"{step.id} checks text a request returned; a JSON save can't carry it"
            )
        screen_only.append(f"{step.id}: " + ", ".join(sorted(str(k) for k in kinds)))

    typed: dict[str, str] = {}
    for step in folded:
        if step.action is ActionKind.TYPE:
            param = step.param or _placeholder(step.text)
            if param is not None:
                typed[param] = params.get(param, "")
    leaves = _leaves(doc)
    graphql = (
        isinstance(op.get("query"), str)
        and re.match(r"\s*(#[^\n]*\n\s*)*mutation\b", op["query"]) is not None
    )
    if batch_of_one and not graphql:
        return refuse("the save's JSON body is not an object (a batch of requests?)")
    fields: list[WebFormField] = []
    bound: set[tuple[str, ...]] = set()
    for param, demo in sorted(typed.items()):
        if not demo:
            return refuse(
                f"{{{param}}} was typed blank; a blank value can't be found in a JSON body"
            )
        if len(by_value.get(demo, [])) > 1:
            return refuse(
                f"{{{param}}} has the same value as another input; the binding is ambiguous"
            )
        hits = [path for path, leaf in leaves if _same(leaf, demo)]
        if graphql and (
            any(h[: len(query_path)] == query_path for h in hits)
            or (not hits and demo in op["query"])
        ):
            return refuse(
                "a typed value is inside the GraphQL operation text, not its variables"
            )
        if not hits:
            return refuse(
                f"{{{param}}} is typed but the save doesn't send it as a value"
            )
        if len(hits) > 1:
            return refuse(
                f"{{{param}}}'s value is in the save {len(hits)} times; the binding is ambiguous"
            )
        bound.add(hits[0])
        fields.append(WebFormField(name=_pointer(hits[0]), source="param", param=param))
    template = json.loads(post["body"])
    for path, leaf in leaves:
        where = _pointer(path) or "(body)"
        if path in bound:
            parent = template
            for token in path[:-1]:
                parent = parent[int(token) if isinstance(parent, list) else token]
            key: Any = int(path[-1]) if isinstance(parent, list) else path[-1]
            parent[key] = 0 if isinstance(leaf, (int, float)) else ""
            continue
        if isinstance(leaf, str):
            if leaf.startswith("<session:") or leaf == nc.SECRET:
                return refuse(f"the save sends a session or secret value at {where}")
            if leaf in by_value:
                return refuse(
                    f"{where} carries the value of "
                    f"{', '.join('{' + n + '}' for n in by_value[leaf])} but no recorded step typed it"
                )
            if _UUID.fullmatch(leaf) or _DATETIME.match(leaf):
                return refuse(
                    f"{where} holds a value the page makes on each save ({leaf[:24]!r}); "
                    "it can't be sent again"
                )
    if not fields:
        return refuse("the save carries none of the values typed on its page")
    spec = WebFormSpec(
        form_path=form_path,
        fields=fields,
        encoding="json",
        json_body=template,
        session_headers=list(post.get("request_headers") or []),
        graphql=graphql,
        api_origin=api_origin,
        replaces_steps=[s.id for s in folded],
        screen_only_checks=screen_only,
        folded_checks_digest=folded_checks_digest(folded),
    )
    binding = ApiBinding(
        kind="web_form",
        on_unavailable="gui",
        method=post["method"],
        url_template=action,
        expected_status=[status],
        timeout_s=30.0,
        effects=list(save.effects),
        web_form=spec,
    )
    new_steps = [
        s.model_copy(update={"api_binding": binding}) if s is save else s for s in steps
    ]
    updated = derive_authored_workflow(workflow, update={"steps": new_steps})
    return updated, updated.steps[-1], []


def proposed_api_steps(workflow: Workflow) -> list[Step]:
    return [
        s
        for s in workflow.steps
        if s.api_binding is not None and s.api_binding.kind == "web_form"
    ]


def describe_api_step(step: Step) -> str:
    b = step.api_binding
    assert b is not None and b.web_form is not None
    spec = b.web_form
    counts: dict[str, int] = {}
    for f in spec.fields:
        counts[f.source] = counts.get(f.source, 0) + 1
    lines = [
        f"{step.id}: save with one request, {b.method} {b.url_template}, in place of "
        f"{len(spec.replaces_steps)} GUI steps ({spec.replaces_steps[0]} to {spec.replaces_steps[-1]}).",
        f"  sign-in: the replaying browser's own session; form read again from {spec.form_path}",
        "  fields: " + ", ".join(f"{n} {k}" for k, n in sorted(counts.items())),
        "  run values: "
        + ", ".join(f"{f.name}={{{f.param}}}" for f in spec.fields if f.param),
    ]
    for check in spec.prechecks:
        lines.append(
            f"  before saving: GET {check.path} must show {check.require_text!r} (from {check.from_step})"
        )
    if spec.client_rules:
        lines.append(
            f"  required by the form: {sorted(k for k, r in spec.client_rules.items() if isinstance(r, dict) and r.get('presence'))}"
        )
    lines.append(
        f"  accepted when: HTTP {b.expected_status or '2xx/3xx'}"
        + (
            f" and the response matches {spec.success_pattern!r}"
            if spec.success_pattern
            else ""
        )
    )
    lines.append(
        f"  record check after: {len(b.effects)} effect(s) copied from the save step"
        + (
            " and the steps whose writes it sends"
            if any(w.role == "step" for w in spec.writes)
            else ""
        )
    )
    for identity in b.identity:
        lines.append(
            f"  right record ({identity.key}): the request sends {{{identity.param}}} "
            f"in {', '.join(p.removeprefix('/body/') for p in identity.request_pointers)} "
            f"and the record check selects {identity.effect_field} = {{{identity.param}}}"
        )
    if spec.client_scripts:
        shown = spec.client_scripts[:6] + (
            [f"and {len(spec.client_scripts) - 6} more"]
            if len(spec.client_scripts) > 6
            else []
        )
        lines.append(
            "  the form's own script runs before each save, in a scratch page with "
            f"writes blocked, on the run's values: {', '.join(shown)}"
        )
    if spec.screen_only_checks:
        lines.append(f"  screen-only checks, not repeated: {spec.screen_only_checks}")
    for i, write in enumerate(spec.writes, 1):
        if write.role == "ambient":
            lines.append(
                f"  not sent (the page's own request): {write.method} {write.path}; "
                f"{write.evidence}"
            )
        else:
            lines.append(
                f"  sent before the save, in this order: {write.method} {write.path} "
                f"({len(write.fields)} field(s)), read back by {write.from_step}'s record check"
            )
    if spec.other_writes_seen:
        lines.append(
            f"  NOT repeated (other writes seen during these steps): {spec.other_writes_seen}"
        )
    lines.append(
        "  if the form or a check differs at run time, the GUI steps run instead"
    )
    return "\n".join(lines)


def web_form_identity(
    binding: ApiBinding, effects: list[Any], key: str, param: str
) -> ApiIdentityBinding:
    """The right-record contract for one parameter of a ``web_form`` save.

    The person admitting the API step names the parameter that identifies
    the record (``key=param``). The request must send that parameter's run
    value as-is in at least one form field, and the record check must select
    the record by the same parameter. Raises :class:`ApiProposalError` when
    either side is missing.
    """

    spec = binding.web_form
    assert spec is not None
    pointers = [
        f"/body/{field.name}"
        for field in spec.fields
        if field.source == "param" and field.param == param
    ]
    if not pointers:
        raise ApiProposalError(
            f"the request sends no form field with the run value {{{param}}}, so it "
            f"can't identify the record by {param}"
        )
    selectors = sorted(
        {
            name
            for effect in effects
            for row in [effect.match, *effect.new_records]
            for name, expr in row.items()
            if getattr(expr, "param", None) == param
        }
    )
    if not selectors:
        raise ApiProposalError(
            f"the record check selects no field by {{{param}}}, so it can't confirm "
            f"the record the request names by {param}"
        )
    return ApiIdentityBinding(
        key=key,  # type: ignore[arg-type]
        param=param,
        effect_field=selectors[0],
        request_pointers=pointers[:8],
    )


def admit_api_step(
    workflow: Workflow,
    *,
    admitted_by: Optional[str] = None,
    step_id: Optional[str] = None,
    now: Optional[datetime] = None,
    identity: Optional[dict[str, str]] = None,
    footprint: Optional[dict[str, Any]] = None,
) -> tuple[Workflow, list[str]]:
    """Record a person's admission of the proposed API steps.

    Copies the save step's current record check into the binding first (so a
    check added after compile is the one admitted), then binds the admission
    to the exact binding. The caller saves the workflow and asks the person.

    ``identity`` maps a right-record signal (``subject_name``, ``record_id``,
    ...) to the parameter that carries it (:func:`web_form_identity`).
    Standard and Regulated runs need one: their run gate refuses a save
    whose API step names no right-record contract.

    ``footprint`` is the side-effect comparison of GUI saves and API saves
    on the same inputs (:func:`openadapt_flow.api_footprint.footprint_verdict`).
    When given, an API step whose footprint differs from the GUI save's (a
    table, row or field the GUI save writes and it doesn't, or the reverse)
    isn't admitted: it stays on the GUI.
    """

    from openadapt_flow.runtime.effects.effect import is_agent_identity

    if footprint is not None and footprint.get("equivalent") is not True:
        reasons = "; ".join((footprint.get("differences") or ["no verdict"])[:3])
        raise ApiProposalError(
            "the API step isn't shown to have the GUI save's side effects, so it "
            f"stays on the GUI ({reasons})"
        )

    who = (admitted_by or getpass.getuser() or "").strip()
    if not who:
        raise ApiProposalError("an admission needs the name of the person admitting it")
    if is_agent_identity(who):
        raise ApiProposalError(
            f"{who!r} is not a person; an agent or model can't admit an API step"
        )
    stamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    when = stamp.replace(microsecond=0).isoformat().replace("+00:00", "Z")
    admitted: list[str] = []
    steps = []
    for step in workflow.steps:
        b = step.api_binding
        if (
            b is not None
            and b.kind == "web_form"
            and (step_id is None or step.id == step_id)
        ):
            if b.web_form is not None and b.web_form.other_writes_seen:
                raise ApiProposalError(
                    f"{step.id}: the steps the API step would replace also sent "
                    f"{', '.join(b.web_form.other_writes_seen)}; it can't be admitted"
                )
            if not step.effects:
                raise ApiProposalError(
                    f"{step.id} has no record check; an API step must be confirmed by one "
                    "(add it, for example with record --verify or check mark, then admit)"
                )
            by_id = {s.id: s for s in workflow.steps}
            for write in b.web_form.writes if b.web_form is not None else []:
                cause = by_id.get(write.from_step or "")
                if write.role == "step" and (cause is None or not cause.effects):
                    raise ApiProposalError(
                        f"{step.id}: {write.method} {write.path} is sent during "
                        f"{write.from_step}, which has no record check; each write the "
                        "API step sends must be read back (add one to that step, then admit)"
                    )
            identities = [
                web_form_identity(b, list(step.effects), key, param)
                for key, param in sorted((identity or {}).items())
            ]
            clean = b.model_copy(
                update={
                    "effects": web_form_effects(workflow.steps, step),
                    "admission": None,
                    "identity": identities or list(b.identity),
                }
            )
            b = clean.model_copy(
                update={
                    "admission": ApiAdmission(
                        admitted_by=who,
                        admitted_at=when,
                        spec_digest=clean.admission_digest(),
                    )
                }
            )
            step = step.model_copy(update={"api_binding": b})
            admitted.append(step.id)
        steps.append(step)
    if not admitted:
        raise ApiProposalError(
            "no proposed API step to admit" + (f" on {step_id}" if step_id else "")
        )
    return derive_authored_workflow(workflow, update={"steps": steps}), admitted
