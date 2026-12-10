#!/usr/bin/env bash
# CI for the OCR-quality results database (#962): a throwaway PostgreSQL 17 (the queue
# fixture's pinned image), usnm_quality with setup.sql applied twice, the role checks in
# test_roles.sql, load.py's upserts run as quality_loader and quality_text_writer (LoC's
# software among them), the summary's refresh, and rank.sql and the campaign builder's
# export as quality_reader; the provenance and holds tables (#1956).
#
#   ci-check.sh [--name usnm-quality-ci]
#
# Needs docker and python3.
set -euo pipefail
die() { echo "error: $*" >&2; exit 1; }
IMAGE=ghcr.io/pgmq/pg17-pgmq:v1.13.0@sha256:1ce7c40f588a08cfad14bc2b228eb35db98270163e27308cec109762b8120c85
NAME=usnm-quality-ci
while [ $# -gt 0 ]; do
  case "$1" in
    --name) NAME=${2:-}; shift 2 ;;
    *) die "unknown option $1" ;;
  esac
done
here=$(cd "$(dirname "$0")" && pwd)
docker rm -f "$NAME" > /dev/null 2>&1 || true
docker run -d --name "$NAME" -e POSTGRES_HOST_AUTH_METHOD=trust "$IMAGE" > /dev/null
trap 'docker rm -f "$NAME" > /dev/null 2>&1 || true' EXIT
for _ in $(seq 60); do
  docker exec "$NAME" pg_isready -h 127.0.0.1 -U postgres -q 2> /dev/null && break
  sleep 1
done
docker exec "$NAME" pg_isready -h 127.0.0.1 -U postgres -q || { docker logs "$NAME" >&2; die "PostgreSQL didn't start"; }
psql_admin() { docker exec -i "$NAME" psql -q -v ON_ERROR_STOP=1 -U postgres "$@"; }
psql_admin -c 'CREATE DATABASE usnm_quality'
psql_admin -d usnm_quality < "$here/setup.sql" > /dev/null
psql_admin -d usnm_quality < "$here/setup.sql" > /dev/null 2>&1 # safe to run again
# The BOINC provenance and holds tables (#1956), each applied twice; the provenance constraint
# of the first version (a family on every resolved row) is put back first, to see it replaced.
psql_admin -d usnm_quality < "$here/provenance.sql" > /dev/null
psql_admin -d usnm_quality -c "ALTER TABLE quality.boinc_page_provenance DROP CONSTRAINT resolved_has_host" \
  -c "ALTER TABLE quality.boinc_page_provenance ADD CONSTRAINT boinc_page_provenance_check CHECK (status <> 'resolved' OR (hostid IS NOT NULL AND wu_id IS NOT NULL AND family IS NOT NULL))"
