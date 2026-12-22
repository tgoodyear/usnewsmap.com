#!/usr/bin/env bash
# Lint every template; any warning fails.
set -euo pipefail
script_dir=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
"$script_dir/check-bicep-version.sh"
# The parameter file reads the environment's settings; lint it as a sample
# one. dev, not ci: environment names are a closed list and ci is a
# function word (ADR-0017).
export AZURE_ENV_NAME=${AZURE_ENV_NAME:-dev}
# A sample VNet block from RFC 5737's documentation range: an environment's
# real one is a private setting, never committed.
export USNM_VNET_ADDRESS_PREFIX=${USNM_VNET_ADDRESS_PREFIX:-192.0.2.0/24}
# Four at a time: each run starts the compiler afresh, and one after another the templates took
# two to three minutes. A template that fails without a message fails the check too.
status=0
out=$(
  {
    git ls-files -z -- '*.bicep'
    printf '%s\0' infra/main.bicepparam infra/policy-exemptions.bicepparam infra/names/*.bicepparam
  } | xargs -0 -n 1 -P 4 bicep lint 2>&1
) || status=$?
echo "$out"
test "$status" -eq 0
test -z "$out"
