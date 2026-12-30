"""Allowlist sanitizer for outbound drift queries and untrusted web excerpts.

Production boundary: never transmit screenshots, raw logs, file paths, customer
identifiers, emails, tokens, or PHI to any external search API. Only allowlisted
public package/app names, version strings, and short symbol/error-class tokens
may leave the machine.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

_PACKAGE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_VERSION_RE = re.compile(r"^[0-9]+(?:\.[0-9A-Za-z_-]+){0,5}$")
_TOKEN_RE = re.compile(r"^[A-Za-z0-9_.:+-]{2,64}$")

# Patterns that must NEVER appear in an outbound search query.
_FORBIDDEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("email", re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")),
    ("unix_path", re.compile(r"(?:/Users/|/home/|/var/|/tmp/|/etc/|/opt/)")),
    ("windows_path", re.compile(r"[A-Za-z]:\\")),
    ("ipv4", re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")),
    ("ssn_like", re.compile(r"\b\d{3}-\d{2}-\d{4}\b")),
    ("secret_token", re.compile(r"\b(?:sk-|ghp_|gho_|xoxb-|AKIA)[A-Za-z0-9_-]{8,}\b")),
    ("long_hex", re.compile(r"\b[0-9a-fA-F]{32,}\b")),
)

# Control characters and prompt-injection delimiters to neutralize in retrieved text.
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_PROMPT_INJECTION_RE = re.compile(
    r"(?i)(ignore\s+previous\s+instructions|system\s*:\s*|<\s*/?\s*system\s*>|```)"
)


class SanitizationError(ValueError):
    """Raised when an outbound drift query contains disallowed or sensitive text."""


@dataclass(frozen=True)
class SanitizedSignature:
    """Strictly allowlisted failure signature safe to send to public web search."""

    package: str
    old_version: str
    new_version: str
    symbols: tuple[str, ...]
    platform_hint: str = ""

    def to_query(self) -> str:
        """Build a descriptive, sanitized search query string."""
        parts = [self.package]
        if (
            self.old_version
            and self.new_version
            and self.old_version != self.new_version
        ):
            parts.append(f"{self.old_version} {self.new_version}")
        elif self.new_version:
            parts.append(self.new_version)
        parts.extend(self.symbols[:4])
        if self.platform_hint:
            parts.append(self.platform_hint)
        parts.append("release notes changelog breaking change")
        query = " ".join(parts)
        # Validate non-version tokens so 4-part PEP 440 versions (e.g. 4.12.0.88)
        # do not false-positive against the IPv4 filter.
        assert_safe_outbound_text(
            query,
            allowed_versions=tuple(
                v for v in (self.old_version, self.new_version) if v
            ),
        )
        return query


def assert_safe_outbound_text(
    text: str, *, allowed_versions: tuple[str, ...] = ()
) -> str:
    """Reject any text that matches forbidden PII, path, or secret patterns."""
    if len(text) > 300:
        raise SanitizationError(
            f"Outbound query too long ({len(text)} chars > 300); refusing to send raw logs."
        )
    if "\n" in text or "\r" in text:
        raise SanitizationError("Outbound query must be single-line (no raw logs).")
    scrubbed = text
    for ver in allowed_versions:
        if ver and _VERSION_RE.match(ver):
            scrubbed = scrubbed.replace(ver, "<ver>")
    for label, pattern in _FORBIDDEN_PATTERNS:
        if pattern.search(scrubbed):
            raise SanitizationError(
                f"Outbound query matched forbidden pattern '{label}'; refusing egress."
            )
    return text


def sanitize_signature(
    package: str,
    old_version: str = "",
    new_version: str = "",
    symbols: tuple[str, ...] | list[str] = (),
    platform_hint: str = "",
) -> SanitizedSignature:
    """Validate and normalize a failure signature against strict allowlists."""
    pkg = package.strip()
    if not _PACKAGE_RE.match(pkg):
        raise SanitizationError(f"Invalid public package/app name: {package!r}")

    old_v = old_version.strip()
    if old_v and not _VERSION_RE.match(old_v):
        raise SanitizationError(f"Invalid old_version: {old_version!r}")

    new_v = new_version.strip()
    if new_v and not _VERSION_RE.match(new_v):
        raise SanitizationError(f"Invalid new_version: {new_version!r}")

    clean_symbols: list[str] = []
    for raw in symbols:
        tok = raw.strip()
        if not tok:
            continue
        assert_safe_outbound_text(tok)
        if not _TOKEN_RE.match(tok):
            raise SanitizationError(f"Disallowed symbol/error token: {raw!r}")
        clean_symbols.append(tok)

    clean_hint = platform_hint.strip()
    if clean_hint:
        assert_safe_outbound_text(clean_hint)
        if not re.match(r"^[A-Za-z0-9 ._/-]{1,48}$", clean_hint):
            raise SanitizationError(f"Disallowed platform_hint: {platform_hint!r}")

    sig = SanitizedSignature(
        package=pkg,
        old_version=old_v,
        new_version=new_v,
        symbols=tuple(clean_symbols),
        platform_hint=clean_hint,
    )
    # Validate the assembled query as well.
    sig.to_query()
    return sig


def sanitize_untrusted_excerpt(text: str, max_chars: int = 400) -> str:
    """Clean untrusted web text for safe display in Markdown reports.

    Strips control characters, flattens code fences, and redacts obvious prompt
    injection markers so retrieved text is rendered strictly as quoted data.
    """
    cleaned = _CONTROL_CHARS_RE.sub("", text)
    cleaned = " ".join(cleaned.split())
    cleaned = _PROMPT_INJECTION_RE.sub("[redacted-markup]", cleaned)
    if len(cleaned) > max_chars:
        cleaned = cleaned[: max_chars - 1].rstrip() + "…"
    return cleaned
