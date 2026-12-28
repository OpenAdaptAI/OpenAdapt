"""Run with python -m pytest -q test_commons_blind_audit.py."""

from __future__ import annotations

import csv
import io
import json
import math
import py_compile
import sys
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest

# Allow this pair to live together or in OpenAdapt's scripts/ and tests/.
scripts = Path(__file__).resolve().parents[1] / "scripts"
if (scripts / "commons_blind_audit.py").is_file():
    sys.path.insert(0, str(scripts))

import commons_blind_audit as audit  # noqa: E402


def make_task(root: Path, verifier: str, *, info: dict | None = None) -> None:
    (root / "env.yaml").write_text(
        """format: cu.env/1.0
id: thumbnail
track: "1a"
instruction: >
  Export a thumbnail. Preserve the original.
target: image
verifier: grade
seeds: [0, 1]
max_steps: 2
goal:
  size: 256
  channels: [red, green, blue]
""",
        encoding="utf-8",
    )
    (root / "fixture.py").write_text(
        """class Target:
    def reset(self, seed):
        self.seed = seed
        self.state = {"original": "source", "export": "empty"}
        return 0, {}

    def read(self):
        return self.state

    def act(self, action):
        if action == 1:
            return 1, False, {}
        self.state["export"] = "256.png"
        return "do not score the observation", True, FINAL_INFO

    def close(self):
        self.state.clear()

def policy(obs, info):
    return obs + 1

TARGETS = {"image": Target}
WRONG_ACTION = "known-bad.png"
"""
        + f"FINAL_INFO = {info or {}!r}\n",
        encoding="utf-8",
    )
    (root / "verify.py").write_text(
        verifier + '\nVERIFIERS = {"grade": grade}\n', encoding="utf-8"
    )


FAKE = """
def grade(before, after, goal):
    if after["export"] in ("empty", "known-bad.png"):
        return "failed", 0.0
    return "verified", 1.0
"""

STRICT = """
def grade(before, after, goal):
    assert goal["channels"] == ["red", "green", "blue"]
    assert before == {"original": "source", "export": "empty"}
    expected = dict(before, export=f'{goal["size"]}.png')
    if after == expected:
        return "verified", 1.0
    return "failed", 0.0
"""


def test_two_hardcoded_rejections_do_not_fool_the_auditor(tmp_path, capsys):
    make_task(tmp_path, FAKE)
    assert audit.main([str(tmp_path), "--seed", "0"]) == 1
    run = json.loads(capsys.readouterr().out)
    assert run["audit_verdict"] == "rejected"
    checks = {p["name"]: p["accepted"] for p in run["trials"][0]["probes"]}
    assert checks["reference"] is True
    assert checks["no_op"] is False
    assert checks["original/untouched"] is True
    assert run["verifier_fpr"] == 2 / 3
    assert run["verifier_fnr"] == 0


def test_two_string_denylist_fails_even_if_it_guesses_the_first_edit():
    def fake(before, after, goal):
        return after not in ("initial", "exported!")

    run = summarize(audit.audit_trial(fake, "initial", "exported"))
    assert run["audit_verdict"] == "rejected"
    assert run["verifier_fpr"] == 1 / 3


def test_strict_directory_uses_post_policy_read_with_no_verifier_source(tmp_path):
    make_task(
        tmp_path, STRICT, info={"screenshots": ["1.png"], "reopened_file": "image.png"}
    )
    source = tmp_path / "verify.py"
    py_compile.compile(str(source), cfile=str(source.with_suffix(".pyc")), doraise=True)
    source.unlink()
    run = audit.audit_submission(tmp_path)
    assert run["schema_version"] == "commons.eval_run/1.0"
    assert run["audit_verdict"] == "accepted"
    assert run["verifier_fpr"] == run["verifier_fnr"] == 0
    assert run["pass@1"] == run["pass^k"] == 1
    assert run["k"] == 2
    assert [t["seed"] for t in run["trials"]] == [0, 1]
    assert run["trials"][0]["screenshots"] == ["1.png"]
    assert run["trials"][1]["reopened_file"] == "image.png"
    assert not (tmp_path / "__pycache__").exists()


