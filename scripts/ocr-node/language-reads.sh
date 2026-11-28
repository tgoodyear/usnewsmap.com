#!/bin/sh
# Daily language table for the OCR dashboard (docs/operations/onprem-ocr.md, "Languages table"):
# runs scripts/corpus/language_reads.py over the release the lake's reference/current.json names
# (index_version, read on every run, so a new release is picked up without editing the unit).
# Writes <out>/language-reads.json (the script replaces it atomically) and language-reads.md
# (written beside it under a temporary name, then renamed). If the counts don't reconcile the
# script exits non-zero and neither file changes. Reads the lake only.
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
tmp_md=$OUT/.language-reads.md.tmp
"$PY" -I "$SCRIPT" --release "$release" --lake "$LAKE/curated" \
  --out "$OUT/language-reads.json" --markdown "$tmp_md"
mv -f "$tmp_md" "$OUT/language-reads.md"
