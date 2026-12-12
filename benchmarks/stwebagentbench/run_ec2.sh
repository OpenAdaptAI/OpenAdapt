#!/usr/bin/env bash
# Paired ST-WebAgentBench run on temporary AWS test instances, one fresh instance per arm.
#
# Every arm gets its own instance booted from the same WebArena AMI, so no arm sees
# another arm's writes. The apps listen on localhost and the agent runs on the same
# instance; the only inbound port is SSH from the caller's IP. Everything is torn
# down on exit, including on error or Ctrl-C.
#
# Usage:
#   OUT_DIR=/path/to/results benchmarks/stwebagentbench/run_ec2.sh
# Environment:
#   AWS_PROFILE / STWEB_AWS_ACCOUNT  profile and the account it must resolve to (required)
#   STWEB_ARMS        space-separated arms (default: all three)
#   STWEB_ONLY_TASKS  comma-separated task IDs for a smoke run (default: the pinned 44)
#   STWEB_ALLOW_DIRTY=1  allow uncommitted changes (smoke runs only; the ledger records it)
#   OPENAI_ENV_FILE   file holding the model API key (default: .env at the repo root)
#   STWEB_PROVIDER    openai (default, gpt-5.4), anthropic (Claude API, needs ANTHROPIC_API_KEY),
#                     or claude_code (Claude through the operator's signed-in `claude -p`; no API key)
#   STWEB_MAX_NOTIONAL_USD  claude_code only: stop the run once the CLI-reported usage passes this
#   STWEB_MODEL       model ID (default: gpt-5.4, or claude-opus-5-5 for anthropic)
#                     (claude_code: one of ALLOWED_MODELS in claude_code_backend.py)
set -euo pipefail

: "${AWS_PROFILE:?set AWS_PROFILE}"
: "${STWEB_AWS_ACCOUNT:?set STWEB_AWS_ACCOUNT to the expected account ID}"
: "${OUT_DIR:?set OUT_DIR}"
REGION="${STWEB_REGION:-us-east-2}"
AMI_ID="${STWEB_AMI:-ami-08a862bf98e3bd7aa}"
INSTANCE_TYPE="${STWEB_INSTANCE_TYPE:-m6i.2xlarge}"
UPSTREAM_COMMIT="${STWEB_UPSTREAM_COMMIT:-67f56dd7df9eca1646c9e49407b087e950aa1e77}"
PROVIDER="${STWEB_PROVIDER:-openai}"
if [ "$PROVIDER" = "anthropic" ]; then
  MODEL="${STWEB_MODEL:-claude-opus-5-5}"
  KEY_VAR=ANTHROPIC_API_KEY
elif [ "$PROVIDER" = "claude_code" ]; then
  MODEL="${STWEB_MODEL:-claude-opus-5-5}"
  KEY_VAR=""
  CC_PORT="${STWEB_CLAUDE_CODE_PORT:-18765}"
else
  MODEL="${STWEB_MODEL:-gpt-5.4}"
  KEY_VAR=OPENAI_API_KEY
fi
ARMS="${STWEB_ARMS:-arm0_unwrapped_gpt54 arm2_commitjit arm5_commitjit_policy_gate}"
SSH_KEY="${STWEB_SSH_KEY:-$HOME/.ssh/id_ed25519}"
REPO_ROOT="$(git -C "$(dirname "$0")" rev-parse --show-toplevel)"
OPENAI_ENV_FILE="${OPENAI_ENV_FILE:-$REPO_ROOT/.env}"
SSH_OPTS=(-o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o ConnectTimeout=15 -o ServerAliveInterval=30 -o LogLevel=ERROR -i "$SSH_KEY")

ACTUAL="$(aws sts get-caller-identity --query Account --output text)"
if [ "$ACTUAL" != "$STWEB_AWS_ACCOUNT" ]; then
  echo "Refusing to run: AWS account is $ACTUAL, expected $STWEB_AWS_ACCOUNT" >&2
  exit 1
fi