def test_task_reported_transport_failure_overrides_a_good_read(tmp_path, capsys):
    make_task(tmp_path, STRICT, info={"transport_errors": 2})
    assert audit.main([str(tmp_path), "--seed", "1"]) == 2
    run = json.loads(capsys.readouterr().out)
    assert run["audit_verdict"] == "abstained"
    assert run["transport_errors"] == 2
    assert run["pass@1"] is None and run["pass^k"] is None


def test_large_arrays_do_not_crowd_out_other_untouched_fields():
    before = {"pixels": list(range(2000)), "owner": "original", "width": 512}
    after = dict(before, width=256)
    edits = dict(audit.mutations(before, after, limit=3))
    assert edits["owner/untouched"]["owner"] != before["owner"]
    assert edits["owner/untouched"]["width"] == 256


def test_saved_csv_reveals_when_the_reader_discards_the_header(tmp_path):
    make_task(tmp_path, STRICT)
    (tmp_path / "fixture.py").write_text(
        """from pathlib import Path
from tempfile import TemporaryDirectory
import csv

class Target:
    def reset(self, seed):
        self.sandbox = TemporaryDirectory()
        self.path = Path(self.sandbox.name) / "report.csv"
        self.path.write_text("input,output\\nsource,empty\\n")
        return 0, {}

    def act(self, action):
        self.path.write_text("input,output\\nsource,256.png\\n")
        return 1, True, {}

    def read(self):
        with self.path.open() as f:
            original, exported = list(csv.reader(f))[1]
        return {"original": original, "export": exported}

    def close(self):
        assert self.path.read_text() == "input,output\\nsource,256.png\\n"
        self.sandbox.cleanup()

def policy(obs, info):
    return 1

TARGETS = {"image": Target}
""",
        encoding="utf-8",
    )
    run = audit.audit_submission(tmp_path, seeds=[0])
    assert run["audit_verdict"] == "rejected"
    failures = [
        p["name"] for p in run["trials"][0]["probes"] if p["accepted"] != p["expected"]
    ]
    assert failures == ["file/report.csv/csv/header"]


def test_nested_edits_are_independent_and_do_not_leak_into_the_fixture():
    before = {"rows": ["A", "B"], "__meta__": {"revision": 1}, "done": False}
    after = dict(before, done=True)
    goal = {"done": True}

    def verifier(start, candidate, target):
        assert start == before and target == goal
        ok = candidate == after
        start.clear()
        candidate["rows"].clear()
        target.clear()
        return ok

    trial = audit.audit_trial(verifier, before, after, goal)
    names = {p.name for p in trial.probes}
    assert {
        "rows/order",
        "drop_metadata/__meta__",
        "__meta__/revision/untouched",
    } <= names
    labeled = [p for p in trial.probes if p.label == "labeled"]
    assert all(p.accepted == p.expected for p in labeled)
    (swap,) = [p for p in trial.probes if p.label == "unlabeled_challenge"]
    assert (swap.name, swap.expected, swap.accepted) == ("rows/order", None, False)
    assert after["rows"] == ["A", "B"] and goal == {"done": True}


def test_json_and_csv_edits_keep_the_target_value_and_quoted_cells():
    before = '{"metadata":{"version":1},"target":0,"other":4}'
    after = '{"metadata":{"version":1},"target":5,"other":4}'
    edits = dict(audit.mutations(before, after))
    assert json.loads(edits["json/drop_metadata/metadata"]) == {"target": 5, "other": 4}
    changed = json.loads(edits["json/other/untouched"])
    assert changed["other"] != 4 and changed["target"] == 5
    text = 'name,value\r\n"A,B",5\r\nC,8\r\n'
    edits = dict(audit.mutations(text.replace(",5", ",0"), text))
    assert edits["csv/header"].splitlines()[0] != "name,value"
    rows = list(csv.reader(io.StringIO(edits["csv/order"])))
    assert rows == [["name", "value"], ["C", "8"], ["A,B", "5"]]


