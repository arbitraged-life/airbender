#!/usr/bin/env bash
# Trusted default-branch control plane only; proposed code runs in read-only jobs.
set -euo pipefail
: "${GH_REPO:?}" "${UPSTREAM_REPO:?}" "${TARGET_BRANCH:?}" "${GITHUB_OUTPUT:?}" "${GITHUB_STEP_SUMMARY:?}"
exec python3 "$(dirname "$0")/upstream_sync.py" propose
