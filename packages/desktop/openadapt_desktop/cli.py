"""CLI entry point for the OpenAdapt Desktop engine.

Provides a command-line interface for recording, scrubbing, reviewing,
and uploading captures without requiring the Tauri shell.

Usage:
    openadapt-desktop record [--quality standard] [--task "description"]
    openadapt-desktop list [--limit 10] [--status captured]
    openadapt-desktop info CAPTURE_ID
    openadapt-desktop scrub CAPTURE_ID [--level basic]
    openadapt-desktop review
    openadapt-desktop approve CAPTURE_ID
    openadapt-desktop dismiss CAPTURE_ID
    openadapt-desktop upload CAPTURE_ID --backend s3
    openadapt-desktop backends
    openadapt-desktop storage
    openadapt-desktop health
    openadapt-desktop cleanup
    openadapt-desktop config
    openadapt-desktop capabilities [--json]
    openadapt-desktop doctor
    openadapt-desktop qualify BUNDLE --recording REC [--accept] [--admit-local]
"""

from __future__ import annotations

import argparse
import os
import sys
import types
from pathlib import Path

from loguru import logger

from openadapt_desktop.config import EngineConfig


def _format_bytes(n: int) -> str:
    """Format bytes as human-readable string."""
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024  # type: ignore[assignment]
    return f"{n:.1f} PB"


def _init_engine(config: EngineConfig) -> types.SimpleNamespace:
    """Initialize engine subsystems."""
    from openadapt_desktop.audit import AuditLogger
    from openadapt_desktop.db import IndexDB
    from openadapt_desktop.private_fs import ensure_private_dir
    from openadapt_desktop.storage_manager import StorageManager

    ensure_private_dir(config.data_dir)

    audit = AuditLogger(config.audit_log_path, enabled=config.network_audit_log)
    db = IndexDB(config.data_dir / "index.db")
    db.initialize()

    storage = StorageManager(config)
    storage.initialize()
    # Share the DB instance so storage uses the same connection
    storage._db = db

    return types.SimpleNamespace(config=config, audit=audit, db=db, storage=storage)


def _create_backends(config: EngineConfig) -> list:
    """Create backend instances based on config.

    S3 is an optional customer-owned storage adapter. Hosted ingest is not a
    generic storage backend: the ``push`` command routes it through Flow's
    reviewed, exact-hash artifact contract.
    """
    backends = []

    if config.s3_bucket:
        from openadapt_desktop.backends.s3 import S3Backend

        backends.append(
            S3Backend(
                bucket=config.s3_bucket,
                region=config.s3_region,
                access_key_id=config.s3_access_key_id,
                secret_access_key=config.s3_secret_access_key,
                endpoint=config.s3_endpoint,
            )
        )
    return backends


def cmd_record(args: argparse.Namespace, engine: types.SimpleNamespace) -> None:
    """Start recording."""
    from openadapt_desktop.controller import RecordingController

    controller = RecordingController(
        captures_dir=engine.config.data_dir / "captures",
        quality=args.quality,
        storage_manager=engine.storage,
    )

    # Recover incomplete sessions
    recovered = controller.recover()
    if recovered:
        print(f"Recovered {len(recovered)} incomplete session(s)")
        from openadapt_desktop.telemetry import capture as telemetry_capture

        telemetry_capture("crash_recovered", {"count": len(recovered)})

    task = getattr(args, "task", None) or ""
    capture_id = controller.start(quality=args.quality, task_description=task)
    print(f"Recording started: {capture_id}")
    print("Press Ctrl+C to stop recording...")

    engine.audit.log("recording_started", capture_id=capture_id)

    try:
        import signal

        signal.pause()
    except (KeyboardInterrupt, AttributeError):
        pass

    metadata = controller.stop()
    print("Recording stopped.")
    print(f"  ID:       {metadata['id']}")
    print(f"  Duration: {metadata['duration']:.1f}s")
    print(f"  Events:   {metadata['event_count']}")
    print(f"  Size:     {_format_bytes(metadata['size_bytes'])}")


def cmd_list(args: argparse.Namespace, engine: types.SimpleNamespace) -> None:
    """List captures."""
    status = getattr(args, "status", None)
    captures = engine.storage.get_captures(limit=args.limit, review_status=status)
    if not captures:
        print("No captures found.")
        return

    print(f"{'ID':<12} {'Started':<22} {'Duration':<10} {'Status':<12} {'Size':<10}")
    print("-" * 66)
    for c in captures:
        dur = f"{c.get('duration_secs', 0):.0f}s" if c.get("duration_secs") else "..."
        size = _format_bytes(c.get("size_bytes", 0))
        started = c.get("started_at", "")[:19]
        print(f"{c['capture_id']:<12} {started:<22} {dur:<10} {c['review_status']:<12} {size:<10}")


def cmd_info(args: argparse.Namespace, engine: types.SimpleNamespace) -> None:
    """Show capture details."""
    cap = engine.db.get_capture(args.capture_id)
    if not cap:
        print(f"Capture not found: {args.capture_id}")
        sys.exit(1)
    for key, val in cap.items():
        print(f"  {key}: {val}")


