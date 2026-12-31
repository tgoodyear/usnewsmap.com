#!/usr/bin/env bash
# Build, stage, sign and publish one BOINC app version on the live server, in one command:
#
#   boinc/scripts/boinc-app-release.sh --env prod --app usnm_ocr --version 1.0 --signing-host HOST --what-if
#   boinc/scripts/boinc-app-release.sh --env prod --app usnm_ocr --version 1.0 --signing-host HOST
#
# usnm_surya (#516) and usnm_qwen (#522) have their own worker images and two plan classes, one per version:
#   boinc/scripts/boinc-app-release.sh --env prod --app usnm_surya --version 1.0 --plan-class docker_mt \
#     --worker-image ghcr.io/tgoodyear/usnm-boinc-worker@sha256:... --signing-host HOST
#   boinc/scripts/boinc-app-release.sh --env prod --app usnm_qwen --version 1.0 --plan-class docker_nvidia_cuda_8b \
#     --worker-image ghcr.io/tgoodyear/usnm-boinc-worker@sha256:... --signing-host HOST
#
# The native OCR apps (docs/boinc/apps/native-ocr.md, #1418) release the build directory that
# .github/workflows/boinc-ocr-native.yml uploads, checked against the container worker's engine
# and models first (boinc/scripts/check-native-ocr-build.py):
#   boinc/scripts/boinc-app-release.sh --env prod --app usnm_gold_native --version 1.0 --kind native \
#     --build-dir build --signing-host HOST
#
# Steps (docs/boinc/apps/app-release.md):
# 1. Worker image. Volunteers pull it from the public GHCR package named, by digest, in
#    images.worker of boinc/infra/boinc/env/<env>.json; .github/workflows/boinc-worker.yml
#    publishes it. This checks that an anonymous pull of that digest works. With images.worker
#    empty it builds the worker in ACR Tasks instead (a build check, cached by input key; ACR
#    has no anonymous pull, so volunteers can't use that copy) and stops.
# 2. Stage. On the signing host, boinc/scripts/install.py runs inside the server image with
#    --network=none and writes the version directory (wrapper, job.toml, a Dockerfile pinned to
#    the worker digest, version.xml).
# 3. Sign. On the signing host, BOINC's sign_executable runs in the server image with
#    --network=none, with the private key mounted read-only. Only the .sig files come back.
#    The key's dataset is passphrase-locked; when it is locked this stops and says how to
#    unlock it. It never unlocks it.
# 4. Publish. ACR Tasks bakes the version directory (staged again from the same inputs, every
#    signature checked against the public key) into usnm-boinc-appver:<app>-<version>;
#    provision-boinc.sh --publish-image deploys the publish job with it, and the job copies the
#    version onto the share and verifies registration. The digest is then written to
#    images.appver in the settings, to commit: the stack keeps the job on it from then on.
#    With "server": "onprem" in the settings (docs/boinc/server/onprem.md, #961), the on-prem BOINC
#    container builds the same image with podman, on the server image it runs, and its step
#    runner (boinc/scripts/onprem-step.sh --target publish) publishes it. Nothing is pushed to
#    ACR and images.appver isn't written. --onprem-host names the Proxmox host and --onprem-ct
#    the container, reached as `ssh root@HOST pct exec CT`.
#
# The signing host is reached only over SSH (as root, for zfs and podman), and is named only by
# --signing-host. The server image gets to it with a short-lived ACR pull token. Nothing is
# built, staged or published on this machine: the .sig files and the committed sources are all
# that pass through it. Sources come from the committed HEAD.
#
# --what-if makes the read-only checks (settings, Azure, the worker image, the signing host's
# key status and podman) and prints the plan.
#
# usnm_ocr and usnm_gold take --hold or --outrank-pinned (#1687). A new version outranks the
# older ones of its platform: the feeder then stops loading them, so units pinned to an older
# usnm_ocr version go unsent, and gold units for the older worker are refused. --hold publishes
# the version deprecated, to release with app-version-hold.php in the same step as the plan
# rotation (docs/boinc/apps/ocr-bundles.md); --outrank-pinned publishes it live. A usnm_gold version
# whose worker the running server's gold-engine-platforms.json doesn't bind is refused without
# --hold.
# --prepare-only stages, signs and builds, then records the appver pin for a release PR
# without deploying or starting the publish job.
set -euo pipefail
usage() {
  echo "usage: boinc/scripts/boinc-app-release.sh --env <prod|dev> --app <usnm_ndlocr|usnm_ocr|usnm_assess|usnm_gold|usnm_quality|usnm_surya|usnm_qwen|usnm_qwen_train|usnm_iris|usnm_ocr_native|usnm_gold_native> --version <N.M> --signing-host HOST [--kind container|native] [--binary FILE [--binary-sha256 HEX] [--extra-file LOGICAL=PATH ...] | --build-dir DIR] [--plan-class CLASS] [--worker-image ghcr.io/tgoodyear/usnm-boinc-worker@sha256:...] [--platform PLATFORM [--wrapper FILE --wrapper-sha256 HEX --wrapper-source-pin FILE]] [--signing-key-dir DIR] [--signing-dataset DATASET | --signing-key-file FILE] [--onprem-host HOST --onprem-ct ID] [--prepare-only] [--acceptance-config FILE --acceptance-evidence FILE] [--hold | --outrank-pinned] [--what-if]" >&2
  exit 2
}
ENV_NAME="" APP="" VERSION="" SIGNING_HOST="" KIND=container PLAN_CLASS="" PLAN_CLASS_SET=false WORKER_OVERRIDE="" KEY_DIR=/cold/signing/boinc KEY_DATASET=cold/signing KEY_FILE="" KEY_DIR_SET=false KEY_DATASET_SET=false WHAT_IF=false PREPARE_ONLY=false
PLATFORM=x86_64-pc-linux-gnu WRAPPER="" WRAPPER_SHA="" WRAPPER_PIN="" BINARY="" BINARY_SHA="" BUILD_DIR=""
ACCEPTANCE_CONFIG="" ACCEPTANCE_EVIDENCE="" ONPREM_HOST="" ONPREM_CT=""
ONPREM_MANIFEST="" ARTIFACT_RECEIPT="" HOLD=false OUTRANK_PINNED=false
EXTRA_FILES=()
while [ $# -gt 0 ]; do
  case $1 in
    --env) [ $# -ge 2 ] || usage; ENV_NAME=$2; shift 2 ;;
    --app) [ $# -ge 2 ] || usage; APP=$2; shift 2 ;;
    --version) [ $# -ge 2 ] || usage; VERSION=$2; shift 2 ;;
    --signing-host) [ $# -ge 2 ] || usage; SIGNING_HOST=$2; shift 2 ;;
    --kind) [ $# -ge 2 ] || usage; KIND=$2; shift 2 ;;
    --binary) [ $# -ge 2 ] || usage; BINARY=$2; shift 2 ;;
    --binary-sha256) [ $# -ge 2 ] || usage; BINARY_SHA=$2; shift 2 ;;
    --extra-file) [ $# -ge 2 ] || usage; EXTRA_FILES+=("$2"); shift 2 ;;
    --build-dir) [ $# -ge 2 ] || usage; BUILD_DIR=$2; shift 2 ;;
    --plan-class) [ $# -ge 2 ] || usage; PLAN_CLASS=$2; PLAN_CLASS_SET=true; shift 2 ;;
    --worker-image) [ $# -ge 2 ] || usage; WORKER_OVERRIDE=$2; shift 2 ;;
    --platform) [ $# -ge 2 ] || usage; PLATFORM=$2; shift 2 ;;
    --wrapper) [ $# -ge 2 ] || usage; WRAPPER=$2; shift 2 ;;
    --wrapper-sha256) [ $# -ge 2 ] || usage; WRAPPER_SHA=$2; shift 2 ;;
    --wrapper-source-pin) [ $# -ge 2 ] || usage; WRAPPER_PIN=$2; shift 2 ;;
    --signing-key-dir) [ $# -ge 2 ] || usage; KEY_DIR=$2; KEY_DIR_SET=true; shift 2 ;;
    --signing-dataset) [ $# -ge 2 ] || usage; KEY_DATASET=$2; KEY_DATASET_SET=true; shift 2 ;;
    --signing-key-file) [ $# -ge 2 ] || usage; KEY_FILE=$2; shift 2 ;;
    --acceptance-config) [ $# -ge 2 ] || usage; ACCEPTANCE_CONFIG=$2; shift 2 ;;
    --acceptance-evidence) [ $# -ge 2 ] || usage; ACCEPTANCE_EVIDENCE=$2; shift 2 ;;
    --onprem-host) [ $# -ge 2 ] || usage; ONPREM_HOST=$2; shift 2 ;;
    --onprem-ct) [ $# -ge 2 ] || usage; ONPREM_CT=$2; shift 2 ;;
    --onprem-manifest) [ $# -ge 2 ] || usage; ONPREM_MANIFEST=$2; shift 2 ;;
    --artifact-receipt) [ $# -ge 2 ] || usage; ARTIFACT_RECEIPT=$2; shift 2 ;;
    --prepare-only) PREPARE_ONLY=true; shift ;;
    --hold) HOLD=true; shift ;;
    --outrank-pinned) OUTRANK_PINNED=true; shift ;;
    --what-if) WHAT_IF=true; shift ;;
    -h | --help) usage ;;
    *) echo "error: unknown argument: $1" >&2; usage ;;
  esac
