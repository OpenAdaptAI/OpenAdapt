"""Summarize linked cases as a graph, and write it in several open formats.

``details`` on a case is optional. Without it the graph has no apps, steps,
amounts or labor estimates, and automation ranking falls back to how often each
handoff happens.

``to_jsonld``, ``to_graphml`` and ``to_cypher`` write the same nodes and edges.
They hold roles, apps, rules, steps, workflows and counts, but no case identifiers.
"""

from __future__ import annotations

import json
import math
import re
import xml.etree.ElementTree as ElementTree
from collections import Counter, defaultdict
from importlib.resources import files
from typing import Any, NamedTuple
from urllib.parse import quote

from .discover import (
    DEFAULT_IDLE_CAP_MINUTES,
    LABOR_METHOD,
    Labor,
    amount_at_risk,
    case_list,
    discover_workflows,
    estimate_labor,
    minutes,
)
from .io import SCHEMA_VERSION, InputError, utc_now

TOP_SHARE = 0.20


def _exception_type(item: Any) -> str:
    return str(item.get("type", "unspecified")) if isinstance(item, dict) else str(item)


def _rank(
    cases: list[dict[str, Any]], has_steps: bool, labor: Labor
) -> tuple[list[str], list[dict[str, Any]]]:
    """Rank steps, or handoffs, by the mean of the factors the data supports.

    The factors are frequency, estimated labor, the amount in the cases touched
    (each as a share of the largest), and the share of cases with no exception.
    The last one favors routine work, because exceptions still need a person.
    """
    counts: Counter[tuple[str, ...]] = Counter()
    case_ids: defaultdict[tuple[str, ...], set[str]] = defaultdict(set)
    seconds: defaultdict[tuple[str, ...], list[float | None]] = defaultdict(list)
    capped: Counter[tuple[str, ...]] = Counter()
    amounts = {case["case_id"]: amount_at_risk(case) for case in cases}
    troubled = {case["case_id"] for case in cases if case["exceptions"]}
    for case in cases:
        keys: list[tuple[str, ...]]
        if has_steps:
            keys = [
                (step["role"], step["app_name"], step["action_type"])
                for step in (case.get("details") or {}).get("steps", [])
            ]
        else:
            keys = [(h["from_role"], h["to_role"]) for h in case["handoffs"]]
        for key in keys:
            counts[key] += 1
            case_ids[key].add(case["case_id"])
        for number, (key, value) in enumerate(zip(keys, labor.of_case(case))):
            seconds[key].append(value)
            capped[key] += (case["case_id"], number) in labor.capped
    risk = {
        key: sum(amounts[case_id] for case_id in ids) for key, ids in case_ids.items()
    }
    work = {key: minutes(seconds[key]) for key in counts}
    factors: dict[str, dict[tuple[str, ...], float]] = {}
    for name, sizes in (
        ("frequency", dict(counts)),
        ("estimated_labor", {key: value or 0.0 for key, value in work.items()}),
        ("amount_at_risk", risk),
    ):
        if largest := max(sizes.values(), default=0):
            factors[name] = {key: size / largest for key, size in sizes.items()}
    exception_rate = {
        key: len(ids & troubled) / len(ids) for key, ids in case_ids.items()
    }
    if has_steps and any(exception_rate.values()):
        factors["share_without_exceptions"] = {
            key: 1 - rate for key, rate in exception_rate.items()
        }
    names = (
        ("role", "app_name", "action_type") if has_steps else ("from_role", "to_role")
    )
    rows: list[dict[str, Any]] = []
    for key, count in counts.items():
        measured = sum(value is not None for value in seconds[key])
        total = work[key]
        rows.append(
            {
                **dict(zip(names, key)),
                "event_count": count,
                "case_count": len(case_ids[key]),
                "amount_at_risk_cents": risk[key],
                "exception_case_count": len(case_ids[key] & troubled),
                "exception_rate": round(exception_rate[key], 4),
                "estimated_labor_minutes": total,
                "labor_minutes_per_event": None
                if total is None
                else round(total / measured, 2),
                "labor_measured_events": measured,
                "labor_capped_events": capped[key],
                "score": round(
                    sum(factor[key] for factor in factors.values()) / len(factors), 4
                ),
            }
        )
    rows.sort(key=lambda row: (-row["score"], *(row[name] for name in names)))
    top = math.ceil(len(rows) * TOP_SHARE)
    return list(factors), [
        {"rank": number, "top_20_percent": number <= top, **row}
        for number, row in enumerate(rows, start=1)
    ]


def build_operational_graph(
    document: Any,
    generated_at: str | None = None,
    idle_cap_minutes: float = DEFAULT_IDLE_CAP_MINUTES,
) -> dict[str, Any]:
    """Build the ``operational_graph.json`` document from linked cases."""
    cases = case_list(document)
    try:
        return _build(cases, document, generated_at or utc_now(), idle_cap_minutes)
    except InputError:
        raise
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise InputError([f"linked cases: unexpected structure: {exc!r}"]) from exc


