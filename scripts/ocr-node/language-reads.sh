#!/bin/sh
# Daily language table for the OCR dashboard (docs/operations/onprem-ocr.md, "Languages table"):
# runs scripts/corpus/language_reads.py over the release the lake's reference/current.json names
# (index_version, read on every run, so a new release is picked up without editing the unit).
# Writes <out>/language-reads.json and language-reads.md. Both are generated in a staging directory
# of this run's own inside <out>, then renamed into place, Markdown first. A run whose generation
# fails (counts that don't reconcile, a write error) changes neither file and leaves its staging
# directory for inspection. If the final JSON rename fails (very unlikely), the Markdown can be one
# run ahead of the JSON; the JSON the dashboard reads is always a complete file. One run at a time
# (flock on <out>/.language-reads.lock); a run that finds another running exits 0. Reads the lake only.
#   language-reads.sh [--lake /srv/usnm-lake] [--out /srv/usnm-lake/ocrdash]
#     [--python python3] [--script /opt/usnm-language-reads/language_reads.py]
#     [--check-site https://check.usnewsmap.com | --check-site '']
# --check-site is where the line-reading column comes from (the site's public export); empty leaves the
# column out. An unreachable site leaves it empty for that run and the rest of the table is still written.
set -eu
LAKE=/srv/usnm-lake
OUT=
PY=python3
SCRIPT=$(dirname "$0")/language_reads.py
CHECK_SITE=https://check.usnewsmap.com
while [ $# -gt 0 ]; do
  case "$1" in
    --lake) LAKE=$2; shift 2 ;;
    --out) OUT=$2; shift 2 ;;
    --python) PY=$2; shift 2 ;;
    --script) SCRIPT=$2; shift 2 ;;
    --check-site) CHECK_SITE=$2; shift 2 ;;
    *) echo "error: unknown option $1" >&2; exit 2 ;;
  esac
done
[ -n "$OUT" ] || OUT=$LAKE/ocrdash
[ -d "$OUT" ] || { echo "error: no output directory $OUT" >&2; exit 1; }
version=$(jq -er .index_version "$LAKE/reference/current.json")
case $version in
  *[!A-Za-z0-9._-]*|.*|"") echo "error: index_version '$version' is not a plain name" >&2; exit 1 ;;
esac
release=$LAKE/reference/$version
[ -f "$release/titles.json" ] || { echo "error: $release has no titles.json" >&2; exit 1; }
echo "release $version"
exec 9>"$OUT/.language-reads.lock"
if ! flock -n 9; then
  echo "another run holds $OUT/.language-reads.lock; leaving it to finish"
  exit 0
fi
stage=$(mktemp -d "$OUT/.language-reads.XXXXXX")
set -- --release "$release" --lake "$LAKE/curated" --out "$stage/language-reads.json" --markdown "$stage/language-reads.md"
[ -z "$CHECK_SITE" ] || set -- "$@" --check-site "$CHECK_SITE"
"$PY" -I "$SCRIPT" "$@"
[ -s "$stage/language-reads.json" ] && [ -s "$stage/language-reads.md" ] ||
  { echo "error: the generator left no output in $stage" >&2; exit 1; }
mv -f "$stage/language-reads.md" "$OUT/language-reads.md"
mv -f "$stage/language-reads.json" "$OUT/language-reads.json"
rmdir "$stage"
