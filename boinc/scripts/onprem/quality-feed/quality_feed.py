#!/usr/bin/env python3
"""The on-prem quality feeder (#962): turns scans we already hold into usnm_quality inputs.

It runs in the batch container and makes no LoC request. Each page's
scan comes from the storage host's scan server (the keep set on tank, read over the LAN), its texts
from the on-prem curated copy (/srv/curated, read-only), and its ALTO is empty, as in
v1-wave9 (LoC's ALTO would be a LoC request, and the scan-fetch container's fetcher is the only LoC client).
Our own reading is the newest that ocr-local/revoked/ hasn't withdrawn; its ALTO goes beside
the texts as <doc_id>.ours.xml. A revocation file that can't be read stops the run.

  quality_feed.py select --index FILE --staged FILE --curated DIR --count N --out FILE
      [--order damage|fetched]
  quality_feed.py run --campaign NAME --pages FILE --curated DIR --scan-server URL
      --outbox DIR --state DIR [--chunk-pages 500] [--max-pending 5] [--workers 4]
  quality_feed.py jp2-check --scan FILE [--scan FILE ...] [--verify-sidecar]

select picks pages from the scan server's index (/index/full.jsonl) that no campaign has
staged (--staged: one doc_id a line), worst damage first (damage_rate from the curated
copy's audit/damage/v2), and writes one JSON line a page. --order fetched takes them in the
order the fetcher wrote them instead: the piggyback on OCR's fetches, where every page the
fetcher pulls gets a quality unit as it lands.

run works through --pages in order and writes chunks of --chunk-pages pages under
<outbox>/<campaign>/<chunk>/: scans/<doc_id>.jpg and .xml, texts/<doc_id>.json,
sample.jsonl, langs.txt and SHA256SUMS, then READY last. It waits while --max-pending
chunks are READY and not yet shipped (the host's quality-ship.sh moves them to the BOINC
server and removes them). Pages it has written are listed in <state>/<campaign>/done.txt,
pages it can't use (no LoC text) in skipped.txt with the reason, so a restart goes on
where it stopped. A scan/index mismatch is retried instead of used. A JP2 whose codestream
stops early (a box or tile-part that runs past its end, or no EOC marker) is truncated at
source: the bytes match LoC's, so it is never decoded or retried; with --quarantine-decode it
is recorded as source_truncated for its exact fingerprint, otherwise in skipped.txt. With
--quarantine-decode, three known decoder failures of the same verified scan fingerprint
are recorded separately and excluded until its bytes change.
Decoder quarantines in run and follow require operator review.

jp2-check prints one line a --scan, in order: `ok`, or `truncated`, a tab and the reason for a
JP2 cut short at its source (the check above). push-boinc-scan.sh --skip-truncated uses it to
keep such scans from BOINC OCR (#1457). With --verify-sidecar, a scan its sidecar (<scan>.json)
doesn't record as a JP2 with this size, sha256 and bag md5 is `unverified`, a tab and why, and
not judged: a copy damaged here says nothing about LoC's file.
A file it can't read fails it, naming the file on stderr.
"""
import argparse
import concurrent.futures
import datetime
import glob
import hashlib
import io
import json
import mmap
import os
import re
import shutil
import struct
import sys
import threading
import time
import urllib.error
import urllib.request

import scan_quarantine

ALL_LANGS = {
    "ces", "dan", "deu", "eng", "fin", "fra", "haw", "hrv", "hun", "ita",
    "lav", "lit", "nor", "pol", "ron", "rus", "slv", "spa", "srp", "swe", "yid",
}
LANG_ALIASES = {"ger": "deu", "fre": "fra", "cze": "ces", "rum": "ron"}
DOC_RE = re.compile(r"^(?P<lccn>[a-z0-9]+)_(?P<date>\d{4}-\d{2}-\d{2})_ed-(?P<ed>\d+)_seq-(?P<seq>\d+)$")
CAMPAIGN_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,40}$")
USER_AGENT = "usnewsmap-quality-feed/1 (+https://usnewsmap.com)"
MAX_TEXT_BYTES = 500_000
# How many batches' or titles' texts a chunk reads at once.
TEXT_READERS = 8
# How many scans jp2-check reads at once.
JP2_CHECK_WORKERS = 8


def log(msg, **kv):
    print(json.dumps({"msg": msg, **kv}, sort_keys=True), flush=True)


def lang_of(raw):
    lang = LANG_ALIASES.get(raw or "eng", raw or "eng")
    return lang if lang in ALL_LANGS else "eng"


def normalize_text(txt):
    """As the quality runner does: control characters out, at most 500 KB."""
    if not isinstance(txt, str):
        txt = str(txt or "")
    txt = "".join(ch for ch in txt if ch in ("\n", "\r", "\t") or ord(ch) >= 32)
    b = txt.encode("utf-8")
    if len(b) > MAX_TEXT_BYTES:
        txt = b[:MAX_TEXT_BYTES].decode("utf-8", errors="ignore")
    return txt


def reader_name(engine, source):
    low = f"{engine} {source}".lower()
    for name in ("surya", "ndlocr", "paddle"):
        if name in low:
            return f"ours-{name}"
    return "ours-tesseract"


def empty_alto(width, height):
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<alto xmlns="http://www.loc.gov/standards/alto/ns-v3#">'
        "<Description><MeasurementUnit>pixel</MeasurementUnit></Description>"
        f'<Layout><Page ID="P1" WIDTH="{width}" HEIGHT="{height}" PHYSICAL_IMG_NR="1">'
        f'<PrintSpace HPOS="0" VPOS="0" WIDTH="{width}" HEIGHT="{height}"/>'
        "</Page></Layout></alto>\n"
    ).encode()


