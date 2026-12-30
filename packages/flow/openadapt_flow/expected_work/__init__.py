"""Account for every piece of work that arrived, by looking at the destination.

The input is the arrival list, so work that never started is counted too.
Readers only read. See ``docs/EXPECTED_WORK.md``.
"""

from openadapt_flow.expected_work.engine import (
    assemble_report,
    build_report,
    overlay_worker_claims,
    parse_worker_claims,
    reconcile_arrivals,
)
from openadapt_flow.expected_work.models import (
    AccountedItem,
    Accounting,
    Disposition,
    SpotCheck,
    WorkAccountingReport,
    WorkerClaim,
    WorkerOverlay,
)
from openadapt_flow.expected_work.readers import (
    DestinationObservation,
    DestinationReader,
    ReadOnlyHttpReader,
    ScreenReopenReader,
    ScreenView,
    SnapshotDestinationReader,
)
from openadapt_flow.expected_work.report_html import render_html
from openadapt_flow.expected_work.spec import (
    ExpectedWorkError,
    ExpectedWorkSpec,
    load_rows,
)
from openadapt_flow.expected_work.spot_check import (
    clopper_pearson_upper,
    evaluate_spot_checks,
    finite_population_upper,
    select_spot_check_sample,
    stratified_upper,
    with_spot_checks,
)

__all__ = [
    "AccountedItem",
    "Accounting",
    "DestinationObservation",
    "DestinationReader",
    "Disposition",
    "ExpectedWorkError",
    "ExpectedWorkSpec",
    "ReadOnlyHttpReader",
    "ScreenReopenReader",
    "ScreenView",
    "SnapshotDestinationReader",
    "SpotCheck",
    "WorkAccountingReport",
    "WorkerClaim",
    "WorkerOverlay",
    "assemble_report",
    "build_report",
    "clopper_pearson_upper",
    "evaluate_spot_checks",
    "finite_population_upper",
    "load_rows",
    "overlay_worker_claims",
    "parse_worker_claims",
    "reconcile_arrivals",
    "render_html",
    "select_spot_check_sample",
    "stratified_upper",
    "with_spot_checks",
]