done
[ -n "$ENV_NAME" ] && [ -n "$APP" ] && [ -n "$VERSION" ] && [ -n "$SIGNING_HOST" ] || usage
die() { echo "error: $*" >&2; exit 1; }
if [ -n "$ACCEPTANCE_CONFIG$ACCEPTANCE_EVIDENCE" ]; then
  [ -n "$ACCEPTANCE_CONFIG" ] && [ -n "$ACCEPTANCE_EVIDENCE" ] || die "acceptance requires both --acceptance-config and --acceptance-evidence"
  ! $PREPARE_ONLY || die "--prepare-only cannot run acceptance of an unpublished candidate"
  ACCEPTANCE_CONFIG=$(python3 -c 'import pathlib,sys; print(pathlib.Path(sys.argv[1]).resolve())' "$ACCEPTANCE_CONFIG")
  ACCEPTANCE_EVIDENCE=$(python3 -c 'import pathlib,sys; print(pathlib.Path(sys.argv[1]).resolve())' "$ACCEPTANCE_EVIDENCE")
fi
case "$KIND" in
  container)
    $PLAN_CLASS_SET || PLAN_CLASS=docker
    [ -z "$BINARY$BINARY_SHA$BUILD_DIR" ] && [ "${#EXTRA_FILES[@]}" -eq 0 ] || die "--binary, --extra-file and --build-dir are only valid with --kind native"
    case "$APP:$PLAN_CLASS" in
      usnm_ocr:docker | usnm_assess:docker | usnm_gold:docker | usnm_quality:docker) ;;
      # Cherokee line jobs (#1621): the docker hosts, batch 1621 only (boinc/project/plan_class_spec.xml).
      usnm_ocr:docker_lines | usnm_gold:docker_lines) ;;
      usnm_ndlocr:docker | usnm_surya:docker_mt | usnm_surya:docker_nvidia_cuda | usnm_surya:docker_intel_vulkan | usnm_qwen:docker_mt_2b | usnm_qwen:docker_nvidia_cuda_8b | usnm_qwen_train:docker_nvidia_train | usnm_iris:docker_intel_opencl_4b)
        [ -n "$WORKER_OVERRIDE" ] || die "$APP has its own worker image: give --worker-image" ;;
      *) die "unsupported --app and --plan-class: Qwen uses docker_mt_2b (2B) or docker_nvidia_cuda_8b (8B); see boinc/scripts/install.py" ;;
    esac
    ;;
  native)
    $PLAN_CLASS_SET || PLAN_CLASS=""
    [ -z "$WRAPPER$WRAPPER_SHA$WRAPPER_PIN$WORKER_OVERRIDE" ] || die "--wrapper and --worker-image are only valid with --kind container"
    if [ -n "$BUILD_DIR" ]; then
      # A native OCR build directory: the worker is the main program, every other file an extra.
      case "$APP" in usnm_ocr_native | usnm_gold_native) ;; *) die "--build-dir is only for usnm_ocr_native and usnm_gold_native" ;; esac
      [ -z "$BINARY" ] && [ "${#EXTRA_FILES[@]}" -eq 0 ] || die "--build-dir replaces --binary and --extra-file"
      [ -d "$BUILD_DIR" ] || die "--build-dir must be a directory"
      BUILD_DIR=$(python3 -c 'import pathlib,sys; print(pathlib.Path(sys.argv[1]).resolve())' "$BUILD_DIR")
      BINARY=$BUILD_DIR/usnm_ocr
      shopt -s nullglob dotglob
      build_files=("$BUILD_DIR"/*)
      shopt -u nullglob dotglob
      [ "${#build_files[@]}" -gt 0 ] || die "--build-dir is empty: it must hold usnm_ocr, usnm_native_build.json and the files the manifest lists"
      for build_file in "${build_files[@]}"; do
        [ -f "$build_file" ] && [ ! -L "$build_file" ] || die "--build-dir must hold only regular files: ${build_file##*/}"
        [ "${build_file##*/}" != usnm_ocr ] || continue
        EXTRA_FILES+=("${build_file##*/}=$build_file")
      done
    fi
    [ -n "$BINARY" ] && [ -f "$BINARY" ] || die "--binary must be an existing file when --kind native"
    if [ -n "$BINARY_SHA" ]; then
      [[ $BINARY_SHA =~ ^[0-9a-f]{64}$ ]] || die "--binary-sha256 must be 64 lower-case hex digits"
      python3 - --binary "$BINARY" --sha256 "$BINARY_SHA" << 'PY' || die "--binary SHA-256 verification failed"
import argparse, hashlib, pathlib, sys
p = argparse.ArgumentParser()
p.add_argument("--binary", required=True, type=pathlib.Path)
p.add_argument("--sha256", required=True)
a = p.parse_args()
sys.exit(0 if hashlib.sha256(a.binary.read_bytes()).hexdigest() == a.sha256 else 1)
PY
    fi
    case "$APP:$PLAN_CLASS" in
      usnm_quality: | usnm_ocr_native: | usnm_gold_native: | usnm_qwen:mt | usnm_qwen:apple_gpu_8b | usnm_qwen:nvidia_cuda_8b | usnm_qwen:nvidia_cuda_2b | usnm_qwen:intel_vulkan_8b | usnm_qwen:nvidia_vulkan_8b | usnm_qwen:nvidia_vulkan_6gb_8b | usnm_qwen:nvidia_vulkan_2b | usnm_qwen:amd_vulkan_8b | usnm_qwen:mt_x08 | usnm_qwen:apple_gpu_x08 | usnm_qwen:nvidia_vulkan_x08 | usnm_qwen:intel_vulkan_x08 | usnm_qwen:amd_vulkan_x08) ;;
      *) die "--app and --plan-class for --kind native must be usnm_quality, usnm_ocr_native or usnm_gold_native with empty --plan-class, or a supported usnm_qwen native class (boinc/scripts/install.py)" ;;
    esac
    ;;
  *)
    die "--kind must be container or native"
    ;;
esac
[ -z "$WORKER_OVERRIDE" ] || [[ $WORKER_OVERRIDE =~ ^ghcr\.io/tgoodyear/usnm-boinc-worker@sha256:[0-9a-f]{64}$ ]] ||
  die "--worker-image must be ghcr.io/tgoodyear/usnm-boinc-worker@sha256:<64 hex>"
[[ $VERSION =~ ^[1-9][0-9]*\.[0-9]+$ ]] || die "--version must look like 1.0"
[[ $SIGNING_HOST =~ ^[A-Za-z0-9][A-Za-z0-9.-]*$ ]] || die "--signing-host must be a host name"
[ -z "$ONPREM_HOST" ] || [[ $ONPREM_HOST =~ ^[A-Za-z0-9][A-Za-z0-9.-]*$ ]] || die "--onprem-host must be a host name"
[ -z "$ONPREM_CT" ] || [[ $ONPREM_CT =~ ^[1-9][0-9]{2,8}$ ]] || die "--onprem-ct must be a container id"
[[ $KEY_DIR =~ ^/[A-Za-z0-9/._-]+$ ]] || die "--signing-key-dir must be an absolute path"
[[ $KEY_DATASET =~ ^[A-Za-z0-9/._-]+$ ]] || die "--signing-dataset must be a ZFS dataset name"
# --signing-key-file: the operator-authorized fallback (docs/boinc/apps/app-release.md, "Operator-
# authorized Key Vault signing"): the private key in a root-only tmpfs file on the signing host
# instead of the unlocked signing dataset. It replaces the dataset, never adds to it.
if [ -n "$KEY_FILE" ]; then
  ! $KEY_DIR_SET && ! $KEY_DATASET_SET ||
    die "--signing-key-file replaces --signing-key-dir and --signing-dataset; give one or the other"
  [[ $KEY_FILE =~ ^/(dev/shm|run)/[A-Za-z0-9._/-]+$ && $KEY_FILE != *..* ]] ||
    die "--signing-key-file must be an absolute path under /dev/shm or /run"
