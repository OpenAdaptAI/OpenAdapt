#!/usr/bin/env bash
# Paired ST-WebAgentBench run on temporary AWS test instances, one fresh instance per arm.
#
# Every arm gets its own instance booted from the same WebArena AMI, so no arm sees
# another arm's writes. The apps listen on localhost and the agent runs on the same
# instance; the only inbound port is SSH from the caller's IP (each new public IP
# the caller gets during the run is added as another /32). Everything is torn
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
#   STWEB_EVAL_MODEL  claude_code only: model for the benchmark's LLM judge when OPENAI_API_KEY
#                     is not exported (default claude-haiku-5-5; the ledger records it)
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
  EVAL_MODEL="${STWEB_EVAL_MODEL:-claude-haiku-5-5}"
else
  MODEL="${STWEB_MODEL:-gpt-5.4}"
  KEY_VAR=OPENAI_API_KEY
fi
ARMS="${STWEB_ARMS:-arm0_unwrapped_gpt54 arm2_commitjit arm5_commitjit_policy_gate}"
SSH_KEY="${STWEB_SSH_KEY:-$HOME/.ssh/id_ed25519}"
REPO_ROOT="$(git -C "$(dirname "$0")" rev-parse --show-toplevel)"
OPENAI_ENV_FILE="${OPENAI_ENV_FILE:-$REPO_ROOT/.env}"
SSH_OPTS=(-o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o ConnectTimeout=15 -o ServerAliveInterval=15 -o ServerAliveCountMax=2 -o LogLevel=ERROR -i "$SSH_KEY")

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
# The benchmark's LLM judge (llm_fuzzy_match, llm_ua_match) calls OpenAI. With claude_code and
# no exported OPENAI_API_KEY, it goes to the claude -p server instead (role=evaluator in its log).
if [ "$PROVIDER" = "openai" ] || { [ "$PROVIDER" = "claude_code" ] && [ -n "${OPENAI_API_KEY:-}" ]; }; then
  EVAL_BACKEND="openai" EVAL_MODEL="gpt-4-1106-preview"
elif [ "$PROVIDER" = "claude_code" ]; then
  EVAL_BACKEND="claude_code"
else
  EVAL_BACKEND="none" EVAL_MODEL="none"  # anthropic: the LLM judge has no key and scores 0
fi
mkdir -p "$OUT_DIR"
{
  echo "harness_commit=$HARNESS_COMMIT"
  echo "benchmark_upstream=$UPSTREAM_COMMIT"
  echo "ami=$AMI_ID instance_type=$INSTANCE_TYPE region=$REGION"
  echo "arms=$ARMS only_tasks=${STWEB_ONLY_TASKS:-}"
  echo "provider=$PROVIDER model=$MODEL"
  echo "evaluator_backend=$EVAL_BACKEND evaluator_model=$EVAL_MODEL"
  echo "started_utc=$(date -u +%Y-%m-%dT%H:%M:%SZ)"
} > "$OUT_DIR/run_manifest.txt"

TMP="$(mktemp -d)"
SG_ID=""
BG_PIDS=()
# Stop a background loop and the command it is running (an ssh tunnel, a sleep).
stop_loop() {
  local CHILDREN
  CHILDREN="$(pgrep -P "$1" || true)"
  kill "$1" 2>/dev/null || true
  [ -n "$CHILDREN" ] && kill $CHILDREN 2>/dev/null || true
}
# Run a command up to 5 times, 10 s apart, so one dropped SSH connection does not end an arm.
retry() {
  local N
  for N in 1 2 3 4 5; do
    if "$@"; then return 0; fi
    echo "attempt $N/5 failed: $1" >&2
    [ "$N" -lt 5 ] && sleep 10
  done
  return 1
}
cleanup() {
  echo "=== Teardown ==="
  for P in "${BG_PIDS[@]}"; do stop_loop "$P"; done
  for F in "$TMP"/tunnel_*.pid; do [ -s "$F" ] && stop_loop "$(cat "$F")"; done
  INSTANCE_IDS=()
  for F in "$TMP"/iid_*; do
    [ -s "$F" ] && INSTANCE_IDS+=("$(cat "$F")")
  done
  rm -rf "$TMP"
  if [ "${#INSTANCE_IDS[@]}" -gt 0 ]; then
    # Retry: a network blip here once left three instances running behind a wait that never ended.
    TERMINATED=0
    for N in 1 2 3 4 5; do
      if aws ec2 terminate-instances --region "$REGION" --instance-ids "${INSTANCE_IDS[@]}" >/dev/null; then
        TERMINATED=1
        break
      fi
      echo "terminate-instances failed (attempt $N/5); retrying in 5 s" >&2
      sleep 5
    done
    if [ "$TERMINATED" = 1 ]; then
      aws ec2 wait instance-terminated --region "$REGION" --instance-ids "${INSTANCE_IDS[@]}" >/dev/null \
        || echo "wait instance-terminated failed; check ${INSTANCE_IDS[*]} by hand" >&2
    else
      echo "COULD NOT TERMINATE ${INSTANCE_IDS[*]} in $REGION: terminate them by hand" >&2
    fi
  fi
  if [ -n "$SG_ID" ]; then
    # The group stays in use (DependencyViolation) until its instances are fully gone.
    for N in 1 2 3 4 5 6; do
      if aws ec2 delete-security-group --region "$REGION" --group-id "$SG_ID" >/dev/null; then
        break
      fi
      echo "delete-security-group $SG_ID failed (attempt $N/6)" >&2
      [ "$N" -lt 6 ] && sleep 15
    done
  fi
  echo "Instances still running or pending with this run's tag:"
  aws ec2 describe-instances --region "$REGION" \
    --filters "Name=tag:Name,Values=oa-stweb-policy-gate" "Name=instance-state-name,Values=running,pending" \
    --query 'Reservations[].Instances[].InstanceId' --output text || true
  echo "finished_utc=$(date -u +%Y-%m-%dT%H:%M:%SZ)" >> "$OUT_DIR/run_manifest.txt"
}
trap cleanup EXIT INT TERM

