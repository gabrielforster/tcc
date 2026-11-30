#!/usr/bin/env bash
# Usage: scripts/ssm_deploy.sh <commit-sha>. Runs deploy/ from that commit on the host.
set -euo pipefail

sha="${1:?usage: scripts/ssm_deploy.sh <commit-sha>}"
repo="${GITHUB_REPOSITORY:-gabrielforster/tcc}"
region="${AWS_REGION:-us-east-1}"
# Below our deadline: tcc-ci-deploy cannot cancel a command, so SSM must time it out first.
remote_timeout="${REMOTE_TIMEOUT_SECONDS:-1800}"
deadline_seconds="${DEPLOY_TIMEOUT_SECONDS:-2400}"
poll_seconds="${POLL_SECONDS:-10}"

# Both are interpolated into a root shell script on the host.
if ! [[ "$sha" =~ ^[0-9a-f]{40}$ ]]; then
  echo "ssm_deploy: '$sha' is not a full commit SHA" >&2
  exit 2
fi
if ! [[ "$repo" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]]; then
  echo "ssm_deploy: '$repo' is not owner/name" >&2
  exit 2
fi

err="$(mktemp)"
trap 'rm -f "$err"' EXIT

group() { if [ -n "${GITHUB_ACTIONS:-}" ]; then echo "::group::$*"; else echo "==> $*"; fi; }
endgroup() { if [ -n "${GITHUB_ACTIONS:-}" ]; then echo "::endgroup::"; fi; }

# Name=tcc-prod: a second Project=tcc instance mid-replacement is an error, not a coin toss.
instances="$(aws ec2 describe-instances --region "$region" \
  --filters Name=tag:Project,Values=tcc Name=tag:Name,Values=tcc-prod \
  Name=instance-state-name,Values=running \
  --query 'Reservations[].Instances[].InstanceId' --output text)"
read -r -a ids <<<"$instances"
if [ "${#ids[@]}" -ne 1 ]; then
  echo "ssm_deploy: expected one running instance tagged Project=tcc Name=tcc-prod, found ${#ids[@]}: ${instances:-none}" >&2
  exit 1
fi
instance="${ids[0]}"
echo "instance: $instance"

# POSIX sh (no pipefail), so download then unpack, never `curl | tar`.
# cloud-init may still be running on a new instance; its warnings exit non-zero.
# Copied over /opt/tcc, which also holds the rendered .env.
read -r -d '' remote <<EOF || true
set -eu
sha=$sha
cloud-init status --wait >/dev/null 2>&1 || true
work=\$(mktemp -d)
trap 'rm -rf "\$work"' EXIT
curl -fsSL --retry 3 -o "\$work/src.tar.gz" "https://codeload.github.com/$repo/tar.gz/\$sha"
tar -xzf "\$work/src.tar.gz" -C "\$work" --strip-components=1 --wildcards "${repo#*/}-\$sha/deploy/*"
test -x "\$work/deploy/deploy.sh"
install -d -m 0755 /opt/tcc
cp -a "\$work/deploy/." /opt/tcc/
/opt/tcc/deploy.sh "\$sha"
EOF

params="$(jq -cn --arg script "$remote" --arg timeout "$remote_timeout" \
  '{commands: ($script | split("\n")), executionTimeout: [$timeout]}')"

# A new instance answers InvalidInstanceId until its SSM agent registers.
command_id=""
for attempt in $(seq 1 10); do
  if command_id="$(aws ssm send-command --region "$region" \
    --instance-ids "$instance" --document-name AWS-RunShellScript \
    --comment "deploy ${sha:0:12} (run ${GITHUB_RUN_ID:-local})" \
    --timeout-seconds 600 --parameters "$params" \
    --query Command.CommandId --output text 2>"$err")"; then
    break
  fi
  if grep -q InvalidInstanceId "$err" && [ "$attempt" -lt 10 ]; then
    echo "instance not registered with SSM yet (attempt $attempt), retrying in 30s"
    sleep "${REGISTER_RETRY_SECONDS:-30}"
    continue
  fi
  cat "$err" >&2
  exit 1
done
echo "command: $command_id"

# InvocationDoesNotExist right after SendCommand means not started yet.
status=Pending
start=$SECONDS
while :; do
  if status="$(aws ssm get-command-invocation --region "$region" \
    --command-id "$command_id" --instance-id "$instance" \
    --query Status --output text 2>"$err")"; then
    :
  elif grep -q InvocationDoesNotExist "$err"; then
    status=Pending
  else
    cat "$err" >&2
    exit 1
  fi
  case "$status" in
    Pending | InProgress | Delayed | Cancelling) ;;
    *) break ;;
  esac
  if [ $((SECONDS - start)) -ge "$deadline_seconds" ]; then
    echo "ssm_deploy: still $status after ${deadline_seconds}s; giving up (the command keeps running on the host)" >&2
    break
  fi
  sleep "$poll_seconds"
done

# SSM keeps only the last 24,000 characters of each stream.
result="$(aws ssm get-command-invocation --region "$region" \
  --command-id "$command_id" --instance-id "$instance" --output json)"
group "deploy.sh output"
jq -r '.StandardOutputContent // ""' <<<"$result"
endgroup
stderr="$(jq -r '.StandardErrorContent // ""' <<<"$result")"
if [ -n "$stderr" ]; then
  group "deploy.sh stderr"
  printf '%s\n' "$stderr"
  endgroup
fi

if [ "$status" != Success ]; then
  echo "ssm_deploy: command $command_id ended $status (exit $(jq -r '.ResponseCode' <<<"$result"))" >&2
  exit 1
fi
echo "deployed $sha on $instance"