def sample_row(p):
    dr = p.get("damage_rate")
    dr = 0.15 if dr is None else float(dr)
    year = int(p["date"][:4])
    return {
        "batch": p["batch"],
        "batch_version": int(p["batch_version"]),
        "crash_weight": 1.0,
        "damage": "low" if dr < 0.1 else ("mid" if dr < 0.5 else "high"),
        "damage_rate": dr,
        "decade": (year // 10) * 10,
        "doc_id": p["doc_id"],
        "lang": p["lang"],
        "mode": "ocr",
        "prefix": p["batch"].split("_")[0],
        "stratum_pages": 1,
        "weight": 1.0,
        "year": year,
    }


def scan_path(row):
    """keep/<batch>/<lccn>/<date>/<edition>/<seq>.<jp2|jpg> for an index line."""
    m = DOC_RE.match(row["doc_id"])
    if not m:
        raise ValueError(f"not a page id: {row['doc_id']}")
    ext = "jp2" if row.get("format") == "jp2" else "jpg"
    return f"keep/{row['batch']}/{m['lccn']}/{m['date']}/{int(m['ed'])}/{int(m['seq'])}.{ext}"


def read_lines(path):
    if not path or not os.path.exists(path):
        return set()
    with open(path) as f:
        return {line.split("\t", 1)[0].strip() for line in f if line.strip()}


# --- select ---------------------------------------------------------------------------


def cmd_select(a):
    staged = read_lines(a.staged)
    excluded = getattr(a, "exclude_language", None) or []
    if isinstance(excluded, str):
        excluded = [excluded]
    cand = {}
    with open(a.index) as f:
        for line in f:
            r = json.loads(line)
            if r["doc_id"] in staged or r.get("resolution", "full") != "full":
                continue
            cand[r["doc_id"]] = r
    records = scan_quarantine.quarantined(a.quarantine_state) if getattr(a, "quarantine_state", None) else []
    blocked_ids = {record["id"] for record in records}
    blocked_docs = {record["source"]["doc_id"] for record in records}
    cand = {doc: row for doc, row in cand.items()
            if doc not in blocked_docs or scan_quarantine.source_id(row) not in blocked_ids}
    by_batch = {}
    for r in cand.values():
        by_batch.setdefault((r["batch"], int(r.get("batch_version") or 1)), []).append(r)
    db_damage = None
    if getattr(a, "damage_dsn_file", None):
        import csv
        import subprocess

        if any(not DOC_RE.fullmatch(doc) for doc in cand):
            raise ValueError("invalid indexed document identity")
        query = ("CREATE TEMP TABLE feed_candidates(doc_id text PRIMARY KEY);\n"
                 "COPY feed_candidates FROM STDIN;\n"
                 + "".join(doc + "\n" for doc in sorted(cand))
                 + "\\.\nCOPY (SELECT s.doc_id,s.lang,s.damage_rate FROM quality.page_summary s "
                 "JOIN feed_candidates c USING(doc_id)) TO STDOUT WITH (FORMAT csv);\n")
        with open(a.damage_dsn_file) as f:
            dsn = f.read().strip()
        result = subprocess.run(["psql", dsn, "-X", "-q", "-v", "ON_ERROR_STOP=1"], input=query,
                                capture_output=True, text=True, timeout=1800)
        if result.returncode:
            raise RuntimeError(f"page-damage metadata query failed: {result.stderr.strip()[-300:]}")
        db_damage = {doc: {"doc_id": doc, "lang": lang, "damage_rate": float(rate) if rate else None}
                     for doc, lang, rate in csv.reader(io.StringIO(result.stdout))}
    out = []
    for (batch, bv), rows in sorted(by_batch.items()):
        dmg = db_damage if db_damage is not None else {}
        path = os.path.join(a.curated, "audit/damage/v2", f"{batch}_ver{bv:02d}.parquet")
        if db_damage is None and os.path.exists(path):
            import pyarrow.parquet as pq

            want = {r["doc_id"] for r in rows}
            t = pq.read_table(path, columns=["doc_id", "lang", "damage_rate"],
                              filters=[("doc_id", "in", sorted(want))]).to_pylist()
            dmg = {x["doc_id"]: x for x in t if x["doc_id"] in want}
        for r in rows:
            m = DOC_RE.match(r["doc_id"])
            if not m:
                continue
            d = dmg.get(r["doc_id"], {})
            if getattr(a, "non_english", False) and (not d.get("lang") or lang_of(d["lang"]) == "eng"):
                continue
            # A page with no language, or one this feed doesn't know, would read as English below.
            if getattr(a, "classified", False) and LANG_ALIASES.get(d.get("lang"), d.get("lang")) not in ALL_LANGS:
                continue
            language = lang_of(d.get("lang"))
            wanted = getattr(a, "language", None)
            if ((wanted and language != LANG_ALIASES.get(wanted, wanted))
                    or language in excluded):
                continue
            out.append({
                "batch": batch,
                "batch_version": bv,
                "bytes": int(r["bytes"]),
                "damage_rate": d.get("damage_rate"),
                "date": m["date"],
                "doc_id": r["doc_id"],
                "edition": int(m["ed"]),
                "fetched_at": r.get("fetched_at", ""),
                "lang": language,
                "lccn": m["lccn"],
                "scan": scan_path(r),
                "seq": int(m["seq"]),
                "sha256": r["sha256"],
            })
    if a.order == "fetched":
        out.sort(key=lambda p: (p["fetched_at"], p["doc_id"]))
    else:
        # Worst damage first; pages with no damage score after every scored page.
        out.sort(key=lambda p: (p["damage_rate"] is None, -(p["damage_rate"] or 0.0), p["doc_id"]))
    if getattr(a, "scan_server", None):
        available_pages = []
        for p in out:
            row = {**p, "format": "jp2" if p["scan"].endswith(".jp2") else "jpg"}
            st = scan_set(a.scan_server, row)
            if st:
                p["scan"] = st + "/" + p["scan"].split("/", 1)[1]
                available_pages.append(p)
                if a.count and len(available_pages) >= a.count:
                    break
        out = available_pages
    elif a.count:
        out = out[: a.count]
    os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
    tmp = a.out + ".tmp"
    with open(tmp, "w") as f:
        for p in out:
            f.write(json.dumps(p, sort_keys=True) + "\n")
    os.replace(tmp, a.out)
    scored = sum(1 for p in out if p["damage_rate"] is not None)
    log("selected", pages=len(out), scored=scored, candidates=len(cand), out=a.out)


# --- run ------------------------------------------------------------------------------


class BadRevocation(Exception):
    """A file under ocr-local/revoked/ that can't be applied. The run stops: a withdrawn reading
    mustn't be scored as ours because the file that withdraws it has a typo."""


def engine_key(tag):
    """usnm_ocr_local::report::engine_key: `<family>/<version> <profile>`, or the tag as it is."""
    first, *rest = tag.split(" ")
    profile = next((x[len("profile="):] for x in rest if x.startswith("profile=")), None)
    return tag if profile is None else f"{first} {profile}"


def doc_hash(doc_id):
    """usnm_state::ocr_local::doc_hash as 16 lowercase hex digits, the form doc_hashes lists."""
    return hashlib.sha256(doc_id.encode()).hexdigest()[:16]


class Revocation:
    """One ocr-local/revoked/<stamp>.json, with the fields, checks and match rules of
    usnm_ocr_local::replace::Revocation: every selector given must match.

    `hosts` names BOINC computers, which only the quality database can tie to a reading. The
    feeder has no database, so it treats every BOINC reading the other selectors match as
    withdrawn: some good readings go unscored, and no withdrawn one is sent."""

    TEXT = ("reason", "reference", "node", "engine", "run", "source", "column_cut_reread")
    TIMES = ("from", "to", "at")
    LISTS = ("doc_ids", "doc_hashes", "hosts")
    SELECTORS = ("node", "engine", "run", "from", "to", "doc_ids", "doc_hashes", "hosts", "column_cut_reread")

    def __init__(self, raw):
        if not isinstance(raw, dict):
            raise ValueError("isn't a JSON object")
        unknown = sorted(set(raw) - {*self.TEXT, *self.TIMES, *self.LISTS})
        if unknown:
            raise ValueError(f"has unknown fields: {', '.join(unknown)}")
        v = {k: raw.get(k) for k in (*self.TEXT, *self.TIMES, *self.LISTS)}
        for k in self.TEXT:
            if v[k] is not None and (not isinstance(v[k], str) or not v[k].strip()):
                raise ValueError(f"has an empty `{k}` or one that isn't text")
        for k in self.TIMES:
            if v[k] is not None:
                v[k] = self._time(k, v[k])
        for k in self.LISTS:
            if v[k] is not None and not isinstance(v[k], list):
                raise ValueError(f"has a `{k}` that isn't a list")
        if v["reason"] is None or v["reference"] is None:
            raise ValueError("has no reason or reference")
        if all(v[k] is None for k in self.SELECTORS):
            raise ValueError("names no node, engine, run, time, host, page or re-read list")
        if v["column_cut_reread"] is not None and not re.fullmatch(r"[0-9a-f]{64}", v["column_cut_reread"]):
            raise ValueError("has a `column_cut_reread` that isn't 64 lowercase hex digits")
        if v["hosts"] is not None and (
                not v["hosts"] or any(type(h) is not int or not 0 <= h < 2**64 for h in v["hosts"])):
            raise ValueError("has an empty host list or a host that isn't a 64-bit number")
        listed = set()
        for d in v["doc_ids"] or []:
            if not isinstance(d, str) or not d or d.strip() != d:
                raise ValueError(f"lists an empty doc id or one with spaces around it: {d!r}")
            listed.add(doc_hash(d))
        for h in v["doc_hashes"] or []:
            if not isinstance(h, str) or not re.fullmatch(r"[0-9a-f]{16}", h):
                raise ValueError(f"has a doc hash that isn't 16 lowercase hex digits: {h!r}")
            listed.add(h)
        self.listed = listed if v["doc_ids"] is not None or v["doc_hashes"] is not None else None
        if self.listed is not None:
            if not listed:
                raise ValueError("has an empty page list")
            if v["at"] is None or v["source"] is None:
                raise ValueError("lists pages without `at` and `source`")
        if v["from"] and v["to"] and v["from"] >= v["to"]:
            raise ValueError("has `from` at or after `to`, which matches nothing")
        self.v = v

    @staticmethod
    def _time(name, text):
        if not isinstance(text, str):
            raise ValueError(f"has a `{name}` that isn't a time")
        # Python reads more forms than RFC 3339, such as a time without seconds.
        if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt ]([01][0-9]|2[0-3]):[0-9]{2}:[0-9]{2}([.][0-9]+)?"
                            r"([Zz]|[+-]([01][0-9]|2[0-3]):[0-5][0-9])", text):
            raise ValueError(f"has a `{name}` that isn't an RFC 3339 time with a time zone")
        if re.search(r"[.][0-9]{7}", text):
            # Python would cut it to microseconds and could then match a row the release doesn't.
            raise ValueError(f"has a `{name}` finer than a microsecond")
        return datetime.datetime.fromisoformat(re.sub(r"[Zz]$", "+00:00", text))

    @staticmethod
    def fields(pairs):
        """A JSON object as a dict. Python keeps the last of two fields with one name; the
        release refuses the file."""
        got = dict(pairs)
        if len(got) != len(pairs):
            raise ValueError("has the same field twice")
        return got

    def matches(self, row, run):
        v, at = self.v, row["ocred_at"]
        engine = row["ocr_engine"] or ""
        return ((v["node"] is None or v["node"] == row["node"])
                and (v["engine"] is None or v["engine"] in (engine, engine_key(engine)))
                and (v["run"] is None or v["run"] == run)
                and (v["column_cut_reread"] is None or v["column_cut_reread"] == row.get("column_cut_reread"))
                and (v["from"] is None or at >= v["from"])
                and (v["to"] is None or at < v["to"])
                and (self.listed is None or doc_hash(row["doc_id"]) in self.listed)
                and (v["hosts"] is None or row["node"].startswith("boinc-")))


