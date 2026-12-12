"""Claude Code backend: model calls go through the ``claude -p`` CLI on the operator's machine.

Two halves:

- ``serve`` (run on the operator's machine) is a small HTTP server on
  127.0.0.1. For each request it runs one non-interactive ``claude -p`` call
  with the model and effort pinned, every built-in tool and MCP server
  disabled, no user or project settings, no session persistence, and the
  harness's own system prompt in place of Claude Code's. The screenshot goes in
  as an image block through ``--input-format stream-json``. ``ANTHROPIC_API_KEY``
  and ``ANTHROPIC_AUTH_TOKEN`` are removed from the CLI's environment, so it runs
  on the signed-in subscription and never on a paid API key; a call that reports
  any API-key source is refused. Each call is logged (time, latency, model,
  tokens, error) to a JSONL file. A usage-limit or rate-limit error writes a stop
  file, and ``run_ec2.sh`` aborts the run when it appears, instead of retrying on
  a paid key.
- The same server answers ``POST /v1/chat/completions`` in the OpenAI shape, so
  the benchmark's own LLM judge (``llm_fuzzy_match`` and ``llm_ua_match``, which
  build ``openai.OpenAI()`` and so honour ``OPENAI_BASE_URL``) runs on the
  subscription too. Whatever model the judge asks for (upstream hardcodes
  ``gpt-4-1106-preview``) is ignored: every judge call runs on the operator's
  ``--eval-model`` and is logged with ``"role": "evaluator"``.
- ``ClaudeCodeChatClient`` (used by the harness on each test instance) posts the
  harness's chat-style call to that server, which an SSH reverse tunnel exposes
  on the instance's 127.0.0.1, and returns the shape the harness reads. While
  the tunnel is down (the operator's IP changed, say) it keeps reconnecting for
  up to 90 s; a limit reply stops the run at once.

    python benchmarks/stwebagentbench/claude_code_backend.py serve --port 18765 --log calls.jsonl --stop-file STOP
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
from claude_adapter import convert_messages  # noqa: E402

DEFAULT_MODEL = "claude-opus-5-5"
DEFAULT_EVAL_MODEL = "claude-haiku-5-5"
# A request names its model; only these reach the CLI's argv. Effort comes from
# the operator's command line and is checked against the CLI's levels.
ALLOWED_MODELS = (
    "claude-opus-5-5",
    "claude-sonnet-5-5",
    "claude-haiku-5-5",
    "claude-fable-5-1",
)
EFFORTS = ("low", "medium", "high", "xhigh", "max")
DEFAULT_URL = "http://127.0.0.1:18765"
_LIMIT_RE = re.compile(
    r"(usage limit|rate limit|limit reached|too many requests|overloaded|quota|session limit)",
    re.I,
)
_STRIPPED_ENV = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL")


class StopRun(RuntimeError):
    """The subscription hit a limit; the run must stop rather than fall back to a paid key."""


def pinned_model(requested: str) -> str:
    """The allowlisted model ID equal to ``requested``; anything else is refused.

    The returned string is the module's own constant, so nothing a request sends
    is ever placed in the CLI's argv.
    """
    for model in ALLOWED_MODELS:
        if model == requested:
            return model
    raise ValueError(f"model not allowed: {requested[:80]!r}")


def claude_executable() -> str:
    """Absolute path of the ``claude`` CLI on PATH; refuse to run without one."""
    path = shutil.which("claude")
    if not path or not os.path.isabs(path):
        raise FileNotFoundError("claude CLI not found on PATH")
    return path


def build_command(
    model: str, effort: str, system_file: str, executable: str = "claude"
) -> List[str]:
    """The fixed argv for one call.

    The system prompt is passed as a file, never as an argument, so a message's
    text can't become a CLI option.
    """
    model = pinned_model(model)
    if effort not in EFFORTS:
        raise ValueError(f"effort not allowed: {effort!r}")
    return [
        executable,
        "-p",
        "--model",
        model,
        "--effort",
        effort,
        "--tools",
        "",
        "--strict-mcp-config",
        "--setting-sources",
        "",
        "--no-session-persistence",
        "--system-prompt-file",
        system_file,
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
        "--verbose",
    ]


def build_input(messages: List[Dict[str, Any]]) -> str:
    """One stream-json user turn holding every non-system message's blocks, in order."""
    blocks: List[Dict[str, Any]] = []
    for m in messages:
        blocks.extend(m["content"])
    return (
        json.dumps({"type": "user", "message": {"role": "user", "content": blocks}})
        + "\n"
    )


def parse_output(stdout: str) -> Dict[str, Any]:
    """Pull the final result, usage and auth source out of the CLI's stream-json events."""
    events: List[Dict[str, Any]] = []
    for line in stdout.splitlines():
        line = line.strip()
        if line.startswith("{"):
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    init = next(
        (e for e in events if e.get("type") == "system" and e.get("subtype") == "init"),
        {},
    )
    result = next((e for e in reversed(events) if e.get("type") == "result"), {})
    usage = result.get("usage") or {}
    prompt = sum(
        int(usage.get(k) or 0)
        for k in (
            "input_tokens",
            "cache_read_input_tokens",
            "cache_creation_input_tokens",
        )
    )
    return {
        "content": result.get("result") or "",
        "is_error": bool(result.get("is_error")) or not result,
        "prompt_tokens": prompt,
        "completion_tokens": int(usage.get("output_tokens") or 0),
        "model": init.get("model", ""),
        "api_key_source": init.get("apiKeySource", ""),
        "notional_cost_usd": float(result.get("total_cost_usd") or 0.0),
    }


