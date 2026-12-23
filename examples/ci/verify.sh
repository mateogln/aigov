#!/usr/bin/env bash
# Run this script from a TRUSTED checkout on a CI runner, not from candidate PR code.
set -euo pipefail
: "${AIGOV_TRUSTED_DIR:?Absolute path to approved aigov release}"
: "${AIGOV_TEAM:?Absolute path to approved central policy.json}"
: "${AIGOV_REPO:?Absolute path to candidate checkout}"
: "${AIGOV_BASE_SHA:?Trusted base SHA supplied by CI}"
: "${AIGOV_HEAD_SHA:?Candidate commit SHA supplied by CI}"
export PYTHONPATH="$AIGOV_TRUSTED_DIR/src"
python3 -m aigov verify --ci --repo "$AIGOV_REPO" --team "$AIGOV_TEAM" \
  --ref "$AIGOV_HEAD_SHA" --base "$AIGOV_BASE_SHA"
# For central command gates, add --execute-checks ONLY in a disposable isolated runner.
# Run native lint/test/build/architecture jobs as separate required checks, according to team policy.