psql_admin -d usnm_quality < "$here/provenance.sql" > /dev/null
psql_admin -d usnm_quality < "$here/holds.sql" > /dev/null
psql_admin -d usnm_quality < "$here/holds.sql" > /dev/null
psql_admin -d usnm_quality < "$here/holds_allow_zero_match.sql" > /dev/null
psql_admin -d usnm_quality < "$here/holds_allow_zero_match.sql" > /dev/null
psql_admin -d usnm_quality < "$here/excluded_qwen_readings.sql" > /dev/null
psql_admin -d usnm_quality < "$here/excluded_qwen_readings.sql" > /dev/null
psql_admin -d usnm_quality < "$here/qe_loc_scores.sql" > /dev/null
psql_admin -d usnm_quality < "$here/qe_loc_scores.sql" > /dev/null
psql_admin -d usnm_quality < "$here/vlm_page_cost.sql" > /dev/null
psql_admin -d usnm_quality < "$here/vlm_page_cost.sql" > /dev/null
psql_admin -d usnm_quality < "$here/word_feedback.sql" > /dev/null
psql_admin -d usnm_quality < "$here/word_feedback.sql" > /dev/null
psql_admin -d usnm_quality < "$here/test_roles.sql" >&2
# provenance_load.sql as the loader: a host with no known CPU family stays resolved, a rerun
# changes nothing, and a later less complete row never degrades a resolved one.
docker cp "$here/provenance_load.sql" "$NAME:/tmp/provenance_load.sql"
prov() { printf 'sn1_1900-01-01_ed-1_seq-1\tboinc-aaaaaaaaaaaa\tj\t7\t9\t12\t3\tx86_64-pc-linux-gnu\t\\N\twu_name\t2026-11-14T00:00:00Z\t%s\tabcdefabcdef\t\\N\t\\N\n' "$1"; }
prov result_missing | psql_admin -d usnm_quality -f /tmp/provenance_load.sql > /dev/null
prov resolved | psql_admin -d usnm_quality -f /tmp/provenance_load.sql > /dev/null
prov resolved | psql_admin -d usnm_quality -f /tmp/provenance_load.sql > /dev/null
got=$(psql_admin -d usnm_quality -tA -c "SELECT status, hostid, family IS NULL FROM quality.boinc_page_provenance")
[ "$got" = "resolved|12|t" ] || die "a host without a family: $got"
prov result_missing | psql_admin -d usnm_quality -f /tmp/provenance_load.sql > /dev/null
got=$(psql_admin -d usnm_quality -tA -c "SELECT status FROM quality.boinc_page_provenance")
[ "$got" = "resolved" ] || die "a resolved row was degraded: $got"
# An ambiguous job's candidate hosts survive a later row with no host.
psql_admin -d usnm_quality -c "INSERT INTO quality.boinc_page_provenance (doc_id, node, resolved_at, status, image12, candidate_host_ids) VALUES ('amb', 'boinc-dddddddddddd', now(), 'ambiguous_duplicate_wu', 'abcdefabcdef', '{2,4}')" > /dev/null
printf 'amb\tboinc-dddddddddddd\t\\N\t\\N\t\\N\t\\N\t\\N\t\\N\t\\N\t\\N\t2026-11-14T00:00:00Z\thost_unknown\tabcdefabcdef\t\\N\t\\N\n' |
  psql_admin -d usnm_quality -f /tmp/provenance_load.sql > /dev/null
got=$(psql_admin -d usnm_quality -tA -c "SELECT status, candidate_host_ids FROM quality.boinc_page_provenance WHERE doc_id = 'amb'")
[ "$got" = "ambiguous_duplicate_wu|{2,4}" ] || die "candidate hosts were erased: $got"
# Holds: one row added twice is one hold, one naming neither a node nor an engine is refused,
# and the reader sees the row but cannot change it.
hold="INSERT INTO quality.boinc_page_holds (doc_id, engine, reason, created_by) VALUES ('sn1_1900-01-01_ed-1_seq-1', 'tesseract/5.5.0 profile=eng image=sha256:9c8eac0485d5', 'ci', 'ci') ON CONFLICT DO NOTHING"
psql_admin -d usnm_quality -c "$hold" -c "$hold" > /dev/null
got=$(psql_admin -d usnm_quality -tA -c "SELECT allow_zero_match FROM quality.boinc_page_holds WHERE doc_id = 'sn1_1900-01-01_ed-1_seq-1'")
[ "$got" = "f" ] || die "a hold defaults to allow_zero_match=$got, not false"
psql_admin -d usnm_quality -c "INSERT INTO quality.boinc_page_holds (doc_id, reason, created_by) VALUES ('x', 'r', 'c')" > /dev/null 2>&1 \
  && die "a hold naming neither node nor engine was accepted"
got=$(psql_admin -d usnm_quality -tA -c "SET ROLE quality_reader" -c "SELECT count(*) FROM quality.boinc_page_holds" | tail -1)
[ "$got" = "1" ] || die "holds as the reader: $got"
psql_admin -d usnm_quality -c "SET ROLE quality_reader" -c "DELETE FROM quality.boinc_page_holds" > /dev/null 2>&1 \
  && die "the reader deleted a hold"
