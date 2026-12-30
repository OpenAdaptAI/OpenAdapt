"""Zero-dependency stdlib Exa REST client with spend ledger, caps, and caching.

Uses only current Exa endpoints (as of Dec 2026):
- ``POST /search`` (Auto or Deep search, optional ``contents.snapshotAsOf``)
- ``POST /contents`` (full text retrieval for selected URLs)

Never calls deprecated ``/findSimilar`` or retired ``/research`` (HTTP 410).
Every live API call is logged to a local JSONL ledger and checked against both
daily (default $5.00) and total/sprint (default $15.00) spend caps.
"""

from __future__ import annotations

import hashlib
import json
import os
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

EXA_API_BASE = "https://api.exa.ai"

# Conservative per-call USD estimates for spend-cap enforcement.
COST_ESTIMATES_USD: dict[str, float] = {
    "/search:auto": 0.005,
    "/search:deep": 0.015,
    "/contents": 0.005,
    "/agent:medium": 0.10,
}

DEFAULT_DAILY_CAP_USD = 5.0
DEFAULT_TOTAL_CAP_USD = 15.0

DEPRECATED_ENDPOINTS = frozenset({"/findSimilar", "/research"})


class ExaBudgetExceededError(RuntimeError):
    """Raised when a live Exa call would exceed the configured daily or total cap."""


class ExaAuthError(RuntimeError):
    """Raised when EXA_API_KEY is missing or rejected by the API."""


class ExaDeprecatedEndpointError(ValueError):
    """Raised if caller attempts to use a deprecated or retired Exa endpoint."""


class ExaConfirmationRequiredError(RuntimeError):
    """Raised when an Agent/Websets call is attempted without explicit --confirm."""


@dataclass(frozen=True)
class ExaSearchResponse:
    """Normalized result from an Exa /search call."""

    results: list[dict[str, Any]]
    estimated_usd: float
    cached: bool
    snapshot_requested: str | None = None
    snapshot_fallback: bool = False
    raw_cost_usd: float | None = None


def default_ledger_path() -> Path:
    env_path = os.environ.get("OPENADAPT_EXA_LEDGER")
    if env_path:
        return Path(env_path).expanduser()
    return Path.home() / ".openadapt" / "exa_spend_ledger.jsonl"


def default_cache_dir() -> Path:
    env_path = os.environ.get("OPENADAPT_EXA_CACHE_DIR")
    if env_path:
        return Path(env_path).expanduser()
    return Path.home() / ".openadapt" / "exa_cache"


class SpendLedger:
    """Append-only JSONL ledger enforcing daily and sprint/total USD caps."""

    def __init__(
        self,
        path: Path | None = None,
        daily_cap_usd: float | None = None,
        total_cap_usd: float | None = None,
    ) -> None:
        self.path = path or default_ledger_path()
        self.daily_cap_usd = (
            daily_cap_usd
            if daily_cap_usd is not None
            else float(
                os.environ.get("OPENADAPT_EXA_DAILY_CAP_USD", DEFAULT_DAILY_CAP_USD)
            )
        )
        self.total_cap_usd = (
            total_cap_usd
            if total_cap_usd is not None
            else float(
                os.environ.get("OPENADAPT_EXA_TOTAL_CAP_USD", DEFAULT_TOTAL_CAP_USD)
            )
        )

    def read_entries(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        entries: list[dict[str, Any]] = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                entries.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        return entries

    def totals(self, now: datetime | None = None) -> tuple[float, float, int]:
        """Return (today_usd, total_usd, live_call_count)."""
        ref = now or datetime.now(timezone.utc)
        today_prefix = ref.strftime("%Y-%m-%d")
        today_usd = 0.0
        total_usd = 0.0
        live_calls = 0
        for entry in self.read_entries():
            cost = float(entry.get("estimated_usd", 0.0))
            if not entry.get("cached", False):
                total_usd += cost
                live_calls += 1
                if str(entry.get("timestamp", "")).startswith(today_prefix):
                    today_usd += cost
        return round(today_usd, 6), round(total_usd, 6), live_calls

    def check_budget(self, next_cost_usd: float, now: datetime | None = None) -> None:
        today_usd, total_usd, _ = self.totals(now=now)
        if today_usd + next_cost_usd > self.daily_cap_usd + 1e-9:
            raise ExaBudgetExceededError(
                f"Exa daily cap exceeded: spent ${today_usd:.4f} today + "
                f"${next_cost_usd:.4f} > ${self.daily_cap_usd:.2f}/day cap."
            )
        if total_usd + next_cost_usd > self.total_cap_usd + 1e-9:
            raise ExaBudgetExceededError(
                f"Exa sprint/total cap exceeded: spent ${total_usd:.4f} total + "
                f"${next_cost_usd:.4f} > ${self.total_cap_usd:.2f} cap."
            )

    def record(
        self,
        *,
        tool: str,
        endpoint: str,
        query_count: int,
        estimated_usd: float,
        cached: bool,
        case_id: str = "",
        status: str = "ok",
    ) -> dict[str, Any]:
        entry = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "tool": tool,
            "endpoint": endpoint,
            "query_count": query_count,
            "estimated_usd": round(estimated_usd, 6),
            "cached": cached,
            "case_id": case_id,
            "status": status,
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, sort_keys=True) + "\n")
        return entry


