"""The pre-egress privacy boundary: window allowlist, session tokens, leak guard.

Every value here is made up.
"""

from __future__ import annotations

import base64
import dataclasses
import io
import json
import logging
import urllib.parse

import pytest

from openadapt_flow.agent_guard.desktop_commit_gate import (
    WindowAllowlist,
    WindowRule,
    WindowTarget,
)
from openadapt_flow.runtime.pre_egress_boundary import (
    TOKEN_RE,
    PreEgressBoundary,
    PreEgressTokenizer,
    RawEgressError,
    UnknownTokenError,
    WindowAllowlistPolicy,
    WindowExposureBlocked,
)
from openadapt_flow.runtime.synthetic_twin_mask import OcrTextBox

SENSITIVE = {
    "patient_name": "Ada Lovelace",
    "mrn": "MRN-448812",
    "dob": "1988-04-14",
    "policy_id": "POL-77120045",
    "ssn": "123-45-6789",
    "email": "ada.lovelace@example.org",
    "phone": "(416) 555-0199",
    "street": "742 Evergreen Terrace",
}
RAW_NEEDLES = (
    "Ada",
    "Lovelace",
    "448812",
    "1988",
    "77120045",
    "123-45-6789",
    "example.org",
    "555-0199",
    "Evergreen",
)

APP = WindowTarget("records.exe", "Chart", pid=10)
MAIL = WindowTarget("mail.exe", "Inbox", pid=11)
ALLOW = WindowAllowlist.of(WindowRule("records.exe"))


def _tokenizer(**options) -> PreEgressTokenizer:
    return PreEgressTokenizer(dict(SENSITIVE), **options)


def _assert_clean(text: str) -> None:
    for needle in RAW_NEEDLES:
        assert needle not in text, needle


# -- window allowlist ----------------------------------------------------------


def test_capture_is_allowed_only_when_every_exposed_window_is_approved() -> None:
    policy = WindowAllowlistPolicy(ALLOW)
    ok = policy.evaluate(foreground=APP, visible=[APP])
    assert ok.allowed and ok.code == "ok" and ok.exposed == 1

    second = WindowTarget("records.exe", "Chart 2", pid=10)
    assert policy.evaluate(foreground=APP, visible=[APP, second]).allowed

    behind = policy.evaluate(foreground=APP, visible=[APP, MAIL])
    assert not behind.allowed
    assert behind.code == "background_not_allowed"
    assert behind.unapproved == 1

    front = policy.evaluate(foreground=MAIL, visible=[MAIL, APP])
    assert not front.allowed and front.code == "foreground_not_allowed"


def test_unknown_windows_and_empty_allowlist_block() -> None:
    policy = WindowAllowlistPolicy(ALLOW)
    assert policy.evaluate(foreground=None, visible=[APP]).code == "windows_unknown"
    assert policy.evaluate(foreground=APP, visible=None).code == "windows_unknown"
    nameless = WindowTarget("", "Chart")
    assert not policy.evaluate(foreground=APP, visible=[APP, nameless]).allowed
    assert not WindowAllowlistPolicy([]).evaluate(foreground=APP, visible=[APP]).allowed
    with pytest.raises(WindowExposureBlocked) as caught:
        policy.require(foreground=APP, visible=[APP, MAIL])
    assert caught.value.code == "background_not_allowed"
    assert "Inbox" not in str(caught.value) and "mail" not in str(caught.value)


def test_boundary_blocks_egress_while_an_unapproved_window_shows() -> None:
    windows = {"foreground": APP, "visible": [APP]}
    boundary = PreEgressBoundary(
        _tokenizer(),
        window_policy=WindowAllowlistPolicy(ALLOW),
        window_probe=lambda: (windows["foreground"], windows["visible"]),
    )
    assert boundary.describe() == "tokenized_window_allowlist"
    assert boundary.outbound("Chart for Ada Lovelace") == "Chart for [PT_01]"

    windows["visible"] = [APP, MAIL]
    with pytest.raises(WindowExposureBlocked):
        boundary.outbound("nothing sensitive at all")
    windows["foreground"], windows["visible"] = MAIL, [MAIL]
    with pytest.raises(WindowExposureBlocked):
        boundary.outbound("nothing sensitive at all")
    assert boundary.stats["blocked"] == 2

    def broken():
        raise OSError("no window server")

    for probe in (None, broken, lambda: (None, None)):
        blocked = PreEgressBoundary(
            _tokenizer(), window_policy=WindowAllowlistPolicy(ALLOW), window_probe=probe
        )
        with pytest.raises(WindowExposureBlocked):
            blocked.outbound("hello")
    # Without a policy the boundary only tokenizes.
    assert PreEgressBoundary(_tokenizer()).describe() == "tokenized"


