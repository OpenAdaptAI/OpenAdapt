"""The required ``review-verdict`` check: read the newest independent review.

Claude, Codex, Grok and Gemini review pull requests and post the result as a
comment. This check reads that comment, so a pull request that changes a protected path
cannot merge over an open REQUEST CHANGES, a stale approval or no review.

What passes
-----------
A pull request that changes no path listed in
``.github/agent-safety-manifest.json`` passes with "no protected paths".
Renames count both the old and the new path.

Otherwise the newest recognized review must name the pull request's current
head and say APPROVE. A review is recognized when all of these hold:

* It is an issue comment or a pull request review, as allowed by ``sources``
  in ``.github/review-verdict.json``.
* Its author's login is listed under ``authors`` in that file.
* Its header block (the leading lines before the first line of prose) has a
  ``From:`` line naming one of that author's reviewers, and the comment has a
  ``Reviewed-Head:`` line.

The header the reviewers use today looks like this, sometimes with blank
lines between the three lines::

    ## Independent adversarial review: APPROVE
    From: Grok
    Reviewed-Head: 009f73ddc4665b2851c534aaa785f9a039c8a891

Text inside fenced code blocks is ignored. A header that is inside an HTML
comment, quoted with ``>`` or below a line of prose can't approve: the
comment counts as a malformed review, so it still blocks. A ``From:`` name
the author entry doesn't list is not recognized and never masks a recognized
one.

A recognized review fails closed when it is malformed. That covers no
verdict heading, more than one heading, ``From:`` or ``Reviewed-Head:`` line,
or a head that isn't a full 40-character SHA. It also covers a verdict other
than exactly ``APPROVE``, ``REQUEST CHANGES`` or ``BLOCK``, so a conditional
"APPROVE if Richard OKs" fails.

"Newest" means the latest creation time; editing an old comment doesn't
make it newer. One rule goes beyond the newest review: a REQUEST CHANGES,
BLOCK or malformed review that still covers the current head stands until
it is cleared. #2769 merged over an unresolved REQUEST CHANGES for its exact
head. A later APPROVE that covers the current head clears it when either

* the reviewer who posted the blocker gave it, or
* any recognized reviewer gave it for a newer head SHA than the blocker
  named. One reviewer running out of credits can't hold a pull request
  forever (#2832); another reviewer's APPROVE of the same SHA still can't
  clear it.

A recognized comment with no verdict heading at all (a ``From:`` /
``Reviewed-Head:`` note) can't approve, but it raises no objection either,
so it never stands as a blocker. To drop the rule, delete the loop marked
"blocker stands" in ``evaluate``.

Author vendor
-------------
When the pull request body has an ``Author-Vendor: <name>`` line (outside
fenced code and HTML comments), reviews from that vendor don't count: a
vendor never reviews its own work. A body without the line is not checked.

Review rounds
-------------
``max_review_rounds`` in the config records the review-round cap (two). It is
a reviewer rule, not something this check counts: after the cap, a blocker
must cite external evidence (a failing test, a CI run or a reproduction).
See ``docs/maintainers/review-verdict-rollout.md``.

Merges from main
----------------
A review of head ``R`` still counts for the current head ``H`` when only
merges from main happened since. All of these must hold:

1. Walking first parents from ``H`` reaches ``R``, and every commit on the
   way is a merge with exactly two parents whose second parent is an
   ancestor of ``origin/main``.
2. Each of those merges is clean. ``git merge-tree --write-tree`` of its two
   parents gives no conflict and exactly the merge's tree, so the merge holds
   no conflict resolution and no hand edits.
3. The pull request's own diff is unchanged. ``git diff -U0`` from
   ``merge-base(origin/main, X)`` to ``X`` lists the same files, with the
   same added and removed lines in the same order, for ``X = R`` and
   ``X = H``. Hunk positions and context lines may differ, because main
   moved underneath.

Anything else is stale, including an ``R`` that isn't reachable from ``H``
after a force-push. If git can't decide (a fetch or command failed), an
approval doesn't count and a blocking review does.

Merge queue
-----------
The queue uses the MERGE method, so a merge-group head is a chain of merge
commits on top of the group's base, one per queued pull request, each with
that pull request's head as its second parent. A ``merge_group`` run walks
that chain and re-evaluates every queued pull request at its queued head,
with its live comments and reviews. The status goes on the group head and
passes only if every pull request in the group passes. A pull request whose
head moved after it was queued fails.

Trust
-----
The workflow checks out ``main`` and runs this file and its config from
there, never from the pull request. Pull request commits are fetched as git
objects for the merge check and are never checked out or executed. On
``pull_request`` and ``merge_group``, GitHub still takes the workflow *file*
from the pull request's merge commit, so a pull request that edits the
workflow can change what runs for itself. ``.github/workflows/**`` is a
protected path; code-owner review on it closes that gap (see
``docs/maintainers/review-verdict-rollout.md``). This check catches accidents
like #2769. It isn't a defence against a maintainer acting in bad faith.
Until the reviewers post from identities of their own, any session that
posts as an allowed account can also write an approval it labels
``From: Grok``. Nothing in a comment proves who wrote it.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import subprocess
import sys
import unicodedata
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

try:
    from openadapt_flow.verdict import verdict_site
except ImportError:  # the workflow runs this file with only the standard library

    def verdict_site(site: str, *, classes: str = "") -> Any:
        def _wrap(fn: Any) -> Any:
            fn.__verdict_site__ = site
            return fn

        return _wrap


ROOT = Path(__file__).resolve().parents[2]
CONFIG_PATH = ROOT / ".github" / "review-verdict.json"
FULL_SHA = re.compile(r"[0-9a-f]{40}")
SOURCES = ("issue_comment", "pull_request_review")
APPROVE = "APPROVE"
REQUEST_CHANGES = "REQUEST CHANGES"
BLOCK = "BLOCK"
VERDICTS = (APPROVE, REQUEST_CHANGES, BLOCK)
BLOCKING = (REQUEST_CHANGES, BLOCK)
MAX_MERGE_CHAIN = 50
MAX_QUEUE_ENTRIES = 100
DESCRIPTION_LIMIT = 140
NO_VERDICT_HEADING = "no verdict heading"

SAME = "same"
EQUIVALENT = "equivalent"
STALE = "stale"
UNKNOWN = "unknown"


class ReviewVerdictError(Exception):
    """The check can't reach a verdict, so it fails closed."""