def alto_name(row):
    """The ALTO stored with an ocr-local row, `<doc_id>.<node>.<stamp>.xml`, or None when the row
    doesn't say. The worker's part it came from, `pages/<issue>.<node>.<stamp>.parquet`, has the
    same stamp, so another reading by the same node is never taken for it."""
    m = re.fullmatch(r"pages/[^/]+?\.(.+)\.([0-9]{8}T[0-9]{6,12}Z)\.parquet", row["source_part"] or "")
    return f"{row['doc_id']}.{row['node']}.{m[2]}.xml" if m and m[1] == row["node"] else None


class Texts:
    """LoC's text, American Stories and ocr-local for a set of pages, from the curated copy."""

    def __init__(self, curated):
        self.curated = curated
        self._revoked = {}
        self._revoked_lock = threading.Lock()  # `ours` runs in several threads
        self._has_loc = set()

    def _loc_files(self, batch, bv):
        return glob.glob(os.path.join(self.curated, "pages", batch, f"v{bv:02d}", "*", "*.parquet"))

    def has_loc(self, batch, bv):
        """Whether the curated copy has the batch's LoC text yet (loc's second value). Once it
        has, it keeps it, so only a batch without is looked for again."""
        if (batch, bv) not in self._has_loc and self._loc_files(batch, bv):
            self._has_loc.add((batch, bv))
        return (batch, bv) in self._has_loc

    def loc(self, batch, bv, docs):
        import pyarrow.parquet as pq

        # Every run directory of the batch, oldest first, so the newest run's text wins.
        files = sorted(self._loc_files(batch, bv))
        wanted = [("doc_id", "in", sorted(docs))]
        got = {}
        for fp in files:
            for x in pq.read_table(fp, columns=["doc_id", "ocr_source", "text"], filters=wanted).to_pylist():
                if x["doc_id"] in docs and x["text"]:
                    got[x["doc_id"]] = x["text"]
        return got, bool(files)

    def american_stories(self, lccn, years, docs):
        import pyarrow.parquet as pq

        wanted = [("doc_id", "in", sorted(docs))]
        got = {}
        for y in sorted(years):
            for fp in sorted(glob.glob(os.path.join(self.curated, "american-stories/pages", lccn, f"{y}-*.parquet"))):
                for x in pq.read_table(fp, columns=["doc_id", "text"], filters=wanted).to_pylist():
                    if x["doc_id"] in docs and x["text"]:
                        got[x["doc_id"]] = x["text"]
        return got

    def revocations(self):
        """Every withdrawal under ocr-local/revoked/. The files are create-only, so one that was
        read once is kept; the directory is listed each time, so a new one counts at once."""
        base = os.path.join(self.curated, "ocr-local/revoked")
        try:
            names = sorted(n for n in os.listdir(base) if n.endswith(".json"))
        except FileNotFoundError:
            names = []
        with self._revoked_lock:
            for name in names:
                if name not in self._revoked:
                    try:
                        with open(os.path.join(base, name), encoding="utf-8") as f:
                            self._revoked[name] = Revocation(json.load(f, object_pairs_hook=Revocation.fields))
                    except ValueError as e:  # JSON and UTF-8 errors are ValueErrors too
                        raise BadRevocation(f"ocr-local/revoked/{name} {e}") from e
            return [self._revoked[name] for name in names]

    def ours(self, lccn, docs):
        """doc_id -> (engine, source, text, name of its ALTO or None): each
        page's newest reading that isn't withdrawn."""
        import pyarrow.parquet as pq

        revoked = self.revocations()
        wanted = [("doc_id", "in", sorted(docs))]
        got = {}
        files = sorted(glob.glob(os.path.join(self.curated, "ocr-local/pages", lccn, "*.parquet")))
        for fp in files:  # names start with the run time, so the newest wins
            run = os.path.basename(fp)[:-len(".parquet")]
            columns = ["doc_id", "ocr_engine", "ocr_source", "text", "node", "ocred_at", "source_part"]
            if "column_cut_reread" in pq.read_schema(fp).names:  # only files with marked rows have it
                columns.append("column_cut_reread")
            for x in pq.read_table(fp, columns=columns, filters=wanted).to_pylist():
                if x["doc_id"] in docs and x["text"] and not any(r.matches(x, run) for r in revoked):
                    got[x["doc_id"]] = (x["ocr_engine"] or "", x["ocr_source"] or "", x["text"], alto_name(x))
        return got

    def ours_alto(self, name):
        """The path of the ALTO `ours` named, or None if the curated copy doesn't have it."""
        path = os.path.join(self.curated, "ocr-local/alto", name)
        return path if os.path.isfile(path) else None


class ScanGone(Exception):
    """The scan server no longer has a buffer scan: a worker read it and deleted it after the
    page was selected."""


class SourceTruncated(Exception):
    """A JP2 whose codestream stops before its end. The bytes matched the index line (and the
    fetcher took them only if they matched the batch bag's md5), so the copy at LoC is the
    same: a retry or a re-fetch returns the same incomplete image."""


