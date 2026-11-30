"""Zero-dependency stdio JSON-RPC 2.0 MCP server for openadapt-kernel.

Exposes the kernel's core tools to any MCP client (Claude Desktop, Claude Code,
Cursor, or custom agent loops) without importing openadapt-flow:
  - kernel_induce_pack
  - kernel_qualify_offline
  - kernel_run_pack (draft or verified autopilot)
  - kernel_verify_receipt

The model calling these tools does not choose how far a run may go. The
autopilot ceiling, the receipt signing key, the trusted pack key and the
output root are server configuration (:class:`McpServerConfig`, set from
``openadapt-kernel serve-mcp`` flags). A tool call may lower a run to draft,
and every file it writes must resolve under the output root. Tool calls do
choose ``url`` and ``commit_selector``, but autopilot only clicks on the
origin the trusted pack is signed for.
"""

from __future__ import annotations

import json
import re
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, TextIO

from openadapt_kernel.copilot import qualify_verifier_offline, verify_receipt
from openadapt_kernel.extension_bridge import (
    induce_pack_from_extension_recordings,
    parse_extension_evidence_jsonl,
)
from openadapt_kernel.runner import run_portal_pack

SERVER_INFO = {"name": "openadapt-kernel", "version": "0.2.0"}

DEFAULT_OUTPUT_ROOT = Path.home() / ".openadapt" / "kernel" / "mcp"


@dataclass(frozen=True)
class McpServerConfig:
    """Operator-set limits for tool calls. Tool arguments cannot widen them.

    Defaults are the safe ones: draft only, no signing key, writes confined to
    ``DEFAULT_OUTPUT_ROOT``.
    """

    allow_autopilot: bool = False
    trusted_pack_public_key_path: Optional[Path] = None
    private_key_path: Optional[Path] = None
    output_root: Path = DEFAULT_OUTPUT_ROOT


def _sandboxed_output_path(config: McpServerConfig, requested: str) -> Path:
    """Resolve a tool-supplied output path; refuse anything outside the root."""
    root = Path(config.output_root).expanduser().resolve()
    candidate = Path(requested).expanduser()
    if not candidate.is_absolute():
        candidate = root / candidate
    resolved = candidate.resolve()
    if not resolved.is_relative_to(root):
        raise ValueError(f"output path {requested!r} is outside the server output root {str(root)!r}")
    return resolved

TOOLS_SPEC: List[Dict[str, Any]] = [
    {
        "name": "kernel_induce_pack",
        "description": "Induce a zero-PII PortalPack from passive Chrome Co-Pilot extension_evidence.jsonl recordings.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "pack_id": {"type": "string"},
                "sessions": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "evidence_path": {"type": "string"},
                            "dossier": {"type": "object"},
                        },
                        "required": ["evidence_path", "dossier"],
                    },
                },
                "out_path": {"type": "string"},
            },
            "required": ["pack_id", "sessions", "out_path"],
        },
    },
    {
        "name": "kernel_qualify_offline",
        "description": "Run the 4-mutant offline Plant-and-Catch qualification suite on a recorded trace (zero staging DB).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "pack_path": {"type": "string"},
                "evidence_path": {"type": "string"},
                "pre_text": {"type": "string"},
            },
            "required": ["pack_path", "evidence_path"],
        },
    },
    {
        "name": "kernel_run_pack",
        "description": (
            "Execute a PortalPack in draft (stop before submit) or, when the server "
            "enables it, verified autopilot with fresh-reload/cross-tab read-back. "
            "Autopilot needs a pack signed by the server's trusted key at stage "
            "VERIFIED_AUTOPILOT."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "pack_path": {"type": "string"},
                "dossier": {"type": "object"},
                "mode": {"type": "string", "enum": ["draft", "autopilot"]},
                "url": {"type": "string"},
                "cdp_url": {"type": "string"},
                "commit_selector": {"type": "string"},
                "receipt_out": {"type": "string"},
                "episode_id": {"type": "string"},
            },
            "required": ["pack_path", "dossier"],
        },
    },
    {
        "name": "kernel_verify_receipt",
        "description": "Verify an Ed25519-signed openadapt.kernel.receipt/v1 artifact offline.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "receipt_path": {"type": "string"},
                "public_key_path": {"type": "string"},
            },
            "required": ["receipt_path", "public_key_path"],
        },
    },
]


def _token_boundary_verifier(fields: Dict[str, str], text: str) -> bool:
    compact = " ".join(text.split())
    return all(
        bool(re.search(rf"(?<!\w){re.escape(v)}(?!\w)", compact))
        for v in fields.values()
        if str(v).strip()
    )


_TOOL_ARGS: Dict[str, frozenset[str]] = {
    spec["name"]: frozenset(spec["inputSchema"]["properties"]) for spec in TOOLS_SPEC
}


def _check_arguments(name: str, arguments: Dict[str, Any]) -> None:
    allowed = _TOOL_ARGS.get(name)
    if allowed is None:
        raise ValueError(f"Unknown tool: {name}")
    extra = sorted(set(arguments) - allowed)
    if extra:
        raise ValueError(
            f"{name} does not accept {', '.join(extra)}; signing keys, trusted keys "
            "and the autopilot ceiling are server configuration"
        )


