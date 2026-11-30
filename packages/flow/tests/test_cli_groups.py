"""Each command registers from the module of its docs/commands/<group>/.

``openadapt_flow/cli/<group>.py`` holds the registration of the commands
documented under ``docs/commands/<NN>-<group>/``. A command added to the wrong
module, or documented under another group, fails here.
"""

from __future__ import annotations

import argparse
import re
from pathlib import Path

import openadapt_flow.__main__ as main
from openadapt_flow import cli

COMMANDS = Path(__file__).resolve().parents[1] / "docs" / "commands"

# ``cli_receipt.register`` adds ``handoff`` (a run's receipt attached to what one
# agent hands another) along with ``receipt``.
REGISTERED_ELSEWHERE = {"handoff": "proof"}


def _docs_group() -> dict[str, str]:
    group = {}
    for directory in sorted(p for p in COMMANDS.iterdir() if p.is_dir()):
        module = re.sub(r"^\d+-", "", directory.name).replace("-", "_")
        for path in directory.glob("*.md"):
            if path.name != "README.md":
                group[path.stem] = module
    return group


def test_each_command_registers_from_its_docs_group() -> None:
    expected = {**_docs_group(), **REGISTERED_ELSEWHERE}
    sub = argparse.ArgumentParser().add_subparsers()
    wrong = []
    for register in cli.REGISTRATION_ORDER:
        before = set(sub.choices)
        register(sub, main)
        module = register.__module__.rsplit(".", 1)[-1]
        wrong += [
            (name, module, expected.get(name))
            for name in sub.choices
            if name not in before and expected.get(name) != module
        ]
    assert wrong == []


def test_every_docs_group_has_a_module() -> None:
    modules = {p.stem for p in Path(cli.__file__).parent.glob("*.py")} - {"__init__"}
    assert set(_docs_group().values()) == modules