def cmd_scrub(args: argparse.Namespace, engine: types.SimpleNamespace) -> None:
    """Scrub PII from a capture."""
    from openadapt_desktop.review import ReviewStatus, transition_status
    from openadapt_desktop.scrubber import Scrubber, ScrubbingUnavailableError, ScrubLevel

    cap = engine.db.get_capture(args.capture_id)
    if not cap:
        print(f"Capture not found: {args.capture_id}")
        sys.exit(1)

    scrubber = Scrubber(level=ScrubLevel(args.level))
    try:
        scrubbed_path = scrubber.scrub_capture(Path(cap["capture_path"]))
    except ScrubbingUnavailableError as exc:
        # Exit non-zero and leave the capture in CAPTURED: an operator script
        # must not read "scrubbed" from a scrub that never happened.
        print(f"Scrub refused: {exc}")
        sys.exit(1)

    transition_status(
        args.capture_id,
        ReviewStatus.CAPTURED,
        ReviewStatus.SCRUBBED,
        db=engine.db,
        audit=engine.audit,
    )
    engine.db.update_capture(args.capture_id, scrubbed_path=str(scrubbed_path))

    print(f"Scrubbed ({args.level}): {scrubbed_path}")


def cmd_review(args: argparse.Namespace, engine: types.SimpleNamespace) -> None:
    """List pending reviews."""
    from openadapt_desktop.review import get_pending_reviews

    pending = get_pending_reviews(engine.db)
    if not pending:
        print("No captures pending review.")
        return

    print(f"{'ID':<12} {'Status':<12} {'Started':<22}")
    print("-" * 46)
    for c in pending:
        started = c.get("started_at", "")[:19]
        print(f"{c['capture_id']:<12} {c['review_status']:<12} {started:<22}")


def cmd_approve(args: argparse.Namespace, engine: types.SimpleNamespace) -> None:
    """Approve a scrubbed capture for upload."""
    from openadapt_desktop.review import ReviewStatus, transition_status

    transition_status(
        args.capture_id,
        ReviewStatus.SCRUBBED,
        ReviewStatus.REVIEWED,
        db=engine.db,
        audit=engine.audit,
    )
    print(f"Approved: {args.capture_id}")


def cmd_dismiss(args: argparse.Namespace, engine: types.SimpleNamespace) -> None:
    """Dismiss scrubbing while keeping the raw capture local."""
    from openadapt_desktop.review import ReviewStatus, transition_status

    transition_status(
        args.capture_id,
        ReviewStatus.CAPTURED,
        ReviewStatus.DISMISSED,
        db=engine.db,
        audit=engine.audit,
    )
    print(f"Dismissed (raw data remains local and blocked from egress): {args.capture_id}")


def cmd_upload(args: argparse.Namespace, engine: types.SimpleNamespace) -> None:
    """Upload a capture to a backend."""
    if args.backend == "hosted_ingest":
        capture = engine.db.get_capture(args.capture_id)
        if capture is None:
            print(f"Capture not found: {args.capture_id}")
            sys.exit(1)
        governed_args = types.SimpleNamespace(
            path=capture["capture_path"],
            kind="recording",
            name=None,
            host=None,
            token=None,
        )
        cmd_push(governed_args, engine)
        return

    from openadapt_desktop.upload_manager import UploadManager

    backends = _create_backends(engine.config)
    manager = UploadManager(engine.config, backends, engine.db, engine.audit)

    try:
        job_id = manager.enqueue(args.capture_id, args.backend)
    except ValueError as exc:
        print(f"Upload refused: {exc}")
        sys.exit(1)
    print(f"Upload queued: job {job_id[:8]}")

    results = manager.process_queue()
    for r in results:
        if r["success"]:
            print(f"Upload complete: {r['remote_url']}")
        else:
            print(f"Upload failed: {r['error']}")


def cmd_login(args: argparse.Namespace, engine: types.SimpleNamespace) -> None:
    """Authenticate to the hosted control plane (browser PKCE or token paste)."""
    from openadapt_desktop import auth

    host = getattr(args, "host", None) or engine.config.hosted_host
    prefer = getattr(args, "provider", None)
    try:
        cred = auth.login(host=host, prefer=prefer)
    except Exception as exc:
        print(f"Login failed: {exc}")
        sys.exit(1)
    print(f"Logged in to {cred['host']} (org={cred.get('org_id') or 'unknown'}).")
    engine.audit.log("hosted_login", host=cred["host"], kind=cred["kind"])


def cmd_credential(args: argparse.Namespace, engine: types.SimpleNamespace) -> None:
    """Show the server-authoritative credential lifetime without its bearer."""
    from openadapt_desktop.auth.rotation import credential_status, expiry_warning

    host = getattr(args, "host", None) or engine.config.hosted_host
    status = credential_status(host)
    if status is None:
        print("Credential status is unavailable. Sign in again if Cloud rejects requests.")
        return
    warning = expiry_warning(status)
    if warning:
        print(warning)
        return
    days = status.get("expires_in_days")
    if isinstance(days, int):
        print(f"This connection expires in {days} days. OpenAdapt warns at 14 days.")
    else:
        print("This connection has no server-reported expiry date.")