# -- tokens --------------------------------------------------------------------


def test_each_kind_of_value_becomes_an_opaque_token_with_its_prefix() -> None:
    t = _tokenizer()
    text = (
        "Patient Ada Lovelace, MRN-448812, born 1988-04-14, policy POL-77120045, "
        "SSN 123-45-6789, ada.lovelace@example.org, (416) 555-0199, "
        "742 Evergreen Terrace"
    )
    masked = t.tokenize(text)
    _assert_clean(masked)
    prefixes = [m.group(1) for m in TOKEN_RE.finditer(masked)]
    assert prefixes == ["PT", "MRN", "DOB", "POL", "SSN", "EMAIL", "PHONE", "VAL"]
    assert masked.startswith(
        "Patient [PT_01], [MRN_01], born [DOB_01], policy [POL_01]"
    )
    assert t.token_for("patient_name") == "[PT_01]"
    assert t.token_for("mrn") == "[MRN_01]"
    assert t.rehydrate_for_local_input(masked) == text
    t.assert_no_raw_egress(masked)


def test_tokens_are_stable_counters_that_carry_nothing_of_the_value() -> None:
    a, b = _tokenizer(), PreEgressTokenizer({"patient_name": "Grace Hopper"})
    assert a.tokenize("Ada Lovelace") == b.tokenize("Grace Hopper") == "[PT_01]"
    assert a.tokenize("Ada Lovelace again: Ada Lovelace") == "[PT_01] again: [PT_01]"
    for token in a._surface_by_token:
        assert TOKEN_RE.fullmatch(token)
        _assert_clean(token)
    assert "Ada" not in repr(a) and "448812" not in repr(a)


def test_other_renderings_of_a_registered_value_are_tokenized_and_round_trip() -> None:
    t = _tokenizer()
    for text in (
        "LOVELACE, ADA",
        "ada lovelace",
        "Ádà Lövelace",
        "Chart # 448812",
        "448-812",
        "DOB: Apr 14, 1988",
        "14.04.1988",
        "04/14/1988",
        "DOB04141988",
        "Policy 77120045",
        "SSN 123 45 6789",
        "416.555.0199",
    ):
        masked = t.tokenize(text)
        assert TOKEN_RE.search(masked), text
        assert t.find_raw_egress(masked) == [], (text, masked)
        assert t.rehydrate_for_local_input(masked) == text


def test_unlisted_values_are_found_by_pattern() -> None:
    t = PreEgressTokenizer()
    text = (
        "SSN 987-65-4321, mail bob@clinic.example, call 212-555-0143, "
        "MRN-99887766, POL-5544332211, date of birth: 02/03/1990, "
        "DOB 1975-11-30, born March 5, 1960"
    )
    masked = t.tokenize(text)
    for raw in (
        "987-65",
        "clinic.example",
        "555-0143",
        "99887766",
        "5544332211",
        "1990",
        "1975",
        "1960",
    ):
        assert raw not in masked
    prefixes = [m.group(1) for m in TOKEN_RE.finditer(masked)]
    assert prefixes == ["SSN", "EMAIL", "PHONE", "MRN", "POL", "DOB", "DOB", "DOB"]
    assert t.rehydrate_for_local_input(masked) == text
    # A value found by pattern is remembered: another rendering is caught too.
    assert t.find_raw_egress("member 99887766 called")
    # A date that is not labeled as a birth date, and an amount, are left alone.
    plain = "Visit on 2026-12-15, copay $25.00, room 12"
    assert t.tokenize(plain) == plain
    t.assert_no_raw_egress(plain)


def test_custom_sensitive_strings_and_patterns() -> None:
    t = PreEgressTokenizer(
        {"project": "Bluebird Initiative"},
        categories={"project": "generic"},
        custom_patterns={"CASE": r"\bCASE-\d{6}\b"},
    )
    masked = t.tokenize("Bluebird Initiative, CASE-004211 and CASE-004212")
    assert masked == "[VAL_01], [CASE_01] and [CASE_02]"
    t.add_sensitive("room", "Suite 4410-B", category="generic")
    assert "4410" not in t.tokenize("Meet in Suite 4410-B")
    with pytest.raises(RawEgressError):
        t.assert_no_raw_egress("see CASE-004299")
    with pytest.raises(ValueError):
        PreEgressTokenizer(custom_patterns={"lower": "x"})
    with pytest.raises(ValueError):
        t.add_sensitive("empty", "  ")