def short(sha: str | None) -> str:
    return (sha or "none")[:8]


# --- configuration --------------------------------------------------------


@dataclass(frozen=True)
class Author:
    login: str
    reviewers: tuple[str, ...]
    native_reviews: bool


@dataclass(frozen=True)
class Config:
    status_context: str
    manifest_path: str
    sources: frozenset[str]
    authors: dict[str, Author]
    max_review_rounds: int = 2

    def author(self, login: Any) -> Author | None:
        if not isinstance(login, str):
            return None
        return self.authors.get(login.casefold())


def load_config(data: Any) -> Config:
    """Validate ``.github/review-verdict.json``. Unknown keys are refused."""
    keys = {
        "schema_version",
        "status_context",
        "protected_paths_manifest",
        "sources",
        "authors",
    }
    optional = {"max_review_rounds", "note"}
    if not isinstance(data, dict) or not keys <= set(data) <= keys | optional:
        raise ReviewVerdictError(
            f"config must have {sorted(keys)} and optionally {sorted(optional)}"
        )
    if data["schema_version"] != 1:
        raise ReviewVerdictError("unsupported config schema_version")
    context = data["status_context"]
    manifest = data["protected_paths_manifest"]
    if not isinstance(context, str) or not context:
        raise ReviewVerdictError("status_context must be a non-empty string")
    if not isinstance(manifest, str) or not manifest or ".." in Path(manifest).parts:
        raise ReviewVerdictError("protected_paths_manifest must be a repo path")
    sources = data["sources"]
    if (
        not isinstance(sources, list)
        or not sources
        or not set(sources) <= set(SOURCES)
        or len(set(sources)) != len(sources)
    ):
        raise ReviewVerdictError(f"sources must be a non-empty subset of {SOURCES}")
    rounds = data.get("max_review_rounds", 2)
    if isinstance(rounds, bool) or not isinstance(rounds, int) or rounds < 1:
        raise ReviewVerdictError("max_review_rounds must be a positive integer")
    if not isinstance(data.get("note", ""), str):
        raise ReviewVerdictError("note must be a string")
    authors: dict[str, Author] = {}
    entries = data["authors"]
    if not isinstance(entries, list) or not entries:
        raise ReviewVerdictError("authors must be a non-empty list")
    for entry in entries:
        if not isinstance(entry, dict) or not {"login", "reviewers"} <= set(entry):
            raise ReviewVerdictError("each author needs login and reviewers")
        if not set(entry) <= {"login", "reviewers", "native_reviews", "note"}:
            raise ReviewVerdictError("author entry has unknown keys")
        login = entry["login"]
        reviewers = entry["reviewers"]
        native = entry.get("native_reviews", False)
        if not isinstance(login, str) or not re.fullmatch(
            r"[A-Za-z0-9-]+(\[bot\])?", login
        ):
            raise ReviewVerdictError(f"invalid author login {login!r}")
        if (
            not isinstance(reviewers, list)
            or not reviewers
            or not all(
                isinstance(r, str) and re.fullmatch(r"[A-Za-z]+", r) for r in reviewers
            )
        ):
            raise ReviewVerdictError(f"author {login} needs reviewer names")
        if not isinstance(native, bool):
            raise ReviewVerdictError(f"author {login}: native_reviews must be a bool")
        if native and len(reviewers) != 1:
            raise ReviewVerdictError(
                f"author {login}: a native-review identity speaks for one reviewer"
            )
        if login.casefold() in authors:
            raise ReviewVerdictError(f"author {login} is listed twice")
        authors[login.casefold()] = Author(login, tuple(reviewers), native)
    return Config(context, manifest, frozenset(sources), authors, rounds)


