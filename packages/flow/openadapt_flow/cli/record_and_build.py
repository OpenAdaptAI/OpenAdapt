"""Register the "Record and build a program" commands (docs/commands/01-record-and-build/).

Each function adds one top-level command, or the commands one
registration call adds, to ``sub``. ``main`` is the running
``openadapt_flow.__main__`` module: handlers and shared flag helpers
are looked up on it when the parser is built, as before the split.
``openadapt_flow.cli.register_commands`` calls these in today's order.
"""

from __future__ import annotations

import argparse
from types import ModuleType


def register_confirm_surfaces(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``confirm-surfaces``."""
    p = sub.add_parser(
        "confirm-surfaces",
        help=(
            "Review the windows a cross-window recording used, and confirm "
            "them so the recording can be compiled"
        ),
        allow_abbrev=False,
    )
    p.add_argument("recording", help="Recording directory")
    p.add_argument("--yes", action="store_true", help="Confirm without asking")
    p.set_defaults(func=main._cmd_confirm_surfaces)


def register_browser_accessibility(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``browser-accessibility``."""
    p = sub.add_parser(
        "browser-accessibility",
        help=(
            "Linux: start Chrome, Chromium, Edge and Brave with their page "
            "readable to accessibility tools, so record can read clicks in "
            "your everyday browser. Writes your own launcher entries only"
        ),
        allow_abbrev=False,
    )
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--enable", action="store_true", help="Add the setting")
    mode.add_argument(
        "--disable", action="store_true", help="Remove what --enable added"
    )
    p.set_defaults(func=main._cmd_browser_accessibility)


def register_record(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``record``."""
    p = sub.add_parser(
        "record",
        help=(
            "Record YOUR workflow interactively: a headed browser "
            "(--backend web --url), or the operator's real local desktop input "
            "through openadapt-capture (--backend windows/macos/linux/rdp/citrix)"
        ),
        allow_abbrev=False,
    )
    p.add_argument(
        "--url",
        default=None,
        help="URL of the app to record against (required for --backend web)",
    )
    p.add_argument(
        "--browser-cdp-endpoint",
        default=None,
        metavar="URL",
        help=(
            "Attach the web recorder to an already-running local Chromium "
            "browser through its loopback DevTools endpoint (for example, "
            "http://127.0.0.1:9222). The recorder selects a tab on the "
            "--url origin and does not launch, navigate, or close the browser."
        ),
    )
    p.add_argument(
        "--browser-page-url",
        default=None,
        metavar="URL",
        help=(
            "Exact current URL of the existing tab to record. Use this with "
            "--browser-cdp-endpoint when more than one open tab has the "
            "--url origin."
        ),
    )
    p.add_argument("--out", required=True, help="Recording output directory")
    p.add_argument(
        "--secret",
        action="append",
        default=[],
        metavar="FIELD",
        help=(
            "Mark a typed field (by name or id) as a SECRET; its value is "
            "never persisted and is injected at replay from "
            "OPENADAPT_FLOW_SECRET_<FIELD>. input[type=password] is always "
            "treated as secret. Repeatable."
        ),
    )
    p.add_argument(
        "--param",
        action="append",
        default=[],
        metavar="FIELD",
        help=(
            "Record a typed value as a PARAMETER; its demonstrated value "
            "becomes the default, overridable at replay with --param. For "
            "--backend web, FIELD is the field name/id. For --backend "
            "windows/macos/linux/rdp/citrix (capture has no field identity), use "
            "NAME=VALUE — the typed value equal to VALUE is marked as parameter "
            "NAME. Repeatable."
        ),
    )
    p.add_argument(
        "--identifier",
        action="append",
        default=[],
        metavar="FIELD|X,Y,W,H",
        help=(
            "Mark the RECORD-IDENTIFYING region (patient banner / MRN field) "
            "so the compiler crops its pixels (anchor.identifier_crop) and "
            "the pixel-compare identity tier arms on remote-display/pixel "
            "replays (Citrix/RDP). For --backend web, FIELD is the field "
            "name/id (repeatable; the first marked field present at each "
            "click contributes its rect). For --backend "
            "windows/macos/linux/rdp/citrix (a pixel capture has no field "
            "identity), give the region once as X,Y,W,H in recording "
            "pixels. Unmarked recordings still get automatic crops on "
            "identity-armed pixel steps (from the OCR identity band)."
        ),
    )
    p.add_argument(
        "--task",
        default=None,
        help=(
            "Task description for a desktop "
            "(--backend windows/macos/linux/rdp/citrix) capture session "
            "(stored in the recording metadata)."
        ),
    )
    p.add_argument(
        "--until-cmd",
        default=None,
        metavar="CMD",
        help=(
            "Run CMD on an interval while recording. Exit 0 stops the record. "
            "The command is not captured as clicks. Ctrl-C still stops. "
            "A non-zero exit keeps recording (probe failure is not done)."
        ),
    )
    p.add_argument(
        "--window",
        default=None,
        metavar="OWNER",
        help=(
            "Scope a desktop capture "
            "(--backend windows/macos/linux/rdp/citrix) to ONE "
            "window, recorded in that window's OWN pixel space (owner-app "
            "substring, e.g. --window Parallels / --window 'Citrix Workspace'). "
            "Closes the coordinate-space gap with the pixel (rdp) replay "
            "surface. Combine with --window-title to disambiguate. "
            "Supported on macOS and Windows hosts; refused elsewhere. "
            "Ignored (rejected) for --backend web."
        ),
    )
    p.add_argument(
        "--window-title",
        default=None,
        metavar="SUBSTRING",
        help=(
            "Title substring to disambiguate the --window target when the owner "
            "app has multiple windows (case-insensitive; may be used with or "
            "without --window). The resolved title is stored in the LOCAL "
            "recording metadata only."
        ),
    )
    p.add_argument(
        "--headless",
        action="store_true",
        help="Run the browser headless (scripted/CI recording)",
    )
    p.add_argument(
        "--profile",
        choices=["demo", "standard", "regulated"],
        default=None,
        help=(
            "Recording posture (Section 5). standard/regulated REQUIRE an "
            "explicit --backend (no implicit browser default in production). "
            "demo may omit --backend: it defaults to capture on this OS "
            "(macos/windows/linux), or to the browser when --url is given, "
            "and prints a visible notice. Omitted: the same permissive "
            "pre-profile default."
        ),
    )
    p.add_argument(
        "--no-encrypt",
        action="store_true",
        help=(
            "Write a web recording in plaintext (recorded in "
            "~/.openadapt/plaintext-at-rest.jsonl). Web recordings are "
            "encrypted by default, under the configured key or a local one; "
            "refused under OPENADAPT_FLOW_AT_REST=strict"
        ),
    )
    from openadapt_flow.network_capture import add_cli_arguments as _network_args

    _network_args(p)
    p.add_argument(
        "--with-check",
        action="store_true",
        help=(
            "After the save, also show how you'd check it saved (reload or "
            "search again, open the record). Flow then asks which fields show "
            "the values you typed and writes check.json"
        ),
    )
    p.add_argument(
        "--verify",
        nargs="?",
        const="",
        default=None,
        metavar="VERIFY_YAML",
        help=(
            "Read the system of record through the verifier: section of this "
            "file (rest, sql, fhir, graphql or file) before and after the "
            "recording, and propose the checks for what changed in "
            "verify.proposed.yaml. Both reads go to sor_snapshots.json "
            "(mode 0600). With no file, look the record up after you save: "
            "that look-up becomes the proposed check"
        ),
    )
    p.add_argument(
        "--surface",
        action="append",
        default=None,
        metavar="NAME=KIND:WINDOW",
        help=(
            "With no --backend or --url, record follows you across windows "
            "on its own. Use --surface to name the windows yourself instead, "
            "or --surface auto with --url to add automatic windows to a "
            "browser recording. Declare each desktop or remote window the "
            "person works in (repeatable). "
            "KIND is windows, macos, linux, rdp or citrix; WINDOW is part of "
            "that window's title (on macOS, the app name). Repeat a NAME to "
            "add another window to it, such as its dialog. With --url the "
            "browser leads; otherwise the first --surface does. Each change "
            "of window becomes a checked switch step. An action in a window "
            "you did not declare stops the recording. See "
            "docs/MULTI_SURFACE.md."
        ),
    )
    p.add_argument(
        "--yes",
        action="store_true",
        help=(
            "Keep a cross-window recording's surfaces without asking. Without "
            "a terminal and without --yes, the recording is kept unconfirmed "
            "and compile refuses it until confirm-surfaces is run."
        ),
    )
    main._add_backend_flags(p)
    p.set_defaults(func=main._cmd_record)


def register_demo_record(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``demo-record``."""
    p = sub.add_parser(
        "demo-record",
        help="Serve the bundled demo app and record the canonical demo",
        allow_abbrev=False,
    )
    p.add_argument("--out", required=True, help="Recording output directory")
    p.add_argument(
        "--note-text",
        default="Follow-up in 2 weeks; BP recheck.",
        help="Note text typed during the demo (recorded as a parameter)",
    )
    p.add_argument("--param-name", default="note", help="Parameter name for the note")
    p.add_argument("--drift", default=None, help="Comma-separated demo drift modes")
    p.add_argument("--headed", action="store_true", help="Run the browser headed")
    p.add_argument(
        "--record-video",
        default=None,
        metavar="DIR",
        help=(
            "OPT-IN: capture a WebM video of the recording session into DIR "
            "(default: off; no effect on the recording written to --out)"
        ),
    )
    p.set_defaults(func=main._cmd_demo_record)


def register_compile(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``compile``."""
    p = sub.add_parser(
        "compile", help="Compile a recording into a workflow bundle", allow_abbrev=False
    )
    p.add_argument("recording", help="Recording directory")
    p.add_argument("--out", required=True, help="Output bundle directory")
    p.add_argument("--name", required=True, help="Workflow name")
    p.add_argument(
        "--accept-params",
        default=None,
        metavar="NAME1,NAME2",
        help=(
            "Non-interactive confirm pass: accept these flagged field-label "
            "parameter proposals as-is (comma-separated proposed names; see "
            "param_proposals.json in the bundle). Proposals not listed stay "
            "demonstrated constants. Unknown names fail loud."
        ),
    )
    p.add_argument(
        "--params-from",
        default=None,
        metavar="FILE",
        help=(
            "Non-interactive confirm pass: JSON decision file mapping each "
            'proposed name to {"action": "confirm"|"rename"|"secret"|'
            '"constant", "name": "<new name, for rename>"}. Unlisted '
            "proposals stay constants (fail-closed)."
        ),
    )
    p.add_argument(
        "--no-confirm-params",
        action="store_true",
        help=(
            "Skip the interactive parameter review even on a TTY; flagged "
            "proposals stay demonstrated constants."
        ),
    )
    p.add_argument(
        "--pixel-verify-enabled",
        action="store_true",
        help=(
            "The runtime that will run this bundle sets "
            "runtime.pixel_verify_enabled. Lets the compiler give an unlabeled "
            "button a pixel identifier crop as its identity check. Without it "
            "the compiler doesn't, because a crop that can't be verified halts "
            "an irreversible step on every run."
        ),
    )
    main._at_rest_cli.add_no_encrypt(p)
    p.set_defaults(func=main._cmd_compile)


def register_induce(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``induce``."""
    p = sub.add_parser(
        "induce",
        help=(
            "Induce a parameterized PROGRAM bundle from MULTIPLE recordings "
            "(multi-trace induction: infer params / loops / branches). Loops: "
            "back-to-back repeats and search, open, act, return worklists, "
            "including rows that differ; not pagination (a next-page step "
            "between rows) or a list nested inside each row. Certified and "
            "governed runs refuse a loop that opens each row's record by its "
            "values (a record-selecting click) until qualification covers it. "
            "REFUSES (nonzero exit, no bundle) when intent is "
            "underdetermined, printing a record-next worklist of missing "
            "demonstrations"
        ),
        allow_abbrev=False,
    )
    p.add_argument(
        "recording",
        nargs="+",
        help=(
            "Two or more recording directories (or already-compiled bundle "
            "directories) of the SAME task"
        ),
    )
    p.add_argument(
        "--out",
        required=True,
        help="Output program-bundle directory (written only when CERTIFIED)",
    )
    p.add_argument(
        "--name",
        default=None,
        help="Name for the induced workflow (default: 'induced-program')",
    )
    p.add_argument(
        "--held-out",
        action="store_true",
        help=(
            "Also print the leave-one-out STRUCTURAL held-out coverage (needs "
            ">= 2 traces). It compares program shape with each held-out trace, "
            "executes nothing and checks neither identity nor effects; for a "
            "generalization claim run held-out items with openadapt_flow."
            "validation.behavioral_generalization"
        ),
    )
    p.add_argument(
        "--probe-on",
        default=None,
        metavar="DEPLOYMENT",
        help=(
            "Settle refused optional steps by replaying each reading (step "
            "dropped / step kept when present) in a fresh session on the test "
            "copy this deployment file declares (test_copy.declared: true), "
            "scored by its reward contract's read-back. Refuses any target "
            "not declared a test copy. See docs/PROBE_INDUCTION.md"
        ),
    )
    p.add_argument(
        "--probe-work-dir",
        default=None,
        help=(
            "Keep probe bundles and run directories here (default: a "
            "temporary directory, removed afterwards)"
        ),
    )
    p.add_argument(
        "--report",
        default=None,
        help="Write the induction report (JSON, every probe run included) here",
    )
    p.add_argument(
        "--accept-narrated",
        action="append",
        default=[],
        metavar="LOCATION@GUARD_ID",
        help=(
            "Accept the guard narration proposed at LOCATION, pinned by its "
            "GUARD_ID, exactly as the report prints it (e.g. opt_2@3fa9c1d2e4b5). "
            "A guard any recording contradicts stays refused. Repeatable; "
            "needs --accepted-by"
        ),
    )
    p.add_argument(
        "--accepted-by",
        default=None,
        help="Who accepted the narrated guard(s); recorded in the program",
    )
    p.add_argument(
        "--narration-model",
        action="store_true",
        help=(
            "Let a compile-time model (your own Anthropic key) read narrated "
            "sentences the built-in parser cannot. Its answer is a flagged "
            "proposal, checked like any other; never used at run time. The "
            "sentence is scrubbed before it is sent. See docs/NARRATION.md"
        ),
    )
    p.set_defaults(func=main._cmd_induce)


def register_narration(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``narration``."""
    p = sub.add_parser(
        "narration",
        help=(
            "Spoken narration for a recording: transcribe on this machine, "
            "scrub, line up with the steps (narration.json), or show it"
        ),
        allow_abbrev=False,
    )
    nsub = p.add_subparsers(dest="narration_cmd", required=True)
    pa = nsub.add_parser(
        "attach",
        help=(
            "Transcribe audio on this machine (or read a transcript), scrub it "
            "with openadapt-privacy, and line it up with the recording's steps"
        ),
        allow_abbrev=False,
    )
    pa.add_argument("recording", help="Recording directory (events.jsonl)")
    src = pa.add_mutually_exclusive_group(required=True)
    src.add_argument("--audio", help="16 kHz audio file (WAV, or FLAC with soundfile)")
    src.add_argument(
        "--transcript",
        help="Whisper-style JSON transcript ({'segments': [{start, end, text}]})",
    )
    pa.add_argument(
        "--offset",
        type=float,
        default=0.0,
        help="Seconds after the recording started that the audio starts (default 0)",
    )
    pa.add_argument("--model", default="base", help="Whisper model (default: base)")
    pa.add_argument(
        "--backend",
        default="auto",
        help="On-device backend: auto | faster-whisper | openai-whisper",
    )
    pa.set_defaults(func=main._cmd_narration_attach)
    ps = nsub.add_parser(
        "show", help="Print a recording's narration by step", allow_abbrev=False
    )
    ps.add_argument("recording", help="Recording or bundle directory")
    ps.set_defaults(func=main._cmd_narration_show)


def register_for_each(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``for-each``."""
    p = sub.add_parser(
        "for-each",
        help=(
            "Author a DATA-DRIVEN LOOP bundle: wrap an existing single-"
            "demonstration bundle's linear body in a LOOP that runs once per "
            "record of a worklist (CSV/JSON), binding each record's columns to "
            "the workflow's parameters. Emits a program:true bundle the runtime "
            "executes bounded, $0, identity-gated and effect-verified per record"
        ),
        allow_abbrev=False,
    )
    p.add_argument(
        "bundle",
        help="Existing single-demonstration bundle directory (the linear body)",
    )
    p.add_argument(
        "--records",
        required=True,
        help=(
            "Worklist file (.csv header names columns, or .json list of row "
            "objects); one record = one loop iteration"
        ),
    )
    p.add_argument("--out", required=True, help="Output program-bundle directory")
    p.add_argument(
        "--map",
        action="append",
        metavar="COLUMN=PARAM",
        help=(
            "Map a worklist COLUMN to a workflow PARAM (repeatable). Omit to map "
            "each column to the parameter of the same name. Every column must "
            "map to a known non-secret parameter or authoring FAILS LOUDLY."
        ),
    )
    p.add_argument(
        "--relation",
        default="worklist",
        help="Name of the emitted loop relation (default: 'worklist')",
    )
    p.add_argument(
        "--max-iterations",
        type=int,
        default=1000,
        help=(
            "Hard fail-safe bound on iterations (default 1000); a worklist "
            "longer than this is refused at authoring time and HALTs at run time"
        ),
    )
    p.add_argument(
        "--loop-var",
        default=None,
        help="Optional human label for the loop variable (reports only)",
    )
    p.add_argument(
        "--name",
        default=None,
        help="Name for the looped workflow (default: '<body>-for-each')",
    )
    p.set_defaults(func=main._cmd_for_each)


def register_compose(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``compose``."""
    p = sub.add_parser(
        "compose",
        help=(
            "Author a parent sequencer from named compiled child bundles and "
            "a handoff contract. Each child stays bound to its recorded "
            "surface. certify/run the output directory."
        ),
        allow_abbrev=False,
    )
    p.add_argument(
        "--child",
        action="append",
        metavar="NAME=PATH",
        required=True,
        help="Named compiled child bundle (repeat; at least two)",
    )
    p.add_argument(
        "--handoff",
        action="append",
        metavar="FROM.source=TO.target",
        help=(
            "Verified fact copied from a predecessor effect-bound parameter "
            "into a successor parameter. Repeatable. Missing evidence HALTs."
        ),
    )
    p.add_argument(
        "--after",
        action="append",
        metavar="NAME=PRED[,PRED]",
        help=(
            "Explicit DAG predecessors for NAME. Omit to run children in --child order."
        ),
    )
    p.add_argument(
        "--allow-halt",
        action="append",
        metavar="NAME=OUTCOME",
        help=(
            "Let NAME start when a predecessor ended OUTCOME instead of "
            "VERIFIED (HALTED, FAILED, ...). VERIFIED is always allowed."
        ),
    )
    p.add_argument("--out", required=True, help="Output composition directory")
    p.add_argument("--name", default=None, help="Composition name")
    p.set_defaults(func=main._cmd_compose)


def register_process(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``process``."""
    p = sub.add_parser(
        "process",
        help=(
            "Author a ProcessContract parent from independently admitted "
            "capabilities. Each --child needs a --admission envelope. "
            "certify/run the output directory; replay refuses it."
        ),
        allow_abbrev=False,
    )
    p.add_argument(
        "--child",
        action="append",
        metavar="NAME=BUNDLE",
        help="Named admitted child bundle pointer (repeat; at least two)",
    )
    p.add_argument(
        "--spec",
        default=None,
        metavar="PATH",
        help=(
            "Complete openadapt.process-contract/v1 JSON document. Use this "
            "for mixed Flow, code, human, and artifact-edge contracts."
        ),
    )
    p.add_argument(
        "--permission",
        "--admission",
        dest="admission",
        action="append",
        metavar="NAME=FILE",
        help=(
            "Signed run permission for NAME. Each child needs its own permission. "
            "--admission is deprecated; use --permission."
        ),
    )
    p.add_argument(
        "--handoff",
        action="append",
        metavar="FROM.source=TO.target",
        help=(
            "Verified fact copied from a predecessor effect-bound parameter "
            "into a successor parameter. Repeatable. Missing evidence HALTs."
        ),
    )
    p.add_argument(
        "--after",
        action="append",
        metavar="NAME=PRED[,PRED]",
        help=(
            "Explicit DAG predecessors for NAME. Omit to run children in --child order."
        ),
    )
    p.add_argument(
        "--allow-halt",
        action="append",
        metavar="NAME=OUTCOME",
        help=(
            "Let the parent absorb NAME ending OUTCOME instead of VERIFIED "
            "and continue to successors without minting facts from NAME."
        ),
    )
    p.add_argument(
        "--input",
        action="append",
        metavar="NAME",
        help="Parent-level parameter name (values arrive at run time)",
    )
    p.add_argument("--out", required=True, help="Output process-contract directory")
    p.add_argument("--name", default=None, help="Process contract name")
    p.set_defaults(func=main._cmd_process)


def register_variants(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``variants``."""
    p = sub.add_parser(
        "variants",
        help=(
            "Author or extend a variant set: separately admitted variants of one "
            "workflow, routed deterministically before the run"
        ),
        allow_abbrev=False,
    )
    vsub = p.add_subparsers(dest="variants_command")
    q = vsub.add_parser(
        "author", help="Write variant-set.json from a JSON spec", allow_abbrev=False
    )
    q.add_argument(
        "--spec",
        required=True,
        help=(
            "JSON {name, variants: [{name, bundle, admission, when}]}; paths are "
            "relative to the spec file"
        ),
    )
    q.add_argument("--out", required=True, help="Output variant-set directory")
    q.add_argument("--name", default=None, help="Variant set name")
    q.set_defaults(func=main._cmd_variants)
    q = vsub.add_parser(
        "add",
        help="Add one admitted variant, for example a repaired case promoted to a variant",
        allow_abbrev=False,
    )
    q.add_argument("variant_set", help="Variant-set directory")
    q.add_argument("--variant", required=True, metavar="NAME=BUNDLE")
    q.add_argument(
        "--permission",
        "--admission",
        dest="admission",
        required=True,
        metavar="FILE",
        help=(
            "The bundle's own signed run permission. "
            "--admission is deprecated; use --permission."
        ),
    )
    q.add_argument(
        "--when-input",
        action="append",
        metavar="NAME=VALUE",
        help="Input condition; repeat a name to allow several values",
    )
    q.add_argument("--when-theme", choices=["light", "dark"], default=None)
    q.add_argument(
        "--when-text",
        action="append",
        metavar="TEXT",
        help="Marker that must be on the first screen (app version, tenant banner)",
    )
    q.add_argument(
        "--when-no-text",
        action="append",
        metavar="TEXT",
        help="Marker that must not be on the first screen",
    )
    q.add_argument(
        "--derived-from",
        default=None,
        metavar="VARIANT",
        help="Existing variant this repaired bundle was healed from",
    )
    q.set_defaults(func=main._cmd_variants)
    q = vsub.add_parser("show", help="Print a variant set", allow_abbrev=False)
    q.add_argument("variant_set", help="Variant-set directory")
    q.set_defaults(func=main._cmd_variants)
    p.set_defaults(func=main._cmd_variants)


def register_route(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``route``."""
    p = sub.add_parser(
        "route",
        help=(
            "Show which admitted variant a variant set would run for one item "
            "(inputs + first screen). Executes nothing."
        ),
        allow_abbrev=False,
    )
    p.add_argument("variant_set", help="Variant-set directory")
    p.add_argument("--param", action="append", metavar="K=V", help="Item input")
    p.add_argument("--params-file", default=None, help="JSON object of item inputs")
    p.add_argument("--first-screen", default=None, metavar="PNG")
    p.add_argument(
        "--url", default=None, help="Launch a browser here to read the first screen"
    )
    p.add_argument("--drift", default=None, help=argparse.SUPPRESS)
    p.add_argument("--config", default=None, help="Deployment config (backend section)")
    main._add_backend_flags(p)
    main._add_browser_session_flags(p)
    p.set_defaults(func=main._cmd_route)


def register_pull(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``pull``."""
    from openadapt_flow.registry import add_parser as _add_pull_parser

    _add_pull_parser(sub)


def register_skill(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``skill``."""
    from openadapt_flow.skills import add_parser as _add_skill_parser

    _add_skill_parser(sub)


def register_intake(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``intake``."""
    from openadapt_flow.intake.cli import add_parser as _add_intake_parser

    _add_intake_parser(sub)


def register_visualize(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``visualize``."""
    p = sub.add_parser(
        "visualize",
        help=(
            "See what a demonstration compiled INTO: emit a program-graph "
            "view of a bundle or a composed parent (child bundles, --after "
            "DAG, effect-bound handoffs) as self-contained HTML, Mermaid, "
            "or the shared JSON graph spec"
        ),
        allow_abbrev=False,
    )
    p.add_argument(
        "bundle",
        help="Workflow bundle directory, or a composed parent directory",
    )
    p.add_argument(
        "--format",
        choices=("html", "mermaid", "json"),
        default="html",
        help=(
            "html: self-contained, offline-openable page (default); "
            "mermaid: flowchart source for Markdown/docs; "
            "json: the shared program-graph spec every surface renders"
        ),
    )
    p.add_argument(
        "-o",
        "--out",
        default=None,
        help="Write to this file instead of stdout (parent dirs are created)",
    )
    p.add_argument(
        "--profile",
        choices=(
            "operator-local",
            "remote-safe",
            "public-synthetic",
            "sanitized-derivative",
        ),
        default="operator-local",
        help=(
            "Data boundary for the rendered view. Non-local profiles remove "
            "recorded text, values, selectors, URLs, free-text predicates, "
            "and local provenance. Projection is not source sanitization."
        ),
    )
    p.set_defaults(func=main._cmd_visualize)


def register_sections(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``sections``."""
    from openadapt_flow.cli_sections import add_parser as _add_sections_parser

    _add_sections_parser(sub)


def register_disambiguate(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``disambiguate``."""
    p = sub.add_parser(
        "disambiguate",
        help=(
            "Surface compile-time multiple-choice questions for an ambiguous "
            "demo and apply the answers as guards/params (ask, don't guess)"
        ),
        allow_abbrev=False,
    )
    p.add_argument("bundle", help="Workflow bundle directory")
    p.add_argument(
        "--interactive",
        action="store_true",
        help="Prompt for each question on the terminal",
    )
    p.add_argument(
        "--answers",
        help="JSON file mapping question id -> chosen option key",
    )
    p.add_argument(
        "--write",
        action="store_true",
        help="Save the resolved workflow back into the bundle",
    )
    p.set_defaults(func=main._cmd_disambiguate)


def register_compile_agent(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], main: ModuleType
) -> None:
    """Register ``compile-agent``."""
    from openadapt_flow.compile_agent.cli import add_parser as _add_compile_agent_parser

    _add_compile_agent_parser(sub)
