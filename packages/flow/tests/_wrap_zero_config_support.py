"""Stand-ins the ``openadapt wrap`` setup tests share: a record task and a
screen task document, the attended runner with a stand-in browser, and the
loader's error code.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from openadapt_flow.integrations.agents.recording import (
    TaskSetupError,
)
from openadapt_flow.wrap import run0, taskfile


def _record_task(tmp_path: Path) -> dict[str, Any]:
    database = tmp_path / "records.sqlite"
    with sqlite3.connect(database) as connection:
        connection.execute(
            "CREATE TABLE entries (id INTEGER PRIMARY KEY, project TEXT, body TEXT)"
        )
    return {
        "instruction": "Save {body}",
        "parameters": ["body"],
        "url": "http://127.0.0.1:8080/",
        "verifier": {
            "kind": "sql",
            "sqlite_database": str(database),
            "sql_query": "SELECT id, project, body FROM entries",
        },
        "expect": {"project": "demo"},
        "on_screen": ["Demo"],
        "canary_params": [{"body": "canary"}],
        "cache_dir": "cache",
    }


def _screen_document(**changes: Any) -> dict[str, Any]:
    document: dict[str, Any] = {
        "instruction": "Submit invoice {invoice}",
        "parameters": ["invoice"],
        "url": "http://127.0.0.1:8080/invoices",
        "verifier": {"kind": "ui_readback"},
        "expect": {"status": "Submitted"},
        "on_screen": ["Invoices"],
        "canary_params": [],
    }
    document.update(changes)
    return document


def _code(call: Any) -> str:
    with pytest.raises(TaskSetupError) as refused:
        call()
    return str(refused.value)


def _attended(monkeypatch, result: dict[str, Any], trace: Any = None) -> dict[str, Any]:
    seen: dict[str, Any] = {}

    def fake(task, values, agent, *, approve, work_dir, reopen_url=None, secret=()):
        seen.update(
            task=task,
            values=values,
            agent=agent,
            reopen_url=reopen_url,
            secret=list(secret),
            approve=approve,
        )
        base = {
            "status": "READ_BACK",
            "verified": False,
            "saves_approved": 1,
            "read_back": {"reopened": True, "checked": ["invoice"], "missing": []},
        }
        return dict(base, **result), trace

    monkeypatch.setattr(run0, "run_screen_task", fake)
    monkeypatch.setattr(taskfile, "interactive", lambda: True)
    return seen


# -- the attended runner, with a stand-in browser --------------------------------


class _Tab:
    def __init__(self, page: "_Page") -> None:
        self._page = page

    def route(self, pattern: str, handler: Any) -> None:
        self._page.routed.append(pattern)

    def goto(self, url: str, **_: Any) -> None:
        self.url = url
        self._page.reopened.append(url)
        if self._page.unreadable:
            raise RuntimeError("no page")

    def evaluate(self, script: str) -> dict[str, str]:
        return dict(self._page.fields)

    def inner_text(self, selector: str) -> str:
        return self._page.text

    def close(self) -> None:
        self._page.closed_tabs += 1


class _Page:
    url = "http://127.0.0.1:8080/invoices/saved"

    def __init__(self) -> None:
        self.context = SimpleNamespace(new_page=lambda: _Tab(self))
        self.text = ""
        self.fields: dict[str, str] = {}
        self.unreadable = False
        self.reopened: list[str] = []
        self.routed: list[str] = []
        self.closed_tabs = 0
        self.listeners: dict[str, Any] = {}
        #: What the app shows once a save went out: ``text`` and ``fields``.
        self.on_save: dict[str, Any] = {}
        self.no_text = False

    def on(self, event: str, handler: Any) -> None:
        self.listeners[event] = handler

    def evaluate(self, script: str) -> str:
        return "Invoice INV-1042"

    def inner_text(self, selector: str) -> str:
        if self.no_text:
            raise RuntimeError("no text")
        return self.text


class _Agent:
    """Types the input and presses Save, through the gate's own hold."""

    command = ["my-agent"]

    def __init__(self, page: _Page, computer: Any, saves: int = 1) -> None:
        self.page, self.computer, self.saves = page, computer, saves
        self.task_text = ""
        self.also: list[str] = []

    def drive(self, request: Any, harness: Any) -> None:
        from openadapt_flow.compile_agent.harness import GateRefused, GateRequest

        self.task_text = request.instruction
        self.page.listeners["framenavigated"](
            SimpleNamespace(parent_frame=None, url="http://127.0.0.1:8080/invoices")
        )
        for text in [request.inputs["invoice"], *self.also]:
            self.computer.log.append({"native": {"kind": "type", "text": text}})
        for _ in range(self.saves):
            gate = GateRequest(
                control="Save",
                identity=tuple(harness.gate.on_screen),
                url=self.page.url,
                screenshot=None,
            )
            approved = harness.gate.hold(gate)
            harness.gate_log.append(
                {"decision": "approved_by_hold" if approved else "refused_by_hold"}
            )
            if not approved:
                raise GateRefused("the hold did not approve 'Save'")
            for name, value in self.page.on_save.items():
                setattr(self.page, name, value)


def _run(
    tmp_path: Path,
    *,
    approve: bool = True,
    page: _Page | None = None,
    task: run0.ScreenTask | None = None,
    reopen_url: str | None = None,
    values: dict[str, str] | None = None,
    secret: tuple[str, ...] = (),
    also: tuple[str, ...] = (),
) -> tuple[dict[str, Any], Any, _Page, list[Any]]:
    if page is None:
        page = _Page()
        page.on_save = {"fields": {"invoice_number": "INV-1042"}}
    computer = SimpleNamespace(log=[], page=page)
    closed: list[Any] = []
    asked: list[Any] = []
    withheld: list[Any] = []

    def open_app(task: Any, guard: Any, work_dir: Path) -> run0.Session:
        return run0.Session(
            page=page,
            computer=computer,
            close=lambda: closed.append(1),
            withhold=withheld.append,
        )

    def answer(request: Any) -> bool:
        asked.append(request)
        return approve

    agent = _Agent(page, computer)
    agent.also = list(also)
    values = values or {"invoice": "INV-1042"}
    result, trace = run0.run_screen_task(
        task
        or run0.screen_task_from_flags(
            url="http://127.0.0.1:8080/invoices",
            params=list(values),
            instruction="Submit invoice {invoice}",
        ),
        values,
        agent,
        approve=answer,
        work_dir=tmp_path,
        reopen_url=reopen_url,
        secret=secret,
        open_app=open_app,
    )
    assert closed == [1] and withheld == [values]
    return result, trace, page, asked


def _expecting(**expect: str) -> run0.ScreenTask:
    return run0.screen_task_from_flags(
        url="http://127.0.0.1:8080/invoices",
        params=["invoice"],
        instruction="Submit invoice {invoice}",
        expect=expect,
    )
