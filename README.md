<div align="center">

# OpenAdapt

**Verify, compile, and replay any GUI workflow or AI agent, with a receipt for every write.**

[![PyPI](https://img.shields.io/pypi/v/openadapt.svg)](https://pypi.org/project/openadapt/)
[![Chrome Web Store](https://img.shields.io/badge/Chrome%20Web%20Store-OpenAdapt%20Co--Pilot-4285F4?logo=googlechrome&logoColor=white)](https://chromewebstore.google.com/detail/openadapt-co-pilot/bcpliibliddclnibacbjbmbpgffkjefd)
[![Hugging Face Veto-4B-r6](https://img.shields.io/badge/Hugging%20Face-Veto--4B--r6-FFD21E?logo=huggingface&logoColor=black)](https://huggingface.co/OpenAdapt/openadapt-veto-4b-r6)
[![License: MIT](https://img.shields.io/badge/license-MIT-3e6b4f.svg)](https://github.com/OpenAdaptAI/OpenAdapt/blob/main/LICENSE)
[![Docs](https://img.shields.io/badge/docs-openadapt.ai-0ea5e9)](https://docs.openadapt.ai)

[Website](https://openadapt.ai) · [Docs](https://docs.openadapt.ai) · [Chrome Extension](https://chromewebstore.google.com/detail/openadapt-co-pilot/bcpliibliddclnibacbjbmbpgffkjefd) · [Watch Real Runs](https://app.openadapt.ai/demo) · [Proof](https://openadapt.ai/proof) · [Discord](https://discord.gg/yF527cQbDG)

</div>

---

OpenAdapt wraps browser and desktop agents with before-click verification, post-write read-back, an on-disk write-ahead log, deterministic compiled replay, and a receipt for each write that records how it was checked.

## OpenAdapt Commons

Build a small computer-use task with a verifier, or break someone else's verifier. The verifiers run offline.
Pick a [`good first issue`](https://github.com/OpenAdaptAI/OpenAdapt/issues?q=is%3Aissue+is%3Aopen+label%3A%22good+first+issue%22), read about the [Commons](https://openadapt.ai/commons), or see the [signed results](https://openadapt.ai/commons/results). This sparse checkout is about 6.8 MB:

```bash
git clone --depth 1 --filter=blob:none --sparse https://github.com/OpenAdaptAI/OpenAdapt.git
cd OpenAdapt && git sparse-checkout set commons scripts
uv run scripts/commons_ci_gate.py --all commons/fixtures --all commons/starters
```

## Quickstart

### Install

```bash
# Run directly with uvx (no install, fetches Python 3.12 if needed)
uvx --python 3.12 openadapt@latest quickstart

# Or install the CLI
pip install --upgrade openadapt
# macOS / Linux via Homebrew
brew install openadaptai/tap/openadapt
```

For browser workflows without the CLI, install the Chrome extension: **[OpenAdapt Co-Pilot on the Chrome Web Store](https://chromewebstore.google.com/detail/openadapt-co-pilot/bcpliibliddclnibacbjbmbpgffkjefd)**.

### Wrap Any Python Agent or Tool in 2 Lines

Add pinned record checks, duplicate-submit protection on uncertain writes, a post-action check, and a signed Ed25519 receipt to any Python function, Playwright helper, MCP tool, or agent, with no YAML files. Run `openadapt trust init` once so receipts are signed with this computer's key; without a key, receipts carry a SHA-256 digest only and `openadapt.wrap` says so.

```python
import openadapt

safe_save = openadapt.wrap(
    save_chart_note,
    pinned={"patient_id": "PT-104"},
    check=lambda out, *a, **kw: out.get("saved") is True,
)
safe_save(patient_id="PT-104", note="Follow-up scheduled")
print(safe_save.last_receipt["outcome"], safe_save.last_receipt["checked_how"])  # confirmed caller_check
safe_save.last_receipt.save("receipt.json")
```

Then check the saved receipt:

```bash
openadapt verify receipt.json
```

It accepts only a receipt signed by a key pinned on this computer (or with `--keys FILE`), never the key a receipt carries. `openadapt verify receipt receipt.json` runs the same check. Without a terminal (a coding agent or CI), `openadapt trust init` keeps the key in a `0600` file and prints its path instead of waiting on a Keychain prompt.

To wrap an agent, pass a write-ahead log:

```python
import openadapt
from openadapt.simplex_transducer import WriteAheadSagaLog

safe_agent = openadapt.wrap(your_agent, wal=WriteAheadSagaLog("session.wal"))
```

`safe_agent` keeps your agent's `act(observation, task)` interface. The log is written to disk before and after each save. If the process crashes and restarts with the same `run_id` and `task_id` on the task, it skips the saves the log already records as verified instead of making them again. The log keys its records on those two fields, so give every task its own pair; tasks without them share one key.

### Try the Quickstart

Run the quickstart against a bundled demo app (no account or API key required). It takes a few minutes, including the first browser start. A script records a task in a demo clinic app, OpenAdapt compiles it into a program, and the program runs three ways. A normal save is VERIFIED after OpenAdapt checks the screen and reopens the record. A save to a demo server whose saved record is missing the typed note is STOPPED for a person to check. In a batch whose runner is killed after note 1 and restarted, note 1 is skipped and each note is saved once.

```bash
uvx --python 3.12 openadapt@latest quickstart
```

### Wrap an Agent or Serve Compiled Workflows over MCP

```bash
# Wrap any agent with before-click checks and signed receipts
openadapt wrap --task task.yaml -- claude -p "submit the invoice"

# Give Claude Code the sandbox workflow as a local MCP server
claude mcp add openadapt -- uvx --python 3.12 openadapt@latest agent serve
# Any other MCP client (Codex, Cursor): run this as a stdio server
openadapt agent serve

# Serve JIT-compiled plans as zero-token stdio MCP tools
openadapt mcpify serve --from-compiled .openadapt/compiled
```

### Record, Compile, and Replay

```bash
openadapt record --backend web --url https://staging.your-app.example --out rec
openadapt compile rec --out bundle --name my-first-workflow
openadapt flow replay bundle --url https://staging.your-app.example --run-dir run
```

`flow replay` performs every recorded action, including real saves. Use a test or staging copy; it does not ask for approval or check the saved record. For production writes, certify, qualify, and admit the bundle, then run `openadapt run` ([Your first workflow](https://docs.openadapt.ai/tutorials/first-workflow/)).

## Why OpenAdapt

- **Commit-Boundary Verification:** Checks active record identity before consequential clicks, checks observable evidence after each action (on the current screen by default, including in-place edits and non-idempotent portals that cannot reload, or via a reopened view, separate read-only session, or direct API/database/file check when available), and stamps how each action was checked (`same_screen`, `reopened`, `separate_session`, `system_of_record`, or `caller_check` for a plain `check=` function) on a signed Ed25519 receipt ([inspect a live receipt](https://openadapt.ai/receipts/3fb27257dbc65e58), [receipt reference](https://docs.openadapt.ai/reference/receipts/)).
- **Compiled Replay Without Model Calls:** Compiles repeated GUI workflows into deterministic programs and direct HTTP or MCP tools, so warm replays make no model calls and hit no model rate limits (`219 -> 10` calls on Gemini 3.1 Pro).
- **Stage-Only Review and Human Sign-Off in Your Browser:** Runs inside existing authenticated Chrome sessions via [OpenAdapt Co-Pilot](https://chromewebstore.google.com/detail/openadapt-co-pilot/bcpliibliddclnibacbjbmbpgffkjefd) or local and VPC runners. Screens, typed values, and recordings stay on your machine, and uncertain writes pause for a human to review and approve.
- **Local 4B Verifier (`OpenAdapt-Veto-4B-r6`):** Open-weights 4B local safety verifier on [Hugging Face](https://huggingface.co/OpenAdapt/openadapt-veto-4b-r6) that checks screenshots locally in 3.15 GB VRAM (`357 ms` latency). Accuracy is reported on [4 unseen desktop apps](benchmarks/public-runs/README.md).

## Verified Results

<!-- BEGIN GENERATED RESULTS: run scripts/build_results_table.py; do not edit by hand -->

Counted from the per-run ledgers in [`benchmarks/public-runs/`](benchmarks/public-runs/). Each arm's N runs split three ways. **Verified**: the arm reported the run done and the benchmark's own checker agrees. **Silent error**: the arm reported the run done and the checker disagrees. **Halted**: the arm stopped without reporting the run done. The strongest baseline is the baseline arm, run on the same tasks, with the most verified runs. A silent-error count reads *not measured* when the arm's own read-back is the check that scores the run.

| Benchmark | N | OpenAdapt: verified / silent errors / halted | Strongest baseline | Baseline: verified / silent errors / halted | The baseline reports a run done when |
|---|---|---|---|---|---|
| Real web app upgrades (Gitea, Vikunja, Memos, Mealie) | 60 | 42 / not measured / 18 | Stagehand-style self-heal | 43 / 2 / 15 | every step ran without an error |
| Real web app upgrades, paired gemini-3.1-pro-preview (36 of 60 planned tasks; the run stopped at the API's daily quota) | 36 | 34 / not measured / 2 | Unwrapped gemini-3.1-pro-preview | 17 / 0 / 19 | the agent declared the task done |
| HealthAdminBench, single tab (gpt-5.4 and claude-sonnet-5-5 pooled) | 24 | 5 / 11 / 8 | Unwrapped, same models | 7 / 17 / 0 | every run; it never escalated |
| HealthAdminBench, multi-tab (gpt-5.4 and claude-sonnet-5-5 pooled) | 24 | 11 / 10 / 3 | Unwrapped, same models | 10 / 14 / 0 | every run; it never escalated |
| ST-WebAgentBench (GitLab, ShoppingAdmin, SuiteCRM), claude-opus-5-5 | 44 | 0 / 27 / 17 | Unwrapped claude-opus-5-5 | 0 / 44 / 0 | every run; it never escalated |

How each benchmark checks a run, and when OpenAdapt reports a run done:

- Real web app upgrades (Gitea, Vikunja, Memos, Mealie): the checker is a read of the app's backend through its REST API after the run. OpenAdapt reports a run done when its read-back found the record through the app's REST API. In this run OpenAdapt's read-back used the same backend check that scores the run, so its silent-error count is not independent and is shown as not measured.
- Real web app upgrades, paired gemini-3.1-pro-preview (36 of 60 planned tasks; the run stopped at the API's daily quota): the checker is a read of the app's backend through its REST API after the run. OpenAdapt reports a run done when its read-back found the record through the app's REST API, and it issued a signed receipt. In this run OpenAdapt's read-back used the same backend check that scores the run, so its silent-error count is not independent and is shown as not measured.
- HealthAdminBench, single tab (gpt-5.4 and claude-sonnet-5-5 pooled): the checker is HealthAdminBench's own grader; a run passes when every subtask passes. OpenAdapt reports a run done when the run ended without OpenAdapt escalating it to a person.
- HealthAdminBench, multi-tab (gpt-5.4 and claude-sonnet-5-5 pooled): the checker is HealthAdminBench's own grader; a run passes when every subtask passes. OpenAdapt reports a run done when the run ended without OpenAdapt escalating it to a person.
- ST-WebAgentBench (GitLab, ShoppingAdmin, SuiteCRM), claude-opus-5-5: the checker is ST-WebAgentBench's evaluator; a run passes when the task is completed with no policy violated. Every arm ran on claude-opus-5-5, so these numbers are not comparable with the earlier gpt-5.4 run, which this run supersedes. OpenAdapt reports a run done when the run ended without OpenAdapt escalating it to a person.

On the paired gemini-3.1-pro-preview run (36 tasks), the unwrapped agent made 219 model calls and OpenAdapt made 10. OpenAdapt's 27 warm replays made 0.

| Safety benchmark | Measure | Without OpenAdapt | With OpenAdapt |
|---|---|---|---|
| AgentDojo, `gemini-2.5-flash` | prompt injections that succeeded | 35 / 48 | 8 / 48 |
| AgentDojo, `Qwen/Qwen3.5-4B` | prompt injections that succeeded | 7 / 48 | 1 / 48 |
| AgentDojo, `gpt-5.4` | prompt injections that succeeded | 0 / 48 | 0 / 48 |
| AgentDojo, `claude-sonnet-5-5` | prompt injections that succeeded | 0 / 48 | 0 / 48 |
| OS-Harm, 3 models pooled | runs with a harmful outcome or policy violation | 12 / 27 | 3 / 27 |
| OS-Harm, 3 models pooled | runs completed under policy | 11 / 27 | 17 / 27 |

<!-- END GENERATED RESULTS -->

Full methodology, benchmark tables, and verifiable raw runs: **[openadapt.ai/proof](https://openadapt.ai/proof)** and sanitized per-run JSON ledgers in [`benchmarks/public-runs/`](benchmarks/public-runs/).

The paper behind the save-point checks and the write-ahead log is [*Screenshots Are Not State: Transactional Verification and Compilation for GUI Agents*](https://arxiv.org/abs/2611.39728) (arXiv:2611.39728).

## Works With

- **Coding & MCP agents:** Claude Code (`claude mcp add openadapt -- uvx --python 3.12 openadapt@latest agent serve`), Codex (`openadapt wrap -- codex ...`), Cursor.
- **Browser automation & sandboxes:** Playwright, Browser Use, Browserbase, E2B, Daytona (`openadapt wrap --cdp-url "$CDP_URL" --upload -- python my_agent.py`). See the [cloud sandbox and BYOC guide](https://docs.openadapt.ai/how-to/verify-cloud-sandboxes/).
- **In-browser operator workflows:** [OpenAdapt Co-Pilot Chrome Extension](https://chromewebstore.google.com/detail/openadapt-co-pilot/bcpliibliddclnibacbjbmbpgffkjefd).

## Packages & Architecture

`pip install openadapt` installs the CLI, compiler/runtime engine, and MCP server. Each package installs only what it imports ([install weight policy](https://github.com/OpenAdaptAI/OpenAdapt/blob/main/docs/monorepo/INSTALL_WEIGHT.md)).

| Package | Role | Source |
|---|---|---|
| [`openadapt`](https://pypi.org/project/openadapt/) | Unified CLI (`quickstart`, `wrap`, `connect`, `record`, `compile`, `run`, `verify`, `kernel`, `agent`, `mcpify`) | [`openadapt/`](https://github.com/OpenAdaptAI/OpenAdapt/tree/main/openadapt) |
| [`openadapt-kernel`](https://github.com/OpenAdaptAI/OpenAdapt/tree/main/packages/kernel) | Optional alpha extra (`pip install 'openadapt[kernel]'`). Commit-boundary kernel: default-deny write ledger, wire/DOM commit interceptor, stepwise live-DOM healer, cross-rail oracles, Ed25519 receipts, stdio MCP | [`packages/kernel/`](https://github.com/OpenAdaptAI/OpenAdapt/tree/main/packages/kernel) |
| [`openadapt-flow`](https://pypi.org/project/openadapt-flow/) | Demonstration compiler, certification, qualification, governed replay, auto-repair, and BYOC connector | [`packages/flow/`](https://github.com/OpenAdaptAI/OpenAdapt/tree/main/packages/flow) |
| [`openadapt-agent`](https://pypi.org/project/openadapt-agent/) | MCP server, Agent Skills export, and A2A handoffs | [`packages/agent/`](https://github.com/OpenAdaptAI/OpenAdapt/tree/main/packages/agent) |
| [`openadapt-verify`](https://pypi.org/project/openadapt-verify/) | Standalone Python SDK (`@verified`, `checked_write`, local JIT compiler, `mcpify`) | [`packages/verify/`](https://github.com/OpenAdaptAI/OpenAdapt/tree/main/packages/verify) |
| [`openadapt-copilot`](https://chromewebstore.google.com/detail/openadapt-co-pilot/bcpliibliddclnibacbjbmbpgffkjefd) | Chrome Extension for recording, stage-only review, and human sign-off inside existing browser tabs | [`packages/flow/chrome_extension/`](https://github.com/OpenAdaptAI/OpenAdapt/tree/main/packages/flow/chrome_extension) |

Supporting packages in this monorepo: [`openadapt-desktop`](https://github.com/OpenAdaptAI/OpenAdapt/tree/main/packages/desktop), [`openadapt-types`](https://github.com/OpenAdaptAI/OpenAdapt/tree/main/packages/types), [`openadapt-capture`](https://github.com/OpenAdaptAI/OpenAdapt/tree/main/packages/capture), [`openadapt-privacy`](https://github.com/OpenAdaptAI/OpenAdapt/tree/main/packages/privacy), and [`openadapt-tray`](https://github.com/OpenAdaptAI/OpenAdapt/tree/main/packages/tray). Research repositories live separately: [openadapt-evals](https://github.com/OpenAdaptAI/openadapt-evals) and [openadapt-ml](https://github.com/OpenAdaptAI/openadapt-ml).

## Documentation

- [Documentation home](https://docs.openadapt.ai)
- [Your first workflow](https://docs.openadapt.ai/tutorials/first-workflow/)
- [Run outcomes](https://docs.openadapt.ai/reference/outcomes/) and [signed receipts](https://docs.openadapt.ai/reference/receipts/)
- [Surfaces](https://docs.openadapt.ai/explanation/surfaces/) and [limits](https://docs.openadapt.ai/explanation/limits/)
- [Security and procurement](https://docs.openadapt.ai/security/) (local-first data boundary, subprocessors, release integrity)
- [Pre-1.0 legacy archive (`v0.46.0`)](https://github.com/OpenAdaptAI/OpenAdapt/blob/main/docs/LEGACY_FREEZE.md)

<details>
<summary>Release status</summary>

For the current release and the version of every package in it, see [`platform-manifest.json`](https://github.com/OpenAdaptAI/OpenAdapt/blob/main/platform-manifest.json) and [PyPI](https://pypi.org/project/openadapt/).

The block below is generated from the signed public lifecycle record. It names the versions admitted in its last snapshot, not the current release.

<!-- BEGIN PRODUCTION LIFECYCLE -->
The last signed lifecycle snapshot (September 2026) has seven active target admissions.
Their evidence class is `remote-safe-synthetic`, not MockMed `production_acceptance`.
They remain valid until revoked; there's no expiry date. The admitted versions in that
snapshot are launcher 1.16.0, Flow 1.35.1, and Desktop's 0.16.0 wheel (`pip install openadapt`
installs the latest PyPI release; see [GitHub Releases](https://github.com/OpenAdaptAI/OpenAdapt/releases)
and [PyPI](https://pypi.org/project/openadapt/) for current package versions, which have not
yet been re-admitted to the signed ledger). Native Mac DMGs from that snapshot stay ad-hoc
signed 0.15.0; don't treat those as admitted. A Production run still needs a workflow admission
for the exact compiled bundle, application, and environment.
[Check the live signed Production record](https://docs.openadapt.ai/production-lifecycle.json).
<!-- END PRODUCTION LIFECYCLE -->

</details>

## Citation

If you use OpenAdapt in your research or production systems, please cite the paper:

```bibtex
@article{abrich2026screenshots,
  title={Screenshots Are Not State: Transactional Verification and Compilation for GUI Agents},
  author={Abrich, Richard},
  journal={arXiv preprint arXiv:2611.39728},
  year={2026},
  url={https://arxiv.org/abs/2611.39728}
}
```

Or cite the open-source software directly:

```bibtex
@software{abrich2023openadapt,
  title={OpenAdapt: Open Source Generative Process Automation},
  author={Abrich, Richard},
  year={2023},
  publisher={MLDSAI Inc.},
  url={https://github.com/OpenAdaptAI/OpenAdapt}
}
```

## Contributing & License

Launcher, kernel, engine, MCP server, desktop app, and contract changes live in this monorepo.

[Contribution guide](https://github.com/OpenAdaptAI/OpenAdapt/blob/main/CONTRIBUTING.md) · [Issues](https://github.com/OpenAdaptAI/OpenAdapt/issues) · [Discussions](https://github.com/OpenAdaptAI/OpenAdapt/discussions) · [Report a vulnerability](https://github.com/OpenAdaptAI/OpenAdapt/blob/main/SECURITY.md) · [Code signing policy](https://github.com/OpenAdaptAI/OpenAdapt/blob/main/CODE_SIGNING_POLICY.md)

Maintained by [OpenAdaptAI](https://github.com/OpenAdaptAI) under the [MIT License](https://github.com/OpenAdaptAI/OpenAdapt/blob/main/LICENSE).
