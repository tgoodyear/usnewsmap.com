#!/usr/bin/env bash
# Push scans the fetcher already holds to the BOINC hand-off container (#469,
# docs/boinc/server/scan-cache-handoff.md#one-page-from-the-scan-cache), for the hand-off job's export. Runs in the
# scan-fetch container, signed in as its Arc machine identity
# (az login --identity --allow-no-subscriptions), which has the hand-off writer role on the
# container and nothing else there. It reads /tank/ocr and asks LoC for nothing.
#
#   push-boinc-scan.sh --account <exchange account> --scan /tank/ocr/scans/keep/<batch>/.../<seq>.jp2 \
#     [--scan ...] [--manifest /tank/ocr/manifests/<version>/manifest.parquet]
#     [--scans-root /tank/ocr/scans] [--manifests-root /tank/ocr/manifests] [--what-if]
#   push-boinc-scan.sh --account <exchange account> --keep-page <batch>/<lccn>/<date>/<edition>/<seq> ...
#     [--skip-truncated] [--journaled-scan <page>=<digest> ...]
#
# --keep-page names a page by where the fetcher files it (keep/<that path>.jp2 or .jpg), for
# pages that came off the work queues, whose scan format nobody has said. The fetcher's buffer
# set (buffer/<that path>, the same layout) is tried after keep: a page it fetched for a queued
# OCR request is there (#1055). Either way the scan goes up as scans/keep/<that path>.<ext>,
# the name the hand-off export takes, and the upload is a copy, so evicting the buffer scan later
# can't take it from the hand-off (except with --in-place, below). It pushes each one it finds, prints `pushed keep/<that
# path>.<ext>` for it on stdout, prints `missing <page>` for
# one with no cached scan, and then exits 3 if any was missing, so the caller can hand that
# message back to the queue. It may be given with --scan.
#
# A page is only called missing while the scan store is there (#1698). The run stops with exit 1,
# names no page as missing and sends nothing when --scans-root holds no scans at all, when the
# batch of a page not found is a link that leads nowhere (the store it is in is not mounted), or when
# more than 20 of the --keep-page pages are not found. If their scans really are lost,
# USNM_PUSH_MAX_MISSING=<number> in the environment allows more.
#
# --skip-truncated (#1457) checks each --keep-page JP2's headers first
# (boinc/scripts/onprem/quality-feed/quality_feed.py jp2-check; Python 3, no network): one cut
# short at its source, which LoC holds as it is, is not pushed, and is named as `truncated <page>
# <reason>` instead, with exit 3 as for a missing page, so the caller can keep it from OCR. Only
# a JP2 that is what its sidecar records (size, sha256, the bag's md5) is judged: a copy damaged
# here is pushed as before, with a warning, and export's own check against the sidecar stops it.
#
# --journaled-scan (#1698) is for a --keep-page page that has a job already. The job's id comes from its
# scan, so an export of other bytes would make a second job for the page. <digest> is the sha256 of the
# scan's url, iiif_base, sha256, size and md5 (empty if it has none) as the job has them, one a line
# with a newline after each. Of the page's files (keep/, then buffer/, each .jp2, then .jpg) the first
# that is that scan, with a sidecar that says so, is pushed. When none is, the page is not pushed, its
# staged copy stays as it is, and it is named as `changed <page>`, with exit 3 as for a missing page. What
# is staged or sent is a copy that was checked itself (stage_scans.py).
#
# --to-onprem (#1116) sends the --keep-page scans to the BOINC host instead of the container: a
# tar of copies, named keep/<that path>.<ext> with their sidecars, piped to the controller's step
# command (each word given with --onprem-step-arg, in order: the ssh command up to its `--`) as
# `--env <--onprem-env> --target scans --step receive`. Nothing goes to Azure then, and
# --manifest is not uploaded (a queue-fed export doesn't read it). It prints the same `pushed` and
# `missing` lines once the host has every file.
#
# --onprem-stage <dir> (with --to-onprem) is for a controller that has the BOINC host's staging
# tree (onprem-step.sh, USNM_BOINC_SCAN_STAGE) as a directory of its own: stage_scans.py, beside
# this script, copies each scan and sidecar there under the same keep/ name, and no tar goes over
# the step command (no --onprem-step-arg is needed). Where the cache and the stage share a ZFS
# pool the copy shares the scan's blocks, so nothing is read or written twice.
#
# --in-place <dir> (with --onprem-stage; one or more) names the scan directories, each holding
# keep/ and buffer/, that the BOINC host also mounts read-only and lists in its kept-scans file
# (#2653). A page whose scan and sidecar really are in one of them, whatever links lead there, is
# not staged: the export reads the original. Its line is the same `pushed keep/<that path>.<ext>`.
# Any other page is staged, and so is:
#   - a page with a staged copy already, which the export takes first and which may be older;
#   - a page with more than one original in the directories;
#   - every page while one of the directories is not there, since it may hold another original;
#   - every Penn State page (psu_), whose cached file can change under the same name.
#
# Each --scan goes up with its sidecar (<scan>.json) as scans/<path under --scans-root>, and
# --manifest as manifests/<path under --manifests-root> (the hand-off job's HANDOFF_MANIFEST),
# so each manifest snapshot keeps its own name. A blob already there with the same size is
# left as it is (the fetcher never rewrites a scan or a snapshot), so a second run is safe;
# one with another size stops the run. --what-if prints the uploads.
set -euo pipefail
usage() { awk 'NR == 1 { next } !/^#/ { exit } { sub(/^# ?/, ""); print }' "$0" >&2; exit 2; }
ACCOUNT="" MANIFEST="" SCANS_ROOT=/tank/ocr/scans MANIFESTS_ROOT=/tank/ocr/manifests WHAT_IF=false
SCANS=() KEEP_PAGES=() TO_ONPREM=false ONPREM_ENV=prod STEP_CMD=() SKIP_TRUNCATED=false ONPREM_STAGE="" IN_PLACE=()
JOURNALED=()
while [ $# -gt 0 ]; do
  case $1 in
    --account) [ $# -ge 2 ] || usage; ACCOUNT=$2; shift 2 ;;
    --scan) [ $# -ge 2 ] || usage; SCANS+=("$2"); shift 2 ;;
    --keep-page) [ $# -ge 2 ] || usage; KEEP_PAGES+=("$2"); shift 2 ;;
    --manifest) [ $# -ge 2 ] || usage; MANIFEST=$2; shift 2 ;;
    --scans-root) [ $# -ge 2 ] || usage; SCANS_ROOT=${2%/}; shift 2 ;;
    --manifests-root) [ $# -ge 2 ] || usage; MANIFESTS_ROOT=${2%/}; shift 2 ;;
    --what-if) WHAT_IF=true; shift ;;
    --to-onprem) TO_ONPREM=true; shift ;;
    --onprem-step-arg) [ $# -ge 2 ] || usage; STEP_CMD+=("$2"); shift 2 ;;
    --onprem-env) [ $# -ge 2 ] || usage; ONPREM_ENV=$2; shift 2 ;;
    --onprem-stage) [ $# -ge 2 ] || usage; ONPREM_STAGE=${2%/}; shift 2 ;;
    --in-place) [ $# -ge 2 ] || usage; IN_PLACE+=("${2%/}"); shift 2 ;;
    --skip-truncated) SKIP_TRUNCATED=true; shift ;;
    --journaled-scan) [ $# -ge 2 ] || usage; JOURNALED+=("$2"); shift 2 ;;
    -h | --help) usage ;;
    *) echo "error: unknown argument: $1" >&2; usage ;;
  esac
