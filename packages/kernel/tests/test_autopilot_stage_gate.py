"""Autopilot submits only for packs whose signed stage is VERIFIED_AUTOPILOT.

Each test here reproduces a path that, before the stage gate, let an
unpromoted or unsigned pack submit a form in autopilot mode.
"""

from __future__ import annotations

import json
import threading
from dataclasses import asdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Tuple

from openadapt_kernel.cli import main as cli_main
from openadapt_kernel.copilot import PortalPack, generate_ephemeral_ed25519_keypair
from openadapt_kernel.mcp_server import McpServerConfig, dispatch_tool_call, handle_jsonrpc_message
from openadapt_kernel.registry import publish_signed_pack, pull_verified_pack
from openadapt_kernel.runner import run_portal_pack

_FORM_HTML = """<!doctype html><html><body>
  <form id="f" onsubmit="event.preventDefault();">
    <label for="member_id">Member ID</label>
    <input id="member_id" name="member_id" type="text" />
    <button id="save_btn" type="button">Save</button>
  </form>
  <div id="saved"><!--SAVED--></div>
  <script>
    document.getElementById('save_btn').addEventListener('click', async () => {
      const val = document.getElementById('member_id').value;
      await fetch('/submit', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({member_id: val})
      });
      document.getElementById('saved').innerText = 'member_id:' + val;
    });
  </script>
</body></html>"""


