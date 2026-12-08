#!/usr/bin/env bash
# Usage: /opt/tcc/deploy.sh <image-tag>. Run as root by the SSM command CI sends.
# Migrations only add, so rolling back to an older tag is safe.
set -euo pipefail

tag="${1:?usage: deploy.sh <image-tag>}"
cd "$(dirname "$0")"

prefix="${SSM_PREFIX:-/tcc/prod/}"
region="${AWS_REGION:-us-east-1}"
data_dir="${DATA_DIR:-/srv/tcc/data}"

log() { printf '\n==> %s\n' "$*"; }

# Rendered to a temp file so a failed render keeps the last good .env.
render_env() {
  local tmp
  tmp="$(mktemp .env.XXXXXX)"
  chmod 600 "$tmp"
  aws ssm get-parameters-by-path \
    --region "$region" --path "$prefix" --recursive --with-decryption \
    --query 'Parameters[].{Name:Name,Value:Value}' --output json |
    python3 -c '
import json, re, sys

prefix = sys.argv[1]
# The Terraform placeholder: optional keys are skipped, required ones stop the deploy.
PLACEHOLDER = "placeholder-set-me-with-aws-ssm-put-parameter"
OPTIONAL = {"ANTHROPIC_API_KEY", "LLM_API_KEY"}
lines = []
for item in sorted(json.load(sys.stdin), key=lambda p: p["Name"]):
    full, value = item["Name"], item["Value"]
    name = full[len(prefix):]
    if not re.fullmatch(r"[A-Z_][A-Z0-9_]*", name):
        sys.exit(f"refusing parameter {full!r}: not an env var name")
    if value == PLACEHOLDER:
        if name not in OPTIONAL:
            sys.exit(f"{full} still holds the Terraform placeholder: set it first")
        print(f"skipping {name}: not set", file=sys.stderr)
        continue
    # Compose reads single quotes literally but has no escape for a quote inside them.
    if "\x27" in value or "\n" in value:
        sys.exit(f"refusing {name}: a quote or a newline cannot be written to .env safely")
    lines.append(f"{name}=\x27{value}\x27")
if not lines:
    sys.exit(f"no parameters under {prefix}: refusing to write an empty .env")
print("\n".join(lines))
' "$prefix" >"$tmp" || { rm -f "$tmp"; exit 1; }
  mv "$tmp" .env
  echo "$(wc -l <.env) variables from ${prefix}"
}

compose() {
  IMAGE_TAG="$tag" DATA_DIR="$data_dir" \
    docker compose --project-name tcc-prod --env-file .env -f compose.prod.yml "$@"
}

log "rendering .env from SSM ${prefix}"
render_env

# The chat falls back to quoting the retrieved passages when the provider has no key: say so.
if grep -q "^LLM_PROVIDER='openai'" .env; then
  echo "chat LLM: openai-compatible, $(grep '^LLM_MODEL=' .env || echo 'default model')"
elif grep -q '^ANTHROPIC_API_KEY=' .env; then
  echo "chat LLM: anthropic, $(grep '^LLM_MODEL=' .env || echo 'default model')"
else
  echo "WARNING: no ANTHROPIC_API_KEY in SSM: the chat will quote the retrieved passages" >&2
fi

# Docker would create missing bind-mount sources as root; Caddy is UID 10002.
install -d -m 0700 -o 10002 -g 10002 "$data_dir/caddy"
install -d -m 0700 "$data_dir/postgres"
install -d -m 0700 "$data_dir/lgtm"

# Each deploy pulls a new SHA tag, and a tagged image is never dangling, so `prune -f` left
# every old build on the root disk until a pull ran out of space. `-a` drops all images no
# container uses; the running stack keeps its own, and a rollback pulls its tag again.
log "freeing disk"
docker image prune -af >/dev/null
docker builder prune -f >/dev/null
df -h / | tail -n 1

log "pulling ghcr.io/gabrielforster/tcc:${tag}"
compose pull --ignore-buildable --quiet
compose build --quiet caddy

log "migrating and seeding"
compose run --rm migrate

# The API serves the published models from S3 and never trains them. A fresh bucket has none,
# so the first deploy builds them from the seeded synthetic data (minutes, once).
# DIR_DOCS: the model reports are written there, and /app/docs is not the app user's.
log "models"
has_models='from collection.api.app import TASKS, load_published as l; raise SystemExit(set(l().bundles) < set(TASKS))'
if compose run --rm --no-deps -T migrate python -c "$has_models"; then
  echo "both models are published"
else
  echo "no published models: running the pipeline and training"
  compose run --rm -T -e COLLECTION_TENANT=desenvolvimento -e DIR_DOCS=/tmp/docs migrate \
    sh -c 'collection pipeline && collection train'
  # A running API loaded "no models" at startup and does not look again; `up` starts it anew.
  compose stop api
fi

log "starting the stack"
compose up -d --remove-orphans --wait --wait-timeout 600

# `--wait` proves health; this proves the healthy API is the requested build.
serving="$(compose exec -T api python -c \
  "import json, urllib.request; print(json.load(urllib.request.urlopen('http://127.0.0.1:8000/health'))['version'])")"
if [ "$tag" != "latest" ] && [ "$serving" != "$tag" ]; then
  echo "deploy.sh: asked for ${tag}, the API reports ${serving}" >&2
  exit 1
fi
log "serving ${serving}"

# Grafana reads its admin password only on first start and has no user provisioning.
log "grafana accounts"
# stdin, not a mount: a single-file bind mount keeps the old file after unpacking.
compose exec -T lgtm bash -s <lgtm/grafana-accounts.sh

# The images the previous stack ran on are unused now.
docker image prune -af >/dev/null