def cmd_rotate(args: argparse.Namespace, engine: types.SimpleNamespace) -> None:
    """Renew the stored Cloud credential through the seven-day overlap."""
    from openadapt_desktop.auth.rotation import RotationError, rotate_credential

    host = getattr(args, "host", None) or engine.config.hosted_host
    try:
        credential = rotate_credential(host)
    except RotationError as exc:
        print(f"Credential renewal failed: {exc}")
        sys.exit(1)
    print(
        "Credential renewed. The old credential remains valid for at most "
        "seven days while this computer uses the replacement."
    )
    engine.audit.log("hosted_credential_rotated", host=credential["host"])


def cmd_push(args: argparse.Namespace, engine: types.SimpleNamespace) -> None:
    """Use Flow to review and push an exact sanitized artifact."""
    from openadapt_desktop import hosted

    host = getattr(args, "host", None) or engine.config.hosted_host
    path = Path(args.path) if getattr(args, "path", None) else None
    recordings_dir = engine.config.data_dir / "recordings"
    try:
        result = hosted.push(
            path,
            kind=args.kind,
            name=getattr(args, "name", None),
            host=host,
            token=getattr(args, "token", None),
            recordings_dir=recordings_dir,
        )
    except FileNotFoundError as exc:
        print(f"Nothing to push: {exc}")
        sys.exit(1)

    if result.get("pending_review"):
        print(f"Sanitized derivative created: {result['sanitized_path']}")
        print("Upload paused. Review and approve the derivative, then push that path.")
        print(result["review_command"])
        engine.audit.log(
            "hosted_push_paused_for_review",
            kind=args.kind,
            sanitized_path=result["sanitized_path"],
        )
    elif result["success"]:
        print(f"Pushed. Workflow: {result['workflow_id']}")
        if result["dashboard_url"]:
            print(f"  {result['dashboard_url']}")
        engine.audit.log("hosted_push", workflow_id=result["workflow_id"], kind=args.kind)
    else:
        print(f"Push failed: {result['error']}")
        sys.exit(1)


def cmd_compile(args: argparse.Namespace, engine: types.SimpleNamespace) -> None:
    """Compile a flow recording directory into a bundle (delegates to openadapt-flow)."""
    from openadapt_desktop.flow_bridge import FlowBridge, FlowNotAvailableError

    default_out = engine.config.data_dir / "bundles" / Path(args.recording).name
    out = Path(args.out) if getattr(args, "out", None) else default_out
    try:
        result = FlowBridge().compile(Path(args.recording), out)
    except FlowNotAvailableError as exc:
        print(str(exc))
        sys.exit(1)
    if result.ok and not any(
        (out / name).is_file() for name in ("workflow.json", "workflow.json.enc")
    ):
        # Flow exited 0 but wrote no program: never report that as compiled.
        print(f"Compile failed: openadapt-flow exited without writing a bundle to {out}")
        sys.exit(1)
    print("Compiled." if result.ok else f"Compile failed:\n{result.stderr}")
    if not result.ok:
        sys.exit(result.returncode or 1)
    print(f"  Bundle: {out}")


def cmd_qualify(args: argparse.Namespace, engine: types.SimpleNamespace) -> None:
    """Fill production-shaped pins from a recording. Missing pins HALT."""

    from openadapt_desktop.flow_bridge import FlowBridge, FlowNotAvailableError

    bundle = Path(args.bundle)
    recording = Path(args.recording)
    try:
        if args.accept:
            result = FlowBridge().qualify_from_demo(
                bundle,
                recording,
                policy_pack=args.policy_pack,
                admit_local=args.admit_local,
            )
        else:
            result = FlowBridge().qualify_propose(
                bundle,
                recording,
                policy_pack=args.policy_pack,
            )
    except FlowNotAvailableError as exc:
        print(str(exc))
        sys.exit(1)
    text = (result.stdout or result.stderr or "").strip()
    if text:
        print(text)
    if not result.ok:
        sys.exit(result.returncode or 1)


def cmd_replay(args: argparse.Namespace, engine: types.SimpleNamespace) -> None:
    """Replay a bundle locally (delegates to openadapt-flow)."""
    from openadapt_desktop.flow_bridge import FlowBridge, FlowNotAvailableError

    out = Path(args.out) if getattr(args, "out", None) else None
    try:
        result = FlowBridge().replay(Path(args.bundle), out_dir=out, url=getattr(args, "url", None))
    except FlowNotAvailableError as exc:
        print(str(exc))
        sys.exit(1)
    print(result.stdout or ("Replay complete." if result.ok else result.stderr))
    if not result.ok:
        sys.exit(result.returncode or 1)


def cmd_run(args: argparse.Namespace, engine: types.SimpleNamespace) -> None:
    """Run a bundle under a deployment config (delegates to openadapt-flow)."""
    from openadapt_desktop.flow_bridge import FlowBridge, FlowNotAvailableError

    out = Path(args.out) if getattr(args, "out", None) else None
    try:
        result = FlowBridge().run(Path(args.bundle), Path(args.config), out_dir=out)
    except FlowNotAvailableError as exc:
        print(str(exc))
        sys.exit(1)
    print(result.stdout or ("Run complete." if result.ok else result.stderr))
    if not result.ok:
        sys.exit(result.returncode or 1)


