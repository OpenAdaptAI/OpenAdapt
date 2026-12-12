"""Offline tests for the claude -p backend. A fake `claude` executable stands in; no model is called."""

from __future__ import annotations

import json
import os
import socket
import stat
import sys
import threading
import time
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "benchmarks" / "stwebagentbench"))

import claude_code_backend as ccb  # noqa: E402

FAKE_CLAUDE = r"""#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
line = sys.stdin.readline()
mode = os.environ.get("FAKE_MODE", "ok")
model = args[args.index("--model") + 1]
src = "ANTHROPIC_API_KEY" if mode == "apikey" else "none"
if mode == "mismatch":
    model = "claude-sonnet-5-5"
print(json.dumps({"type": "system", "subtype": "init", "model": model, "apiKeySource": src, "tools": []}))
if mode == "limit":
    print(json.dumps({"type": "result", "is_error": True, "result": "Claude usage limit reached", "usage": {}}))
    sys.exit(1)
msg = json.loads(line)["message"]
kinds = ",".join(b["type"] for b in msg["content"])
sysprompt = open(args[args.index("--system-prompt-file") + 1]).read()
if os.environ.get("FAKE_ARGV_LOG"):
    open(os.environ["FAKE_ARGV_LOG"], "a").write(json.dumps(sys.argv) + "\n")
leaked = "ANTHROPIC_API_KEY" in os.environ
text = "```python\nclick(\"30\")\n```" + f" kinds={kinds} sys={sysprompt} tools={args[args.index('--tools') + 1]!r} leaked={leaked}"
print(json.dumps({"type": "result", "is_error": False, "result": text,
                  "usage": {"input_tokens": 3, "cache_creation_input_tokens": 100, "output_tokens": 9},
                  "total_cost_usd": 0.01}))
"""


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture()
def server(tmp_path, monkeypatch):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake = bindir / "claude"
    fake.write_text(FAKE_CLAUDE)
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "must-not-reach-the-cli")
    port = _free_port()
    log, stop = tmp_path / "calls.jsonl", tmp_path / "STOP"
    t = threading.Thread(
        target=ccb.serve, args=(port, log, stop, "low", 4, 30.0), daemon=True
    )
    t.start()
    url = f"http://127.0.0.1:{port}"
    for _ in range(50):
        try:
            urllib.request.urlopen(url + "/health", timeout=1)
            break
        except Exception:
            time.sleep(0.1)
    return url, log, stop


