#!/usr/bin/env bash
# Copies the Docker Hub library images listed in scripts/ci/base-images.txt to
# ghcr.io/tgoodyear/mirror/<name>:<tag>, keeping each digest (skopeo --all
# --preserve-digests copies the manifest list as it is). An image already there
# under its digest is skipped. The source is mirror.gcr.io, then Docker Hub, each
# tried a few times. Needs `skopeo login ghcr.io` first.
#
# --check (CI, every change) fails if a tracked file pulls a library image from
# mirror.gcr.io, or names a GHCR copy that isn't in the list or has no digest.
#
#   scripts/ci/base-images.sh --copy [--list FILE] [--dest REPO]
#   scripts/ci/base-images.sh --check [--list FILE] [--dest REPO]
set -euo pipefail

usage() { echo "usage: $0 --copy|--check [--list FILE] [--dest REPO]" >&2; exit 2; }
mode=
list=$(dirname "$0")/base-images.txt
dest=ghcr.io/tgoodyear/mirror
while (($#)); do
  case $1 in
    --copy) mode=copy; shift ;;
    --check) mode=check; shift ;;
    --list) list=${2:?}; shift 2 ;;
    --dest) dest=${2:?}; shift 2 ;;
    *) usage ;;
  esac
done
[[ -n $mode ]] || usage

ref_re='^([a-z0-9][a-z0-9._-]*):([A-Za-z0-9._-]+)@(sha256:[0-9a-f]{64})$'

if [[ $mode == check ]]; then
  status=0
  listed=$(grep -vE '^(#|$)' "$list")
  # The mirror is named only in prose and in this tooling, which pulls from it.
  if hits=$(git grep -nE 'mirror\.gcr\.io/library/' -- ':!scripts/ci/base-images.sh'); then
    printf '%s\n' "$hits" | sed 's/^/::error::pulls from mirror.gcr.io; use the GHCR copy (scripts\/ci\/base-images.txt): /'
    status=1
  fi
  dest_re=${dest//./\\.}
  # Only the reference itself is matched (name, tag, digest), so quotes, backticks and
  # punctuation around it in prose or YAML don't become part of it.
  while IFS= read -r hit; do
    [[ -z $hit ]] && continue
    ref=${hit##*"$dest/"}
    if [[ ! $ref =~ $ref_re ]] || ! grep -qxF "$ref" <<<"$listed"; then
      echo "::error::${hit%%:*}: $dest/$ref is not name:tag@digest from $list"
      status=1
    fi
  done < <(git grep -oE "$dest_re/[a-z0-9._-]+(:[A-Za-z0-9._-]+)?(@sha256:[0-9a-f]+)?" -- ':!scripts/ci/base-images.sh' ':!scripts/ci/base-images.txt' ':!.github/workflows/base-images.yml' | sort -u)
  exit $status
fi

status=0
# The last line counts even without a trailing newline.
while IFS= read -r line || [[ -n $line ]]; do
  [[ -z $line || $line == \#* ]] && continue
  [[ $line =~ $ref_re ]] || { echo "::error::$list: not name:tag@sha256:<digest>: $line"; status=1; continue; }
  name=${BASH_REMATCH[1]} tag=${BASH_REMATCH[2]} digest=${BASH_REMATCH[3]}
  target="$dest/$name"
  if skopeo inspect --raw "docker://$target@$digest" >/dev/null 2>&1; then
    echo "$target@$digest: already there"
    # The tag follows the pin: point it at this digest if it isn't already.
    if [[ $(skopeo inspect --raw "docker://$target:$tag" 2>/dev/null | sha256sum | cut -d' ' -f1) == "${digest#sha256:}" ]]; then
      continue
    fi
  fi
  copied=false
  for src in "mirror.gcr.io/library/$name@$digest" "docker.io/library/$name@$digest"; do
    for attempt in 1 2 3; do
      if skopeo copy --all --preserve-digests --retry-times 2 "docker://$src" "docker://$target:$tag"; then
        copied=true
        break 2
      fi
      echo "copy from $src failed (attempt $attempt)" >&2
      sleep $((attempt * 20))
    done
  done
  if ! $copied; then
    echo "::error::could not copy $name:$tag@$digest"
    status=1
    continue
  fi
  got=$(skopeo inspect --raw "docker://$target:$tag" | sha256sum | cut -d' ' -f1)
  if [[ $got != "${digest#sha256:}" ]]; then
    echo "::error::$target:$tag has sha256:$got, not $digest"
    status=1
    continue
  fi
  echo "$target:$tag@$digest: copied"
done <"$list"
exit $status