JP2_SIGNATURE = b"\x00\x00\x00\x0cjP  \r\n\x87\n"
J2K_SOC, J2K_SIZ, J2K_SOT, J2K_EOC = 0xFF4F, 0xFF51, 0xFF90, 0xFFD9


def jp2_codestream(raw):
    """(start, end) of a JP2's codestream, or a str saying where the file ends early, or None
    when this isn't a JP2 the check can judge (the decoder reports those)."""
    if raw[:4] == b"\xff\x4f\xff\x51":
        return 0, len(raw)
    if raw[:12] != JP2_SIGNATURE:
        return None
    pos = 0
    while pos < len(raw):
        if pos + 8 > len(raw):
            return f"the file ends inside a box header at byte {pos}"
        length, kind = struct.unpack_from(">I4s", raw, pos)
        header = 8
        if length == 1:
            if pos + 16 > len(raw):
                return f"the file ends inside a box header at byte {pos}"
            length, header = struct.unpack_from(">Q", raw, pos + 8)[0], 16
        elif length == 0:
            length = len(raw) - pos
        if length < header:
            return None
        if pos + length > len(raw):
            return (f"the {kind.decode('latin-1')!r} box declares {pos + length - len(raw)} bytes "
                    "past the end of the file")
        if kind == b"jp2c":
            return pos + header, pos + length
        pos += length
    return "the file ends before its codestream box"


