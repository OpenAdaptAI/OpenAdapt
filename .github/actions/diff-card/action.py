"""The ``diff-card`` GitHub Action: its inputs, its outputs and the comment.

``diff_card.py`` beside this file does the comparing. ``openadapt diff`` runs
the same module. Standard library only. Nothing is sent anywhere unless
``--post-pr-comment`` is on, and then only to the GitHub API.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

# ``python -I`` leaves this folder off the path, along with the checkout.
sys.path.insert(0, str(Path(__file__).resolve().parent))

import diff_card as dc  # noqa: E402
from diff_card import DiffCardError  # noqa: E402

MARKER = "<!-- openadapt-diff-card -->"
# GitHub refuses a comment over 65,536 characters.
MAX_COMMENT_CHARS = 60_000

OUTPUT_NAMES = (
    "status",
    "total-items",
    "unchanged-verified",
    "changed-count",
    "regression-count",
    "changed-effect-count",
    "new-pass-count",
    "still-stopped-count",
    "review-reduction-ratio",
    "case-cards-path",
    "summary-markdown-path",
)


# --------------------------------------------------------------------------
# Pull request comment
# --------------------------------------------------------------------------


class CommentError(Exception):
    """The comment wasn't posted. The message is safe to print."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    # urllib would send the token on to wherever a redirect points.
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


_MAX_PAGES = 100
_MAX_RESPONSE_BYTES = 64 * 1024 * 1024


def github_api_base(env: Mapping[str, str]) -> str:
    """``https://api.github.com``, or the runner's own ``GITHUB_API_URL``."""
    raw = env.get("GITHUB_API_URL", "").strip() or "https://api.github.com"
    try:
        parts = urllib.parse.urlsplit(raw)
        parts.port  # noqa: B018 - raises ValueError on a bad port
    except ValueError:
        raise CommentError("GITHUB_API_URL is not a valid address") from None
    if (
        parts.scheme != "https"
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or parts.query
        or parts.fragment
        or re.search(r"[\s\\]", raw)
    ):
        raise CommentError("GITHUB_API_URL must be a plain https address")
    return raw.rstrip("/")


def pull_request_number(env: Mapping[str, str]) -> int | None:
    event_path = env.get("GITHUB_EVENT_PATH", "").strip()
    if event_path:
        try:
            event = json.loads(Path(event_path).read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError):
            event = None
        if isinstance(event, dict):
            pull = event.get("pull_request")
            issue = event.get("issue")
            if not isinstance(pull, dict) and isinstance(issue, dict):
                pull = issue if issue.get("pull_request") else None
            number = pull.get("number") if isinstance(pull, dict) else None
            if isinstance(number, int) and not isinstance(number, bool) and number > 0:
                return number
    match = re.fullmatch(r"refs/pull/([1-9][0-9]*)/\w+", env.get("GITHUB_REF", ""))
    return int(match[1]) if match else None


