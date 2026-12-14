"""OpenAdapt launcher and compatibility meta-package.

``openadapt-kernel`` (``openadapt kernel ...``) is the minimal commit-boundary
and shadow-to-autopilot runtime, an optional alpha extra
(``pip install 'openadapt[kernel]'``). ``openadapt-flow`` ships in
the base install for backward-compatible workflow compilation, replay, and
receipt verification (``openadapt flow ...``). The lazy exports below preserve
compatibility with optional supporting and research packages:

    pip install openadapt              # launcher + openadapt-flow
    pip install openadapt[capture]     # native capture
    pip install openadapt[privacy]     # privacy scrubbing
    pip install openadapt[kernel]      # commit-boundary runtime (alpha)
    pip install openadapt[ml,evals]    # research toolkits
"""

# Single source of truth: derived from installed distribution metadata
# (see openadapt/version.py) so it never drifts from pyproject.toml.
from openadapt.version import __version__  # noqa: E402,F401

# Lazy imports to avoid pulling in heavy dependencies unless needed


def __getattr__(name: str):
    """Lazy import handler for optional packages."""
    # Capture package
    if name in (
        "Capture",
        "CaptureSession",
        "Recorder",
        "Action",
        "EventType",
        "MouseButton",
    ):
        from openadapt_capture import (  # noqa: F401
            Action,
            Capture,
            CaptureSession,
            EventType,
            MouseButton,
            Recorder,
        )

        return locals()[name]

    # Evals package
    if name in (
        "BenchmarkAdapter",
        "BenchmarkTask",
        "ApiAgent",
        "evaluate_agent_on_benchmark",
    ):
        from openadapt_evals import (  # noqa: F401
            ApiAgent,
            BenchmarkAdapter,
            BenchmarkTask,
            evaluate_agent_on_benchmark,
        )

        return locals()[name]

    # Viewer package
    if name in ("PageBuilder", "HTMLBuilder"):
        from openadapt_viewer import HTMLBuilder, PageBuilder  # noqa: F401

        return locals()[name]

    # ML package (heavy - only import if explicitly requested)
    if name == "QwenVLAdapter":
        from openadapt_ml.models.qwen_vl import QwenVLAdapter  # noqa: F401

        return QwenVLAdapter

    # Grounding package (optional)
    if name in ("ElementLocator", "OmniParserClient"):
        try:
            from openadapt_grounding import (  # noqa: F401
                ElementLocator,
                OmniParserClient,
            )

            return locals()[name]
        except ImportError:
            raise ImportError(
                f"{name} requires openadapt-grounding. "
                "Install with: pip install openadapt[grounding]"
            )

    # Retrieval package (optional)
    if name == "MultimodalDemoRetriever":
        try:
            from openadapt_retrieval import MultimodalDemoRetriever  # noqa: F401

            return MultimodalDemoRetriever
        except ImportError:
            raise ImportError(
                f"{name} requires openadapt-retrieval. "
                "Install with: pip install openadapt[retrieval]"
            )

    # Kernel runtime (canonical commit-boundary and shadow-to-autopilot kernel)
    if name in (
        "CommitInterceptor",
        "ObligationLedger",
        "PortalPack",
        "ShadowObserver",
        "run_portal_pack",
    ):
        try:
            from openadapt_kernel import (  # noqa: F401
                CommitInterceptor,
                ObligationLedger,
                PortalPack,
                ShadowObserver,
                run_portal_pack,
            )

            return locals()[name]
        except ImportError:
            raise ImportError(
                f"{name} requires openadapt-kernel, an optional alpha extra. "
                "Install with: pip install 'openadapt[kernel]'"
            )

    # Lightweight 2-line Python SDK wrapper (stdlib-only at import time)
    if name in (
        "wrap",
        "WrapResult",
        "WrapReceipt",
        "WrapError",
        "WrapBlockedError",
        "WrapVerificationError",
        "WrapLedger",
        "WrapOutcome",
        "WrapReceiptCheck",
        "WrapCapabilities",
        "WrapOptionError",
        "check_wrap_receipt",
        "verify_wrap_receipt",
    ):
        from openadapt.wrap_contract import (  # noqa: F401
            WrapCapabilities,
            WrapOptionError,
        )
        from openadapt.wrap_sdk import (  # noqa: F401
            WrapBlockedError,
            WrapError,
            WrapLedger,
            WrapOutcome,
            WrapReceipt,
            WrapReceiptCheck,
            WrapResult,
            WrapVerificationError,
            check_wrap_receipt,
            verify_wrap_receipt,
            wrap,
        )

        return locals()[name]

    # Offline reviewer copy of a receipt (stdlib-only at import time)
    if name in (
        "ReviewerExport",
        "ReviewerExportCheck",
        "ReviewerExportError",
        "check_reviewer_export",
        "export_reviewer_summary",
        "verify_reviewer_export",
    ):
        from openadapt.reviewer_export import (  # noqa: F401
            ReviewerExport,
            ReviewerExportCheck,
            ReviewerExportError,
            check_reviewer_export,
            export_reviewer_summary,
            verify_reviewer_export,
        )

        return locals()[name]

    # Unified SimplexTransducer runtime (stdlib-only at import time)
    if name in (
        "AppCartridge",
        "AtomicCartridgeStore",
        "DecisionRequest",
        "DecisionResponse",
        "EpisodeState",
        "Obligation",
        "ObligationKind",
        "OpaqueCredentialVault",
        "SagaState",
        "SimplexTransducer",
        "SpanAnchor",
        "SupervisorConfig",
        "TransducerAction",
        "TransducerReceipt",
        "TrustLevel",
        "WriteAheadSagaLog",
    ):
        from openadapt.simplex_transducer import (  # noqa: F401
            AppCartridge,
            AtomicCartridgeStore,
            DecisionRequest,
            DecisionResponse,
            EpisodeState,
            Obligation,
            ObligationKind,
            OpaqueCredentialVault,
            SagaState,
            SimplexTransducer,
            SpanAnchor,
            SupervisorConfig,
            TransducerAction,
            TransducerReceipt,
            TrustLevel,
            WriteAheadSagaLog,
        )

        return locals()[name]

    # Concurrent-worker lease and settle primitives (stdlib-only at import time)
    if name in (
        "BoundedSettleAndReconcile",
        "SettleOutcome",
        "SharedWorkLease",
    ):
        from openadapt.transducer_concurrency import (  # noqa: F401
            BoundedSettleAndReconcile,
            SettleOutcome,
            SharedWorkLease,
        )

        return locals()[name]

    # Run 1 with an agent, Run 2..N replayed with none (stdlib-only at import)
    if name in (
        "AutoCompiler",
        "AutoRunOutcome",
        "AutoRunResult",
        "PlaywrightDriver",
        "StagedCard",
    ):
        from openadapt.auto_compile import (  # noqa: F401
            AutoCompiler,
            AutoRunOutcome,
            AutoRunResult,
            PlaywrightDriver,
            StagedCard,
        )

        return locals()[name]

    # Demo library lives in openadapt-evals
    if name == "DemoLibrary":
        try:
            from openadapt_evals import DemoLibrary  # noqa: F401

            return DemoLibrary
        except ImportError:
            raise ImportError(
                f"{name} requires openadapt-evals. "
                "Install with: pip install openadapt[evals]"
            )

    raise AttributeError(f"module 'openadapt' has no attribute '{name}'")