def test_xml_edits_keep_markup_parseable_and_preserve_other_fields():
    xml = '<svg xmlns="urn:demo"><metadata>keep</metadata><g id="a"/><g id="b"/></svg>'
    edits = dict(audit.mutations("<svg/>", xml))
    assert (
        ET.fromstring(edits["xml/drop_metadata/1"]).find("{urn:demo}metadata") is None
    )
    assert [
        g.get("id") for g in ET.fromstring(edits["xml/order/0"]).findall("{urn:demo}g")
    ] == ["b", "a"]
    assert ET.fromstring(edits["xml/attribute/2/id"])[1].get("id") != "a"


def test_odf_edits_reopen_as_zip_and_preserve_unrelated_members():
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr("mimetype", "application/vnd.oasis.opendocument.text")
        archive.writestr("content.xml", "<doc><p>target</p><p>keep</p></doc>")
        archive.writestr("meta.xml", "<metadata/>")
        archive.writestr("styles.xml", "<style/>")
    edits = dict(audit.mutations(b"", stream.getvalue()))
    with zipfile.ZipFile(io.BytesIO(edits["odf/drop_metadata"])) as z:
        assert "meta.xml" not in z.namelist()
    with zipfile.ZipFile(io.BytesIO(edits["odf/xml/order/0"])) as z:
        assert [p.text for p in ET.fromstring(z.read("content.xml"))] == [
            "keep",
            "target",
        ]
        assert z.read("styles.xml") == b"<style/>"
        assert z.infolist()[0].filename == "mimetype"


def test_spreadsheet_number_edits_change_the_value_and_not_only_its_display():
    def sheet(value):
        return (
            '<t xmlns:office="urn:o" xmlns:table="urn:t">'
            f'<c office:value="{value}"><p>{value}</p></c>'
            '<c office:value="820" table:formula="of:=SUM(A1)"><p>820</p></c></t>'
        )

    edits = dict(audit.mutations(sheet(300), sheet(450)))
    texts = [state for name, state in edits.items() if name.startswith("xml/text/")]
    (cell, total) = ET.fromstring(*texts)
    assert (cell.get("{urn:o}value"), cell[0].text) == ("551", "551")
    assert (total.get("{urn:o}value"), total[0].text) == ("820", "820")


def summarize(*trials, **kwargs):
    return audit.eval_run(
        trials, task_id="synthetic", execution_backend="local", **kwargs
    )


def test_pass_at_one_is_the_mean_and_pass_power_k_requires_every_trial():
    good = audit.Trial(
        True, screenshots=("s.png",), video="v.mp4", reopened_file="out.ods"
    )
    bad = audit.Trial(False)
    run = summarize(good, bad, good)
    assert run["execution_backend"] == "local"
    assert run["pass@1"] == 2 / 3 and run["pass^k"] == 0 and run["k"] == 3
    assert run["verifier_fpr"] is None and run["verifier_fnr"] is None
    assert summarize(good, good, good)["pass^k"] == 1
    assert summarize(bad)["pass@1"] == summarize(bad)["pass^k"] == 0
    trace = json.loads(json.dumps(run))["trials"][0]
    assert trace["screenshots"] == ["s.png"]
    assert trace["video"] == "v.mp4" and trace["reopened_file"] == "out.ods"


def test_false_negatives_come_only_from_known_good_states():
    strict = audit.audit_trial(lambda b, a, g: a == 1, 0, 1)
    broken = audit.audit_trial(lambda b, a, g: False, 0, 1)
    run = summarize(strict, broken)
    assert run["audit_verdict"] == "rejected"
    assert run["verifier_fnr"] == 0.5 and run["verifier_fpr"] == 0
    assert run["pass@1"] == 0.5 and run["pass^k"] == 0


def test_any_transport_error_abstains_even_if_all_recorded_trials_passed():
    trial = audit.audit_trial(lambda b, a, g: a == 1, 0, 1)
    runs = [
        summarize(trial, transport_errors=1),
        summarize(trial, audit.Trial(True, transport_errors=1)),
    ]
    for run in runs:
        assert run["abstained"] and run["transport_errors"] == 1
        assert run["audit_verdict"] == "abstained"
        assert all(
            run[key] is None
            for key in ("pass@1", "pass^k", "verifier_fpr", "verifier_fnr")
        )


