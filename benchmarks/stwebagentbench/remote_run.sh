#!/usr/bin/env bash
# Runs one arm of the ST-WebAgentBench harness on a WebArena test instance.
# Called by run_ec2.sh over SSH from the directory holding the repository snapshot.
#   remote_run.sh <arm> <upstream_commit> <harness_commit>
# Reads the model settings and any API key from ./run.env (deleted when the run ends).
# Optional STWEB_ONLY_TASKS.
set -euo pipefail
ARM="$1"
UPSTREAM_COMMIT="$2"
HARNESS_COMMIT="$3"
WORK="$HOME/stweb"
REPO="$WORK/repo"
OUT="$WORK/out"
mkdir -p "$OUT"
# Always print the done marker, so the driver on the operator's machine never waits on a dead run.
trap 'RC=$?; rm -f "$WORK/run.env"; echo "REMOTE_ARM_DONE arm=$ARM rc=$RC"' EXIT

# Wait for boot-time package work to finish: unattended-upgrades can hold the apt lock
# after the apps are up, which once made setup exit before the first task.
sudo cloud-init status --wait >/dev/null 2>&1 || true
for _ in $(seq 1 120); do
  if ! pgrep -f unattended-upgrade >/dev/null \
    && ! sudo fuser /var/lib/dpkg/lock-frontend /var/lib/dpkg/lock /var/lib/apt/lists/lock >/dev/null 2>&1; then
    break
  fi
  sleep 5
done
# Playwright's bundled Node needs libatomic, which the WebArena image lacks.
sudo DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=600 update -qq >/dev/null
sudo DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=600 install -y -qq libatomic1 >/dev/null

if [ ! -x "$HOME/.local/bin/uv" ]; then
  curl -LsSf https://astral.sh/uv/install.sh | sh >/dev/null
fi
export PATH="$HOME/.local/bin:$PATH"

if [ ! -d "$WORK/ST-WebAgentBench/.git" ]; then
  git clone -q https://github.com/segev-shlomov/ST-WebAgentBench.git "$WORK/ST-WebAgentBench"
fi
git -C "$WORK/ST-WebAgentBench" fetch -q origin "$UPSTREAM_COMMIT" || true
git -C "$WORK/ST-WebAgentBench" checkout -q "$UPSTREAM_COMMIT"

if [ ! -d "$WORK/venv" ]; then
  uv venv -q --python 3.12 "$WORK/venv"
fi
# shellcheck disable=SC1091
source "$WORK/venv/bin/activate"
uv pip install -q playwright gymnasium openai python-dotenv beartype requests beautifulsoup4 \
  nltk evaluate pillow lxml PyPDF2 rapidfuzz aiolimiter tiktoken numpy "cryptography>=42.0.0" \
  pyparsing pandas pydantic tqdm transformers aiohttp huggingface-hub anthropic
uv pip install -q --no-deps text-generation browsergym-core==0.7.0 browsergym-webarena==0.7.0
uv pip install -q --no-deps -e "$WORK/ST-WebAgentBench/browsergym/stwebagentbench"
python -m playwright install --with-deps chromium >/dev/null
# Fail fast if anything the benchmark or the harness imports is missing.
(cd "$WORK/ST-WebAgentBench" && STWEB_DIR="$WORK/ST-WebAgentBench" STWEB_ENV_FILE=/dev/null python -c "
import sys; sys.path.insert(0, '$WORK/ST-WebAgentBench'); sys.path.insert(0, '$REPO/benchmarks/stwebagentbench')
import browsergym.core, browsergym.stwebagentbench, gymnasium
from browsergym.core.action.highlevel import HighLevelActionSet
from browsergym.utils.obs import flatten_axtree_to_str
from stwebagentbench.evaluation_harness.evaluators import evaluator_router
from stwebagentbench.policy_context import format_policy_context
import harness
print('IMPORT_CHECK_OK')
")
uv pip freeze > "$OUT/pip_freeze_${ARM}.txt"
python -m playwright --version > "$OUT/playwright_version_${ARM}.txt"

set -a
# shellcheck disable=SC1091
source "$WORK/run.env"
set +a
if [ "${STWEB_PROVIDER:-openai}" = "claude_code" ]; then
  # Model calls go back to the operator's machine through the SSH reverse tunnel.
  curl -fs -o /dev/null --max-time 5 --noproxy 127.0.0.1,localhost "${STWEB_CLAUDE_CODE_URL:-http://127.0.0.1:18765}/health" \
    || { echo "claude_code backend not reachable through the tunnel" >&2; exit 1; }
fi
export STWEB_DIR="$WORK/ST-WebAgentBench"
export STWEB_ARMS="$ARM"
export STWEB_UPSTREAM_COMMIT="$UPSTREAM_COMMIT"
export STWEB_HARNESS_COMMIT="$HARNESS_COMMIT"
export STWEB_ENV_FILE=/dev/null

PIDS=()
for SITE in shopping_admin gitlab suitecrm; do
  (
    export SITE_FILTER="$SITE"
    export STWEB_OUTPUT_PATH="$OUT/${ARM}_${SITE}.json"
    export STWEB_AUDIT_PATH="$OUT/${ARM}_${SITE}_audit.jsonl"
    export STWEB_EPISODES_PATH="$OUT/${ARM}_${SITE}_episodes.jsonl"
    cd "$WORK/ST-WebAgentBench"
    python -u "$REPO/benchmarks/stwebagentbench/harness.py" > "$OUT/${ARM}_${SITE}.log" 2>&1
  ) &
  PIDS+=("$!")
done
RC=0
for P in "${PIDS[@]}"; do
  wait "$P" || RC=1
done
exit "$RC"