def run_claude(
    payload: Dict[str, Any],
    effort: str,
    timeout_s: float,
    cwd: str,
    model: Optional[str] = None,
) -> Dict[str, Any]:
    """One ``claude -p`` call; ``model`` overrides the request's model (the judge route)."""
    system, converted = convert_messages(payload.get("messages") or [])
    model = pinned_model(model or str(payload.get("model") or DEFAULT_MODEL))
    env = {k: v for k, v in os.environ.items() if k not in _STRIPPED_ENV}
    with tempfile.TemporaryDirectory(prefix="stweb-sys-") as tmp:
        system_file = os.path.join(tmp, "system.txt")
        with open(system_file, "w", encoding="utf-8") as f:
            f.write(system or "You are a helpful assistant.")
        proc = subprocess.run(
            build_command(model, effort, system_file, claude_executable()),
            input=build_input(converted),
            capture_output=True,
            text=True,
            env=env,
            cwd=cwd,
            timeout=timeout_s,
        )
    out = parse_output(proc.stdout)
    out["returncode"] = proc.returncode
    out["requested_model"] = model
    if out["api_key_source"] not in ("", "none"):
        out["is_error"] = True
        out["content"] = ""
        out["error"] = f"refused: CLI reported API key source {out['api_key_source']!r}"
    elif out["is_error"]:
        out["error"] = (out["content"] or proc.stderr or "no result")[:300]
    if out["model"] and out["model"] != model:
        out["is_error"] = True
        out["error"] = f"model mismatch: asked {model!r}, CLI ran {out['model']!r}"
    return out


def serve(
    port: int,
    log_path: Path,
    stop_file: Path,
    effort: str,
    max_parallel: int,
    timeout_s: float,
    max_notional_usd: float = 0.0,
    eval_model: str = DEFAULT_EVAL_MODEL,
) -> None:
    eval_model = pinned_model(eval_model)
    sem = threading.Semaphore(max_parallel)
    log_lock = threading.Lock()
    spent = {"notional_usd": 0.0}
    cwd = tempfile.mkdtemp(
        prefix="stweb-claude-code-"
    )  # empty: no CLAUDE.md, no project settings

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            return

        def do_GET(self) -> None:  # noqa: N802
            if self.path.rstrip("/") == "/health":
                self._reply(200, {"ok": True, "stopped": stop_file.exists()})
            else:
                self._reply(404, {"error": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            body = self.rfile.read(int(self.headers.get("Content-Length", "0") or 0))
            path = self.path.rstrip("/")
            if path not in ("/v1/chat", "/v1/chat/completions"):
                self._reply(404, {"error": "not found"})
                return
            evaluator = path == "/v1/chat/completions"
            if stop_file.exists():
                self._reply(503, {"error": "run stopped: subscription limit"})
                return
            t0 = time.time()
            client_model = ""
            try:
                payload = json.loads(body)
                client_model = str(payload.get("model") or "")[:80]
                with sem:
                    out = run_claude(
                        payload,
                        effort,
                        timeout_s,
                        cwd,
                        model=eval_model if evaluator else None,
                    )
            except Exception as exc:  # report, never crash the server
                out = {
                    "is_error": True,
                    "error": f"{type(exc).__name__}: {exc}"[:300],
                    "content": "",
                }
            out["latency_s"] = round(time.time() - t0, 2)
            out["role"] = "evaluator" if evaluator else "agent"
            if evaluator:
                # Logged only; the judge's requested model never reaches the CLI.
                out["client_model"] = client_model
            limit = bool(
                out.get("is_error") and _LIMIT_RE.search(str(out.get("error", "")))
            )
            with log_lock:
                spent["notional_usd"] += float(out.get("notional_cost_usd") or 0.0)
                out["cumulative_notional_usd"] = round(spent["notional_usd"], 4)
            if max_notional_usd and spent["notional_usd"] > max_notional_usd:
                # Usage cap set by the operator: stop the run like a subscription limit.
                out["error"] = (
                    f"notional usage cap reached: ${spent['notional_usd']:.2f} > ${max_notional_usd:.2f}"
                )
                limit = True
            if limit:
                stop_file.write_text(
                    json.dumps(
                        {
                            "utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                            **out,
                        }
                    )
                )
            with log_lock, log_path.open("a", encoding="utf-8") as f:
                rec = {k: v for k, v in out.items() if k != "content"}
                rec["utc"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                f.write(json.dumps(rec) + "\n")
            code = 503 if limit else (502 if out.get("is_error") else 200)
            if evaluator:
                self._reply(code, openai_completion(out, eval_model))
            else:
                self._reply(code, out)

        def _reply(self, code: int, obj: Dict[str, Any]) -> None:
            data = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()


def openai_completion(out: Dict[str, Any], model: str) -> Dict[str, Any]:
    """One call's result as an OpenAI ``chat.completion`` (or ``error``) body."""
    if out.get("is_error"):
        return {
            "error": {
                "message": str(out.get("error") or "claude -p call failed"),
                "type": "server_error",
            }
        }
    prompt = int(out.get("prompt_tokens") or 0)
    completion = int(out.get("completion_tokens") or 0)
    return {
        "id": f"chatcmpl-claude-code-{time.time_ns()}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": out.get("content", "")},
                "finish_reason": "stop",
            }
        ],
        "usage": {
            "prompt_tokens": prompt,
            "completion_tokens": completion,
            "total_tokens": prompt + completion,
        },
    }


