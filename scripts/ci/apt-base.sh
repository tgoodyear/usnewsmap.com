#!/usr/bin/env bash
# The pinned apt bases of the native Tesseract build and the usnm_iris, usnm_qwen and usnm_surya
# images (#1683), as build arguments. The same pattern as scripts/ci/tesseract-base.sh (#1681).
#
#   scripts/ci/apt-base.sh --app APP [--only KEY] [--check-label docker|podman] [--lock FILE]
#   scripts/ci/apt-base.sh --app APP --print-recipe
#
# APP is native, iris, qwen or surya. Prints the lines of boinc/apps/<app>/base.lock
# (NATIVE_BASE=<image>@sha256:<digest>; IRIS_TOOLS_BASE=... and IRIS_BASE=...; QWEN_BASE=...;
# SURYA_CUDA_BASE=... and SURYA_VULKAN_BASE=...), one per line, for `--build-arg`. Prints nothing
# while the app is not pinned: the Containerfile's defaults then install from the snapshot, as
# before. With --only KEY the whole lock is still checked, and only that base is pulled, checked
# and printed: a usnm_surya build uses one of its two bases.
#
# A base records what it was built from in two labels: org.usnewsmap.debian-snapshot (native and
# iris, on Debian) or org.usnewsmap.ubuntu-snapshot (qwen and surya, on llama.cpp's Ubuntu images),
# the Containerfile's SNAPSHOT, and org.usnewsmap.apt-recipe, the sha256 of the text of the
# Containerfile's apt-* stages and of what else they install from: for iris runtime.lock, whose
# .debs apt-iris installs; for qwen and surya boinc/apps/apt-ubuntu-snapshot.sh and the llama.cpp
# image digests the stages start from (the Containerfile's LLAMA_DIGEST default, or engine.lock's
# LLAMA_DIGEST and LLAMA_VULKAN_DIGEST). --print-recipe prints it
# (.github/workflows/tesseract-base.yml sets it). --check-label pulls each pinned base with that
# tool and fails unless both labels match the checkout, so a base from another snapshot or with
# other packages fails the build. The builds check the snapshot in the base's apt sources as well,
# so a builder without either tool still fails on another snapshot.
#
# Fails on a malformed lock: an unknown or repeated key, a missing key, a value that is not a digest
# of ghcr.io/tgoodyear/usnm-tesseract-base, or an app with one base pinned but not the other.
# bash 3.2 (macOS) runs this too: no associative arrays.
set -euo pipefail

root=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
image=ghcr.io/tgoodyear/usnm-tesseract-base
app='' tool='' lock='' only='' print_recipe=false

die() { echo "apt-base.sh: $*" >&2; exit 1; }
usage() { die "usage: scripts/ci/apt-base.sh --app native|iris|qwen|surya [--only KEY] [--check-label docker|podman] [--lock FILE] | --app native|iris|qwen|surya --print-recipe"; }
while [ $# -gt 0 ]; do
  case $1 in
    --app) [ $# -ge 2 ] || usage; app=$2; shift 2 ;;
    --check-label) [ $# -ge 2 ] || usage; tool=$2; shift 2 ;;
    --lock) [ $# -ge 2 ] || usage; lock=$2; shift 2 ;;
    --only) [ $# -ge 2 ] || usage; only=$2; shift 2 ;;
    --print-recipe) print_recipe=true; shift ;;
    *) usage ;;
  esac
done

case $app in
  native) keys='NATIVE_BASE' distro=debian ;;
  iris) keys='IRIS_TOOLS_BASE IRIS_BASE' distro=debian ;;
  qwen) keys='QWEN_BASE' distro=ubuntu ;;
  surya) keys='SURYA_CUDA_BASE SURYA_VULKAN_BASE' distro=ubuntu ;;
  *) usage ;;
esac
if [ -n "$only" ]; then
  case " $keys " in *" $only "*) ;; *) die "--only $only is not a base of $app ($keys)" ;; esac
fi
case $tool in '' | docker | podman) ;; *) usage ;; esac
dir=$root/boinc/apps/$app
containerfile=$dir/Containerfile
[ -n "$lock" ] || lock=$dir/base.lock

