"""Tests for the required ``review-verdict`` check (scripts/ci/review_verdict.py).

The comment bodies in ``fixtures/review_verdict/real_comments.json`` are real
Grok, Codex, Claude and Gemini comments copied from #2756, #2769, #2411,
#2440 and #2832. The merge-from-main and merge-queue tests build real git repositories.
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from scripts.ci import review_verdict as rv

FIXTURES = json.loads(
    (
        Path(__file__).parent / "fixtures" / "review_verdict" / "real_comments.json"
    ).read_text(encoding="utf-8")
)
CONFIG = rv.load_config(json.loads(rv.CONFIG_PATH.read_text(encoding="utf-8")))
PATTERNS = rv.protected_patterns(
    json.loads((rv.ROOT / CONFIG.manifest_path).read_text(encoding="utf-8"))
)
PROTECTED = [{"filename": "packages/flow/openadapt_flow/runtime/replay/confirming.py"}]
UNPROTECTED = [{"filename": "README.md"}]

# Heads named by the real comments.
H2756_RC1 = "37a44504062797de54814efe4f83f482cd7a94c1"
H2756_MERGE = "a56440d6059ec9b89c1d162e3809acbcec4547fe"
H2756_APPROVED = "009f73ddc4665b2851c534aaa785f9a039c8a891"
H2756_RC_AFTER = "ab11b31ecbbe3c3a9d87f3b6e031a6d31ae1fd63"
H2769 = "53549f357c4af8f6d16a1e1b0b06ccd31f65c5a9"
H2411 = "9eb34524eceeba16e7ccd6c1ac9e7fc27774ac6e"
H2832 = "93a9fe9a203017eb3b39b8117e5feda94c17437d"
OTHER = "f" * 40


def real(pr: int, head: str | None = None, first_line: str | None = None) -> list[dict]:
    items = FIXTURES[str(pr)]
    if head is not None:
        items = [c for c in items if f"Reviewed-Head: {head}" in c["body"]]
    if first_line is not None:
        items = [c for c in items if c["body"].startswith(first_line)]
    assert items, (pr, head, first_line)
    return items


def comment(body: str, *, at: str, login: str = "abrichr", cid: int = 1) -> dict:
    return {
        "id": cid,
        "html_url": f"https://example.invalid/{cid}",
        "created_at": at,
        "user": {"login": login},
        "body": body,
    }


def header(verdict: str, reviewer: str, head: str) -> str:
    return (
        f"## Independent adversarial review: {verdict}\n"
        f"From: {reviewer}\nReviewed-Head: {head}\n\nBody text."
    )


def only_same(head: str):
    def currency(reviewed: str) -> tuple[str, str]:
        if reviewed == head:
            return rv.SAME, "same"
        return rv.STALE, "not the current head"

    return currency


def verdict(
    head: str,
    comments: list[dict],
    *,
    files: list[dict] = PROTECTED,
    reviews: list[dict] | None = None,
    currency=None,
    config: rv.Config = CONFIG,
    files_complete: bool = True,
) -> rv.Outcome:
    return rv.evaluate(
        head=head,
        files=files,
        files_complete=files_complete,
        comments=comments,
        reviews=reviews or [],
        config=config,
        patterns=PATTERNS,
        currency=currency or only_same(head),
    )


# --- protected paths -------------------------------------------------------


def test_unprotected_pull_request_passes_without_a_review() -> None:
    outcome = verdict(OTHER, [], files=UNPROTECTED)
    assert outcome.passed
    assert outcome.description == "no protected paths"


def test_truncated_file_list_counts_as_protected() -> None:
    outcome = verdict(OTHER, [], files=UNPROTECTED, files_complete=False)
    assert not outcome.passed


@pytest.mark.parametrize(
    "path",
    [
        "openadapt/wrap_sdk.py",
        "openadapt/simplex_transducer.py",
        "openadapt/transducer_macros.py",
        "packages/kernel/src/openadapt_kernel/policy.py",
        ".github/workflows/ci.yml",
        ".github/actions/apt-install/action.yml",
        ".github/review-verdict.json",
        "scripts/ci/review_verdict.py",
        "packages/flow/openadapt_flow/verifier.py",
        "packages/flow/openadapt_flow/runtime/replay/confirming.py",
        "packages/flow/openadapt_flow/runtime/worklist_copilot.py",
        "packages/flow/openadapt_flow/receipt_log.py",
        "packages/flow/openadapt_flow/seal_keys.py",
    ],
)
def test_protected_paths_come_from_the_manifest(path: str) -> None:
    assert rv.protected_matches([path], PATTERNS) == [path]


def test_unlisted_paths_are_not_protected() -> None:
    paths = ["README.md", "packages/flow/openadapt_flow/cli.py", "openadapt/cli.py"]
    assert rv.protected_matches(paths, PATTERNS) == []


def test_renaming_a_protected_file_away_counts() -> None:
    files = [{"filename": "attic/old.py", "previous_filename": "openadapt/wrap_sdk.py"}]
    assert not verdict(OTHER, [], files=files).passed


def test_every_area_of_the_old_gate_is_still_present() -> None:
    manifest = json.loads((rv.ROOT / CONFIG.manifest_path).read_text())
    ids = {area["id"] for area in manifest["areas"]}
    assert {
        "verification-authority",
        "receipts-and-signing",
        "safety-gate-itself",
        "wrap-and-transducer",
        "governed-kernel",
        "runtime-replay-and-confirmation",
        "ci-workflows",
    } <= ids


def test_workflows_that_write_or_feed_a_required_check_are_protected() -> None:
    # ci-workflows lists workflows one by one. A new workflow that writes with
    # a token, reads a secret, or is called by a protected workflow must be
    # added there; read-only test and benchmark workflows may stay out.
    workflows = sorted((rv.ROOT / ".github" / "workflows").glob("*.yml"))
    protected = {
        w.name
        for w in workflows
        if rv.protected_matches([f".github/workflows/{w.name}"], PATTERNS)
    }
    called = {
        name
        for w in workflows
        if w.name in protected
        for name in re.findall(
            r"uses:\s*\./\.github/workflows/([\w.-]+\.yml)", w.read_text()
        )
    }
    risky = {
        w.name
        for w in workflows
        if re.search(r":\s*write\b|\bsecrets\.|pull_request_target", w.read_text())
    }
    assert {"ci.yml", "packages.yml", "review-verdict.yml"} <= protected
    assert (risky | called) - protected == set()


# --- real comments -----------------------------------------------------------


def test_no_review_fails() -> None:
    outcome = verdict(OTHER, [])
    assert not outcome.passed
    assert "no recognized review" in outcome.description


def test_real_request_changes_at_the_exact_head_fails() -> None:
    # #2769 merged over this.
    outcome = verdict(H2769, real(2769, H2769))
    assert not outcome.passed
    assert (
        outcome.description == f"newest review is Grok REQUEST CHANGES at {H2769[:8]}"
    )


def test_real_request_changes_then_approve_passes() -> None:
    comments = [
        *real(2756, H2756_RC1),
        *real(2756, H2756_MERGE),
        *real(2756, H2756_APPROVED),
    ]
    outcome = verdict(H2756_APPROVED, comments)
    assert outcome.passed, outcome
    assert outcome.description == f"APPROVE from Grok at {H2756_APPROVED[:8]}"


def test_real_approve_for_an_older_head_is_stale() -> None:
    comments = [*real(2756, H2756_RC1), *real(2756, H2756_APPROVED)]
    outcome = verdict(H2756_RC_AFTER, comments)
    assert not outcome.passed
    assert outcome.description == (
        f"newest Grok APPROVE is for {H2756_APPROVED[:8]}, not head {H2756_RC_AFTER[:8]}"
    )


def test_real_request_changes_after_an_approve_fails() -> None:
    comments = [*real(2756, H2756_APPROVED), *real(2756, H2756_RC_AFTER)]
    outcome = verdict(H2756_RC_AFTER, comments)
    assert not outcome.passed
    assert "REQUEST CHANGES" in outcome.description


def test_real_codex_approve_passes_and_a_gemini_note_is_ignored() -> None:
    comments = real(2411)
    assert any(c["body"].startswith("From: Gemini") for c in comments)
    outcome = verdict(H2411, comments)
    assert outcome.passed
    assert outcome.description == f"APPROVE from Codex at {H2411[:8]}"


def test_real_claude_reviews_count() -> None:
    claude = real(2440)
    head = re.search(r"Reviewed-Head: ([0-9a-f]{40})", claude[1]["body"]).group(1)
    outcome = verdict(head, claude[:2])
    assert outcome.passed, outcome
    assert outcome.description == f"APPROVE from Claude at {head[:8]}"


def test_real_gemini_approve_on_a_newer_head_unblocks_2832() -> None:
    # Grok asked for changes on #2832 and then ran out of credits; Gemini
    # approved the current head, which Grok's last review predates.
    comments = real(2832)
    outcome = verdict(H2832, comments)
    assert outcome.passed, outcome
    assert outcome.description == f"APPROVE from Gemini at {H2832[:8]}"


def test_claude_and_gemini_approvals_at_the_same_head_do_not_clear_a_blocker() -> None:
    # Another reviewer's APPROVE of the blocker's own head leaves it standing.
    masked = [
        *real(2769, H2769),
        comment(header("APPROVE", "Claude", H2769), at="2026-11-30T00:00:00Z"),
        comment(header("APPROVE", "Gemini", H2769), at="2026-11-30T00:01:00Z"),
    ]
    outcome = verdict(H2769, masked)
    assert not outcome.passed
    assert "Grok REQUEST CHANGES" in outcome.description


def test_a_review_body_from_an_unlisted_account_is_ignored() -> None:
    body = real(2756, H2756_APPROVED)[0]["body"]
    outcome = verdict(
        H2756_APPROVED, [comment(body, at="2026-11-30T00:00:00Z", login="mallory")]
    )
    assert not outcome.passed
    assert "no recognized review" in outcome.description


# --- strict parsing ----------------------------------------------------------


@pytest.mark.parametrize(
    "heading",
    [
        "APPROVE if Richard OKs",
        "APPROVE (pending founder sign-off)",
        "APPROVE, conditionally",
        "LGTM",
        "**APPROVE**",
    ],
)
def test_conditional_or_unrecognized_approve_fails(heading: str) -> None:
    body = real(2756, H2756_APPROVED)[0]["body"].replace(
        "review: APPROVE", f"review: {heading}", 1
    )
    outcome = verdict(H2756_APPROVED, [comment(body, at="2026-11-30T00:00:00Z")])
    assert not outcome.passed
    assert "malformed" in outcome.description


def test_block_fails() -> None:
    body = header("BLOCK", "Codex", OTHER)
    outcome = verdict(OTHER, [comment(body, at="2026-11-30T00:00:00Z")])
    assert not outcome.passed
    assert outcome.description == f"newest review is Codex BLOCK at {OTHER[:8]}"


def test_blank_lines_and_spacing_in_the_header_are_accepted() -> None:
    body = (
        "## Independent adversarial review:   APPROVE  \n\n"
        "From: Codex\n\nReviewed-Head: " + OTHER + "\n\nText."
    )
    assert verdict(OTHER, [comment(body, at="2026-11-30T00:00:00Z")]).passed


def test_a_header_in_fenced_code_is_not_a_review() -> None:
    body = "Notes.\n\n```\n" + header("APPROVE", "Grok", OTHER) + "\n```\n"
    outcome = verdict(OTHER, [comment(body, at="2026-11-30T00:00:00Z")])
    assert not outcome.passed
    assert "no recognized review" in outcome.description


@pytest.mark.parametrize(
    "body",
    [
        "<!--\n" + header("APPROVE", "Grok", OTHER) + "\n-->\nNotes.",
        "> " + header("APPROVE", "Grok", OTHER).replace("\n", "\n> "),
        "Intro prose first.\n\n" + header("APPROVE", "Grok", OTHER),
    ],
)
def test_hidden_quoted_or_late_headers_cannot_approve(body: str) -> None:
    outcome = verdict(OTHER, [comment(body, at="2026-11-30T00:00:00Z")])
    assert not outcome.passed
    assert "hidden, quoted or not at the top" in outcome.description


def test_a_request_changes_with_preamble_still_blocks() -> None:
    approve = comment(
        header("APPROVE", "Grok", OTHER), at="2026-11-29T10:00:00Z", cid=1
    )
    blocker = comment(
        "Re-review below.\n\n" + header("REQUEST CHANGES", "Grok", OTHER),
        at="2026-11-29T11:00:00Z",
        cid=2,
    )
    assert not verdict(OTHER, [approve, blocker]).passed
    hidden = comment(
        "<!-- " + header("REQUEST CHANGES", "Grok", OTHER) + " -->",
        at="2026-11-29T11:00:00Z",
        cid=3,
    )
    assert not verdict(OTHER, [approve, hidden]).passed
    # Another reviewer's approval doesn't clear it; the same reviewer's does.
    codex = comment(header("APPROVE", "Codex", OTHER), at="2026-11-29T12:00:00Z", cid=4)
    outcome = verdict(OTHER, [approve, blocker, codex])
    assert not outcome.passed
    assert "Grok malformed review" in outcome.description
    grok = comment(header("APPROVE", "Grok", OTHER), at="2026-11-29T13:00:00Z", cid=5)
    assert verdict(OTHER, [approve, blocker, codex, grok]).passed


def test_a_conditional_approve_is_not_cleared_by_another_reviewer() -> None:
    conditional = comment(
        header("APPROVE if Richard OKs", "Grok", OTHER),
        at="2026-11-29T10:00:00Z",
        cid=1,
    )
    codex = comment(header("APPROVE", "Codex", OTHER), at="2026-11-29T11:00:00Z", cid=2)
    assert not verdict(OTHER, [conditional, codex]).passed


@pytest.mark.parametrize(
    ("body", "problem"),
    [
        (
            header("APPROVE", "Grok", OTHER) + f"\nReviewed-Head: {'e' * 40}",
            "2 Reviewed-Head",
        ),
        (header("APPROVE", "Grok", OTHER[:12]), "not a full 40-character SHA"),
        (f"From: Grok\nReviewed-Head: {OTHER}\n\nLooks fine.", "no verdict heading"),
        (
            header("APPROVE", "Grok", OTHER)
            + "\n\n## Independent adversarial review: REQUEST CHANGES",
            "ambiguous",
        ),
        (
            f"## Independent adversarial review: APPROVE\nFrom: Grok\nFrom: Codex\n"
            f"Reviewed-Head: {OTHER}",
            "more than one From",
        ),
    ],
)
def test_malformed_recognized_reviews_fail_closed(body: str, problem: str) -> None:
    outcome = verdict(OTHER, [comment(body, at="2026-11-30T00:00:00Z")])
    assert not outcome.passed
    assert problem in " ".join([outcome.description, *outcome.details])


def test_newest_means_created_not_edited() -> None:
    old_approve = comment(
        header("APPROVE", "Grok", OTHER), at="2026-11-29T10:00:00Z", cid=1
    )
    old_approve["updated_at"] = "2026-11-30T10:00:00Z"
    newer_block = comment(
        header("REQUEST CHANGES", "Grok", OTHER), at="2026-11-29T11:00:00Z", cid=2
    )
    assert not verdict(OTHER, [newer_block, old_approve]).passed


# --- a blocker stands until its reviewer approves ---------------------------


def test_another_reviewers_approve_does_not_clear_a_blocker_at_this_head() -> None:
    comments = [
        comment(
            header("REQUEST CHANGES", "Grok", OTHER), at="2026-11-29T10:00:00Z", cid=1
        ),
        comment(header("APPROVE", "Codex", OTHER), at="2026-11-29T11:00:00Z", cid=2),
    ]
    outcome = verdict(OTHER, comments)
    assert not outcome.passed
    assert "neither Grok nor another reviewer" in outcome.description
    comments.append(
        comment(header("APPROVE", "Grok", OTHER), at="2026-11-29T12:00:00Z", cid=3)
    )
    assert verdict(OTHER, comments).passed


def test_another_reviewers_approve_at_a_newer_head_clears_a_blocker() -> None:
    # Merges from main only, so Grok's blocker still covers the head; Codex
    # approving the newer SHA clears it all the same (#2832).
    older = "e" * 40

    def equivalent(reviewed: str) -> tuple[str, str]:
        if reviewed == OTHER:
            return rv.SAME, "same"
        return rv.EQUIVALENT, "clean merges from main"

    blocker = comment(
        header("REQUEST CHANGES", "Grok", older), at="2026-11-29T10:00:00Z", cid=1
    )
    codex = comment(header("APPROVE", "Codex", OTHER), at="2026-11-29T11:00:00Z", cid=2)
    assert verdict(OTHER, [blocker, codex], currency=equivalent).passed
    # An approval posted before the blocker clears nothing.
    early = comment(header("APPROVE", "Codex", OTHER), at="2026-11-29T09:00:00Z", cid=3)
    assert not verdict(OTHER, [early, blocker], currency=equivalent).passed


def test_a_note_without_a_verdict_heading_is_not_a_blocker() -> None:
    note = comment(
        f"From: Gemini\nReviewed-Head: {OTHER}\n\nCI-only fix.",
        at="2026-11-29T10:00:00Z",
        cid=1,
    )
    codex = comment(header("APPROVE", "Codex", OTHER), at="2026-11-29T11:00:00Z", cid=2)
    assert verdict(OTHER, [note, codex]).passed
    # Newest, it still can't approve.
    assert not verdict(
        OTHER, [codex, {**note, "created_at": "2026-11-29T12:00:00Z"}]
    ).passed


def test_a_blocker_on_a_replaced_head_does_not_stand() -> None:
    comments = [
        comment(
            header("REQUEST CHANGES", "Grok", "e" * 40),
            at="2026-11-29T10:00:00Z",
            cid=1,
        ),
        comment(header("APPROVE", "Codex", OTHER), at="2026-11-29T11:00:00Z", cid=2),
    ]
    assert verdict(OTHER, comments).passed


def test_when_git_cannot_decide_an_approve_fails_and_a_newer_head_decides() -> None:
    def unknown(reviewed: str) -> tuple[str, str]:
        if reviewed == OTHER:
            return rv.SAME, "same"
        return rv.UNKNOWN, "fetch failed"

    approve_old = [
        comment(header("APPROVE", "Grok", "e" * 40), at="2026-11-29T10:00:00Z")
    ]
    assert not verdict(OTHER, approve_old, currency=unknown).passed
    blocker_old = [
        comment(
            header("REQUEST CHANGES", "Grok", "e" * 40),
            at="2026-11-29T10:00:00Z",
            cid=1,
        ),
        comment(header("APPROVE", "Codex", OTHER), at="2026-11-29T11:00:00Z", cid=2),
    ]
    # Codex approved a newer SHA than Grok's blocker named, which clears it
    # whether or not that blocker still covers the head.
    assert verdict(OTHER, blocker_old, currency=unknown).passed
    # Without a later approval, the newest review is still the blocker.
    assert not verdict(OTHER, blocker_old[:1], currency=unknown).passed


# --- author vendor -----------------------------------------------------------


@pytest.mark.parametrize(
    ("body", "vendor"),
    [
        ("Summary.\n\nAuthor-Vendor: Claude\n", "claude"),
        ("author-vendor:  **Codex** (session 4)", "codex"),
        ("No line here.", None),
        (None, None),
        ("```\nAuthor-Vendor: Claude\n```", None),
        ("<!-- Author-Vendor: Claude -->", None),
        ("Author-Vendor: Claude\nAuthor-Vendor: Grok", None),
    ],
)
def test_author_vendor_is_read_from_visible_body_lines(
    body: str | None, vendor: str | None
) -> None:
    assert rv.author_vendor(body) == vendor


def test_the_author_vendor_cannot_review_its_own_pull_request() -> None:
    own = [comment(header("APPROVE", "Claude", OTHER), at="2026-11-29T10:00:00Z")]
    assert verdict(OTHER, own).passed  # no Author-Vendor: line, not checked
    outcome = rv.evaluate(
        head=OTHER,
        files=PROTECTED,
        files_complete=True,
        comments=own,
        reviews=[],
        config=CONFIG,
        patterns=PATTERNS,
        currency=only_same(OTHER),
        vendor="claude",
    )
    assert not outcome.passed
    assert "independent of claude" in outcome.description
    codex = comment(header("APPROVE", "Codex", OTHER), at="2026-11-29T11:00:00Z", cid=2)
    assert rv.evaluate(
        head=OTHER,
        files=PROTECTED,
        files_complete=True,
        comments=[*own, codex],
        reviews=[],
        config=CONFIG,
        patterns=PATTERNS,
        currency=only_same(OTHER),
        vendor="claude",
    ).passed


# --- configuration -----------------------------------------------------------


def _config(**changes: Any) -> dict[str, Any]:
    data = json.loads(rv.CONFIG_PATH.read_text())
    data.update(changes)
    return data


def test_app_identity_native_reviews_count_when_configured() -> None:
    config = rv.load_config(
        _config(
            sources=["pull_request_review"],
            authors=[
                {
                    "login": "openadapt-grok[bot]",
                    "reviewers": ["Grok"],
                    "native_reviews": True,
                }
            ],
        )
    )
    native = {
        "id": 9,
        "user": {"login": "openadapt-grok[bot]"},
        "state": "APPROVED",
        "commit_id": OTHER,
        "submitted_at": "2026-11-30T00:00:00Z",
        "body": "Looks right.",
    }
    outcome = verdict(OTHER, real(2769, H2769), reviews=[native], config=config)
    assert outcome.passed, outcome  # comments are no longer a source
    changes = {**native, "state": "CHANGES_REQUESTED"}
    assert not verdict(OTHER, [], reviews=[changes], config=config).passed
    dismissed = {**native, "state": "DISMISSED"}
    assert not verdict(OTHER, [], reviews=[dismissed], config=config).passed
    disagree = {**native, "body": header("REQUEST CHANGES", "Grok", OTHER)}
    assert not verdict(OTHER, [], reviews=[disagree], config=config).passed


def test_founder_pull_request_review_bodies_are_parsed_like_comments() -> None:
    review = {
        "id": 3,
        "user": {"login": "abrichr"},
        "state": "COMMENTED",
        "submitted_at": "2026-11-30T00:00:00Z",
        "body": header("APPROVE", "Codex", OTHER),
    }
    assert verdict(OTHER, [], reviews=[review]).passed


@pytest.mark.parametrize(
    "changes",
    [
        {"sources": ["email"]},
        {"sources": []},
        {"authors": []},
        {"authors": [{"login": "a b", "reviewers": ["Grok"]}]},
        {
            "authors": [
                {
                    "login": "x[bot]",
                    "reviewers": ["Grok", "Codex"],
                    "native_reviews": True,
                }
            ]
        },
        {"authors": [{"login": "abrichr", "reviewers": ["Grok"], "admin": True}]},
        {"schema_version": 2},
        {"extra": 1},
        {"max_review_rounds": 0},
        {"max_review_rounds": "2"},
        {"max_review_rounds": True},
        {"note": 3},
    ],
)
def test_bad_config_is_refused(changes: dict[str, Any]) -> None:
    with pytest.raises(rv.ReviewVerdictError):
        rv.load_config(_config(**changes))


def test_shipped_config_lists_the_founder_relay_for_all_four_vendors() -> None:
    assert set(CONFIG.authors) == {"abrichr"}
    assert CONFIG.authors["abrichr"].reviewers == ("Claude", "Codex", "Grok", "Gemini")
    assert CONFIG.max_review_rounds == 2
    assert CONFIG.status_context == "review-verdict"


# --- git: merges from main ----------------------------------------------------


def _git_version() -> tuple[int, ...]:
    out = subprocess.run(["git", "--version"], capture_output=True, text=True).stdout
    return tuple(int(x) for x in re.findall(r"\d+", out)[:2])


requires_merge_tree = pytest.mark.skipif(
    _git_version() < (2, 38), reason="git merge-tree --write-tree needs git 2.38"
)


class Repo:
    def __init__(self, path: Path):
        self.path = path
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "user.name", "Test")
        self.git("config", "commit.gpgsign", "false")

    def git(self, *args: str, check: bool = True) -> str:
        result = subprocess.run(
            ["git", *args], cwd=self.path, capture_output=True, text=True
        )
        if check and result.returncode != 0:
            raise AssertionError(result.stderr)
        return result.stdout.strip()

    def write(self, name: str, lines: list[str]) -> None:
        (self.path / name).write_text("\n".join(lines) + "\n")

    def commit(self, message: str) -> str:
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)
        return self.git("rev-parse", "HEAD")

    def edit(self, name: str, line: int, text: str) -> None:
        lines = (self.path / name).read_text().splitlines()
        lines[line] = text
        self.write(name, lines)

    def merge_main(self) -> str:
        self.git("merge", "-q", "--no-edit", "main")
        return self.git("rev-parse", "HEAD")


LINES = [f"line {i}" for i in range(30)]


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    r = Repo(tmp_path)
    r.write("a.txt", LINES)
    r.write("b.txt", LINES)
    r.commit("base")
    r.git("checkout", "-q", "-b", "pr")
    r.edit("b.txt", 15, "pr change")
    r.commit("pr change")
    return r


def _main_moves(r: Repo, name: str, line: int, text: str) -> None:
    r.git("checkout", "-q", "main")
    r.edit(name, line, text)
    r.commit(f"main edits {name}:{line}")
    r.git("checkout", "-q", "pr")


def _currency(r: Repo, reviewed: str, head: str) -> tuple[str, str]:
    return rv.merge_currency(rv.Git(r.path, main_ref="refs/heads/main"), reviewed, head)


@requires_merge_tree
def test_clean_merge_from_main_keeps_the_review_current(repo: Repo) -> None:
    reviewed = repo.git("rev-parse", "HEAD")
    # main changes a context line next to the PR's change, as on #2756.
    _main_moves(repo, "b.txt", 13, "main change near the pr")
    _main_moves(repo, "a.txt", 2, "main change elsewhere")
    head = repo.merge_main()
    assert _currency(repo, reviewed, head)[0] == rv.EQUIVALENT
    # And a second merge from main on top, as on #2756 (a56440d6, c2d77e2a).
    _main_moves(repo, "a.txt", 25, "later main change")
    head2 = repo.merge_main()
    state, reason = _currency(repo, reviewed, head2)
    assert state == rv.EQUIVALENT, reason


@requires_merge_tree
def test_merge_with_a_hand_edit_is_stale(repo: Repo) -> None:
    reviewed = repo.git("rev-parse", "HEAD")
    _main_moves(repo, "a.txt", 2, "main change")
    repo.git("merge", "-q", "--no-commit", "main")
    repo.edit("b.txt", 20, "smuggled in the merge")
    head = repo.commit("Merge branch 'main' into pr")
    state, reason = _currency(repo, reviewed, head)
    assert state == rv.STALE
    assert "differs from a clean merge" in reason


@requires_merge_tree
def test_merge_that_resolved_conflicts_is_stale(repo: Repo) -> None:
    reviewed = repo.git("rev-parse", "HEAD")
    _main_moves(repo, "b.txt", 15, "main's competing change")
    repo.git("merge", "-q", "main", check=False)
    repo.edit("b.txt", 15, "pr change")
    lines = [
        line
        for line in (repo.path / "b.txt").read_text().splitlines()
        if not line.startswith(("<<<<<<<", "=======", ">>>>>>>", "main's competing"))
    ]
    repo.write("b.txt", lines)
    head = repo.commit("Merge branch 'main' into pr")
    state, reason = _currency(repo, reviewed, head)
    assert state == rv.STALE
    assert "resolved conflicts" in reason


@requires_merge_tree
def test_merge_from_a_branch_not_on_main_is_stale(repo: Repo) -> None:
    reviewed = repo.git("rev-parse", "HEAD")
    repo.git("checkout", "-q", "-b", "side", "main")
    repo.edit("a.txt", 3, "side change")
    repo.commit("side")
    repo.git("checkout", "-q", "pr")
    repo.git("merge", "-q", "--no-edit", "side")
    head = repo.git("rev-parse", "HEAD")
    state, reason = _currency(repo, reviewed, head)
    assert state == rv.STALE
    assert "not on main" in reason


@requires_merge_tree
def test_a_new_commit_after_the_review_is_stale(repo: Repo) -> None:
    reviewed = repo.git("rev-parse", "HEAD")
    _main_moves(repo, "a.txt", 2, "main change")
    repo.merge_main()
    repo.edit("b.txt", 22, "new pr work")
    head = repo.commit("more work")
    state, reason = _currency(repo, reviewed, head)
    assert state == rv.STALE
    assert "is not a merge from main" in reason


@requires_merge_tree
def test_main_absorbing_part_of_the_pr_changes_its_own_diff(repo: Repo) -> None:
    repo.edit("a.txt", 5, "pr change two")
    reviewed = repo.commit("second pr change")
    _main_moves(repo, "a.txt", 5, "pr change two")  # main lands the same line
    head = repo.merge_main()
    state, reason = _currency(repo, reviewed, head)
    assert state == rv.STALE
    assert "own diff changed" in reason


@requires_merge_tree
def test_a_force_pushed_away_head_is_stale(repo: Repo) -> None:
    head = repo.git("rev-parse", "HEAD")
    state, _ = _currency(repo, "e" * 40, head)
    assert state == rv.STALE


def test_parse_own_diff_ignores_positions_and_context() -> None:
    first = (
        "diff --git a/x.py b/x.py\nindex 1..2 100644\n--- a/x.py\n+++ b/x.py\n"
        "@@ -10 +10 @@\n-old\n+new\n"
    )
    moved = first.replace("@@ -10 +10 @@", "@@ -42 +42 @@")
    assert (
        rv.parse_own_diff(first)
        == rv.parse_own_diff(moved)
        == {"x.py": ("-old", "+new")}
    )


# --- merge queue -------------------------------------------------------------


def _queue(repo: Repo) -> tuple[str, list[str], str]:
    base = repo.git("rev-parse", "main")
    pr1 = repo.git("rev-parse", "pr")
    repo.git("checkout", "-q", "-b", "pr2", "main")
    repo.edit("a.txt", 7, "pr2 change")
    pr2 = repo.commit("pr2")
    repo.git("checkout", "-q", "-b", "queue", "main")
    repo.git("merge", "-q", "--no-ff", "--no-edit", pr1)
    repo.git("merge", "-q", "--no-ff", "--no-edit", pr2)
    return base, [pr1, pr2], repo.git("rev-parse", "HEAD")


def test_queued_heads_walks_the_merge_group_chain(repo: Repo) -> None:
    base, heads, group = _queue(repo)
    git = rv.Git(repo.path, main_ref="refs/heads/main")
    assert rv.queued_heads(git, base, group) == heads


def test_queued_heads_refuses_a_squashed_group(repo: Repo) -> None:
    base = repo.git("rev-parse", "main")
    repo.git("checkout", "-q", "-b", "squashed", "main")
    repo.edit("a.txt", 9, "squashed")
    group = repo.commit("squash")
    with pytest.raises(rv.ReviewVerdictError):
        rv.queued_heads(rv.Git(repo.path, main_ref="refs/heads/main"), base, group)


# --- the whole run, with a recorded GitHub API --------------------------------


class FakeGitHub:
    def __init__(self, pulls: dict[int, dict[str, Any]]):
        self.pulls = pulls
        self.posted: list[tuple[str, dict[str, Any]]] = []

    def request(self, path: str, *, method: str = "GET", data: Any = None) -> Any:
        if method == "POST":
            self.posted.append((path, data))
            return {}
        if match := re.fullmatch(r"/pulls/(\d+)", path):
            return self.pulls[int(match.group(1))]["pull"]
        if match := re.fullmatch(r"/commits/([0-9a-f]{40})/pulls", path):
            return [
                p["pull"]
                for p in self.pulls.values()
                if p["pull"]["head"]["sha"] == match.group(1)
            ]
        raise AssertionError(path)

    def pages(self, path: str) -> list[dict[str, Any]]:
        number, kind = re.fullmatch(r"/(?:pulls|issues)/(\d+)/(\w+)", path).groups()
        return self.pulls[int(number)][kind]


def _pull(number: int, head: str, files: list[dict], comments: list[dict]) -> dict:
    return {
        "pull": {
            "number": number,
            "state": "open",
            "changed_files": len(files),
            "base": {"ref": "main"},
            "head": {"sha": head},
        },
        "files": files,
        "comments": comments,
        "reviews": [],
    }


def test_run_on_a_pull_request_event_reads_live_comments() -> None:
    api = FakeGitHub({2769: _pull(2769, H2769, PROTECTED, real(2769, H2769))})
    event = {"pull_request": {"number": 2769, "head": {"sha": "0" * 40}}}
    sha, outcome, report = rv.run(
        event_name="pull_request", event=event, api=api, git_factory=lambda refs: None
    )
    assert sha == H2769  # the live head, not the event payload's
    assert not outcome.passed
    assert report[0].startswith("#2769 at 53549f35: failure")


def test_run_reads_the_author_vendor_from_the_pull_request_body() -> None:
    own = [comment(header("APPROVE", "Claude", OTHER), at="2026-11-29T10:00:00Z")]
    entry = _pull(7, OTHER, PROTECTED, own)
    event = {"pull_request": {"number": 7, "head": {"sha": OTHER}}}
    _, outcome, _ = rv.run(
        event_name="pull_request",
        event=event,
        api=FakeGitHub({7: entry}),
        git_factory=lambda refs: None,
    )
    assert outcome.passed
    entry["pull"]["body"] = "Fixes things.\n\nAuthor-Vendor: Claude\n"
    _, outcome, _ = rv.run(
        event_name="pull_request",
        event=event,
        api=FakeGitHub({7: entry}),
        git_factory=lambda refs: None,
    )
    assert not outcome.passed


def test_run_on_a_comment_that_is_not_on_a_pull_request_does_nothing() -> None:
    sha, outcome, _ = rv.run(
        event_name="issue_comment",
        event={"issue": {"number": 5}},
        api=FakeGitHub({}),
        git_factory=lambda refs: None,
    )
    assert sha is None and outcome.passed


def test_run_on_a_merge_group_re_evaluates_every_queued_pull_request(
    repo: Repo,
) -> None:
    base, (pr1, pr2), group = _queue(repo)
    approve = [comment(header("APPROVE", "Grok", pr1), at="2026-11-30T00:00:00Z")]
    api = FakeGitHub(
        {
            1: _pull(1, pr1, PROTECTED, approve),
            2: _pull(2, pr2, UNPROTECTED, []),
        }
    )
    event = {
        "merge_group": {
            "base_sha": base,
            "head_sha": group,
            "head_ref": "refs/heads/gh-readonly-queue/main/pr-2-x",
        }
    }
    git = rv.Git(repo.path, main_ref="refs/heads/main")
    sha, outcome, report = rv.run(
        event_name="merge_group", event=event, api=api, git_factory=lambda refs: git
    )
    assert sha == group
    assert outcome.passed, report
    # Grok posts REQUEST CHANGES while #1 sits in the queue (#2756's case).
    api.pulls[1]["comments"].append(
        comment(
            header("REQUEST CHANGES", "Grok", pr1), at="2026-11-30T01:00:00Z", cid=2
        )
    )
    _, outcome, _ = rv.run(
        event_name="merge_group", event=event, api=api, git_factory=lambda refs: git
    )
    assert not outcome.passed
    assert outcome.description.startswith("#1: newest review is Grok REQUEST CHANGES")


def test_publish_posts_one_status_with_a_short_description() -> None:
    api = FakeGitHub({})
    rv.publish(
        api, OTHER, rv._fail("x" * 300), "review-verdict", "https://example.invalid"
    )
    path, payload = api.posted[0]
    assert path == f"/statuses/{OTHER}"
    assert payload["context"] == "review-verdict"
    assert payload["state"] == "failure"
    assert len(payload["description"]) == rv.DESCRIPTION_LIMIT


# --- the workflow --------------------------------------------------------------

WORKFLOW = rv.ROOT / ".github" / "workflows" / "review-verdict.yml"


def test_workflow_triggers_permissions_and_pins() -> None:
    text = WORKFLOW.read_text()
    data = yaml.safe_load(text)
    triggers = data[True]  # YAML reads the bare key `on` as True
    code = "\n".join(line.split("#", 1)[0] for line in text.splitlines())
    assert "pull_request_target" not in code
    assert set(triggers) == {
        "pull_request",
        "issue_comment",
        "pull_request_review",
        "merge_group",
        "workflow_dispatch",
    }
    assert set(triggers["pull_request"]["types"]) == {
        "opened",
        "synchronize",
        "reopened",
    }
    assert {"created", "edited"} <= set(triggers["issue_comment"]["types"])
    assert {"submitted", "edited"} <= set(triggers["pull_request_review"]["types"])
    for trigger in triggers.values():
        assert "paths" not in (trigger or {}) and "paths-ignore" not in (trigger or {})
    assert data["permissions"] == {
        "contents": "read",
        "pull-requests": "read",
        "statuses": "write",
    }
    (job,) = data["jobs"].values()
    steps = job["steps"]
    for step in steps:
        if "uses" in step:
            assert re.fullmatch(r"[\w./-]+@[0-9a-f]{40}", step["uses"]), step["uses"]
    checkout = next(s for s in steps if "uses" in s and "checkout" in s["uses"])
    assert checkout["with"]["ref"] == "main"
    assert checkout["with"]["persist-credentials"] is False
    # The job may be skipped only for comments that can't change a verdict.
    assert "issue_comment" in job["if"]
    # Job-level concurrency: a skipped run never replaces a pending one.
    assert "concurrency" not in data
    assert job["concurrency"]["cancel-in-progress"] is False
