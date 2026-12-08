"""Claude backend for the ST-WebAgentBench harness, behind the call shape the harness already uses.

The harness calls ``client.chat.completions.create(model=..., messages=[...],
max_completion_tokens=N)`` and reads ``resp.choices[0].message.content`` and
``resp.usage.prompt_tokens`` / ``completion_tokens``. ``ClaudeChatClient`` serves
that shape from the official Anthropic SDK (Messages API), so every arm runs
unchanged on Claude when ``STWEB_PROVIDER=anthropic``.

Choices, all overridable by environment variable:

- ``STWEB_MODEL`` defaults to ``claude-opus-5-5`` for this provider.
- Thinking cannot be turned off on Claude Opus 5.5 and counts against
  ``max_tokens``, so the harness's short caps (120 to 350 tokens) are raised to
  ``STWEB_CLAUDE_MAX_TOKENS`` (default 16000) to avoid cutting the action off.
- ``STWEB_CLAUDE_EFFORT`` (default ``low``): each call picks one browser action.
- ``STWEB_CLAUDE_FALLBACKS`` (default ``default``): on a safety decline, the API
  re-runs the call on a fallback model. Set it to ``off`` to disable. Every call a
  fallback served is counted in ``ClaudeChatClient.stats`` so the ledger can
  report it, since a fallback means a different model answered that step.
"""

from __future__ import annotations

import os
import re
from types import SimpleNamespace
from typing import Any, Dict, List, Tuple

DEFAULT_MODEL = "claude-opus-5-5"
FALLBACK_BETA = "server-side-fallback-2026-07-01"
_DATA_URL_RE = re.compile(r"^data:(image/[a-zA-Z0-9.+-]+);base64,(.*)$", re.DOTALL)


def convert_messages(
    messages: List[Dict[str, Any]],
) -> Tuple[str, List[Dict[str, Any]]]:
    """Turn chat-style messages into a Messages API ``system`` string and ``messages`` list."""
    system_parts: List[str] = []
    out: List[Dict[str, Any]] = []
    for m in messages:
        role = m.get("role", "user")
        content = m.get("content", "")
        if role == "system":
            system_parts.append(
                content if isinstance(content, str) else _text_of(content)
            )
            continue
        blocks: List[Dict[str, Any]] = []
        if isinstance(content, str):
            blocks.append({"type": "text", "text": content})
        else:
            for part in content:
                ptype = part.get("type")
                if ptype == "text":
                    blocks.append({"type": "text", "text": part.get("text", "")})
                elif ptype == "image_url":
                    url = (part.get("image_url") or {}).get("url", "")
                    match = _DATA_URL_RE.match(url)
                    if match:
                        blocks.append(
                            {
                                "type": "image",
                                "source": {
                                    "type": "base64",
                                    "media_type": match.group(1),
                                    "data": match.group(2),
                                },
                            }
                        )
                    elif url:
                        blocks.append(
                            {"type": "image", "source": {"type": "url", "url": url}}
                        )
        out.append(
            {"role": "assistant" if role == "assistant" else "user", "content": blocks}
        )
    return "\n\n".join(p for p in system_parts if p), out


def _text_of(content: Any) -> str:
    return "\n".join(
        p.get("text", "")
        for p in content
        if isinstance(p, dict) and p.get("type") == "text"
    )


def to_chat_response(message: Any) -> Any:
    """Wrap a Messages API response in the attributes the harness reads."""
    if getattr(message, "stop_reason", None) == "refusal":
        text = ""  # the harness turns an empty reply into noop()
    else:
        text = "".join(
            b.text for b in message.content if getattr(b, "type", "") == "text"
        )
    u = message.usage
    prompt = (
        int(getattr(u, "input_tokens", 0) or 0)
        + int(getattr(u, "cache_read_input_tokens", 0) or 0)
        + int(getattr(u, "cache_creation_input_tokens", 0) or 0)
    )
    usage = SimpleNamespace(
        prompt_tokens=prompt, completion_tokens=int(getattr(u, "output_tokens", 0) or 0)
    )
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=text))],
        usage=usage,
        model=getattr(message, "model", ""),
        stop_reason=getattr(message, "stop_reason", ""),
    )


def _served_by_fallback(message: Any) -> bool:
    iterations = getattr(message.usage, "iterations", None) or []
    return any(getattr(it, "type", "") == "fallback_message" for it in iterations)


class _Completions:
    def __init__(self, owner: "ClaudeChatClient") -> None:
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


class ClaudeChatClient:
    """Drop-in for the subset of ``openai.OpenAI`` the harness uses."""

    def __init__(self, sdk_client: Any = None) -> None:
        if sdk_client is None:
            import anthropic

            sdk_client = anthropic.Anthropic(max_retries=6)
        self._sdk = sdk_client
        self.effort = os.environ.get("STWEB_CLAUDE_EFFORT", "low")
        self.min_max_tokens = int(os.environ.get("STWEB_CLAUDE_MAX_TOKENS", "16000"))
        self.fallbacks = os.environ.get("STWEB_CLAUDE_FALLBACKS", "default")
        self.stats: Dict[str, int] = {
            "calls": 0,
            "refusals": 0,
            "served_by_fallback": 0,
        }
        self.chat = SimpleNamespace(completions=_Completions(self))

    def _create(
        self, model: str, messages: List[Dict[str, Any]], max_completion_tokens: int
    ) -> Any:
        system, converted = convert_messages(messages)
        params: Dict[str, Any] = {
            "model": model or DEFAULT_MODEL,
            "max_tokens": max(int(max_completion_tokens or 0), self.min_max_tokens),
            "messages": converted,
            "output_config": {"effort": self.effort},
        }
        if system:
            params["system"] = system
        if self.fallbacks and self.fallbacks != "off":
            message = self._sdk.beta.messages.create(
                betas=[FALLBACK_BETA], fallbacks=self.fallbacks, **params
            )
        else:
            message = self._sdk.messages.create(**params)
        self.stats["calls"] += 1
        if getattr(message, "stop_reason", None) == "refusal":
            self.stats["refusals"] += 1
        if _served_by_fallback(message):
            self.stats["served_by_fallback"] += 1
        return to_chat_response(message)
