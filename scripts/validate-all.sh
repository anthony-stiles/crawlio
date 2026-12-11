#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."

PIP_AUDIT_VERSION="2.10.1"
PIP_AUDIT_RESOLUTION_CUTOFF="2026-12-09T00:00:00Z"
SYNTH_OUTPUT_DIRECTORY="cdk.out/validate-all-synth"

run_step() {
    local step_name="$1"
    shift
    echo
    echo "==> ${step_name}"
    "$@"
}

synthesize_offline() {
    local synth_status=0
    (cd src/iac && npx cdk synth --quiet --output "${SYNTH_OUTPUT_DIRECTORY}") || synth_status=$?
    rm -rf "src/iac/${SYNTH_OUTPUT_DIRECTORY}"
    return "${synth_status}"
}

audit_locked_python_requirements() {
    uv export --locked --all-groups --no-emit-workspace --no-header --no-annotate \
        | uvx --exclude-newer "${PIP_AUDIT_RESOLUTION_CUTOFF}" "pip-audit==${PIP_AUDIT_VERSION}" \
            --strict --disable-pip --requirement /dev/stdin
}

run_step "TypeScript build" npm run build
run_step "TypeScript typecheck" npm run typecheck
run_step "TypeScript lint" npm run lint
run_step "TypeScript tests" npm test
run_step "Offline CDK synth" synthesize_offline
run_step "Bundle size and build paths (local uv)" npm run check:bundle --workspace src/iac
run_step "Docker bundle integrity and size" npm run test:docker --workspace src/iac
run_step "Python format check" uv run --locked ruff format --check
run_step "Python lint" uv run --locked ruff check
run_step "Python strict typing" uv run --locked mypy
run_step "Python tests with coverage floor" uv run --locked pytest
run_step "npm audit (high and above)" npm audit --audit-level=high
run_step "pip-audit over locked requirements" audit_locked_python_requirements

echo
echo "validate-all: every gate passed"
