"""The expected-work reconciler's field judge (C1, C2, C5).

The obligations are the spec's required fields, so a field the reader left
out, an empty required set or a close value never confirms an arrival.
"""

from __future__ import annotations

from typing import Any

from openadapt_flow.expected_work.engine import judge_fields
from openadapt_flow.expected_work.spec import FieldSpec
from openadapt_flow.verdict import Status
from tests.failopen.harness import Seed, SiteSpec, key, register

_ARRIVED = {"name": "Ann Smith", "ref": "AC-1042", "total": "1250.00"}
_KINDS = {"name": "text", "ref": "code", "total": "amount"}


def _evidence(names: tuple[str, ...] = tuple(_KINDS), **seen: Any) -> dict[str, Any]:
    return {
        "specs": [{"name": n, "kind": _KINDS[n]} for n in names],
        "arrived": dict(_ARRIVED),
        "seen": {**_ARRIVED, "total": "$1,250.00", **seen},
    }


def _run(ev: dict[str, Any]) -> Any:
    specs = [FieldSpec(**s) for s in ev["specs"]]
    return judge_fields(specs, ev["arrived"], ev["seen"]).settlement


register(
    SiteSpec(
        id="expected_work.fields",
        classes="C1 C2 C5",
        target="openadapt_flow.expected_work.engine:judge_fields",
        run=_run,
        is_pass=lambda out: out.passes,
        level=lambda out: out.label(precedence=(Status.REFUTED, Status.NOT_CHECKED)),
        seeds=lambda: [
            Seed(_evidence(), True, "every field matches"),
            Seed(_evidence(names=()), False, "no required field"),
            Seed(_evidence(name="Ann Smithers"), False, "a longer name"),
            Seed(_evidence(total="1250.01"), False, "a cent more"),
        ],
        fields=key("seen"),
        values=tuple(key(n, "seen") for n in _KINDS),
    )
)
