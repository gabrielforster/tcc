#!/usr/bin/env bash
# Static and security analysis; CI runs one check per job, `make analyze` runs them all.
#
#   scripts/analyze.sh [ruff|semgrep|gitleaks|pip-audit|trivy|zizmor|trivy-image]
#   GITLEAKS_LOG_OPTS="base..head" scripts/analyze.sh gitleaks
#   TRIVY_IMAGE_REF=ghcr.io/gabrielforster/tcc:<sha> scripts/analyze.sh trivy-image
set -euo pipefail

SEMGREP_VERSION=1.185.0
PIP_AUDIT_VERSION=2.10.1
ZIZMOR_VERSION=1.32.0
GITLEAKS_IMAGE=ghcr.io/gitleaks/gitleaks:v8.30.1@sha256:c00b6bd0aeb3071cbcb79009cb16a60dd9e0a7c60e2be9ab65d25e6bc8abbb7f
# ghcr.io: not subject to Docker Hub pull limits.
TRIVY_IMAGE=ghcr.io/aquasecurity/trivy:0.76.2@sha256:8f6bb947dbc528902e11f2f5be52f7b519f6a39d5d148f41166f2040499768fb

root="$(cd "$(dirname "$0")/.." && pwd)"
out="$root/analysis"
mkdir -p "$out"
cd "$root"

gate() { python3 "$root/scripts/sarif_gate.py" "$@"; }

# `run_x || failed+=(x)` suspends `set -e` inside the function, hence `|| return 1`.
# Old reports are deleted first so a crashed scanner cannot pass on a stale SARIF.

run_ruff() {
  # SARIF for code scanning; the second, plain run is the gate.
  rm -f "$out/ruff.sarif"
  uv run --frozen --only-group dev ruff check src tests \
    --output-format sarif --output-file "$out/ruff.sarif" --exit-zero || return 1
  uv run --frozen --only-group dev ruff check src tests || return 1
}

run_semgrep() {
  rm -f "$out/semgrep.sarif"
  uvx "semgrep==$SEMGREP_VERSION" scan --metrics off --quiet --disable-version-check \
    --config p/python --config p/owasp-top-ten --config p/secrets \
    --sarif-output "$out/semgrep.sarif" || return 1
  gate semgrep "$out/semgrep.sarif" || return 1
}

run_gitleaks() {
  # In a worktree `.git` points into the main checkout, so mount that path too.
  rm -f "$out/gitleaks.sarif"
  local common
  common="$(cd "$(git rev-parse --git-common-dir)" && pwd)" || return 1
  local args=(git /repo --no-banner --redact --report-format sarif --report-path /out/gitleaks.sarif)
  if [ -n "${GITLEAKS_LOG_OPTS:-}" ]; then
    args+=(--log-opts "$GITLEAKS_LOG_OPTS")
  fi
  # gitleaks has no severity: every leak fails.
  docker run --rm --user "$(id -u):$(id -g)" \
    -v "$root:/repo:ro" -v "$common:$common:ro" -v "$out:/out" \
    "$GITLEAKS_IMAGE" "${args[@]}" || return 1
}

run_pip_audit() {
  # PyPI advisories mostly lack severity, so any known vulnerability fails.
  rm -f "$out/requirements.txt"
  uv export --frozen --all-extras --no-emit-project --quiet -o "$out/requirements.txt" ||
    return 1
  uvx "pip-audit==$PIP_AUDIT_VERSION" --disable-pip --require-hashes --progress-spinner off \
    -r "$out/requirements.txt" || return 1
}

run_trivy() {
  rm -f "$out/trivy.sarif"
  local cache="${TRIVY_CACHE_DIR:-$HOME/.cache/trivy}"
  mkdir -p "$cache" || return 1
  docker run --rm --user "$(id -u):$(id -g)" \
    -v "$root:/repo:ro" -v "$cache:/cache" -v "$out:/out" \
    "$TRIVY_IMAGE" fs /repo --cache-dir /cache --quiet \
    --scanners vuln,misconfig --skip-dirs /repo/.venv --skip-dirs /repo/analysis \
    --format sarif --output /out/trivy.sarif || return 1
  gate trivy "$out/trivy.sarif" || return 1
}

run_trivy_image() {
  # --ignore-unfixed: an unpatched Debian CVE would otherwise block every deploy.
  rm -f "$out/trivy-image.sarif"
  if [ -z "${TRIVY_IMAGE_REF:-}" ]; then
    echo "trivy-image: set TRIVY_IMAGE_REF to the image to scan" >&2
    return 1
  fi
  local cache="${TRIVY_CACHE_DIR:-$HOME/.cache/trivy}" sock=/var/run/docker.sock
  mkdir -p "$cache" || return 1
  docker run --rm --user "$(id -u):$(id -g)" --group-add "$(stat -c %g "$sock")" \
    -v "$sock:$sock" -v "$cache:/cache" -v "$out:/out" \
    "$TRIVY_IMAGE" image "$TRIVY_IMAGE_REF" --cache-dir /cache --quiet \
    --scanners vuln --ignore-unfixed \
    --format sarif --output /out/trivy-image.sarif || return 1
  gate trivy-image "$out/trivy-image.sarif" || return 1
}

run_zizmor() {
  # zizmor exits non-zero on any finding; the gate decides, and refuses an empty report.
  rm -f "$out/zizmor.sarif"
  uvx "zizmor==$ZIZMOR_VERSION" --offline --format sarif .github/workflows \
    >"$out/zizmor.sarif" || true
  gate zizmor "$out/zizmor.sarif" || return 1
}

checks=("$@")
if [ ${#checks[@]} -eq 0 ]; then
  checks=(ruff semgrep gitleaks pip-audit trivy zizmor)
fi

failed=()
for check in "${checks[@]}"; do
  if [ -n "${GITHUB_ACTIONS:-}" ]; then echo "::group::$check"; fi
  case "$check" in
    ruff | semgrep | gitleaks | trivy | zizmor) "run_$check" || failed+=("$check") ;;
    pip-audit) run_pip_audit || failed+=("$check") ;;
    trivy-image) run_trivy_image || failed+=("$check") ;;
    *)
      echo "unknown check: $check" >&2
      exit 2
      ;;
  esac
  if [ -n "${GITHUB_ACTIONS:-}" ]; then echo "::endgroup::"; fi
done

if [ ${#failed[@]} -gt 0 ]; then
  echo "analysis failed: ${failed[*]}" >&2
  exit 1
fi
echo "analysis passed: ${checks[*]}"
