"""Link work events into cases and compare old and new system outputs."""

from .discover import discover_workflows, estimate_labor
from .graph import (
    build_operational_graph,
    render_html,
    to_cypher,
    to_graphml,
    to_jsonld,
)
from .io import InputError, row_sha256
from .linker import (
    CaseKeys,
    LinkerConfig,
    choose_keys,
    link_events,
    parse_events,
    parse_resolutions,
)
from .parity import Obligation, compare, parse_catalog, parse_obligations

__version__ = "0.1.0"

__all__ = [
    "CaseKeys",
    "InputError",
    "LinkerConfig",
    "Obligation",
    "build_operational_graph",
    "choose_keys",
    "compare",
    "discover_workflows",
    "estimate_labor",
    "link_events",
    "parse_catalog",
    "parse_events",
    "parse_obligations",
    "parse_resolutions",
    "render_html",
    "row_sha256",
    "to_cypher",
    "to_graphml",
    "to_jsonld",
]