HARNESS_COMMIT="$(git -C "$REPO_ROOT" rev-parse HEAD)"
DIRTY="$(git -C "$REPO_ROOT" status --porcelain -- benchmarks/stwebagentbench packages/kernel/src)"
if [ -n "$DIRTY" ] && [ "${STWEB_ALLOW_DIRTY:-0}" != "1" ]; then
  echo "Refusing to run: the working tree has uncommitted changes. Commit and push first." >&2
  exit 1
fi
if [ -n "$DIRTY" ]; then
  HARNESS_COMMIT="${HARNESS_COMMIT}-dirty"
fi
mkdir -p "$OUT_DIR"
{
  echo "harness_commit=$HARNESS_COMMIT"
  echo "benchmark_upstream=$UPSTREAM_COMMIT"
  echo "ami=$AMI_ID instance_type=$INSTANCE_TYPE region=$REGION"
  echo "arms=$ARMS only_tasks=${STWEB_ONLY_TASKS:-}"
  echo "provider=$PROVIDER model=$MODEL"
  echo "started_utc=$(date -u +%Y-%m-%dT%H:%M:%SZ)"
} > "$OUT_DIR/run_manifest.txt"

TMP="$(mktemp -d)"
SG_ID=""
BG_PIDS=()
cleanup() {
  echo "=== Teardown ==="
  for P in "${BG_PIDS[@]}"; do kill "$P" 2>/dev/null || true; done
  for F in "$TMP"/tunnel_*.pid; do [ -s "$F" ] && kill "$(cat "$F")" 2>/dev/null || true; done
  INSTANCE_IDS=()
  for F in "$TMP"/iid_*; do
    [ -s "$F" ] && INSTANCE_IDS+=("$(cat "$F")")
  done
  rm -rf "$TMP"
  if [ "${#INSTANCE_IDS[@]}" -gt 0 ]; then
    aws ec2 terminate-instances --region "$REGION" --instance-ids "${INSTANCE_IDS[@]}" >/dev/null 2>&1 || true
    aws ec2 wait instance-terminated --region "$REGION" --instance-ids "${INSTANCE_IDS[@]}" >/dev/null 2>&1 || true
  fi
  if [ -n "$SG_ID" ]; then
    aws ec2 delete-security-group --region "$REGION" --group-id "$SG_ID" >/dev/null 2>&1 || true
  fi
  echo "Instances still running or pending with this run's tag:"
  aws ec2 describe-instances --region "$REGION" \
    --filters "Name=tag:Name,Values=oa-stweb-policy-gate" "Name=instance-state-name,Values=running,pending" \
    --query 'Reservations[].Instances[].InstanceId' --output text || true
  echo "finished_utc=$(date -u +%Y-%m-%dT%H:%M:%SZ)" >> "$OUT_DIR/run_manifest.txt"
}
trap cleanup EXIT INT TERM

MY_IP="$(curl -fsS https://checkip.amazonaws.com | tr -d '[:space:]')"
VPC_ID="$(aws ec2 describe-vpcs --region "$REGION" --filters Name=isDefault,Values=true --query 'Vpcs[0].VpcId' --output text)"
SG_ID="$(aws ec2 create-security-group --region "$REGION" --group-name "oa-stweb-policy-gate-$$" \
  --description "ST-WebAgentBench policy gate run (SSH from operator only)" --vpc-id "$VPC_ID" --query GroupId --output text)"
aws ec2 authorize-security-group-ingress --region "$REGION" --group-id "$SG_ID" --protocol tcp --port 22 --cidr "$MY_IP/32" >/dev/null

# Repository snapshot shipped to each instance: the committed tree, or the working tree for a dirty smoke run.
if [ -z "$DIRTY" ]; then
  git -C "$REPO_ROOT" archive --format=tar HEAD benchmarks/stwebagentbench packages/kernel/src > "$TMP/repo.tar"
else
  tar -C "$REPO_ROOT" -cf "$TMP/repo.tar" benchmarks/stwebagentbench packages/kernel/src