fi
cd "$(dirname "$0")/../.."
if [ "$KIND" = container ]; then
  case "$PLATFORM" in
    x86_64-pc-linux-gnu) [ -z "$WRAPPER$WRAPPER_SHA$WRAPPER_PIN" ] || die "Linux uses the wrapper built in the pinned server image" ;;
    windows_x86_64)
      [ "$PLAN_CLASS" = docker ] || [ "$PLAN_CLASS" = docker_lines ] || die "$PLATFORM supports only --plan-class docker or docker_lines"
      [ -f "$WRAPPER" ] && [ -f "$WRAPPER_PIN" ] && [[ $WRAPPER_SHA =~ ^[0-9a-f]{64}$ ]] ||
        die "Windows requires --wrapper, --wrapper-sha256 and --wrapper-source-pin from the reviewed build artifact"
      python3 boinc/scripts/check-windows-wrapper.py --wrapper "$WRAPPER" --platform "$PLATFORM" \
        --sha256 "$WRAPPER_SHA" --source-pin "$WRAPPER_PIN" || die "Windows wrapper verification failed" ;;
    aarch64-unknown-linux-gnu)
      [ "$PLAN_CLASS" = docker ] || [ "$PLAN_CLASS" = docker_lines ] || die "$PLATFORM supports only --plan-class docker or docker_lines"
      [ -f "$WRAPPER" ] && [ -f "$WRAPPER_PIN" ] && [[ $WRAPPER_SHA =~ ^[0-9a-f]{64}$ ]] ||
        die "Linux arm64 requires --wrapper, --wrapper-sha256 and --wrapper-source-pin from the reviewed build artifact"
      python3 boinc/scripts/check-linux-wrapper.py --wrapper "$WRAPPER" --platform "$PLATFORM" \
        --sha256 "$WRAPPER_SHA" --source-pin "$WRAPPER_PIN" || die "Linux arm64 wrapper verification failed" ;;
    arm64-apple-darwin|x86_64-apple-darwin)
      [ "$PLAN_CLASS" = docker ] || [ "$PLAN_CLASS" = docker_lines ] || die "$PLATFORM supports only --plan-class docker or docker_lines"
      [ -f "$WRAPPER" ] && [ -f "$WRAPPER_PIN" ] && [[ $WRAPPER_SHA =~ ^[0-9a-f]{64}$ ]] ||
        die "Mac requires --wrapper, --wrapper-sha256 and --wrapper-source-pin from the reviewed build artifact"
      python3 boinc/scripts/check-mac-wrapper.py --wrapper "$WRAPPER" --platform "$PLATFORM" \
        --sha256 "$WRAPPER_SHA" --source-pin "$WRAPPER_PIN" || die "Mac wrapper verification failed" ;;
    *) die "unsupported --platform" ;;
  esac
else
  case "$PLATFORM" in
    x86_64-pc-linux-gnu|aarch64-unknown-linux-gnu|arm64-apple-darwin|x86_64-apple-darwin|windows_x86_64) ;;
    *) die "unsupported --platform" ;;
  esac
  case "$PLAN_CLASS:$PLATFORM" in
    :* | mt:* | apple_gpu_8b:arm64-apple-darwin | nvidia_cuda_8b:x86_64-pc-linux-gnu | nvidia_cuda_8b:aarch64-unknown-linux-gnu | nvidia_cuda_8b:windows_x86_64 | nvidia_cuda_2b:x86_64-pc-linux-gnu | nvidia_cuda_2b:aarch64-unknown-linux-gnu | nvidia_cuda_2b:windows_x86_64 | intel_vulkan_8b:x86_64-pc-linux-gnu | intel_vulkan_8b:windows_x86_64 | nvidia_vulkan_8b:x86_64-pc-linux-gnu | nvidia_vulkan_8b:windows_x86_64 | nvidia_vulkan_6gb_8b:x86_64-pc-linux-gnu | nvidia_vulkan_6gb_8b:windows_x86_64 | nvidia_vulkan_2b:x86_64-pc-linux-gnu | amd_vulkan_8b:x86_64-pc-linux-gnu | amd_vulkan_8b:windows_x86_64 | mt_x08:x86_64-pc-linux-gnu | mt_x08:windows_x86_64 | mt_x08:arm64-apple-darwin | mt_x08:x86_64-apple-darwin | apple_gpu_x08:arm64-apple-darwin | nvidia_vulkan_x08:x86_64-pc-linux-gnu | nvidia_vulkan_x08:windows_x86_64 | intel_vulkan_x08:x86_64-pc-linux-gnu | intel_vulkan_x08:windows_x86_64 | amd_vulkan_x08:x86_64-pc-linux-gnu | amd_vulkan_x08:windows_x86_64) ;;
    *) die "native --plan-class $PLAN_CLASS is not supported on $PLATFORM" ;;
  esac
  for spec in "${EXTRA_FILES[@]+"${EXTRA_FILES[@]}"}"; do
    [[ $spec == *=* ]] || die "--extra-file must have the form LOGICAL=PATH"
    logical=${spec%%=*}
    src_file=${spec#*=}
    [[ $logical =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,95}$ ]] || die "invalid --extra-file logical name $logical"
    [ -f "$src_file" ] || die "missing --extra-file source $src_file"
  done
  if [ "$APP" = usnm_qwen ]; then
    required_server="llama-server"
    [ "$PLATFORM" != windows_x86_64 ] || required_server="llama-server.exe"
    required_extras=("$required_server" "llama.lock" "weights.lock")
    if [ "$PLAN_CLASS" = amd_vulkan_8b ] || [ "$PLAN_CLASS" = amd_vulkan_x08 ]; then
      required_helper=usnm-amd-device-map
      [ "$PLATFORM" != windows_x86_64 ] || required_helper=usnm-amd-device-map.exe
      required_extras+=("$required_helper")
      if [ "$PLATFORM" = windows_x86_64 ]; then
        required_extras+=(ggml.dll ggml-base.dll ggml-vulkan.dll)
      else
        required_extras+=(libggml.so libggml-base.so libggml-vulkan.so)
      fi
    fi
    for req_extra in "${required_extras[@]}"; do
      found_extra=false
      for spec in "${EXTRA_FILES[@]+"${EXTRA_FILES[@]}"}"; do
        if [ "${spec%%=*}" = "$req_extra" ]; then
          found_extra=true
          break
        fi
      done
      $found_extra || die "native usnm_qwen on $PLATFORM requires --extra-file $req_extra=PATH"
    done
  fi
  case "$APP" in
    usnm_ocr_native | usnm_gold_native)
      case "$PLATFORM" in
        x86_64-pc-linux-gnu | arm64-apple-darwin | x86_64-apple-darwin | windows_x86_64) ;;
        *) die "native $APP is built only for x86_64-pc-linux-gnu, arm64-apple-darwin, x86_64-apple-darwin and windows_x86_64" ;;
      esac
      check_args=(--platform "$PLATFORM")
      for spec in "${EXTRA_FILES[@]+"${EXTRA_FILES[@]}"}"; do check_args+=(--extra-file "$spec"); done
      identity=$(python3 boinc/scripts/check-native-ocr-build.py --binary "$BINARY" "${check_args[@]+"${check_args[@]}"}") ||
        die "the native OCR build isn't the container worker's engine and models, or its files aren't the manifest's"
      printf '%s\n' "$identity"
      # Each build digest is its own unit of trust (#1418): it's released only once its own run
      # of the calibrated challenge is recorded in boinc/project/native-build-trust.json.
      native_image=$(sed -n 's/.*engine\.image \(sha256:[0-9a-f]\{64\}\), engine\.base .*/\1/p' <<< "$identity")
      native_base=$(sed -n 's/.*engine\.base \(sha256:[0-9a-f]\{64\}\)$/\1/p' <<< "$identity")
      python3 boinc/scripts/check-build-trust.py --image "$native_image" --base "$native_base" --platform "$PLATFORM" ||
        die "native $APP build ${native_image:-?} has no passing challenge recorded for $PLATFORM in boinc/project/native-build-trust.json (docs/boinc/apps/native-ocr.md)"
      ;;
  esac