class GitHub:
    def __init__(
        self,
        base: str,
        token: str,
        opener: urllib.request.OpenerDirector | None = None,
    ) -> None:
        self._base = base
        self._token = token
        self._opener = opener or urllib.request.build_opener(_NoRedirect)

    def call(self, method: str, path: str, body: Any = None) -> Any:
        request = urllib.request.Request(
            self._base + path,
            method=method,
            data=None if body is None else json.dumps(body).encode("utf-8"),
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {self._token}",
                "Content-Type": "application/json",
                "User-Agent": "openadapt-diff-card",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        try:
            with self._opener.open(request, timeout=20) as response:
                raw = response.read(_MAX_RESPONSE_BYTES + 1)
        except urllib.error.HTTPError as exc:
            hint = ""
            if exc.code in (401, 403, 404):
                hint = "; the job needs `pull-requests: write`"
            raise CommentError(f"GitHub answered HTTP {exc.code}{hint}") from None
        except (OSError, ValueError) as exc:
            name = type(exc).__name__
            raise CommentError(f"GitHub could not be reached ({name})") from None
        if len(raw) > _MAX_RESPONSE_BYTES:
            raise CommentError("GitHub's answer was too large")
        try:
            return json.loads(raw)
        except (ValueError, RecursionError):
            raise CommentError("GitHub's answer was not JSON") from None


def _find_comment(api: GitHub, repo: str, number: int) -> int | None:
    """Our earlier comment. The marker alone is not enough: anyone can type it."""
    own_login: str | None = None
    asked = False
    for page in range(1, _MAX_PAGES + 1):
        path = f"/repos/{repo}/issues/{number}/comments?per_page=100&page={page}"
        comments = api.call("GET", path)
        if not isinstance(comments, list):
            raise CommentError("GitHub's comment list was not a list")
        for comment in comments:
            if not isinstance(comment, dict):
                continue
            body, user, found = (comment.get(k) for k in ("body", "user", "id"))
            if not isinstance(body, str) or not body.startswith(MARKER):
                continue
            if not isinstance(user, dict) or not isinstance(found, int):
                continue
            if user.get("type") == "Bot":
                return found
            if not asked:
                asked = True
                try:
                    me = api.call("GET", "/user")
                    own_login = me.get("login") if isinstance(me, dict) else None
                except CommentError:
                    pass  # The workflow token is a bot and can't read /user.
            if own_login and user.get("login") == own_login:
                return found
        if len(comments) < 100:
            return None
    raise CommentError("the pull request has too many comments to search")


def post_comment(
    markdown: str,
    token: str,
    env: Mapping[str, str],
    opener: urllib.request.OpenerDirector | None = None,
) -> str:
    """Update our comment on this pull request, or add it. Returns which."""
    number = pull_request_number(env)
    if number is None:
        raise CommentError("this run is not for a pull request")
    repo = env.get("GITHUB_REPOSITORY", "")
    if not re.fullmatch(r"[A-Za-z0-9-]+/(?!\.{1,2}$)[A-Za-z0-9._-]+", repo):
        raise CommentError("GITHUB_REPOSITORY is not set to owner/name")
    if not token or re.search(r"\s", token):
        raise CommentError("no usable github-token")
    api = GitHub(github_api_base(env), token, opener)
    body = {"body": f"{MARKER}\n{markdown}"}
    existing = _find_comment(api, repo, number)
    if existing is not None:
        api.call("PATCH", f"/repos/{repo}/issues/comments/{existing}", body)
        return "updated"
    api.call("POST", f"/repos/{repo}/issues/{number}/comments", body)
    return "created"


# --------------------------------------------------------------------------
# Command line
# --------------------------------------------------------------------------


def _one_line(value: Any) -> str:
    return " ".join(str(value).split())


def _annotate(level: str, message: str) -> None:
    text = _one_line(message).replace("%", "%25")
    print(f"::{level} title=OpenAdapt diff card::{text}")


def _append(env: Mapping[str, str], variable: str, text: str) -> None:
    path = env.get(variable, "").strip()
    if path:
        with Path(path).open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(text)


def _write_outputs(env: Mapping[str, str], values: Mapping[str, Any]) -> None:
    lines = []
    for name in OUTPUT_NAMES:
        # Only line breaks go: a path may hold two spaces in a row.
        value = re.sub(r"[\r\n]", "", str(values.get(name, "")))
        lines.append(f"{name}={value}\n")
    _append(env, "GITHUB_OUTPUT", "".join(lines))


def _flag(value: str, name: str, choices: Sequence[str] = ("true", "false")) -> str:
    word = value.strip().lower()
    if word not in choices:
        raise DiffCardError(f"{name} must be one of: {', '.join(choices)}")
    return word


def _output_path(value: str, name: str) -> Path:
    if not value.strip() or re.search(r"[\r\n]", value):
        raise DiffCardError(f"{name} must be a file path")
    path = Path(value.strip())
    if path.is_dir():
        raise DiffCardError(f"{name} is a folder, not a file")
    return path


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="diff-card",
        description="Report only the OpenAdapt runs whose outcome or record changed.",
        allow_abbrev=False,
    )
    parser.add_argument("--candidate", required=True, help="Receipt file or folder.")
    parser.add_argument("--baseline", default="", help="Receipt file or folder.")
    parser.add_argument("--fail-on-regression", default="true", help="true or false.")
    parser.add_argument("--accepted-outcomes", default=dc.DEFAULT_ACCEPTED)
    parser.add_argument("--stopped-outcomes", default="")
    parser.add_argument(
        "--allow-empty-baseline", default="false", help="true or false."
    )
    parser.add_argument(
        "--post-pr-comment", default="false", help="true, false or required."
    )
    parser.add_argument("--case-cards-output", default="openadapt-case-cards.json")
    parser.add_argument("--summary-output", default="openadapt-diff-card.md")
    parser.add_argument("--title", default="OpenAdapt Release Diff")
    return parser