def _build(
    cases: list[dict[str, Any]],
    document: Any,
    generated_at: str,
    idle_cap_minutes: float,
) -> dict[str, Any]:
    labor = estimate_labor(cases, idle_cap_minutes)
    role_cases: Counter[str] = Counter()
    role_events: Counter[str] = Counter()
    role_apps: defaultdict[str, set[str]] = defaultdict(set)
    app_events: Counter[str] = Counter()
    app_cases: Counter[str] = Counter()
    rule_cases: Counter[str] = Counter()
    rule_amounts: Counter[str] = Counter()
    rule_markets: defaultdict[str, set[str]] = defaultdict(set)
    handoffs: Counter[tuple[str, str, str]] = Counter()
    exceptions: defaultdict[str, list[str]] = defaultdict(list)
    positions: defaultdict[str, list[float]] = defaultdict(list)
    has_steps = any((case.get("details") or {}).get("steps") for case in cases)
    for case in cases:
        details = case.get("details") or {}
        roles = case["roles_involved"]
        for index, role in enumerate(roles):
            role_cases[role] += 1
            positions[role].append(index / max(len(roles) - 1, 1))
        for step in details.get("steps", []):
            role_events[step["role"]] += 1
            if step["app_name"]:
                role_apps[step["role"]].add(step["app_name"])
                app_events[step["app_name"]] += 1
        for app in {
            step["app_name"] for step in details.get("steps", []) if step["app_name"]
        }:
            app_cases[app] += 1
        for rule in dict.fromkeys(case["observed_rules"]):
            rule_cases[rule] += 1
            rule_amounts[rule] += int(details.get("amount_at_risk_cents", 0))
        for item in details.get("observed_rule_markets", []):
            rule_markets[item["rule_id"]].add(item["market"])
        for handoff in case["handoffs"]:
            handoffs[
                handoff["from_role"], handoff["to_role"], handoff["shared_key"]
            ] += 1
        for item in case["exceptions"]:
            exceptions[_exception_type(item)].append(case["case_id"])
    has_amounts = any(
        (case.get("details") or {}).get("amount_at_risk_cents") for case in cases
    )
    factors, ranked = _rank(cases, has_steps, labor)
    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at": generated_at,
        "totals": {
            "cases": len(cases),
            "events": sum(len(case["events"]) for case in cases),
            "cases_needing_review": sum(
                bool(case.get("needs_human_review")) for case in cases
            ),
            "flagged_events": len(document.get("flagged_ambiguous_events") or []),
            "estimated_labor_minutes": minutes(labor.seconds.values()),
        },
        # Ordered by the average place each role takes in a case.
        "roles": [
            {
                "role": role,
                "case_count": role_cases[role],
                "event_count": role_events[role] if has_steps else None,
                "apps": sorted(role_apps[role]),
            }
            for role in sorted(
                role_cases, key=lambda r: (sum(positions[r]) / len(positions[r]), r)
            )
        ],
        "apps": [
            {"app_name": app, "event_count": count, "case_count": app_cases[app]}
            for app, count in sorted(
                app_events.items(), key=lambda item: (-item[1], item[0])
            )
        ],
        "rules": [
            {
                "rule_id": rule,
                "markets": sorted(rule_markets[rule]),
                "case_count": count,
                "amount_at_risk_cents": rule_amounts[rule],
            }
            for rule, count in sorted(
                rule_cases.items(), key=lambda item: (-item[1], item[0])
            )
        ],
        "handoffs": [
            {"from_role": source, "to_role": target, "shared_key": key, "count": count}
            for (source, target, key), count in sorted(
                handoffs.items(), key=lambda item: (-item[1], item[0])
            )
        ],
        "exceptions": [
            {"type": kind, "count": len(ids), "case_ids": sorted(set(ids))}
            for kind, ids in sorted(
                exceptions.items(), key=lambda item: (-len(item[1]), item[0])
            )
        ],
        "automation_ranking": {
            "unit": "step" if has_steps else "handoff",
            # Whether amounts counted. "factors" lists everything that did.
            "basis": "frequency_and_amount" if has_amounts else "frequency_only",
            "factors": factors,
            "items": ranked,
        },
        "workflows": discover_workflows(cases, labor),
        "labor_estimate": {
            "method": LABOR_METHOD,
            "idle_cap_minutes": idle_cap_minutes,
            "steps_at_cap": len(labor.capped),
            "steps_by_basis": {
                name: labor.bases[name]
                for name in ("session_gap", "case_gap", "not_measured")
            },
        },
    }