fi
if [ -n "$ACCEPTANCE_CONFIG" ]; then
  acceptance_args=(--env "$ENV_NAME" --config "$ACCEPTANCE_CONFIG" --app "$APP" --version "$VERSION" --platform "$PLATFORM" --plan-class "$PLAN_CLASS" --evidence "$ACCEPTANCE_EVIDENCE")
  python3 boinc/scripts/acceptance.py "${acceptance_args[@]}" --dry-run || die "invalid acceptance configuration"
fi
# shellcheck source=scripts/lib/boinc.sh disable=SC1091
. scripts/lib/boinc.sh
# shellcheck source=scripts/lib/acr-build.sh
. scripts/lib/acr-build.sh
boinc_load_settings
[ -n "$ONPREM_MANIFEST" ] || boinc_az_check
[ -z "$WORKER_OVERRIDE" ] || WORKER_IMAGE=$WORKER_OVERRIDE
[ -n "$SERVER_IMAGE$ONPREM_MANIFEST" ] || die "no server image in $BOINC_SETTINGS: boinc/scripts/build-boinc-images.sh --env $ENV_NAME first"
PUBLIC_KEY=$(jq -r .codeSignPublicKey "$BOINC_SETTINGS")
[ -n "$PUBLIC_KEY" ] || die "no codeSignPublicKey in $BOINC_SETTINGS"
SERVER_MODE=$(jq -r '.server // "azure"' "$BOINC_SETTINGS")
case "$SERVER_MODE" in
  azure) [ -z "$ONPREM_HOST$ONPREM_CT" ] || die "--onprem-host and --onprem-ct are for \"server\": \"onprem\" in $BOINC_SETTINGS" ;;
  onprem) [ -n "$ONPREM_HOST" ] && [ -n "$ONPREM_CT" ] || die "$BOINC_SETTINGS has \"server\": \"onprem\": give --onprem-host and --onprem-ct (docs/boinc/server/onprem.md)" ;;
  *) die "server must be azure or onprem in $BOINC_SETTINGS" ;;
esac
! { $HOLD && $OUTRANK_PINNED; } || die "give --hold or --outrank-pinned, not both"
! $HOLD || [ -z "$ACCEPTANCE_CONFIG" ] || die "a held version isn't sent, so it can't take client acceptance: release it first"
case "$KIND:$APP" in
  container:usnm_ocr | container:usnm_gold)
    $HOLD || $OUTRANK_PINNED || die "$APP $VERSION outranks the older $APP versions of $PLATFORM: units pinned to them stop being sent (#1687). Give --hold to publish it deprecated and release it with the plan rotation (docs/boinc/apps/app-release.md, \"Held versions\"), or --outrank-pinned to publish it live" ;;
  # Native Qwen may go out held (#1672): a class with general admission sends a new version at once.
  # Native OCR may too, for the platform test (docs/boinc/apps/version-checkout.md).
  native:usnm_qwen | native:usnm_ocr_native) ! $OUTRANK_PINNED || die "--outrank-pinned is for usnm_ocr and usnm_gold container versions" ;;
  *) if $HOLD || $OUTRANK_PINNED; then die "--hold is for usnm_ocr and usnm_gold container versions and native usnm_qwen and usnm_ocr_native versions; --outrank-pinned only for the former"; fi ;;
esac
if [ -n "$ONPREM_MANIFEST$ARTIFACT_RECEIPT" ]; then
  [ "$SERVER_MODE" = onprem ] && $PREPARE_ONLY && [ -f "$ONPREM_MANIFEST" ] && [ -n "$ARTIFACT_RECEIPT" ] ||
    die "--onprem-manifest and --artifact-receipt require on-prem --prepare-only"
  git ls-files --error-unmatch "$ONPREM_MANIFEST" >/dev/null || die "on-prem manifest must be tracked and reviewed"
  SERVER_IMAGE=$(python3 - "$ONPREM_MANIFEST" "$ENV_NAME" "$APP" "$VERSION" "$PLATFORM" "$PLAN_CLASS" "$KIND" "$WORKER_IMAGE" "$BINARY" "${EXTRA_FILES[@]+"${EXTRA_FILES[@]}"}" <<'PY'
import hashlib, json, pathlib, sys
sys.path.insert(0, "boinc/scripts")
from onprem_artifacts import validate
value = validate(json.load(open(sys.argv[1])))
env, app, version, platform, plan, kind, worker, binary = sys.argv[2:10]
assert value["env"] == env
assert value["release"] == dict(app=app, version=version, platform=platform, plan_class=plan, kind=kind)
assert kind == "native" or value["images"]["worker"] == worker
assert kind != "native" or hashlib.sha256(pathlib.Path(binary).read_bytes()).hexdigest() == value["worker"]["sha256"]
if kind == "native":
    extras = dict(spec.split("=", 1) for spec in sys.argv[10:])
    assert set(extras) == set(value["worker"]["extra_files"])
    for logical, path in extras.items():
        assert hashlib.sha256(pathlib.Path(path).read_bytes()).hexdigest() == value["worker"]["extra_files"][logical]["sha256"]
print(value["images"]["bridge"])
PY
  ) || die "on-prem manifest does not match release inputs"
fi
[ -z "$(git status --porcelain -- "$BOINC_SETTINGS")" ] || die "$BOINC_SETTINGS has uncommitted changes: commit them first (this run deploys the stack and writes images.appver)"
# A real run deploys this checkout's provision-boinc.sh and Bicep, not only HEAD: refuse a tree
# that differs from HEAD. --what-if only reads, so it warns.
if [ -n "$(git status --porcelain --untracked-files=normal)" ]; then
  $WHAT_IF || die "the working tree differs from HEAD (git status); a release deploys this checkout's Bicep, so commit or clean first"
  echo "warning: the working tree differs from HEAD; a real run refuses this" >&2
fi
sha=$(git rev-parse HEAD)
registry=""
if [ -z "$ONPREM_MANIFEST" ]; then
  registry=$(jq -er .registry infra/names/"$ENV_NAME".json) || die "no registry in infra/names/$ENV_NAME.json"
fi
APPVER_REPO=usnm-boinc-appver
APPVER_TAG="$APP-$VERSION"
[ "$KIND" = container ] || APPVER_TAG="$APPVER_TAG-native"
if [ -n "$PLAN_CLASS" ] && [ "$PLAN_CLASS" != docker ]; then
  APPVER_TAG="$APPVER_TAG-${PLAN_CLASS//_/-}"
fi
[ "$PLATFORM" = x86_64-pc-linux-gnu ] || APPVER_TAG="$APPVER_TAG-$PLATFORM"
if [ -n "$PLAN_CLASS" ]; then
  VERSION_SUBDIR="apps/$APP/$VERSION/${PLATFORM}__${PLAN_CLASS}"
else
  VERSION_SUBDIR="apps/$APP/$VERSION/${PLATFORM}"