class _Completions:
    def __init__(self, owner: "ClaudeCodeChatClient") -> None:
        self._owner = owner

    def create(
        self,
        *,
        model: str = "",
        messages: Any = None,
        max_completion_tokens: int = 0,
        **_: Any,
    ) -> Any:
        return self._owner._create(model, messages or [], max_completion_tokens)


class ClaudeCodeChatClient:
    """The subset of ``openai.OpenAI`` the harness uses, served by the controller's ``claude -p``."""

    def __init__(
        self,
        url: Optional[str] = None,
        retries: int = 2,
        reconnect_s: float = 90.0,
        backoff_s: float = 1.0,
    ) -> None:
        self.url = (
            url or os.environ.get("STWEB_CLAUDE_CODE_URL") or DEFAULT_URL
        ).rstrip("/") + "/v1/chat"
        self.retries = retries
        self.reconnect_s = reconnect_s
        self.backoff_s = backoff_s
        # The server is always on loopback (directly or through the tunnel): never use a proxy.
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self.stats: Dict[str, int] = {"calls": 0, "errors": 0}
        self.chat = SimpleNamespace(completions=_Completions(self))

    def _create(
        self, model: str, messages: List[Dict[str, Any]], max_completion_tokens: int
    ) -> Any:
        body = json.dumps(
            {
                "model": model,
                "messages": messages,
                "max_completion_tokens": max_completion_tokens,
            }
        ).encode()
        last = ""
        failures = 0
        drops = 0
        deadline = time.monotonic() + self.reconnect_s
        while True:
            req = urllib.request.Request(
                self.url, data=body, headers={"Content-Type": "application/json"}
            )
            try:
                with self._opener.open(req, timeout=300) as resp:
                    out = json.loads(resp.read())
                self.stats["calls"] += 1
                return SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            message=SimpleNamespace(content=out.get("content", ""))
                        )
                    ],
                    usage=SimpleNamespace(
                        prompt_tokens=int(out.get("prompt_tokens") or 0),
                        completion_tokens=int(out.get("completion_tokens") or 0),
                    ),
                )
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode(errors="replace")[:300]
                if exc.code in (429, 503):  # a limit: stop now, never retry
                    raise StopRun(detail) from exc
                last = f"HTTP {exc.code}: {detail}"
            except (
                urllib.error.URLError,  # refused, or timed out connecting
                ConnectionError,  # reset or refused mid-request
                http.client.RemoteDisconnected,
            ) as exc:
                # The tunnel is down: keep reconnecting until the deadline.
                last = f"{type(exc).__name__}: {exc}"
                pause = min(self.backoff_s * 2**drops, 10.0)
                drops += 1
                if time.monotonic() + pause < deadline:
                    time.sleep(pause)
                    continue
            except Exception as exc:  # e.g. a read timeout on a call the server ran
                last = f"{type(exc).__name__}: {exc}"
            failures += 1
            if failures > self.retries:
                break
            time.sleep(2 * failures)
        self.stats["errors"] += 1
        raise RuntimeError(f"claude -p call failed: {last}")


def main() -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve")
    s.add_argument("--port", type=int, default=18765)
    s.add_argument("--log", type=Path, required=True)
    s.add_argument("--stop-file", type=Path, required=True)
    s.add_argument(
        "--effort",
        default=os.environ.get("STWEB_CLAUDE_EFFORT", "low"),
        choices=EFFORTS,
    )
    s.add_argument("--max-parallel", type=int, default=9)
    s.add_argument("--timeout", type=float, default=240.0)
    s.add_argument(
        "--max-notional-usd",
        type=float,
        default=0.0,
        help="stop the run past this total; 0 = no cap",
    )
    s.add_argument(
        "--eval-model",
        default=os.environ.get("STWEB_EVAL_MODEL", DEFAULT_EVAL_MODEL),
        choices=ALLOWED_MODELS,
        help="model for the benchmark's LLM judge on /v1/chat/completions",
    )
    a = ap.parse_args()
    serve(
        a.port,
        a.log,
        a.stop_file,
        a.effort,
        a.max_parallel,
        a.timeout,
        a.max_notional_usd,
        a.eval_model,
    )


if __name__ == "__main__":
    main()