def cmd_report_break(args: argparse.Namespace, engine: types.SimpleNamespace) -> None:
    """Emit a PHI-free break descriptor for a halted run to /api/runs/ingest-report."""
    from openadapt_desktop import hosted

    host = getattr(args, "host", None) or engine.config.hosted_host
    result = hosted.report_break(
        Path(args.run_dir),
        workflow_id=getattr(args, "workflow_id", None),
        host=host,
        deployment_kind=engine.config.deployment_lane,
        token=getattr(args, "token", None),
    )
    if result.get("ok"):
        print(f"Reported break: halt {result.get('halt_id')}")
        if result.get("teach_url"):
            print(f"  Teach: {host}{result['teach_url']}")
    elif result.get("local_teach"):
        print("Break kept local (PHI boundary): teach the fix locally.")
    else:
        print(f"Report failed: {result.get('error')}")
        sys.exit(1)


def cmd_backends(args: argparse.Namespace, engine: types.SimpleNamespace) -> None:
    """List available backends."""
    print("  hosted_ingest: governed Flow push (local review and exact-hash approval required)")
    backends = _create_backends(engine.config)
    for b in backends:
        print(f"  {b.name}: credentials={'valid' if b.verify_credentials() else 'invalid'}")


def cmd_storage(args: argparse.Namespace, engine: types.SimpleNamespace) -> None:
    """Show storage usage."""
    usage = engine.storage.get_storage_usage()
    print("Storage usage:")
    print(f"  Total:    {_format_bytes(usage['used_bytes'])} / {_format_bytes(usage['max_bytes'])}")
    print(f"  Hot:      {_format_bytes(usage['hot_bytes'])}")
    print(f"  Warm:     {_format_bytes(usage['warm_bytes'])}")
    print(f"  Cold:     {_format_bytes(usage['cold_bytes'])}")
    print(f"  Captures: {usage['capture_count']}")


def cmd_health(args: argparse.Namespace, engine: types.SimpleNamespace) -> None:
    """Show engine health."""
    from openadapt_desktop.monitor import HealthMonitor

    monitor = HealthMonitor(engine.config)
    health = monitor.get_health_status()
    mem = health["memory"]
    disk = health["disk"]
    print("Health status:")
    print(f"  Memory:  {mem['rss_mb']} MB (threshold: {mem['threshold_mb']} MB)")
    print(f"  Disk:    {disk['usage_percent']}% used")
    print(f"  Uptime:  {health['uptime_secs']}s")


def cmd_cleanup(args: argparse.Namespace, engine: types.SimpleNamespace) -> None:
    """Run storage cleanup."""
    actions = engine.storage.run_cleanup()
    print("Cleanup complete:")
    print(f"  Archived: {actions['archived']}")
    print(f"  Deleted:  {actions['deleted']}")
    print(f"  Freed:    {_format_bytes(actions['bytes_freed'])}")


def cmd_approver_key(args: argparse.Namespace, engine: types.SimpleNamespace) -> None:
    """Create this computer's approver key and print how to register it."""
    from openadapt_desktop.approver_key import ApproverKeyError, setup_approver_key

    labels = {"desktop": "Run it", "portal": "the paired phone (decision portal)"}
    root = None
    for route in ("desktop", "portal"):
        try:
            setup = setup_approver_key(route)
        except ApproverKeyError as exc:
            print(f"Approver key setup failed: {exc}")
            sys.exit(1)
        state = "Created" if setup.created else "Found"
        print(f"{state} the approver key for {labels[route]}: {setup.key_path}")
        print(f"  Public key: {setup.public_key}")
        principal = args.principal if route == "desktop" else None
        print(f"  Put it on the roster: {setup.register_command(principal, root=root)}")
        engine.audit.log("approver_key_setup", route=route, created=setup.created)
        if route == "desktop":
            root = setup
    print(
        "A person runs these commands (with OPENADAPT_JIT_KEY_PASSPHRASE set to "
        "the key's passphrase). Then an administrator pins the root for "
        "Desktop on this computer: `sudo openadapt-desktop approver-pin "
        f"{root.public_key if root else '<root>'}` (on Windows, from an "
        "elevated prompt, without sudo). Until then, Flow refuses answers "
        "from Desktop."
    )


def cmd_approver_pin(args: argparse.Namespace) -> int:
    """Pin (or show) the approver root in the administrator-owned anchor."""
    from openadapt_desktop.approver_anchor import (
        AnchorError,
        anchor_path,
        read_anchor,
        write_anchor,
    )

    try:
        if args.show or not args.root:
            pinned = read_anchor()
            print(f"{anchor_path()}: {pinned or 'no approver root pinned'}")
            return 0 if (pinned or args.show) else 2
        path = write_anchor(args.root)
    except AnchorError as exc:
        print(f"Approver pin refused ({exc.code}): {exc}")
        return 1
    print(f"Pinned approver root {args.root.strip().lower()} in {path}.")
    print(
        "Desktop on this computer now counts a person's answer only when it is "
        "signed by a key on the roster this root started."
    )
    return 0