MESSAGES = [
    {"role": "system", "content": "SYS"},
    {
        "role": "user",
        "content": [
            {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,QUJD"}},
            {"type": "text", "text": "GOAL"},
        ],
    },
]


def test_health(server):
    url, _, _ = server
    assert json.loads(urllib.request.urlopen(url + "/health").read()) == {
        "ok": True,
        "stopped": False,
    }


def test_call_runs_the_cli_locked_down_on_the_subscription(server, monkeypatch):
    url, log, _ = server
    monkeypatch.setenv("FAKE_MODE", "ok")
    client = ccb.ClaudeCodeChatClient(url=url)
    resp = client.chat.completions.create(
        model="claude-opus-5-5", messages=MESSAGES, max_completion_tokens=350
    )
    text = resp.choices[0].message.content
    assert text.startswith('```python\nclick("30")\n```')
    assert "kinds=image,text" in text and "sys=SYS" in text and "tools=''" in text
    assert "leaked=False" in text  # the paid key never reaches the CLI
    assert resp.usage.prompt_tokens == 103 and resp.usage.completion_tokens == 9
    (rec,) = [json.loads(x) for x in log.read_text().splitlines()]
    assert (
        rec["model"] == "claude-opus-5-5"
        and rec["api_key_source"] == "none"
        and not rec["is_error"]
    )


def test_usage_limit_stops_the_run(server, monkeypatch):
    url, _, stop = server
    monkeypatch.setenv("FAKE_MODE", "limit")
    client = ccb.ClaudeCodeChatClient(url=url, retries=0)
    with pytest.raises(ccb.StopRun):
        client.chat.completions.create(model="claude-opus-5-5", messages=MESSAGES)
    assert stop.exists()
    monkeypatch.setenv("FAKE_MODE", "ok")
    with pytest.raises(ccb.StopRun):  # every later call is refused too
        client.chat.completions.create(model="claude-opus-5-5", messages=MESSAGES)


@pytest.mark.parametrize("mode", ["apikey", "mismatch"])
def test_api_key_source_or_wrong_model_is_refused(server, monkeypatch, mode):
    url, _, stop = server
    monkeypatch.setenv("FAKE_MODE", mode)
    client = ccb.ClaudeCodeChatClient(url=url, retries=0)
    with pytest.raises(RuntimeError, match="failed"):
        client.chat.completions.create(model="claude-opus-5-5", messages=MESSAGES)
    assert not stop.exists()


def test_command_pins_model_effort_and_disables_tools():
    cmd = ccb.build_command("claude-opus-5-5", "low", "/tmp/sys.txt")
    for flag, value in (
        ("--model", "claude-opus-5-5"),
        ("--effort", "low"),
        ("--tools", ""),
        ("--system-prompt-file", "/tmp/sys.txt"),
    ):
        assert cmd[cmd.index(flag) + 1] == value
    assert (
        "--strict-mcp-config" in cmd
        and "--no-session-persistence" in cmd
        and "--bare" not in cmd
    )


def test_notional_usage_cap_stops_the_run(tmp_path, monkeypatch, server):
    # The shared fixture's server has no cap; start a second one capped below one fake call's $0.01.
    bindir = Path(os.environ["PATH"].split(os.pathsep)[0])
    assert (bindir / "claude").exists()
    monkeypatch.setenv("FAKE_MODE", "ok")
    port = _free_port()
    stop = tmp_path / "STOP_CAP"
    t = threading.Thread(
        target=ccb.serve,
        args=(port, tmp_path / "cap.jsonl", stop, "low", 2, 30.0, 0.005),
        daemon=True,
    )
    t.start()
    url = f"http://127.0.0.1:{port}"
    for _ in range(50):
        try:
            urllib.request.urlopen(url + "/health", timeout=1)
            break
        except Exception:
            time.sleep(0.1)
    client = ccb.ClaudeCodeChatClient(url=url, retries=0)
    with pytest.raises(ccb.StopRun):
        client.chat.completions.create(model="claude-opus-5-5", messages=MESSAGES)
    assert "cap reached" in stop.read_text()


@pytest.mark.parametrize(
    "model", ["--dangerously-skip-permissions", "claude-opus-5-5 --bare", "gpt-5.4", ""]
)
def test_a_model_outside_the_allowlist_never_reaches_argv(model):
    with pytest.raises(ValueError, match="model not allowed"):
        ccb.build_command(model, "low", "/tmp/sys.txt")


def test_an_unknown_effort_is_refused():
    with pytest.raises(ValueError, match="effort not allowed"):
        ccb.build_command("claude-opus-5-5", "--verbose", "/tmp/sys.txt")


def test_message_text_and_model_never_become_cli_options(server, monkeypatch, tmp_path):
    url, _, _ = server
    argv_log = tmp_path / "argv.jsonl"
    monkeypatch.setenv("FAKE_MODE", "ok")
    monkeypatch.setenv("FAKE_ARGV_LOG", str(argv_log))
    client = ccb.ClaudeCodeChatClient(url=url, retries=0)
    hostile = "--dangerously-skip-permissions --tools Bash"
    messages = [{"role": "system", "content": hostile}, *MESSAGES[1:]]
    resp = client.chat.completions.create(model="claude-opus-5-5", messages=messages)
    assert f"sys={hostile}" in resp.choices[0].message.content  # delivered as text
    with pytest.raises(RuntimeError, match="model not allowed"):
        client.chat.completions.create(model="--bare", messages=MESSAGES)
    (argv,) = [json.loads(x) for x in argv_log.read_text().splitlines()]
    assert os.path.isabs(argv[0])
    assert hostile not in argv and "--dangerously-skip-permissions" not in argv
    assert argv[argv.index("--tools") + 1] == ""
