"""An agent's request by workflow name works with the bundled Flow and this checkout's."""

from __future__ import annotations

from pathlib import Path

import pytest
from openadapt_flow import qualification as flow_qualification
from openadapt_flow.ir import ActionKind, Step, Workflow

from openadapt_desktop.bundle_keys import generate_bundle_key
from openadapt_desktop.config import EngineConfig
from openadapt_desktop.db import IndexDB
from openadapt_desktop.dispatch import EngineDispatcher, EngineServices
from openadapt_desktop.qualification import initialize_qualification


def test_an_approved_workflow_can_be_proposed_by_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = EngineConfig(data_dir=tmp_path / ".openadapt", log_level="WARNING")
    db = IndexDB(tmp_path / "index.db")
    db.initialize()
    path = config.data_dir / "bundles" / "wf-1"
    step = Step(id="read", intent="View reports", action=ActionKind.WAIT)
    Workflow(name="show reports", steps=[step]).save(path)
    initialize_qualification(
        path,
        workflow_id="wf-1",
        target_kind="web",
        application="Sample app",
        application_version="1.0",
        environment_label="local-test",
    )
    Workflow.load(path).save(path, encrypt=True, key=generate_bundle_key("wf-1"))
    db.insert_bundle("wf-1", str(path))
    db.update_bundle("wf-1", workflow_name="show reports", status="certified")
    dispatcher = EngineDispatcher(config, services=EngineServices(config, db=db))
    request = {"workflow_id": "wf-1", "params": {}, "authority": "read_only"}

    # Marked approved in Desktop, but Flow has no approval on record for it.
    assert dispatcher.dispatch("invoke_workflow", request)["status"] == "refused"

    monkeypatch.setattr(flow_qualification, "current_certification_matches", lambda *a, **k: True)
    answer = dispatcher.dispatch("invoke_workflow", request)
    db.close()
    assert answer["ok"] and answer["requires_human_click"] is True, answer
    assert answer["authority"] == "read_only"