class _Node(NamedTuple):
    id: str
    kind: str
    properties: dict[str, Any]


class _Edge(NamedTuple):
    id: str
    kind: str
    source: str
    target: str
    properties: dict[str, Any]


def _node_id(kind: str, *parts: str) -> str:
    """A URN that is unique for the parts and safe to use in every format."""
    escaped = (quote(part, safe="", errors="replace") for part in parts)
    return f"urn:openadapt:parity:{kind}:{'/'.join(escaped)}"


def _property_graph(graph: dict[str, Any]) -> tuple[list[_Node], list[_Edge]]:
    nodes: dict[str, _Node] = {}
    edges: list[_Edge] = []

    def node(kind: str, *parts: str, **properties: Any) -> str:
        name = _node_id(kind.lower(), *parts)
        old = nodes.get(name)
        nodes[name] = _Node(
            name, kind, {**(old.properties if old else {}), **properties}
        )
        return name

    def edge(
        kind: str, source: str, target: str, key: str = "", **properties: Any
    ) -> None:
        name = _node_id("edge", kind, source, target, key)
        edges.append(_Edge(name, kind, source, target, properties))

    def step(role: str, app: str, action: str, **properties: Any) -> str:
        names = {"role": role, "app_name": app, "action_type": action}
        label = " / ".join(filter(None, (role, app, action)))
        return node("Step", role, app, action, name=label, **names, **properties)

    for row in graph["roles"]:
        node(
            "Role",
            row["role"],
            name=row["role"],
            case_count=row["case_count"],
            event_count=row["event_count"],
        )
    for row in graph["apps"]:
        node(
            "App",
            row["app_name"],
            name=row["app_name"],
            case_count=row["case_count"],
            event_count=row["event_count"],
        )
    for row in graph["rules"]:
        node(
            "Rule",
            row["rule_id"],
            name=row["rule_id"],
            markets=row["markets"],
            case_count=row["case_count"],
            amount_at_risk_cents=row["amount_at_risk_cents"],
        )
    exceptions_by_case: defaultdict[str, set[str]] = defaultdict(set)
    for row in graph["exceptions"]:
        kind = node("ExceptionType", row["type"], name=row["type"], count=row["count"])
        for case_id in row["case_ids"]:
            exceptions_by_case[case_id].add(kind)
    if graph["automation_ranking"]["unit"] == "step":
        for row in graph["automation_ranking"]["items"]:
            step(
                row["role"],
                row["app_name"],
                row["action_type"],
                automation_rank=row["rank"],
                automation_score=row["score"],
                event_count=row["event_count"],
                case_count=row["case_count"],
                exception_rate=row["exception_rate"],
                amount_at_risk_cents=row["amount_at_risk_cents"],
                estimated_labor_minutes=row["estimated_labor_minutes"],
            )
    summary = (
        "case_count",
        "event_count",
        "exception_rate",
        "amount_at_risk_cents",
        "estimated_labor_minutes",
        "median_labor_minutes_per_case",
    )
    for row in graph["workflows"]:
        name = row["workflow_id"]
        workflow = node(
            "Workflow",
            name,
            name=name,
            role_sequence=row["role_sequence"],
            **{key: row[key] for key in summary},
        )
        for item in row["variants"]:
            name = item["variant_id"]
            variant = node(
                "Variant",
                name,
                name=name,
                variant_kind=item["kind"],
                share_of_cases=item["share_of_cases"],
                role_sequence=item["role_sequence"],
                **{key: item[key] for key in summary},
            )
            edge("HAS_VARIANT", workflow, variant)
            for position, part in enumerate(item["steps"], start=1):
                target = step(part["role"], part["app_name"], part["action_type"])
                edge("HAS_STEP", variant, target, str(position), position=position)
            met = Counter(e for c in item["case_ids"] for e in exceptions_by_case[c])
            for kind, count in sorted(met.items()):
                edge("RECORDED_EXCEPTION", variant, kind, case_count=count)
    for item in [n for n in nodes.values() if n.kind == "Step"]:
        role, app = item.properties["role"], item.properties["app_name"]
        edge("PERFORMS", _node_id("role", role), item.id)
        if app:
            edge("USES_APP", item.id, _node_id("app", app))
    for row in graph["handoffs"]:
        edge(
            "HANDS_OFF_TO",
            _node_id("role", row["from_role"]),
            _node_id("role", row["to_role"]),
            row["shared_key"],
            shared_key=row["shared_key"],
            count=row["count"],
        )
    return [
        n._replace(properties={k: v for k, v in n.properties.items() if v is not None})
        for n in nodes.values()
    ], edges