def test_timeout_and_malformed_results_never_count_as_rejections():
    def timeout(before, candidate, goal):
        if candidate == before:
            raise TimeoutError
        return candidate == 1

    run = summarize(audit.audit_trial(timeout, 0, 1))
    assert run["transport_errors"] == 1 and run["abstained"]
    invalid = audit.audit_trial(lambda *args: ("verified", float("nan")), 0, 1)
    assert summarize(invalid)["audit_verdict"] == "abstained"


def test_harbor_reads_a_new_reward_for_each_candidate_and_restores_output(tmp_path):
    for folder in ("solution", "tests", "work", "logs"):
        (tmp_path / folder).mkdir()
    saved_reward = tmp_path / "logs/reward.json"
    saved_reward.write_text('{"previous": 0.125}', encoding="utf-8")
    (tmp_path / "task.toml").touch()
    (tmp_path / "solution/solve.sh").write_text(
        """echo '{"done":true,"keep":2}' > state.json\n""", encoding="utf-8"
    )
    (tmp_path / "tests/test.sh").write_text(
        """if [ -f state.json ] && [ "$(cat state.json)" = '{"done":true,"keep":2}' ]; then
    echo '{"score": 1}' > "$VERIFIER_LOG_DIR/reward.json"
else
    echo 0 > "$VERIFIER_LOG_DIR/reward.txt"
fi
""",
        encoding="utf-8",
    )
    run = audit.audit_harbor(
        tmp_path,
        workspace=tmp_path / "work",
        output="state.json",
        reward_dir=tmp_path / "logs",
        seed=5,
    )
    assert run["trials"][0]["seed"] == 5
    assert run["audit_verdict"] == "accepted"
    assert run["execution_backend"] == "harbor"
    assert len(run["trials"][0]["probes"]) == 4
    assert saved_reward.read_text() == '{"previous": 0.125}'
    assert not (tmp_path / "logs/reward.txt").exists()
    assert json.loads((tmp_path / "work/state.json").read_text()) == {
        "done": True,
        "keep": 2,
    }


def table(kind: str, amount: int) -> object:
    """200 rows, in each shape a task may store them. Row 7 is the target."""
    rows = [
        {"item": f"item-{i}", "amount": amount if i == 7 else i} for i in range(200)
    ]
    if kind == "csv":
        lines = [f"{r['item']},{r['amount']}" for r in rows]
        return "\n".join(["item,amount", *lines, ""])
    if kind == "json":
        return json.dumps({"rows": rows})
    if kind == "keyed":
        return {r["item"]: {"amount": r["amount"]} for r in rows}
    if kind == "xml":
        cells = [f"<r><c>{r['item']}</c><c>{r['amount']}</c></r>" for r in rows]
        return f"<t>{''.join(cells)}</t>"
    return {"list": rows, "cells": [list(r.values()) for r in rows]}[kind]


def table_rows(state: object) -> list:
    if isinstance(state, str) and state.startswith("<"):
        return [[c.text for c in r] for r in ET.fromstring(state)]
    if isinstance(state, str) and state.startswith("{"):
        return json.loads(state)["rows"]
    if isinstance(state, str):
        return state.splitlines()
    return list(state.items()) if isinstance(state, dict) else state


KINDS = ("csv", "json", "keyed", "xml", "list", "cells")


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("checked", [range(40), range(0, 200, 5)])
def test_grader_that_checks_40_of_200_rows_is_caught(kind, checked):
    before, after = table(kind, 0), table(kind, 500)
    wanted = table_rows(after)
    target = 8 if kind == "csv" else 7

    def lazy(_before, candidate, _goal):
        rows = table_rows(candidate)
        return len(rows) == len(wanted) and all(
            rows[i] == wanted[i] for i in {*checked, target}
        )

    for seed in range(3):
        run = summarize(audit.audit_trial(lazy, before, after, seed=seed))
        assert run["audit_verdict"] == "rejected", (kind, seed)
        assert run["verifier_fnr"] == 0


