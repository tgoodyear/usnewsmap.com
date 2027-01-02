#!/usr/bin/env bash
# Build the BOINC server and bridge images in Azure (ACR Tasks) into the app's shared
# registry, and write their registry digests to boinc/infra/boinc/env/<env>.json:
#
#   boinc/scripts/build-boinc-images.sh --env prod
#   # commit the settings file through a pull request, then:
#   boinc/scripts/provision-boinc.sh --env prod
#
# Nothing is built on this machine: az acr build uploads the repository and the registry builds
# and pushes it. Images are tagged with the commit and pinned by digest. The worker image
# volunteers pull is not built here: it is a public GHCR package, published by
# .github/workflows/boinc-worker.yml (ADR-0019, addendum).
#
# It builds the committed HEAD: it refuses while the working tree has uncommitted changes, so
# the tag names what was built (--allow-dirty: dev only). --what-if prints the builds and
# changes nothing. The registry comes from the stack's output, so the base resources must be
# deployed first (boinc/scripts/provision-boinc.sh with no images in the settings).
set -euo pipefail
usage() { echo "usage: boinc/scripts/build-boinc-images.sh --env <prod|dev> [--allow-dirty] [--what-if]" >&2; exit 2; }
ENV_NAME="" ALLOW_DIRTY=false WHAT_IF=false
while [ $# -gt 0 ]; do
  case $1 in
    --env) [ $# -ge 2 ] || usage; ENV_NAME=$2; shift 2 ;;
    --allow-dirty) ALLOW_DIRTY=true; shift ;;
    --what-if) WHAT_IF=true; shift ;;
    -h | --help) usage ;;
    *) echo "error: unknown argument: $1" >&2; usage ;;
  esac
done
[ -n "$ENV_NAME" ] || usage
die() { echo "error: $*" >&2; exit 1; }
cd "$(dirname "$0")/../.."
# shellcheck source=scripts/lib/boinc.sh
. scripts/lib/boinc.sh
# shellcheck source=scripts/lib/acr-build.sh
. scripts/lib/acr-build.sh
boinc_load_settings
boinc_az_check
if [ -n "$(git status --porcelain --untracked-files=normal)" ]; then
  $ALLOW_DIRTY && [ "$ENV_NAME" != prod ] || die "the working tree has uncommitted or untracked files; the images are built from it and tagged with HEAD, so commit first"
  echo "warning: building uncommitted changes (--allow-dirty)" >&2
fi
[ -f crates/usnm-boinc/Cargo.toml ] || die "no crates/usnm-boinc: the bridge image needs it"
sha=$(git rev-parse HEAD)
registry=$(jq -er .registry "$(dirname "$0")/../../infra/names/$ENV_NAME.json") || die "no registry in infra/names/$ENV_NAME.json"
server="$registry.azurecr.io/usnm-boinc-server"
bridge="$registry.azurecr.io/usnm-boinc-bridge"

if $WHAT_IF; then
  cat << PLAN
would build, in registry $registry (ACR Tasks; nothing is built here):
  usnm-boinc-base, usnm-boinc-bridge-bin   only when their key (a hash of their inputs) is new
  $server:$sha    from boinc/images/server/Containerfile, on the base image (repo context)
  $bridge:$sha    from boinc/images/bridge/Containerfile, the server image plus the binary
and write both digests to $BOINC_SETTINGS (images.server, images.bridge).
PLAN
  exit 0
fi

# digest REPOSITORY TAG: the registry digest of an image it holds.
digest() {
  local d
  d=$(baz acr repository show --name "$registry" --image "$1:$2" --query digest -o tsv) || die "no $1:$2 in $registry"
  [[ $d =~ ^sha256:[0-9a-f]{64}$ ]] || die "unexpected digest for $1:$2"
  printf '%s' "$d"
}

# have REPOSITORY TAG: true when the registry already holds REPOSITORY:TAG.
have() { baz acr repository show --name "$registry" --image "$1:$2" -o none 2> /dev/null; }