fi

umask 077
if [ -n "$KEY_VAR" ]; then
  grep -E "^${KEY_VAR}=" "$OPENAI_ENV_FILE" > "$TMP/run.env"
  if [ ! -s "$TMP/run.env" ]; then
    echo "Refusing to run: no ${KEY_VAR} in $OPENAI_ENV_FILE" >&2
    exit 1
  fi
else
  : > "$TMP/run.env"
  echo "STWEB_CLAUDE_CODE_URL=http://127.0.0.1:${CC_PORT}" >> "$TMP/run.env"
fi
echo "STWEB_PROVIDER=$PROVIDER" >> "$TMP/run.env"
echo "STWEB_MODEL=$MODEL" >> "$TMP/run.env"
cat >> "$TMP/run.env" <<'ENVEOF'
SHOPPING_ADMIN=http://localhost:7780/admin
GITLAB=http://localhost:8023
WA_SUITECRM=http://localhost:8080
SUITECRM=http://localhost:8080
SHOPPING=http://localhost:7770
REDDIT=http://localhost:9999
WIKIPEDIA=http://localhost:8888
MAP=http://localhost:3000
LIVE_SITES=shopping_admin,gitlab,suitecrm
ENVEOF
if [ -n "${STWEB_ONLY_TASKS:-}" ]; then
  echo "STWEB_ONLY_TASKS=$STWEB_ONLY_TASKS" >> "$TMP/run.env"
fi

if [ "$PROVIDER" = "claude_code" ]; then
  python3 "$(dirname "$0")/claude_code_backend.py" serve --port "$CC_PORT" \
    --log "$OUT_DIR/claude_code_calls.jsonl" --stop-file "$OUT_DIR/STOP" \
    --max-notional-usd "${STWEB_MAX_NOTIONAL_USD:-0}" > "$OUT_DIR/claude_code_server.log" 2>&1 &
  BG_PIDS+=("$!")
  sleep 2
  curl -fs -o /dev/null --max-time 5 "http://127.0.0.1:${CC_PORT}/health" \
    || { echo "claude_code backend did not start" >&2; exit 1; }
  # Abort everything if the subscription reports a limit, rather than retrying on a paid key.
  ( while sleep 15; do
      if [ -f "$OUT_DIR/STOP" ]; then
        echo "=== STOP: claude -p reported a limit; aborting ===" | tee -a "$OUT_DIR/run.log"
        kill -TERM $$
        break
      fi
    done ) &
  BG_PIDS+=("$!")
fi

USER_DATA="$TMP/user_data.sh"
SSH_PUBKEY="$(cat "${SSH_KEY}.pub")"
sed "s|__SSH_PUBKEY__|${SSH_PUBKEY}|" "$(dirname "$0")/instance_user_data.sh" > "$USER_DATA"