def cmd_config(args: argparse.Namespace, engine: types.SimpleNamespace) -> None:
    """Show current configuration."""
    print(engine.config.model_dump_json(indent=2))


def cmd_capabilities(args: argparse.Namespace, engine: types.SimpleNamespace) -> None:
    """Report capability-aware execution-surface availability."""
    import json

    from openadapt_desktop.capabilities import capability_report

    report = capability_report()
    if getattr(args, "json", False):
        print(json.dumps(report, indent=2))
        return

    host = report["host"]
    print("Execution surface availability")
    print(f"  Host: {host['os']} {host['os_version']} ({host['arch']}), app v{host['app_version']}")
    print("=" * 72)
    for surface, cap in report["surfaces"].items():
        driver = cap.get("driver") or {}
        driver_text = ""
        if driver.get("name"):
            driver_text = f" [{driver['name']} {driver.get('version') or 'version unknown'}]"
        print(f"  {surface:<8} {cap['state']:<20}{driver_text}")
        print(f"           {cap['detail']}")
        if cap.get("remediation"):
            print(f"           Fix: {cap['remediation']}")
    print("=" * 72)


#: The distribution whose ``capture`` extra declares the producer contract
#: Desktop's native record path depends on.
FLOW_DISTRIBUTION_NAME = "openadapt-flow"
CAPTURE_DISTRIBUTION_NAME = "openadapt-capture"


def _declared_capture_floor() -> str | None:
    """Return the capture lower bound the installed Flow runtime declares.

    ``None`` when there is nothing authoritative to compare against: no Flow
    runtime, no ``packaging``, or no such requirement. Desktop never installs
    Flow's ``capture`` extra by name -- it depends on ``openadapt-capture``
    directly -- so no resolver ever compares these two numbers even though the
    frozen sidecar runs Flow's capture adapter against this exact build.
    """

    from importlib.metadata import PackageNotFoundError, distribution

    try:
        from packaging.requirements import InvalidRequirement, Requirement
    except ModuleNotFoundError:  # pragma: no cover - packaging is always present
        return None
    try:
        flow = distribution(FLOW_DISTRIBUTION_NAME)
    except PackageNotFoundError:
        return None
    for raw_requirement in flow.requires or ():
        try:
            requirement = Requirement(raw_requirement)
        except InvalidRequirement:
            continue
        if requirement.name.replace("_", "-").lower() != CAPTURE_DISTRIBUTION_NAME:
            continue
        if "capture" not in str(requirement.marker or ""):
            continue
        for specifier in requirement.specifier:
            if specifier.operator == ">=":
                return str(specifier.version)
    return None


#: Printed by ``doctor`` when the demonstrated-chord conversion actually runs.
#: The frozen smoke asserts on this exact phrase, because a version string
#: cannot tell you whether the two libraries inside a one-file binary can still
#: hand a modifier chord to one another.
CAPTURE_CHORD_VERIFIED = "converts a demonstrated chord"


def _chord_conversion_works() -> bool | None:
    """Convert one synthetic Ctrl+S through capture and Flow's adapter.

    ``None`` when there is no Flow adapter to convert into. This is the exact
    pair of hops Desktop's native record path performs after the operator stops
    recording, so running it costs microseconds here and saves discovering the
    failure at the end of a real demonstration.
    """

    try:
        from openadapt_capture.capture import Action
        from openadapt_capture.events import KeyDownEvent, KeyUpEvent
        from openadapt_capture.processing import process_events
        from openadapt_flow.adapters.capture import _flow_events
    except ImportError:
        return None

    try:
        processed = process_events(
            [
                KeyDownEvent(timestamp=1.00, key_name="ctrl"),
                KeyDownEvent(timestamp=1.05, key_char="s"),
                KeyUpEvent(timestamp=1.10, key_char="s"),
                KeyUpEvent(timestamp=1.15, key_name="ctrl"),
            ]
        )
        events = _flow_events(
            [Action(event=event, _capture=None) for event in processed],
            1.0,
            {},
            include_structural=False,
        )
    except Exception:
        return False
    return [event.get("kind") for event in events] == ["hotkey"]


