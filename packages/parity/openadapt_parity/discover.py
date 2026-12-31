"""Find the repeated workflows in linked cases and estimate the work they take.

Nothing here needs labels. A case's path is its sequence of steps, where a step
is a role, an app and an action. Cases with the same path form a variant, and
variants that share most of their steps form a workflow.

Labor is estimated from timestamps, because capture records when each step was
saved and not how long it took. See ``estimate_labor``.
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from itertools import groupby
from statistics import median
from typing import Any

from .io import InputError
from .linker import parse_time

DEFAULT_IDLE_CAP_MINUTES = 15.0
# Two paths belong to one workflow if the longer contains this share of the shorter
# one's steps. If it also contains all of its roles, the lower share is enough.
MIN_SHARED_STEPS = 1 / 2
MIN_SHARED_STEPS_SAME_ROLES = 1 / 3

LABOR_METHOD = (
    "Each step is timed from the previous event in the same session and role, or, "
    "if there is none, from the previous step in its case. A gap longer than the "
    "cap counts as the cap, so steps at the cap are upper limits. The first step of both a session and a case is not "
    "measured. The result is an estimate, not a time study."
)

# (role, app_name, action_type)
Step = tuple[str, str, str]


@dataclass
class Labor:
    """Estimated seconds of work per step. None means not measured."""

    seconds: dict[tuple[str, int], float | None] = field(default_factory=dict)
    # How many steps were timed each way.
    bases: Counter[str] = field(default_factory=Counter)
    # Steps whose gap was longer than the cap.
    capped: set[tuple[str, int]] = field(default_factory=set)

    def of_case(self, case: dict[str, Any]) -> list[float | None]:
        steps = (case.get("details") or {}).get("steps", [])
        return [self.seconds.get((case["case_id"], n)) for n in range(len(steps))]


def case_list(document: Any) -> list[dict[str, Any]]:
    """Validate a linked-cases document and return its cases."""
    if not isinstance(document, dict) or not isinstance(document.get("cases"), list):
        raise InputError(['linked cases: expected {"cases": [...]}'])
    problems = []
    for number, case in enumerate(document["cases"]):
        if not isinstance(case, dict) or not isinstance(case.get("case_id"), str):
            problems.append(f"linked cases, case {number}: case_id must be a string")
            continue
        for key in (
            "roles_involved",
            "handoffs",
            "events",
            "observed_rules",
            "exceptions",
        ):
            if not isinstance(case.get(key), list):
                problems.append(
                    f"linked cases, {case['case_id']}: {key} must be a list"
                )
    if problems:
        raise InputError(problems)
    return list(document["cases"])


def estimate_labor(
    cases: Iterable[dict[str, Any]],
    idle_cap_minutes: float = DEFAULT_IDLE_CAP_MINUTES,
) -> Labor:
    """Estimate the working time behind each step; see ``LABOR_METHOD``."""
    if not idle_cap_minutes > 0:
        raise InputError(["the idle cap must be more than 0 minutes"])
    cap = idle_cap_minutes * 60
    labor = Labor()
    sessions: defaultdict[tuple[str, str], list[tuple[datetime, str, int]]]
    sessions = defaultdict(list)
    in_case: dict[tuple[str, int], float] = {}
    for case in cases:
        previous: datetime | None = None
        for number, step in enumerate((case.get("details") or {}).get("steps", [])):
            place = (case["case_id"], number)
            labor.seconds[place] = None
            time = parse_time(str(step.get("timestamp") or ""))
            if time is None:
                continue
            if previous is not None:
                in_case[place] = max((time - previous).total_seconds(), 0.0)
            previous = time
            if step.get("session_id"):
                sessions[step["session_id"], step["role"]].append((time, *place))
    in_session: dict[tuple[str, int], float] = {}
    for events in sessions.values():
        events.sort()
        for (before, *_), (after, case_id, number) in zip(events, events[1:]):
            in_session[case_id, number] = (after - before).total_seconds()
    for place in labor.seconds:
        for basis, gaps in (("session_gap", in_session), ("case_gap", in_case)):
            if place in gaps:
                labor.seconds[place] = min(gaps[place], cap)
                if gaps[place] > cap:
                    labor.capped.add(place)
                labor.bases[basis] += 1
                break
        else:
            labor.bases["not_measured"] += 1
    return labor


def minutes(seconds: Iterable[float | None]) -> float | None:
    """Total minutes, or None if nothing was measured."""
    measured = [value for value in seconds if value is not None]
    return round(sum(measured) / 60, 2) if measured else None


def amount_at_risk(case: dict[str, Any]) -> int:
    return int((case.get("details") or {}).get("amount_at_risk_cents", 0))


def _path(case: dict[str, Any]) -> tuple[Step, ...]:
    """The case's steps in order, with immediate repeats counted once."""
    steps = (case.get("details") or {}).get("steps")
    if steps:
        path = [(s["role"], s["app_name"], s["action_type"]) for s in steps]
    else:
        # Without step details, handoffs still give the order of the roles.
        roles = [h["from_role"] for h in case["handoffs"][:1]]
        roles += [h["to_role"] for h in case["handoffs"]]
        path = [(role, "", "") for role in roles or case["roles_involved"]]
    return tuple(step for step, _ in groupby(path))