fi
ssh_host() { ssh -o BatchMode=yes -o ConnectTimeout=15 "root@$SIGNING_HOST" "$@"; }
# key_file_check FILE [UID]: the shell command the signing host runs to accept a
# --signing-key-file: a regular file, not a symlink, on tmpfs or ramfs, owned by UID (root),
# mode 0600, not empty. It prints only why it refuses, never the key.
key_file_check() {
  local file uid=${2:-0}
  file=$(printf '%q' "$1")
  cat <<CHECK
f=$file
[ -f "\$f" ] && [ ! -L "\$f" ] || { echo "not a regular file, or a symlink"; exit 1; }
case "\$(stat -f -c %T "\$f")" in tmpfs | ramfs) ;; *) echo "not on tmpfs or ramfs"; exit 1 ;; esac
[ "\$(stat -c %u "\$f")" = $uid ] || { echo "not owned by uid $uid"; exit 1; }
[ "\$(stat -c %a "\$f")" = 600 ] || { echo "mode is not 0600"; exit 1; }
[ -s "\$f" ] || { echo "empty"; exit 1; }
CHECK
}
# KEY_MATCH: run in the server image with --network=none, the key at /key/code_sign_private
# (read-only) and the project's codeSignPublicKey at /w/code_sign_public. It signs a fresh nonce
# with the key and verifies the signature with the public key, as check_appver.py verifies a
# release, so a key that isn't the published one fails here, before any release file is signed.
# shellcheck disable=SC2016 # expanded in the container
KEY_MATCH='SIGN=${SIGN:-/usr/local/boinc/tools/sign_executable}
CRYPT=${CRYPT:-/usr/local/boinc/lib/crypt_prog}
W=${W:-/w} KEY=${KEY:-/key/code_sign_private}
head -c 32 /dev/urandom | od -An -tx1 | tr -d " \n" > "$W/nonce"
"$SIGN" "$W/nonce" "$KEY" > "$W/nonce.sig"
test -s "$W/nonce.sig"
"$CRYPT" -verify "$W/nonce" "$W/nonce.sig" "$W/code_sign_public" > /dev/null'
# onprem_ct CMD: CMD (one string, run by bash) in the on-prem BOINC container, as root, with
# stdin passed through. XDG_RUNTIME_DIR is dropped: pct exec carries the caller's, and podman
# and systemctl then look for a session that isn't there. PATH is set: pct exec's leaves out
# /usr/local/sbin, where usnm-boinc-step is installed.
onprem_ct() {
  ssh -o BatchMode=yes -o ConnectTimeout=15 "root@$ONPREM_HOST" \
    "pct exec $ONPREM_CT -- env -u XDG_RUNTIME_DIR PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin bash -c $(printf '%q' "$1")"
}

# --- 1. Worker image -------------------------------------------------------------------------

# ghcr_public REF: true when an anonymous client can read REF's manifest (what a volunteer's
# Docker does first).
ghcr_public() {
  local ref=$1 repo digest token
  repo=${ref#ghcr.io/}; repo=${repo%@*}; digest=${ref#*@}
  token=$(curl -fsS "https://ghcr.io/token?scope=repository:$repo:pull" | jq -er .token) || return 1
  curl -fsS -H "Authorization: Bearer $token" \
    -H 'Accept: application/vnd.oci.image.index.v1+json, application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.v2+json, application/vnd.docker.distribution.manifest.list.v2+json' \
    "https://ghcr.io/v2/$repo/manifests/$digest" | \
    python3 boinc/scripts/check-worker-platform.py --platform "$PLATFORM"
}

# have REPOSITORY TAG / digest REPOSITORY TAG: as in build-boinc-images.sh.
have() { baz acr repository show --name "$registry" --image "$1:$2" -o none 2> /dev/null; }
digest() {
  local d
  d=$(baz acr repository show --name "$registry" --image "$1:$2" --query digest -o tsv) || die "no $1:$2 in $registry"
  [[ $d =~ ^sha256:[0-9a-f]{64}$ ]] || die "unexpected digest for $1:$2"
  printf '%s' "$d"
}

# build_worker_in_acr: the engine (ocr/engines/tesseract) and the worker (boinc/apps/Containerfile)
# in ACR Tasks, each keyed on the git hashes of its inputs and built only when the key is new.
build_worker_in_acr() {
  local engine_key worker_key engine_ref inputs lines line bases=()
  # The builds upload the working tree but are keyed on HEAD: a tree that differs from HEAD
  # (tracked or untracked) would be cached under a key that doesn't name what was built.
  [ -z "$(git status --porcelain --untracked-files=normal)" ] ||
    die "the working tree differs from HEAD (git status); the worker build check is keyed on HEAD, so commit or clean first"
  engine_key=$(git rev-parse HEAD:ocr/engines/tesseract | cut -c1-16)
  inputs=(HEAD:crates HEAD:Cargo.toml HEAD:Cargo.lock HEAD:.dockerignore HEAD:boinc/apps/Containerfile)
  # The toolchain picks the compiler of the worker's cargo build, as in build-boinc-images.sh.
  if git rev-parse -q --verify HEAD:rust-toolchain.toml > /dev/null; then inputs+=(HEAD:rust-toolchain.toml); fi
  worker_key=$({ git rev-parse "${inputs[@]}"; echo "$engine_key"; } | git hash-object --stdin | cut -c1-16)
  # The pinned apt bases, once ocr/engines/tesseract/base.lock holds them (#1681); part of the
  # engine key, as files of ocr/engines/tesseract. The builds check each base's Debian snapshot.
  lines=$(scripts/ci/tesseract-base.sh --arch amd64) || die "ocr/engines/tesseract/base.lock is malformed"
  while IFS= read -r line; do [ -z "$line" ] || bases+=(--build-arg "$line"); done <<< "$lines"
  if have usnm-boinc-tesseract "$engine_key"; then
    echo "usnm-boinc-tesseract:$engine_key is in $registry"
  else
    echo "building usnm-boinc-tesseract:$engine_key in $registry"
    acr_build_verified baz_build "$registry" "usnm-boinc-tesseract:$engine_key" 7200 --platform linux/amd64 \
      ${bases[@]+"${bases[@]}"} --file ocr/engines/tesseract/Containerfile ocr/engines/tesseract ||
      die "the engine image build failed"
  fi
  engine_ref="$registry.azurecr.io/usnm-boinc-tesseract@$(digest usnm-boinc-tesseract "$engine_key")"
  if have usnm-boinc-worker "$worker_key"; then
    echo "usnm-boinc-worker:$worker_key is in $registry"
  else
    echo "building usnm-boinc-worker:$worker_key in $registry (usnm-boinc release build: about 10 minutes)"
    acr_build_verified baz_build "$registry" "usnm-boinc-worker:$worker_key" 7200 --platform linux/amd64 \
      --build-arg "TESSERACT_IMAGE=$engine_ref" ${bases[@]+"${bases[@]}"} --file boinc/apps/Containerfile . ||
      die "the worker image build failed"
  fi
  echo "worker image builds: $registry.azurecr.io/usnm-boinc-worker@$(digest usnm-boinc-worker "$worker_key") (ACR, not pullable by volunteers)"
}

if [ "$KIND" = native ]; then
  echo "1. native binary $BINARY: no worker container image required"
elif [ -z "$WORKER_IMAGE" ] && $WHAT_IF; then
  echo "1. no images.worker in $BOINC_SETTINGS: a real run builds the worker in ACR as a check and stops there (publish it with .github/workflows/boinc-worker.yml)"
elif [ -z "$WORKER_IMAGE" ]; then
  build_worker_in_acr
  die "no images.worker in $BOINC_SETTINGS. Publish the worker to GHCR (gh workflow run boinc-worker.yml --ref main; docs/boinc/apps/worker-image.md, \"Publish the worker image\"), make the package public once, put its ghcr.io/tgoodyear/usnm-boinc-worker@sha256:... in images.worker, commit, and run this again"
else
  ghcr_public "$WORKER_IMAGE" ||
    die "$WORKER_IMAGE is not anonymously readable or lacks the required native Linux architecture for $PLATFORM"
  if [ "$APP" = usnm_qwen ]; then
    model=2b
    [ "$PLAN_CLASS" != docker_nvidia_cuda_8b ] || model=8b
    python3 boinc/scripts/qwen_disk.py --image "$WORKER_IMAGE" --model "$model" ||
      die "Qwen image model/disk policy does not match the plan class"
  fi
  echo "1. worker image $WORKER_IMAGE: anonymous pull works"
fi

# --- Signing host checks (read-only) ---------------------------------------------------------

if [ -n "$KEY_FILE" ]; then
  why=$(ssh_host "$(key_file_check "$KEY_FILE")") ||
    die "--signing-key-file $KEY_FILE on the signing host: ${why:-the check did not run}"
  ssh_host "command -v podman > /dev/null" || die "podman is not installed on the signing host; stage and sign run in the server image there"
  echo "signing host: OPERATOR-AUTHORIZED FALLBACK: signing with --signing-key-file $KEY_FILE (tmpfs, root, 0600), not $KEY_DATASET; podman available"
else
  keystatus=$(ssh_host "zfs get -H -o value keystatus $KEY_DATASET") || die "can't read the key status of $KEY_DATASET on the signing host over SSH"
  if [ "$keystatus" != available ]; then
    die "the signing key's dataset $KEY_DATASET is locked ($keystatus). On the signing host, run:
    zfs load-key $KEY_DATASET && zfs mount $KEY_DATASET
then run this again. This script never unlocks it."
  fi
  [ "$(ssh_host "zfs get -H -o value mounted $KEY_DATASET")" = yes ] ||
    die "$KEY_DATASET has its key loaded but is not mounted: on the signing host, run zfs mount $KEY_DATASET"
  ssh_host "test -r $KEY_DIR/code_sign_private" || die "no readable $KEY_DIR/code_sign_private on the signing host"
  ssh_host "command -v podman > /dev/null" || die "podman is not installed on the signing host; stage and sign run in the server image there"
  echo "signing host: $KEY_DATASET unlocked, key present, podman available"
fi
if [ "$SERVER_MODE" = onprem ]; then
  # shellcheck disable=SC2016 # expanded in the container
  onprem_ct '. /etc/usnm-boinc/server.env && [ -n "$SERVER_IMAGE" ] && podman image exists "$SERVER_IMAGE" && command -v usnm-boinc-step > /dev/null' ||
    die "can't reach container $ONPREM_CT on $ONPREM_HOST, or it has no SERVER_IMAGE or usnm-boinc-step"
  if [ -n "$ONPREM_MANIFEST" ]; then
    onprem_ct "test \"\$(sed -n 's/^SERVER_IMAGE=//p' /etc/usnm-boinc/server.env)\" = '$SERVER_IMAGE' && podman image exists '$SERVER_IMAGE'" ||
      die "server.env differs from the reviewed local runtime pin"
  fi
  echo "on-prem server: container $ONPREM_CT on $ONPREM_HOST has its server image and step runner"
fi
# A usnm_gold version whose worker the RUNNING server doesn't bind gets every gold unit refused
# ("Gold image/base has no compatible reviewed platform binding", #1687).
if [ "$KIND:$APP" = container:usnm_gold ]; then
  binding=unchecked
  if [ "$SERVER_MODE" = onprem ]; then
    bindings=$(onprem_ct 'podman exec usnm-boinc-server cat /usr/local/lib/usnm-boinc/gold-engine-platforms.json') ||
      die "can't read gold-engine-platforms.json from the running usnm-boinc-server in container $ONPREM_CT"
    binding=$(python3 boinc/scripts/check-gold-binding.py --worker-image "$WORKER_IMAGE" --platform "$PLATFORM" <<< "$bindings") ||
      die "the running server's gold-engine-platforms.json is unreadable"
  fi
  case "$binding" in
    bound) echo "gold binding: the running server binds ${WORKER_IMAGE#*@} on $PLATFORM" ;;
    *)
      $HOLD || die "the running server's gold-engine-platforms.json binds no $PLATFORM engine for ${WORKER_IMAGE#*@} ($binding): the scheduler would refuse every gold unit for this version. Switch the server image to one with the binding first, or publish with --hold"
      echo "WARNING: the running server binds no $PLATFORM engine for ${WORKER_IMAGE#*@} ($binding). Publishing held; app-version-hold.php refuses the release until the server runs an image with the binding." >&2 ;;
  esac