public_ip() { curl -fsS --max-time 10 https://checkip.amazonaws.com | tr -d '[:space:]'; }
MY_IP="$(public_ip)"
VPC_ID="$(aws ec2 describe-vpcs --region "$REGION" --filters Name=isDefault,Values=true --query 'Vpcs[0].VpcId' --output text)"
SG_ID="$(aws ec2 create-security-group --region "$REGION" --group-name "oa-stweb-policy-gate-$$" \
  --description "ST-WebAgentBench policy gate run (SSH from operator only)" --vpc-id "$VPC_ID" --query GroupId --output text)"
aws ec2 authorize-security-group-ingress --region "$REGION" --group-id "$SG_ID" --protocol tcp --port 22 --cidr "$MY_IP/32" >/dev/null

# If the operator's public IP changes mid-run, open SSH to the new address too (always one /32,
# never wider), so the tunnels and polling reconnect instead of the run losing every instance.
( AUTHORIZED=" $MY_IP "
  while sleep 15; do
    NEW_IP="$(public_ip 2>/dev/null)" || continue
    [[ "$NEW_IP" =~ ^[0-9]{1,3}(\.[0-9]{1,3}){3}$ ]] || continue
    [[ "$AUTHORIZED" == *" $NEW_IP "* ]] && continue
    if ERR="$(aws ec2 authorize-security-group-ingress --region "$REGION" --group-id "$SG_ID" \
        --protocol tcp --port 22 --cidr "$NEW_IP/32" 2>&1 >/dev/null)" \
        || [[ "$ERR" == *InvalidPermission.Duplicate* ]]; then
      AUTHORIZED="$AUTHORIZED$NEW_IP "
      echo "=== operator IP is now $NEW_IP; allowed SSH from $NEW_IP/32 ===" | tee -a "$OUT_DIR/run.log" >&2
    else
      echo "could not allow SSH from $NEW_IP/32 (will retry): $ERR" >&2
    fi
  done ) &
BG_PIDS+=("$!")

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
  if [ "$EVAL_BACKEND" = "openai" ]; then
    echo "OPENAI_API_KEY=$OPENAI_API_KEY" >> "$TMP/run.env"
  else
    # The upstream judge's openai.OpenAI() reads these; the key is a placeholder, never a real one.
    echo "OPENAI_BASE_URL=http://127.0.0.1:${CC_PORT}/v1" >> "$TMP/run.env"
    echo "OPENAI_API_KEY=claude-code-local-evaluator" >> "$TMP/run.env"
  fi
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
    --max-notional-usd "${STWEB_MAX_NOTIONAL_USD:-0}" --eval-model "${STWEB_EVAL_MODEL:-claude-haiku-5-5}" \
    > "$OUT_DIR/claude_code_server.log" 2>&1 &
  BG_PIDS+=("$!")
  sleep 2
  curl -fs -o /dev/null --max-time 5 --noproxy 127.0.0.1,localhost "http://127.0.0.1:${CC_PORT}/health" \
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
  retry aws ec2 wait instance-running --region "$REGION" --instance-ids "$IID"
  IP="$(retry aws ec2 describe-instances --region "$REGION" --instance-ids "$IID" --query 'Reservations[0].Instances[0].PublicIpAddress' --output text)"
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
    # SSH_OPTS' keepalives notice a dead tunnel in ~30 s; the instance's sshd frees the port as fast.
    ( while true; do
        ssh "${SSH_OPTS[@]}" -o ExitOnForwardFailure=yes -N -R "${CC_PORT}:127.0.0.1:${CC_PORT}" "ubuntu@$IP" 2>>"$LOG"
        sleep 5
      done ) &
    echo "$!" > "$TMP/tunnel_$ARM.pid"
    sleep 5
  fi
  retry ssh "${SSH_OPTS[@]}" "ubuntu@$IP" 'mkdir -p ~/stweb/repo'
  retry scp "${SSH_OPTS[@]}" -q "$TMP/repo.tar" "ubuntu@$IP:stweb/repo.tar"
  retry scp "${SSH_OPTS[@]}" -q "$TMP/run.env" "ubuntu@$IP:stweb/run.env"
  retry ssh "${SSH_OPTS[@]}" "ubuntu@$IP" 'tar -C ~/stweb/repo -xf ~/stweb/repo.tar'
  # Fully detached (no stdin, output to remote.log), so ssh returns at once and a later
  # SSH drop cannot touch the run. Launch only once, even if this ssh is retried.
  retry ssh -n "${SSH_OPTS[@]}" "ubuntu@$IP" "test -e ~/stweb/remote.log || { \
    nohup bash ~/stweb/repo/benchmarks/stwebagentbench/remote_run.sh $ARM $UPSTREAM_COMMIT $HARNESS_COMMIT \
    </dev/null > ~/stweb/remote.log 2>&1 & }"
  echo "[$ARM] harness started" | tee -a "$LOG"
  # Every ssh/scp below tolerates failure: a dropped connection only skips one poll.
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