def _shared(first: Iterable[str | Step], second: Iterable[str | Step]) -> float:
    """The share of the smaller set that the larger one contains."""
    a, b = set(first), set(second)
    return len(a & b) / max(min(len(a), len(b)), 1)


def _similarity(first: Sequence[Step], second: Sequence[Step]) -> tuple[float, float]:
    """The shares of steps and of roles that two paths have in common."""
    return _shared(first, second), _shared(
        (step[0] for step in first), (step[0] for step in second)
    )


def _same_workflow(similarity: tuple[float, float]) -> bool:
    steps, roles = similarity
    needed = MIN_SHARED_STEPS_SAME_ROLES if roles == 1 else MIN_SHARED_STEPS
    return steps >= needed


def _summary(group: list[dict[str, Any]], labor: Labor) -> dict[str, Any]:
    per_case = [minutes(labor.of_case(case)) for case in group]
    measured = [value for value in per_case if value is not None]
    troubled = sum(bool(case["exceptions"]) for case in group)
    return {
        "case_count": len(group),
        "event_count": sum(len(case["events"]) for case in group),
        "exception_case_count": troubled,
        "exception_rate": round(troubled / len(group), 4),
        "amount_at_risk_cents": sum(map(amount_at_risk, group)),
        "estimated_labor_minutes": round(sum(measured), 2) if measured else None,
        "median_labor_minutes_per_case": round(median(measured), 2)
        if measured
        else None,
    }


def _roles(path: Sequence[Step]) -> list[str]:
    return [role for role, _ in groupby(step[0] for step in path)]


def _path_id(prefix: str, path: Sequence[Step]) -> str:
    text = json.dumps(path, separators=(",", ":"))
    return f"{prefix}_{hashlib.sha256(text.encode()).hexdigest()[:10]}"


def discover_workflows(cases: Any, labor: Labor | None = None) -> list[dict[str, Any]]:
    """Group cases into workflows and their variants, most frequent first.

    ``cases`` is the linked-cases document or its list of cases. The most frequent
    variant of a workflow is its ``common_path``. Another is an
    ``exception_variant`` if most of its cases recorded an exception, and an
    ``alternate_path`` otherwise.

    IDs are hashes of paths, not ranks: a variant's of its own path, and a
    workflow's of its common path. New data changes a workflow's ID only if it
    changes which path is the common one.
    """
    cases = case_list({"cases": cases} if isinstance(cases, list) else cases)
    labor = labor or estimate_labor(cases)
    by_path: defaultdict[tuple[Step, ...], list[dict[str, Any]]] = defaultdict(list)
    for case in cases:
        by_path[_path(case)].append(case)
    # The most frequent paths found workflows; rarer ones join the closest.
    workflows: dict[tuple[Step, ...], list[tuple[Step, ...]]] = {}
    for path in sorted(by_path, key=lambda path: (-len(by_path[path]), path)):
        closest = max(workflows, key=lambda w: _similarity(path, w), default=None)
        if closest is None or not _same_workflow(_similarity(path, closest)):
            workflows[path] = [path]
        else:
            workflows[closest].append(path)
    ordered = sorted(
        workflows.values(),
        key=lambda paths: (-sum(len(by_path[p]) for p in paths), paths),
    )
    found: list[dict[str, Any]] = []
    for paths in ordered:
        workflow_id = _path_id("wf", paths[0])
        everything = [case for path in paths for case in by_path[path]]
        variants = []
        for position, path in enumerate(paths, start=1):
            group = by_path[path]
            summary = _summary(group, labor)
            kind = "common_path" if position == 1 else "alternate_path"
            if position > 1 and summary["exception_rate"] > 0.5:
                kind = "exception_variant"
            variants.append(
                {
                    "variant_id": _path_id("wfv", path),
                    "kind": kind,
                    "share_of_cases": round(len(group) / len(everything), 4),
                    "role_sequence": _roles(path),
                    "steps": [
                        {"role": role, "app_name": app, "action_type": action}
                        for role, app, action in path
                    ],
                    **summary,
                    "case_ids": sorted(case["case_id"] for case in group),
                }
            )
        found.append(
            {
                "workflow_id": workflow_id,
                "role_sequence": _roles(paths[0]),
                **_summary(everything, labor),
                "variants": variants,
            }
        )
    return found