def jp2_truncation(raw):
    """Why a JP2's codestream is cut short, from its box, marker and tile-part headers only
    (no decoding): a box or marker segment that runs past the end of the data, or a codestream
    that stops without its EOC marker. None when it reaches EOC, or when its structure is
    malformed in another way, which the decoder judges as before."""
    found = jp2_codestream(raw)
    if not isinstance(found, tuple):
        return found
    start, end = found
    if end - start < 2:
        return "the codestream ends before its SOC marker"
    if struct.unpack_from(">H", raw, start)[0] != J2K_SOC:
        return None
    pos, tiles = start + 2, None
    while True:  # the main header, up to the first tile-part
        if pos + 4 > end:
            return "the codestream ends inside its main header"
        marker, length = struct.unpack_from(">HH", raw, pos)
        if marker == J2K_SOT:
            break
        if marker >> 8 != 0xFF or length < 2:
            return None
        if pos + 2 + length > end:
            return f"main-header marker 0x{marker:04X} runs past the end of the codestream"
        if marker == J2K_SIZ and length >= 38:
            x, y, _, _, xt, yt, xt0, yt0 = struct.unpack_from(">8I", raw, pos + 6)
            if xt and yt and x > xt0 and y > yt0:
                tiles = -(-(x - xt0) // xt) * -(-(y - yt0) // yt)
        pos += 2 + length
    seen = set()
    while True:  # SOT to SOT by each tile-part's declared length (Psot)
        if pos + 12 > end:
            return "the codestream ends inside a tile-part header"
        marker, lsot, tile, psot, part, _ = struct.unpack_from(">HHHIBB", raw, pos)
        if marker != J2K_SOT or lsot != 10:
            return None
        seen.add(tile)
        if psot == 0:  # the last tile-part, which runs to EOC
            if end - pos < 14 or struct.unpack_from(">H", raw, end - 2)[0] != J2K_EOC:
                return f"tile {tile}'s last tile-part runs to the end of the codestream with no EOC marker"
            return None
        if psot < 14:
            return None
        if pos + psot > end:
            return (f"tile-part {part} of tile {tile} declares {pos + psot - end} bytes past the end "
                    "of the codestream")
        pos += psot
        if pos + 2 > end:
            of = f" of {tiles}" if tiles else ""
            return f"the codestream ends without an EOC marker after {len(seen)}{of} tiles"
        marker = struct.unpack_from(">H", raw, pos)[0]
        if marker == J2K_EOC:
            return None
        if marker != J2K_SOT:
            return None


def fetch_scan(server, p, timeout=120):
    url = f"{server.rstrip('/')}/scans/{p['scan']}"
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
    except urllib.error.HTTPError as e:
        if e.code == 404 and p["scan"].startswith("buffer/"):
            raise ScanGone(f"{p['scan']}: no longer on the scan server") from e
        raise
    if len(raw) != p["bytes"] or hashlib.sha256(raw).hexdigest() != p["sha256"]:
        raise ValueError("scan doesn't match its index line")
    if p["scan"].endswith(".jp2"):
        reason = jp2_truncation(raw)
        if reason:
            raise SourceTruncated(reason)
    return raw


class ScanDecodeError(Exception):
    def __init__(self, error, codec):
        from PIL import __version__, features

        super().__init__(str(error))
        self.original_type = type(error).__name__
        self.decoder = {"pillow": __version__, "codec": codec, "codec_version": features.version_codec(codec)}


def raise_decode_error(error, codec):
    from PIL import UnidentifiedImageError

    if (isinstance(error, UnidentifiedImageError)
            or "image file is truncated" in str(error)
            or "broken data stream when reading image file" in str(error)):
        raise ScanDecodeError(error, codec) from error
    raise error


def page_jpeg(raw, is_jp2, full_res=False):
    """The worker's page.jpg, as the quality runner makes it: grey, quality 75, a JP2 over
    4000 px decoded at half size; a grey JPEG under 40 Mpx and 20 MB goes as it is. With
    `full_res` (a VLM campaign's `--full-res`, #968 A/B on 26 Nov 2026: Xiaomi-OCR-0 reads
    full-resolution crops 2.6 points of CER better) a JP2 is decoded at its full size."""
    from PIL import Image, features

    Image.MAX_IMAGE_PIXELS = None
    codec = "jpg_2000" if is_jp2 else "jpg"
    if not features.check_codec(codec):
        raise RuntimeError(f"Pillow's {codec} decoder is unavailable")
    try:
        image = Image.open(io.BytesIO(raw))
    except OSError as error:
        raise_decode_error(error, codec)
    with image as im:
        if im.format != ("JPEG2000" if is_jp2 else "JPEG"):
            raise ValueError("scan format differs from its indexed file extension")
        if is_jp2 or len(raw) > 20_000_000 or im.mode != "L" or im.size[0] * im.size[1] > 40_000_000:
            if getattr(im, "format", "") == "JPEG2000" and max(im.size) > 4000 and not full_res:
                im.reduce = 1
            try:
                im.load()
            except OSError as error:
                raise_decode_error(error, codec)
            g = im.convert("L")
            buf = io.BytesIO()
            g.save(buf, "JPEG", quality=75)
            return buf.getvalue(), g.size
        try:
            im.load()
        except OSError as error:
            raise_decode_error(error, codec)
        return raw, im.size


def pending_chunks(camp_dir):
    return sorted(d for d in glob.glob(os.path.join(camp_dir, "c*")) if os.path.exists(os.path.join(d, "READY")))


def write_chunk(camp_dir, name, pages, prepared, alto_cache=None):
    """prepared: doc_id -> (jpeg bytes, alto bytes, texts dict, ours alto path or None)."""
    final = os.path.join(camp_dir, name)
    tmp = os.path.join(camp_dir, f".{name}.tmp")
    shutil.rmtree(tmp, ignore_errors=True)
    os.makedirs(os.path.join(tmp, "scans"))
    os.makedirs(os.path.join(tmp, "texts"))
    sums = []

    def put(rel, data):
        with open(os.path.join(tmp, rel), "wb") as f:
            f.write(data)
        sums.append(f"{hashlib.sha256(data).hexdigest()}  {rel}")

    langs = set()
    rows = []
    for p in pages:
        jpg, alto, texts, ours = prepared[p["doc_id"]]
        put(f"scans/{p['doc_id']}.jpg", jpg)
        put(f"scans/{p['doc_id']}.xml", alto)
        put(f"texts/{p['doc_id']}.json", json.dumps(texts).encode())
        put(f"texts/{p['doc_id']}.image-provenance.json", json.dumps({
            "schema": 1,
            "source": {k: p[k] for k in ("doc_id", "batch", "batch_version", "bytes", "sha256")},
            "jpeg": {"bytes": len(jpg), "sha256": hashlib.sha256(jpg).hexdigest()},
        }, sort_keys=True).encode())
        if ours:
            with open(ours, "rb") as f:
                put(f"texts/{p['doc_id']}.ours.xml", f.read())
        if alto_cache:
            with open(os.path.join(alto_cache, p["doc_id"] + ".provenance.json"), "rb") as f:
                put(f"texts/{p['doc_id']}.loc-provenance.json", f.read())
        rows.append(json.dumps(sample_row(p), sort_keys=True))
        langs.add(p["lang"])
    put("sample.jsonl", ("\n".join(rows) + "\n").encode())
    put("langs.txt", (",".join(sorted(langs)) + "\n").encode())
    with open(os.path.join(tmp, "SHA256SUMS"), "w") as f:
        f.write("\n".join(sums) + "\n")
    os.replace(tmp, final)
    with open(os.path.join(final, "READY"), "w") as f:
        f.write(f"{len(pages)}\n")


def prepare_page(server, texts, p, loc_text, as_text, ours, full_res=False):
    raw = fetch_scan(server, p)
    jpg, (w, h) = page_jpeg(raw, p["scan"].endswith(".jp2"), full_res)
    readers = [{"alto": False, "name": "loc-hist", "regions": [], "source": "loc-hist",
                "text": normalize_text(loc_text) or " "}]
    if as_text and normalize_text(as_text).strip():
        readers.append({"alto": False, "name": "as", "regions": [], "source": "american-stories",
                        "text": normalize_text(as_text)})
    if ours and normalize_text(ours[2]).strip():
        readers.append({"alto": False, "name": reader_name(ours[0], ours[1]), "regions": [],
                        "source": "ocr-local:" + (ours[1] or "tesseract"), "text": normalize_text(ours[2])})
    # Only beside the reading it belongs to: any other ALTO may be a withdrawn reading's.
    alto = texts.ours_alto(ours[3]) if ours and ours[3] else None
    return jpg, empty_alto(w, h), {"page": None, "readers": readers}, alto


def cached_alto(cache, doc):
    """Only original, hash-verified archive ALTO; never manufacture crop coordinates."""
    path = os.path.join(cache, doc + ".xml")
    receipt = os.path.join(cache, doc + ".provenance.json")
    with open(receipt) as f:
        provenance = json.load(f)
    with open(path, "rb") as f:
        raw = f.read()
    if hashlib.sha256(raw).hexdigest() != provenance["sha256"] or provenance["doc_id"] != doc:
        raise ValueError(f"{doc}: cached ALTO differs from its archive receipt")
    return raw


def process_chunk(a, texts, chunk, camp_dir, state, seq, done_path, skip_path):
    """Prepare one chunk of pages and write it to the outbox; returns (pages written, the
    number left for a retry, the next chunk number)."""
    return fill_chunk(a, texts, chunk, len(chunk), True, camp_dir, state, seq, done_path, skip_path)[:3]


def fill_chunk(a, texts, chunk, size, short_ok, camp_dir, state, seq, done_path, skip_path):
    """Prepare up to `size` of `chunk`'s pages, in order, and write them to the outbox as one
    chunk. A page that can't be prepared is replaced by the next of `chunk` not yet tried, so
    pages past `size` are a reserve. A chunk that still comes up short is written only if
    `short_ok`; otherwise only the pages never worth a retry are recorded (skipped.txt), and
    the rest are left for a later round. Returns (pages written, the number left for a retry, the next chunk number, how
    many of `chunk`'s pages were dealt with: those after it are for the next chunk)."""
    retry = 0
    docs = {p["doc_id"] for p in chunk}
    loc, as_map, ours = {}, {}, {}
    complete = True
    batches = sorted({(p["batch"], p["batch_version"]) for p in chunk})
    years = {}
    for p in chunk:
        years.setdefault(p["lccn"], set()).add(p["date"][:4])
    # Several at once: a worst-first list spreads a chunk over many batches and titles, and
    # nearly all of that time is waiting for the network disk.
    with concurrent.futures.ThreadPoolExecutor(max_workers=TEXT_READERS) as ex:
        for got, any_files in ex.map(lambda b: texts.loc(*b, docs), batches):
            loc.update(got)
            complete = complete and any_files
        for got in ex.map(lambda t: texts.american_stories(t, years[t], docs), sorted(years)):
            as_map.update(got)
        for got in ex.map(lambda t: texts.ours(t, docs), sorted(years)):
            ours.update(got)
    skipped, terminal, truncated = [], [], {}
    prepared = {}
    usable, at = [], []
    blocked = scan_quarantine.quarantined_ids(state) if getattr(a, "quarantine_decode", False) else set()
    for i, p in enumerate(chunk):
        if blocked and scan_quarantine.source_id(p) in blocked:
            log("scan remains quarantined", doc_id=p["doc_id"], sha256=p["sha256"])
            continue
        if p["doc_id"] not in loc:
            if complete:
                skipped.append((i, p["doc_id"], "no LoC text in the curated copy"))
            continue
        usable.append(p)
        at.append(i)
    if len(usable) < size and not short_ok:
        record_skipped(skip_path, [(d, why) for _, d, why in skipped])
        return 0, 0, seq, 0
    tried = 0
    while len(prepared) < size and tried < len(usable):
        wave = usable[tried : tried + size - len(prepared)]
        tried += len(wave)
        retry += prepare_wave(a, texts, wave, loc, as_map, ours, state, prepared, terminal, truncated)
    if truncated:
        log("source-truncated scans found", pages=sum(truncated.values()), batches=dict(sorted(truncated.items())))
    ok = [p for p in usable[:tried] if p["doc_id"] in prepared]
    if len(ok) < size and not short_ok:
        log("chunk came up short; its pages wait for the next round", pages=len(ok), chunk_pages=size)
        # Bar those never worth a retry: selected again, they'd keep a full chunk from forming.
        record_skipped(skip_path, [(d, why) for _, d, why in skipped] + terminal)
        return 0, retry, seq, 0
    used = len(chunk) if tried == len(usable) else at[tried - 1] + 1
    skipped = [(d, why) for i, d, why in skipped if i < used] + terminal
    if getattr(a, "alto_cache", None):
        # A corrupt source receipt is an integrity failure, not a permanently skipped page.
        for doc, (jpg, _, tx, ours_alto_path) in list(prepared.items()):
            prepared[doc] = (jpg, cached_alto(a.alto_cache, doc), tx, ours_alto_path)
    if ok:
        name = f"c{seq:05d}"
        write_chunk(camp_dir, name, ok, prepared, getattr(a, "alto_cache", None))
        with open(os.path.join(state, "chunks.txt"), "a") as f:
            f.write(f"{seq}\n")
        seq += 1
        with open(done_path, "a") as f:
            f.write("".join(f"{p['doc_id']}\t{name}\t{p['scan']}\t{p.get('bytes', '')}\t"
                            f"{'' if p.get('damage_rate') is None else p['damage_rate']}\n" for p in ok))
        log("chunk ready", chunk=name, pages=len(ok), with_as=sum(1 for p in ok if p["doc_id"] in as_map),
            with_ours=sum(1 for p in ok if p["doc_id"] in ours))
    record_skipped(skip_path, skipped)
    return len(ok), retry, seq, used


def record_skipped(skip_path, skipped):
    """Appends (doc, reason) pairs to skipped.txt: pages never selected again."""
    if skipped:
        with open(skip_path, "a") as f:
            f.write("".join(f"{d}\t{why}\n" for d, why in skipped))
        log("skipped", pages=len(skipped))


def prepare_wave(a, texts, wave, loc, as_map, ours, state, prepared, skipped, truncated):
    """Prepares `wave`'s pages into `prepared`, adding (doc, reason) to `skipped` for pages that
    are never worth a retry and counting source-truncated scans by batch in `truncated`; returns
    how many failed in a way worth a retry."""
    retry = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=a.workers) as ex:
        # --full-res only when set, so the half-size default calls prepare_page as before.
        full = {"full_res": True} if getattr(a, "full_res", False) else {}
        futs = {ex.submit(prepare_page, a.scan_server, texts, p, loc[p["doc_id"]],
                          as_map.get(p["doc_id"]), ours.get(p["doc_id"]), **full): p for p in wave}
        for fut in concurrent.futures.as_completed(futs):
            p = futs[fut]
            try:
                result = fut.result()
            except ScanGone as e:
                # Not a failure of this run: selection takes the page again only if its scan
                # is available again.
                log("scan gone; left for a later selection", doc_id=p["doc_id"], error=str(e)[:200])
                if getattr(a, "quarantine_decode", False):
                    scan_quarantine.record_retryable(state, p, e)
            except SourceTruncated as e:
                # Terminal for these bytes: never decoded, retried or counted as a decoder failure.
                log("scan truncated at source; not retried", doc_id=p["doc_id"], sha256=p["sha256"],
                    error=str(e)[:200])
                if getattr(a, "quarantine_decode", False):
                    scan_quarantine.record_source_truncated(state, p, str(e))
                else:
                    skipped.append((p["doc_id"], f"{scan_quarantine.SOURCE_TRUNCATED}: {e}"))
                batch = f"{p['batch']}_ver{int(p['batch_version']):02d}"
                truncated[batch] = truncated.get(batch, 0) + 1
            except ScanDecodeError as e:
                log("scan decode failed", doc_id=p["doc_id"], sha256=p["sha256"],
                    error_type=e.original_type, error=str(e)[:200])
                attempts = 0
                if getattr(a, "quarantine_decode", False):
                    attempts = scan_quarantine.record_failure(state, p, e, e.decoder)
                if attempts >= scan_quarantine.FAILURES_BEFORE_QUARANTINE:
                    log("scan quarantined; operator review required", doc_id=p["doc_id"], sha256=p["sha256"],
                        attempts=attempts, error_type=e.original_type, error=str(e)[:200])
                else:
                    retry += 1
                    log("page failed; will retry", doc_id=p["doc_id"], attempts=attempts,
                        error_type=e.original_type, error=str(e)[:200])
            except Exception as e:  # Not classified as corrupt: left for the next run.
                log("page failed; will retry", doc_id=p["doc_id"], error_type=type(e).__name__, error=str(e)[:200])
                if getattr(a, "quarantine_decode", False):
                    scan_quarantine.record_retryable(state, p, e)
                retry += 1
            else:
                if getattr(a, "quarantine_decode", False):
                    scan_quarantine.record_success(state, p)
                prepared[p["doc_id"]] = result
    return retry