psql_admin -d usnm_quality -c "DELETE FROM quality.boinc_page_holds" -c "DELETE FROM quality.boinc_page_provenance" > /dev/null
# load.py's SQL, as the loader: a campaign, a page, its damage and a unit result.
{
  echo "SET ROLE quality_loader;"
  python3 - "$here/load.py" <<'PY'
import datetime, importlib.util, sys
spec = importlib.util.spec_from_file_location("load", sys.argv[1]); m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
d = "sn1_1900-01-01_ed-1_seq-1"
x = {"doc_id": d, "batch": "b", "batch_version": 1, "lccn": "sn1", "date": datetime.date(1900, 1, 1),
     "edition": 1, "seq": 1, "lang": "eng", "damage_rate": 0.4, "decision": "detected"}
pages, damage = m.damage_rows([x], "damage-v2")
units, scores = m.result_rows([{"doc_id": d, "reader": "loc-hist", "est_cer": "0.3", "outcome": "ok",
                                "job_id": "j", "blocks": 3, "pairs_json": '{"as": {"cer_sym": 0.4}}',
                                "qe_version": "qe-v1", "qe_resources": "a" * 64, "qe_words": 10, "qe_known3": 7,
                                "qe_no_words": False, "qe_oov": 0.1, "qe_charlm_bpc": 2.0, "qe_lm_oov": 2.542466}], "v1-ci")
print(m.campaign_sql("damage-v2", "damage") + m.campaign_sql("v1-ci", "boinc-quality", engine="sha256:" + "a" * 64)
      + m.upsert_sql("pages", m.PAGE_COLS, ["doc_id"], pages) + m.upsert_sql("damage", m.DAMAGE_COLS, ["doc_id"], damage)
      + m.upsert_sql("unit_pages", m.UNIT_COLS, ["campaign", "doc_id"], units)
      + m.upsert_sql("reader_scores", m.SCORE_COLS, ["campaign", "doc_id", "reader"], scores)
      + m.upsert_sql("pages", m.PAGE_COLS, ["doc_id"], pages))  # a rerun replaces
sw = {"batch": "b", "batch_version": 1, "archive": "b_ver01.tar.bz2", "header_doc": d, "engine_family": "abbyy",
      "software": '[{"block":1,"step":"pre","name":"CCS docWorks","version":"7.0-1.52"},{"block":1,"step":"ocr","name":"FineReader","version":"11.0"}]',
      "agencies": "[]", "steps": '["Align"]', "settings_engines": "[]", "engine_name": "FineReader", "engine_version": "11.0",
      "wrapper": "CCS docWorks", "wrapper_version": "7.0-1.52", "vendor": "CCS Content Conversion Specialists",
      "read_at": "2026-11-03T21:45:00Z"}
rows = m.locsw_rows([sw, {**sw, "engine_version": "12.0"}])  # one row a batch version, the last kept
print(m.upsert_sql("loc_software", m.LOCSW_COLS, ["batch", "batch_version"], rows) * 2)
PY
} | psql_admin -d usnm_quality > /dev/null
# The agreement loader's SQL, as the text writer, then the loader's refresh.
{
  echo "SET ROLE quality_text_writer;"
  python3 - "$here/load.py" <<'PY'
import importlib.util, sys
spec = importlib.util.spec_from_file_location("load", sys.argv[1]); m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
rows = m.agreement_rows([{"doc_id": "sn1_1900-01-01_ed-1_seq-1", "batch": "b", "batch_version": 1, "metric_version": 1,
                          "cer_sym": 0.7, "local_cer_sym": 0.08, "matched_loc": 0.9, "dice": 0.8}], "text-agreement-v1")
print(m.upsert_sql("campaigns", ["campaign", "source", "notes"], ["campaign"], [("text-agreement-v1", "text-compare", "ci")], update=False)
      + m.upsert_sql("text_compare", m.AGREE_COLS, ["campaign", "doc_id", "reader_a", "reader_b"], rows))
PY
  # A campaign excluded before it loads: its estimate for the page must not count, even
  # though its unit is the newer one.
  echo "RESET ROLE;"
  echo "INSERT INTO quality.excluded_estimates (campaign, why) VALUES ('ci-excluded', 'ci') ON CONFLICT DO NOTHING;"
  echo "SET ROLE quality_loader;"
  python3 - "$here/load.py" <<'PY'
import importlib.util, sys
spec = importlib.util.spec_from_file_location("load", sys.argv[1]); m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
units, scores = m.result_rows([{"doc_id": "sn1_1900-01-01_ed-1_seq-1", "reader": "loc-hist", "est_cer": "0.9", "outcome": "ok",
                                "job_id": "k", "blocks": 3, "pairs_json": None}], "ci-excluded")
print(m.campaign_sql("ci-excluded", "boinc-quality") + m.upsert_sql("unit_pages", m.UNIT_COLS, ["campaign", "doc_id"], units)
      + m.upsert_sql("reader_scores", m.SCORE_COLS, ["campaign", "doc_id", "reader"], scores))
PY
  echo "SELECT quality.refresh_summary();"
} | psql_admin -d usnm_quality > /dev/null
got=$(psql_admin -d usnm_quality -tA -c "SELECT doc_id, damage_rate, loc_est_cer, has_image_features, loc_as_local_cer_sym FROM quality.page_summary")
[ "$got" = "sn1_1900-01-01_ed-1_seq-1|0.4|0.3|t|0.08" ] || die "page_summary after the load: $got"
got=$(psql_admin -d usnm_quality -tA -c "SELECT qe_version, qe_known3, qe_no_words, round(qe_lm_oov::numeric, 3) FROM quality.reader_scores WHERE campaign = 'v1-ci'")
[ "$got" = "qe-v1|7|f|2.542" ] || die "reader_scores' quality measure after the load: $got"
got=$(psql_admin -d usnm_quality -tA -c "SELECT engine_family, engine_version, software->1->>'name', vendor FROM quality.pages p JOIN quality.loc_software USING (batch, batch_version)")
[ "$got" = "abbyy|12.0|FineReader|CCS Content Conversion Specialists" ] || die "loc_software after the load: $got"
{ echo "SET ROLE quality_reader;"; cat "$here/rank.sql"; } | psql_admin -d usnm_quality -v limit=5 > /dev/null
# Readers' word marks (#2044), as the loader: a day loads, a rerun replaces it, and the rates
# join the page's language. The deploy-check mark is left out. The second day's marks carry
# browser keys: the rates count them as marks like any other, and the key counts are per word
# over both days (key a marked word 0 on both days and is one key).
feedback=$(mktemp -d)
mkdir "$feedback/days" "$feedback/alto"
cat > "$feedback/days/2026-11-17.jsonl" <<'JSONL'
{"v":1,"doc_id":"sn1_1900-01-01_ed-1_seq-1","word_id":"20261101T120000Z:0:0:0","verdict":"wrong"}
{"v":1,"doc_id":"sn1_1900-01-01_ed-1_seq-1","word_id":"20261101T120000Z:0:0:0","verdict":"right"}
{"v":1,"doc_id":"sn1_1900-01-01_ed-1_seq-1","word_id":"20261101T120000Z:0:0:1","verdict":"wrong"}
{"v":1,"doc_id":"2017270200_1891-10-08_ed-1_seq-2","word_id":"20261012T034307209479Z:0:0:0","verdict":"right"}
JSONL
cat > "$feedback/days/2026-12-20.jsonl" <<'JSONL'
{"v":1,"doc_id":"sn1_1900-01-01_ed-1_seq-1","word_id":"20261101T120000Z:0:0:0","verdict":"wrong","browser_key":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}
{"v":1,"doc_id":"sn1_1900-01-01_ed-1_seq-1","word_id":"20261101T120000Z:0:0:0","verdict":"wrong","browser_key":"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"}
{"v":1,"doc_id":"sn1_1900-01-01_ed-1_seq-1","word_id":"20261101T120000Z:0:0:0","verdict":"right","browser_key":"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"}
{"v":1,"doc_id":"sn1_1900-01-01_ed-1_seq-1","word_id":"20261101T120000Z:0:0:0","verdict":"wrong","browser_key":"not-a-key"}
JSONL
cat > "$feedback/days/2026-12-21.jsonl" <<'JSONL'
{"v":1,"doc_id":"sn1_1900-01-01_ed-1_seq-1","word_id":"20261101T120000Z:0:0:0","verdict":"wrong","browser_key":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}
JSONL
cat > "$feedback/alto/sn1_1900-01-01_ed-1_seq-1.node1.20261101T120000Z.xml" <<'XML'
<alto><Description><OCRProcessing ID="o"><ocrProcessingStep><processingSoftware>
<softwareName>tesseract</softwareName><softwareVersion>5.5.0</softwareVersion>
</processingSoftware></ocrProcessingStep></OCRProcessing></Description><Layout/></alto>
XML
for _ in 1 2; do
  { echo "SET ROLE quality_loader;"; python3 "$here/word_feedback.py" --days "$feedback/days" --alto "$feedback/alto" --print 2> /dev/null; } |
    psql_admin -d usnm_quality > /dev/null