def _resolve_run_mode(config: McpServerConfig, requested: Any) -> str:
    mode = "draft" if requested is None else str(requested)
    if mode not in ("draft", "autopilot"):
        raise ValueError(f"unknown mode {mode!r}")
    if mode == "autopilot" and not config.allow_autopilot:
        raise ValueError(
            "mode 'autopilot' is not enabled by the MCP server configuration; "
            "tool calls may only run in draft"
        )
    return mode


def dispatch_tool_call(
    name: str,
    arguments: Dict[str, Any],
    config: Optional[McpServerConfig] = None,
) -> Dict[str, Any]:
    cfg = config if config is not None else McpServerConfig()
    _check_arguments(name, arguments)
    if name == "kernel_induce_pack":
        sessions = [
            (Path(s["evidence_path"]), dict(s["dossier"]), None)
            for s in arguments["sessions"]
        ]
        out = _sandboxed_output_path(cfg, str(arguments["out_path"]))
        pack = induce_pack_from_extension_recordings(arguments["pack_id"], sessions)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(asdict(pack), indent=2), encoding="utf-8")
        return {"ok": True, "pack": asdict(pack), "out_path": str(out)}

    if name == "kernel_qualify_offline":
        summary = parse_extension_evidence_jsonl(Path(arguments["evidence_path"]))
        pre_text = arguments.get("pre_text") if arguments.get("pre_text") is not None else summary.pre_write_text
        if not str(pre_text or "").strip():
            raise ValueError(
                "kernel_qualify_offline requires a captured pre-write DOM snapshot via pre_text or pre_write event"
            )
        pack_data = json.loads(Path(arguments["pack_path"]).read_text(encoding="utf-8"))
        var_fields = list(pack_data.get("variable_fields") or summary.submitted_fields.keys())
        expected = {k: summary.submitted_fields[k] for k in var_fields if k in summary.submitted_fields}
        report = qualify_verifier_offline(
            expected_fields=expected,
            pre_write_text=str(pre_text),
            post_write_text=summary.readback_text,
            verifier_fn=_token_boundary_verifier,
        )
        return {"ok": report.qualified, "report": asdict(report)}

    if name == "kernel_run_pack":
        mode = _resolve_run_mode(cfg, arguments.get("mode"))
        receipt_out = (
            _sandboxed_output_path(cfg, str(arguments["receipt_out"]))
            if arguments.get("receipt_out")
            else None
        )
        trusted_pub = (
            Path(cfg.trusted_pack_public_key_path).read_bytes()
            if mode == "autopilot" and cfg.trusted_pack_public_key_path
            else None
        )
        res = run_portal_pack(
            pack_path=Path(arguments["pack_path"]),
            dossier={str(k): str(v) for k, v in arguments["dossier"].items()},
            mode=mode,  # type: ignore[arg-type]
            url=arguments.get("url"),
            cdp_url=arguments.get("cdp_url"),
            commit_selector=arguments.get("commit_selector"),
            private_key_path=cfg.private_key_path,
            receipt_out=receipt_out,
            episode_id=arguments.get("episode_id") or None,
            headless=True,
            trusted_pack_public_key=trusted_pub,
        )
        return {"ok": res.outcome in ("READY_FOR_HUMAN_COMMIT", "VERIFIED"), "result": asdict(res)}

    if name == "kernel_verify_receipt":
        receipt = json.loads(Path(arguments["receipt_path"]).read_text(encoding="utf-8"))
        pub_pem = Path(arguments["public_key_path"]).read_bytes()
        valid = verify_receipt(receipt, pub_pem)
        return {"ok": valid, "valid": valid, "outcome": receipt.get("payload", {}).get("outcome")}

    raise ValueError(f"Unknown tool: {name}")


def handle_jsonrpc_message(
    msg: Dict[str, Any], config: Optional[McpServerConfig] = None
) -> Optional[Dict[str, Any]]:
    req_id = msg.get("id")
    method = str(msg.get("method") or "")
    params = msg.get("params") or {}

    if method == "notifications/initialized":
        return None
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": "2024-11-05",
                "serverInfo": SERVER_INFO,
                "capabilities": {"tools": {}},
            },
        }
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS_SPEC}}
    if method == "tools/call":
        try:
            tool_name = str(params.get("name") or "")
            tool_args = dict(params.get("arguments") or {})
            payload = dispatch_tool_call(tool_name, tool_args, config)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(payload)}],
                    "isError": not bool(payload.get("ok", False)),
                },
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps({"ok": False, "error": str(exc)})}],
                    "isError": True,
                },
            }
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def serve_stdio(
    stdin: TextIO = sys.stdin,
    stdout: TextIO = sys.stdout,
    config: Optional[McpServerConfig] = None,
) -> None:
    """Line-delimited JSON-RPC 2.0 stdio loop."""
    for raw in stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
            reply = handle_jsonrpc_message(msg, config)
        except Exception as exc:
            reply = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(exc)}}
        if reply is not None:
            stdout.write(json.dumps(reply) + "\n")
            stdout.flush()