def protected_patterns(manifest: Any) -> list[str]:
    """Every path pattern in the agent-safety manifest (the one source)."""
    areas = manifest.get("areas") if isinstance(manifest, dict) else None
    if not isinstance(areas, list) or not areas:
        raise ReviewVerdictError("protected-path manifest has no areas")
    patterns: list[str] = []
    for area in areas:
        paths = area.get("paths") if isinstance(area, dict) else None
        if not isinstance(paths, list) or not all(
            isinstance(p, str) and p for p in paths
        ):
            raise ReviewVerdictError("protected-path manifest area is malformed")
        patterns.extend(paths)
    return patterns


def changed_paths(files: list[dict[str, Any]]) -> list[str]:
    paths: list[str] = []
    for item in files:
        for key in ("filename", "previous_filename"):
            value = item.get(key)
            if isinstance(value, str) and value:
                paths.append(value)
    return paths


def protected_matches(paths: list[str], patterns: list[str]) -> list[str]:
    """Paths matching any pattern. ``*`` also matches ``/``, so ``**`` works."""
    return sorted(
        {p for p in paths if any(fnmatch.fnmatchcase(p, pat) for pat in patterns)}
    )


# --- parsing review text --------------------------------------------------

_INVISIBLE = dict.fromkeys(map(ord, "​‌‍⁠﻿"))
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
_HEADING = re.compile(
    r"^ {0,3}#{1,6}[ \t]*independent[ \t]+adversarial[ \t]+review[ \t]*:"
    r"[ \t]*(.*?)[ \t]*$",
    re.IGNORECASE,
)
_FROM = re.compile(r"^ {0,3}From[ \t]*:[ \t]*(.*?)[ \t]*$", re.IGNORECASE)
_HEAD = re.compile(r"^ {0,3}Reviewed-Head[ \t]*:[ \t]*(.*?)[ \t]*$", re.IGNORECASE)
_AUTHOR_VENDOR = re.compile(
    r"^ {0,3}Author-Vendor[ \t]*:[ \t]*(.*?)[ \t]*$", re.IGNORECASE
)


def visible_lines(body: str, *, keep_html_comments: bool = False) -> list[str]:
    """Lines a reader sees: no HTML comments, no fenced code.

    With ``keep_html_comments`` the text inside HTML comments is kept (only
    the markers go). That view finds reviews that something hides, so hiding
    a review can withdraw an approval but never a blocker.
    """
    text = unicodedata.normalize("NFKC", body).translate(_INVISIBLE)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    kept: list[str] = []
    cursor = 0
    while True:
        start = text.find("<!--", cursor)
        if start < 0:
            kept.append(text[cursor:])
            break
        kept.append(text[cursor:start])
        end = text.find("-->", start + 4)
        if keep_html_comments:
            kept.append("\n")
            if end < 0:
                kept.append(text[start + 4 :])
                break
            kept.append(text[start + 4 : end])
            kept.append("\n")
        elif end < 0:
            break  # an unterminated comment hides the rest
        cursor = end + 3
    lines: list[str] = []
    fence: str | None = None
    for line in "".join(kept).split("\n"):
        match = _FENCE.match(line)
        if fence is not None:
            if (
                match
                and match.group(1)[0] == fence[0]
                and len(match.group(1)) >= len(fence)
            ):
                fence = None
            continue
        if match:
            fence = match.group(1)
            continue
        lines.append(line.rstrip())
    return lines


@dataclass(frozen=True)
class ReviewText:
    from_names: tuple[str, ...]  # first word of each From: line in the header
    heads: tuple[str, ...]  # every Reviewed-Head: value in the visible text
    headings: tuple[str, ...]  # every verdict heading in the visible text
    heading_in_header: bool


def parse_review_text(body: Any) -> ReviewText:
    lines = visible_lines(body if isinstance(body, str) else "")
    header: list[str] = []
    heading_in_header = False
    for line in lines:
        if not line.strip():
            continue
        if _HEADING.match(line):
            heading_in_header = True
        elif not (_FROM.match(line) or _HEAD.match(line)):
            break
        header.append(line)
    from_names = []
    for line in header:
        match = _FROM.match(line)
        if match:
            words = match.group(1).split()
            from_names.append(words[0] if words else "")
    heads = tuple(m.group(1) for m in map(_HEAD.match, lines) if m)
    headings = tuple(
        re.sub(r"[ \t]+#*$", "", m.group(1)) for m in map(_HEADING.match, lines) if m
    )
    return ReviewText(
        tuple(from_names),
        heads,
        headings,
        heading_in_header,
    )


# --- collecting reviews ---------------------------------------------------


@dataclass(frozen=True)
class Review:
    source: str
    id: int
    author: str
    reviewer: str
    head: str | None
    verdict: str | None
    created_at: str
    url: str
    problems: tuple[str, ...] = field(default=())

    @property
    def label(self) -> str:
        kind = self.verdict or ("malformed review" if self.problems else "review")
        return f"{self.reviewer} {kind} at {short(self.head)}"