@pytest.mark.parametrize("kind", KINDS)
def test_exact_grader_of_a_large_table_is_accepted(kind):
    before, after = table(kind, 0), table(kind, 500)
    trial = audit.audit_trial(lambda b, a, g: a == after, before, after)
    run = summarize(trial)
    assert run["audit_verdict"] == "accepted"
    # Order swaps must not use up the budget for known-wrong states.
    # 64 edits, at most 8 of them swaps, plus the no-op.
    assert sum(p.expected is False for p in trial.probes) >= 57


@pytest.mark.parametrize("kind", ["csv", "list", "cells"])
@pytest.mark.parametrize("column", [0, 1])
def test_grader_that_ignores_one_column_is_caught(kind, column):
    before, after = table(kind, 0), table(kind, 500)

    def cells(state):
        rows = table_rows(state)
        if kind == "csv":
            return [r.split(",")[column] for r in rows]
        return [list(r.values())[column] if kind == "list" else r[column] for r in rows]

    trial = audit.audit_trial(
        lambda b, a, g: a != before and cells(a) == cells(after), before, after
    )
    assert summarize(trial)["audit_verdict"] == "rejected"


def test_same_seed_repeats_the_sample_and_another_seed_changes_it():
    before, after = table("csv", 0), table("csv", 500)

    def names(**kwargs):
        return [name for name, _ in audit.mutations(before, after, **kwargs)]

    assert names(seed=1) == names(seed=1) != names(seed=2)
    assert names() == names(seed=0)
    rows = {int(n.split("/")[2]) for n in names() if n.startswith("csv/cell/")}
    assert len(rows) == 62 and 8 in rows
    assert all(any(q <= r - 1 < q + 25 for r in rows) for q in range(0, 200, 25))


