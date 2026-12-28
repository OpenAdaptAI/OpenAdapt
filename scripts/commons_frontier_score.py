#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["pyyaml>=6.0"]
# ///
"""Stock open-weights VLM frontier-gap scorer for App tested Commons tasks.

Evaluates a stock public open-weights model (`Qwen/Qwen2.5-VL-7B-Instruct` by default)
via a standard OpenAI-compatible local endpoint (vLLM, Ollama, SGLang, or mock server)
across N=10 seeds on an `App tested` Commons task, compares against the 10/10 human/
reference verifier baseline, and writes:
  - `stock_model_id`
  - `stock_vlm_pass_rate`
  - `frontier_gap` (`true` when stock_vlm <= 2/10 and human_verifier == 10/10)

Usage:
    uv run scripts/commons_frontier_score.py commons/fixtures/track1a_calc_app_tested \
      --endpoint http://localhost:8000/v1/chat/completions
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import commons_ci_gate as gate  # noqa: E402

DEFAULT_STOCK_MODEL_ID = "Qwen/Qwen2.5-VL-7B-Instruct"
DEFAULT_ENDPOINT = "http://localhost:8000/v1/chat/completions"


def _query_stock_vlm(
    endpoint: str,
    model_id: str,
    instruction: str,
    observation: Any,
    *,
    timeout: float = 30.0,
) -> Any | None:
    """Send a standard OpenAI-compatible chat completion request and parse the JSON action."""
    obs_text = json.dumps(observation, sort_keys=True, default=str)
    payload = {
        "model": model_id,
        "temperature": 0.0,
        "messages": [
            {
                "role": "system",
                "content": (
                    "You are evaluating a desktop task. Respond with a single JSON object "
                    "representing the action dict to execute."
                ),
            },
            {
                "role": "user",
                "content": f"Instruction: {instruction}\nObservation: {obs_text}",
            },
        ],
    }
    req = urllib.request.Request(
        endpoint,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except (OSError, urllib.error.URLError, json.JSONDecodeError):
        return None

    try:
        content = body["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        return None
    if not isinstance(content, str):
        return None

    match = re.search(r"\{.*\}", content, re.DOTALL)
    if not match:
        return None
    try:
        return json.loads(match.group(0))
    except json.JSONDecodeError:
        return None


def score_frontier_gap(
    task_dir: Path,
    *,
    endpoint: str = DEFAULT_ENDPOINT,
    model_id: str = DEFAULT_STOCK_MODEL_ID,
    num_seeds: int = 10,
    allow_fixture_tested: bool = False,
    timeout: float = 30.0,
) -> dict[str, Any]:
    """Run stock VLM across num_seeds on an App tested task and compute frontier_gap."""
    task_dir = task_dir.resolve()
    env, _fixture_mod, spec = gate.load_track_1a_env(task_dir)
    maturity_tier = gate.normalize_maturity_tier(spec.get("maturity"))
    if not allow_fixture_tested and maturity_tier not in (
        "App tested",
        "Independently reproduced",
    ):
        raise gate.GateError(
            f"Frontier-gap scoring requires an 'App tested' task (got {maturity_tier!r}). "
            "Pass --allow-fixture-tested to override during local testing."
        )

    if num_seeds < 1:
        raise gate.GateError("num_seeds must be >= 1")

    seeds = [env.seeds[i % len(env.seeds)] for i in range(num_seeds)]

    human_passes = 0
    stock_passes = 0
    per_seed: list[dict[str, Any]] = []

    with env:
        if env._policy is None:
            raise gate.GateError(
                "Task fixture.py must expose baseline policy(obs, info)"
            )
        for idx, seed in enumerate(seeds):
            # 1. Human / reference baseline verifier pass on this seed.
            obs, info = env.reset(seed=seed)
            while True:
                action = env._policy(obs, info)
                obs, reward, terminated, truncated, info = env.step(action)
                if terminated or truncated:
                    break
            human_ok = bool(
                terminated
                and not truncated
                and reward == 1.0
                and info.get("outcome") == "verified"
            )
            if human_ok:
                human_passes += 1

            # 2. Stock open-weights VLM attempt on the same seed.
            obs_vlm, _info_vlm = env.reset(seed=seed)
            vlm_action = _query_stock_vlm(
                endpoint,
                model_id,
                env.instruction,
                obs_vlm,
                timeout=timeout,
            )
            stock_ok = False
            stock_outcome = "invalid_action"
            if isinstance(vlm_action, dict):
                try:
                    _, v_reward, v_term, v_trunc, v_info = env.step(vlm_action)
                    stock_outcome = str(v_info.get("outcome", "unknown"))
                    stock_ok = bool(
                        v_term
                        and not v_trunc
                        and v_reward == 1.0
                        and stock_outcome == "verified"
                    )
                except Exception:
                    stock_outcome = "action_error"
                    stock_ok = False
            if stock_ok:
                stock_passes += 1

            per_seed.append(
                {
                    "trial": idx + 1,
                    "seed": seed,
                    "human_verifier_pass": human_ok,
                    "stock_vlm_pass": stock_ok,
                    "stock_outcome": stock_outcome,
                }
            )

    human_rate = round(human_passes / num_seeds, 4)
    stock_rate = round(stock_passes / num_seeds, 4)
    # Frontier gap holds when stock VLM passes <= 2/10 (<= 0.2) and human verifier is 10/10 (1.0).
    frontier_gap = (stock_rate <= 0.2) and (human_passes == num_seeds)

    return {
        "task_id": spec["id"],
        "app": str(spec.get("app", "unknown")),
        "maturity_tier": maturity_tier,
        "stock_model_id": model_id,
        "seeds_evaluated": num_seeds,
        "human_verifier_passes": human_passes,
        "human_verifier_pass_rate": human_rate,
        "stock_vlm_passes": stock_passes,
        "stock_vlm_pass_rate": stock_rate,
        "frontier_gap": frontier_gap,
        "per_seed": per_seed,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        allow_abbrev=False,
        prog="commons_frontier_score.py",
        description="Score an App tested Commons task against a stock open-weights VLM (Qwen2.5-VL-7B).",
    )
    parser.add_argument(
        "task_dir", type=Path, help="Path to an App tested Track 1A task directory."
    )
    parser.add_argument(
        "--endpoint",
        default=DEFAULT_ENDPOINT,
        help=f"OpenAI-compatible chat completions URL (default: {DEFAULT_ENDPOINT}).",
    )
    parser.add_argument(
        "--model",
        default=DEFAULT_STOCK_MODEL_ID,
        help=f"Stock open-weights model ID (default: {DEFAULT_STOCK_MODEL_ID}).",
    )
    parser.add_argument(
        "--seeds",
        type=int,
        default=10,
        help="Number of seeds to evaluate (default: 10).",
    )
    parser.add_argument(
        "--allow-fixture-tested",
        action="store_true",
        help="Allow scoring a Fixture tested task during local development.",
    )
    parser.add_argument(
        "--metadata-out",
        type=Path,
        help="Write frontier-gap metadata JSON to this path.",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=30.0,
        help="Per-request HTTP timeout in seconds (default: 30).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = score_frontier_gap(
            args.task_dir,
            endpoint=args.endpoint,
            model_id=args.model,
            num_seeds=args.seeds,
            allow_fixture_tested=args.allow_fixture_tested,
            timeout=args.timeout,
        )
    except Exception as exc:
        print(f"FAIL {args.task_dir}: {exc}", file=sys.stderr)
        return 1

    if args.metadata_out is not None:
        args.metadata_out.parent.mkdir(parents=True, exist_ok=True)
        args.metadata_out.write_text(
            json.dumps(report, indent=2) + "\n", encoding="utf-8"
        )

    print(
        f"SCORED {report['task_id']} [{report['stock_model_id']}]: "
        f"stock_vlm={report['stock_vlm_passes']}/{report['seeds_evaluated']} "
        f"({report['stock_vlm_pass_rate']:.2f}), "
        f"human_verifier={report['human_verifier_passes']}/{report['seeds_evaluated']}, "
        f"frontier_gap={report['frontier_gap']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
