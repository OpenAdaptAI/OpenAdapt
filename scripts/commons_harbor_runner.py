#!/usr/bin/env python3
"""Grade the files in a folder with an OpenAdapt Commons verifier.

`commons_harbor.py export` copies this file into an exported Harbor task as
`tests/commons_verify.py`. It uses only the standard library, so it runs in a plain Python
image with no network.

It rebuilds the starting state from the seed, loads the finished files into a second copy
of that state, and passes both to the task's own `verify.py`. The task code is imported
from the folder that holds this file, never from the folder being graded.
"""

from __future__ import annotations

import argparse
import importlib
import json
import shutil
import sys
import traceback
from collections.abc import Callable
from pathlib import Path
from typing import Any

Verifier = Callable[[Any, Any, Any], tuple[str, float | None]]


def _to_reward(outcome: str, reward: float | None) -> tuple[str, float]:
    """`None` means the verifier could not confirm the work, which earns nothing."""
    return outcome, 0.0 if reward is None else float(reward)


def replace_contents(folder: Path, source: Path) -> None:
    """Make `folder` hold exactly the files in `source`."""
    for child in folder.iterdir():
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink()
    shutil.copytree(source, folder, symlinks=True, dirs_exist_ok=True)


def grade_target(
    target: Any, verifier: Verifier, *, seed: int, goal: Any, workspace: Path
) -> tuple[str, float]:
    """Grade a Track 1A workspace. Raises if the starting state cannot be read."""
    try:
        target.reset(seed=seed)
        before = target.read()
        if before is None:
            raise RuntimeError("the task's own starting state is unreadable")
        replace_contents(Path(target.sandbox.name), workspace)
        try:
            after = target.read()
            if after is None:
                return "reconciliation_required", 0.0
            return _to_reward(*verifier(before, after, goal))
        except Exception:
            # The starting state was readable, so the finished files caused this.
            traceback.print_exc()
            return "unreadable_result", 0.0
    finally:
        target.close()


def grade_files(
    verifier: Verifier, *, before: Path, after: Path, goal: Any
) -> tuple[str, float]:
    """Grade a Track 1B output file."""
    if not after.is_file():
        return "missing_output", 0.0
    try:
        return _to_reward(*verifier(before, after, goal))
    except Exception:
        traceback.print_exc()
        return "unreadable_result", 0.0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        allow_abbrev=False, description=__doc__.splitlines()[0]
    )
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--reward-file", type=Path, required=True)
    args = parser.parse_args(argv)

    here = Path(__file__).resolve().parent
    config = json.loads((here / "commons_task.json").read_text(encoding="utf-8"))
    sys.path.insert(0, str(here))
    verifier = importlib.import_module("commons_task.verify").VERIFIERS[
        config["verifier"]
    ]
    if config["track"] == "1b":
        outcome, reward = grade_files(
            verifier,
            before=here / "starting_file" / config["starting_file"],
            after=args.workspace / config["output_file"],
            goal=config["goal"],
        )
    else:
        targets = importlib.import_module("commons_task.fixture").TARGETS
        outcome, reward = grade_target(
            targets[config["target"]](),
            verifier,
            seed=config["seed"],
            goal=config["goal"],
            workspace=args.workspace,
        )

    # A crash above leaves no reward file, so Harbor reports an error and not a score of 0.
    args.reward_file.write_text(f"{reward}\n", encoding="utf-8")
    print(f"outcome={outcome} reward={reward}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