# The slow layers are keyed on their inputs and built only when that key is new:
# - usnm-boinc-base: BOINC compiled from the pinned commit plus the runtime packages, keyed on
#   images/base/Containerfile and the boinc/scripts/patch-*.py patches it applies;
# - usnm-boinc-bridge-bin: the usnm-boinc binary, keyed on the Rust sources, embedded BOINC
#   templates, .dockerignore (the context is the repository) and its Containerfile.
# Keys are git object hashes of the committed tree, so they name exactly what was built.
# The binary's key leaves out the commit on purpose: a binary that is used again keeps the
# USNM_GIT_SHA it was compiled with. That is the build its job records name (exporter_build),
# and it stays the same until an input of the binary changes.
base_inputs=(HEAD:boinc/images/base/Containerfile HEAD:boinc/scripts/patch-server-apple-gpu.py
  HEAD:boinc/scripts/patch-server-intel-proc-type.py
  HEAD:boinc/scripts/patch-server-gpu-ram-cap.py
  HEAD:boinc/scripts/patch-server-second-copy.py
  HEAD:boinc/scripts/patch-server-stage-work.py
  HEAD:boinc/scripts/test_stage_work.py
  HEAD:boinc/scripts/patch-server-feeder-guard.py HEAD:boinc/scripts/usnm-feeder-guard.h
  HEAD:boinc/scripts/test_feeder_guard.py
  HEAD:boinc/scripts/patch-server-gold-routing.py HEAD:boinc/scripts/gold-engine-routing.h
  HEAD:boinc/scripts/patch-server-upload-sync.py
  HEAD:boinc/scripts/patch-server-db-tls.py HEAD:boinc/images/base/mysql-tls.cnf
  HEAD:boinc/scripts/check-linux-wrapper.py HEAD:boinc/scripts/patch-wrapper-temporary-exit.py
  HEAD:boinc/scripts/patch-wrapper-cpu-limit.py HEAD:boinc/scripts/patch-wrapper-build-retry.py
  HEAD:boinc/scripts/patch-wrapper-suspend.py HEAD:boinc/scripts/patch-wrapper-start-retry.py
  HEAD:boinc/scripts/patch-wrapper-usage.py)
base_key=$(git rev-parse "${base_inputs[@]}" | git hash-object --stdin | cut -c1-16)
bin_inputs=(HEAD:crates HEAD:Cargo.toml HEAD:Cargo.lock HEAD:boinc/apps HEAD:boinc/apps/qwen/weights.lock HEAD:boinc/project/native-build-trust.json HEAD:boinc/project/served-ocr-workers.json HEAD:fixtures/ocr-gold/bundle-v1.lock.json HEAD:boinc/scripts/acceptance_server.py HEAD:.dockerignore HEAD:boinc/images/bridge-bin/Containerfile)
if git rev-parse -q --verify HEAD:rust-toolchain.toml > /dev/null; then bin_inputs+=(HEAD:rust-toolchain.toml); fi
bin_key=$(git rev-parse "${bin_inputs[@]}" | git hash-object --stdin | cut -c1-16)

if have usnm-boinc-base "$base_key"; then
  echo "usnm-boinc-base:$base_key is in $registry; not rebuilding BOINC"
else
  echo "building usnm-boinc-base:$base_key in $registry (BOINC from source: about 20 minutes)"
  acr_build_verified baz_build "$registry" "usnm-boinc-base:$base_key" 7200 --platform linux/amd64 \
    --file boinc/images/base/Containerfile . ||
    die "the base image build failed"
fi
base_image="$registry.azurecr.io/usnm-boinc-base@$(digest usnm-boinc-base "$base_key")"

if have usnm-boinc-bridge-bin "$bin_key"; then
  echo "usnm-boinc-bridge-bin:$bin_key is in $registry; not recompiling usnm-boinc"
else
  echo "building usnm-boinc-bridge-bin:$bin_key in $registry (release build: about 10 minutes)"
  acr_build_verified baz_build "$registry" "usnm-boinc-bridge-bin:$bin_key" 7200 --platform linux/amd64 \
    --build-arg "USNM_GIT_SHA=$sha" --file boinc/images/bridge-bin/Containerfile . ||
    die "the bridge binary build failed"
fi
bin_image="$registry.azurecr.io/usnm-boinc-bridge-bin@$(digest usnm-boinc-bridge-bin "$bin_key")"

echo "building usnm-boinc-server:$sha in $registry"
acr_build_verified baz_build "$registry" "usnm-boinc-server:$sha" 1800 --platform linux/amd64 \
  --build-arg "BASE_IMAGE=$base_image" --file boinc/images/server/Containerfile . ||
  die "the server image build failed"
server_image="$server@$(digest usnm-boinc-server "$sha")"
echo "server image $server_image"

echo "building usnm-boinc-bridge:$sha in $registry"
acr_build_verified baz_build "$registry" "usnm-boinc-bridge:$sha" 1800 --platform linux/amd64 \
  --build-arg "SERVER_IMAGE=$server_image" --build-arg "BIN_IMAGE=$bin_image" \
  --file boinc/images/bridge/Containerfile . ||
  die "the bridge image build failed"
bridge_image="$bridge@$(digest usnm-boinc-bridge "$sha")"
echo "bridge image $bridge_image"

work=$(boinc_workdir)
trap 'rm -rf "$work"' EXIT
tmp="$work/settings.json"
jq --indent 2 --arg s "$server_image" --arg b "$bridge_image" '.images.server = $s | .images.bridge = $b | if .images | has("web") then .images.web = $b else . end' \
  "$BOINC_SETTINGS" > "$tmp" && mv "$tmp" "$BOINC_SETTINGS"
echo "wrote both digests to $BOINC_SETTINGS; commit it, then run boinc/scripts/provision-boinc.sh --env $ENV_NAME"