def _text_review(
    item: dict[str, Any], author: Author, source: str, created_at: str
) -> Review | None:
    parsed = parse_review_text(item.get("body"))
    allowed = {name.casefold(): name for name in author.reviewers}
    named = [
        allowed[n.casefold()] for n in parsed.from_names if n.casefold() in allowed
    ]
    if not named or not parsed.heads:
        return _misplaced_review(item, author, source, created_at)
    problems: list[str] = []
    if len(parsed.from_names) != 1:
        problems.append("more than one From: line")
    head: str | None = None
    if len(parsed.heads) != 1:
        problems.append(f"{len(parsed.heads)} Reviewed-Head: lines")
    elif FULL_SHA.fullmatch(parsed.heads[0]):
        head = parsed.heads[0]
    else:
        problems.append("Reviewed-Head: is not a full 40-character SHA")
    verdict: str | None = None
    if not parsed.headings:
        problems.append(NO_VERDICT_HEADING)
    elif len(parsed.headings) != 1 or not parsed.heading_in_header:
        problems.append("verdict heading is ambiguous")
    else:
        value = " ".join(parsed.headings[0].split()).upper()
        if value in VERDICTS:
            verdict = value
        else:
            problems.append(f"unrecognized verdict {parsed.headings[0][:40]!r}")
    return Review(
        source=source,
        id=int(item.get("id") or 0),
        author=author.login,
        reviewer=named[0],
        head=head,
        verdict=verdict if not problems else None,
        created_at=created_at,
        url=str(item.get("html_url") or ""),
        problems=tuple(problems),
    )


_QUOTE = re.compile(r"^[ \t>*_]+")


def _misplaced_review(
    item: dict[str, Any], author: Author, source: str, created_at: str
) -> Review | None:
    """A recognized review whose header is hidden, quoted or not on top.

    It can't approve, but it counts as the newest review and as a possible
    blocker, so a REQUEST CHANGES with a line of preamble still blocks.
    """
    lines = [
        _QUOTE.sub("", line)
        for line in visible_lines(
            item.get("body") if isinstance(item.get("body"), str) else "",
            keep_html_comments=True,
        )
    ]
    allowed = {name.casefold(): name for name in author.reviewers}
    named = []
    for match in map(_FROM.match, lines):
        words = match.group(1).split() if match else []
        if words and words[0].strip("*_").casefold() in allowed:
            named.append(allowed[words[0].strip("*_").casefold()])
    heads = [m.group(1).strip("`*_") for m in map(_HEAD.match, lines) if m]
    if not named or not heads:
        return None  # not a recognized review from this author
    head = heads[0] if len(set(heads)) == 1 and FULL_SHA.fullmatch(heads[0]) else None
    return Review(
        source=source,
        id=int(item.get("id") or 0),
        author=author.login,
        reviewer=named[0],
        head=head,
        verdict=None,
        created_at=created_at,
        url=str(item.get("html_url") or ""),
        problems=("the review header is hidden, quoted or not at the top",),
    )


_NATIVE_STATES = {"APPROVED": APPROVE, "CHANGES_REQUESTED": REQUEST_CHANGES}


def _native_review(
    item: dict[str, Any], author: Author, created_at: str
) -> Review | None:
    """A GitHub review from a reviewer App identity: state + commit_id."""
    verdict = _NATIVE_STATES.get(str(item.get("state")))
    if verdict is None:
        return None  # COMMENTED and PENDING carry no verdict
    head = item.get("commit_id")
    problems: list[str] = []
    if not isinstance(head, str) or not FULL_SHA.fullmatch(head):
        problems.append("review has no commit_id")
        head = None
    text = _text_review(item, author, "pull_request_review", created_at)
    if text is not None and (
        text.problems or text.head != head or text.verdict != verdict
    ):
        problems.append("review body header disagrees with the review state")
    return Review(
        source="pull_request_review",
        id=int(item.get("id") or 0),
        author=author.login,
        reviewer=author.reviewers[0],
        head=head,
        verdict=verdict if not problems else None,
        created_at=created_at,
        url=str(item.get("html_url") or ""),
        problems=tuple(problems),
    )


def author_vendor(body: Any) -> str | None:
    """The vendor an ``Author-Vendor:`` line in the pull request body names.

    None when there is no such line, or when the lines disagree; then no
    review is dropped for being the author's own.
    """
    names = {
        words[0].strip("*_`").casefold()
        for match in map(_AUTHOR_VENDOR.match, visible_lines(body or ""))
        if match and (words := match.group(1).split())
    }
    return names.pop() if len(names) == 1 else None


