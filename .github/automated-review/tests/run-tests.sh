#!/usr/bin/env bash
# Runs the automated-review and sweep scenarios (fake gh, fake curl; no network).
# Optional args: a workflows dir and a caller-templates dir to test instead of
# this checkout's, e.g. main's copy to show the tests are RED there.
# Needs: bash, python3 with PyYAML, jq.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
exec python3 "$here/test_cases.py" "$@"
