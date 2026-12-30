from __future__ import annotations

import json
import random
import re
import shutil
import subprocess
import xml.etree.ElementTree as ElementTree
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import pytest
from parity_testkit import event, link, write_lines

from openadapt_parity import (
    InputError,
    LinkerConfig,
    build_operational_graph,
    discover_workflows,
    link_events,
    linker,
    parse_events,
    parse_resolutions,
    render_html,
    to_cypher,
    to_graphml,
    to_jsonld,
)
from openadapt_parity.cli import main
from openadapt_parity.linker import to_cents

ROLES = ("intake_clerk", "hierarchy_admin", "commission_specialist", "finance_reviewer")
CASE_KEYS = {
    "case_id",
    "primary_key",
    "confidence",
    "needs_human_review",
    "roles_involved",
    "handoffs",
    "events",
    "observed_rules",
    "exceptions",
}


# Linking


def synthetic_month(seed: int) -> tuple[list[dict[str, Any]], dict[str, str], set[str]]:
    """Return shuffled events, the true policy of each, and those missing a policy ID."""
    rng = random.Random(seed)
    rows: list[dict[str, Any]] = []
    truth: dict[str, str] = {}
    stripped: set[str] = set()
    for policy_number in range(300):
        policy = f"POL-2026-{policy_number:05d}"
        producer = f"PRD-{rng.randrange(60):03d}"
        minutes = rng.uniform(0, 20 * 24 * 60)
        batch = f"BAT-{int(minutes // (5 * 24 * 60))}"
        for position, role in enumerate(ROLES):
            minutes += rng.expovariate(1 / 20) if position else 0
            hidden = position > 0 and rng.random() < 0.25
            row = event(
                len(rows),
                role,
                minutes,
                policy_id=None if hidden else policy,
                producer_id=producer,
                batch_id=batch,
            )
            truth[row["event_id"]] = policy
            if hidden:
                stripped.add(row["event_id"])
            rows.append(row)
    rng.shuffle(rows)
    return rows, truth, stripped


@pytest.mark.parametrize("seed", range(5))
def test_linking_precision_on_labelled_synthetic_events(seed: int) -> None:
    rows, truth, stripped = synthetic_month(seed)
    result = link(rows)
    links = {e: case["primary_key"] for case in result["cases"] for e in case["events"]}
    inferred = {e: policy for e, policy in links.items() if e in stripped}
    # Links from an explicit policy_id are trivially right, so score the rest alone.
    correct = sum(truth[e] == policy for e, policy in inferred.items())
    assert correct / len(inferred) >= 0.95
    # Flagging everything would also be precise. Require most to be linked.
    assert len(inferred) / len(stripped) >= 0.60
    assert all(truth[e] == links[e] for e in links.keys() - stripped)
    flagged = [item["event_id"] for item in result["flagged_ambiguous_events"]]
    assert sorted([*links, *flagged]) == sorted(truth)


def test_case_matches_the_contract() -> None:
    result = link(
        [
            event(
                2,
                "commission_specialist",
                5,
                {
                    "rule_id": "R1",
                    "state": "TX",
                    "commission_amount": "504.00",
                    "override_amount": "84.00",
                },
                policy_id="P",
            ),
            event(1, "intake_clerk", 0, policy_id="P"),
            event(
                3, "finance_reviewer", 9, {"commission_amount": "504.00"}, policy_id="P"
            ),
        ]
    )
    assert {
        "schema_version",
        "generated_at",
        "cases",
        "flagged_ambiguous_events",
    } == set(result)
    case = result["cases"][0]
    assert set(case) == CASE_KEYS | {"details"}
    assert case["case_id"] == "CASE-P"
    assert case["events"] == ["evt_00001", "evt_00002", "evt_00003"]
    assert case["roles_involved"] == [
        "intake_clerk",
        "commission_specialist",
        "finance_reviewer",
    ]
    assert case["handoffs"][0] == {
        "from_role": "intake_clerk",
        "to_role": "commission_specialist",
        "shared_key": "policy_id",
        "key_value": "P",
    }
    assert case["observed_rules"] == ["R1"]
    assert not case["needs_human_review"]
    assert case["details"]["amount_at_risk_cents"] == 58800


def test_shared_producer_and_batch_do_not_merge_policies() -> None:
    result = link(
        [event(i, policy_id=f"P{i}", producer_id="A", batch_id="B") for i in range(3)]
    )
    assert len(result["cases"]) == 3