def collect_reviews(
    comments: list[dict[str, Any]],
    reviews: list[dict[str, Any]],
    config: Config,
    vendor: str | None = None,
) -> list[Review]:
    """Recognized reviews, oldest first, without the author vendor's own."""
    found: list[Review] = []
    if "issue_comment" in config.sources:
        for item in comments:
            author = config.author((item.get("user") or {}).get("login"))
            created = item.get("created_at")
            if author is None or not isinstance(created, str):
                continue
            review = _text_review(item, author, "issue_comment", created)
            if review is not None:
                found.append(review)
    if "pull_request_review" in config.sources:
        for item in reviews:
            author = config.author((item.get("user") or {}).get("login"))
            created = item.get("submitted_at")
            if author is None or not isinstance(created, str):
                continue
            if item.get("state") in {"DISMISSED", "PENDING"}:
                continue
            if author.native_reviews:
                review = _native_review(item, author, created)
            else:
                review = _text_review(item, author, "pull_request_review", created)
            if review is not None:
                found.append(review)
    if vendor is not None:
        found = [r for r in found if r.reviewer.casefold() != vendor.casefold()]
    return sorted(found, key=lambda r: (r.created_at, r.source, r.id))


# --- the verdict ----------------------------------------------------------


@dataclass(frozen=True)
class Outcome:
    passed: bool
    description: str
    details: tuple[str, ...] = ()

    @property
    def state(self) -> str:
        """The commit status state GitHub takes."""
        return "success" if self.passed else "failure"


def _fail(description: str, *details: str) -> Outcome:
    return Outcome(False, description, details)


Currency = Callable[[str], tuple[str, str]]


@verdict_site("review_verdict.evaluate", classes="C1 C2 C3")
def evaluate(
    *,
    head: str,
    files: list[dict[str, Any]],
    files_complete: bool,
    comments: list[dict[str, Any]],
    reviews: list[dict[str, Any]],
    config: Config,
    patterns: list[str],
    currency: Currency,
    vendor: str | None = None,
) -> Outcome:
    """Decide the check for one pull request at ``head``.

    ``currency(reviewed_head)`` returns ``(SAME | EQUIVALENT | STALE |
    UNKNOWN, reason)`` for that reviewed head against ``head``. ``vendor``
    is the pull request's ``Author-Vendor:``; its own reviews don't count.
    """
    protected = protected_matches(changed_paths(files), patterns)
    if files_complete and not protected:
        return Outcome(True, "no protected paths")
    touched = (
        [f"protected: {p}" for p in protected[:20]]
        if files_complete
        else ["the file list is truncated, so every pull request counts as protected"]
    )
    found = collect_reviews(comments, reviews, config, vendor)
    if not found:
        independent = f" independent of {vendor}" if vendor else ""
        return _fail(
            f"protected paths changed and there is no recognized review{independent}",
            *touched,
        )
    newest = found[-1]
    seen = [f"newest review: {newest.label} ({newest.url})", *touched]
    if newest.problems:
        return _fail(
            f"newest {newest.reviewer} review is malformed: {newest.problems[0]}",
            *newest.problems,
            *seen,
        )
    if newest.verdict != APPROVE:
        return _fail(f"newest review is {newest.label}", *seen)
    assert newest.head is not None
    state, reason = currency(newest.head)
    if state not in (SAME, EQUIVALENT):
        return _fail(
            f"newest {newest.reviewer} APPROVE is for {short(newest.head)}, "
            f"not head {short(head)}",
            reason,
            *seen,
        )
    for review in found:  # blocker stands
        # A malformed review (conditional approval, hidden header) blocks
        # like REQUEST CHANGES: its reviewer hasn't approved. A note with no
        # verdict heading at all objects to nothing.
        if review.verdict not in BLOCKING and not review.problems:
            continue
        if review.problems == (NO_VERDICT_HEADING,):
            continue
        if review.head is not None and currency(review.head)[0] == STALE:
            continue
        cleared = any(
            later.verdict == APPROVE
            and (later.created_at, later.source, later.id)
            > (review.created_at, review.source, review.id)
            and later.head is not None
            and currency(later.head)[0] in (SAME, EQUIVALENT)
            and (
                later.reviewer == review.reviewer
                or (review.head is not None and later.head != review.head)
            )
            for later in found
        )
        if not cleared:
            return _fail(
                f"{review.label} still stands; neither {review.reviewer} nor "
                "another reviewer at a newer head has approved",
                review.url,
                *seen,
            )
    if state == SAME:
        return Outcome(True, f"APPROVE from {newest.reviewer} at {short(head)}")
    return Outcome(
        True,
        f"APPROVE from {newest.reviewer} at {short(newest.head)}; "
        f"only clean merges from main since",
        (reason,),
    )


# --- git: merges from main and merge-queue chains -------------------------


