# Rolling out the review-verdict check

`review-verdict` is a commit status. `.github/workflows/review-verdict.yml`
publishes it from `scripts/ci/review_verdict.py`. It reports on every pull
request as soon as the workflow is on `main`, but it blocks nothing until an
admin makes it required. The agent that built it changed no repository
settings. A repository admin takes the steps below.

## Before you start

- The workflow must be on `main`. GitHub runs comment-triggered workflows only
  from the default branch, so the check can't react to review comments
  before then.
- Run it once on a pull request with a protected path and once on one without,
  and confirm that the `review-verdict` status shows "GitHub Actions" as its
  source. Also confirm that a Dependabot pull request's own run can publish
  the status. The workflow asks for `statuses: write`, which GitHub grants to
  Dependabot runs; if it doesn't, every Dependabot pull request waits for a
  manual run once the check is required:

  ```bash
  gh workflow run review-verdict.yml --repo OpenAdaptAI/OpenAdapt -f pull_request=<number>
  ```

## 1. Add `review-verdict` to the required checks on `main`

This replaces the whole list, so it repeats the three current checks:

```bash
gh api -X PATCH repos/OpenAdaptAI/OpenAdapt/branches/main/protection/required_status_checks --input - <<'EOF'
{"strict": false, "checks": [{"context": "ci", "app_id": 15368}, {"context": "gitleaks", "app_id": 15368}, {"context": "dependency-review", "app_id": 15368}, {"context": "review-verdict", "app_id": 15368}]}
EOF
```

App 15368 is GitHub Actions. Pinning the app means a status that someone posts
with a personal token doesn't count. If GitHub refuses the pin for a commit
status, use `"app_id": -1` (any source) and say so in the PR that records the
change.

After the change:

- Every open pull request needs a `review-verdict` status on its head before
  it can merge. A push, a review comment or a manual run sets it. To set it on
  all open pull requests at once:

  ```bash
  for n in $(gh pr list --repo OpenAdaptAI/OpenAdapt --state open --limit 200 --json number -q '.[].number'); do gh workflow run review-verdict.yml --repo OpenAdaptAI/OpenAdapt -f pull_request="$n"; done
  ```

- Check that the merge queue waits for `review-verdict` on its first group.
  The status goes on the merge-group commit.
- Pull requests from forks get a read-only token, so their own push can't
  publish the status. A review comment or a manual run publishes it instead.
- Dependabot pull requests that bump actions in a protected workflow (the
  `ci-workflows` list in the manifest) or in `.github/actions/**` need a
  review too.

## Who counts as a reviewer, and how many rounds

`.github/review-verdict.json` lists four reviewers for the founder's account:
Claude, Codex, Grok and Gemini. Any of them can approve; none of them is the
only key to a pull request.

- **Author vendor.** Put `Author-Vendor: <name>` in the pull request body
  and that vendor's reviews don't count, so a Claude-authored pull request
  needs a Codex, Grok or Gemini approval. A body without the line isn't
  checked; add it to every agent-authored pull request.
- **No single-reviewer deadlock.** A REQUEST CHANGES or BLOCK that still
  covers the head stands until the same reviewer approves, or until any
  reviewer approves a newer head SHA than the blocker named. #2832 waited on
  a Grok REQUEST CHANGES after Grok ran out of credits; a Gemini approval of
  the fixed head now clears it. Another reviewer's approval of the *same*
  SHA still doesn't (#2769).
- **Two rounds.** `max_review_rounds` is 2. After two rounds of findings, a
  reviewer posts REQUEST CHANGES or BLOCK only with external evidence: a
  failing test, a red CI run, or steps that reproduce the defect. Style,
  wording and speculative findings go into a follow-up issue instead. The
  check doesn't count rounds; reviewers and the coordinator apply the cap.
- **Notes aren't blockers.** A comment with `From:` and `Reviewed-Head:`
  lines but no verdict heading can't approve and doesn't block.

## 2. Create GitHub App identities for the reviewers

Today all four reviewers post from the founder's account, and the check
trusts that account's comments when they carry a `From:` line naming one of
them.

**Until this step is done, the check can be spoofed.** Every agent session
that posts as `abrichr` (Claude, Gemini, Grok, Codex, or a script using the
founder's token) can write a comment that starts
`## Independent adversarial review: APPROVE` / `From: Grok` /
`Reviewed-Head: <head>`, and the check will pass it. Nothing in a comment
proves which model wrote it. The `From:` line only labels it. Until the
reviewers have identities of their own, `review-verdict` catches the
accidents it was built for, such as merging over a REQUEST CHANGES, a stale
approval or no review at all. It doesn't stop a session that writes its own
approval.

Separate identities fix this:

1. Create one GitHub App per reviewer, for example `openadapt-grok-review`,
   `openadapt-codex-review`, `openadapt-claude-review` and
   `openadapt-gemini-review`, owned by the OpenAdaptAI organization. Give
   each one Pull requests: Read and write and Contents: Read only. Install
   each app on `OpenAdaptAI/OpenAdapt` only.
2. Give each reviewer harness its app's private key, and have it post with an
   installation token.
3. Add each app's bot login to `.github/review-verdict.json` in a reviewed
   pull request:

   ```json
   {"login": "openadapt-grok-review[bot]", "reviewers": ["Grok"], "native_reviews": true}
   ```

   With `native_reviews: true`, a real GitHub review from that app counts: its
   state is the verdict and its `commit_id` is the reviewed head. Comments from
   the app still need the usual header.
4. When every app is posting, remove the `abrichr` entry, and optionally set
   `"sources": ["pull_request_review"]` so that only real reviews count.

## 3. Require one approval on protected paths

The workflow file runs from the pull request's own merge commit, so a pull
request that edits `.github/workflows/review-verdict.yml` could change what
the check does for itself. Code-owner review closes this:

1. In `.github/CODEOWNERS`, add owners for the protected paths that aren't
   listed yet, at least `/.github/workflows/`, `/.github/review-verdict.json`,
   `/.github/agent-safety-manifest.json`, `/scripts/ci/review_verdict.py`,
   `/openadapt/wrap_sdk.py`, `/openadapt/simplex_transducer.py`,
   `/openadapt/transducer_*.py` and `/packages/kernel/`. Do this in a
   reviewed pull request.
2. In branch protection for `main`, set required approvals to 1 and turn on
   "Require review from Code Owners". Leave stale-review dismissal off;
   `review-verdict` already handles stale heads.
3. Do this only after step 2. Agents open pull requests from the founder's
   account, and GitHub doesn't let an author approve their own pull request.
   With the founder as the only code owner, every protected pull request would
   be stuck. Make the reviewer apps code owners of those paths, or add a second
   human code owner, before you turn the requirement on.

## Not done, and why

- protected-safety-review.yml stays as it is: manual-only since #2678.
  `review-verdict` covers what it checked. Both read the same manifest, so
  deleting it later loses nothing. `review-verdict` applies an author-vendor
  rule only when the pull request body has an `Author-Vendor:` line; the old
  workflow also derived the vendor from the branch prefix.
- #2678 turned off the old automatic gate, partly because its comment trigger
  took a runner for every comment. This job skips, without a runner, comments
  that have no `Reviewed-Head` line or aren't on a pull request.