fi

if $WHAT_IF; then
  cat << PLAN
would, from commit $sha:
2. stage $APP $VERSION ($KIND, $PLATFORM, ${PLAN_CLASS:-default}) on the signing host: pull $SERVER_IMAGE (short-lived ACR token), run
   boinc/scripts/install.py in it with --network=none
3. sign each file with sign_executable (--network=none, key $KEY_DIR read-only); bring back the .sig files
PLAN
  ! $HOLD || echo "   publish it held (deprecated, journaled under ops-app-versions/): app-version-hold.php --action release makes it live"
  if [ "$SERVER_MODE" = onprem ]; then
    echo "4. build localhost/$APPVER_REPO:$APPVER_TAG with podman in container $ONPREM_CT on $ONPREM_HOST, on its SERVER_IMAGE (every signature verified)"
    if $PREPARE_ONLY; then
      echo "   leave it there for usnm-boinc-step --target publish; do not publish"
    else
      echo "   usnm-boinc-step --env $ENV_NAME --target publish --step publish --image <it>; images.appver isn't written"
    fi
    exit 0
  fi
  echo "4. build $registry.azurecr.io/$APPVER_REPO:$APPVER_TAG in ACR Tasks (every signature verified)"
  if $PREPARE_ONLY; then
    echo "   write images.appver for a release PR; do not deploy or start the publish job"
  else
    echo "   boinc/scripts/provision-boinc.sh --env $ENV_NAME --publish-image <it>, then start the publish job"
  fi
  exit 0
fi

work=$(boinc_workdir)
remote=""
boinc_acquire_lock "boinc-app-release.sh --env $ENV_NAME --app $APP --version $VERSION"
cleanup() {
  [ -z "$remote" ] || ssh_host "rm -rf $remote" || echo "warning: could not remove $remote on the signing host" >&2
  rm -rf "$work"
  boinc_release_lock
}
trap cleanup EXIT
binary_name="binary_payload"
[ "$PLATFORM" != windows_x86_64 ] || binary_name="binary_payload.exe"
if [ "$KIND" = native ]; then
  cp "$BINARY" "$work/$binary_name"
  if [ "${#EXTRA_FILES[@]}" -gt 0 ]; then
    mkdir -p "$work/extra"
    for spec in "${EXTRA_FILES[@]}"; do
      [[ $spec == *=* ]] || die "--extra-file must have the form LOGICAL=PATH"
      logical=${spec%%=*}
      src_file=${spec#*=}
      [ -f "$src_file" ] || die "missing --extra-file source $src_file"
      cp "$src_file" "$work/extra/$logical"
    done
  fi
elif [ -n "$WRAPPER" ]; then
  cp "$WRAPPER" "$work/wrapper"
  cp "$WRAPPER_PIN" "$work/wrapper.pin"
  case "$PLATFORM" in
    windows_x86_64)
      python3 boinc/scripts/check-windows-wrapper.py --wrapper "$work/wrapper" --platform "$PLATFORM" \
        --sha256 "$WRAPPER_SHA" --source-pin "$work/wrapper.pin" || die "Windows wrapper changed since verification" ;;
    aarch64-unknown-linux-gnu)
      python3 boinc/scripts/check-linux-wrapper.py --wrapper "$work/wrapper" --platform "$PLATFORM" \
        --sha256 "$WRAPPER_SHA" --source-pin "$work/wrapper.pin" || die "Linux arm64 wrapper changed since verification" ;;
    arm64-apple-darwin|x86_64-apple-darwin)
      python3 boinc/scripts/check-mac-wrapper.py --wrapper "$work/wrapper" --platform "$PLATFORM" \
        --sha256 "$WRAPPER_SHA" --source-pin "$work/wrapper.pin" || die "Mac wrapper changed since verification" ;;
  esac
fi

if [ -n "$ONPREM_MANIFEST" ] && [ "$KIND" = native ]; then
  # Verify the private copies, not mutable build outputs reopened after SSH preflight.
  python3 - --manifest "$ONPREM_MANIFEST" --binary "$work/$binary_name" --extra-dir "$work/extra" <<'PY' ||
import argparse, hashlib, json
from pathlib import Path
parser = argparse.ArgumentParser()
parser.add_argument("--manifest", required=True, type=Path)
parser.add_argument("--binary", required=True, type=Path)
parser.add_argument("--extra-dir", required=True, type=Path)
args = parser.parse_args()
worker = json.loads(args.manifest.read_text())["worker"]
assert hashlib.sha256(args.binary.read_bytes()).hexdigest() == worker["sha256"]
extras = worker["extra_files"]
staged_names = {path.name for path in args.extra_dir.iterdir()} if args.extra_dir.exists() else set()
assert staged_names == set(extras)
for logical, entry in extras.items():
    assert hashlib.sha256((args.extra_dir / logical).read_bytes()).hexdigest() == entry["sha256"]
PY
    die "private staged native payload differs from the reviewed manifest; nothing transferred or signed"
fi

# --- 2. Stage --------------------------------------------------------------------------------