__all__ = [
    "__version__",
    # 2-line Python SDK wrapper
    "wrap",
    "WrapResult",
    "WrapReceipt",
    "WrapError",
    "WrapBlockedError",
    "WrapVerificationError",
    "WrapLedger",
    "WrapOutcome",
    "WrapReceiptCheck",
    "WrapCapabilities",
    "WrapOptionError",
    "check_wrap_receipt",
    "verify_wrap_receipt",
    # Offline reviewer copy of a receipt
    "ReviewerExport",
    "ReviewerExportCheck",
    "ReviewerExportError",
    "check_reviewer_export",
    "export_reviewer_summary",
    "verify_reviewer_export",
    # Unified SimplexTransducer runtime
    "AppCartridge",
    "AtomicCartridgeStore",
    "DecisionRequest",
    "DecisionResponse",
    "EpisodeState",
    "Obligation",
    "ObligationKind",
    "OpaqueCredentialVault",
    "SagaState",
    "SimplexTransducer",
    "SpanAnchor",
    "SupervisorConfig",
    "TransducerAction",
    "TransducerReceipt",
    "TrustLevel",
    "WriteAheadSagaLog",
    # Concurrent-worker lease and settle primitives
    "BoundedSettleAndReconcile",
    "SettleOutcome",
    "SharedWorkLease",
    # Run 1 with an agent, Run 2..N with none
    "AutoCompiler",
    "AutoRunOutcome",
    "AutoRunResult",
    "PlaywrightDriver",
    "StagedCard",
    # From kernel (canonical runtime)
    "CommitInterceptor",
    "ObligationLedger",
    "PortalPack",
    "ShadowObserver",
    "run_portal_pack",
    # From capture
    "Capture",
    "CaptureSession",
    "Recorder",
    "Action",
    "EventType",
    "MouseButton",
    # From evals
    "BenchmarkAdapter",
    "BenchmarkTask",
    "ApiAgent",
    "evaluate_agent_on_benchmark",
    # From viewer
    "PageBuilder",
    "HTMLBuilder",
    # From ml
    "QwenVLAdapter",
    # From grounding (optional)
    "ElementLocator",
    "OmniParserClient",
    # From retrieval (optional)
    "MultimodalDemoRetriever",
    # From evals
    "DemoLibrary",
]


def __dir__() -> list[str]:
    """List the lazy exports too, so ``dir(openadapt)`` and IDEs show ``wrap``."""
    return sorted(set(globals()) | set(__all__))
