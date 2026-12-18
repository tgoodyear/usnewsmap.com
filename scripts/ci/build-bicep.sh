#!/usr/bin/env bash
set -euo pipefail
script_dir=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
"$script_dir/check-bicep-version.sh"

# Four at a time, as in lint-bicep.sh. xargs exits non-zero if any template fails to build.
git ls-files -z -- '*.bicep' | xargs -0 -n 1 -P 4 sh -c 'bicep build "$1" --stdout > /dev/null' build-bicep