done
got=$(psql_admin -d usnm_quality -tA -c "SET ROLE quality_reader" -c "SELECT engine, lang, pages, words, marks, marks_wrong, round(wrong_rate::numeric, 3) FROM quality.word_feedback_rates")
[ "$got" = "tesseract 5.5.0|eng|1|2|7|5|0.714" ] || die "word_feedback_rates after the load: $got"
# Word 0 has 3 marks from key a and key b on day one of keys, 1 from key a the next day and 2
# with no key from November: 2 keys said wrong (a twice, on two days), 1 said right, 1 said
# both. Word 1 has one mark with no key. The line with a malformed key is not a mark.
got=$(psql_admin -d usnm_quality -tA -c "SET ROLE quality_reader" -c "SELECT word_id, keys_right, keys_wrong, keys_both, unkeyed_right, unkeyed_wrong FROM quality.word_feedback_key_counts ORDER BY word_id")
want='20261101T120000Z:0:0:0|1|2|1|1|1
20261101T120000Z:0:0:1|0|0|0|0|1'
[ "$got" = "$want" ] || die "word_feedback_key_counts after the load: $got"
# Reloading one day replaces its keyed rows with it: a day file that lost its keys leaves none.
sed -i 's/,"browser_key":"[0-9a-f]*"//' "$feedback/days/2026-12-21.jsonl"
{ echo "SET ROLE quality_loader;"; python3 "$here/word_feedback.py" --days "$feedback/days" --alto "$feedback/alto" --day 2026-12-21 --print 2> /dev/null; } |
  psql_admin -d usnm_quality > /dev/null