# The text of the apt-* stages, from each `FROM ... AS apt-...` line to the next FROM, without
# comments or blank lines, then runtime.lock's hash for iris, and for qwen and surya the install
# script's hash and the llama.cpp digests.
recipe() {
  local text sum
  text=$(awk '/^FROM /{on = ($0 ~ / AS apt-[a-z-]+$/)} on && !/^#/ && NF' "$containerfile")
  [ -n "$text" ] || die "no apt-* stages in $containerfile"
  if [ "$app" = iris ]; then
    sum=$(sha256 < "$dir/runtime.lock")
    text="$text"$'\n'"runtime.lock $sum"
  fi
  if [ "$distro" = ubuntu ]; then
    local llama
    sum=$(sha256 < "$root/boinc/apps/apt-ubuntu-snapshot.sh")
    if [ "$app" = qwen ]; then
      llama=$(grep -E '^ARG LLAMA_DIGEST=sha256:[0-9a-f]{64}$' "$containerfile") || die "no ARG LLAMA_DIGEST=sha256:<64 hex> in $containerfile"
    else
      llama=$(grep -E '^LLAMA_(VULKAN_)?DIGEST=sha256:[0-9a-f]{64}$' "$dir/engine.lock") || true
      [ "$(grep -c . <<< "$llama")" -eq 2 ] || die "$dir/engine.lock must have LLAMA_DIGEST and LLAMA_VULKAN_DIGEST"
    fi
    text="$text"$'\n'"apt-ubuntu-snapshot.sh $sum"$'\n'"$llama"
  fi
  printf '%s\n' "$text" | sha256
}
sha256() {
  if command -v sha256sum > /dev/null; then sha256sum | cut -d' ' -f1; else shasum -a 256 | cut -d' ' -f1; fi
}
if $print_recipe; then
  [ -z "$tool" ] && [ -z "$only" ] || usage
  recipe
  exit 0
fi

[ -f "$lock" ] || die "no lock file $lock"
seen=
while IFS= read -r line || [ -n "$line" ]; do
  case $line in '' | '#'*) continue ;; esac
  [[ $line =~ ^([A-Z_]+)=(.*)$ ]] || die "unexpected line in $lock: $line"
  key=${BASH_REMATCH[1]} value=${BASH_REMATCH[2]}
  case " $keys " in *" $key "*) ;; *) die "unexpected key in $lock for $app: $key" ;; esac
  case " $seen " in *" $key "*) die "$key is repeated in $lock" ;; esac
  seen="$seen $key"
  [ -z "$value" ] || [[ $value =~ ^ghcr\.io/tgoodyear/usnm-tesseract-base@sha256:[0-9a-f]{64}$ ]] ||
    die "$key must be $image@sha256:<64 hex> or empty, not $value"
  printf -v "pin_$key" '%s' "$value"
done < "$lock"

pinned=0
for key in $keys; do
  case " $seen " in *" $key "*) ;; *) die "$lock has no $key line" ;; esac
  var=pin_$key
  if [ -n "${!var}" ]; then pinned=$((pinned + 1)); fi
done
[ "$pinned" -gt 0 ] || exit 0
[ "$pinned" -eq "$(wc -w <<< "$keys")" ] || die "$app pins some of its bases but not all: pin them all or none"
[ -z "$only" ] || keys=$only

# label TOOL REF NAME: the image's label NAME, empty if it has none.
label() {
  if [ "$1" = docker ]; then
    docker image inspect --format "{{index .Config.Labels \"$3\"}}" "$2"
  else
    podman image inspect --format "{{index .Labels \"$3\"}}" "$2"
  fi
}
if [ -n "$tool" ]; then
  snapshot=$(sed -n 's/^ARG SNAPSHOT=//p' "$containerfile")
  [[ $snapshot =~ ^[0-9]{8}T[0-9]{6}Z$ ]] || die "no ARG SNAPSHOT=<date> in $containerfile"
  want_recipe=$(recipe)
  if [ "$distro" = debian ]; then distro_name=Debian; else distro_name=Ubuntu; fi
  for key in $keys; do
    var=pin_$key
    ref=${!var}
    "$tool" pull --quiet --platform linux/amd64 "$ref" > /dev/null || die "can't pull $ref"
    got=$(label "$tool" "$ref" "org.usnewsmap.$distro-snapshot")
    [ "$got" = "$snapshot" ] ||
      die "$ref was built from $distro_name snapshot '$got', not the Containerfile's SNAPSHOT=$snapshot: rebuild the bases (tesseract-base.yml) and pin them"
    got=$(label "$tool" "$ref" org.usnewsmap.apt-recipe)
    [ "$got" = "$want_recipe" ] ||
      die "$ref was built from other apt stages ('$got', not $want_recipe): rebuild the bases (tesseract-base.yml) and pin them"
  done
fi
for key in $keys; do
  var=pin_$key
  printf '%s=%s\n' "$key" "${!var}"
done