run_arm() {
  local ARM="$1" IID IP LOG="$OUT_DIR/driver_$1.log"
  IID="$(aws ec2 run-instances --region "$REGION" --image-id "$AMI_ID" --instance-type "$INSTANCE_TYPE" \
    --security-group-ids "$SG_ID" \
    --block-device-mappings '[{"DeviceName":"/dev/sda1","Ebs":{"VolumeSize":1000,"VolumeType":"gp3","Throughput":500,"Iops":6000,"DeleteOnTermination":true}}]' \
    --user-data "file://$USER_DATA" \
    --tag-specifications "ResourceType=instance,Tags=[{Key=Name,Value=oa-stweb-policy-gate},{Key=Arm,Value=$ARM},{Key=AutoCleanup,Value=true}]" \
    --query 'Instances[0].InstanceId' --output text)"
  echo "$IID" > "$TMP/iid_$ARM"
  echo "[$ARM] launched $IID" | tee -a "$LOG"
  aws ec2 wait instance-running --region "$REGION" --instance-ids "$IID"
  IP="$(aws ec2 describe-instances --region "$REGION" --instance-ids "$IID" --query 'Reservations[0].Instances[0].PublicIpAddress' --output text)"
  for i in $(seq 1 360); do
    if ssh "${SSH_OPTS[@]}" "ubuntu@$IP" 'test -f /var/log/webarena-ready' 2>/dev/null; then
      echo "[$ARM] apps ready after poll $i" | tee -a "$LOG"
      break
    fi
    if [ "$i" -eq 360 ]; then
      echo "[$ARM] apps not ready after 60 min" | tee -a "$LOG"
      ssh "${SSH_OPTS[@]}" "ubuntu@$IP" 'sudo tail -n 80 /var/log/webarena-boot.log' >> "$LOG" 2>&1 || true
      return 1
    fi
    sleep 10
  done
  if [ "$PROVIDER" = "claude_code" ]; then
    # Reverse tunnel: the instance's 127.0.0.1:$CC_PORT reaches the operator's claude -p server.
    ( while true; do
        ssh "${SSH_OPTS[@]}" -o ExitOnForwardFailure=yes -N -R "${CC_PORT}:127.0.0.1:${CC_PORT}" "ubuntu@$IP" 2>>"$LOG"
        sleep 5
      done ) &
    echo "$!" > "$TMP/tunnel_$ARM.pid"
    sleep 5
  fi
  ssh "${SSH_OPTS[@]}" "ubuntu@$IP" 'mkdir -p ~/stweb/repo'
  scp "${SSH_OPTS[@]}" -q "$TMP/repo.tar" "ubuntu@$IP:stweb/repo.tar"
  scp "${SSH_OPTS[@]}" -q "$TMP/run.env" "ubuntu@$IP:stweb/run.env"
  ssh "${SSH_OPTS[@]}" "ubuntu@$IP" "tar -C ~/stweb/repo -xf ~/stweb/repo.tar && \
    nohup bash ~/stweb/repo/benchmarks/stwebagentbench/remote_run.sh $ARM $UPSTREAM_COMMIT $HARNESS_COMMIT \
    > ~/stweb/remote.log 2>&1 &"
  echo "[$ARM] harness started" | tee -a "$LOG"
  while true; do
    sleep 60
    if ssh "${SSH_OPTS[@]}" "ubuntu@$IP" 'grep -q REMOTE_ARM_DONE ~/stweb/remote.log' 2>/dev/null; then
      break
    fi
    ssh "${SSH_OPTS[@]}" "ubuntu@$IP" 'cat ~/stweb/out/*_episodes.jsonl 2>/dev/null | wc -l' 2>/dev/null \
      | sed "s/^/[$ARM] episodes done: /" >> "$LOG" || true
    # Copy partial results every minute so a lost instance does not lose finished episodes.
    mkdir -p "$OUT_DIR/$ARM"
    scp "${SSH_OPTS[@]}" -q "ubuntu@$IP:stweb/out/*" "$OUT_DIR/$ARM/" 2>/dev/null || true
  done
  mkdir -p "$OUT_DIR/$ARM"
  # An arm whose setup failed has no output; keep going so its remote.log is still copied.
  scp "${SSH_OPTS[@]}" -q "ubuntu@$IP:stweb/out/*" "$OUT_DIR/$ARM/" || echo "[$ARM] no output files" | tee -a "$LOG"
  scp "${SSH_OPTS[@]}" -q "ubuntu@$IP:stweb/remote.log" "$OUT_DIR/$ARM/remote.log" || true
  ssh "${SSH_OPTS[@]}" "ubuntu@$IP" 'sudo tail -n 40 /var/log/webarena-boot.log' > "$OUT_DIR/$ARM/boot_tail.log" 2>&1 || true
  echo "[$ARM] done" | tee -a "$LOG"
}

PIDS=()
for ARM in $ARMS; do
  run_arm "$ARM" &
  PIDS+=("$!")
  sleep 5
done
RC=0
for P in "${PIDS[@]}"; do
  wait "$P" || RC=1
done
exit "$RC"