def test_detection_can_be_turned_off_for_patterns_only() -> None:
    t = PreEgressTokenizer({"patient_name": "Ada Lovelace"}, detect_patterns=False)
    assert t.tokenize("Ada Lovelace 987-65-4321") == "[PT_01] 987-65-4321"


# -- accessibility trees, nested payloads, frames -----------------------------


@dataclasses.dataclass(frozen=True)
class Node:
    role: str
    name: str
    value: str = ""
    children: tuple = ()


def test_accessibility_tree_and_nested_payloads_are_tokenized_everywhere() -> None:
    t = _tokenizer()
    tree = Node(
        "window",
        "Chart - Ada Lovelace",
        children=(
            Node("edit", "Name", "LOVELACE, ADA"),
            Node("edit", "MRN", "448812"),
            Node("text", "DOB 04/14/1988"),
        ),
    )
    payload = {
        "tree": tree,
        "meta": {"Ada Lovelace": ["MRN-448812", ("x", 448812)], "count": 3, "ok": True},
        "note": None,
        "raw": b"policy POL-77120045",
    }
    masked = t.tokenize_payload(payload)
    text = repr(masked)
    _assert_clean(text)
    assert masked["tree"].children[1].value.startswith("[MRN_")
    assert masked["meta"]["count"] == 3 and masked["meta"]["ok"] is True
    assert isinstance(masked["raw"], bytes)
    t.assert_no_raw_egress(masked)
    # The original is untouched.
    assert tree.children[0].value == "LOVELACE, ADA"
    restored = t.rehydrate_payload(masked)
    assert restored["tree"] == tree
    assert restored["raw"] == b"policy POL-77120045"


def test_values_split_across_adjacent_nodes_are_caught() -> None:
    t = _tokenizer()
    assert t.find_raw_egress(["448", "812"])
    assert t.find_raw_egress({"a": "Apr", "b": "14,", "c": "1988"})
    with pytest.raises(RawEgressError):
        t.assert_no_raw_egress([{"text": "123-45"}, {"text": "6789"}])
    # Sibling tree nodes, each carrying one piece of a date in the same slot.
    nodes = [
        {"role": "text", "name": "Apr"},
        {"role": "text", "name": "14,"},
        {"role": "text", "name": "1988"},
    ]
    assert any(kind == "split_value" for _e, kind, _w in t.find_raw_egress(nodes))
    assert (
        t.find_raw_egress([{"role": "text", "name": "Apr"}, {"role": "x", "name": "7"}])
        == []
    )


def test_unread_screenshots_and_unreadable_objects_do_not_leave() -> None:
    t = _tokenizer()
    png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
    with pytest.raises(RawEgressError) as caught:
        t.tokenize_payload({"screenshot": png})
    assert caught.value.code == "unmasked_binary"
    with pytest.raises(RawEgressError):
        t.assert_no_raw_egress({"screenshot": png})
    with pytest.raises(RawEgressError) as caught:
        t.tokenize_payload({"handle": object()})
    assert caught.value.code == "uninspectable_value"


def test_frame_overlay_is_painted_with_tokens_and_then_allowed() -> None:
    pil = pytest.importorskip("PIL.Image")
    image = pil.new("RGB", (400, 120), "white")
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    raw_png = buf.getvalue()
    boxes = [
        OcrTextBox("Patient", (10, 10, 80, 20)),
        OcrTextBox("Ada Lovelace", (100, 10, 140, 20)),
        OcrTextBox("448", (10, 50, 40, 20)),
        OcrTextBox("812", (55, 50, 40, 20)),
        OcrTextBox("Save", (10, 90, 50, 20)),
    ]
    boundary = PreEgressBoundary(_tokenizer())
    masked_png = boundary.outbound_frame(raw_png, boxes)
    assert masked_png != raw_png
    # Only the masked frame passes the guard and the payload walk.
    boundary.assert_no_raw_egress({"frame": masked_png})
    assert boundary.outbound({"frame": masked_png})["frame"] == masked_png
    with pytest.raises(RawEgressError):
        boundary.outbound({"frame": raw_png})

    _png, report = boundary.tokenizer.mask_frame(raw_png, boxes)
    assert report.raw_dossier_leaks == 0
    assert report.masked_box_count == 3
    assert report.unmasked_box_count == 2


# -- local input ---------------------------------------------------------------