def cmd_run(a):
    if not CAMPAIGN_RE.match(a.campaign):
        sys.exit("--campaign: 1-41 of [a-z0-9-]")
    if not os.path.isdir(os.path.join(a.curated, "pages")):
        sys.exit(f"{a.curated} has no pages/: the curated copy isn't mounted")
    state = os.path.join(a.state, a.campaign)
    camp_dir = os.path.join(a.outbox, a.campaign)
    os.makedirs(state, exist_ok=True)
    os.makedirs(camp_dir, exist_ok=True)
    done_path = os.path.join(state, "done.txt")
    skip_path = os.path.join(state, "skipped.txt")
    done = read_lines(done_path) | read_lines(skip_path)
    with open(a.pages) as f:
        candidates = [p for p in map(json.loads, f) if p["doc_id"] not in done]
    records = scan_quarantine.quarantined(state) if getattr(a, "quarantine_decode", False) else []
    blocked = {record["id"] for record in records}
    todo = [p for p in candidates if not blocked or scan_quarantine.source_id(p) not in blocked]
    log("start", campaign=a.campaign, todo=len(todo), done=len(done), quarantined=len(candidates) - len(todo))
    truncated = scan_quarantine.source_truncated_summary(records)
    if truncated["pages"]:
        log("source-truncated scans in campaign", campaign=a.campaign, **truncated)
    seq = 1 + max([int(os.path.basename(d)[1:]) for d in glob.glob(os.path.join(camp_dir, "c[0-9]*"))]
                  + [int(x) for x in read_lines(os.path.join(state, "chunks.txt"))] + [0])
    texts = Texts(a.curated)
    retry = 0
    pos = 0
    while pos < len(todo):
        while len(pending_chunks(camp_dir)) >= a.max_pending:
            if a.once:
                log("pending chunks at the limit; stopping", pending=a.max_pending)
                if retry:
                    log("pages left to retry", campaign=a.campaign, pages=retry)
                    sys.exit(1)
                return
            time.sleep(60)
        chunk = todo[pos : pos + a.chunk_pages]
        pos += len(chunk)
        _, r, seq = process_chunk(a, texts, chunk, camp_dir, state, seq, done_path, skip_path)
        retry += r
    if retry:
        # Pages in neither done.txt nor skipped.txt: fail, so systemd's Restart=on-failure
        # runs the list again, which takes only those pages.
        log("pages left to retry", campaign=a.campaign, pages=retry)
        sys.exit(1)
    log("done", campaign=a.campaign)


