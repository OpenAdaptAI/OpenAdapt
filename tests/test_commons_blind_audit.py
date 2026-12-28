"""Run with python -m pytest -q test_commons_blind_audit.py."""

from __future__ import annotations

import csv
import io
import json
import py_compile
import sys
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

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
    assert all(p.accepted == p.expected for p in trial.probes)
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
    )
    assert run["audit_verdict"] == "accepted"
    assert run["execution_backend"] == "harbor"
    assert len(run["trials"][0]["probes"]) == 4
    assert saved_reward.read_text() == '{"previous": 0.125}'
    assert not (tmp_path / "logs/reward.txt").exists()
    assert json.loads((tmp_path / "work/state.json").read_text()) == {
        "done": True,
        "keep": 2,
    }