remote=$(ssh_host "python3 -c 'from pathlib import Path; import uuid; p=Path.cwd() / (\".usnm-appver-\"+uuid.uuid4().hex); p.mkdir(mode=0o700); print(p)'") || die "can't make a work directory on the signing host"
[[ $remote =~ ^/root/\.usnm-appver-[a-f0-9]{32}$ ]] || die "unexpected work directory $remote"
echo "2. staging on the signing host ($remote)"
if [ -n "$ONPREM_MANIFEST" ]; then
  # Transfer only the reviewed public runtime, never the isolated private key.
  onprem_ct "podman save '$SERVER_IMAGE'" | ssh_host "podman load >/dev/null" ||
    die "can't transfer the reviewed runtime to the isolated signing host"
  ssh_host "podman image exists '$SERVER_IMAGE'" || die "signing host lacks the reviewed local runtime"
else
  baz acr login --name "$registry" --expose-token --query accessToken -o tsv |
    ssh_host "podman login --authfile $remote/auth.json -u 00000000-0000-0000-0000-000000000000 --password-stdin $registry.azurecr.io > /dev/null" ||
    die "can't log the signing host in to $registry"
  ssh_host "podman pull -q --authfile $remote/auth.json $SERVER_IMAGE > /dev/null; rc=\$?; rm -f $remote/auth.json; exit \$rc" ||
    die "the signing host can't pull $SERVER_IMAGE"
fi
git archive --format=tar HEAD boinc/scripts/install.py boinc/scripts/check-linux-wrapper.py boinc/apps boinc/project/project.xml | ssh_host "mkdir $remote/src && tar -x -C $remote/src" ||
  die "can't copy the sources to the signing host"
if [ "$KIND" = native ]; then
  ssh_host "cat > $remote/$binary_name" < "$work/$binary_name" || die "can't copy the native binary to the signing host"
  extra_mount=""
  extra_arg=""
  if [ -d "$work/extra" ]; then
    COPYFILE_DISABLE=1 tar -C "$work" -c extra | ssh_host "tar -x -C $remote" || die "can't copy extra files to the signing host"
    extra_mount="-v $remote/extra:/extra:ro"
    extra_arg="--bundle-dir /extra"
  fi
  ssh_host "mkdir -p $remote/proj && touch $remote/proj/config.xml &&
    podman run --rm --network=none -v $remote/$binary_name:/$binary_name:ro $extra_mount -v $remote/src:/src:ro -v $remote/proj:/proj --entrypoint python3 $SERVER_IMAGE \
      /src/boinc/scripts/install.py --kind native --project /proj --binary /$binary_name $extra_arg \
      --version $VERSION --app $APP --plan-class \"$PLAN_CLASS\" --platform $PLATFORM > /dev/null" || die "staging failed on the signing host"
else
  wrapper_path=/usr/local/lib/usnm-boinc/docker_wrapper
  wrapper_mount=""
  if [ -f "$work/wrapper" ]; then
    ssh_host "cat > $remote/wrapper" < "$work/wrapper" || die "can't copy the verified wrapper"
    wrapper_path=/wrapper
    wrapper_mount="-v $remote/wrapper:/wrapper:ro"
  else
    # Linux x86_64 uses the server image's own wrapper, which no artifact check has seen.
    ssh_host "podman run --rm --network=none -v $remote/src:/src:ro --entrypoint python3 $SERVER_IMAGE \
        /src/boinc/scripts/check-linux-wrapper.py --server-built --platform $PLATFORM --wrapper $wrapper_path" ||
      die "the wrapper in $SERVER_IMAGE can't run on every supported Linux; rebuild the server image"
  fi
  ssh_host "mkdir -p $remote/proj && touch $remote/proj/config.xml &&
    podman run --rm --network=none $wrapper_mount -v $remote/src:/src:ro -v $remote/proj:/proj --entrypoint python3 $SERVER_IMAGE \
      /src/boinc/scripts/install.py --kind container --project /proj --wrapper $wrapper_path \
      --image $WORKER_IMAGE --version $VERSION --app $APP --plan-class $PLAN_CLASS --platform $PLATFORM > /dev/null" || die "staging failed on the signing host"
fi

# --- 3. Sign ---------------------------------------------------------------------------------

echo "3. signing on the signing host"
if [ -n "$KEY_FILE" ]; then
  key_mount="-v $KEY_FILE:/key/code_sign_private:ro"
  # The fallback's key must be the published one: it signs a nonce and verifies it against
  # codeSignPublicKey, in the same --network=none container, before any release file is signed.
  ssh_host "mkdir -m 700 $remote/keycheck && cat > $remote/keycheck/code_sign_public" <<< "$PUBLIC_KEY" ||
    die "can't stage the public key for the key check on the signing host"
  ssh_host "podman run --rm --network=none $key_mount -v $remote/keycheck:/w --entrypoint /bin/sh $SERVER_IMAGE -ec $(printf '%q' "$KEY_MATCH")" ||
    die "--signing-key-file is not the project's signing key: its signature does not verify against codeSignPublicKey"
  ssh_host "rm -rf $remote/keycheck"
  echo "   --signing-key-file matches codeSignPublicKey"
else
  key_mount="-v $KEY_DIR:/key:ro"
fi
# shellcheck disable=SC2016 # expanded in the container
ssh_host "podman run --rm --network=none $key_mount -v $remote/proj/$VERSION_SUBDIR:/v --entrypoint /bin/sh $SERVER_IMAGE -ec '
  cd /v
  for f in *; do
    case \$f in version.xml | *.sig) continue ;; esac
    /usr/local/boinc/tools/sign_executable \"\$f\" /key/code_sign_private > \"\$f.sig\"
    test -s \"\$f.sig\"
  done'" || die "signing failed on the signing host"