def capture_contract_status(installed: str) -> tuple[bool, str]:
    """Report the installed capture against the bundled Flow's declared floor.

    The floor is the cheap signal; the conversion probe is the decisive one.
    A capture below Flow's floor imports cleanly and records cleanly, then
    refuses to convert any demonstration containing a modifier chord -- after
    the operator has already performed the whole workflow.
    """

    chord = _chord_conversion_works()
    if chord is False:
        return False, (
            f"{installed} cannot hand a demonstrated keyboard shortcut to the "
            "bundled Flow runtime; recordings containing one will fail to "
            "convert"
        )

    floor = _declared_capture_floor()
    if floor is None:
        detail = installed
    else:
        try:
            from packaging.version import InvalidVersion, Version
        except ModuleNotFoundError:  # pragma: no cover - packaging is present
            detail = installed
        else:
            try:
                satisfied = Version(installed) >= Version(floor)
            except InvalidVersion:
                return False, (
                    f"{installed} is not a readable version; the bundled Flow "
                    f"runtime requires >={floor}"
                )
            if not satisfied:
                return False, (
                    f"{installed} is below the >={floor} the bundled Flow "
                    "runtime requires; a demonstration containing a keyboard "
                    "shortcut will fail to convert"
                )
            detail = f"{installed} (satisfies bundled Flow >={floor})"

    if chord is True:
        detail = f"{detail}, {CAPTURE_CHORD_VERIFIED}"
    return True, detail


#: Doctor items a local install doesn't need: S3 storage and a Cloud sign-in.
OPTIONAL_DOCTOR_CHECKS = frozenset({"boto3 (S3 backend)", "Hosted credential"})


def _installed_version(module: types.ModuleType) -> str:
    """The installed distribution's version, falling back to ``__version__``.

    A frozen build may not carry distribution metadata, so the module
    attribute is the fallback rather than the source.
    """

    from importlib.metadata import PackageNotFoundError, version

    name = module.__name__.replace("_", "-")
    try:
        return version(name)
    except PackageNotFoundError:
        return str(getattr(module, "__version__", "installed"))


def cmd_doctor(args: argparse.Namespace, engine: types.SimpleNamespace) -> None:
    """Check system dependencies and configuration."""
    from openadapt_desktop import __version__

    checks: list[tuple[str, bool, str]] = []

    # Engine version
    checks.append(("Engine version", True, f"v{__version__}"))

    # Python version
    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    py_ok = sys.version_info >= (3, 11)
    checks.append(("Python", py_ok, py_ver if py_ok else f"{py_ver} (need >=3.11)"))

    # Data directory
    data_ok = engine.config.data_dir.exists() and os.access(engine.config.data_dir, os.W_OK)
    checks.append(("Data directory", data_ok, str(engine.config.data_dir)))

    # Database
    try:
        engine.db.conn.execute("SELECT 1").fetchone()
        checks.append(("Database (SQLite)", True, "connected"))
    except Exception as e:
        checks.append(("Database (SQLite)", False, str(e)))

    # openadapt-capture, and whether it satisfies the recording contract the
    # bundled Flow runtime declares. A capture below Flow's ``capture`` extra
    # floor imports cleanly and records cleanly, then refuses to convert any
    # demonstration containing a modifier chord -- after the operator has
    # already performed the whole workflow. Surface that here instead.
    #
    # Activate an already-provisioned vision runtime first, without
    # downloading one: capture imports NumPy at package level, and NumPy lives
    # in that verified first-use cache rather than in the MIT sidecar. Skipping
    # this made a frozen sidecar that does bundle capture report it as "not
    # installed".
    from openadapt_desktop.managed_vision import activate_provisioned_vision_runtime

    activate_provisioned_vision_runtime()
    try:
        import openadapt_capture

        ver = getattr(openadapt_capture, "__version__", "installed")
        ok, detail = capture_contract_status(ver)
        checks.append(("openadapt-capture", ok, detail))
    except ImportError as exc:
        checks.append(
            (
                "openadapt-capture",
                False,
                f"unusable: {exc} (run a record or replay once to provision the "
                "local vision runtime, or pip install openadapt-capture)",
            )
        )

    # openadapt-privacy
    try:
        import openadapt_privacy

        # The installed distribution's metadata, not the module attribute:
        # openadapt-privacy 1.0.0 still says ``__version__ = "0.1.0"``.
        checks.append(("openadapt-privacy", True, _installed_version(openadapt_privacy)))
    except ImportError:
        checks.append(("openadapt-privacy", False, "not installed (advanced scrubbing disabled)"))

    # psutil
    try:
        import psutil

        checks.append(("psutil", True, psutil.__version__))
    except ImportError:
        checks.append(("psutil", False, "not installed (health monitoring disabled)"))

    # httpx (hosted ingest / auth)
    try:
        import httpx

        checks.append(("httpx (hosted ingest)", True, httpx.__version__))
    except ImportError:
        checks.append(("httpx (hosted ingest)", False, "not installed"))

    # keyring (credential store)
    try:
        import keyring

        checks.append(
            ("keyring (credential store)", True, getattr(keyring, "__version__", "installed"))
        )
    except ImportError:
        checks.append(("keyring (credential store)", False, "not installed"))

    # openadapt-flow (the loop engine)
    from openadapt_desktop.flow_bridge import flow_available, flow_problem, flow_runtime_source

    flow_ready = flow_available()
    checks.append(
        (
            "openadapt-flow (loop engine)",
            flow_ready,
            flow_runtime_source() if flow_ready else (flow_problem() or "not found"),
        )
    )

    # boto3 (optional BYOC storage)
    try:
        import boto3

        checks.append(("boto3 (S3 backend)", True, boto3.__version__))
    except ImportError:
        checks.append(
            (
                "boto3 (S3 backend)",
                False,
                "not installed (pip install openadapt-desktop[enterprise])",
            )
        )

    # Hosted control plane
    checks.append(("Hosted host", True, engine.config.hosted_host))
    checks.append(("Deployment lane", True, engine.config.deployment_lane))

    # Hosted credential
    from openadapt_desktop.auth.store import auth_header

    logged_in = "Authorization" in auth_header(engine.config.hosted_host)
    checks.append(
        (
            "Hosted credential",
            logged_in,
            "present" if logged_in else "not logged in (run 'openadapt-desktop login')",
        )
    )

    # S3 credentials (if configured)
    if engine.config.s3_bucket:
        has_creds = bool(engine.config.s3_access_key_id and engine.config.s3_secret_access_key)
        detail = f"bucket={engine.config.s3_bucket}" if has_creds else "bucket set but keys missing"
        checks.append(("S3 credentials", has_creds, detail))

    # Print results. Optional items (S3 storage, a Cloud sign-in) are shown
    # but don't count: a fresh local install is healthy without them.
    print("OpenAdapt Doctor")
    print("=" * 60)
    required = [(name, ok) for name, ok, _ in checks if name not in OPTIONAL_DOCTOR_CHECKS]
    for name, ok, detail in checks:
        marker = "OK" if ok else ("--" if name in OPTIONAL_DOCTOR_CHECKS else "!!")
        print(f"  [{marker}] {name}: {detail}")

    print("=" * 60)
    ok_count = sum(1 for _, ok in required if ok)
    print(f"{ok_count}/{len(required)} required checks passed")
    if any(not ok and name in OPTIONAL_DOCTOR_CHECKS for name, ok, _ in checks):
        print("[--] marks an optional item that isn't set up.")