def test_rehydration_restores_exact_text_only_for_known_tokens() -> None:
    t = _tokenizer()
    masked = t.tokenize("Type LOVELACE, ADA then 448812")
    assert masked == "Type [PT_02] then [MRN_02]"
    assert t.rehydrate_for_local_input("[PT_02]") == "LOVELACE, ADA"
    assert t.rehydrate_for_local_input("[PT_01] / [MRN_01]") == (
        "Ada Lovelace / MRN-448812"
    )
    assert t.rehydrate_for_local_input("no tokens here") == "no tokens here"
    for unknown in ("[PT_99]", "[ZZ_01]", "x [MRN_77] y"):
        with pytest.raises(UnknownTokenError) as caught:
            t.rehydrate_for_local_input(unknown)
        _assert_clean(str(caught.value))
    with pytest.raises(TypeError):
        t.rehydrate_for_local_input(b"[PT_01]")  # type: ignore[arg-type]


def test_text_on_screen_shaped_like_a_token_is_never_typed_as_a_value() -> None:
    t = _tokenizer()
    # The application itself shows "[PT_05]" and "[SSN_07]": neither was issued.
    masked = t.tokenize("Template [PT_05] and [SSN_07] for Ada Lovelace")
    assert masked == "Template [LIT_01] and [LIT_02] for [PT_01]"
    assert t.rehydrate_for_local_input(masked) == (
        "Template [PT_05] and [SSN_07] for Ada Lovelace"
    )
    # A token the session did issue passes through unchanged (model history).
    assert t.tokenize("Earlier I typed [PT_01].") == "Earlier I typed [PT_01]."


def test_rehydrated_text_is_stopped_if_it_heads_back_out() -> None:
    boundary = PreEgressBoundary(_tokenizer())
    typed = boundary.rehydrate_for_local_input("[PT_01] [MRN_01]")
    assert typed == "Ada Lovelace MRN-448812"
    with pytest.raises(RawEgressError):
        boundary.assert_no_raw_egress({"typed": typed})
    assert boundary.stats == {"outbound": 0, "rehydrated": 1, "blocked": 1}


# -- the leak guard, adversarially ---------------------------------------------


def _b64(text: str) -> str:
    return base64.b64encode(text.encode()).decode()


@pytest.mark.parametrize(
    "payload",
    [
        "Ada Lovelace",
        "ADA LOVELACE",
        "lovelace,ada",
        "Lovelace",
        "Ádá Lovelacé",
        "A​da Love‍lace",
        "A d a  L o v e l a c e",
        "A.d.a.L.o.v.e.l.a.c.e",
        "ecalevoL adA",
        urllib.parse.quote("Ada Lovelace"),
        "Ada+Lovelace",
        "Ada&#32;Lovelace",
        "&#65;da Lovelace",
        _b64("Ada Lovelace"),
        _b64("chart for mrn 448812 today"),
        base64.urlsafe_b64encode(b"Ada Lovelace??").decode(),
        "MRN-448812",
        "mrn448812",
        "448812",
        448812,
        "4 4 8 8 1 2",
        "448-812",
        "218844",
        "1988-04-14",
        "04/14/1988",
        "April 14, 1988",
        "19880414",
        "POL-77120045",
        77120045,
        "123-45-6789",
        "123456789",
        "ada.lovelace@example.org",
        "ADA.LOVELACE@EXAMPLE.ORG",
        "(416) 555-0199",
        "4165550199",
        "742 Evergreen Terrace",
        b"Ada Lovelace",
        "Ada Lovelace".encode("utf-16"),
        {"Ada Lovelace": 1},
        {"k": [{"deep": ("x", {"y": "MRN-448812"})}]},
        ["safe", ["448", "812"]],
        ValueError("lookup failed for Ada Lovelace"),
        Node("edit", "Name", "Ada Lovelace"),
        json.dumps({"patient": "Ada Lovelace"}),
        "https://h.test/p?name=Ada%20Lovelace&id=448812",
        "prefixAda Lovelacesuffix",
        "987-65-4321",
        "someone@elsewhere.example",
    ],
)
def test_leak_guard_stops_every_disguise(payload) -> None:
    t = _tokenizer()
    with pytest.raises(RawEgressError) as caught:
        t.assert_no_raw_egress(payload)
    error = caught.value
    assert error.code == "raw_value_in_payload"
    assert error.leaks
    # The error names the entry and the position, never the value.
    _assert_clean(str(error))
    _assert_clean(repr(error.leaks))