class Git:
    """Read-only git queries against a checkout. Never checks out PR code."""

    def __init__(self, repo: Path, main_ref: str = "refs/remotes/origin/main"):
        self.repo = repo
        self.main_ref = main_ref

    def run(self, *args: str) -> subprocess.CompletedProcess[str]:
        env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"}
        return subprocess.run(
            ["git", "-c", "core.quotepath=false", *args],
            cwd=self.repo,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    def out(self, *args: str) -> str:
        result = self.run(*args)
        if result.returncode != 0:
            raise ReviewVerdictError(
                f"git {' '.join(args[:2])} failed: {result.stderr.strip()[:200]}"
            )
        return result.stdout

    def has_commit(self, sha: str) -> bool:
        return self.run("cat-file", "-e", f"{sha}^{{commit}}").returncode == 0

    def parents(self, sha: str) -> list[str]:
        return self.out("rev-list", "--parents", "-n", "1", sha).split()[1:]

    def is_ancestor(self, ancestor: str, descendant: str) -> bool:
        result = self.run("merge-base", "--is-ancestor", ancestor, descendant)
        if result.returncode not in (0, 1):
            raise ReviewVerdictError(f"git merge-base failed: {result.stderr.strip()}")
        return result.returncode == 0

    def tree(self, sha: str) -> str:
        return self.out("rev-parse", f"{sha}^{{tree}}").strip()

    def clean_merge_tree(self, first: str, second: str) -> str | None:
        """The tree of a conflict-free merge, or None when it conflicts."""
        result = self.run("merge-tree", "--write-tree", "--no-messages", first, second)
        if result.returncode == 1:
            return None
        if result.returncode != 0:
            raise ReviewVerdictError(f"git merge-tree failed: {result.stderr.strip()}")
        return result.stdout.split()[0]

    def own_diff(self, sha: str) -> dict[str, tuple[str, ...]]:
        """The PR's own change at ``sha``: changed lines per file, no context."""
        base = self.out("merge-base", self.main_ref, sha).strip()
        text = self.out(
            "diff",
            "-U0",
            "--no-renames",
            "--no-color",
            "--no-ext-diff",
            "--no-textconv",
            "--full-index",
            "--src-prefix=a/",
            "--dst-prefix=b/",
            base,
            sha,
        )
        return parse_own_diff(text)


def parse_own_diff(text: str) -> dict[str, tuple[str, ...]]:
    files: dict[str, list[str]] = {}
    current: list[str] | None = None
    post_image = ""
    for line in text.split("\n"):
        if line.startswith("diff --git "):
            rest = line[len("diff --git ") :]
            if rest.startswith("a/") and len(rest) % 2 == 1:
                half = (len(rest) - 1) // 2
                path = rest[2:half]  # "a/<p> b/<p>" with the same <p> twice
            else:
                path = rest
            current = files.setdefault(path, [])
            post_image = ""
            continue
        if current is None or line.startswith(("+++ ", "--- ", "@@")):
            continue
        if line.startswith("index "):
            post_image = line.split("..")[-1].split()[0] if ".." in line else ""
        elif line.startswith("Binary files "):
            current.append(f"binary {post_image}")
        elif line.startswith(
            (
                "+",
                "-",
                "\\",
                "new file mode",
                "deleted file mode",
                "old mode",
                "new mode",
            )
        ):
            current.append(line)
    return {path: tuple(lines) for path, lines in files.items()}


def merge_currency(git: Git, reviewed: str, head: str) -> tuple[str, str]:
    """Whether a review of ``reviewed`` still covers ``head`` (docstring rule)."""
    if reviewed == head:
        return SAME, "the review names the current head"
    try:
        if not git.has_commit(reviewed):
            return STALE, f"{short(reviewed)} is not in the pull request's history"
        cursor = head
        for _ in range(MAX_MERGE_CHAIN):
            if cursor == reviewed:
                break
            parents = git.parents(cursor)
            if len(parents) != 2:
                return STALE, f"{short(cursor)} is not a merge from main"
            first, second = parents
            if not git.is_ancestor(second, git.main_ref):
                return (
                    STALE,
                    f"merge {short(cursor)} brings in a commit that is not on main",
                )
            merged = git.clean_merge_tree(first, second)
            if merged is None:
                return STALE, f"merge {short(cursor)} resolved conflicts"
            if merged != git.tree(cursor):
                return STALE, f"merge {short(cursor)} differs from a clean merge"
            cursor = first
        else:
            return STALE, f"{short(reviewed)} is not reachable through merges from main"
        if cursor != reviewed:
            return STALE, f"{short(reviewed)} is not reachable through merges from main"
        if git.own_diff(reviewed) != git.own_diff(head):
            return STALE, "the pull request's own diff changed"
    except ReviewVerdictError as error:
        return UNKNOWN, str(error)
    return EQUIVALENT, (
        f"{short(head)} is {short(reviewed)} plus clean merges from main; "
        "the pull request's own diff is unchanged"
    )


def queued_heads(git: Git, base_sha: str, head_sha: str) -> list[str]:
    """Pull request heads in a MERGE-method merge group, in queue order."""
    heads: list[str] = []
    cursor = head_sha
    while cursor != base_sha:
        if len(heads) >= MAX_QUEUE_ENTRIES:
            raise ReviewVerdictError("merge group chain does not reach its base")
        parents = git.parents(cursor)
        if len(parents) != 2:
            raise ReviewVerdictError(
                f"merge group commit {short(cursor)} is not a merge commit"
            )
        heads.append(parents[1])
        cursor = parents[0]
    if not heads:
        raise ReviewVerdictError("merge group contains no pull requests")
    return list(reversed(heads))


# --- GitHub ---------------------------------------------------------------


class GitHub:
    def __init__(
        self, token: str, repository: str, api_url: str = "https://api.github.com"
    ):
        self.token = token
        self.base = f"{api_url}/repos/{repository}"

    def request(self, path: str, *, method: str = "GET", data: Any = None) -> Any:
        body = None if data is None else json.dumps(data).encode()
        request = urllib.request.Request(
            self.base + path,
            data=body,
            method=method,
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {self.token}",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "review-verdict",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                payload = response.read()
        except urllib.error.HTTPError as error:
            raise ReviewVerdictError(
                f"GitHub {method} {path} returned {error.code}"
            ) from error
        return json.loads(payload) if payload else None

    def pages(self, path: str, limit: int = 30) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        separator = "&" if "?" in path else "?"
        for page in range(1, limit + 1):
            batch = self.request(f"{path}{separator}per_page=100&page={page}")
            if not isinstance(batch, list):
                raise ReviewVerdictError(f"GitHub {path} did not return a list")
            items.extend(batch)
            if len(batch) < 100:
                return items
        raise ReviewVerdictError(f"GitHub {path} has more than {limit} pages")


@dataclass
class Evidence:
    number: int
    pull: dict[str, Any]
    files: list[dict[str, Any]]
    files_complete: bool
    comments: list[dict[str, Any]]
    reviews: list[dict[str, Any]]

    @property
    def head(self) -> str:
        sha = (self.pull.get("head") or {}).get("sha")
        if not isinstance(sha, str) or not FULL_SHA.fullmatch(sha):
            raise ReviewVerdictError(f"#{self.number} has no head SHA")
        return sha


def fetch_evidence(api: Any, number: int, config: Config) -> Evidence:
    pull = api.request(f"/pulls/{number}")
    if not isinstance(pull, dict):
        raise ReviewVerdictError(f"#{number} is not a pull request")
    files = api.pages(f"/pulls/{number}/files")
    changed = pull.get("changed_files")
    complete = isinstance(changed, int) and changed == len(files) and len(files) < 3000
    comments = api.pages(f"/issues/{number}/comments")
    reviews = (
        api.pages(f"/pulls/{number}/reviews")
        if "pull_request_review" in config.sources
        else []
    )
    return Evidence(number, pull, files, complete, comments, reviews)


def pull_for_head(api: Any, sha: str) -> int:
    pulls = api.request(f"/commits/{sha}/pulls")
    matches = [
        p["number"]
        for p in pulls or []
        if isinstance(p, dict)
        and p.get("state") == "open"
        and (p.get("base") or {}).get("ref") == "main"
        and (p.get("head") or {}).get("sha") == sha
    ]
    if len(matches) != 1:
        raise ReviewVerdictError(
            f"queued head {short(sha)} maps to {len(matches)} open pull requests"
        )
    return int(matches[0])


# --- entry point ----------------------------------------------------------


def pull_number(
    event_name: str, event: dict[str, Any], dispatch: str | None
) -> int | None:
    if event_name in ("pull_request", "pull_request_review"):
        return int(event["pull_request"]["number"])
    if event_name == "issue_comment":
        issue = event.get("issue") or {}
        return int(issue["number"]) if issue.get("pull_request") else None
    if event_name == "workflow_dispatch":
        if not dispatch or not dispatch.isdigit():
            raise ReviewVerdictError("workflow_dispatch needs a pull_request number")
        return int(dispatch)
    raise ReviewVerdictError(f"unsupported event {event_name}")


def _git_currency(
    git_factory: Callable[[list[str]], Git | None], refs: list[str], head: str
) -> Currency:
    cache: dict[str, tuple[str, str]] = {}
    holder: dict[str, Git | None] = {}

    def currency(reviewed: str) -> tuple[str, str]:
        if reviewed == head:
            return SAME, "the review names the current head"
        if reviewed not in cache:
            if "git" not in holder:
                holder["git"] = git_factory(refs)
            git = holder["git"]
            cache[reviewed] = (
                merge_currency(git, reviewed, head)
                if git is not None
                else (UNKNOWN, "could not fetch the pull request's commits")
            )
        return cache[reviewed]

    return currency


def judge(
    evidence: Evidence,
    head: str,
    config: Config,
    patterns: list[str],
    currency: Currency,
) -> Outcome:
    return evaluate(
        head=head,
        files=evidence.files,
        files_complete=evidence.files_complete,
        comments=evidence.comments,
        reviews=evidence.reviews,
        config=config,
        patterns=patterns,
        currency=currency,
        vendor=author_vendor(evidence.pull.get("body")),
    )


def run(
    *,
    event_name: str,
    event: dict[str, Any],
    api: Any,
    git_factory: Callable[[list[str]], Git | None],
    dispatch: str | None = None,
    root: Path = ROOT,
) -> tuple[str | None, Outcome, list[str]]:
    """Evaluate one event. Returns (status SHA, outcome, report lines)."""
    config = load_config(
        json.loads((root / ".github" / "review-verdict.json").read_text())
    )
    manifest = json.loads((root / config.manifest_path).read_text())
    patterns = protected_patterns(manifest)
    report: list[str] = []

    if event_name == "merge_group":
        group = event["merge_group"]
        base, group_head = group["base_sha"], group["head_sha"]
        git = git_factory([group["head_ref"]])
        if git is None:
            raise ReviewVerdictError("could not fetch the merge group commits")
        failures: list[str] = []
        heads = queued_heads(git, base, group_head)
        for queued in heads:
            number = pull_for_head(api, queued)
            evidence = fetch_evidence(api, number, config)
            if evidence.head != queued:
                outcome = _fail(
                    f"head moved to {short(evidence.head)} after it was queued"
                )
            else:
                currency = _git_currency(lambda _refs: git, [], queued)
                outcome = judge(evidence, queued, config, patterns, currency)
            report.append(
                f"#{number} at {short(queued)}: {outcome.state}: {outcome.description}"
            )
            report.extend(f"  {line}" for line in outcome.details)
            if not outcome.passed:
                failures.append(f"#{number}: {outcome.description}")
        if failures:
            return group_head, _fail("; ".join(failures)), report
        passed = f"all {len(heads)} queued pull request(s) pass"
        return group_head, Outcome(True, passed), report

    number = pull_number(event_name, event, dispatch)
    if number is None:
        return None, Outcome(True, "not a pull request"), ["not a pull request"]
    evidence = fetch_evidence(api, number, config)
    if evidence.pull.get("state") != "open":
        return (
            None,
            Outcome(True, "pull request is closed"),
            [f"#{number} is closed"],
        )
    head = evidence.head
    currency = _git_currency(
        git_factory,
        [f"+refs/pull/{number}/head:refs/review-verdict/pull/{number}"],
        head,
    )
    outcome = judge(evidence, head, config, patterns, currency)
    report.append(f"#{number} at {short(head)}: {outcome.state}: {outcome.description}")
    report.extend(f"  {line}" for line in outcome.details)
    return head, outcome, report


def publish(
    api: Any, sha: str, outcome: Outcome, context: str, target_url: str | None
) -> None:
    description = outcome.description
    if len(description) > DESCRIPTION_LIMIT:
        description = description[: DESCRIPTION_LIMIT - 1] + "…"
    payload: dict[str, Any] = {
        "state": outcome.state,
        "context": context,
        "description": description,
    }
    if target_url:
        payload["target_url"] = target_url
    api.request(f"/statuses/{sha}", method="POST", data=payload)


def checkout_git(repo: Path) -> Callable[[list[str]], Git | None]:
    """Fetch the given refs into the trusted checkout, as objects only."""

    def factory(refs: list[str]) -> Git | None:
        git = Git(repo)
        fetch = [
            "fetch",
            "--no-tags",
            "--quiet",
            "origin",
            "+refs/heads/main:refs/remotes/origin/main",
            *refs,
        ]
        result = git.run(*fetch)
        if result.returncode != 0:
            print(f"::warning::git fetch failed: {result.stderr.strip()[:300]}")
            return None
        return git

    return factory


def main() -> int:
    event_name = os.environ["GITHUB_EVENT_NAME"]
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
    repository = os.environ["GITHUB_REPOSITORY"]
    api = GitHub(
        os.environ["GITHUB_TOKEN"],
        repository,
        os.environ.get("GITHUB_API_URL", "https://api.github.com"),
    )
    target_url = None
    if os.environ.get("GITHUB_RUN_ID"):
        server = os.environ.get("GITHUB_SERVER_URL", "https://github.com")
        target_url = f"{server}/{repository}/actions/runs/{os.environ['GITHUB_RUN_ID']}"
    config = load_config(json.loads(CONFIG_PATH.read_text()))
    status_sha: str | None = None
    try:
        status_sha, outcome, report = run(
            event_name=event_name,
            event=event,
            api=api,
            git_factory=checkout_git(ROOT),
            dispatch=os.environ.get("DISPATCH_PULL_REQUEST"),
        )
    except (ReviewVerdictError, KeyError, ValueError, TypeError) as error:
        status_sha = _fallback_sha(event_name, event)
        outcome = _fail(f"review-verdict could not decide: {error}")
        report = [outcome.description]
    for line in report:
        print(line)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write("### review-verdict\n\n```\n" + "\n".join(report) + "\n```\n")
    if status_sha is None:
        return 0 if outcome.passed else 1
    try:
        publish(api, status_sha, outcome, config.status_context, target_url)
    except ReviewVerdictError as error:
        print(f"::error::could not publish the {config.status_context} status: {error}")
        return 1
    print(f"published {config.status_context}={outcome.state} on {status_sha}")
    if event_name in ("pull_request", "merge_group") and not outcome.passed:
        return 1
    return 0


def _fallback_sha(event_name: str, event: dict[str, Any]) -> str | None:
    """Where to put an error status when evaluation itself failed."""
    if event_name == "merge_group":
        return (event.get("merge_group") or {}).get("head_sha")
    pull = event.get("pull_request")
    if isinstance(pull, dict):
        return (pull.get("head") or {}).get("sha")
    return None


if __name__ == "__main__":
    sys.exit(main())