@pytest.mark.parametrize("n", [0, 1, 2, 3, 7, 64, 200])
def test_spread_visits_every_item_once_and_every_quarter_early(n):
    order = list(audit._spread(range(n), audit.random.Random(3)))
    assert sorted(order) == list(range(n))
    if n >= 4:
        assert {i * 4 // n for i in order[:4]} == {0, 1, 2, 3}


@pytest.mark.parametrize("kind", ["csv", "json", "list", "xml"])
def test_order_insensitive_grader_needs_review_but_is_not_rejected(kind):
    before, after = table(kind, 0), table(kind, 500)

    def multiset(state):
        return sorted(map(repr, table_rows(state)))

    run = summarize(
        audit.audit_trial(lambda b, a, g: multiset(a) == multiset(after), before, after)
    )
    assert run["audit_verdict"] == "accepted" and run["verifier_fpr"] == 0
    assert run["review_required"] is True
    assert run["unlabeled_challenges"][0]["accepted"] is True
    assert "order" in run["unlabeled_challenges"][0]["probe"]


def test_a_field_named_order_is_still_a_labeled_probe():
    before, after = {"order": 1, "done": False}, {"order": 1, "done": True}
    run = summarize(audit.audit_trial(lambda b, a, g: a["done"], before, after))
    assert run["audit_verdict"] == "rejected" and not run["review_required"]


def test_partial_reward_on_a_wrong_state_is_reported_but_is_not_a_pass():
    def grade(before, after, goal):
        if after == 1:
            return "verified", 1.0
        return "wrong_effect", 0.5 if after == 0 else 0.0

    trial = audit.audit_trial(grade, 0, 1)
    run = summarize(trial)
    no_op = trial.probes[1]
    assert (no_op.name, no_op.accepted) == ("no_op", False)
    assert no_op.reward_class == "partial_reward"
    assert run["partial_rewards"] == 1 and run["audit_verdict"] == "accepted"


def test_partial_reward_on_the_reference_is_a_failure_not_an_abstention():
    run = summarize(
        audit.audit_trial(
            lambda b, a, g: ("verified", 0.9) if a == 1 else ("failed", 0.0), 0, 1
        )
    )
    assert run["trials"][0]["probes"][0]["reward_class"] == "partial_reward"
    assert run["pass@1"] == 0 and run["verifier_fnr"] == 1
    assert run["audit_verdict"] == "rejected" and not run["abstained"]


def test_verified_label_on_a_wrong_state_is_accepted_whatever_the_reward():
    for reward in (None, 0.0, 0.5):
        trial = audit.audit_trial(
            lambda b, a, g: ("verified", 1.0 if a == 1 else reward), 0, 1
        )
        assert summarize(trial)["audit_verdict"] == "rejected"


@pytest.mark.parametrize("reward", [-1.0, 0.0, 1e-9, 0.5, 0.999, 1, 1.0, 1.5])
def test_reward_classes_match_the_harbor_audit(reward):
    pytest.importorskip("yaml")
    harbor = pytest.importorskip("commons_harbor")
    rejected = harbor.StateResult("state", reward=reward).rejected
    name = audit.classify_reward(reward)
    assert (name != "full_reward") == rejected
    assert (name == "partial_reward") == (0 < reward < 1)
    if name != "full_reward":
        assert audit._accepted(("failed", reward), expected=False)[0] is False
    with pytest.raises(ValueError):
        audit.classify_reward(math.nan)


@pytest.mark.parametrize(
    "content", ['{"reward": 0.5, "other": 1}', '{"score": 0.5}', "0.5"]
)
def test_harbor_partial_reward_reads_the_same_in_both_audits(tmp_path, content):
    pytest.importorskip("yaml")
    harbor = pytest.importorskip("commons_harbor")
    for folder in ("solution", "tests", "work", "logs"):
        (tmp_path / folder).mkdir()
    (tmp_path / "task.toml").touch()
    (tmp_path / "solution/solve.sh").write_text("printf done > out.txt\n")
    (tmp_path / "full.json").write_text('{"reward": 1}')
    (tmp_path / "partial.json").write_text(content)
    (tmp_path / "tests/test.sh").write_text(
        f"""name=partial
[ "$(cat out.txt 2>/dev/null)" = done ] && name=full
cp "{tmp_path}/$name.json" "$VERIFIER_LOG_DIR/reward.json"
"""
    )
    run = audit.audit_harbor(
        tmp_path,
        workspace=tmp_path / "work",
        output="out.txt",
        reward_dir=tmp_path / "logs",
    )
    reward = harbor.parse_reward(content, None)
    assert harbor.StateResult("wrong", reward=reward).rejected
    assert run["audit_verdict"] == "accepted" and run["verifier_fpr"] == 0
    assert run["partial_rewards"] == len(run["trials"][0]["probes"]) - 1 > 0


def test_harbor_scripts_do_not_see_the_callers_secrets(tmp_path, monkeypatch):
    for name in ("ANTHROPIC_API_KEY", "AWS_SECRET_ACCESS_KEY", "HARMLESS_NAME"):
        monkeypatch.setenv(name, "planted-secret")
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    for folder in ("solution", "tests", "work", "logs"):
        (tmp_path / folder).mkdir()
    (tmp_path / "task.toml").touch()
    (tmp_path / "solution/solve.sh").write_text(
        f'env > "{tmp_path}/solve.env"\nprintf done > out.txt\n'
    )
    (tmp_path / "tests/test.sh").write_text(
        f"""env > "{tmp_path}/test.env"
[ "$(cat out.txt 2>/dev/null)" = done ] && score=1 || score=0
echo $score > "$VERIFIER_LOG_DIR/reward.txt"
"""
    )
    run = audit.audit_harbor(
        tmp_path,
        workspace=tmp_path / "work",
        output="out.txt",
        reward_dir=tmp_path / "logs",
    )
    assert run["audit_verdict"] == "accepted"
    # Bash sets the last three itself.
    allowed = {"PATH", "HOME", "TMPDIR", "VERIFIER_LOG_DIR", "PWD", "SHLVL", "_"}
    for name in ("solve.env", "test.env"):
        text = (tmp_path / name).read_text()
        assert "planted-secret" not in text
        seen = {line.partition("=")[0] for line in text.splitlines()}
        assert {"PATH", "TMPDIR", "VERIFIER_LOG_DIR"} <= seen <= allowed | {"OLDPWD"}