@pytest.mark.parametrize(
    "payload",
    [
        "",
        "Click Save, then open the next chart.",
        "Canada loves lace. Total 44 items, room 12, 3 of 7 done.",
        "[PT_01] is due on 2026-12-15 at 09:30; copay $25.00",
        {"action": "type", "text": "[MRN_01]", "x": 120, "y": 448},
        ["step 1", "step 2", {"ok": True, "n": None, "ratio": 0.5}],
        "version 4.2.0 build 20261215",
    ],
)
def test_leak_guard_passes_clean_and_tokenized_payloads(payload) -> None:
    t = _tokenizer()
    t.tokenize("Ada Lovelace MRN-448812")
    assert t.find_raw_egress(payload) == []
    t.assert_no_raw_egress(payload)


def test_everything_the_boundary_lets_out_is_clean() -> None:
    boundary = PreEgressBoundary(_tokenizer())
    screens = [
        "Chart: LOVELACE, ADA (448812) DOB 04/14/1988",
        {"rows": [["Ada", "Lovelace", "POL-77120045"], ["Phone", "416-555-0199"]]},
        "Email ada.lovelace@example.org; SSN 123-45-6789; 742 Evergreen Terrace",
        Node("text", "Born Apr 14, 1988", "MRN-448812"),
    ]
    for screen in screens:
        out = boundary.outbound(screen)
        _assert_clean(repr(out))
        assert boundary.tokenizer.find_raw_egress(out) == []
        assert boundary.local_input(out) == screen
    assert boundary.stats["outbound"] == len(screens)


def test_log_lines_are_checked_with_the_same_guard(caplog) -> None:
    boundary = PreEgressBoundary(_tokenizer())

    class Guard(logging.Filter):
        def filter(self, record: logging.LogRecord) -> bool:
            boundary.assert_no_raw_egress(record.getMessage())
            return True

    logger = logging.getLogger("pre_egress_test")
    logger.addFilter(Guard())
    try:
        logger.warning("typed %s into the name field", "[PT_01]")
        with pytest.raises(RawEgressError):
            logger.warning("typed %s into the name field", "Ada Lovelace")
    finally:
        logger.filters.clear()


# -- adapters ------------------------------------------------------------------


def test_tool_adapter_restores_arguments_and_tokenizes_results() -> None:
    boundary = PreEgressBoundary(_tokenizer())
    seen: list[tuple] = []

    def type_text(field: str, text: str, *, note: str = "") -> dict:
        seen.append((field, text, note))
        return {"typed": text, "field": field, "status": "ok"}

    tool = boundary.wrap_tool(type_text)
    result = tool("name", "[PT_01]", note="for [MRN_01]")

    # The local application received the real values.
    assert seen == [("name", "Ada Lovelace", "for MRN-448812")]
    # The model received tokens.
    assert result == {"typed": "[PT_01]", "field": "name", "status": "ok"}
    assert tool.__name__ == "type_text"

    with pytest.raises(UnknownTokenError):
        tool("name", "[PT_42]")
    assert len(seen) == 1


def test_tool_adapter_tokenizes_an_error_before_it_reaches_the_model() -> None:
    boundary = PreEgressBoundary(_tokenizer())

    def lookup(name: str) -> str:
        raise KeyError(f"no chart for {name}")

    with pytest.raises(KeyError) as caught:
        boundary.wrap_tool(lookup)("[PT_01]")
    _assert_clean(str(caught.value))
    assert "[PT_01]" in str(caught.value)


def test_async_tool_adapter() -> None:
    import asyncio

    boundary = PreEgressBoundary(_tokenizer())

    async def read_field(field: str) -> str:
        return "Ada Lovelace" if field == "name" else "MRN-448812"

    tool = boundary.wrap_tool(read_field)
    assert asyncio.run(tool("name")) == "[PT_01]"
    assert asyncio.run(tool("mrn")) == "[MRN_01]"


def test_act_agent_adapter_tokenizes_what_the_model_sees_and_restores_its_action() -> (
    None
):
    boundary = PreEgressBoundary(_tokenizer())

    class Agent:
        name = "stub"

        def __init__(self) -> None:
            self.seen: list = []

        def act(self, observation, task, history=None):
            self.seen.append((observation, task, history))
            # The model copies the token it was shown into its action.
            return {"type": "type", "text": observation["fields"]["Name"]}

    agent = Agent()
    bounded = boundary.wrap_act_agent(agent)
    action = bounded.act(
        {"fields": {"Name": "LOVELACE, ADA", "MRN": "448812"}},
        "Copy the name of Ada Lovelace into the form",
        history=[{"typed": "MRN-448812"}],
    )

    _assert_clean(repr(agent.seen))
    assert agent.seen[0][1] == "Copy the name of [PT_01] into the form"
    # The action carried out locally holds the real text.
    assert action == {"type": "type", "text": "LOVELACE, ADA"}
    assert bounded.name == "stub"
