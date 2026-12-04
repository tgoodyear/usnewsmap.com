#!/usr/bin/env bash
# Which of this commit's image tags the registry ACR already has. A run for a
# commit that no longer moves the `main` tag must not push them again: the
# Dockerfiles' base tags move, so a second build of one commit can have another
# digest, and `usnewsmap-api:main` may still name the first one. On-prem
# serving rejects a `main` image whose commit tag names another manifest
# (scripts/onprem/serving/update-api.sh).
#
# Writes `<name>=<digest>` to GITHUB_OUTPUT for each of api, ingest and ja_ocr
# whose `usnewsmap-<name>:<GITHUB_SHA>` the registry has, and nothing for the
# others, which the run then builds. A lookup that fails for any reason counts
# as a missing tag: the build's own push then succeeds or fails the job.
set -euo pipefail
: "${ACR:?}" "${GITHUB_SHA:?}"
for name in api ingest ja-ocr; do
  image="usnewsmap-$name:$GITHUB_SHA"
  digest=$(az acr repository show --name "${ACR%%.*}" --image "$image" --query digest -o tsv 2> /dev/null || true)
  if [[ $digest =~ ^sha256:[0-9a-f]{64}$ ]]; then
    echo "::notice::$ACR already has $image ($digest); keeping it"
    echo "${name//-/_}=$digest" >> "${GITHUB_OUTPUT:-/dev/stdout}"
  else
    echo "$ACR has no $image; building it"
  fi
done