got=$(psql_admin -d usnm_quality -tA -c "SELECT count(*) FILTER (WHERE day = '2026-12-21'), count(*) FROM quality.word_feedback_keyed")
[ "$got" = "0|2" ] || die "word_feedback_keyed after one day's reload: $got"
got=$(psql_admin -d usnm_quality -tA -c "SELECT keys_wrong, unkeyed_wrong FROM quality.word_feedback_key_counts WHERE word_id = '20261101T120000Z:0:0:0'")
[ "$got" = "2|2" ] || die "word_feedback_key_counts after one day's reload: $got"
rm -rf "$feedback"
# The copy of the day files (#2436): closed days only, private, never into the store, and the
# store is left as it was.
wf=$(mktemp -d)
mkdir -p "$wf/store/days"
for d in 2026-12-08 2026-12-09 2026-12-10; do echo "{\"d\":\"$d\"}" > "$wf/store/days/$d.jsonl"; done
chmod 0644 "$wf"/store/days/*
before=$(cd "$wf/store" && find . -type f -exec stat -c '%n %a' {} + -exec sha256sum {} + | sort)
"$here/word-feedback-copy.sh" --store "$wf/store" --dest "$wf/copy" --now 2026-12-10T00:59:00Z > /dev/null
[ "$(ls "$wf/copy")" = "2026-12-08.jsonl" ] || die "copy before 01:00: $(ls "$wf/copy")"
got=$("$here/word-feedback-copy.sh" --store "$wf/store" --dest "$wf/copy" --now 2026-12-10T01:01:00Z)
[ "$(ls "$wf/copy" | tr '\n' ' ')" = "2026-12-08.jsonl 2026-12-09.jsonl " ] || die "copy after 01:00: $(ls "$wf/copy")"
[[ $got == *'"copied":1,"unchanged":1'* ]] || die "copy report: $got"
[ "$(stat -c %a "$wf/copy" "$wf/copy/2026-12-08.jsonl" | tr '\n' ' ')" = "750 640 " ] || die "the copy's modes"
# An identical copy with another mode is written again with 0640.
chmod 0600 "$wf/copy/2026-12-09.jsonl"
"$here/word-feedback-copy.sh" --store "$wf/store" --dest "$wf/copy" --now 2026-12-10T01:01:00Z > /dev/null
[ "$(stat -c %a "$wf/copy/2026-12-09.jsonl")" = 640 ] || die "an identical copy kept a wrong mode"
# A link in the copy is replaced by a file, and the store's file is not touched through it.
rm "$wf/copy/2026-12-08.jsonl"; ln -s "$wf/store/days/2026-12-08.jsonl" "$wf/copy/2026-12-08.jsonl"
"$here/word-feedback-copy.sh" --store "$wf/store" --dest "$wf/copy" --now 2026-12-10T01:01:00Z > /dev/null
[ ! -L "$wf/copy/2026-12-08.jsonl" ] || die "a link in the copy was kept"
[ "$(cd "$wf/store" && find . -type f -exec stat -c '%n %a' {} + -exec sha256sum {} + | sort)" = "$before" ] || die "the copy changed the store"
# No destination inside the store, nor inside a days/ that is a link to elsewhere.
mkdir "$wf/elsewhere"; mv "$wf/store/days"/* "$wf/elsewhere"; rmdir "$wf/store/days"; ln -s "$wf/elsewhere" "$wf/store/days"
for bad in "$wf/store" "$wf/store/x" "$wf/elsewhere" "$wf/elsewhere/x"; do
  ! "$here/word-feedback-copy.sh" --store "$wf/store" --dest "$bad" --now 2026-12-10T01:01:00Z > /dev/null 2>&1 || die "a copy into the store was accepted: $bad"
done
rm -rf "$wf"
# crop_res (#968 A/B): existing rows read half.
got=$(psql_admin -d usnm_quality -tA -c "SELECT DISTINCT crop_res FROM quality.reader_scores")
[ "$got" = "half" ] || die "reader_scores' crop_res default: $got"
# Pages at the campaign builder's band edges, rate:occurrences, so that its own test of a row
# is checked against the report's SQL.
export QC_EDGES="0.1:60 0.25:60 0.25000001:60 0.2500001:60 0.0999999:60 0.5:49 0.5:50"
{
  echo "SET ROLE quality_loader;"
  python3 - "$here/load.py" <<'PY'
import datetime, importlib.util, os, sys
spec = importlib.util.spec_from_file_location("load", sys.argv[1]); m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
xs = [{"doc_id": f"sn9_1900-01-01_ed-1_seq-{i}", "batch": "b", "batch_version": 1, "lccn": "sn9",
       "date": datetime.date(1900, 1, 1), "edition": 1, "seq": i, "lang": "eng", "damage_rate": rate,
       "decision": "detected", "head": occurrences, "near": 0}
      for i, (rate, occurrences) in enumerate((e.split(":") for e in os.environ["QC_EDGES"].split()), 1)]
pages, damage = m.damage_rows(xs, "damage-v2")
print(m.upsert_sql("pages", m.PAGE_COLS, ["doc_id"], pages) + m.upsert_sql("damage", m.DAMAGE_COLS, ["doc_id"], damage))
PY
  echo "SELECT quality.refresh_summary();"
} | psql_admin -d usnm_quality > /dev/null
# The builder's export runs as the reader, so its columns and grants are checked, and the bands
# it gives the rows are the report's.
qc="$here/../../../boinc/scripts/onprem/quality-feed/quality_campaign.py"
export_csv=$({
  echo "SET ROLE quality_reader;"
  python3 - "$qc" <<'PY'
import importlib.util, sys
spec = importlib.util.spec_from_file_location("quality_campaign", sys.argv[1]); m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
print(m.export_sql(m.DEFAULT_FILTERS))
PY
} | psql_admin -d usnm_quality)
worst=$(psql_admin -d usnm_quality -tA -c "SET ROLE quality_reader" \
  -c "SELECT doc_id FROM quality.page_summary WHERE damage_rate > 0.25")
QC_EXPORT=$export_csv QC_WORST=$worst python3 - "$qc" <<'PY' || die "the campaign export"
import csv, importlib.util, io, os, sys
spec = importlib.util.spec_from_file_location("quality_campaign", sys.argv[1]); m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
rows = list(csv.reader(io.StringIO(os.environ["QC_EXPORT"])))
if rows[:1] != [m.COLUMNS]:
    sys.exit(f"columns {rows[:1]}")
want = {}
for i, edge in enumerate(os.environ["QC_EDGES"].split(), 1):
    rate, occurrences = edge.split(":")
    band = m.band_of(float(rate), int(occurrences), m.DEFAULT_FILTERS)
    if band:
        want[f"sn9_1900-01-01_ed-1_seq-{i}"] = band
worst = set(os.environ["QC_WORST"].split())
got = {r[0]: m.band_of(float(r[8]), int(r[9]), m.DEFAULT_FILTERS) for r in rows[1:]}
sql = {r[0]: "worst" if r[0] in worst else "moderate" for r in rows[1:]}
if not got == sql == want:
    sys.exit(f"bands: the builder's on the export {got}, the report's SQL {sql},"
             f" the builder's on the rates loaded {want}")
PY
# Excluded Qwen readings (#1919): the view drops the vlm reader's row of a page with a live
# exclusion and nothing else, a release gives it back, a row is never deleted, and the reader
# can read the table but not change it.
d1=sn1_1900-01-01_ed-1_seq-1
job=$(printf 'a%.0s' $(seq 64))
psql_admin -d usnm_quality -c "INSERT INTO quality.campaigns (campaign, source) VALUES ('ci-excl', 'boinc-quality')" \
  -c "INSERT INTO quality.unit_pages (campaign, doc_id, job_id, outcome) VALUES ('ci-excl', '$d1', 'k', 'ok'), ('ci-excl', 'other', 'k', 'ok')" \
  -c "INSERT INTO quality.reader_scores (campaign, doc_id, reader, est_cer) VALUES ('ci-excl', '$d1', 'qwen', 0.1), ('ci-excl', '$d1', 'ours-tesseract', 0.2), ('ci-excl', 'other', 'qwen', 0.3)" > /dev/null
effective() { psql_admin -d usnm_quality -tA -c "SET ROLE quality_reader" -c "SELECT string_agg(doc_id || ':' || reader, ',' ORDER BY doc_id, reader) FROM quality.reader_scores_effective WHERE campaign = 'ci-excl'" | tail -1; }
all="other:qwen,$d1:ours-tesseract,$d1:qwen"
[ "$(effective)" = "$all" ] || die "the effective view with no exclusion: $(effective)"
excl="INSERT INTO quality.excluded_qwen_readings (job_id, wu_id, doc_id, reason, created_by) VALUES ('$job', 1, '$d1', 'ci', 'ci') ON CONFLICT DO NOTHING"
psql_admin -d usnm_quality -c "$excl" -c "$excl" > /dev/null
[ "$(psql_admin -d usnm_quality -tA -c 'SELECT count(*) FROM quality.excluded_qwen_readings')" = "1" ] || die "an exclusion added twice"
[ "$(effective)" = "other:qwen,$d1:ours-tesseract" ] || die "the effective view with an exclusion: $(effective)"
psql_admin -d usnm_quality -c "SET ROLE quality_reader" -c "SELECT count(*) FROM quality.excluded_qwen_readings" > /dev/null || die "the reader can't read exclusions"
psql_admin -d usnm_quality -c "SET ROLE quality_reader" -c "UPDATE quality.excluded_qwen_readings SET released_at = now()" > /dev/null 2>&1 \
  && die "the reader released an exclusion"
psql_admin -d usnm_quality -c "DELETE FROM quality.excluded_qwen_readings" > /dev/null 2>&1 && die "an exclusion was deleted"
psql_admin -d usnm_quality -c "UPDATE quality.excluded_qwen_readings SET reason = 'other'" > /dev/null 2>&1 \
  && die "an exclusion's reason was changed"
psql_admin -d usnm_quality -c "UPDATE quality.excluded_qwen_readings SET released_at = now() WHERE released_at IS NULL" > /dev/null
[ "$(effective)" = "$all" ] || die "the effective view after the release: $(effective)"
[ "$(psql_admin -d usnm_quality -tA -c 'SELECT count(*) FROM quality.excluded_qwen_readings')" = "1" ] || die "a release removed the row"
# A bundle's pages each get a whole-unit row for the one job.
bundle="INSERT INTO quality.excluded_qwen_readings (job_id, wu_id, doc_id, reason, created_by) VALUES ('$job', 1, 'other', 'ci', 'ci')"
psql_admin -d usnm_quality -c "$bundle" > /dev/null
[ "$(effective)" = "$d1:ours-tesseract,$d1:qwen" ] || die "a second page's whole-unit row: $(effective)"
psql_admin -d usnm_quality -c "UPDATE quality.excluded_qwen_readings SET released_at = now() WHERE doc_id = 'other' AND released_at IS NULL" > /dev/null
# A crop of the unit may be excluded again after the release; a second live one for it is refused.
crop="INSERT INTO quality.excluded_qwen_readings (job_id, wu_id, doc_id, crop_id, reason, created_by) VALUES ('$job', 1, '$d1', 'c1', 'ci', 'ci')"
psql_admin -d usnm_quality -c "$crop" > /dev/null
psql_admin -d usnm_quality -c "$crop" > /dev/null 2>&1 && die "two live exclusions of one crop"
# The gain measure's export runs as the reader too: its columns and grants (#1415).
qg="$here/../../../boinc/scripts/onprem/quality-feed/quality_gain.py"
gain_csv=$({
  echo "SET ROLE quality_reader;"
  python3 - "$qg" <<'PY'
import importlib.util, os, sys
sys.path[:0] = [os.path.dirname(sys.argv[1]), os.path.join(os.path.dirname(sys.argv[1]), "..", "ocr-feed")]
spec = importlib.util.spec_from_file_location("quality_gain", sys.argv[1]); m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
print(m.export_sql(["ours-tesseract"]))
PY
} | psql_admin -d usnm_quality)
[ "$(printf '%s\n' "$gain_csv" | head -1)" = "doc_id,reader,lang,decade,occurrences,loc_damage,ours_damage,loc_est_cer,ours_est_cer,loc_lm_oov,ours_lm_oov" ] \
  || die "the gain export's columns"
# The English pilot's draw (#1998): the worst qe-v1 tenth, the filters on language, source,
# words, validity and version, Tesseract's fixed pages left out and its other pages kept and
# flagged, the strata's shares and floor, and a draw that repeats. Its pages (pilot-NNNN) are
# the only rows in quality.qe_loc_scores, so the tenths are theirs.
psql_admin -d usnm_quality < "$here/test_pilot_selection.sql" > /dev/null
pilot() { { echo "SET ROLE quality_reader;"; cat "$here/pilot_selection.sql"; } | psql_admin -d usnm_quality -v n="$1" -v seed="$2" -v floor="$3"; }
pilot 100 ci-seed 2 > /tmp/pilot-all.csv
pilot 12 ci-seed 2 > /tmp/pilot-12.csv
pilot 12 ci-seed 2 > /tmp/pilot-12-again.csv
pilot 12 other-seed 2 > /tmp/pilot-12-other.csv
python3 - <<'PY' || die "the pilot draw"
import collections, csv
def rows(p):
    return list(csv.DictReader(open(p)))
allr, twelve = rows("/tmp/pilot-all.csv"), rows("/tmp/pilot-12.csv")
docs = lambda rs: {r["doc_id"] for r in rs}
n = lambda i: "pilot-%04d" % i
# n above the pool takes every page of the worst tenth, 361 to 400, less 361 and 365 (fixed by
# Tesseract); 401 to 406 are out for their language, source, words, validity, version.
assert docs(allr) == {n(i) for i in range(362, 401)} - {n(365)}, sorted(docs(allr) ^ {n(i) for i in range(362, 401)})
flags = {r["doc_id"]: r["tess_read"] for r in allr}
assert [flags[n(i)] for i in (362, 363, 364, 366)] == ["t", "t", "t", "f"], flags
by = collections.Counter((r["decade"], r["band"]) for r in allr)
assert set(by) == {(d, b) for d in ("1890", "1900") for b in ("worst", "moderate", "low")}, by
assert all(int(r["stratum_pages"]) == by[(r["decade"], r["band"])] for r in allr)
assert {r["band"]: r["damage_rate"] for r in allr if r["doc_id"] == n(399)} == {"worst": "0.4"}
assert {r["band"] for r in allr if r["doc_id"] == n(400)} == {"moderate"}
assert {r["band"] for r in allr if r["doc_id"] == n(398)} == {"low"}
# 12 pages over 6 strata: each takes its share rounded up, none under the floor of 2, so no
# fewer than 12 in all (the selector trims the excess), and k runs 1 to take.
t12 = collections.defaultdict(list)
for r in twelve:
    t12[(r["decade"], r["band"])].append(int(r["k"]))
assert all(sorted(ks) == list(range(1, int(next(r["take"] for r in twelve if (r["decade"], r["band"]) == key)) + 1))
           for key, ks in t12.items()), t12
assert all(len(ks) >= 2 for ks in t12.values()) and 12 <= sum(map(len, t12.values())) == len(twelve) <= 12 + len(t12), t12
assert docs(twelve) <= docs(allr)
# The same seed draws the same pages, another seed other ones.
assert rows("/tmp/pilot-12-again.csv") == twelve
assert docs(rows("/tmp/pilot-12-other.csv")) != docs(twelve)
PY
rm -f /tmp/pilot-all.csv /tmp/pilot-12.csv /tmp/pilot-12-again.csv /tmp/pilot-12-other.csv
echo "usnm_quality checked: schema, roles, loader upserts, LoC software, page_summary, rank queries, campaign and gain exports, the pilot draw"
