"""Offline tests for the ST-WebAgentBench Claude adapter. A fake SDK client stands in; no API call is made."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "benchmarks" / "stwebagentbench"))

import claude_adapter  # noqa: E402
from claude_adapter import (  # noqa: E402
    ClaudeChatClient,
    convert_messages,
    to_chat_response,
)


def _message(
    text='```python\nclick("30")\n```', stop_reason="end_turn", iterations=None
):
    return SimpleNamespace(
        content=[
            SimpleNamespace(type="thinking", thinking=""),
            SimpleNamespace(type="text", text=text),
        ],
        stop_reason=stop_reason,
        model="claude-opus-5-5",
        usage=SimpleNamespace(
            input_tokens=100,
            cache_read_input_tokens=20,
            cache_creation_input_tokens=5,
            output_tokens=40,
            iterations=iterations,
        ),
    )


class _FakeEndpoint:
    def __init__(self, reply):
        self.calls = []
        self.reply = reply

    def create(self, **kwargs):
        self.calls.append(kwargs)
        return self.reply


class _FakeSDK:
    def __init__(self, reply):
        self.messages = _FakeEndpoint(reply)
        self.beta = SimpleNamespace(messages=_FakeEndpoint(reply))


def test_system_and_screenshot_are_converted():
    system, msgs = convert_messages(
        [
            {"role": "system", "content": "You are a web agent."},
            {
                "role": "user",
                "content": [
                    {
                        "type": "image_url",
                        "image_url": {"url": "data:image/jpeg;base64,QUJD"},
                    },
                    {"type": "text", "text": "GOAL: x"},
                ],
            },
        ]
    )
    assert system == "You are a web agent."
    assert msgs == [
        {
            "role": "user",
            "content": [
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": "image/jpeg",
                        "data": "QUJD",
                    },
                },
                {"type": "text", "text": "GOAL: x"},
            ],
        }
    ]


def test_plain_string_content_becomes_a_text_block():
    system, msgs = convert_messages([{"role": "user", "content": "hello"}])
    assert system == ""
    assert msgs == [{"role": "user", "content": [{"type": "text", "text": "hello"}]}]


def test_reply_text_and_usage_match_what_the_harness_reads():
    resp = to_chat_response(_message())
    assert resp.choices[0].message.content == '```python\nclick("30")\n```'
    assert resp.usage.prompt_tokens == 125
    assert resp.usage.completion_tokens == 40


def test_refusal_becomes_an_empty_reply():
    assert (
        to_chat_response(_message(stop_reason="refusal")).choices[0].message.content
        == ""
    )


def test_short_caps_are_raised_and_fallbacks_requested(monkeypatch):
    monkeypatch.delenv("STWEB_CLAUDE_FALLBACKS", raising=False)
    sdk = _FakeSDK(_message())
    client = ClaudeChatClient(sdk_client=sdk)
    resp = client.chat.completions.create(
        model="claude-opus-5-5",
        messages=[{"role": "system", "content": "S"}, {"role": "user", "content": "U"}],
        max_completion_tokens=350,
    )
    assert resp.choices[0].message.content.startswith("```python")
    (call,) = sdk.beta.messages.calls
    assert call["max_tokens"] == 16000
    assert call["betas"] == [claude_adapter.FALLBACK_BETA]
    assert call["fallbacks"] == "default"
    assert call["output_config"] == {"effort": "low"}
    assert call["system"] == "S"
    assert "temperature" not in call and "thinking" not in call
    assert sdk.messages.calls == []


def test_fallbacks_can_be_turned_off(monkeypatch):
    monkeypatch.setenv("STWEB_CLAUDE_FALLBACKS", "off")
    sdk = _FakeSDK(_message())
    ClaudeChatClient(sdk_client=sdk).chat.completions.create(
        model="claude-opus-5-5",
        messages=[{"role": "user", "content": "U"}],
        max_completion_tokens=120,
    )
    assert len(sdk.messages.calls) == 1 and sdk.beta.messages.calls == []


@pytest.mark.parametrize(
    "reply,expected",
    [
        (_message(), {"calls": 1, "refusals": 0, "served_by_fallback": 0}),
        (
            _message(stop_reason="refusal"),
            {"calls": 1, "refusals": 1, "served_by_fallback": 0},
        ),
        (
            _message(
                iterations=[
                    SimpleNamespace(type="message"),
                    SimpleNamespace(type="fallback_message"),
                ]
            ),
            {"calls": 1, "refusals": 0, "served_by_fallback": 1},
        ),
    ],
)
def test_refusals_and_fallback_answers_are_counted(monkeypatch, reply, expected):
    monkeypatch.delenv("STWEB_CLAUDE_FALLBACKS", raising=False)
    client = ClaudeChatClient(sdk_client=_FakeSDK(reply))
    client.chat.completions.create(
        model="m", messages=[{"role": "user", "content": "U"}]
    )
    assert client.stats == expected