def scan_set(server, row):
    """`keep` or `buffer`: which set the scan an index line names is in now, from its sidecar
    (a few hundred bytes; the scan itself isn't read). None when neither has it (a buffer
    scan already read and deleted)."""
    m = DOC_RE.match(row["doc_id"])
    ext = "jp2" if row.get("format") == "jp2" else "jpg"
    rel = f"{row['batch']}/{m['lccn']}/{m['date']}/{int(m['ed'])}/{int(m['seq'])}.{ext}.json"
    for st in ("keep", "buffer"):
        req = urllib.request.Request(f"{server.rstrip('/')}/scans/{st}/{rel}", headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                r.read(1 << 16)
                return st
        except urllib.error.HTTPError as e:
            if e.code != 404:
                raise
    return None


def index_rows(server):
    req = urllib.request.Request(f"{server.rstrip('/')}/index/full.jsonl", headers={"User-Agent": USER_AGENT})
    out = {}
    with urllib.request.urlopen(req, timeout=300) as r:
        for line in io.TextIOWrapper(r, encoding="utf-8"):
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if row.get("resolution", "full") == "full" and DOC_RE.match(row.get("doc_id") or ""):
                out[row["doc_id"]] = row
    return out


def page_of(row, set_name, damage):
    m = DOC_RE.match(row["doc_id"])
    d = damage.get(row["doc_id"], {})
    ext = "jp2" if row.get("format") == "jp2" else "jpg"
    return {
        "batch": row["batch"],
        "batch_version": int(row.get("batch_version") or 1),
        "bytes": int(row["bytes"]),
        "damage_rate": d.get("damage_rate"),
        "date": m["date"],
        "doc_id": row["doc_id"],
        "edition": int(m["ed"]),
        "fetched_at": row.get("fetched_at", ""),
        "lang": lang_of(d.get("lang")),
        "lccn": m["lccn"],
        "scan": f"{set_name}/{row['batch']}/{m['lccn']}/{m['date']}/{int(m['ed'])}/{int(m['seq'])}.{ext}",
        "seq": int(m["seq"]),
        "sha256": row["sha256"],
    }


def last_chunk_at(state):
    """When the last chunk was written (chunks.txt's mtime). A state with none yet gets an
    empty chunks.txt, so --max-wait-secs counts from the follower's first round there."""
    path = os.path.join(state, "chunks.txt")
    if not os.path.exists(path):
        open(path, "a").close()
    return os.path.getmtime(path)


def staged_from_db(dsn):
    """doc_ids that already have a unit or a staging record in usnm_quality."""
    import subprocess

    p = subprocess.run(["psql", dsn, "-X", "-q", "-v", "ON_ERROR_STOP=1", "-At", "-c",
                        "SELECT doc_id FROM quality.unit_pages UNION SELECT doc_id FROM quality.staging"],
                       capture_output=True, text=True, timeout=1800)
    if p.returncode:
        raise RuntimeError(f"usnm_quality's staged pages: {p.stderr.strip()[-300:]}")
    return {line for line in p.stdout.split("\n") if line}


def cmd_follow(a):
    """The piggyback and the quality pass, as a loop: every page the fetcher writes
    (OCR's and the quality pass's) that no campaign has staged gets a unit, in fetch order,
    in chunks of --chunk-pages: a part chunk only once no chunk has been written for
    --max-wait-secs, so a trickle of fetches doesn't become a stream of small units, and a
    page that can't be prepared is replaced by the next rather than shrinking its chunk.

    It never deletes a scan (rule of 8 November 2026): its only requests of the scan server are
    GETs. Until then it DELETEd the quality pass's buffer scans once their chunk had shipped,
    bar the most damaged up to --keep-bytes; there is no such code now, and --keep-bytes,
    --keep-verify, --ocr-docs, --ocr-active and --quality-docs, which only steered it, are
    accepted and ignored so an installed unit still starts. Its old kept.tsv, deleted.txt,
    retired.txt and followed.txt are left alone, unread."""
    import pyarrow.parquet as pq

    if not CAMPAIGN_RE.match(a.campaign):
        sys.exit("--campaign: 1-41 of [a-z0-9-]")
    if not os.path.isdir(os.path.join(a.curated, "pages")):
        sys.exit(f"{a.curated} has no pages/: the curated copy isn't mounted")
    state = os.path.join(a.state, a.campaign)
    camp_dir = os.path.join(a.outbox, a.campaign)
    os.makedirs(state, exist_ok=True)
    os.makedirs(camp_dir, exist_ok=True)
    done_path = os.path.join(state, "done.txt")
    skip_path = os.path.join(state, "skipped.txt")
    texts = Texts(a.curated)
    absent_path = os.path.join(state, "absent.txt")
    reported = None
    while True:
        # Pages with a unit or a staging record anywhere (usnm_quality), plus a static list of
        # older campaigns' pages; with neither, stop rather than stage pages twice.
        staged = read_lines(a.staged) if a.staged else set()
        if a.staged_dsn:
            staged |= staged_from_db(a.staged_dsn)
        elif not a.staged or not os.path.exists(a.staged):
            sys.exit("follow needs --staged-dsn or an existing --staged list")
        # Index lines whose scan was gone when last looked at, by fetch time: skipped until
        # the page is fetched again.
        absent = {}
        if os.path.exists(absent_path):
            with open(absent_path) as f:
                for line in f:
                    d, _, at = line.rstrip("\n").partition("\t")
                    absent[d] = at
        done = read_lines(done_path) | read_lines(skip_path)
        quarantined = scan_quarantine.quarantined(state) if getattr(a, "quarantine_decode", False) else []
        truncated = scan_quarantine.source_truncated_summary(quarantined)
        if truncated["pages"] and truncated != reported:
            log("source-truncated scans in campaign", campaign=a.campaign, **truncated)
        reported = truncated
        blocked_ids = {record["id"] for record in quarantined}
        blocked_docs = {record["source"]["doc_id"] for record in quarantined}
        rows, excluded, has_loc, no_text = [], 0, {}, 0
        for doc, row in index_rows(a.scan_server).items():
            if doc in staged or doc in done or absent.get(doc) == row.get("fetched_at", ""):
                continue
            if doc in blocked_docs and scan_quarantine.source_id(row) in blocked_ids:
                excluded += 1
                continue
            # A batch the curated copy has no LoC text for yet: process_chunk would leave its
            # pages for later, so they mustn't count towards a full chunk.
            batch = (row["batch"], int(row.get("batch_version") or 1))
            if batch not in has_loc:
                has_loc[batch] = texts.has_loc(*batch)
            if not has_loc[batch]:
                no_text += 1
                continue
            rows.append(row)
        if excluded:
            log("quarantined scans excluded", campaign=a.campaign, pages=excluded)
        if no_text:
            log("waiting for the curated copy's LoC text", campaign=a.campaign, pages=no_text,
                batches=sum(1 for v in has_loc.values() if not v))
        rows.sort(key=lambda r: (r.get("fetched_at", ""), r["doc_id"]))
        slots = max(0, a.max_pending - len(pending_chunks(camp_dir)))
        # Pages past a chunk's --chunk-pages stand in for any that can't be prepared.
        reserve = max(1, a.chunk_pages // 10)
        # 0 never waits: a chunks.txt just created can carry an mtime a hair ahead of time.time().
        overdue = a.max_wait_secs <= 0 or time.time() - last_chunk_at(state) >= a.max_wait_secs
        if len(rows) < a.chunk_pages and not overdue:
            if rows:
                log("waiting for a full chunk", campaign=a.campaign, pages=len(rows), chunk_pages=a.chunk_pages)
            rows = []
        todo = []
        for r in rows:
            if not slots or len(todo) >= slots * a.chunk_pages + reserve:
                break
            st = scan_set(a.scan_server, r)
            if st:
                todo.append((r, st))
            else:
                with open(absent_path, "a") as f:
                    f.write(f"{r['doc_id']}\t{r.get('fetched_at', '')}\n")
        wrote = 0
        if todo:
            damage = {}
            for (batch, bv) in sorted({(r["batch"], int(r.get("batch_version") or 1)) for r, _ in todo}):
                path = os.path.join(a.curated, "audit/damage/v2", f"{batch}_ver{bv:02d}.parquet")
                if os.path.exists(path):
                    want = {r["doc_id"] for r, _ in todo}
                    for x in pq.read_table(path, columns=["doc_id", "lang", "damage_rate"]).to_pylist():
                        if x["doc_id"] in want:
                            damage[x["doc_id"]] = x
            pages = [page_of(r, st, damage) for r, st in todo]
            seq = 1 + max([int(os.path.basename(d)[1:]) for d in glob.glob(os.path.join(camp_dir, "c[0-9]*"))]
                          + [int(x) for x in read_lines(os.path.join(state, "chunks.txt"))] + [0])
            pos = 0
            while pos < len(pages) and wrote < slots:
                # A part chunk only when overdue; a round that writes a full chunk restarts
                # --max-wait-secs, so its remainder isn't overdue either.
                short_ok = overdue and (not wrote or a.max_wait_secs <= 0)
                n, _, seq, used = fill_chunk(a, texts, pages[pos : pos + a.chunk_pages + reserve], a.chunk_pages,
                                             short_ok, camp_dir, state, seq, done_path, skip_path)
                if not used:
                    log("waiting for a full chunk", campaign=a.campaign, pages=len(pages) - pos,
                        chunk_pages=a.chunk_pages)
                    break
                pos += used
                wrote += 1 if n else 0
        if a.once:
            return
        wait_for_room(camp_dir, a.max_pending, a.every_secs, busy=slots == 0 or bool(wrote))


def wait_for_room(camp_dir, max_pending, every_secs, busy, poll_secs=15, min_secs=60):
    """Waits for the next round: --every-secs when the last one had room and found nothing to
    feed. After a round that made chunks or found the outbox full, only until the shipper takes
    one (polled every 15 s; at least a minute,
    at most --every-secs), since the shipper drains a full outbox in minutes and a flat sleep
    left it empty for the rest of it."""
    if not busy:
        time.sleep(every_secs)
        return
    start = time.monotonic()
    time.sleep(min(min_secs, every_secs))
    while time.monotonic() - start < every_secs and len(pending_chunks(camp_dir)) >= max_pending:
        time.sleep(poll_secs)


def bag_md5(raw):
    """The md5 a bag records for `raw`. It is an integrity check, not security, so it is allowed
    where FIPS mode disables md5 for security; Python before 3.9 has no such keyword."""
    try:
        return hashlib.md5(raw, usedforsecurity=False).hexdigest()
    except TypeError:
        return hashlib.md5(raw).hexdigest()


def sidecar_mismatch(raw, side):
    """Why `raw` isn't the JP2 its fetcher's sidecar records, or None: a JP2 with this size,
    sha256 and bag md5 (the fetcher's matches_sidecar, for a JP2)."""
    if not isinstance(side, dict):
        return "its sidecar isn't a JSON object"
    if side.get("format") != "jp2":
        return "its sidecar doesn't record a JP2"
    md5 = side.get("md5")
    if md5 is None:
        return "its sidecar has no md5"
    if side.get("bytes") != len(raw):
        return f"it is {len(raw)} bytes; its sidecar says {side.get('bytes')}"
    if side.get("sha256") != hashlib.sha256(raw).hexdigest():
        return "its sha256 isn't its sidecar's"
    if md5 != bag_md5(raw):
        return "its md5 isn't its sidecar's"
    return None


def cmd_jp2_check(a):
    # Several at once: with --verify-sidecar every scan is read whole for its md5, and that is
    # mostly waiting for the disks. hashlib lets the other threads run while it hashes.
    with concurrent.futures.ThreadPoolExecutor(max_workers=JP2_CHECK_WORKERS) as pool:
        for line in pool.map(lambda path: jp2_check_scan(path, a.verify_sidecar), a.scan):
            print(line)


def jp2_check_scan(path, verify_sidecar):
    name, side = path, None
    try:
        if verify_sidecar:
            name = f"{path}.json"
            with open(name, "rb") as f:
                side = f.read()
            name = path
        with open(path, "rb") as f:
            if os.fstat(f.fileno()).st_size == 0:
                return jp2_check_line(b"", side)
            # Mapped, so a scan that isn't verified has only its headers read.
            with mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as raw:
                return jp2_check_line(raw, side)
    except OSError as e:
        sys.exit(f"jp2-check: can't read {name}: {type(e).__name__}: {e}")


def jp2_check_line(raw, side):
    if side is not None:
        try:
            why = sidecar_mismatch(raw, json.loads(side))
        except ValueError:
            why = "its sidecar doesn't parse"
        if why:
            return f"unverified\t{why}"
    reason = jp2_truncation(raw)
    return "ok" if reason is None else f"truncated\t{reason}"


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("select")
    s.add_argument("--index", required=True)
    s.add_argument("--staged", required=True)
    s.add_argument("--curated", required=True)
    s.add_argument("--count", type=int, default=0)
    s.add_argument("--out", required=True)
    s.add_argument("--order", choices=["damage", "fetched"], default="damage")
    s.add_argument("--non-english", action="store_true", help="only pages explicitly scored as non-English")
    s.add_argument("--language", help="only pages in this language (fre, ger, cze and rum as their ISO 639-3 codes)")
    s.add_argument("--classified", action="store_true",
                   help="only pages whose damage record names a known language: none is taken as English")
    s.add_argument("--exclude-language", action="append",
                   help="leave out pages in this language; may repeat")
    s.add_argument("--scan-server", help="check actual scan availability before taking --count pages")
    s.add_argument("--damage-dsn-file", help="query indexed quality.page_summary instead of rereading corpus Parquet")
    s.add_argument("--quarantine-state", help="campaign state whose quarantined scan fingerprints are excluded")
    r = sub.add_parser("run")
    r.add_argument("--campaign", required=True)
    r.add_argument("--pages", required=True)
    r.add_argument("--curated", required=True)
    r.add_argument("--scan-server", required=True)
    r.add_argument("--outbox", required=True)
    r.add_argument("--state", required=True)
    r.add_argument("--chunk-pages", type=int, default=500)
    r.add_argument("--max-pending", type=int, default=5)
    r.add_argument("--workers", type=int, default=4)
    r.add_argument("--once", action="store_true", help="stop instead of waiting at --max-pending")
    r.add_argument("--alto-cache", help="original bulk-archive ALTO with per-page SHA256 provenance receipts")
    r.add_argument("--quarantine-decode", action="store_true",
                   help="quarantine repeated known decoder failures of the same verified scan")
    r.add_argument("--full-res", action="store_true",
                   help="decode JP2s at full size, not half (VLM campaigns, #968 A/B): the "
                        "campaign's ship must stage with --qwen-crop-res full")
    w = sub.add_parser("follow")
    w.add_argument("--campaign", required=True)
    w.add_argument("--curated", required=True)
    w.add_argument("--scan-server", required=True)
    w.add_argument("--outbox", required=True)
    w.add_argument("--state", required=True)
    w.add_argument("--staged", help="doc_ids older campaigns staged, one a line")
    w.add_argument("--staged-dsn", help="usnm_quality: pages with a unit or a staging record are left out")
    # Accepted and ignored: they steered the scan deletes follow no longer has (8 Nov 2026).
    w.add_argument("--ocr-docs", help="ignored (follow deletes no scans)")
    w.add_argument("--ocr-active", help="ignored (follow deletes no scans)")
    w.add_argument("--quality-docs", help="ignored (follow deletes no scans)")
    w.add_argument("--chunk-pages", type=int, default=500)
    w.add_argument("--max-pending", type=int, default=5)
    w.add_argument("--workers", type=int, default=4)
    w.add_argument("--every-secs", type=int, default=600)
    w.add_argument("--max-wait-secs", type=int, default=6 * 3600,
                   help="write a part chunk once no chunk has been written for this long")
    w.add_argument("--keep-bytes", type=int, default=0, help="ignored (follow deletes no scans)")
    w.add_argument("--keep-verify", type=int, default=500, help="ignored (follow deletes no scans)")
    w.add_argument("--once", action="store_true")
    w.add_argument("--quarantine-decode", action="store_true",
                   help="quarantine repeated verified decoder failures for operator review")
    j = sub.add_parser("jp2-check", help="say which scans are JP2s cut short at their source")
    j.add_argument("--scan", action="append", required=True)
    j.add_argument("--verify-sidecar", action="store_true",
                   help="judge only a scan that is what its <scan>.json records")
    a = ap.parse_args(argv)
    if a.cmd == "jp2-check":
        cmd_jp2_check(a)
    elif a.cmd == "select":
        cmd_select(a)
    else:
        if not 1 <= a.chunk_pages <= 500:
            sys.exit("--chunk-pages: 1 to 500")
        if a.cmd == "follow" and a.max_wait_secs < 0:
            sys.exit("--max-wait-secs: 0 or more")
        cmd_follow(a) if a.cmd == "follow" else cmd_run(a)


if __name__ == "__main__":
    main()