def to_jsonld(graph: dict[str, Any]) -> dict[str, Any]:
    """JSON-LD 1.1. Edges are nodes of their own, because they carry counts."""
    nodes, edges = _property_graph(graph)
    return {
        "@context": {
            "@version": 1.1,
            "@vocab": "urn:openadapt:parity:vocab:",
            "source": {"@type": "@id"},
            "target": {"@type": "@id"},
            "role_sequence": {"@container": "@list"},
        },
        "@graph": [
            *({"@id": n.id, "@type": n.kind, **n.properties} for n in nodes),
            *(
                {
                    "@id": e.id,
                    "@type": e.kind,
                    "source": e.source,
                    "target": e.target,
                    **e.properties,
                }
                for e in edges
            ),
        ],
    }


def to_graphml(graph: dict[str, Any]) -> str:
    """GraphML, as read by Gephi, yEd and NetworkX. Lists become text."""
    nodes, edges = _property_graph(graph)
    root = ElementTree.Element("graphml", xmlns="http://graphml.graphdrawing.org/xmlns")
    body = ElementTree.Element("graph", id="operations", edgedefault="directed")
    rows: list[tuple[str, dict[str, str], dict[str, Any]]] = []
    for n in nodes:
        label = n.properties["name"]
        rows.append(
            ("node", {"id": n.id}, {"kind": n.kind, "label": label, **n.properties})
        )
    for e in edges:
        ends = {"id": e.id, "source": e.source, "target": e.target}
        rows.append(("edge", ends, {"kind": e.kind, "label": e.kind, **e.properties}))
    types: dict[tuple[str, str], str] = {}
    for tag, _, properties in rows:
        for name, value in properties.items():
            kind = {int: "long", float: "double"}.get(type(value), "string")
            if types.setdefault((tag, name), kind) != kind:
                types[tag, name] = (
                    "double" if "string" not in (kind, types[tag, name]) else "string"
                )
    for (tag, name), kind in types.items():
        ElementTree.SubElement(
            root,
            "key",
            {"id": f"{tag}_{name}", "for": tag, "attr.name": name, "attr.type": kind},
        )
    root.append(body)
    for tag, attributes, properties in rows:
        element = ElementTree.SubElement(body, tag, attributes)
        for name, value in properties.items():
            data = ElementTree.SubElement(element, "data", key=f"{tag}_{name}")
            text = ", ".join(map(str, value)) if isinstance(value, list) else str(value)
            # XML 1.0 has no way to write these characters.
            data.text = re.sub(
                "[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]", "\ufffd", text
            )
    ElementTree.indent(root)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        + ElementTree.tostring(root, encoding="unicode")
        + "\n"
    )


def _cypher(value: Any) -> str:
    if isinstance(value, list):
        return "[" + ", ".join(map(_cypher, value)) + "]"
    if not isinstance(value, str):
        return json.dumps(value)
    # Cypher shares JSON's string escapes. Some versions also expand \\uXXXX before
    # they parse, so captured text must not put "u" straight after a backslash.
    parts = re.split(r"(?<=\\)(?=u)", value)
    return " + ".join(map(json.dumps, parts))


def _cypher_map(properties: dict[str, Any]) -> str:
    # Property names come from this module, never from captured text.
    return "{" + ", ".join(f"{k}: {_cypher(v)}" for k, v in properties.items()) + "}"


def to_cypher(graph: dict[str, Any]) -> str:
    """Cypher for Neo4j. Running it again updates the same nodes and edges."""
    nodes, edges = _property_graph(graph)
    lines = [
        "CREATE CONSTRAINT openadapt_parity_id IF NOT EXISTS "
        "FOR (n:ParityNode) REQUIRE n.id IS UNIQUE;"
    ]
    lines += [
        f"MERGE (n:ParityNode {{id: {_cypher(n.id)}}}) "
        f"SET n:{n.kind}, n += {_cypher_map(n.properties)};"
        for n in nodes
    ]
    lines += [
        f"MATCH (a:ParityNode {{id: {_cypher(e.source)}}}), "
        f"(b:ParityNode {{id: {_cypher(e.target)}}}) "
        f"MERGE (a)-[r:{e.kind} {{id: {_cypher(e.id)}}}]->(b) "
        f"SET r += {_cypher_map(e.properties)};"
        for e in edges
    ]
    return "\n".join(lines) + "\n"


def render_html(graph: dict[str, Any], linked_cases: Any) -> str:
    """Return one HTML page with the data, styles and script inside it."""
    template = files(__package__).joinpath("viewer.html").read_text(encoding="utf-8")
    payload = json.dumps(
        {
            "graph": graph,
            "cases": linked_cases["cases"],
            "flagged": linked_cases.get("flagged_ambiguous_events") or [],
        },
        ensure_ascii=True,
        separators=(",", ":"),
    )
    # Captured text could contain "</script>"; escaping "<" keeps it as data.
    return template.replace("__PARITY_DATA__", payload.replace("<", "\\u003c"))