def _start_portal() -> Tuple[ThreadingHTTPServer, str, List[Dict[str, str]]]:
    saved: List[Dict[str, str]] = []

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            body = _FORM_HTML.replace(
                "<!--SAVED-->", " ".join(f"{k}:{v}" for rec in saved for k, v in rec.items())
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0") or "0")
            raw = self.rfile.read(length).decode("utf-8") if length else "{}"
            data = json.loads(raw)
            saved.append({str(k): str(v) for k, v in data.items()})
            body = b'{"status":"ok"}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{int(server.server_address[1])}", saved


def _pack(origin: str, stage: str) -> PortalPack:
    return PortalPack(
        pack_id="member-pack",
        portal_origin=origin,
        variable_fields=["member_id"],
        static_defaults={},
        provenance_map={"member_id": "member_id"},
        readback_url_pattern="",
        stage=stage,  # type: ignore[arg-type]
    )


def _write_unsigned(tmp_path: Path, origin: str, stage: str) -> Path:
    path = tmp_path / f"unsigned-{stage}.json"
    path.write_text(json.dumps(asdict(_pack(origin, stage))), encoding="utf-8")
    return path


def test_unsigned_verified_pack_in_autopilot_is_refused(tmp_path: Path) -> None:
    """A plain JSON file that claims VERIFIED_AUTOPILOT must not submit."""
    server, base_url, saved = _start_portal()
    try:
        res = run_portal_pack(
            pack_path=_write_unsigned(tmp_path, base_url, "VERIFIED_AUTOPILOT"),
            dossier={"member_id": "MEM-1001"},
            mode="autopilot",
            url=base_url,
            commit_selector="#save_btn",
        )
        assert res.outcome == "ESCALATED"
        assert "trusted" in res.reason or "signature" in res.reason
        assert saved == []
    finally:
        server.shutdown()
        server.server_close()


def test_cli_autopilot_on_unsigned_shadow_pack_is_refused(tmp_path: Path) -> None:
    """`openadapt-kernel run --mode autopilot` on a SHADOW JSON pack submits nothing."""
    server, base_url, saved = _start_portal()
    try:
        dossier = tmp_path / "dossier.json"
        dossier.write_text(json.dumps({"member_id": "MEM-1002"}), encoding="utf-8")
        rc = cli_main(
            [
                "run",
                "--pack",
                str(_write_unsigned(tmp_path, base_url, "SHADOW")),
                "--dossier",
                str(dossier),
                "--mode",
                "autopilot",
                "--url",
                base_url,
                "--commit-selector",
                "#save_btn",
            ]
        )
        assert rc == 1
        assert saved == []
    finally:
        server.shutdown()
        server.server_close()


def test_signed_shadow_pack_in_autopilot_is_refused(tmp_path: Path) -> None:
    """A correctly signed pack that is still SHADOW must not submit."""
    priv_pem, pub_pem = generate_ephemeral_ed25519_keypair()
    server, base_url, saved = _start_portal()
    try:
        signed = publish_signed_pack(_pack(base_url, "SHADOW"), priv_pem, tmp_path / "registry")
        res = run_portal_pack(
            pack_path=signed,
            dossier={"member_id": "MEM-1003"},
            mode="autopilot",
            url=base_url,
            commit_selector="#save_btn",
            trusted_pack_public_key=pub_pem,
        )
        assert res.outcome == "ESCALATED"
        assert res.reason == "autopilot_pack_stage_not_verified:SHADOW"
        assert saved == []
    finally:
        server.shutdown()
        server.server_close()


def test_signed_pack_with_untrusted_key_or_edited_stage_is_refused(tmp_path: Path) -> None:
    priv_pem, _ = generate_ephemeral_ed25519_keypair()
    _, other_pub = generate_ephemeral_ed25519_keypair()
    trusted_priv, trusted_pub = generate_ephemeral_ed25519_keypair()
    server, base_url, saved = _start_portal()
    try:
        # Signed VERIFIED_AUTOPILOT, but by a key the runner does not trust.
        foreign = publish_signed_pack(
            _pack(base_url, "VERIFIED_AUTOPILOT"), priv_pem, tmp_path / "foreign"
        )
        res = run_portal_pack(
            pack_path=foreign,
            dossier={"member_id": "MEM-1004"},
            mode="autopilot",
            url=base_url,
            commit_selector="#save_btn",
            trusted_pack_public_key=other_pub,
        )
        assert res.outcome == "ESCALATED"
        assert res.reason.startswith("autopilot_pack_signature_invalid")

        # Trusted SHADOW envelope whose stage was edited in place after signing.
        shadow = publish_signed_pack(_pack(base_url, "SHADOW"), trusted_priv, tmp_path / "edited")
        env = json.loads(shadow.read_text(encoding="utf-8"))
        env["pack"]["stage"] = "VERIFIED_AUTOPILOT"
        shadow.write_text(json.dumps(env), encoding="utf-8")
        res = run_portal_pack(
            pack_path=shadow,
            dossier={"member_id": "MEM-1004"},
            mode="autopilot",
            url=base_url,
            commit_selector="#save_btn",
            trusted_pack_public_key=trusted_pub,
        )
        assert res.outcome == "ESCALATED"
        assert res.reason.startswith("autopilot_pack_signature_invalid")
        assert saved == []
    finally:
        server.shutdown()
        server.server_close()


def test_signed_verified_pack_runs_autopilot_and_signed_pack_runs_draft(tmp_path: Path) -> None:
    """Positive control: the gate lets a trusted VERIFIED_AUTOPILOT pack submit."""
    priv_pem, pub_pem = generate_ephemeral_ed25519_keypair()
    server, base_url, saved = _start_portal()
    try:
        signed = publish_signed_pack(
            _pack(base_url, "VERIFIED_AUTOPILOT"), priv_pem, tmp_path / "registry"
        )
        draft = run_portal_pack(
            pack_path=signed,
            dossier={"member_id": "MEM-1005"},
            mode="draft",
            url=base_url,
        )
        assert draft.outcome == "READY_FOR_HUMAN_COMMIT"
        assert saved == []

        res = run_portal_pack(
            pack_path=signed,
            dossier={"member_id": "MEM-1005"},
            mode="autopilot",
            url=base_url,
            commit_selector="#save_btn",
            trusted_pack_public_key=pub_pem,
        )
        assert res.outcome == "VERIFIED"
        assert saved == [{"member_id": "MEM-1005"}]
    finally:
        server.shutdown()
        server.server_close()


def _mcp_call(name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
    resp = handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
    )
    assert resp is not None
    return resp["result"]


def test_mcp_tool_cannot_choose_autopilot_or_signing_key(tmp_path: Path) -> None:
    """The model calling the MCP tool cannot raise the mode or pick the key."""
    priv_pem, _ = generate_ephemeral_ed25519_keypair()
    key_path = tmp_path / "priv.pem"
    key_path.write_bytes(priv_pem)
    server, base_url, saved = _start_portal()
    try:
        pack_path = _write_unsigned(tmp_path, base_url, "VERIFIED_AUTOPILOT")
        base_args = {
            "pack_path": str(pack_path),
            "dossier": {"member_id": "MEM-1006"},
            "url": base_url,
            "commit_selector": "#save_btn",
        }
        asked_autopilot = _mcp_call("kernel_run_pack", {**base_args, "mode": "autopilot"})
        assert asked_autopilot["isError"] is True
        assert "autopilot" in asked_autopilot["content"][0]["text"]

        asked_key = _mcp_call(
            "kernel_run_pack",
            {
                **base_args,
                "mode": "draft",
                "private_key_path": str(key_path),
                "receipt_out": str(tmp_path / "r.json"),
            },
        )
        assert asked_key["isError"] is True
        assert "private_key_path" in asked_key["content"][0]["text"]
        assert not (tmp_path / "r.json").exists()
        assert saved == []
    finally:
        server.shutdown()
        server.server_close()


def test_mcp_tool_writes_only_under_the_server_output_root(tmp_path: Path) -> None:
    evidence = tmp_path / "extension_evidence.jsonl"
    evidence.write_text(
        "\n".join(
            json.dumps(e)
            for e in (
                {"kind": "input", "frame_origin": "https://p.example", "field": "policy", "value": "POL-1"},
                {"kind": "readback", "url": "https://p.example/ok", "text": "Saved POL-1"},
            )
        )
        + "\n",
        encoding="utf-8",
    )
    outside = tmp_path / "outside" / "pack.json"
    res = _mcp_call(
        "kernel_induce_pack",
        {
            "pack_id": "p",
            "sessions": [{"evidence_path": str(evidence), "dossier": {"src_pol": "POL-1"}}],
            "out_path": str(outside),
        },
    )
    assert res["isError"] is True
    assert not outside.exists()


def test_mcp_server_config_enables_autopilot_for_trusted_signed_packs(tmp_path: Path) -> None:
    """Autopilot through MCP works only when the operator configured it."""
    pack_priv, pack_pub = generate_ephemeral_ed25519_keypair()
    receipt_priv, _ = generate_ephemeral_ed25519_keypair()
    (tmp_path / "pack_pub.pem").write_bytes(pack_pub)
    (tmp_path / "receipt_priv.pem").write_bytes(receipt_priv)
    out_root = tmp_path / "out"
    config = McpServerConfig(
        allow_autopilot=True,
        trusted_pack_public_key_path=tmp_path / "pack_pub.pem",
        private_key_path=tmp_path / "receipt_priv.pem",
        output_root=out_root,
    )
    server, base_url, saved = _start_portal()
    try:
        signed = publish_signed_pack(
            _pack(base_url, "VERIFIED_AUTOPILOT"), pack_priv, tmp_path / "registry"
        )
        unsigned = _write_unsigned(tmp_path, base_url, "VERIFIED_AUTOPILOT")
        args = {
            "dossier": {"member_id": "MEM-1007"},
            "mode": "autopilot",
            "url": base_url,
            "commit_selector": "#save_btn",
        }
        refused = dispatch_tool_call("kernel_run_pack", {**args, "pack_path": str(unsigned)}, config)
        assert refused["ok"] is False
        assert refused["result"]["outcome"] == "ESCALATED"
        assert saved == []

        ok = dispatch_tool_call(
            "kernel_run_pack",
            {**args, "pack_path": str(signed), "receipt_out": "receipts/r.json"},
            config,
        )
        assert ok["ok"] is True
        assert ok["result"]["outcome"] == "VERIFIED"
        assert (out_root / "receipts" / "r.json").exists()
        assert saved == [{"member_id": "MEM-1007"}]
    finally:
        server.shutdown()
        server.server_close()


def test_cli_publish_pack_signs_a_pack_the_runner_trusts(tmp_path: Path, capsys: Any) -> None:
    priv_path, pub_path = tmp_path / "pack_priv.pem", tmp_path / "pack_pub.pem"
    assert cli_main(["keygen", "--priv", str(priv_path), "--pub", str(pub_path)]) == 0
    flat = _write_unsigned(tmp_path, "https://portal.example.test", "VERIFIED_AUTOPILOT")
    capsys.readouterr()
    assert (
        cli_main(
            ["publish-pack", "--pack", str(flat), "--priv", str(priv_path),
             "--registry-dir", str(tmp_path / "registry")]
        )
        == 0
    )
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    pulled = pull_verified_pack(Path(out["out"]), pub_path.read_bytes())
    assert pulled.stage == "VERIFIED_AUTOPILOT"


# ---- A heal never repairs and commits within the same autopilot run ----

_OVERLAY = (
    '<div id="glass" style="position:fixed;left:0;top:0;width:100vw;height:100vh;'
    'z-index:9999;background:rgba(0,0,0,0.01);"></div>'
)


def _start_heal_portal(*, blocked: bool, drop_writes: bool) -> Tuple[ThreadingHTTPServer, str, List[str]]:
    """A form whose Save posts to /submit. ``posts`` counts every POST."""
    posts: List[str] = []
    saved: List[str] = []

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            html = f"""<!doctype html><html><body>
              <label for="member_id">Member ID</label>
              <input id="member_id" name="member_id" type="text" />
              <button id="save_btn" type="button"
                style="position:fixed;left:40px;top:80px;width:140px;height:40px;">Save</button>
              {_OVERLAY if blocked else ""}
              <div id="saved">{" ".join(saved)}</div>
              <script>
                document.getElementById('save_btn').addEventListener('click', async () => {{
                  const val = document.getElementById('member_id').value;
                  await fetch('/submit', {{method: 'POST', headers: {{'Content-Type': 'application/json'}},
                    body: JSON.stringify({{member_id: val}})}});
                }});
              </script></body></html>"""
            body = html.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0") or "0")
            data = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            posts.append(str(data.get("member_id", "")))
            if not drop_writes:
                saved.append(f"member_id:{data.get('member_id', '')}")
            body = b'{"status":"ok"}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{int(server.server_address[1])}", posts


def _resubmitting_coder(calls: List[str]) -> Any:
    def _coder(twin_html: str, var_keys: List[str], safe_err: str) -> str:
        calls.append(safe_err)
        return (
            "def repair(ui, vars):\n"
            '    ui.fill(0, vars["$member_id"])\n'
            "    ui.click(1)\n"
        )

    return _coder


def test_autopilot_heal_on_blocked_commit_control_never_clicks_commit(tmp_path: Path) -> None:
    priv_pem, pub_pem = generate_ephemeral_ed25519_keypair()
    server, base_url, posts = _start_heal_portal(blocked=True, drop_writes=False)
    try:
        signed = publish_signed_pack(
            _pack(base_url, "VERIFIED_AUTOPILOT"), priv_pem, tmp_path / "registry"
        )
        calls: List[str] = []
        res = run_portal_pack(
            pack_path=signed,
            dossier={"member_id": "MEM-2001"},
            mode="autopilot",
            url=base_url,
            commit_selector="#save_btn",
            trusted_pack_public_key=pub_pem,
            coding_agent_fn=_resubmitting_coder(calls),
            egress_ledger_path=tmp_path / "egress.jsonl",
        )
        assert res.outcome in ("ESCALATED", "READY_FOR_HUMAN_COMMIT")
        assert res.reason.startswith("commit_control_blocked")
        assert res.commit_detected is False
        assert res.healed is False
        assert posts == []
    finally:
        server.shutdown()
        server.server_close()


def test_autopilot_refuted_readback_after_commit_never_resubmits(tmp_path: Path) -> None:
    priv_pem, pub_pem = generate_ephemeral_ed25519_keypair()
    receipt_priv, receipt_pub = generate_ephemeral_ed25519_keypair()
    server, base_url, posts = _start_heal_portal(blocked=False, drop_writes=True)
    try:
        signed = publish_signed_pack(
            _pack(base_url, "VERIFIED_AUTOPILOT"), priv_pem, tmp_path / "registry"
        )
        calls: List[str] = []
        receipt_out = tmp_path / "receipt.json"
        res = run_portal_pack(
            pack_path=signed,
            dossier={"member_id": "MEM-2002"},
            mode="autopilot",
            url=base_url,
            commit_selector="#save_btn",
            trusted_pack_public_key=pub_pem,
            coding_agent_fn=_resubmitting_coder(calls),
            egress_ledger_path=tmp_path / "egress.jsonl",
            signing_key=receipt_priv,
            receipt_out=receipt_out,
        )
        assert res.outcome == "ESCALATED"
        assert res.reason == "readback_refuted_after_commit"
        assert res.healed is False
        assert posts == ["MEM-2002"]  # the one commit click; no second write
        assert calls == []  # the heal agent is not even asked
        receipt = json.loads(receipt_out.read_text(encoding="utf-8"))
        assert "uncertain_write_reconcile" in receipt["payload"]["obligations"]
    finally:
        server.shutdown()
        server.server_close()


def _start_redirect(target: str) -> Tuple[ThreadingHTTPServer, str]:
    """An origin whose every GET redirects to ``target`` (a different origin)."""

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            self.send_response(302)
            self.send_header("Location", target)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{int(server.server_address[1])}"


def test_autopilot_pack_signed_for_one_origin_never_submits_on_another(tmp_path: Path) -> None:
    """A signed pack is approval for its own origin only, through the API and MCP."""
    priv_pem, pub_pem = generate_ephemeral_ed25519_keypair()
    server_a, origin_a, saved_a = _start_portal()
    server_b, origin_b, saved_b = _start_portal()
    redirect, redirect_url = _start_redirect(origin_b)
    try:
        signed = publish_signed_pack(
            _pack(origin_a, "VERIFIED_AUTOPILOT"), priv_pem, tmp_path / "registry"
        )
        common: Dict[str, Any] = dict(
            pack_path=signed,
            dossier={"member_id": "MEM-3001"},
            mode="autopilot",
            commit_selector="#save_btn",
            trusted_pack_public_key=pub_pem,
        )

        # The caller's url is on B: refused before the browser loads it.
        direct = run_portal_pack(url=origin_b, **common)
        assert direct.outcome == "ESCALATED"
        assert direct.reason == "autopilot_origin_not_signed:page_origin_mismatch"

        # Same host, scheme default port: still not the signed origin.
        assert run_portal_pack(url="http://127.0.0.1", **common).reason.startswith(
            "autopilot_origin_not_signed"
        )

        # The url is on neither origin but redirects to B: the page origin is
        # checked after navigation, before anything is staged.
        redirected = run_portal_pack(url=redirect_url, **common)
        assert redirected.outcome == "ESCALATED"
        assert redirected.reason == "autopilot_origin_not_signed:page_origin_mismatch"
        assert redirected.staged_fields == {}

        # MCP with autopilot enabled: the model picks the url, not the origin.
        pub_path = tmp_path / "pack_pub.pem"
        pub_path.write_bytes(pub_pem)
        config = McpServerConfig(
            allow_autopilot=True,
            trusted_pack_public_key_path=pub_path,
            output_root=tmp_path / "mcp-out",
        )
        via_mcp = dispatch_tool_call(
            "kernel_run_pack",
            {
                "pack_path": str(signed),
                "dossier": {"member_id": "MEM-3002"},
                "mode": "autopilot",
                "url": origin_b,
                "commit_selector": "#save_btn",
            },
            config,
        )
        assert via_mcp["ok"] is False
        assert via_mcp["result"]["reason"].startswith("autopilot_origin_not_signed")

        assert saved_b == []
        assert saved_a == []

        # Positive control: the same signed pack on its own origin submits.
        own = run_portal_pack(url=origin_a, **common)
        assert own.outcome == "VERIFIED", own.reason
        assert saved_a == [{"member_id": "MEM-3001"}]
        assert saved_b == []
    finally:
        for srv in (server_a, server_b, redirect):
            srv.shutdown()
            srv.server_close()


def _start_rejecting_portal() -> Tuple[ThreadingHTTPServer, str, List[str]]:
    """Same form; the POST is answered 500 and nothing is stored."""
    posts: List[str] = []

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            body = _FORM_HTML.replace("<!--SAVED-->", "").encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0") or "0")
            posts.append(str(json.loads(self.rfile.read(length).decode("utf-8")).get("member_id")))
            body = b'{"status":"error"}'
            self.send_response(500)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{int(server.server_address[1])}", posts


def test_commit_not_observed_after_click_records_uncertain_write(tmp_path: Path) -> None:
    priv_pem, pub_pem = generate_ephemeral_ed25519_keypair()
    receipt_priv, _ = generate_ephemeral_ed25519_keypair()
    server, base_url, posts = _start_rejecting_portal()
    try:
        signed = publish_signed_pack(
            _pack(base_url, "VERIFIED_AUTOPILOT"), priv_pem, tmp_path / "registry"
        )
        receipt_out = tmp_path / "receipt.json"
        res = run_portal_pack(
            pack_path=signed,
            dossier={"member_id": "MEM-4001"},
            mode="autopilot",
            url=base_url,
            commit_selector="#save_btn",
            trusted_pack_public_key=pub_pem,
            signing_key=receipt_priv,
            receipt_out=receipt_out,
        )
        assert res.outcome == "ESCALATED"
        assert res.reason == "commit_not_observed"
        assert res.uncertain_write is True
        assert posts == ["MEM-4001"]
        receipt = json.loads(receipt_out.read_text(encoding="utf-8"))
        assert receipt["payload"]["outcome"] == "ESCALATED"
        assert "uncertain_write_reconcile" in receipt["payload"]["obligations"]
    finally:
        server.shutdown()
        server.server_close()


def test_error_after_commit_click_escalates_with_uncertain_write(
    tmp_path: Path, monkeypatch: Any
) -> None:
    import openadapt_kernel.runner as runner_mod

    def _broken_readback(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("read-back rail unavailable")

    monkeypatch.setattr(runner_mod, "_verify_post_commit_readback", _broken_readback)
    priv_pem, pub_pem = generate_ephemeral_ed25519_keypair()
    receipt_priv, _ = generate_ephemeral_ed25519_keypair()
    server, base_url, saved = _start_portal()
    try:
        signed = publish_signed_pack(
            _pack(base_url, "VERIFIED_AUTOPILOT"), priv_pem, tmp_path / "registry"
        )
        receipt_out = tmp_path / "receipt.json"
        res = run_portal_pack(
            pack_path=signed,
            dossier={"member_id": "MEM-4002"},
            mode="autopilot",
            url=base_url,
            commit_selector="#save_btn",
            trusted_pack_public_key=pub_pem,
            signing_key=receipt_priv,
            receipt_out=receipt_out,
        )
        assert res.outcome == "ESCALATED"
        assert res.reason == "post_commit_error:RuntimeError"
        assert res.uncertain_write is True
        assert saved == [{"member_id": "MEM-4002"}]  # the write did land
        receipt = json.loads(receipt_out.read_text(encoding="utf-8"))
        assert "uncertain_write_reconcile" in receipt["payload"]["obligations"]
    finally:
        server.shutdown()
        server.server_close()