done
die() { echo "error: $*" >&2; exit 1; }
MAX_MISSING=${USNM_PUSH_MAX_MISSING:-20}
[[ $MAX_MISSING =~ ^[0-9]{1,6}$ ]] || die "USNM_PUSH_MAX_MISSING is a number of pages"
[ -n "$ACCOUNT" ] && { [ ${#SCANS[@]} -gt 0 ] || [ ${#KEEP_PAGES[@]} -gt 0 ] || [ -n "$MANIFEST" ]; } || usage
[[ $ACCOUNT =~ ^[a-z0-9]{3,24}$ ]] || die "--account is a storage account name"
CONTAINER=boinc-handoff
# Blob names are /-separated segments of [A-Za-z0-9._-], starting with a letter or digit
# (usnm_store::validate_path), so the hand-off job can copy them.
segments='^[A-Za-z0-9][A-Za-z0-9._-]*(/[A-Za-z0-9][A-Za-z0-9._-]*)*$'
uploads=() missing=() staged=() unstaged=() pushed=() found_pages=() truncated=() changed=()
[ -z "$ONPREM_STAGE" ] || $TO_ONPREM || die "--onprem-stage goes with --to-onprem"
[ ${#IN_PLACE[@]} -eq 0 ] || [ -n "$ONPREM_STAGE" ] || die "--in-place goes with --onprem-stage"
for dir in ${IN_PLACE[@]+"${IN_PLACE[@]}"}; do
  [[ $dir =~ ^/[A-Za-z0-9_./-]+$ ]] && [[ $dir != *..* ]] || die "--in-place is an absolute directory"
done
if $TO_ONPREM; then
  if [ -n "$ONPREM_STAGE" ]; then
    [[ $ONPREM_STAGE =~ ^/[A-Za-z0-9_./-]+$ ]] && [[ $ONPREM_STAGE != *..* ]] ||
      die "--onprem-stage is an absolute directory"
    [ ${#STEP_CMD[@]} -eq 0 ] || die "--onprem-stage sends nothing over the step command (no --onprem-step-arg)"
    $WHAT_IF || [ -d "$ONPREM_STAGE" ] || die "--onprem-stage $ONPREM_STAGE is not a directory here"
  else
    [ ${#STEP_CMD[@]} -gt 0 ] || die "--to-onprem needs the step command (--onprem-step-arg ...) or --onprem-stage"
  fi
  [ ${#SCANS[@]} -eq 0 ] || die "--to-onprem takes --keep-page pages only"
  [[ $ONPREM_ENV =~ ^[a-z][a-z0-9-]{0,30}$ ]] || die "--onprem-env is an environment name"
fi
declare -A digests=()
for j in ${JOURNALED[@]+"${JOURNALED[@]}"}; do
  [[ $j =~ ^([^=]+)=([0-9a-f]{64})$ ]] || die "--journaled-scan is <page>=<sha256>"
  [[ " ${KEEP_PAGES[*]-} " == *" ${BASH_REMATCH[1]} "* ]] ||
    die "--journaled-scan ${BASH_REMATCH[1]} is not a --keep-page page"
  digests[${BASH_REMATCH[1]}]=${BASH_REMATCH[2]}
done
stager="$(dirname "${BASH_SOURCE[0]}")/stage_scans.py" candidates=()
# A page the fetcher filed under keep/ (or, failing that, buffer/) is pushed under its keep/ name.
for p in ${KEEP_PAGES[@]+"${KEEP_PAGES[@]}"}; do
  [[ $p =~ ^[a-z]{2,10}_[A-Za-z0-9_]+/[A-Za-z0-9_-]+/[0-9]{4}-[0-9]{2}-[0-9]{2}/[0-9]+/[0-9]+$ ]] ||
    die "--keep-page $p is <batch>/<lccn>/<date>/<edition>/<seq>"
  found="" name=""
  for set in keep buffer; do
    for ext in jp2 jpg; do
      f="$SCANS_ROOT/$set/$p.$ext"
      [ -f "$f" ] && [ ! -L "$f" ] && [ -f "$f.json" ] || continue
      [ -n "$found" ] || found=$f name=keep/$p.$ext
      [ -n "${digests[$p]-}" ] || break 2
      candidates+=("$p"$'\t'"${digests[$p]}"$'\t'"$f")
    done
  done
  if [ -n "$found" ]; then found_pages+=("$p" "$found" "$name"); else missing+=("$p"); fi
done
# An unmounted store leaves no directory, or empty ones, and every page would look missing. This reads
# no further than the first scan.
if [ ${#missing[@]} -gt 0 ] && [ ${#found_pages[@]} -eq 0 ] &&
  [ -z "$(find -L "$SCANS_ROOT/keep" "$SCANS_ROOT/buffer" -type f \( -name '*.jp2' -o -name '*.jpg' \) \
    -print -quit 2> /dev/null)" ]; then
  die "the scan store $SCANS_ROOT holds no scans: is it mounted?"
fi
for p in ${missing[@]+"${missing[@]}"}; do
  for set in keep buffer; do
    f="$SCANS_ROOT/$set/${p%%/*}"
    if [ -L "$f" ] && [ ! -e "$f" ]; then die "$f is a link that leads nowhere: is the other scan store mounted?"; fi
  done
done
[ ${#missing[@]} -le "$MAX_MISSING" ] ||
  die "${#missing[@]} of ${#KEEP_PAGES[@]} scans are missing, more than $MAX_MISSING: is the whole scan store there?"
# Before anything is staged or sent: a page whose job was made from a scan that is not here is left out.
if [ ${#candidates[@]} -gt 0 ]; then
  out=$(printf '%s\n' "${candidates[@]}" | python3 "$stager" --match) || die "can't compare the scans with their jobs"
  declare -A matched=()
  while IFS=$'\t' read -r p f; do [ -z "$p" ] || matched[$p]=$f; done <<< "$out"
  if [ ${#matched[@]} -gt 0 ] && [ -z "$ONPREM_STAGE" ] && ! $WHAT_IF; then
    # The cache can get another scan before this one is sent, so what is sent is a checked copy.
    checked=$(mktemp -d)
    trap 'rm -rf "$checked" ${tree:+"$tree"}' EXIT
    out=$(for p in "${!matched[@]}"; do
      printf '%s\tkeep/%s\tjournaled=%s\n' "${matched[$p]}" "$p.${matched[$p]##*.}" "${digests[$p]}"
    done | python3 "$stager" --stage "$checked" --no-prune) || die "can't copy the scans that have jobs"
    for p in "${!matched[@]}"; do matched[$p]="$checked/keep/$p.${matched[$p]##*.}"; done
    while read -r _ name; do [ -z "$name" ] || { p=${name#keep/} && unset "matched[${p%.*}]"; }; done <<< "$out"
  fi
  kept=()
  for ((i = 0; i < ${#found_pages[@]}; i += 3)); do
    p=${found_pages[i]}
    if [ -z "${digests[$p]-}" ]; then
      kept+=("${found_pages[@]:i:3}")
    elif [ -n "${matched[$p]-}" ]; then
      kept+=("$p" "${matched[$p]}" "keep/$p.${matched[$p]##*.}")
    else
      changed+=("$p")
    fi
  done
  found_pages=(${kept[@]+"${kept[@]}"})
fi
# One line a JP2, in order: `ok`, or `truncated` and a tab and why.
checks=()
if $SKIP_TRUNCATED; then
  jp2s=()
  for ((i = 1; i < ${#found_pages[@]}; i += 3)); do
    [[ ${found_pages[i]} == *.jp2 ]] && jp2s+=(--scan "${found_pages[i]}")
  done
  if [ ${#jp2s[@]} -gt 0 ]; then
    feed="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../boinc/scripts/onprem/quality-feed" && pwd)/quality_feed.py"
    out=$(python3 "$feed" jp2-check --verify-sidecar "${jp2s[@]}") || die "can't check the JP2s' headers"
    while IFS= read -r line; do checks+=("$line"); done <<< "$out"
    [ ${#checks[@]} -eq $((${#jp2s[@]} / 2)) ] || die "the JP2 check did not answer for every scan"
  fi
fi
j=0
for ((i = 0; i < ${#found_pages[@]}; i += 3)); do
  p=${found_pages[i]} found=${found_pages[i + 1]} name=${found_pages[i + 2]}
  if $SKIP_TRUNCATED && [[ $found == *.jp2 ]]; then
    check=${checks[j]} j=$((j + 1))
    [[ $check == ok || $check == truncated$'\t'* || $check == unverified$'\t'* ]] ||
      die "the JP2 check said: $check"
    if [[ $check == unverified$'\t'* ]]; then
      echo "warning: $name doesn't match its sidecar (${check#unverified$'\t'}); not checked" >&2
    elif [[ $check == truncated$'\t'* ]]; then
      truncated+=("$p ${check#truncated$'\t'}")
      continue
    fi
  fi
  if $TO_ONPREM; then
    staged+=("$found" "$name") pushed+=("$name")
  else
    uploads+=("$found" "scans/$name" "$found.json" "scans/$name.json")
    echo "pushed $name"
  fi
done
# Leaves in `staged` only the pages the export can't read where they are, and puts the others in
# `unstaged`: stage_scans.py stages one of those too if the stage turns out to have a copy of it.
# The limits are stage_scans.py's, and handoff-job.sh has them too.
SCAN_CAP=$((64 * 1024 * 1024)) SIDECAR_CAP=$((64 * 1024))
if [ ${#IN_PLACE[@]} -gt 0 ] && [ ${#staged[@]} -gt 0 ]; then
  roots=() files=() reals=() copies=() all_there=true
  for dir in "${IN_PLACE[@]}"; do
    if real=$(realpath -e -- "$dir" 2> /dev/null) && { [ -d "$real/keep" ] || [ -d "$real/buffer" ]; }; then
      roots+=("$real")
    else
      echo "warning: --in-place $dir is not there: every scan is staged" >&2
      all_there=false
    fi
  done
  for ((i = 0; i < ${#staged[@]}; i += 2)); do files+=("${staged[i]}" "${staged[i]}.json"); done
  mapfile -t reals < <(realpath -e -- "${files[@]}")
  mapfile -t sizes < <(stat -L -c %s -- "${files[@]}")
  # A file that went away has no line here, and then every page is staged.
  if $all_there && [ ${#reals[@]} -eq ${#files[@]} ] && [ ${#sizes[@]} -eq ${#files[@]} ]; then
    for ((i = 0; i < ${#staged[@]}; i += 2)); do
      name=${staged[i + 1]} here=false other=false
      for root in "${roots[@]}"; do
        for set in keep buffer; do
          f="$root/$set/${name#keep/}"
          if [ "${reals[i]}" = "$f" ] && [ "${reals[i + 1]}" = "$f.json" ]; then
            here=true
          elif [ -e "$f" ] && ! { [ "$f" -ef "${reals[i]}" ] && [ "$f.json" -ef "${reals[i + 1]}" ]; }; then
            # Another scan, or this one with a sidecar of its own: the export would refuse the two.
            other=true
          fi
        done
      done
      # stage_scans.py refuses a file over its limits, so such a page still goes to it.
      if [ "${sizes[i]}" -gt "$SCAN_CAP" ] || [ "${sizes[i + 1]}" -gt "$SIDECAR_CAP" ]; then other=true; fi
      # Whether an older copy is staged is for stage_scans.py to say: it looks under its lock.
      if ! $here || $other || [[ $name == keep/psu_* ]]; then
        copies+=("${staged[i]}" "$name")
      else
        unstaged+=("${staged[i]}" "$name")
      fi
    done
    staged=(${copies[@]+"${copies[@]}"})
  fi
  echo "$((${#pushed[@]} - ${#staged[@]} / 2)) scans are read in place" >&2
fi
if $TO_ONPREM && [ -n "$ONPREM_STAGE" ]; then
  # With nothing to stage the helper still does the prune if that is overdue.
  if [ ${#pushed[@]} -gt 0 ]; then
    if $WHAT_IF; then
      echo "would stage $((${#staged[@]} / 2)) scans in $ONPREM_STAGE"
    else
      # stage_line <scan> <name> [<tab>in-place]
      stage_line() {
        local p=${2#keep/} digest=""
        p=${p%.*}
        [ -z "${digests[$p]-}" ] || digest=$'\t'journaled=${digests[$p]}
        printf '%s\t%s%s%s\n' "$1" "$2" "${3-}" "$digest"
      }
      out=$({
        for ((i = 0; i < ${#staged[@]}; i += 2)); do stage_line "${staged[i]}" "${staged[i + 1]}"; done
        for ((i = 0; i < ${#unstaged[@]}; i += 2)); do
          stage_line "${unstaged[i]}" "${unstaged[i + 1]}" $'\tin-place'
        done
      } | python3 "$stager" --stage "$ONPREM_STAGE") || die "the scans were not all staged in $ONPREM_STAGE"
      # `changed <name>` for one that was replaced in the cache after the check above.
      kept=()
      for name in "${pushed[@]}"; do
        p=${name#keep/}
        if [[ $'\n'$out$'\n' == *$'\n'"changed $name"$'\n'* ]]; then changed+=("${p%.*}"); else kept+=("$name"); fi
      done
      pushed=(${kept[@]+"${kept[@]}"})
    fi
  fi
  for name in ${pushed[@]+"${pushed[@]}"}; do echo "pushed $name"; done
  for p in ${missing[@]+"${missing[@]}"}; do echo "missing $p"; done
  for t in ${truncated[@]+"${truncated[@]}"}; do echo "truncated $t"; done
  for p in ${changed[@]+"${changed[@]}"}; do echo "changed $p"; done
  [ ${#missing[@]} -eq 0 ] && [ ${#truncated[@]} -eq 0 ] && [ ${#changed[@]} -eq 0 ] || exit 3
  exit 0
fi
if $TO_ONPREM; then
  if [ ${#staged[@]} -gt 0 ]; then
    # Links named as the host files them; tar -h archives the files they point to.
    tree=$(mktemp -d)
    trap 'rm -rf "$tree" ${checked:+"$checked"}' EXIT
    for ((i = 0; i < ${#staged[@]}; i += 2)); do
      file=${staged[i]} name=${staged[i + 1]}
      mkdir -p "$tree/$(dirname "$name")"
      ln -s "$file" "$tree/$name"
      ln -s "$file.json" "$tree/$name.json"
    done
    if $WHAT_IF; then
      echo "would send $((${#staged[@]} / 2)) scans to: ${STEP_CMD[*]} --env $ONPREM_ENV --target scans --step receive"
    else
      COPYFILE_DISABLE=1 tar -C "$tree" -chf - keep |
        "${STEP_CMD[@]}" --env "$ONPREM_ENV" --target scans --step receive --wait-mins 30 >&2 ||
        die "the BOINC host did not take the scans"
    fi
    for ((i = 1; i < ${#staged[@]}; i += 2)); do echo "pushed ${staged[i]}"; done
  fi
  for p in ${missing[@]+"${missing[@]}"}; do echo "missing $p"; done
  for t in ${truncated[@]+"${truncated[@]}"}; do echo "truncated $t"; done
  for p in ${changed[@]+"${changed[@]}"}; do echo "changed $p"; done
  [ ${#missing[@]} -eq 0 ] && [ ${#truncated[@]} -eq 0 ] && [ ${#changed[@]} -eq 0 ] || exit 3
  exit 0
fi
for s in ${SCANS[@]+"${SCANS[@]}"}; do
  case $s in "$SCANS_ROOT"/*) ;; *) die "--scan $s is not under $SCANS_ROOT" ;; esac
  [ -f "$s" ] && [ ! -L "$s" ] || die "--scan $s is not a regular file"
  [ -f "$s.json" ] || die "--scan $s has no sidecar $s.json"
  rel=${s#"$SCANS_ROOT"/}
  [[ $rel =~ $segments ]] && [[ $rel != *..* ]] || die "--scan $s: its path has characters a blob name can't take"
  uploads+=("$s" "scans/$rel" "$s.json" "scans/$rel.json")
  [ ${#KEEP_PAGES[@]} -eq 0 ] || echo "pushed $rel"
done
if [ -n "$MANIFEST" ]; then
  case $MANIFEST in "$MANIFESTS_ROOT"/*) ;; *) die "--manifest $MANIFEST is not under $MANIFESTS_ROOT" ;; esac
  [ -f "$MANIFEST" ] && [ ! -L "$MANIFEST" ] || die "--manifest $MANIFEST is not a regular file"
  rel=${MANIFEST#"$MANIFESTS_ROOT"/}
  [[ $rel =~ $segments ]] && [[ $rel != *..* ]] || die "--manifest $MANIFEST: its path has characters a blob name can't take"
  uploads+=("$MANIFEST" "manifests/$rel")
fi
command -v az > /dev/null || die "az is not installed"
for ((i = 0; i < ${#uploads[@]}; i += 2)); do
  file=${uploads[i]} blob=${uploads[i + 1]}
  if $WHAT_IF; then
    echo "would upload $file to $CONTAINER/$blob"
    continue
  fi
  size=$(az storage blob show --auth-mode login --account-name "$ACCOUNT" --container-name "$CONTAINER" \
    --name "$blob" --query properties.contentLength -o tsv --only-show-errors 2> /dev/null) || size=""
  if [ -n "$size" ]; then
    [ "$size" = "$(wc -c < "$file" | tr -d ' ')" ] || die "$CONTAINER/$blob is already there with another size ($size bytes)"
    echo "already there: $CONTAINER/$blob" >&2
    continue
  fi
  az storage blob upload --auth-mode login --account-name "$ACCOUNT" --container-name "$CONTAINER" \
    --name "$blob" --file "$file" --no-progress --only-show-errors -o none || die "can't upload $file"
  echo "uploaded $CONTAINER/$blob" >&2
done
for p in ${missing[@]+"${missing[@]}"}; do echo "missing $p"; done
for t in ${truncated[@]+"${truncated[@]}"}; do echo "truncated $t"; done
for p in ${changed[@]+"${changed[@]}"}; do echo "changed $p"; done
[ ${#missing[@]} -eq 0 ] && [ ${#truncated[@]} -eq 0 ] && [ ${#changed[@]} -eq 0 ] || exit 3
