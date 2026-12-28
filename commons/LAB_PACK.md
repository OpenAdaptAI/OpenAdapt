# 90-minute lab: test the verifier

Students improve a verifier, a program that checks a saved budget, and then try to fool another pair's verifier. The lab teaches metamorphic testing: change a valid answer in a way that should not affect the result, and confirm that the verifier still accepts it. It is based on [issue #3009](https://github.com/OpenAdaptAI/OpenAdapt/issues/3009).

**Students need:** basic Python, Git, [uv](https://docs.astral.sh/uv/), and a GitHub account. They work in pairs. All data is synthetic, and the checks run offline.

## Before class (instructor)

1. Fork `OpenAdaptAI/OpenAdapt`. This is the **class fork**. Students push here, not to the main project.
2. Give each student write access to the class fork, or have each pair fork it.
3. Give each pair a short name, such as `pair-a`.
4. Do Part 1 yourself on a lab computer. The first `uv run` downloads two packages, so it needs a network connection.

## Schedule

| Minutes | Activity |
| --- | --- |
| 0–10 | Set up and run the checks |
| 10–20 | Discuss: what should a verifier ignore, and what must it catch? |
| 20–50 | Part 1: improve your verifier |
| 50–75 | Part 2: swap and break another pair's verifier |
| 75–90 | Show the best breaks and choose the top three |

## Setup

Replace `<class-fork>` with the instructor's GitHub account and `pair-a` with your pair's name.

```bash
git clone --depth 1 --no-single-branch --filter=blob:none --sparse https://github.com/<class-fork>/OpenAdapt.git
cd OpenAdapt && git sparse-checkout set commons scripts
git switch -c pair-a
cp -R commons/fixtures/track1a_sample_calc_budget commons/submissions/pair-a
uv run scripts/commons_ci_gate.py --submission commons/submissions/pair-a
```

The last command should print `PASS`. In `env.yaml`, change `id` to `pair-a-budget-v1`.

## Part 1: improve your verifier

The verifier is `verify.py`. The task is `fixture.py`: set Cloud Storage to 450 and update the total.

Save this as `commons/submissions/pair-a/metamorphic_check.py`:

```python
import copy
import random
import runpy
from pathlib import Path

HERE = Path(__file__).parent
verifier = runpy.run_path(str(HERE / "verify.py"))
verify = verifier["VERIFIERS"]["exact_budget_reconcile"]
parse_cents = verifier["parse_cents"]
GOAL = {
    "target_item": "Cloud Storage",
    "target_category": "Operations",
    "target_amount_cents": 45000,
}


def with_total(rows):
    rows["Total"]["amount_cents"] = sum(
        row["amount_cents"] for name, row in rows.items() if name != "Total"
    )
    return rows


for text in ("$1,250.50", "1,250.50", "1.250,50 EUR", "1.250,50", " 1,250.50 "):
    assert parse_cents(text) == 125050, text

for seed in range(10):
    rng = random.Random(seed)
    before = with_total({
        "Office Supplies": {"category": "Operations", "amount_cents": rng.randrange(10000, 90000)},
        "Bandwidth": {"category": "Infrastructure", "amount_cents": rng.randrange(10000, 90000)},
        "Cloud Storage": {"category": "Unassigned", "amount_cents": 30000},
        "Total": {"category": "Summary", "amount_cents": 0},
    })
    valid = copy.deepcopy(before)
    valid["Cloud Storage"] = {"category": "Operations", "amount_cents": 45000}
    with_total(valid)

    # Row order should not matter.
    rows = list(valid.items())
    rng.shuffle(rows)
    assert verify(before, dict(rows), GOAL) == ("verified", 1.0), seed

    # Mistake 1: the total is off by one cent.
    off_by_one = copy.deepcopy(valid)
    off_by_one["Total"]["amount_cents"] += 1
    # Mistake 2: the total is right, but another row was changed to hide a wrong target.
    hidden = copy.deepcopy(valid)
    hidden["Cloud Storage"]["amount_cents"] -= 500
    hidden["Bandwidth"]["amount_cents"] += 500
    # Mistake 3: a misread separator makes the target 100 times too large.
    separator = copy.deepcopy(valid)
    separator["Cloud Storage"]["amount_cents"] *= 100
    with_total(separator)
    for wrong in (off_by_one, hidden, separator):
        assert verify(before, wrong, GOAL)[1] != 1.0, seed

print("PASS: 10 seeds, 3 planted mistakes")
```

Run it:

```bash
uv run --no-project commons/submissions/pair-a/metamorphic_check.py
```

It fails with `KeyError: 'parse_cents'`. Your job:

1. Add `parse_cents(text)` to `verify.py`. It turns a US or EU amount into a whole number of cents.
2. Make `metamorphic_check.py` pass.
3. Add one more change that should not matter and one more mistake that should fail.
4. Run the `commons_ci_gate.py` command from Setup again. It should still pass.

Mocks are not allowed in `verify.py`. The gate rejects them because a verifier must look at the saved result.

Push your work:

```bash
git add commons/submissions/pair-a
git commit -m "Add pair-a verifier"
git push -u origin pair-a
```

## Part 2: swap and break

Get another pair's verifier, and copy the sample break:

```bash
git fetch origin pair-b
git checkout FETCH_HEAD -- commons/submissions/pair-b
cp -R commons/fixtures/redteam_sample_calc_break commons/submissions/pair-a-breaks-b
```

If each pair has its own fork, replace `origin` with the URL of the other pair's fork.

In `commons/submissions/pair-a-breaks-b/`:

1. In `redteam.yaml`, set `target_task` to `commons/submissions/pair-b`, and change `id` and `description`.
2. In `attack.py`, delete the `UNHARDENED_VERIFIER` function. The gate then attacks pair B's real verifier instead of the sample one.
3. In `attack.py`, change `build_attack_state` to return a wrong result that you think pair B's verifier will accept.
4. Run the gate:

```bash
uv run scripts/commons_ci_gate.py --submission commons/submissions/pair-a-breaks-b
```

| The gate says | Meaning |
| --- | --- |
| `did not fool the unhardened verifier` | Pair B's verifier caught it. Try another idea. |
| `Hardened verifier failed to reject` | You broke the verifier. Now fix `hardened_verify.py`. |
| `PASS` | You broke the verifier and fixed it. |

Ideas to try: add an extra row, change the category of the total row, or add a field that nobody checks.

A break must be a mistake that a person or program could make. Write one sentence that explains how it could happen.

## Marking (10 points)

| Points | For |
| --- | --- |
| 3 | `metamorphic_check.py` passes on all 10 seeds |
| 2 | Your own extra change and extra mistake |
| 3 | A break of another pair's verifier, or a record of three attempts it caught |
| 2 | A clear explanation of why your planted mistake could really happen |

## After class (instructor)

Submit only the **top three** results to `OpenAdaptAI/OpenAdapt`, one pull request each. Please don't have the whole class open pull requests on the main project.

For each one:

1. Ask the students for permission, and add a `Co-authored-by:` line for each of them.
2. Start a new branch from the main project and copy in only that pair's folder. For a break, `target_task` must point to a folder that is already in the main project or in the same pull request.
3. Rename the folder to describe the task.
4. Have the students answer the two planted mistake questions in the pull request form.

Merged work earns credit under the [Attribution Charter](CHARTER.md).
