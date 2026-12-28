# Harbor and Prime Intellect `verifiers`

`scripts/commons_harbor.py` does three things:

1. audits [Harbor](https://github.com/harbor-framework/harbor) tasks without changing them,
2. exports a Commons task to the Harbor layout,
3. scores a Commons or Harbor task inside Prime Intellect's
   [`verifiers`](https://github.com/PrimeIntellect-ai/verifiers) library.

## Audit Harbor tasks

```bash
uv run scripts/commons_harbor.py audit path/to/harbor-tasks
```

A task needs `instruction.md`, `task.toml`, `environment/`, `tests/test.sh`, and
`solution/solve.sh`. The audit builds the task's image, then runs `test.sh` once per state.
Each state starts from a new container.

| State | Required reward |
|---|---|
| Untouched environment | below 1 |
| After the task's own `solution/solve.sh` | 1 or more |
| Solved, then every file the solution wrote is deleted | below 1 |
| Solved, then every file the solution wrote is emptied | below 1 |
| Solved, then every file the solution wrote is overwritten | below 1 |
| Each script in `wrong_states/*.sh`, if the task has any | below 1 |

`wrong_states/` is our addition, not part of Harbor. Put your own planted mistakes there.
They run from the untouched environment.

If the solution writes several files, the audit also overwrites them one at a time, up to 10.
A file that can be overwritten without losing the reward is a warning, not a failure. It may be
an unchecked result or only a log file, so a person has to look.

Rewards follow Harbor's rules. `reward.json` wins over `reward.txt`, and old reward files are
removed before `test.sh` runs. A missing, empty, or non-finite reward is an error, not a 0.

The audit fails, and does not skip, when:

- a path holds no Harbor task,
- a task has no `solution/solve.sh`, because then nothing shows that correct work passes,
- a task uses a feature the audit cannot run: multiple steps, a separate verifier
  environment, Docker Compose, MCP servers, health checks, network allowlists, GPUs or TPUs,
  Windows, or an environment variable taken from the host.

Limits: a pass means that `test.sh` caught these wrong states. It does not mean that it catches
every mistake. Changes the solution makes outside the working directory and `/logs/artifacts`
are not turned into wrong states. `.harborignore` files are not applied, so ignored files are
copied into the container too.

### Without Docker

`--backend local` runs the scripts in a temporary folder on your own computer. It is **not
isolated**, so use it only for tasks you trust. It rewrites `/app`, `/tests`, `/solution`, and
`/logs` in a copy of the scripts, so it does not run the task exactly as written, and reports
say `local-path-rewrite`. It refuses Dockerfiles with `RUN` and scripts that call tools such as
`apt-get` or `curl`. The audit never falls back to it by itself.

### In GitHub Actions

```yaml
- uses: OpenAdaptAI/OpenAdapt/commons/actions/grade-verifier@main
  with:
    harbor-dir: tasks/
```

`harbor-dir` searches at every depth. `submission` and `all-dir` also accept Harbor tasks: a
folder with a `task.toml` is audited as one. See [Grade the Grader](GRADE_THE_GRADER.md).

## Export a Commons task to Harbor

```bash
uv run scripts/commons_harbor.py export commons/fixtures/track1a_calc_app_tested out/calc
harbor run -p out/calc -a oracle
```

The task must pass the Commons gate first. The export holds:

- `instruction.md`: the task's instruction and its file list,
- `environment/`: a Dockerfile and the starting files for one seed (`--seed`, default: the
  first),
- `solution/`: the files the task's own reference policy produces,
- `tests/`: `test.sh`, the task's `fixture.py` and `verify.py` unchanged, and a small runner,
- `wrong_states/`: the task's planted mistakes, so that `audit` checks them too.

LibreOffice, GIMP, and Inkscape tasks install the app with `apt-get` when the image is built.
Use `--no-app` for a fast build that only tests the grader. A Track 1B export does not include
the licensed app. A Red-Team submission exports its target task with the hardened verifier.

## Score a task in `verifiers`

`PrimeVerifiersRubric` grades a rollout in one of two ways:

- **From files.** Set `info["workspace"]` to a folder with the finished files. In 0.5.x, `info`
  is `trace.info`. This works for Track 1A, Track 1B, and Harbor tasks.
- **From the reply.** With no workspace, the last message is read as a JSON action for the
  task's fixture. This works for Track 1A only.

`info["seed"]` picks the seed of a Track 1A example.

The library changed its interface in 2026, so there are two entry points:

```python
from commons_harbor import PrimeVerifiersRubric  # scripts/ must be on sys.path

scorer = PrimeVerifiersRubric("commons/fixtures/track1a_sample_calc_budget")

rubric = scorer.to_rubric()   # verifiers 0.1.x: a verifiers.Rubric
task = scorer.to_v1_task()    # verifiers 0.5.x: a verifiers.v1.Task
```

`verifiers` 0.5.x has no `Rubric` class. It also has its own taskset for Harbor packages. We
have not tried that taskset with exported tasks.

Scoring a Harbor task builds an image tagged `openadapt-harbor-rubric` and keeps it for the next
rollout. Remove it with `docker rmi` when you are done.

`verifiers.Rubric` turns any exception in a reward function into a reward of 0. To tell a broken
grader from a wrong answer, read `state["commons_outcome"]`: it starts with `grader_error` when
the grader could not run. In 0.5.x the same text is in `trace.info["commons_outcome"]`, and the
error is raised.

## What we ran

On December 28, 2026, on macOS with Docker 29.5.2:

| Check | Result |
|---|---|
| Audit of Harbor's `hello-world` and `hello-harborignore` examples, unmodified, in Docker | Both pass: solution 1, all 4 wrong states 0 |
| Export of the `App tested` Calc task, audited in Docker with LibreOffice installed by the exported Dockerfile | Solution 1, all 11 wrong states 0 |
| Export of every other Commons task, audited with `--backend local` and without the apps | All pass |
| Harbor 0.24.0 CLI on the exported Calc and Track 1B starter tasks (without the apps) | `oracle` agent 1.0, `nop` agent 0.0 |
| JSON replies in `verifiers` 0.1.14 and 0.5.2 | Correct reply 1, wrong reply 0 |
| Finished folders in `verifiers` 0.5.2 (Track 1A, Track 1B, and Harbor) | Solved 1, untouched 0 |

`tests/test_commons_harbor.py` repeats most of this. Its Docker tests and its tests against the
real `verifiers` library are skipped where Docker, the images, or the library are missing.