def _comment(
    mode: str,
    markdown: str,
    env: Mapping[str, str],
    opener: urllib.request.OpenerDirector | None,
) -> bool:
    """Post if asked to. False only when posting was required and failed."""
    if mode == "false":
        return True
    try:
        done = post_comment(markdown, env.get("INPUT_GITHUB_TOKEN", ""), env, opener)
    except CommentError as exc:
        level = "error" if mode == "required" else "warning"
        _annotate(level, f"Pull request comment not posted: {exc}")
        return mode != "required"
    print(f"Pull request comment {done}.")
    return True


def run(
    argv: Sequence[str] | None = None,
    env: Mapping[str, str] | None = None,
    opener: urllib.request.OpenerDirector | None = None,
) -> int:
    env = os.environ if env is None else env
    args = _parser().parse_args(argv)
    mode = "false"
    summary_path: Path | None = None
    try:
        mode = _flag(
            args.post_pr_comment, "post-pr-comment", ("true", "false", "required")
        )
        gate = _flag(args.fail_on_regression, "fail-on-regression") == "true"
        allow_empty = _flag(args.allow_empty_baseline, "allow-empty-baseline")
        cards_path = _output_path(args.case_cards_output, "case-cards-output")
        summary_file = _output_path(args.summary_output, "summary-output")
        candidate, baseline = args.candidate.strip(), args.baseline.strip()
        dc.check_output_paths(cards_path, summary_file, candidate, baseline)
        summary_path = summary_file
        if not candidate:
            raise DiffCardError("candidate is empty")
        result = dc.compare_paths(
            candidate,
            baseline,
            cards_path=cards_path,
            summary_path=summary_path,
            title=args.title,
            accepted_outcomes=args.accepted_outcomes,
            stopped_outcomes=args.stopped_outcomes,
            allow_empty_baseline=allow_empty == "true",
            env=env,
        )
    except Exception as exc:  # noqa: BLE001 - every failure must report an error status
        # Another exception's text could quote a receipt value, so name its type only.
        known = isinstance(exc, DiffCardError)
        message = str(exc) if known else f"unexpected {type(exc).__name__}"
        markdown = dc.render_error(args.title, message)
        shown = ""
        if summary_path is not None:
            try:
                dc.write_file(summary_path, markdown, "the report")
                shown = str(summary_path)
            except DiffCardError:
                pass
        _write_outputs(env, {"status": "error", "summary-markdown-path": shown})
        _append(env, "GITHUB_STEP_SUMMARY", markdown)
        _annotate("error", message)
        _comment(mode, markdown, env, opener)
        return 1

    report = result.report
    surfaced = len(report.surfaced)
    _write_outputs(
        env,
        {
            "status": report.status,
            "total-items": len(report.items),
            "unchanged-verified": len(report.items) - surfaced,
            "changed-count": surfaced,
            "regression-count": len(report.of(dc.REGRESSION)),
            "changed-effect-count": len(report.of(dc.CHANGED)),
            "new-pass-count": len(report.of(dc.NEW_PASS)),
            "still-stopped-count": len(report.of(dc.STILL_STOPPED)),
            "review-reduction-ratio": report.ratio,
            "case-cards-path": cards_path,
            "summary-markdown-path": summary_path,
        },
    )
    _append(env, "GITHUB_STEP_SUMMARY", result.markdown)
    print(dc.headline(report))
    posted = _comment(
        mode,
        dc.render_markdown(
            report, args.title, len(result.cards["cards"]), MAX_COMMENT_CHARS
        ),
        env,
        opener,
    )
    if gate and report.status != "pass":
        _annotate(
            "error", "Runs regressed or changed what they saved. See the summary."
        )
        return 1
    return 0 if posted else 1


def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8", errors="replace")
    raise SystemExit(run())


if __name__ == "__main__":
    main()