TransportFn = Callable[
    [str, dict[str, Any], dict[str, str]], tuple[int, dict[str, Any]]
]


def _urllib_transport(
    url: str, payload: dict[str, Any], headers: dict[str, str]
) -> tuple[int, dict[str, Any]]:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = resp.read().decode("utf-8")
            return resp.status, json.loads(body) if body else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            parsed = {"error": raw}
        return exc.code, parsed


class ExaClient:
    """Minimal stdlib Exa client with disk caching, spend ledger, and Snapshot fallback."""

    def __init__(
        self,
        api_key: str | None = None,
        *,
        ledger: SpendLedger | None = None,
        cache_dir: Path | None = None,
        transport: TransportFn | None = None,
        tool_name: str = "openadapt-drift",
    ) -> None:
        self.api_key = (
            api_key if api_key is not None else os.environ.get("EXA_API_KEY", "")
        )
        self.ledger = ledger or SpendLedger()
        self.cache_dir = cache_dir or default_cache_dir()
        self._transport = transport or _urllib_transport
        self.tool_name = tool_name

    def _cache_path(self, endpoint: str, payload: dict[str, Any]) -> Path:
        canonical = json.dumps(
            {"endpoint": endpoint, "payload": payload}, sort_keys=True
        )
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]
        return self.cache_dir / f"{digest}.json"

    def _post(
        self,
        endpoint: str,
        payload: dict[str, Any],
        *,
        cost_key: str,
        case_id: str = "",
        use_cache: bool = True,
        confirm_expensive: bool = False,
    ) -> tuple[int, dict[str, Any], float, bool]:
        if endpoint in DEPRECATED_ENDPOINTS:
            raise ExaDeprecatedEndpointError(
                f"Endpoint {endpoint!r} is deprecated/retired by Exa; use /search or /contents."
            )
        if endpoint.startswith("/agent") or endpoint.startswith("/websets"):
            if not confirm_expensive:
                raise ExaConfirmationRequiredError(
                    f"Endpoint {endpoint!r} requires explicit --confirm."
                )

        cache_file = self._cache_path(endpoint, payload)
        if use_cache and cache_file.exists():
            cached_data = json.loads(cache_file.read_text(encoding="utf-8"))
            self.ledger.record(
                tool=self.tool_name,
                endpoint=endpoint,
                query_count=1,
                estimated_usd=0.0,
                cached=True,
                case_id=case_id,
                status="cache_hit",
            )
            return 200, cached_data, 0.0, True

        if not self.api_key:
            raise ExaAuthError(
                "EXA_API_KEY is not set. Export EXA_API_KEY to run live Exa queries."
            )

        est_cost = COST_ESTIMATES_USD.get(cost_key, 0.01)
        self.ledger.check_budget(est_cost)

        headers = {
            "x-api-key": self.api_key,
            "Content-Type": "application/json",
            "User-Agent": "OpenAdapt-Drift/1.0",
        }
        status, body = self._transport(f"{EXA_API_BASE}{endpoint}", payload, headers)

        actual_cost = est_cost
        cost_dollars = body.get("costDollars")
        if isinstance(cost_dollars, dict) and isinstance(
            cost_dollars.get("total"), (int, float)
        ):
            actual_cost = float(cost_dollars["total"])

        if status == 200:
            self.ledger.record(
                tool=self.tool_name,
                endpoint=endpoint,
                query_count=1,
                estimated_usd=actual_cost,
                cached=False,
                case_id=case_id,
                status="ok",
            )
            if use_cache:
                self.cache_dir.mkdir(parents=True, exist_ok=True)
                cache_file.write_text(json.dumps(body, indent=2), encoding="utf-8")
        else:
            self.ledger.record(
                tool=self.tool_name,
                endpoint=endpoint,
                query_count=1,
                estimated_usd=0.0,
                cached=False,
                case_id=case_id,
                status=f"http_{status}",
            )
        return status, body, actual_cost if status == 200 else 0.0, False

    def search(
        self,
        query: str,
        *,
        search_type: str = "auto",
        num_results: int = 5,
        include_domains: list[str] | None = None,
        exclude_domains: list[str] | None = None,
        snapshot_as_of: str | None = None,
        case_id: str = "",
        use_cache: bool = True,
    ) -> ExaSearchResponse:
        """Run Exa /search with optional Snapshot cutoff and graceful fallback."""
        if search_type not in {"auto", "deep"}:
            raise ValueError(
                f"Unsupported search_type {search_type!r}; use 'auto' or 'deep'."
            )

        contents_cfg: dict[str, Any] = {
            "text": {"maxCharacters": 4000},
            "highlights": {"numSentences": 3, "highlightsPerUrl": 2},
        }
        if snapshot_as_of:
            contents_cfg["snapshotAsOf"] = snapshot_as_of

        payload: dict[str, Any] = {
            "query": query,
            "type": search_type,
            "numResults": num_results,
            "contents": contents_cfg,
        }
        if include_domains:
            payload["includeDomains"] = list(include_domains)
        if exclude_domains:
            payload["excludeDomains"] = list(exclude_domains)

        cost_key = f"/search:{search_type}"
        status, body, cost, cached = self._post(
            "/search", payload, cost_key=cost_key, case_id=case_id, use_cache=use_cache
        )

        snapshot_fallback = False
        # Graceful fallback if the account plan does not include Snapshot.
        if snapshot_as_of and status in {400, 402, 403, 422}:
            fallback_payload = dict(payload)
            fallback_contents = dict(contents_cfg)
            fallback_contents.pop("snapshotAsOf", None)
            fallback_payload["contents"] = fallback_contents
            status, body, cost, cached = self._post(
                "/search",
                fallback_payload,
                cost_key=cost_key,
                case_id=case_id,
                use_cache=use_cache,
            )
            snapshot_fallback = True

        if status == 401:
            raise ExaAuthError("Exa API rejected EXA_API_KEY (HTTP 401).")
        if status != 200:
            raise RuntimeError(f"Exa /search failed with HTTP {status}: {body}")

        raw_cost = None
        if isinstance(body.get("costDollars"), dict):
            val = body["costDollars"].get("total")
            if isinstance(val, (int, float)):
                raw_cost = float(val)

        return ExaSearchResponse(
            results=list(body.get("results", [])),
            estimated_usd=cost,
            cached=cached,
            snapshot_requested=snapshot_as_of,
            snapshot_fallback=snapshot_fallback,
            raw_cost_usd=raw_cost,
        )

    def contents(
        self,
        urls: list[str],
        *,
        max_characters: int = 6000,
        snapshot_as_of: str | None = None,
        case_id: str = "",
        use_cache: bool = True,
    ) -> tuple[list[dict[str, Any]], float, bool]:
        """Fetch page contents via POST /contents."""
        if not urls:
            return [], 0.0, True
        payload: dict[str, Any] = {
            "urls": list(urls),
            "text": {"maxCharacters": max_characters},
        }
        if snapshot_as_of:
            payload["snapshotAsOf"] = snapshot_as_of

        status, body, cost, cached = self._post(
            "/contents",
            payload,
            cost_key="/contents",
            case_id=case_id,
            use_cache=use_cache,
        )
        if snapshot_as_of and status in {400, 402, 403, 422}:
            payload.pop("snapshotAsOf", None)
            status, body, cost, cached = self._post(
                "/contents",
                payload,
                cost_key="/contents",
                case_id=case_id,
                use_cache=use_cache,
            )
        if status == 401:
            raise ExaAuthError("Exa API rejected EXA_API_KEY (HTTP 401).")
        if status != 200:
            raise RuntimeError(f"Exa /contents failed with HTTP {status}: {body}")
        return list(body.get("results", [])), cost, cached
