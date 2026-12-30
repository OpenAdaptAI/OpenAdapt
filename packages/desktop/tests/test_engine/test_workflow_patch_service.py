"""The step editor's engine half, on a real recording compiled by the real Flow."""

from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
from typing import Any

import pytest

patching = pytest.importorskip("openadapt_flow.compiler.patch")

from openadapt_flow.compiler import compile_recording  # noqa: E402
from openadapt_flow.ir import ActionKind, Step, Workflow, lift_to_program  # noqa: E402
from PIL import Image, ImageDraw  # noqa: E402

from openadapt_desktop.bundle_keys import generate_bundle_key, load_bundle_key  # noqa: E402
from openadapt_desktop.config import EngineConfig  # noqa: E402
from openadapt_desktop.db import IndexDB  # noqa: E402
from openadapt_desktop.dispatch import EngineDispatcher, EngineServices  # noqa: E402
from openadapt_desktop.qualification import initialize_qualification  # noqa: E402


def _png(*box: int) -> bytes:
    image = Image.new("RGB", (80, 60), (10, 10, 10))
    if box:
        ImageDraw.Draw(image).rectangle(box, fill=(240, 240, 240))
    out = io.BytesIO()
    image.save(out, format="PNG")
    return out.getvalue()


A, B, C = _png(), _png(10, 10, 30, 30), _png(50, 30, 70, 50)


def _click(name: str, role: str = "button") -> dict[str, Any]:
    selector = "#" + name.lower().replace(" ", "-")
    return {
        "kind": "click",
        "x": 30,
        "y": 20,
        "structural": {"role": role, "name": name, "selector": selector},
    }


def _type(text: str) -> dict[str, Any]:
    return {"kind": "type", "text": text, "field_label": "Due date"}


EVENTS = [
    (_click("Shelves", "tab"), A, B),  # 0 a wrong tab
    (_click("Close"), B, A),  # 1 and back
    (_click("Orders", "tab"), A, C),  # 2
    (_click("Due date", "textbox"), C, B),  # 3
    (_type("2026-12-18"), B, C),  # 4 replaced below
    ({"kind": "hotkey", "key": "a", "modifiers": ["Control"]}, C, B),  # 5
    (_type("2026-12-28"), B, C),  # 6
    (_click("Review warnings", "tab"), C, A),  # 7 a deliberate check
    (_click("Close"), A, C),  # 8
    (_click("Save"), C, B),  # 9
]