def cmd_local_models(args: argparse.Namespace, engine: object) -> None:
    """Detect local hardware and list recommended/installed local triage models."""
    import json

    from openadapt_desktop.local_models import LocalModelManager
    from openadapt_desktop.triage_service import TriageService

    data_dir = getattr(engine, "config").data_dir
    svc = TriageService(data_dir)
    mgr = LocalModelManager(data_dir, svc)
    report = mgr.detect_and_recommend()
    if getattr(args, "json", False):
        print(json.dumps(report, indent=2))
        return
    hw = report["hardware"]
    print(
        f"Host: {hw['os_name']} {hw['arch']} | "
        f"GPU: {hw['gpu_name'] or 'not detected'} ({hw['gpu_vram_gb'] or 'unknown'} GB) | "
        f"RAM: {hw['ram_total_gb'] or 'unknown'} GB | "
        f"Free disk: {hw['disk_free_gb'] or 'unknown'} GB"
    )
    print(f"Ollama reachable: {report['ollama_reachable']}")
    for rec in report["recommendations"]:
        star = "*" if rec["recommended"] else " "
        inst = " [installed]" if rec["installed"] else ""
        print(
            f" {star} {rec['name']} ({rec['ollama_tag']}, {rec['download_gb']} GB, "
            f"{rec['license']}) [{rec['fit']}]{inst}: {rec['fit_reason']}"
        )


_COMMANDS = {
    "record": cmd_record,
    "list": cmd_list,
    "info": cmd_info,
    "scrub": cmd_scrub,
    "review": cmd_review,
    "approve": cmd_approve,
    "dismiss": cmd_dismiss,
    "upload": cmd_upload,
    "login": cmd_login,
    "credential": cmd_credential,
    "rotate": cmd_rotate,
    "push": cmd_push,
    "compile": cmd_compile,
    "qualify": cmd_qualify,
    "replay": cmd_replay,
    "run": cmd_run,
    "report-break": cmd_report_break,
    "backends": cmd_backends,
    "storage": cmd_storage,
    "health": cmd_health,
    "cleanup": cmd_cleanup,
    "config": cmd_config,
    "capabilities": cmd_capabilities,
    "local-models": cmd_local_models,
    "doctor": cmd_doctor,
    "approver-key": cmd_approver_key,
}


