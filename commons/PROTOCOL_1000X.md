# Commons protocol, milestone 1

`scripts/commons_protocol.py` defines three records and the tools to re-score and publish them.
When a grader improves, you can re-score old agent runs without running the agents again.

It is a Python library that needs only `cryptography`. It can keep its log in a SQLite file. It has
no command line or server yet. `commons_isolated_runner.py openadapt_gate` reports its decision as
one of these records, and `commons_osworld_ingest.py` writes them.

## The three records

| Record | What it holds |
|---|---|
| **Episode** (`commons.episode/1.0`) | One agent attempt: instruction, start state, end state, environment image, trajectory, and what a separate process read when it reopened the result |
| **Judgment** (`commons.judgment/1.0`) | One judge's verdict on one episode: `right`, `wrong`, or `cant_tell`, with an optional score, evidence, uncertainty, and Ed25519 signature |
| **Challenge** (`commons.challenge/1.1`) | All judgments of one episode whose judges disagree, and the judgment that settled it |

Each record is identified by the SHA-256 of its canonical JSON: sorted keys, no spaces, UTF-8.
If the content changes, the digest changes. An Episode also has one digest per field, so you can
see which part differs.

- **Files:** store small ones in an Episode as text or base64. For large ones, record the SHA-256 and
  keep the file under that name. A path alone does not cover the contents.
- **Images:** name the environment image by its digest, not by a tag such as `latest`.
- **Trajectories:** a trajectory is a list of step objects. ATIF steps are stored unchanged, but
  not checked against the ATIF schema.
- **Judges:** `judge_digest` must cover everything that can change a verdict, such as code,
  prompt, model, and settings. The library cannot check this for you.

## Disagreements

`JudgmentBook.add()` opens a Challenge when a new verdict differs from an earlier one for the same
episode. An episode has at most one Challenge. Every later vote is added to its `judgments` list, at
the same cost for the 10,000th vote as for the third. The Challenge names its strongest
disagreement: `right_vs_wrong`, `one_cant_tell`, or `same_judge_changed_verdict`. Different scores
with the same verdict do not open a Challenge.

A Challenge stays `open` until a judge who has not voted on it says `right` or `wrong`. After that,
a vote that disagrees with the ruling opens it again. The old ruling then counts as one of the
votes. `challenge_id` depends only on the episode, so it never changes.

## Votes from the Second Opinion page

`Judgment.from_web_export(row)` turns one exported row into a Judgment. It works the verdict out
again from `q1` and `q2` and refuses a row that says something else. The row must carry an
`episode_digest` and a `judge_digest`. Other fields, such as `case_id` and `trust_tier`, go into
`evidence`.

## Re-score old episodes

```python
from commons_protocol import (  # scripts/ must be on sys.path
    Judgment, VerdictCache, content_digest, recompute_judgments
)

NEW_JUDGE = content_digest(open("verify.py").read())

def new_judge(episode):
    ok = episode.end_state == {"Cloud Storage": 450}
    return Judgment(episode.episode_digest, NEW_JUDGE, "code", "right" if ok else "wrong")

result = recompute_judgments(
    episodes, new_judge, old_judgments, cache=VerdictCache(), judge_digest=NEW_JUDGE
)
for change in result.changed:
    print(change["episode_digest"], change["old_verdict"], "->", change["new_verdict"])
```

The result also lists changed scores, episodes with no earlier judgment, old judgments whose
episode is missing, and errors from the judge. An error is never recorded as a verdict.

The cache key is the end state, the judge, and the image, so different trajectories to the same
result share one verdict. Two tasks can also share all three and still need different verdicts.
A cached verdict is therefore reused only for the same instruction and start state. If your judge
reads the trajectory or the reopen evidence, use `VerdictCache(match_full_episode=True)`.

An episode with no recorded end state is never cached. Harbor runs without screenshots all have the
same empty end state, so one run's verdict would otherwise be given to another.

## The log

`TransparencyLog` keeps judgments in order. After each one it signs a head, which covers a Merkle
root of all judgments so far and the head before it. `loads()` rejects a log if any byte has
changed. `prove_inclusion()` lets someone check that one judgment is in the log without having the
rest of it.

`SQLiteTransparencyLog` is the same log in a file, with the same heads and proofs. It finds entries
by number, episode, or judge through an index, and never loads the whole log into memory. Use
`extend()` to add many judgments in one transaction. `verify_tail(saved_head)` checks only what was
added after a head you saved. `verify()` checks everything.

Two things are up to the reader:

- **Get the log's public key from somewhere else**, not from whoever sent you the log.
- **Save a head** and pass it as `earlier_head` later. Without it, you cannot tell that recent
  entries were removed, or that the key holder rewrote the log.

A valid log shows that the judgments were not altered. It does not show that they are correct.

## Changes to the blind auditor

We also fixed `scripts/commons_blind_audit.py`:

- **Sampling:** it used to test only the first rows of a large file: 31 of 200 in a two-column
  CSV. It now picks rows from the whole file, in a random order set by the seed. This is still a
  sample. A grader that skips only a few rows can pass, so try several seeds.
- **Order:** swapping two rows, list items, or XML siblings is now an `unlabeled_challenge`. The
  auditor cannot know whether order matters for your task, so it sets `review_required` and does
  not reject the grader. A person has to decide.
- **Spreadsheet numbers:** an edit to a number cell in an ODF file now changes the stored value and
  the displayed text together. Changing only the text leaves the right number in the cell.
- **Partial rewards:** a score between 0 and 1 is now a `partial_reward`. It is not a pass, the
  same as in `scripts/commons_harbor.py`. The Commons gate is stricter: a planted wrong state must
  score exactly 0.