def _files(root: Path) -> dict[str, str]:
    return {
        path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


class Editor:
    def __init__(self, root: Path) -> None:
        self.config = EngineConfig(data_dir=root / ".openadapt", log_level="WARNING")
        self.recording = self.config.data_dir / "captures" / "cap-1"
        self.bundle = self.config.data_dir / "bundles" / "wf-1"
        (self.recording / "frames").mkdir(parents=True)
        self.bundle.parent.mkdir(parents=True)
        lines = []
        for index, (event, before, after) in enumerate(EVENTS):
            frames = self.recording / "frames"
            (frames / f"{index:04d}_before.png").write_bytes(before)
            (frames / f"{index:04d}_after.png").write_bytes(after)
            lines.append(json.dumps({"i": index, **event}))
        (self.recording / "events.jsonl").write_text("\n".join(lines) + "\n")
        (self.recording / "meta.json").write_text(json.dumps({"id": "cap-1", "params": {}}))
        compile_recording(self.recording, self.bundle, name="file_order")

        self.db = IndexDB(root / "index.db")
        self.db.initialize()
        self.db.insert_capture("cap-1", str(self.recording), "2026-01-01T00:00:00Z")
        self.db.insert_bundle("wf-1", str(self.bundle), capture_id="cap-1")
        self.db.update_bundle("wf-1", workflow_name="File an order", status="certified", steps=10)
        self.dispatcher = EngineDispatcher(
            self.config, services=EngineServices(self.config, db=self.db)
        )

    def propose(self) -> dict:
        return self.dispatcher.dispatch("propose_workflow_cleanup", {"workflow_id": "wf-1"})

    def apply(self, *ops: dict, base: dict | None = None) -> dict:
        base = self.propose()["base"] if base is None else base
        return self.dispatcher.dispatch(
            "apply_workflow_patch", {"workflow_id": "wf-1", "patch": {**base, "ops": list(ops)}}
        )

    def nothing_was_saved(self) -> bool:
        return (
            len(self.db.list_bundles()) == 1
            and [item.name for item in self.bundle.parent.iterdir()] == ["wf-1"]
            and not list((self.config.data_dir / "workflow_candidates").glob("*"))
        )


@pytest.fixture
def editor(tmp_path: Path):
    editor = Editor(tmp_path)
    yield editor
    editor.db.close()


def _prune(step_id: str) -> dict:
    return {"op": "prune_step", "step_id": step_id}


def test_steps_are_plain_and_checks_and_saves_are_protected(editor: Editor) -> None:
    before = _files(editor.config.data_dir)
    proposed = editor.propose()
    assert proposed["ok"] and proposed["editable"] and proposed["has_recording"]
    steps = {step["id"]: step for step in proposed["steps"]}
    assert steps["step_002"]["text"] == "Click “Orders”"
    assert steps["step_004"]["text"] == "Type a fixed value in “Due date”"
    assert steps["step_005"]["text"] == "Press Control + a"
    # Values typed while recording stay out of the list.
    assert "2026-12-18" not in json.dumps(proposed)

    protected = {step_id for step_id, step in steps.items() if step["protected"]}
    assert {"step_007", "step_008", "step_009"} <= protected
    assert protected.isdisjoint({"step_000", "step_001", "step_002", "step_004"})
    assert steps["step_009"]["badge"] == "save" and steps["step_007"]["badge"] == "check"
    assert steps["step_002"]["badge"] is None and steps["step_002"]["refusal"] == ""
    # Not a check, but the typing after it needs the field to be selected.
    assert steps["step_003"]["protected"] is False
    assert steps["step_003"]["refusal"] == "Cannot remove focus before keyboard input"
    # Looking changes nothing on disk.
    assert _files(editor.config.data_dir) == before


def test_suggestions_are_edits_flow_already_accepts(editor: Editor) -> None:
    suggestions = {item["kind"]: item for item in editor.propose()["suggestions"]}
    assert suggestions["tab_backtrack"]["op"] == {
        "op": "collapse_backtrack",
        "step_ids": ["step_000", "step_001"],
    }
    # The select-all and the second value stay.
    assert suggestions["overwrite_input"]["op"] == _prune("step_004")
    check = suggestions["protected_read_only_check"]
    assert check["advisory"] is True and check["op"] is None

    ops = [item["op"] for item in suggestions.values() if item["op"]]
    assert editor.apply(*ops)["ok"] is True


def test_an_edit_makes_a_candidate_and_leaves_the_original_alone(editor: Editor) -> None:
    approved = Workflow.load(editor.bundle)
    approved.stamp_certification("record-write", True)
    approved.save(editor.bundle)
    recording, parent = _files(editor.recording), _files(editor.bundle)
    row = editor.db.get_bundle("wf-1")
    result = editor.apply(
        {"op": "collapse_backtrack", "step_ids": ["step_000", "step_001"]}, _prune("step_004")
    )
    assert result["ok"] and result["requires_requalification"] is True, result
    assert _files(editor.recording) == recording and _files(editor.bundle) == parent
    assert editor.db.get_bundle("wf-1") == row

    saved = editor.db.get_bundle(result["candidate_id"])
    # The approval the original has doesn't carry over.
    assert saved["status"] == "qualification_pending"
    assert (saved["version"], saved["steps"], saved["capture_id"]) == (2, 7, "cap-1")
    candidate = Workflow.load(Path(saved["bundle_path"]))
    assert [step.id for step in candidate.steps] == [
        f"step_{index:03d}" for index in (2, 3, 5, 6, 7, 8, 9)
    ]
    provenance = candidate.manifest.provenance
    assert (provenance.certified, provenance.certification_status) == (False, "expired")

    record = json.loads(
        (
            editor.config.data_dir / "workflow_candidates" / f"{result['candidate_id']}.json"
        ).read_text("utf-8")
    )
    patch = json.dumps(record["patch"], sort_keys=True, separators=(",", ":"))
    assert record["parent_id"] == "wf-1"
    assert hashlib.sha256(patch.encode()).hexdigest() == result["patch_sha256"]
    # The candidate opens in Check it like any other version.
    assert editor.dispatcher.dispatch("get_qualification", {"workflow_id": result["candidate_id"]})[
        "ok"
    ]


def _review(editor: Editor, *step_ids: str) -> None:
    """A person says in Exact checks that these steps only read."""

    for step_id in step_ids:
        answer = editor.dispatcher.dispatch(
            "set_qualification_risk",
            {
                "workflow_id": "wf-1",
                "step_id": step_id,
                "risk": "read_only",
                "explanation": "Only opens a tab.",
            },
        )
        assert answer["ok"], answer


def _start_check(editor: Editor) -> None:
    initialize_qualification(
        editor.bundle,
        workflow_id="wf-1",
        target_kind="web",
        application="Sample app",
        application_version="1.0",
        environment_label="local-test",
    )


def test_an_unreviewed_step_says_so_and_can_go_once_it_is_reviewed(editor: Editor) -> None:
    _start_check(editor)
    badges = {step["id"]: step["badge"] for step in editor.propose()["steps"]}
    assert badges["step_000"] == badges["step_001"] == "unreviewed"
    assert badges["step_007"] == "check" and badges["step_009"] == "save"
    detour = {"op": "collapse_backtrack", "step_ids": ["step_000", "step_001"]}
    assert editor.apply(detour)["error"] == "Cannot change protected step step_000"
    assert editor.nothing_was_saved()

    # Calling the save read-only doesn't make it removable.
    _review(editor, "step_000", "step_001", "step_009")
    steps = {step["id"]: step for step in editor.propose()["steps"]}
    assert steps["step_000"]["protected"] is False and steps["step_000"]["badge"] is None
    assert steps["step_009"]["protected"] is True and steps["step_009"]["badge"] == "save"
    assert editor.apply(detour)["ok"]


def test_passed_checks_and_approval_never_reach_the_candidate(editor: Editor) -> None:
    from openadapt_flow.qualification import models

    _start_check(editor)
    _review(editor, "step_000")
    parent = Workflow.load(editor.bundle)
    project = parent.qualification
    passed = models.QualificationCaseResult(
        case_id="usual",
        project_id=project.project_id,
        project_revision=project.revision,
        project_contract_sha256="a" * 64,
        workflow_contract_sha256="b" * 64,
        environment_contract_sha256="c" * 64,
        environment_digest="d" * 64,
        runtime_version="1.0",
        runner_id="runner",
        status="passed",
        observed_outcome="verified",
        attestation_key_id="e" * 64,
        evidence=[
            models.EvidenceRef(kind="run_report", sha256="9" * 64, relative_path="runs/r.json")
        ],
    )
    project.cases = [
        models.QualificationCase(
            id="usual", kind="representative", expected_outcome="verified", results=[passed]
        )
    ]
    project.last_certification = models.QualificationCertification(
        project_revision=project.revision,
        project_contract_sha256="a" * 64,
        workflow_contract_sha256="b" * 64,
        environment_contract_sha256="c" * 64,
        policy_name="record-write",
        passed=True,
        report_sha256="f" * 64,
    )
    parent.stamp_certification("record-write", True)
    key = generate_bundle_key("wf-1")
    parent.save(editor.bundle, encrypt=True, key=key)
    editor.db.update_bundle("wf-1", status="certified")
    # Saving keeps the passed case, so the edit is what has to drop it.
    kept = Workflow.load(editor.bundle, key=key).qualification
    assert kept.cases[0].results[0].status == "passed"

    answer = editor.apply(_prune("step_000"))
    assert answer["ok"], answer
    candidate_id = answer["candidate_id"]
    row = editor.db.get_bundle(candidate_id)
    saved = Workflow.load(Path(row["bundle_path"]), key=load_bundle_key(candidate_id))
    assert [case.results for case in saved.qualification.cases] == [[]]
    assert saved.qualification.revision > project.revision
    assert saved.qualification.last_certification is None
    assert saved.manifest.provenance.certified is False

    listed = {item["id"]: item for item in editor.dispatcher.dispatch("get_workflows", {})}
    assert listed["wf-1"]["readiness"] == "ready"
    assert listed[candidate_id]["readiness"] == "checking"
    review = editor.dispatcher.dispatch("get_qualification", {"workflow_id": candidate_id})
    assert review["ok"] and review["certification_current"] is False
    asked = editor.dispatcher.dispatch(
        "invoke_workflow", {"workflow_id": candidate_id, "params": {}, "authority": "commit_final"}
    )
    assert asked["status"] == "refused"


def test_the_readable_copy_lists_the_candidates_steps(editor: Editor) -> None:
    from openadapt_flow.compiler.codegen import render_workflow_py

    parent = (editor.bundle / "workflow.py").read_text(encoding="utf-8")
    answer = editor.apply(_prune("step_000"))
    assert answer["ok"], answer
    row = editor.db.get_bundle(answer["candidate_id"])
    candidate = Path(row["bundle_path"])
    rendered = (candidate / "workflow.py").read_text(encoding="utf-8")
    assert rendered == render_workflow_py(Workflow.load(candidate))
    assert rendered != parent
    assert (editor.bundle / "workflow.py").read_text(encoding="utf-8") == parent


@pytest.mark.parametrize(
    ("op", "reason"),
    [
        (_prune("step_009"), "Cannot change protected step step_009"),
        (_prune("step_007"), "Cannot change protected step step_007"),
        (
            {"op": "collapse_backtrack", "step_ids": ["step_007", "step_008"]},
            "Cannot change protected step step_007",
        ),
        (
            {"op": "parameterize_literal", "step_id": "step_009", "name": "x"},
            "Cannot change protected step step_009",
        ),
        (_prune("step_003"), "Cannot remove focus before keyboard input"),
        (_prune("step_999"), "Unknown step in patch"),
        (
            {"op": "collapse_backtrack", "step_ids": ["step_000", "step_002"]},
            "Backtrack must be contiguous and in source order",
        ),
    ],
)
def test_a_refused_edit_gives_flows_exact_reason_and_saves_nothing(
    editor: Editor, op: dict, reason: str
) -> None:
    # One bad edit refuses the good one beside it too.
    result = editor.apply(_prune("step_004"), op)
    assert result == {"ok": False, "workflow_id": "wf-1", "error": reason}
    assert editor.nothing_was_saved()


def test_malformed_or_empty_edits_are_refused_without_echoing_them(editor: Editor) -> None:
    base = editor.propose()["base"]
    for raw in (None, [], "x", {}, {**base, "ops": []}, {**base, "ops": [{"op": "delete_all"}]}):
        result = editor.dispatcher.dispatch(
            "apply_workflow_patch", {"workflow_id": "wf-1", "patch": raw}
        )
        assert result["ok"] is False and result["error"], raw
    secret = editor.apply({"op": "add_guard", "step_id": "step_002", "text": ["Jane Roe"]})
    assert secret["ok"] is False and "Jane Roe" not in secret["error"]
    kept = editor.apply({"op": "keep_step", "step_id": "step_002"})
    assert "Nothing changes" in kept["error"]
    assert editor.nothing_was_saved()


def test_an_edit_to_something_that_changed_since_is_refused(editor: Editor) -> None:
    base = editor.propose()["base"]
    (editor.recording / "frames" / "0000_after.png").write_bytes(C)
    stale = editor.apply(_prune("step_004"), base=base)
    assert stale["error"] == "Stale workflow, qualification revision or recording"

    base = editor.propose()["base"]
    workflow = Workflow.load(editor.bundle)
    workflow.steps[2].intent = "Click something else"
    workflow.save(editor.bundle)
    assert editor.apply(_prune("step_004"), base=base)["error"].startswith("Stale")
    assert editor.nothing_was_saved()


def test_without_its_recording_the_steps_can_still_be_edited(editor: Editor) -> None:
    base = editor.propose()["base"]
    (editor.recording / "events.jsonl").unlink()
    proposed = editor.propose()
    assert proposed["editable"] and proposed["has_recording"] is False
    assert proposed["suggestions"] == [] and proposed["base"]["base_recording_sha256"] is None
    assert next(s for s in proposed["steps"] if s["id"] == "step_009")["protected"] is True
    # Edits chosen with the recording's checks in view don't apply without it.
    assert editor.apply(_prune("step_004"), base=base)["error"].startswith("Stale")
    assert editor.apply(_prune("step_004"))["ok"] is True


def test_a_recording_that_cannot_be_read_blocks_edits(editor: Editor) -> None:
    base = editor.propose()["base"]
    (editor.recording / "events.jsonl").write_text("{broken\n")
    assert editor.propose()["ok"] is False
    assert editor.apply(_prune("step_004"), base=base)["ok"] is False
    assert editor.nothing_was_saved()


def test_a_branching_workflow_says_it_cannot_be_edited_here(editor: Editor) -> None:
    workflow = Workflow.load(editor.bundle)
    workflow.program = lift_to_program(workflow)
    workflow.steps = []
    workflow.save(editor.bundle)
    proposed = editor.propose()
    assert proposed["ok"] and proposed["editable"] is False
    assert proposed["reason"] == "Only single-surface linear workflows can be patched"
    Workflow(name="empty", steps=[]).save(editor.bundle)
    assert "no steps" in editor.propose()["reason"]


def test_a_locked_workflow_makes_a_locked_candidate(editor: Editor) -> None:
    key = generate_bundle_key("wf-1")
    Workflow.load(editor.bundle).save(editor.bundle, encrypt=True, key=key)
    result = editor.apply(_prune("step_004"))
    assert result["ok"], result
    path = Path(editor.db.get_bundle(result["candidate_id"])["bundle_path"])
    assert (path / "workflow.json.enc").is_file() and not (path / "workflow.json").exists()
    assert not list(path.rglob("*.png"))
    candidate = Workflow.load(path, key=load_bundle_key(result["candidate_id"]))
    assert "step_004" not in {step.id for step in candidate.steps}


def test_a_failed_save_leaves_nothing_behind(
    editor: Editor, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = generate_bundle_key("wf-1")
    Workflow.load(editor.bundle).save(editor.bundle, encrypt=True, key=key)
    base = editor.propose()["base"]
    created: list[str] = []

    def broken(*, bundle_id: str, **kwargs: Any) -> None:
        created.append(bundle_id)
        raise OSError("disk full")

    monkeypatch.setattr(editor.dispatcher, "_register_bundle_version", broken)
    result = editor.apply(_prune("step_004"), base=base)
    assert result["ok"] is False and "Nothing changed" in result["error"]
    assert editor.nothing_was_saved() and load_bundle_key(created[0]) is None


class _SameName:
    """Stands in for ``uuid4`` so the next names repeat ones already used."""

    def __init__(self, *names: str) -> None:
        self.names = list(names)

    def __call__(self) -> Any:
        from types import SimpleNamespace

        return SimpleNamespace(hex=self.names.pop(0) if len(self.names) > 1 else self.names[0])


def _lock(editor: Editor) -> str:
    key = generate_bundle_key("wf-1")
    Workflow.load(editor.bundle).save(editor.bundle, encrypt=True, key=key)
    return key


def test_a_name_already_in_use_never_touches_the_earlier_candidate(
    editor: Editor, monkeypatch: pytest.MonkeyPatch
) -> None:
    from openadapt_desktop import dispatch

    key = _lock(editor)
    monkeypatch.setattr(dispatch.uuid, "uuid4", _SameName("aaaaaa"))
    first = editor.apply(_prune("step_004"))
    assert first["ok"], first
    earlier = Path(editor.db.get_bundle(first["candidate_id"])["bundle_path"])
    record = editor.config.data_dir / "workflow_candidates" / f"{first['candidate_id']}.json"
    before, provenance = _files(earlier), record.read_bytes()

    # Every free name is taken: the edit is refused and the earlier one stays.
    refused = editor.apply(_prune("step_004"))
    assert refused["ok"] is False
    assert _files(earlier) == before and record.read_bytes() == provenance
    assert load_bundle_key(first["candidate_id"]) == key
    assert len(editor.db.list_bundles()) == 2

    # One collision, then a free name: both versions exist.
    monkeypatch.setattr(dispatch.uuid, "uuid4", _SameName("aaaaaa", "bbbbbb"))
    second = editor.apply(_prune("step_004"))
    assert second["ok"] and second["candidate_id"] != first["candidate_id"]
    assert _files(earlier) == before and record.read_bytes() == provenance


@pytest.mark.parametrize("leftover", ["folder", "record", "key"])
def test_a_leftover_without_a_row_is_never_reused_or_removed(
    editor: Editor, monkeypatch: pytest.MonkeyPatch, leftover: str
) -> None:
    from openadapt_desktop import dispatch
    from openadapt_desktop.bundle_keys import store_bundle_key

    _lock(editor)
    taken = "wf-1-v2-aaaaaa"
    folder = editor.config.data_dir / "bundles" / taken
    record = editor.config.data_dir / "workflow_candidates" / f"{taken}.json"
    if leftover == "folder":
        folder.mkdir()
        (folder / "keep.txt").write_text("mine")
    elif leftover == "record":
        record.parent.mkdir(parents=True, exist_ok=True)
        record.write_text("mine")
    else:
        store_bundle_key(taken, "mine")
    monkeypatch.setattr(dispatch.uuid, "uuid4", _SameName("aaaaaa"))
    assert editor.apply(_prune("step_004"))["ok"] is False
    assert len(editor.db.list_bundles()) == 1
    if leftover == "folder":
        assert (folder / "keep.txt").read_text() == "mine"
    elif leftover == "record":
        assert record.read_text() == "mine" and not folder.exists()
    else:
        assert load_bundle_key(taken) == "mine" and not folder.exists()


def _whole_or_absent(editor: Editor) -> None:
    """Every row names a folder that opens and carries its own version details."""

    for row in editor.db.list_bundles():
        assert Path(row["bundle_path"]).is_dir(), row
        if row["bundle_id"] != "wf-1":
            assert row["version"] == 2 and row["status"] == "qualification_pending"


def test_a_failure_after_the_row_is_added_leaves_no_phantom_row(
    editor: Editor, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Adding the row and then failing to fill it in must not leave half a version."""

    _lock(editor)
    base = editor.propose()["base"]

    def broken(*args: Any, **kwargs: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(editor.db, "update_bundle", broken)
    editor.apply(_prune("step_004"), base=base)
    _whole_or_absent(editor)


def test_a_write_that_fails_at_commit_leaves_no_row_files_or_key(
    editor: Editor, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sqlite3

    from openadapt_desktop import bundle_keys

    _lock(editor)
    base = editor.propose()["base"]
    real = editor.db._conn
    copied: list[str] = []
    copy = bundle_keys.copy_bundle_key

    def remember(source: str, destination: str) -> None:
        copied.append(destination)
        copy(source, destination)

    monkeypatch.setattr(bundle_keys, "copy_bundle_key", remember)

    class FullDisk:
        def __getattr__(self, name: str) -> Any:
            return getattr(real, name)

        def commit(self) -> None:
            if real.in_transaction:
                raise sqlite3.OperationalError("database or disk is full")

    editor.db._conn = FullDisk()
    result = editor.apply(_prune("step_004"), base=base)
    editor.db._conn = real
    assert result["ok"] is False and "Nothing changed" in result["error"]
    # The next write must not bring the failed row along.
    editor.db.update_bundle("wf-1", steps=10)
    assert editor.nothing_was_saved()
    assert len(copied) == 1 and load_bundle_key(copied[0]) is None


def test_versioning_and_sealing_never_remove_an_earlier_version(
    editor: Editor, monkeypatch: pytest.MonkeyPatch
) -> None:
    from openadapt_desktop import dispatch

    initialize_qualification(
        editor.bundle,
        workflow_id="wf-1",
        target_kind="web",
        application="Sample app",
        application_version="1.0",
        environment_label="local-test",
    )
    monkeypatch.setattr(dispatch.uuid, "uuid4", _SameName("aaaaaa"))
    first = editor.dispatcher.dispatch("version_qualification_workflow", {"workflow_id": "wf-1"})
    assert first["ok"], first
    earlier = Path(editor.db.get_bundle(first["workflow_id"])["bundle_path"])
    before = _files(earlier)
    for command in ("version_qualification_workflow", "seal_qualification_workflow"):
        assert editor.dispatcher.dispatch(command, {"workflow_id": "wf-1"})["ok"] is False
        assert _files(earlier) == before
    monkeypatch.setattr(dispatch.uuid, "uuid4", _SameName("aaaaaa", "bbbbbb"))
    sealed = editor.dispatcher.dispatch("seal_qualification_workflow", {"workflow_id": "wf-1"})
    assert sealed["ok"], sealed
    assert _files(earlier) == before


def _ready_to_seal(editor: Editor) -> None:
    initialize_qualification(
        editor.bundle,
        workflow_id="wf-1",
        target_kind="web",
        application="Sample app",
        application_version="1.0",
        environment_label="local-test",
    )


@pytest.mark.parametrize(
    "command",
    ["apply_workflow_patch", "version_qualification_workflow", "seal_qualification_workflow"],
)
def test_a_key_that_cannot_be_read_is_not_treated_as_absent(
    editor: Editor, monkeypatch: pytest.MonkeyPatch, fake_keyring: Any, command: str
) -> None:
    """A forced collision with a stored key whose lookup fails, then a failed insert."""

    from openadapt_desktop import dispatch
    from openadapt_desktop.bundle_keys import store_bundle_key

    if command == "seal_qualification_workflow":
        _ready_to_seal(editor)
    else:
        _lock(editor)
    base = editor.propose()["base"]
    taken = "wf-1-v2-aaaaaa"
    store_bundle_key(taken, "an earlier version's key")
    before = dict(fake_keyring._store)
    monkeypatch.setattr(dispatch.uuid, "uuid4", _SameName("aaaaaa"))
    read = fake_keyring.get_password

    # Only this entry can't be read, so the source workflow still opens.
    def locked(service: str, account: str) -> str | None:
        if taken in account:
            raise RuntimeError("the keychain is locked")
        return read(service, account)

    def broken(**kwargs: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(fake_keyring, "get_password", locked)
    monkeypatch.setattr(editor.dispatcher, "_register_bundle_version", broken)
    if command == "apply_workflow_patch":
        result = editor.apply(_prune("step_004"), base=base)
    else:
        result = editor.dispatcher.dispatch(command, {"workflow_id": "wf-1"})
        assert "couldn't be read" in result["error"], result
    assert result["ok"] is False
    assert fake_keyring._store == before
    assert editor.nothing_was_saved()


def test_a_key_that_appears_after_the_check_is_kept(fake_keyring: Any) -> None:
    from openadapt_desktop.bundle_keys import BundleKeyError, copy_bundle_key, store_bundle_key

    store_bundle_key("wf-1", "source")
    store_bundle_key("wf-2", "mine")
    for save in (lambda: copy_bundle_key("wf-1", "wf-2"), lambda: generate_bundle_key("wf-2")):
        with pytest.raises(BundleKeyError, match="already uses"):
            save()
    assert load_bundle_key("wf-2") == "mine"


def _setup(editor: Editor, *, record_check: bool) -> Path:
    """Answers for wf-1, and the folder they are kept in."""

    from openadapt_desktop.check_setup import SetupStore

    store = SetupStore(editor.config.data_dir)
    saved = {**store.load("wf-1"), "fixed_values": {"note": "Reviewed"}}
    if record_check:
        saved["record_check_config"] = str(
            store.write_record_check_config("wf-1", {"kind": "rest", "records_path": "/api"})
        )
    store.save("wf-1", saved)
    return store.root


def test_a_leftover_record_check_is_never_reused_or_removed(
    editor: Editor, monkeypatch: pytest.MonkeyPatch
) -> None:
    from openadapt_desktop import dispatch

    _ready_to_seal(editor)
    leftover = editor.config.data_dir / "check_setup" / "wf-1-v2-aaaaaa.record-check.yaml"
    leftover.parent.mkdir(parents=True, exist_ok=True)
    leftover.write_text("mine")

    def broken(**kwargs: Any) -> None:
        raise OSError("disk full")

    # Every name collides, and then one is free but the insert fails.
    for names in (("aaaaaa",), ("aaaaaa", "bbbbbb")):
        monkeypatch.setattr(dispatch.uuid, "uuid4", _SameName(*names))
        with monkeypatch.context() as patch:
            patch.setattr(editor.dispatcher, "_register_bundle_version", broken)
            result = editor.dispatcher.dispatch(
                "seal_qualification_workflow", {"workflow_id": "wf-1"}
            )
        assert result["ok"] is False
        assert leftover.read_text() == "mine"
        assert [path.name for path in leftover.parent.iterdir()] == [leftover.name]
        assert editor.nothing_was_saved()


@pytest.mark.parametrize("name", ["{id}.json", "{id}.record-check.yaml"])
def test_a_setup_file_that_appears_during_the_save_is_kept(
    editor: Editor, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """Only the files this attempt created go away when it fails."""

    from openadapt_desktop import qualification

    _ready_to_seal(editor)
    root = _setup(editor, record_check=True)
    before = {path.name for path in root.iterdir()}
    seal = qualification.seal_qualification_bundle
    appeared: list[Path] = []

    def appear(*args: Any, **kwargs: Any) -> Any:
        appeared.append(root / name.format(id=kwargs["workflow_id"]))
        appeared[0].write_text("mine")
        return seal(*args, **kwargs)

    monkeypatch.setattr(qualification, "seal_qualification_bundle", appear)
    result = editor.dispatcher.dispatch("seal_qualification_workflow", {"workflow_id": "wf-1"})
    assert result["ok"] is False
    assert appeared[0].read_text() == "mine"
    assert {path.name for path in root.iterdir()} == before | {appeared[0].name}
    assert editor.nothing_was_saved()


def test_a_failed_seal_removes_the_setup_it_carried(
    editor: Editor, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ready_to_seal(editor)
    root = _setup(editor, record_check=True)
    before = _files(root)
    carried: list[int] = []

    def broken(**kwargs: Any) -> None:
        carried.append(len(list(root.iterdir())))
        raise OSError("disk full")

    monkeypatch.setattr(editor.dispatcher, "_register_bundle_version", broken)
    result = editor.dispatcher.dispatch("seal_qualification_workflow", {"workflow_id": "wf-1"})
    assert result["ok"] is False and carried == [len(before) + 2]
    assert _files(root) == before and editor.nothing_was_saved()


def test_unknown_workflow_and_older_flow_are_plain(
    editor: Editor, monkeypatch: pytest.MonkeyPatch
) -> None:
    unknown = editor.dispatcher.dispatch("propose_workflow_cleanup", {"workflow_id": "nope"})
    assert unknown == {"ok": False, "workflow_id": "nope", "error": "Unknown workflow nope"}
    from openadapt_desktop import workflow_patch_service as module

    def unavailable(name: str) -> None:
        raise module.FlowFeatureUnavailable("Update OpenAdapt Desktop")

    monkeypatch.setattr(module, "flow_feature", unavailable)
    assert editor.propose()["error"] == "Update OpenAdapt Desktop"


def test_a_step_with_no_label_still_reads_as_a_sentence() -> None:
    from openadapt_desktop.workflow_patch_service import describe_step

    def text(action: ActionKind, **fields: Any) -> str:
        return describe_step(Step(id="s", intent="x", action=action, **fields))

    assert text(ActionKind.CLICK) == "Click a spot on the screen"
    assert text(ActionKind.TYPE, param="due_date") == "Type the due date"
    assert text(ActionKind.SCROLL) == "Scroll the page"
    assert text(ActionKind.WAIT) == "Wait for the screen to settle"