@pytest.mark.parametrize(
    ("row", "reason"),
    [
        (event(9, minutes=5), "missing_identifiers"),
        (event(9, minutes=5, producer_id="unknown"), "no_matching_case"),
        (event(9, minutes=5, producer_id="A", batch_id="B"), "several_possible_cases"),
        (event(9, minutes=5, batch_id="B"), "batch_shared_by_several_cases"),
        (event(9, minutes=5, producer_id="C"), "low_confidence"),
        (event(9, minutes=9000, producer_id="C", batch_id="B"), "low_confidence"),
        (
            {**event(9, policy_id="P1"), "timestamp": "2026-12-01T09:00:00"},
            "invalid_timestamp",
        ),
        (
            event(9, minutes=5, producer_id="C", case_ref="P1"),
            "conflicting_identifiers",
        ),
    ],
)
def test_ambiguous_events_are_flagged(row: dict[str, Any], reason: str) -> None:
    result = link(
        [
            event(1, policy_id="P1", producer_id="A", batch_id="B"),
            event(2, minutes=10, policy_id="P2", producer_id="A", batch_id="B"),
            event(3, minutes=10, policy_id="P3", producer_id="C", batch_id="B"),
            row,
        ]
    )
    flagged = result["flagged_ambiguous_events"]
    assert [(item["event_id"], item["reason"]) for item in flagged] == [
        ("evt_00009", reason)
    ]
    assert all("evt_00009" not in case["events"] for case in result["cases"])


def test_inferred_link_against_a_rival_needs_review() -> None:
    result = link(
        [
            event(1, policy_id="P1", producer_id="A", batch_id="B"),
            event(2, minutes=2000, policy_id="P2", producer_id="A", batch_id="B"),
            event(3, "finance_reviewer", 5, producer_id="A", batch_id="B"),
        ]
    )
    first, second = result["cases"]
    assert first["events"] == ["evt_00001", "evt_00003"]
    assert first["needs_human_review"] and not second["needs_human_review"]


def test_details_that_contradict_a_case_rule_it_out() -> None:
    rows = [
        event(
            100 + 2 * i + j,
            minutes=9000 + i,
            fields={"premium": str(i), "note": str(j)},
            policy_id=f"X{i}",
        )
        for i in range(20)
        for j in range(2)
    ]
    rows += [
        event(
            1,
            minutes=0,
            fields={"premium": "111"},
            policy_id="P1",
            producer_id="A",
            batch_id="B",
        ),
        event(
            2,
            minutes=30,
            fields={"premium": "222"},
            policy_id="P2",
            producer_id="A",
            batch_id="B",
        ),
        # Closer in time to P2, but it shows P1's premium. "note" varies, so it is ignored.
        event(
            3,
            "finance_reviewer",
            20,
            {"premium": "111", "note": "z"},
            producer_id="A",
            batch_id="B",
        ),
        event(
            4, "finance_reviewer", 20, {"premium": "333"}, producer_id="A", batch_id="B"
        ),
    ]
    result = link(rows)
    cases = {case["primary_key"]: case["events"] for case in result["cases"]}
    assert cases["P1"] == ["evt_00001", "evt_00003"] and cases["P2"] == ["evt_00002"]
    review = {
        case["primary_key"] for case in result["cases"] if case["needs_human_review"]
    }
    assert review == {"P1"}
    assert [f["reason"] for f in result["flagged_ambiguous_events"]] == [
        "no_matching_case"
    ]


def test_case_reference_links_an_event() -> None:
    result = link(
        [event(1, policy_id="P1", case_ref="T-7"), event(2, "x", 5000, case_ref="T-7")]
    )
    assert result["cases"][0]["events"] == ["evt_00001", "evt_00002"]
    assert result["cases"][0]["confidence"] == 0.95


def test_duplicate_event_ids() -> None:
    row = event(1, policy_id="P1")
    assert link([row, row])["cases"][0]["events"] == ["evt_00001"]
    conflict = link([row, event(1, policy_id="P2")])
    assert conflict["cases"] == []
    assert (
        conflict["flagged_ambiguous_events"][0]["reason"]
        == "conflicting_duplicate_event_id"
    )


def test_exceptions_and_conflicting_markets_are_recorded() -> None:
    case = link(
        [
            event(1, "a", 0, {"state": "TX"}, policy_id="P"),
            event(
                2, "b", 1, {"state": "CA", "exception_code": "BAD_LINK"}, policy_id="P"
            ),
            event(3, "a", 2, {"exception_code": "BAD_LINK"}, policy_id="P"),
        ]
    )["cases"][0]
    assert [e["type"] for e in case["exceptions"]] == [
        "BAD_LINK",
        "returned_to_role",
        "conflicting_market",
    ]
    assert case["needs_human_review"]


