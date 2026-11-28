#!/bin/sh
# Daily language table for the OCR dashboard (docs/operations/onprem-ocr.md, "Languages table"):
# runs scripts/corpus/language_reads.py over the release the lake's reference/current.json names
# (index_version, read on every run, so a new release is picked up without editing the unit).
# Writes <out>/language-reads.json and language-reads.md: both are generated beside them under
# temporary names and renamed into place only when both are complete, so a run that fails (counts
# that don't reconcile, a write error) changes neither. Reads the lake only.
#   language-reads.sh [--lake /srv/usnm-lake] [--out /srv/usnm-lake/ocrdash]
#     [--python python3] [--script /opt/usnm-language-reads/language_reads.py]
set -eu
LAKE=/srv/usnm-lake
OUT=
PY=python3
SCRIPT=$(dirname "$0")/language_reads.py
while [ $# -gt 0 ]; do
  case "$1" in
    --lake) LAKE=$2; shift 2 ;;
    --out) OUT=$2; shift 2 ;;
    --python) PY=$2; shift 2 ;;
    --script) SCRIPT=$2; shift 2 ;;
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
# Both files are generated under temporary names and published by rename only once both exist,
# Markdown first, so a failed run leaves the previous JSON (what the dashboard reads) in place.
tmp_json=$OUT/.language-reads.json.new
tmp_md=$OUT/.language-reads.md.new
"$PY" -I "$SCRIPT" --release "$release" --lake "$LAKE/curated" \
  --out "$tmp_json" --markdown "$tmp_md"
[ -s "$tmp_json" ] && [ -s "$tmp_md" ] || { echo "error: the generator left no output" >&2; exit 1; }
mv -f "$tmp_md" "$OUT/language-reads.md"
mv -f "$tmp_json" "$OUT/language-reads.json"