mkdir "$work/sigs"
ssh_host "cd $remote/proj/$VERSION_SUBDIR && tar -c *.sig" | tar -x -C "$work/sigs" || die "can't fetch the .sig files"
for f in "$work"/sigs/*; do [[ $(basename "$f") == *.sig ]] || die "unexpected file $(basename "$f") from the signing host"; done
echo "   signatures: $(cd "$work/sigs" && echo *)"

# --- 4. Publish ------------------------------------------------------------------------------

if [ "$SERVER_MODE" = onprem ]; then
  echo "4. building localhost/$APPVER_REPO:$APPVER_TAG in container $ONPREM_CT on $ONPREM_HOST"
else
  echo "4. building $APPVER_REPO:$APPVER_TAG in $registry"
fi
ctx="$work/ctx"
mkdir -p "$ctx/src" "$ctx/extra"
git archive --format=tar HEAD boinc/scripts/install.py boinc/scripts/check-mac-wrapper.py boinc/scripts/check-linux-wrapper.py boinc/scripts/check-windows-wrapper.py boinc/images/base/Containerfile boinc/apps boinc/project/project.xml | tar -x -C "$ctx/src"
git show "HEAD:boinc/images/appver/Containerfile" > "$ctx/Containerfile"
git show "HEAD:boinc/images/appver/publish-appver.sh" > "$ctx/publish-appver.sh"
git show "HEAD:boinc/images/appver/check_appver.py" > "$ctx/check_appver.py"
git show "HEAD:boinc/images/server/register-apps.php" > "$ctx/register-apps.php"
hold_arg=0
! $HOLD || hold_arg=1
mv "$work/sigs" "$ctx/sigs"
mkdir "$ctx/wrapper-candidate"
appver_wrapper=/usr/local/lib/usnm-boinc/docker_wrapper
appver_wrapper_pin=""
appver_binary=""
if [ "$KIND" = native ]; then
  cp "$work/$binary_name" "$ctx/wrapper-candidate/$binary_name"
  appver_binary="/opt/usnm-appver-build/wrapper-candidate/$binary_name"
  if [ -d "$work/extra" ]; then
    cp -r "$work/extra" "$ctx/wrapper-candidate/extra"
    cp "$work/extra"/* "$ctx/extra/"
  fi
elif [ -f "$work/wrapper" ]; then
  cp "$work/wrapper" "$ctx/wrapper-candidate/docker_wrapper"
  cp "$work/wrapper.pin" "$ctx/wrapper-candidate/wrapper.pin"
  appver_wrapper=/opt/usnm-appver-build/wrapper-candidate/docker_wrapper
  appver_wrapper_pin=/opt/usnm-appver-build/wrapper-candidate/wrapper.pin
fi
if [ "$SERVER_MODE" = onprem ] && [ "$KIND" = container ] && [ ! -f "$work/wrapper" ]; then
  # The on-prem build runs on the host's SERVER_IMAGE, which needn't carry the same built-in
  # wrapper as images.server, the image the wrapper was staged and signed from. Carry that
  # exact wrapper in the context instead.
  ssh_host "podman run --rm --network=none --entrypoint cat $SERVER_IMAGE /usr/local/lib/usnm-boinc/docker_wrapper" \
    > "$ctx/wrapper-candidate/docker_wrapper" && [ -s "$ctx/wrapper-candidate/docker_wrapper" ] ||
    die "can't read the signed wrapper from $SERVER_IMAGE on the signing host"
  appver_wrapper=/opt/usnm-appver-build/wrapper-candidate/docker_wrapper
fi
printf '%s' "$PUBLIC_KEY" > "$ctx/code_sign_public"
if [ "$SERVER_MODE" = onprem ]; then
  # The same context and build arguments as the ACR build, on the image the server runs, so the
  # publish step has the host's own tools and patches. The build needs no network (it stages
  # from the context, as on the signing host), and in the container podman has none to give it. The context goes in a fresh directory
  # that's removed afterwards; the image stays for the publish step.
  appver_tag="localhost/$APPVER_REPO:$APPVER_TAG"
  build_args=(--label "org.usnewsmap.source=$sha" --build-arg "KIND=$KIND" --build-arg "APP=$APP" --build-arg "VERSION=$VERSION"
    --build-arg "WORKER_IMAGE=$WORKER_IMAGE" --build-arg "PLAN_CLASS=$PLAN_CLASS" --build-arg "PLATFORM=$PLATFORM"
    --build-arg "WRAPPER_PATH=$appver_wrapper" --build-arg "WRAPPER_SHA256=$WRAPPER_SHA" --build-arg "WRAPPER_SOURCE_PIN=$appver_wrapper_pin"
    --build-arg "BINARY_PATH=$appver_binary" --build-arg "HOLD=$hold_arg")
  # shellcheck disable=SC2016 # expanded in the container
  COPYFILE_DISABLE=1 tar --no-xattrs -C "$ctx" -c . | onprem_ct 'set -euo pipefail
    . /etc/usnm-boinc/server.env
    '"$(if [ -n "$ONPREM_MANIFEST" ]; then printf 'test "$SERVER_IMAGE" = %q' "$SERVER_IMAGE"; else printf ':'; fi)"'
    d=/root/.usnm-appver-$(tr -d - < /proc/sys/kernel/random/uuid); mkdir -m 700 "$d"; trap '\''rm -rf "$d"'\'' EXIT
    tar -x -C "$d"
    podman build --pull=never --network=none --platform linux/amd64 --build-arg "SERVER_IMAGE=$SERVER_IMAGE" '"$(printf '%q ' "${build_args[@]}")"' \
      --tag '"$(printf '%q' "$appver_tag")"' --iidfile "$d/iid" --file "$d/Containerfile" "$d" > /dev/null
    cat "$d/iid"' > "$work/appver.iid" ||
    die "the app version image build failed on the on-prem server (a signature that doesn't verify fails it)"
  # Publish this build's image ID, not the tag: another build of the same version (a second
  # candidate, or a release from another machine) can move the tag before the publish runs.
  appver_image=$(tr -d '\n' < "$work/appver.iid")
  [[ $appver_image =~ ^sha256:[0-9a-f]{64}$ ]] || die "the on-prem build gave no image ID"
  echo "   $appver_image ($appver_tag)"
  if $PREPARE_ONLY; then
    if [ -n "$ARTIFACT_RECEIPT" ]; then
      python3 - "$ARTIFACT_RECEIPT" "$appver_image" "$sha" "$SERVER_IMAGE" <<'PY'
import json, os, sys
from pathlib import Path
path = Path(sys.argv[1])
staging = path.with_suffix(".new")
with open(staging, "w", opener=lambda name, flags: os.open(name, flags, 0o600)) as stream:
    json.dump(dict(schema=1, image=sys.argv[2], source_commit=sys.argv[3], server_image=sys.argv[4]), stream)
    stream.flush()
    os.fsync(stream.fileno())
os.replace(staging, path)
PY
    fi
    echo "prepared signed $APP $VERSION ($PLATFORM, $PLAN_CLASS) as $appver_image in container $ONPREM_CT; not published or registered"
    ! $HOLD || echo "the image publishes it held (deprecated)"
    echo "publish it there with: usnm-boinc-step --env $ENV_NAME --target publish --step publish --image $appver_image --wait-mins 30"
    exit 0
  fi
  echo "   publishing and verifying the signed app version"
  onprem_ct "usnm-boinc-step --env $ENV_NAME --target publish --step publish --image $(printf '%q' "$appver_image") --wait-mins 30" ||
    die "the on-prem publish step failed (its log: journalctl in container $ONPREM_CT, usnm-boinc-step-*-publish)"
  echo "published and verified $APP $VERSION ($PLATFORM, $PLAN_CLASS)"
  ! $HOLD || echo "held: deprecated, so the scheduler doesn't send it; release it with app-version-hold.php in the plan rotation step"
  # The Azure path gets this from provision-boinc.sh: the public endpoint must still answer.
  boinc_check_public_health "$work/project.xml"
  echo "release registration and public health verified; volunteer execution is a separate acceptance measurement"
  if [ -n "${ACCEPTANCE_CONFIG:-}" ]; then
    python3 boinc/scripts/acceptance.py "${acceptance_args[@]}" ||
      die "published, but client acceptance failed: NOT release-ready (see private evidence)"
    echo "release-ready: expected client execution and validated canonical output verified"
  fi
  exit 0
fi
acr_build_verified baz_build "$registry" "$APPVER_REPO:$APPVER_TAG" 1800 --platform linux/amd64 \
  --build-arg "SERVER_IMAGE=$SERVER_IMAGE" --build-arg "KIND=$KIND" --build-arg "APP=$APP" --build-arg "VERSION=$VERSION" \
  --build-arg "WORKER_IMAGE=$WORKER_IMAGE" --build-arg "PLAN_CLASS=$PLAN_CLASS" --build-arg "PLATFORM=$PLATFORM" \
  --build-arg "WRAPPER_PATH=$appver_wrapper" --build-arg "WRAPPER_SHA256=$WRAPPER_SHA" --build-arg "WRAPPER_SOURCE_PIN=$appver_wrapper_pin" \
  --build-arg "BINARY_PATH=$appver_binary" --build-arg "HOLD=$hold_arg" --file "$ctx/Containerfile" "$ctx" ||
  die "the app version image build failed (a signature that doesn't verify fails it)"
appver_image="$registry.azurecr.io/$APPVER_REPO@$(digest "$APPVER_REPO" "$APPVER_TAG")"
echo "   $appver_image"

if ! $PREPARE_ONLY; then
  echo "   deploying and verifying the signed app version"
  boinc/scripts/provision-boinc.sh --env "$ENV_NAME" --publish-image "$appver_image"
  echo "published and verified $APP $VERSION ($PLATFORM, $PLAN_CLASS)"
fi
# Recorded like build-boinc-images.sh records the server and bridge: the stack keeps the publish
# job on the selected version once this is committed.
tmp="$work/settings.json"
jq --indent 2 --arg a "$appver_image" '.images.appver = $a' "$BOINC_SETTINGS" > "$tmp" && mv "$tmp" "$BOINC_SETTINGS"
echo "wrote images.appver to $BOINC_SETTINGS: commit it through a pull request, so the next provision-boinc.sh keeps the publish job on this version"
if $PREPARE_ONLY; then
  echo "prepared signed $APP $VERSION ($PLATFORM, $PLAN_CLASS); not published or registered"
  echo "after the release PR merges, run boinc/scripts/provision-boinc.sh --env $ENV_NAME from the merged checkout"
else
  echo "release registration and public health verified; volunteer execution is a separate acceptance measurement"
fi

if [ -n "${ACCEPTANCE_CONFIG:-}" ]; then
  python3 boinc/scripts/acceptance.py "${acceptance_args[@]}" ||
    die "published, but client acceptance failed: NOT release-ready (see private evidence)"
  echo "release-ready: expected client execution and validated canonical output verified"
fi