def test_malformed_events_name_the_row() -> None:
    with pytest.raises(
        InputError, match="row 0: missing or invalid: event_id, identifiers"
    ):
        link([{"role": "a", "timestamp": "2026-12-01T09:00:00Z", "identifiers": []}])


@pytest.mark.parametrize(
    ("value", "cents"),
    [
        ("504.00", 50400),
        ("$1,234.5", 123450),
        ("-0.01", -1),
        (0.29, 29),
        (5, 500),
        ("1.005", None),
        ("n/a", None),
        ("NaN", None),
        (True, None),
        (None, None),
    ],
)
def test_to_cents(value: Any, cents: int | None) -> None:
    assert to_cents(value) == cents


# Graph and HTML


class _Page(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.links: list[str] = []
        self.scripts: dict[str, str] = {}
        self.current: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        self.links += [str(values[key]) for key in ("src", "href") if key in values]
        if tag == "script":
            self.current = str(values.get("id"))
            self.scripts[self.current] = ""

    def handle_endtag(self, tag: str) -> None:
        if tag == "script":
            self.current = None

    def handle_data(self, data: str) -> None:
        if self.current:
            self.scripts[self.current] += data


def linked_sample() -> dict[str, Any]:
    rows, _, _ = synthetic_month(1)
    for row in rows:
        row["fields"] = {"state": "TX", "rule_id": "R1", "commission_amount": "10.00"}
    rows[0]["fields"]["exception"] = '</script><img src=x onerror="alert(1)">'
    return link(rows)


def test_graph_contents_and_top_share() -> None:
    linked = linked_sample()
    graph = build_operational_graph(linked)
    assert [row["role"] for row in graph["roles"]] == list(ROLES)
    assert len(graph["apps"]) == 4
    assert graph["rules"][0]["case_count"] == len(linked["cases"])
    assert sum(h["count"] for h in graph["handoffs"]) == sum(
        len(case["handoffs"]) for case in linked["cases"]
    )
    assert any(e["type"] == "recorded_exception" for e in graph["exceptions"])
    ranking = graph["automation_ranking"]
    assert ranking["basis"] == "frequency_and_amount"
    assert (
        sum(item["top_20_percent"] for item in ranking["items"]) == 1
    )  # ceil(4 * 0.2)
    scores = [item["score"] for item in ranking["items"]]
    assert scores == sorted(scores, reverse=True)


def test_ranking_uses_amounts_as_well_as_counts() -> None:
    rows = [
        event(i, "often", fields={"fee_amount": "1.00"}, policy_id=f"S{i}")
        for i in range(4)
    ]
    rows += [
        event(10 + i, "costly", fields={"fee_amount": "9000.00"}, policy_id=f"L{i}")
        for i in range(3)
    ]
    items = build_operational_graph(link(rows))["automation_ranking"]["items"]
    assert [item["role"] for item in items] == ["costly", "often"]


def test_graph_accepts_the_bare_contract_format() -> None:
    linked = linked_sample()
    for case in linked["cases"]:
        del case["details"]
    graph = build_operational_graph(linked)
    assert graph["automation_ranking"]["basis"] == "frequency_only"
    assert graph["automation_ranking"]["unit"] == "handoff"
    assert graph["roles"][0]["event_count"] is None
    assert render_html(graph, linked)


def test_html_is_self_contained_and_keeps_captured_text_as_data() -> None:
    linked = linked_sample()
    graph = build_operational_graph(linked)
    page = render_html(graph, linked)
    parsed = _Page()
    parsed.feed(page)
    assert parsed.links == []
    assert set(parsed.scripts) == {"data", "viewer"}
    assert "default-src 'none'" in page
    assert not re.search(r"@import|url\((?!#)|fetch\(|XMLHttpRequest|innerHTML", page)
    data = json.loads(parsed.scripts["data"])
    assert data["graph"] == graph and data["cases"] == linked["cases"]


# Runs the viewer against a small stand-in for the browser DOM.
DOM_STUB = r"""
class Node { constructor(t){this.tag=t;this.kids=[];this.style={};this.on={};this.attrs={};}
  append(...k){this.kids.push(...k);} replaceChildren(...k){this.kids=k;}
  setAttribute(k,v){this.attrs[k]=v;} addEventListener(n,f){(this.on[n]=this.on[n]||[]).push(f);}
  set textContent(v){this.kids=[String(v)];} get textContent(){return this.kids.map(k=>k instanceof Node?k.textContent:k).join(" ");}
  all(t){return this.kids.flatMap(k=>k instanceof Node?[...(k.tag===t?[k]:[]),...k.all(t)]:[]);} }
const app=new Node("main"), data=new Node("script"); data.textContent=require("fs").readFileSync(process.argv[2],"utf8");
globalThis.Node=Node;
globalThis.document={getElementById:i=>i==="data"?data:app,createElement:t=>{const n=new Node(t);if(t==="select")n.value="all";if(t==="input")n.value="";return n;},createElementNS:(_,t)=>new Node(t)};
require(process.argv[3]);
const search=app.all("input")[0], before=app.all("details").length;
app.all("details")[0].on.toggle[0]();
const text=app.textContent;
search.value="pol-2026-00007"; search.on.input[0]();
console.log(JSON.stringify({before,after:app.all("details").length,edges:app.all("path").length,images:app.all("img").length,bad:/undefined|NaN|\[object/.test(text),text}));
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="needs Node.js")
@pytest.mark.parametrize("bare", [False, True])
def test_viewer_script_renders(tmp_path: Path, bare: bool) -> None:
    linked = linked_sample()
    if bare:
        for case in linked["cases"]:
            del case["details"]
    parsed = _Page()
    parsed.feed(render_html(build_operational_graph(linked), linked))
    for name, text in (
        ("data.json", parsed.scripts["data"]),
        ("viewer.js", parsed.scripts["viewer"]),
        ("run.js", DOM_STUB),
    ):
        (tmp_path / name).write_text(text, encoding="utf-8")
    done = subprocess.run(
        ["node", "run.js", str(tmp_path / "data.json"), str(tmp_path / "viewer.js")],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    seen = json.loads(done.stdout)
    assert seen["before"] == 100 and seen["after"] == 1
    assert seen["edges"] > 1 and seen["images"] == 0 and not seen["bad"]
    assert "several possible cases" in seen["text"]


# Any domain


def renamed(rows: list[dict[str, Any]], names: dict[str, str]) -> list[dict[str, Any]]:
    """The same events with other key names, in identifiers and in fields."""
    return [
        {
            **row,
            "identifiers": {names.get(k, k): v for k, v in row["identifiers"].items()},
            "fields": {
                next((k.replace(a, b) for a, b in names.items() if k.endswith(a)), k): v
                for k, v in row["fields"].items()
            },
        }
        for row in rows
    ]


def with_original_names(document: dict[str, Any], names: dict[str, str]) -> Any:
    """Undo ``renamed`` where key names appear as values, and drop the clock."""
    back = {new: old for old, new in names.items()}

    def restore(value: Any) -> Any:
        if isinstance(value, dict):
            return {key: restore(item) for key, item in value.items()}
        if isinstance(value, list):
            return [restore(item) for item in value]
        return back.get(value, value) if isinstance(value, str) else value

    return restore({**document, "generated_at": None})


BENCHMARK = Path(__file__).parents[3] / "benchmarks/insurance_mga_legacy/data"


@pytest.fixture(scope="module")
def benchmark_events() -> list[dict[str, Any]]:
    text = (BENCHMARK / "capture_events.jsonl").read_text(encoding="utf-8")
    return [json.loads(line) for line in text.splitlines()]


@pytest.fixture(scope="module")
def benchmark_cases(benchmark_events: list[dict[str, Any]]) -> Any:
    return with_original_names(link(benchmark_events), {})


@pytest.mark.parametrize(
    "names",
    [
        {"policy_id": "order_id"},
        {"policy_id": "claim_id"},
        {"policy_id": "patient_id"},
        {"policy_id": "shipmentNumber"},
        # Not in any list of known names, so found from its values alone.
        {"policy_id": "widget_code"},
        # The benchmark already uses case_ref for a second number, so that moves too.
        {"policy_id": "case_ref", "case_ref": "work_ref"},
        {"policy_id": "order_id", "producer_id": "agent_id", "batch_id": "run_id"},
    ],
    ids=lambda names: "+".join(names.values()),
)
def test_key_names_do_not_change_the_cases(
    benchmark_events: list[dict[str, Any]],
    benchmark_cases: Any,
    names: dict[str, str],
) -> None:
    after = link(renamed(benchmark_events, names))
    assert len(after["cases"]) == 1000
    assert with_original_names(after, names) == benchmark_cases


def test_case_ref_can_take_the_place_of_policy_id() -> None:
    rows, _, _ = synthetic_month(0)
    before = with_original_names(link(rows), {})
    for row in rows:
        row["identifiers"]["case_ref"] = row["identifiers"].pop("policy_id")
    names = {"policy_id": "case_ref"}
    assert len(before["cases"]) == 300
    assert with_original_names(link(rows), names) == before


def test_shared_agent_and_batch_never_merge_orders() -> None:
    result = link(
        [event(i, order_id=f"O{i}", agent_id="A", batch_id="B") for i in range(30)]
    )
    assert [case["primary_key"] for case in result["cases"]] == sorted(
        f"O{i}" for i in range(30)
    )


def test_shared_keys_alone_do_not_name_a_case() -> None:
    result = link([event(i, agent_id="A", batch_id="B") for i in range(3)])
    assert result["cases"] == []
    assert len(result["flagged_ambiguous_events"]) == 3


def test_a_customer_is_a_group_when_orders_exist_and_a_case_otherwise() -> None:
    orders = [
        event(i, minutes=i, order_id=f"O{i // 2}", customer_id="C") for i in range(4)
    ]
    assert len(link(orders)["cases"]) == 2
    accounts = [event(i, minutes=i, account_id=f"A{i // 2}") for i in range(4)]
    assert [c["primary_key"] for c in link(accounts)["cases"]] == ["A0", "A1"]


def test_an_id_made_for_each_event_is_not_a_case_key() -> None:
    rows = [
        event(i, minutes=i, scan_code=f"S{i}", parcel_code=f"P{i // 3}")
        for i in range(9)
    ]
    assert [c["primary_key"] for c in link(rows)["cases"]] == ["P0", "P1", "P2"]


def test_references_connect_events_but_never_merge_cases() -> None:
    result = link(
        [
            event(1, "sales", 1, ticket_id="T1"),
            event(2, "sales", 2, ticket_id="T1", invoice_id="I1"),
            event(3, "billing", 3, order_id="O1", invoice_id="I1"),
            # One invoice for two orders.
            event(4, "billing", 4, order_id="O2", invoice_id="I2"),
            event(5, "billing", 5, order_id="O3", invoice_id="I2"),
            event(6, "billing", 6, invoice_id="I2"),
            # Nothing connects this ticket to an order.
            event(7, "support", 7, ticket_id="T9"),
        ]
    )
    cases = {case["case_id"]: case["events"] for case in result["cases"]}
    assert cases == {
        "CASE-O1": ["evt_00001", "evt_00002", "evt_00003"],
        "CASE-O2": ["evt_00004"],
        "CASE-O3": ["evt_00005"],
        "CASE-T9": ["evt_00007"],
    }
    assert [f["event_id"] for f in result["flagged_ambiguous_events"]] == ["evt_00006"]


def test_configured_keys_and_entity_ids() -> None:
    row = {**event(1), "entity_ids": {"claim_id": "C1", "site": "S", "tags": ["x"]}}
    assert link([row])["cases"][0]["primary_key"] == "C1"
    rows = list(
        parse_events([("a", {**row, "entity_ids": {"claim_id": "C1", "site": "S"}})])
    )
    by_site = link_events(rows, LinkerConfig(primary_keys=("site",)))
    assert by_site["cases"][0]["primary_key"] == "S"
    with pytest.raises(InputError, match="no event carries a primary key: sight"):
        link_events(rows, LinkerConfig(primary_keys=("sight",)))
    with pytest.raises(InputError, match="differs from identifiers"):
        link([{**event(1, policy_id="P1"), "entity_ids": {"policy_id": "P2"}}])


def test_equal_values_of_two_keys_stay_separate_cases() -> None:
    result = link([event(1, order_id="7"), event(2, ticket_id="7")])
    assert [case["case_id"] for case in result["cases"]] == [
        "CASE-7",
        "CASE-ticket_id-7",
    ]


# Workflows and labor


def two_domains() -> list[dict[str, Any]]:
    """Ten order cases, two of them exceptions, and four patient cases."""
    rows: list[dict[str, Any]] = []

    def add(role: str, minutes: float, fields: Any = None, **ids: str) -> None:
        rows.append(event(len(rows), role, minutes, fields, f"s-{role}", **ids))

    for i in range(10):
        start = i * 30
        add("picker", start, order_id=f"O{i}")
        if i < 8:
            add("packer", start + 4, order_id=f"O{i}")
            add("shipper", start + 10, order_id=f"O{i}")
        else:
            add("manager", start + 4, {"exception_code": "SHORT"}, order_id=f"O{i}")
    for i in range(4):
        add("nurse", i * 5, patient_id=f"P{i}")
        add("doctor", i * 5 + 2, patient_id=f"P{i}")
    return rows


def test_workflows_are_found_without_labels() -> None:
    linked = link(two_domains())
    orders, patients = discover_workflows(linked["cases"])
    assert discover_workflows(linked) == [orders, patients]
    assert orders["role_sequence"] == ["picker", "packer", "shipper"]
    assert (orders["case_count"], orders["exception_rate"]) == (10, 0.2)
    assert [(v["kind"], v["case_count"]) for v in orders["variants"]] == [
        ("common_path", 8),
        ("exception_variant", 2),
    ]
    assert patients["role_sequence"] == ["nurse", "doctor"]
    assert patients["case_count"] == 4


def test_labor_is_timed_in_a_session_and_capped() -> None:
    linked = link(
        [
            event(1, "a", 0, session="s", policy_id="P1"),
            event(2, "a", 4, session="s", policy_id="P2"),
            # The gap since the last event in the session is longer than the cap.
            event(3, "a", 300, session="s", policy_id="P1"),
            # Alone in its session, so timed from the case's previous step.
            event(4, "b", 302, session="t", policy_id="P1"),
        ]
    )
    graph = build_operational_graph(linked, idle_cap_minutes=10)
    assert graph["totals"]["estimated_labor_minutes"] == 4 + 10 + 2
    assert graph["labor_estimate"]["steps_by_basis"] == {
        "session_gap": 2,
        "case_gap": 1,
        "not_measured": 1,
    }
    assert graph["labor_estimate"]["steps_at_cap"] == 1
    with pytest.raises(InputError, match="idle cap"):
        build_operational_graph(linked, idle_cap_minutes=0)


def test_ranking_prefers_steps_that_take_longer() -> None:
    rows = []
    for i in range(10):
        rows.append(event(2 * i, "quick", i * 60, policy_id=f"P{i}"))
        rows.append(event(2 * i + 1, "slow", i * 60 + 9, policy_id=f"P{i}"))
    ranking = build_operational_graph(link(rows))["automation_ranking"]
    assert ranking["factors"] == ["frequency", "estimated_labor"]
    slow, quick = ranking["items"]
    assert (slow["role"], slow["estimated_labor_minutes"]) == ("slow", 90)
    assert (quick["role"], quick["estimated_labor_minutes"]) == ("quick", None)


# Exports

HOSTILE = 'x"}) DETACH DELETE n; // \\u0022 \\" \n </data>& \x01 é 😀'


def exported() -> dict[str, Any]:
    rows = two_domains()
    for row in rows[:2]:
        row["role"] = HOSTILE
    return build_operational_graph(link(rows))


def test_jsonld_is_self_contained_and_every_edge_resolves() -> None:
    document = json.loads(json.dumps(to_jsonld(exported())))
    assert document["@context"]["@vocab"].startswith("urn:")
    items = {item["@id"]: item for item in document["@graph"]}
    assert len(items) == len(document["@graph"])
    edges = [item for item in items.values() if "source" in item]
    assert {"HANDS_OFF_TO", "HAS_VARIANT", "HAS_STEP"} <= {e["@type"] for e in edges}
    assert all(e["source"] in items and e["target"] in items for e in edges)
    assert HOSTILE in {item.get("name") for item in items.values()}


def test_graphml_declares_every_key_and_edge_end() -> None:
    graph = exported()
    space = {"g": "http://graphml.graphdrawing.org/xmlns"}
    root = ElementTree.fromstring(to_graphml(graph))
    keys = {key.get("id") for key in root.findall("g:key", space)}
    nodes = {node.get("id") for node in root.findall("g:graph/g:node", space)}
    edges = root.findall("g:graph/g:edge", space)
    assert {data.get("key") for data in root.iter(f"{{{space['g']}}}data")} == keys
    assert edges and all(
        e.get("source") in nodes and e.get("target") in nodes for e in edges
    )
    assert len(nodes) + len(edges) == len(to_jsonld(graph)["@graph"])


def test_cypher_keeps_captured_text_inside_strings() -> None:
    graph = exported()
    lines = to_cypher(graph).splitlines()
    assert len(lines) == 1 + len(to_jsonld(graph)["@graph"])
    string = r'"(?:[^"\\]|\\["\\/bfnrt]|\\u[0-9a-f]{4})*"'
    for line in lines:
        # Text that some versions would expand to a quote before parsing.
        assert "\\u0022" not in line
        code = re.sub(string, "S", line)
        assert '"' not in code and "\\" not in code and "DETACH" not in code
        assert code.count(";") == 1 and code.endswith(";")
    assert "SET n:Role" in lines[1] and "n += {name:" in lines[1]


def test_exports_leave_out_case_identifiers() -> None:
    graph = exported()
    for text in (json.dumps(to_jsonld(graph)), to_graphml(graph), to_cypher(graph)):
        assert "CASE-" not in text


def test_exports_accept_cases_without_details() -> None:
    linked = link(two_domains())
    for case in linked["cases"]:
        del case["details"]
    graph = build_operational_graph(linked)
    assert graph["totals"]["estimated_labor_minutes"] is None
    assert graph["workflows"][0]["variants"][0]["kind"] == "common_path"
    ElementTree.fromstring(to_graphml(graph))
    assert to_cypher(graph) and to_jsonld(graph)["@graph"]


# Stable workflow IDs


def test_new_data_does_not_rename_workflows() -> None:
    def cases(kind: str, count: int, start: int) -> list[dict[str, Any]]:
        return [
            event(
                start + 2 * i + j,
                f"{kind}_{role}",
                minutes=start + 2 * i + j,
                policy_id=f"{kind}{i}",
            )
            for i in range(count)
            for j, role in enumerate(("clerk", "reviewer"))
        ]

    def ids(rows: list[dict[str, Any]]) -> dict[str, tuple[str, str]]:
        return {
            w["role_sequence"][0]: (w["workflow_id"], w["variants"][0]["variant_id"])
            for w in discover_workflows(link(rows))
        }

    before = ids(cases("claims", 3, 0) + cases("intake", 2, 100))
    after = ids(cases("claims", 3, 0) + cases("intake", 9, 100))
    assert list(before) == ["claims_clerk", "intake_clerk"]
    assert list(after) == ["intake_clerk", "claims_clerk"]
    assert before == after
    for workflow_id, variant_id in before.values():
        assert re.fullmatch(r"wf_[0-9a-f]{10}", workflow_id)
        assert re.fullmatch(r"wfv_[0-9a-f]{10}", variant_id)


def test_workflows_that_differ_only_by_app_have_different_ids() -> None:
    rows = [event(1, "clerk", policy_id="A"), event(2, "clerk", policy_id="B")]
    rows[1]["app_name"] = "Other"
    workflows = discover_workflows(link(rows))
    assert len({w["workflow_id"] for w in workflows}) == 2


# The time window, resolutions and malformed lines


def test_time_window_limits_inferred_links_only() -> None:
    week = 7 * 24 * 60
    rows = [
        event(1, policy_id="P1", producer_id="A", batch_id="B", case_ref="T-1"),
        event(2, minutes=week + 5, producer_id="A", batch_id="B"),
        event(3, minutes=week + 5, case_ref="T-1"),
        event(4, minutes=week + 5, policy_id="P1"),
        # Event 4 has no producer but is one of P1's keyed events, so event 2 is
        # near it. This producer has no event in the window.
        event(5, policy_id="P2", producer_id="C"),
        event(6, minutes=week + 5, producer_id="C"),
    ]
    result = link(rows)
    assert result["cases"][0]["events"] == [f"evt_0000{n}" for n in (1, 2, 3, 4)]
    flagged = result["flagged_ambiguous_events"]
    assert [(f["event_id"], f["reason"]) for f in flagged] == [
        ("evt_00006", "no_case_in_time_window")
    ]
    wide = link_events(
        parse_events(("row", r) for r in rows), LinkerConfig(window_days=8)
    )
    assert wide["flagged_ambiguous_events"][0]["reason"] == "low_confidence"
    with pytest.raises(InputError, match="time window"):
        link_events([], LinkerConfig(window_days=0))


def test_a_rival_outside_the_window_still_asks_for_review() -> None:
    result = link(
        [
            event(1, policy_id="P1", producer_id="A", batch_id="B"),
            event(2, minutes=20000, policy_id="P2", producer_id="A", batch_id="B"),
            event(3, "finance_reviewer", 1, producer_id="A", batch_id="B"),
        ]
    )
    first, second = result["cases"]
    assert first["events"] == ["evt_00001", "evt_00003"]
    assert first["needs_human_review"] and not second["needs_human_review"]


def test_scoring_grows_with_the_data_and_not_its_square(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0
    score = linker._score

    def counted(*args: Any) -> float:
        nonlocal calls
        calls += 1
        return score(*args)

    monkeypatch.setattr(linker, "_score", counted)

    def scored(days: int) -> int:
        nonlocal calls
        calls = 0
        rows = []
        for i in range(days * 4):
            common = {"producer_id": "A", "batch_id": "B"}
            rows.append(event(2 * i, minutes=i * 360, policy_id=f"P{i}", **common))
            rows.append(event(2 * i + 1, minutes=i * 360 + 1, **common))
        assert len(link(rows)["cases"]) == days * 4
        return calls

    assert scored(200) < 2.2 * scored(100)
    # Cases of other producers in a shared batch are not scored at all.
    calls = 0
    rows = [
        event(i, minutes=i % 500, producer_id=f"A{i % 500}", batch_id="B", **key)
        for i in range(1000)
        for key in [{"policy_id": f"P{i}"} if i < 500 else {}]
    ]
    link(rows)
    assert calls == 500


def ambiguous() -> list[dict[str, Any]]:
    return [
        event(1, policy_id="P1", producer_id="A", batch_id="B"),
        event(2, minutes=10, policy_id="P2", producer_id="A", batch_id="B"),
        event(3, "finance_reviewer", 5, producer_id="A", batch_id="B"),
    ]


def test_resolutions_are_applied_before_inference(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    events = write_lines(tmp_path / "events.jsonl", ambiguous())
    chosen = write_lines(
        tmp_path / "resolutions.jsonl",
        [
            {"event_id": "evt_00003", "case_id": "CASE-P2"},
            {"event_id": "evt_00001", "case_id": "CASE-P1"},  # Already so.
            {"event_id": "evt_99999", "case_id": "CASE-P1"},
        ],
    )
    output = tmp_path / "linked.json"
    assert main(["link", events, "-o", str(output), "--resolutions", chosen]) == 0
    assert "1 resolutions name events that are not in" in capsys.readouterr().out
    result = json.loads(output.read_text())
    assert result["flagged_ambiguous_events"] == []
    case = result["cases"][1]
    assert case["events"] == ["evt_00003", "evt_00002"]
    assert case["details"]["steps"][0]["link_basis"] == "human_resolution"
    assert not case["needs_human_review"]
    assert main(["link", events, "-o", chosen, "--resolutions", chosen]) == 2


def test_a_resolution_is_not_evidence_for_other_events() -> None:
    rows = [
        event(1, policy_id="P1"),
        event(2, minutes=5, producer_id="A", batch_id="B"),
        event(3, minutes=6, producer_id="A", batch_id="B"),
    ]
    events = parse_events(("row", row) for row in rows)
    result = link_events(events, resolutions={"evt_00002": "CASE-P1"})
    assert result["cases"][0]["events"] == ["evt_00001", "evt_00002"]
    assert result["flagged_ambiguous_events"][0]["reason"] == "no_matching_case"


@pytest.mark.parametrize(
    ("event_id", "case_id", "message"),
    [
        ("evt_00003", "CASE-P9", "there is no case CASE-P9"),
        ("evt_00001", "CASE-P2", "its policy_id names CASE-P1, not CASE-P2"),
        ("evt_00004", "CASE-P1", "the event has invalid_timestamp"),
    ],
)
def test_resolutions_that_cannot_hold_are_refused(
    event_id: str, case_id: str, message: str
) -> None:
    rows = [*ambiguous(), {**event(4, producer_id="A"), "timestamp": "today"}]
    events = parse_events(("row", row) for row in rows)
    with pytest.raises(InputError, match=message):
        link_events(events, resolutions={event_id: case_id})


def test_resolutions_file_is_strict() -> None:
    row = {"event_id": "e", "case_id": "c"}
    assert parse_resolutions([("1", row), ("2", row)]) == {"e": "c"}
    for bad in ({**row, "case_id": "d"}, {"event_id": "e"}, {**row, "case_id": 1}, []):
        with pytest.raises(InputError, match="^2: "):
            parse_resolutions([("1", row), ("2", bad)])


def test_link_sets_malformed_lines_aside(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path, output = tmp_path / "events.jsonl", tmp_path / "linked.json"
    good = json.dumps(event(1, policy_id="P1"))
    # The last line is cut in the middle of a two-byte character.
    path.write_bytes(f'not json\n{good}\n{{"role": "\u00e9'.encode()[:-1])
    assert main(["link", str(path), "-o", str(output)]) == 0
    assert "Set aside 2 lines" in capsys.readouterr().out
    result = json.loads(output.read_text())
    assert result["malformed_line_count"] == 2
    assert [c["events"] for c in result["cases"]] == [["evt_00001"]]
    flagged = result["flagged_ambiguous_events"]
    assert [(f["event_id"], f["reason"]) for f in flagged] == [
        ("line 1", "malformed_json"),
        ("line 3", "malformed_json"),
    ]
    assert "malformed_json" in render_html(build_operational_graph(result), result)
    # A file with no readable line is the wrong file, not a damaged one.
    path.write_text("not json\n")
    assert main(["link", str(path), "-o", str(output)]) == 2