def main(argv: list[str] | None = None) -> None:
    """CLI entry point."""
    from openadapt_desktop.private_fs import apply_private_umask

    # Before anything writes to disk: captures, run folders and the reports
    # Flow writes into them stay readable only by this account.
    apply_private_umask()
    parser = argparse.ArgumentParser(
        prog="openadapt-desktop",
        description="OpenAdapt Desktop local authoring and governed execution CLI",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    # record
    p = subparsers.add_parser("record", help="Start recording")
    p.add_argument("--quality", default="standard", choices=["low", "standard", "high", "lossless"])
    p.add_argument("--task", default=None, help="Task description")

    # list
    p = subparsers.add_parser("list", help="List captures")
    p.add_argument("--limit", type=int, default=10)
    p.add_argument("--status", default=None)

    # info
    p = subparsers.add_parser("info", help="Show capture details")
    p.add_argument("capture_id")

    # scrub
    p = subparsers.add_parser("scrub", help="Scrub PII from capture")
    p.add_argument("capture_id")
    p.add_argument("--level", default="basic", choices=["basic", "standard", "enhanced"])

    # review
    subparsers.add_parser("review", help="List pending reviews")

    # approve
    p = subparsers.add_parser("approve", help="Approve capture for upload")
    p.add_argument("capture_id")

    # dismiss
    p = subparsers.add_parser("dismiss", help="Dismiss scrubbing")
    p.add_argument("capture_id")

    # upload
    p = subparsers.add_parser("upload", help="Upload capture to a storage backend")
    p.add_argument("capture_id")
    p.add_argument("--backend", required=True, choices=["hosted_ingest", "s3"])

    # login
    p = subparsers.add_parser("login", help="Authenticate to the hosted control plane")
    p.add_argument("--host", default=None, help="Hosted base URL")
    p.add_argument(
        "--provider", default=None, choices=["paste", "browser_pkce"], help="Force an auth provider"
    )

    # credential lifetime / rotation
    p = subparsers.add_parser("credential", help="Show Cloud credential lifetime")
    p.add_argument("--host", default=None, help="Hosted base URL")
    p = subparsers.add_parser("rotate", help="Renew the stored Cloud credential")
    p.add_argument("--host", default=None, help="Hosted base URL")

    # push
    p = subparsers.add_parser("push", help="Push a recording/bundle to /api/ingest")
    p.add_argument("path", nargs="?", default=None, help="Recording/bundle dir (default: latest)")
    p.add_argument("--kind", default="recording", choices=["recording", "bundle"])
    p.add_argument("--host", default=None, help="Hosted base URL")

    # compile
    p = subparsers.add_parser("compile", help="Compile a recording into a flow bundle")
    p.add_argument("recording", help="Recording directory")
    p.add_argument("--out", default=None, help="Output bundle directory")

    p = subparsers.add_parser(
        "qualify",
        help="Fill qualification pins from the recording that produced a bundle",
    )
    p.add_argument("bundle", help="Compiled workflow bundle directory")
    p.add_argument("--recording", required=True, help="Recording directory")
    p.add_argument(
        "--policy-pack",
        choices=("community", "cloud", "regulated"),
        default="community",
    )
    p.add_argument(
        "--accept",
        action="store_true",
        help="Confirm every proposed pin. Refusing is the default HALT path.",
    )
    p.add_argument(
        "--admit-local",
        action="store_true",
        help="Sign a local-dev admission that production trust maps refuse",
    )

    # replay
    p = subparsers.add_parser("replay", help="Replay a flow bundle locally")
    p.add_argument("bundle", help="Bundle directory")
    p.add_argument("--out", default=None, help="Run output directory")
    p.add_argument("--url", default=None, help="Target URL override")

    # run
    p = subparsers.add_parser("run", help="Run a flow bundle under a deployment config")
    p.add_argument("bundle", help="Bundle directory")
    p.add_argument("--config", required=True, help="Deployment config path")
    p.add_argument("--out", default=None, help="Run output directory")

    # report-break
    p = subparsers.add_parser("report-break", help="Report a halted run to the cloud (PHI-free)")
    p.add_argument("run_dir", help="Run directory containing report.json")
    p.add_argument("--workflow-id", dest="workflow_id", default=None, help="Hosted workflow id")
    p.add_argument("--host", default=None, help="Hosted base URL")

    # backends
    subparsers.add_parser("backends", help="List available backends")

    # storage
    subparsers.add_parser("storage", help="Show storage usage")

    # health
    subparsers.add_parser("health", help="Show engine health")

    # cleanup
    subparsers.add_parser("cleanup", help="Run storage cleanup")

    # config
    subparsers.add_parser("config", help="Show configuration")

    # capabilities
    p = subparsers.add_parser(
        "capabilities",
        help="Report capability-aware execution-surface availability",
    )
    p.add_argument("--json", action="store_true", help="Emit the machine-readable report")

    # local-models
    p = subparsers.add_parser(
        "local-models",
        help="Detect host hardware and recommend local Ollama triage models",
    )
    p.add_argument("--json", action="store_true", help="Emit the machine-readable report")

    # doctor
    subparsers.add_parser("doctor", help="Check dependencies and configuration")

    # approver-key
    p = subparsers.add_parser(
        "approver-key",
        help="Set up the key that signs a person's answers to saves",
    )
    p.add_argument("action", choices=["setup"])
    p.add_argument(
        "--principal",
        default="desktop-approver",
        help="The approver name to show in the register command",
    )

    # approver-pin
    p = subparsers.add_parser(
        "approver-pin",
        help="Pin this computer's approver root (administrator only)",
    )
    p.add_argument("root", nargs="?", help="The roster's root public key (64 hex digits)")
    p.add_argument("--show", action="store_true", help="Show the pinned root and exit")

    args = parser.parse_args(argv)

    if args.command == "approver-pin":
        # Runs elevated: touch nothing in any user's data folder.
        sys.exit(cmd_approver_pin(args))

    config = EngineConfig()

    logger.remove()
    logger.add(sys.stderr, level=config.log_level, diagnose=False)

    engine = _init_engine(config)

    try:
        _COMMANDS[args.command](args, engine)
    finally:
        engine.db.close()
