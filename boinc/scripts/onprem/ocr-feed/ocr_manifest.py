#!/usr/bin/env python3
"""Prefetch manifests for OCR's queued pages (#1055, #962), for the scan fetcher's queue.

User OCR requests (the `ocr-priority` queue) wait for scans nobody stages. This finds the
pages queued for OCR that have no outcome yet and no scan on the storage host's scan server, users'
first, and PUTs them through the scan server as /manifests/queue-ocr-<stamp>/manifest.parquet,
which the fetcher (usnm-loc-fetch, OCR's manifests before the quality pass's) fetches inside
the host's global LoC budget. It runs in the batch container (usnm-ocr-manifest.timer).

  ocr_manifest.py build --state DIR [--days 14] [--max-pages 1000] [--reasons user,bulk]
      [--curated-url /srv/usnm-lake/curated]
      [--curated-copy /srv/curated] [--scan-server http://<scanfetch-host>:<port>]
      [--what-if]

--scan-server (else the SCAN_SERVER environment variable) is required, for build-quality too.

What OCR queued, and what it finished, are the lake's own records: curated
`ocr-local/queued/<day>/*.parquet` (doc_id, batch, reason, language, queued_at) and
`ocr-local/outcomes/<day>/*.parquet` (doc_id, outcome). Since the Azure exit the ledger is
the on-prem lake, read from its directory (/srv/usnm-lake/curated, over NFS); an https
--curated-url still reads a blob container with this container's Arc identity. Each file is
kept in --state so it is read once. The damage score and language come from the on-prem
curated copy. A new manifest is made only when the last one's pages are mostly on the scan
server (90%) or it is a day old, so the fetcher's queue never piles up.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
import datetime as dt
import fcntl
import glob
import io
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

DOC_RE = re.compile(r"^(?P<lccn>[a-z0-9]+)_(?P<date>\d{4}-\d{2}-\d{2})_ed-(?P<ed>\d+)_seq-(?P<seq>\d+)$")
FORMAT = "usnm-prefetch-manifest/1"
# The manifest-level selection tag (usnm_ocr_contract::prefetch::SELECTION_KEY, #2139).
SELECTION_KEY = "usnm.selection"
HELD_ONLY = "held-only-v1"
HELD_ONLY_PREFIX = "queue-quality-held-"
SELECTION_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
DEFAULT_QUARANTINE_ROOT = "/var/lib/usnm-quality-feed"
USER_AGENT = "usnewsmap-ocr-manifest/1 (+https://usnewsmap.com)"
# A page goes into at most this many manifests a week without its scan arriving.
MAX_TRIES = 3
# New claims looked up a run, and for how long (under the quality follower's lock): the
# rest wait for the next run.
MAX_CLAIM_CHECKS = 500
CLAIM_CHECK_SECS = 60
# Sidecar checks against the scan server (on-prem, not LoC) run this many at a time, and
# build looks pages up this many to a chunk. One at a time, a queue of ~170k already-staged
# pages took past the unit's 1 h limit, so no queue-ocr manifest was written at all.
CHECK_WORKERS = 16
CHECK_CHUNK = 512


def log(msg, **kv):
    print(json.dumps({"msg": msg, **kv}, sort_keys=True), flush=True)


def arc_token(resource="https://storage.azure.com/"):
    """A token for this machine's Arc identity (the challenge flow: a 401 names a file only
    root can read, whose contents prove the caller is local)."""
    url = ("http://localhost:40342/metadata/identity/oauth2/token?api-version=2020-06-01&resource="
           + urllib.parse.quote(resource, safe=""))
    try:
        urllib.request.urlopen(urllib.request.Request(url, headers={"Metadata": "true"}), timeout=15)
        raise RuntimeError("the Arc agent answered without a challenge")
    except urllib.error.HTTPError as e:
        chal = e.headers.get("WWW-Authenticate", "")
        if "realm=" not in chal:
            raise
        path = chal.split("realm=", 1)[1].strip()
        if not path.startswith("/var/opt/azcmagent/tokens/"):
            raise RuntimeError(f"unexpected challenge path {path}")
        with open(path) as f:
            secret = f.read().strip()
    req = urllib.request.Request(url, headers={"Metadata": "true", "Authorization": f"Basic {secret}"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read())["access_token"]


class Lake:
    def __init__(self, base):
        self.base = base.rstrip("/")
        self.token = None

    def _req(self, url):
        if self.token is None:
            self.token = arc_token()
        return urllib.request.Request(url, headers={
            "Authorization": "Bearer " + self.token, "x-ms-version": "2021-08-06", "User-Agent": USER_AGENT})

    def _open(self, url, timeout):
        """urlopen with three tries: the lake's TLS handshake from home times out now and then."""
        import time

        for attempt in range(3):
            try:
                return urllib.request.urlopen(self._req(url), timeout=timeout)
            except (urllib.error.URLError, TimeoutError) as e:
                if isinstance(e, urllib.error.HTTPError) and e.code < 500:
                    raise
                if attempt == 2:
                    raise
                time.sleep(10 * (attempt + 1))

    def list(self, prefix):
        names, marker = [], ""
        while True:
            q = f"{self.base}?restype=container&comp=list&prefix={urllib.parse.quote(prefix)}"
            if marker:
                q += f"&marker={urllib.parse.quote(marker)}"
            with self._open(q, 60) as r:
                root = ET.fromstring(r.read())
            names += [n.text for n in root.iter("Name")]
            marker = (root.findtext("NextMarker") or "").strip()
            if not marker:
                return names

    def get(self, name):
        with self._open(f"{self.base}/{urllib.parse.quote(name)}", 120) as r:
            return r.read()


class LocalLake:
    """The curated lake as a directory (the on-prem ledger since the Azure exit, read over
    NFS), with Lake's list and get."""

    def __init__(self, base):
        self.base = base.rstrip("/")
        # A missing or mistyped root (or an unmounted share) must fail the run, not read as
        # a ledger with nothing queued.
        if not os.path.isdir(os.path.join(self.base, "ocr-local", "queued")):
            raise SystemExit(f"--curated-url {base}: no ocr-local/queued there; is the lake mounted?")

    def list(self, prefix):
        d = os.path.join(self.base, prefix)
        if not os.path.isdir(d):
            return []
        return sorted(prefix + n for n in os.listdir(d) if not n.startswith("."))

    def get(self, name):
        with open(os.path.join(self.base, name), "rb") as f:
            return f.read()


def open_lake(url):
    """A Lake for an https URL, a LocalLake for a directory."""
    return Lake(url) if url.startswith(("http://", "https://")) else LocalLake(url)


def cached_rows(lake, state, kind, days, columns):
    """Every row of every file kept under <state>/<kind>/, first copying there any
    ocr-local/<kind>/<day>/*.parquet of the last `days` days not yet kept (with no lake,
    none). Kept files are never pruned, so rows from earlier days stay in."""
    import pyarrow.parquet as pq

    keep = os.path.join(state, kind)
    os.makedirs(keep, exist_ok=True)
    today = dt.datetime.now(dt.timezone.utc).date()
    rows = []
    for back in range(days if lake else 0):
        day = (today - dt.timedelta(days=back)).isoformat()
        for name in lake.list(f"ocr-local/{kind}/{day}/"):
            if not name.endswith(".parquet"):
                continue
            local = os.path.join(keep, day + "-" + os.path.basename(name))
            if not os.path.exists(local):
                body = lake.get(name)
                with open(local + ".tmp", "wb") as f:
                    f.write(body)
                os.replace(local + ".tmp", local)
    for local in sorted(glob.glob(os.path.join(keep, "*.parquet"))):
        rows += pq.read_table(local, columns=columns).to_pylist()
    return rows


def staged_pairs(scan_server):
    """(batch, doc_id) of every full-size scan the fetcher has written, with the index line:
    the scan server's index, read as a stream. The index is fetch history: a buffer scan
    can have been read and deleted since, so [`available`] checks the ones that matter."""
    out = {}
    req = urllib.request.Request(f"{scan_server.rstrip('/')}/index/full.jsonl", headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=300) as r:
        for line in io.TextIOWrapper(r, encoding="utf-8"):
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if row.get("resolution", "full") == "full" and row.get("doc_id") and row.get("batch"):
                out[(row["batch"], row["doc_id"])] = row
    return out


def available(scan_server, row, sets=("keep", "buffer")):
    """Whether the scan an index line names is still on the scan server: its sidecar
    (`<scan>.json`, a few hundred bytes) is there, keep set then buffer set, since the line
    doesn't say which. A read buffer scan's sidecar is renamed `.done` before the scan goes,
    so a missing sidecar means the scan is gone or going. The scan itself is never read."""
    m = DOC_RE.match(row["doc_id"])
    if not m:
        return False
    ext = "jp2" if row.get("format") == "jp2" else "jpg"
    rel = f"{row['batch']}/{m['lccn']}/{m['date']}/{int(m['ed'])}/{int(m['seq'])}.{ext}.json"
    for s in sets:
        req = urllib.request.Request(f"{scan_server.rstrip('/')}/scans/{s}/{rel}", headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                if r.status == 200:
                    r.read(1 << 16)
                    return True
        except urllib.error.HTTPError as e:
            if e.code != 404:
                raise
    return False


def damage_of(copy, batch, bv, docs):
    import pyarrow.parquet as pq

    path = os.path.join(copy, "audit/damage/v2", f"{batch}_ver{int(bv):02d}.parquet")
    if not os.path.exists(path):
        return {}
    t = pq.read_table(path, columns=["doc_id", "lang", "decision", "damage_rate"]).to_pylist()
    return {x["doc_id"]: x for x in t if x["doc_id"] in docs}


def pending(queued, outcomes, reasons):
    """The newest queue record of each page still outstanding, in priority order. As
    usnm-ocr-local's Ledger::outstanding: a page is outstanding with no outcome, with an
    outcome older than its newest queue record, or when that outcome is a dead letter for
    `unroutable` (it goes round again); any other later outcome (imported, not_sent, a
    terminal dead letter) ends it."""
    latest = {}
    for o in outcomes:
        if not o.get("at"):
            continue
        cur = latest.get(o["doc_id"])
        if cur is None or o["at"] >= cur["at"]:
            latest[o["doc_id"]] = o
    last = {}
    for q in queued:
        if q.get("reason") not in reasons or not DOC_RE.match(q.get("doc_id") or ""):
            continue
        cur = last.get(q["doc_id"])
        if cur is None or q["queued_at"] > cur["queued_at"]:
            last[q["doc_id"]] = q

    def outstanding(q):
        o = latest.get(q["doc_id"])
        return (o is None or o["at"] < q["queued_at"]
                or (o.get("outcome") == "dead_lettered" and o.get("cause") == "unroutable"))

    out = [q for q in last.values() if outstanding(q)]
    rank = {r: i for i, r in enumerate(reasons)}
    out.sort(key=lambda q: (rank[q["reason"]], q["queued_at"], q["doc_id"]))
    return out


def manifest_bytes(rows, selection=None):
    """The fetcher's manifest (usnm_ocr_contract::prefetch): its columns, types, issue order
    and the usnm.format key; with `selection`, the usnm.selection key too (#2139), which the
    fetcher ignores."""
    import pyarrow as pa
    import pyarrow.parquet as pq

    rows = sorted(rows, key=lambda r: (r["batch"], r["lccn"], r["date"], r["edition"], r["seq"], r["doc_id"]))
    schema = pa.schema([
        ("doc_id", pa.string()), ("batch", pa.string()), ("batch_version", pa.int16()),
        ("lccn", pa.string()), ("date", pa.date32()), ("edition", pa.int16()), ("seq", pa.int16()),
        ("lang", pa.string()), ("decision", pa.string()), ("damage_rate", pa.float64()),
        ("item_url", pa.string()),
    ], metadata={"usnm.format": FORMAT, **({SELECTION_KEY: selection} if selection else {})})
    if selection is not None and not SELECTION_RE.match(selection):
        raise ValueError(f"invalid selection tag {selection!r}")
    t = pa.Table.from_pylist(rows, schema=schema)
    buf = io.BytesIO()
    pq.write_table(t, buf, compression="zstd")
    return buf.getvalue()


def row_of(q, dmg):
    m = DOC_RE.match(q["doc_id"])
    d = dmg.get(q["doc_id"], {})
    date = dt.date.fromisoformat(m["date"])
    ed = int(m["ed"])
    rate = d.get("damage_rate")
    return {
        "doc_id": q["doc_id"],
        "batch": q["batch"],
        "batch_version": int(q.get("batch_version") or 1),
        "lccn": m["lccn"],
        "date": date,
        "edition": ed,
        "seq": int(m["seq"]),
        "lang": d.get("lang") or q.get("language"),
        "decision": d.get("decision") or "detected",
        "damage_rate": float(rate) if rate is not None else 0.0,
        "item_url": f"https://www.loc.gov/item/{m['lccn']}/{m['date']}/ed-{ed}/",
    }


def read_ocr_docs(state):
    """ocr-docs.txt's doc_ids: every page OCR asked for."""
    path = os.path.join(state, "ocr-docs.txt")
    if not os.path.exists(path):
        return set()
    with open(path) as f:
        return {line.strip() for line in f if line.strip()}


def still_there(scan_server, rows, state):
    """doc_ids of `rows` (index lines) whose scans are still on the scan server. The index is
    fetch history: a claim on a scan whose sidecar is gone would keep the quality follower from
    looking it up while OCR waits on a fresh fetch of it (whose manifest claims it then). One
    the scan server can't check is claimed, and if it doesn't answer, so is the rest: a claim
    errs on the side of keeping a scan.

    A miss is remembered by its fetch (claim-misses.txt), so the page is looked up again only
    once it's fetched again. At most MAX_CLAIM_CHECKS are looked up a run, for at most
    CLAIM_CHECK_SECS; the rest wait for the next run."""
    path = os.path.join(state, "claim-misses.txt")
    misses = set()
    if os.path.exists(path):
        with open(path) as f:
            misses = {tuple(line.rstrip("\n").split("\t", 1)) for line in f if "\t" in line}

    def fetch(row):
        return (row["doc_id"], row.get("fetched_at") or "")

    todo = [r for r in rows if fetch(r) not in misses]
    out, missed = [], set()
    start = time.monotonic()
    for i, row in enumerate(todo):
        if i >= MAX_CLAIM_CHECKS or time.monotonic() - start >= CLAIM_CHECK_SECS:
            log("new claims left for the next run", pages=len(todo) - i)
            break
        try:
            if available(scan_server, row):
                out.append(row["doc_id"])
            elif row.get("fetched_at"):
                missed.add(fetch(row))
        except urllib.error.HTTPError:
            out.append(row["doc_id"])
        except (urllib.error.URLError, OSError) as e:
            log("claim check got no answer; the rest claimed unchecked", doc_id=row["doc_id"], error=str(e)[:200])
            out += [r["doc_id"] for r in todo[i:]]
            break
    # Only the misses of pages still waiting for a claim.
    misses = (misses & {fetch(r) for r in rows}) | missed
    with open(path + ".tmp", "w") as f:
        f.write("".join(f"{d}\t{at}\n" for d, at in sorted(misses)))
    os.replace(path + ".tmp", path)
    return out


def record_ocr_docs(state, docs, have):
    """Adds to ocr-docs.txt the ones of `docs` not in `have` (read_ocr_docs's set, updated in
    place). Returns how many."""
    new = [d for d in dict.fromkeys(docs) if d not in have]
    if new:
        with open(os.path.join(state, "ocr-docs.txt"), "a") as f:
            f.write("".join(f"{d}\n" for d in new))
        have.update(new)
    return len(new)


def write_ocr_active(state, docs):
    """ocr-active.txt: of every page OCR asked for, the ones it still wants (no outcome has
    ended them). Rewritten whole each run, unlike ocr-docs.txt's history: the quality
    feeder holds a kept scan in it, counted and never evicted, until OCR is done with it."""
    path = os.path.join(state, "ocr-active.txt")
    with open(path + ".tmp", "w") as f:
        f.write("".join(f"{d}\n" for d in sorted(docs)))
    os.replace(path + ".tmp", path)


@contextmanager
def claims_lock(path):
    """Holds `path`'s exclusive flock while OCR's claims are published: the quality follower
    reads them and evicts kept scans under the same lock (its kept.tsv.lock), so it never
    weighs its kept list against claims published halfway through a round."""
    if not path:
        yield
        return
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def cmd_build(a):
    os.makedirs(a.state, exist_ok=True)
    reasons = [r for r in a.reasons.split(",") if r]
    if not reasons or not all(re.match(r"^[a-z]+$", r) for r in reasons):
        sys.exit("--reasons: comma-separated reasons, such as user,bulk")
    last_path = os.path.join(a.state, "last.json")
    index = staged_pairs(a.scan_server)
    busy = None
    if os.path.exists(last_path):
        with open(last_path) as f:
            last = json.load(f)
        pairs = [tuple(p) for p in last.get("pairs", [])]
        on = sum(1 for p in pairs if p in index)
        if not pairs and last.get("docs"):  # written before pairs were kept
            docs = {d for _, d in index}
            pairs = last["docs"]
            on = sum(1 for d in pairs if d in docs)
        age = dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(last["at"])
        if on < 0.9 * len(pairs) and age < dt.timedelta(days=1):
            busy = {"manifest": last["name"], "on_server": on, "pages": len(pairs)}
    # Refreshed even while the last manifest is still being fetched: a claim below is for
    # good, so it must see every page queued since and every outcome (a page OCR is done
    # with mustn't be claimed). Each lake file is fetched once, so a run is mostly listings.
    lake = open_lake(a.curated_url)
    queued = cached_rows(lake, a.state, "queued", a.days,
                         ["doc_id", "batch", "batch_version", "reason", "language", "queued_at"])
    outcomes = cached_rows(lake, a.state, "outcomes", a.days, ["doc_id", "outcome", "cause", "at"])
    outstanding = list(pending(queued, outcomes, reasons))
    newest = max((q["queued_at"] for q in queued if q.get("queued_at")), default=None)
    if newest is not None and dt.datetime.now(dt.timezone.utc) - newest > dt.timedelta(days=2):
        # The ledger is written every hour; rows this old mean the tool reads the wrong lake.
        log("the newest queued row is over two days old: is --curated-url the live ledger?",
            newest=newest.isoformat(), curated=a.curated_url)
    # A queued page whose scan the fetcher already wrote (the quality pass's, say) gets no
    # manifest row, but it's OCR's all the same: the quality feeder must not evict it.
    claimed = [index[(q["batch"], q["doc_id"])] for q in outstanding if (q["batch"], q["doc_id"]) in index]
    have = read_ocr_docs(a.state)
    if not a.what_if:
        with claims_lock(getattr(a, "claims_lock", None)):
            # A new claim needs its scan there now (checked under the lock, which the follower
            # evicts under); one already made stands.
            fresh = still_there(a.scan_server, [r for r in claimed if r["doc_id"] not in have], a.state)
            n = record_ocr_docs(a.state, fresh, have)
            write_ocr_active(a.state, {q["doc_id"] for q in outstanding} & have)
        if n:
            log("queued pages already on the scan server claimed for OCR", pages=n)
    if busy:
        log("the last manifest is still being fetched; nothing new", **busy)
        return
    # Pages already put in MAX_TRIES manifests that still have no scan wait a week, so a
    # page LoC can't serve doesn't hold the front of every manifest.
    tries_path = os.path.join(a.state, "tries.json")
    tries = {}
    if os.path.exists(tries_path):
        with open(tries_path) as f:
            tries = json.load(f)
    now = dt.datetime.now(dt.timezone.utc)
    todo, checked, deferred = [], 0, 0
    workers = max(1, int(getattr(a, "check_workers", CHECK_WORKERS)))

    def eligible():
        nonlocal deferred
        for q in outstanding:
            t = tries.get(q["doc_id"])
            if t and t["n"] >= MAX_TRIES and now - dt.datetime.fromisoformat(t["last"]) < dt.timedelta(days=7):
                deferred += 1
                continue
            yield q

    pages = eligible()
    with ThreadPoolExecutor(max_workers=workers) as pool:
        while len(todo) < a.max_pages:
            chunk = [q for _, q in zip(range(CHECK_CHUNK), pages)]
            if not chunk:
                break
            rows = [index.get((q["batch"], q["doc_id"])) for q in chunk]
            looked = [r for r in rows if r is not None]
            # In order, so the pages taken are the queue's first, as one at a time.
            found = iter(pool.map(lambda r: available(a.scan_server, r), looked))
            for q, row in zip(chunk, rows):
                if row is not None:
                    checked += 1
                    if next(found):
                        continue  # on the scan server now
                if len(todo) < a.max_pages:
                    todo.append(q)
    by_reason = {}
    for q in todo:
        by_reason[q["reason"]] = by_reason.get(q["reason"], 0) + 1
    if not todo:
        log("nothing queued is missing its scan", queued=len(queued), outcomes=len(outcomes))
        return
    rows, by_batch = [], {}
    for q in todo:
        by_batch.setdefault((q["batch"], int(q.get("batch_version") or 1)), []).append(q)
    for (batch, bv), qs in sorted(by_batch.items()):
        dmg = damage_of(a.curated_copy, batch, bv, {q["doc_id"] for q in qs})
        rows += [row_of(q, dmg) for q in qs]
    body = manifest_bytes(rows)
    name = "queue-ocr-" + dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dt%H%M%S")
    if a.what_if:
        log("would queue a manifest", manifest=name, pages=len(rows), by_reason=by_reason, bytes=len(body))
        return
    url = f"{a.scan_server.rstrip('/')}/manifests/{name}/manifest.parquet"
    req = urllib.request.Request(url, data=body, method="PUT",
                                 headers={"User-Agent": USER_AGENT, "Content-Type": "application/octet-stream"})
    with urllib.request.urlopen(req, timeout=120) as r:
        if r.status not in (200, 201):
            sys.exit(f"the scan server answered {r.status} for {url}")
    with open(last_path + ".tmp", "w") as f:
        json.dump({"name": name, "at": dt.datetime.now(dt.timezone.utc).isoformat(),
                   "pairs": [[r["batch"], r["doc_id"]] for r in rows]}, f)
    os.replace(last_path + ".tmp", last_path)
    # Every page OCR asked for: the quality feeder never deletes these scans.
    with claims_lock(getattr(a, "claims_lock", None)):
        record_ocr_docs(a.state, [r["doc_id"] for r in rows], have)
        write_ocr_active(a.state, {q["doc_id"] for q in outstanding} & have)
    stamp = now.isoformat()
    for r in rows:
        t = tries.get(r["doc_id"])
        if t and now - dt.datetime.fromisoformat(t["last"]) >= dt.timedelta(days=7):
            t = None  # its week is up: a fresh count
        tries[r["doc_id"]] = {"n": (t["n"] if t else 0) + 1, "last": stamp}
    with open(tries_path + ".tmp", "w") as f:
        json.dump(tries, f)
    os.replace(tries_path + ".tmp", tries_path)
    log("queued a manifest", manifest=name, pages=len(rows), by_reason=by_reason, rechecked=checked,
        deferred=deferred)


QUALITY_SQL = """
COPY (
  WITH p AS (
    SELECT s.doc_id, s.batch, s.batch_version, s.decision, s.damage_rate, s.lccn, s.decade, s.date,
           s.lang, substring(s.doc_id from '_ed-([0-9]+)_seq-') AS ed,
           (s.damage_rate + coalesce(1 - s.loc_wc_mean, s.damage_rate)) / 2 AS badness
    FROM quality.page_summary s
    WHERE NOT s.has_image_features
      AND NOT EXISTS (SELECT FROM quality.staging g WHERE g.doc_id = s.doc_id){batch_filter}
  ), i AS (
    SELECT lccn, decade, date, ed, max(badness) AS worst,
           row_number() OVER (PARTITION BY lccn, decade
                              ORDER BY max(badness) DESC NULLS LAST, date, ed) AS issue_rank
    FROM p
    GROUP BY lccn, decade, date, ed
  )
  SELECT p.doc_id, p.batch, p.batch_version, coalesce(p.decision, 'detected'),
         coalesce(p.damage_rate, 0), p.lccn, p.decade, i.issue_rank, coalesce(p.lang, '')
  FROM p JOIN i USING (lccn, decade, date, ed)
  WHERE i.issue_rank <= {strata} + {slack}
  ORDER BY i.issue_rank, i.worst DESC NULLS LAST, p.lccn, p.date, p.ed, p.doc_id
) TO STDOUT WITH (FORMAT csv)
"""

# Unlike the image-quality survey, Qwen still needs scans of already-scored pages.
# Exclusions go through COPY, not an unbounded IN list in the command line.
NON_ENGLISH_SQL = """
CREATE TEMP TABLE qwen_excluded (doc_id text PRIMARY KEY);
COPY qwen_excluded FROM STDIN;
{excluded}\\.
COPY (
  SELECT s.doc_id, s.batch, s.batch_version, coalesce(s.decision, 'detected'),
         coalesce(s.damage_rate, 0), s.lccn, s.decade, s.lang
  FROM quality.page_summary s
  WHERE s.lang IS NOT NULL AND s.lang NOT IN ('eng', 'und', '')
    AND NOT EXISTS (SELECT FROM qwen_excluded e WHERE e.doc_id = s.doc_id)
  ORDER BY s.damage_rate DESC NULLS LAST, s.doc_id
  LIMIT {max_pages}
) TO STDOUT WITH (FORMAT csv);
"""

BATCH_RE = re.compile(r"^[a-z]+_[A-Za-z0-9]+_ver[0-9]{2}$")


def read_batches(path):
    """The batches a pass may take pages from, one name a line (`#` starts a comment); a
    tab-separated line counts only when its second field is 200, so the bucket probe's
    `<batch>\t<HTTP status>\t<time>` file can be given as it is."""
    out = set()
    with open(path) as f:
        for line in f:
            line = line.split("#", 1)[0].strip()
            if not line:
                continue
            fields = line.split("\t")
            if len(fields) > 1 and fields[1].strip() != "200":
                continue
            name = fields[0].strip()
            if not BATCH_RE.match(name):
                sys.exit(f"{path}: {name!r} isn't a batch name")
            out.add(name)
    if not out:
        sys.exit(f"{path} names no batch")
    return out


def batch_pair(name):
    """A batch's full name as usnm_quality keeps it: ak_goat_ver01 is ("ak_goat", 1)."""
    base, ver = name.rsplit("_ver", 1)
    return base, int(ver)


def issue_of(doc):
    m = DOC_RE.match(doc)
    return (m["lccn"], m["date"], m["ed"]) if m else None


def pick_issues(rows, queued, index, strata, max_pages):
    """From the ranked rows (doc, batch, bv, decision, rate, lccn, decade, rank: each
    stratum's issues worst first, every page of an issue), the first `strata` issues of each
    (title, decade) stratum that still have a page to fetch, every such page of each, in
    round-robin order, until `max_pages`. An issue is taken whole or not at all (the first
    one always), so its METS and its batch's manifest are asked for once for all its pages;
    a page already queued or in the scan server's index is left out, and an issue with
    nothing left gives way to the stratum's next."""
    issues, order = {}, []
    for r in rows:
        doc, batch = r[0], r[1]
        key = issue_of(doc)
        if key is None:
            continue
        if key not in issues:
            issues[key] = {"stratum": (r[5], r[6]), "pages": []}
            order.append(key)
        if doc in queued or (batch, doc) in index:
            continue
        issues[key]["pages"].append(r)
    out, taken = [], {}
    for key in order:
        it = issues[key]
        if not it["pages"] or taken.get(it["stratum"], 0) >= strata:
            continue
        if out and len(out) + len(it["pages"]) > max_pages:
            continue
        taken[it["stratum"]] = taken.get(it["stratum"], 0) + 1
        out.extend(it["pages"])
        if len(out) >= max_pages:
            break
    return out


def scan_set_of(scan_server, row):
    """`keep` or `buffer`: the set the scan an index line names is in now (its sidecar, as
    [`available`] reads it), or None when neither has it."""
    for s in ("keep", "buffer"):
        if available(scan_server, row, sets=(s,)):
            return s
    return None


def pick_held_issues(rows, queued, index, scan_set, strata, max_pages):
    """The held-only selection (#2139, `held-only-v1`): the same ranked rows, issues and
    (title, decade) round-robin as [`pick_issues`], but only pages whose scans are already on
    the scan server: in its index and still in a set (`scan_set(index line)`, keep or
    buffer). So the fetcher reports every page `already_there` and makes no LoC request. A
    page already queued is left out, and an issue with no such page gives way to its stratum's
    next. Returns (rank row, set) pairs; scans are checked only for issues the walk reaches."""
    issues, order = {}, []
    for r in rows:
        doc, batch = r[0], r[1]
        key = issue_of(doc)
        if key is None:
            continue
        if key not in issues:
            issues[key] = {"stratum": (r[5], r[6]), "pages": []}
            order.append(key)
        if doc in queued or (batch, doc) not in index:
            continue
        issues[key]["pages"].append(r)
    out, taken = [], {}
    for key in order:
        it = issues[key]
        if not it["pages"] or taken.get(it["stratum"], 0) >= strata:
            continue
        held = []
        for r in it["pages"]:
            st = scan_set(index[(r[1], r[0])])
            if st:
                held.append((r, st))
        # The cap counts the pages the issue gives after the checks, not every indexed one.
        if not held or (out and len(out) + len(held) > max_pages):
            continue
        taken[it["stratum"]] = taken.get(it["stratum"], 0) + 1
        out.extend(held)
        if len(out) >= max_pages:
            break
    return out


# quality_feed.py's language normalisation (lang_of, ALL_LANGS, LANG_ALIASES): a page whose
# language the feed doesn't know (`und`, none) reads as English, as `select` gives it, so no
# page can stop a chunk at `quality function-words`. test_ocr_manifest checks they agree.
ALL_LANGS = {
    "ces", "dan", "deu", "eng", "fin", "fra", "haw", "hrv", "hun", "ita",
    "lav", "lit", "nor", "pol", "ron", "rus", "slv", "spa", "srp", "swe", "yid",
}
LANG_ALIASES = {"ger": "deu", "fre": "fra", "cze": "ces", "rum": "ron"}


def lang_of(raw):
    lang = LANG_ALIASES.get(raw or "eng", raw or "eng")
    return lang if lang in ALL_LANGS else "eng"


def held_page(r, st, row, selection):
    """A `quality_feed.py run --pages` line (`select`'s fields) for a held-only page: its scan
    in set `st`, its index line `row`, and the selection tag."""
    doc, batch, bv, _decision, rate, *rest = r
    m = DOC_RE.match(doc)
    raw = rest[3] if len(rest) > 3 else ""
    ext = "jp2" if row.get("format") == "jp2" else "jpg"
    return {
        "batch": batch,
        "batch_version": int(bv),
        "bytes": int(row["bytes"]),
        "damage_rate": float(rate) if rate not in (None, "") else None,
        "date": m["date"],
        "doc_id": doc,
        "edition": int(m["ed"]),
        "fetched_at": row.get("fetched_at", ""),
        "lang": lang_of(raw),
        "lccn": m["lccn"],
        "scan": f"{st}/{batch}/{m['lccn']}/{m['date']}/{int(m['ed'])}/{int(m['seq'])}.{ext}",
        "selection": selection,
        "seq": int(m["seq"]),
        "sha256": row["sha256"],
    }


def staged_share(dsn, docs):
    """How many of `docs` usnm_quality has a staging record for: the held-only pass's pacing,
    since its pages are on disk and the fetch can't pace it."""
    import subprocess

    if not docs:
        return 0
    if any(not DOC_RE.fullmatch(doc) for doc in docs):
        raise ValueError("invalid doc id in the last held-only manifest")
    query = ("CREATE TEMP TABLE held_last(doc_id text PRIMARY KEY);\n"
             "COPY held_last FROM STDIN;\n" + "".join(doc + "\n" for doc in sorted(set(docs)))
             + "\\.\nSELECT count(*) FROM held_last h WHERE EXISTS "
             "(SELECT FROM quality.staging g WHERE g.doc_id = h.doc_id);\n")
    p = subprocess.run(["psql", dsn, "-X", "-q", "-At", "-v", "ON_ERROR_STOP=1"], input=query,
                       capture_output=True, text=True, timeout=600)
    if p.returncode:
        sys.exit(f"psql failed: {p.stderr.strip()[-500:]}")
    return int(p.stdout.strip().splitlines()[-1])


def load_scan_quarantine():
    import importlib.util
    from pathlib import Path

    here = Path(__file__).resolve().parent
    helper = here / "scan_quarantine.py"
    if not helper.is_file():
        helper = here.parent / "quality-feed" / "scan_quarantine.py"
    spec = importlib.util.spec_from_file_location("scan_quarantine", helper)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def cmd_build_quality(a):
    """The full image pass's next pages (usnm_quality's rank.sql query 2, by issue: worst
    first by damage and LoC's own doubt, round-robin over title and decade, the first
    --strata issues of each, every page of an issue), as a queue-quality-<stamp> manifest
    behind OCR's. Taking whole issues lets the fetcher ask for each issue's METS, and each
    batch's manifest, once for all their pages, about one request a page. --batches limits
    the pass to those batches (LoC's bucket's public ones, say). Every row's lang is `eng`,
    so the fetcher files the scan in its buffer set (no scan is deleted since 8 November 2026);
    the page's own language stays in usnm_quality. Pages
    already in the scan server's index are left out even if their scan is gone: the
    fetcher's `.done` markers keep it from fetching a consumed buffer page again, so
    queueing one would only stall the pass."""
    import csv
    import subprocess

    os.makedirs(a.state, exist_ok=True)
    quarantine_root = getattr(a, "quarantine_root", DEFAULT_QUARANTINE_ROOT)
    quarantined_docs = set()
    quarantine = None
    if getattr(a, "non_english", False):
        if not quarantine_root:
            raise ValueError("non-English acquisition requires a scan-quarantine root")
        quarantine = load_scan_quarantine()
        quarantined_docs = quarantine.quarantined_documents(quarantine_root)
    batch_filter = ""
    if a.batches:
        # usnm_quality keeps a batch's name without its version (ak_goat, 1 for ak_goat_ver01).
        pairs = sorted(batch_pair(n) for n in read_batches(a.batches))
        batch_filter = ("\n      AND (s.batch, s.batch_version) IN ("
                        + ", ".join(f"('{b}', {v})" for b, v in pairs) + ")")
    last_path = os.path.join(a.state, "last-quality.json")
    docs_path = os.path.join(a.state, "quality-docs.txt")
    index = staged_pairs(a.scan_server)
    if os.path.exists(last_path):
        with open(last_path) as f:
            last = json.load(f)
        pairs = [tuple(p) for p in last["pairs"]]
        on = sum(1 for p in pairs if p in index and (
            not getattr(a, "non_english", False) or available(a.scan_server, index[p], sets=("keep",))))
        age = dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(last["at"])
        if on < 0.9 * len(pairs) and age < dt.timedelta(days=2):
            log("the last quality manifest is still being fetched; nothing new", manifest=last["name"],
                on_server=on, pages=len(pairs))
            return
    queued = set()
    for path in (docs_path, os.path.join(a.state, "ocr-docs.txt")):
        if os.path.exists(path):
            with open(path) as f:
                queued |= {line.strip() for line in f if line.strip()}
    # Each stratum is read --slack issues deep, so an issue left out below (all its pages
    # already queued, or already in the index) gives way to the stratum's next one.
    if getattr(a, "non_english", False):
        retained_path = os.path.join(a.state, "retained-qwen.json")
        retained = {}
        if os.path.exists(retained_path):
            with open(retained_path) as f:
                retained = json.load(f)
        now = dt.datetime.now(dt.timezone.utc).timestamp()
        excluded = queued | quarantined_docs | {
            doc for (batch, doc), row in index.items()
            if (retained.get(doc, {}).get("batch") == batch
                and retained[doc].get("fetched_at") == row.get("fetched_at")
                and now - retained[doc].get("checked_at", 0) < 86400)}
        if any(not DOC_RE.fullmatch(doc) for doc in excluded):
            raise ValueError("invalid doc id in manifest exclusions")
        query = NON_ENGLISH_SQL.format(excluded="".join(doc + "\n" for doc in sorted(excluded)),
                                       max_pages=int(a.max_pages))
        p = subprocess.run(["psql", a.dsn, "-X", "-q", "-v", "ON_ERROR_STOP=1"],
                           input=query, capture_output=True, text=True, timeout=3600)
    else:
        p = subprocess.run(["psql", a.dsn, "-X", "-q", "-v", "ON_ERROR_STOP=1", "-c",
                            QUALITY_SQL.format(strata=int(a.strata), slack=int(a.slack), batch_filter=batch_filter)],
                           capture_output=True, text=True, timeout=3600)
    if p.returncode:
        sys.exit(f"psql failed: {p.stderr.strip()[-500:]}")
    candidates = list(csv.reader(io.StringIO(p.stdout)))
    if getattr(a, "non_english", False):
        quarantined_docs = quarantine.quarantined_documents(quarantine_root)
        picked = []
        for row in candidates:
            doc, batch = row[:2]
            if doc in quarantined_docs:
                continue
            old = index.get((batch, doc))
            if old and available(a.scan_server, old, sets=("keep",)):
                retained[doc] = {"batch": batch, "fetched_at": old.get("fetched_at"), "checked_at": now}
            else:
                # True-language keep paths do not consult consumed buffer .done markers.
                # Re-fetch through the normal pacer; never remove a consumption marker.
                picked.append(row)
        if not a.what_if:
            with open(retained_path + ".tmp", "w") as f:
                json.dump(retained, f, sort_keys=True)
            os.replace(retained_path + ".tmp", retained_path)
    else:
        picked = pick_issues(candidates, queued, index, a.strata, a.max_pages)
    rows = []
    for doc, batch, bv, decision, rate, *rest in picked:
        lang = rest[-1] if getattr(a, "non_english", False) else "eng"
        rows.append(row_of({"doc_id": doc, "batch": batch, "batch_version": int(bv), "language": lang},
                           {doc: {"lang": lang, "decision": decision, "damage_rate": float(rate)}}))
    lock = quarantine.publication_lock(quarantine_root) if quarantine and not a.what_if else nullcontext()
    with lock:
        if quarantine:
            quarantined_docs = quarantine.quarantined_documents(quarantine_root)
            rows = [row for row in rows if row["doc_id"] not in quarantined_docs]
        if not rows:
            if getattr(a, "non_english", False):
                log("no missing scans in this candidate slice; retained scans checkpointed", checked=len(candidates))
            else:
                log("no quality pages left in these strata", strata=a.strata)
            return
        body = manifest_bytes(rows)
        name = "queue-quality-" + ("qwen-" if getattr(a, "non_english", False) else "")
        name += dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dt%H%M%S")
        issues = len({issue_of(r["doc_id"]) for r in rows})
        batches = len({r["batch"] for r in rows})
        if a.what_if:
            log("would queue a quality manifest", manifest=name, pages=len(rows), issues=issues, batches=batches,
                bytes=len(body))
            return
        url = f"{a.scan_server.rstrip('/')}/manifests/{name}/manifest.parquet"
        req = urllib.request.Request(url, data=body, method="PUT",
                                     headers={"User-Agent": USER_AGENT, "Content-Type": "application/octet-stream"})
        with urllib.request.urlopen(req, timeout=120) as r:
            if r.status not in (200, 201):
                sys.exit(f"the scan server answered {r.status} for {url}")
    with open(docs_path, "a") as f:
        f.write("".join(f"{r['doc_id']}\n" for r in rows))
    with open(last_path + ".tmp", "w") as f:
        json.dump({"name": name, "at": dt.datetime.now(dt.timezone.utc).isoformat(),
                   "pairs": [[r["batch"], r["doc_id"]] for r in rows]}, f)
    os.replace(last_path + ".tmp", last_path)
    log("queued a quality manifest", manifest=name, pages=len(rows), issues=issues, batches=batches)


def cmd_build_held(a):
    """`build-quality --held-only` (#2139): the quality pass's ranking (QUALITY_SQL: worst
    first, whole issues, round-robin over title and decade, pages with no unit or staging
    record yet), taking only pages whose scans are already on the scan server, so it makes no
    LoC request. Each run writes a `queue-quality-held-<stamp>` manifest tagged
    `usnm.selection = held-only-v1` (the fetcher reports its pages `already_there`) and
    appends the pages, tagged too, to <state>/held-only-pages.jsonl, which
    `quality_feed.py run --campaign held-only-v1` stages. Its own pacing: no new manifest
    while fewer than 90% of the last one's pages have a staging record in usnm_quality, for up
    to 2 days, so it never runs ahead of the shipper (which holds at 300 unsent)."""
    import csv
    import subprocess

    os.makedirs(a.state, exist_ok=True)
    selection = HELD_ONLY
    last_path = os.path.join(a.state, "last-held.json")
    docs_path = os.path.join(a.state, "held-only-docs.txt")
    pages_path = os.path.join(a.state, "held-only-pages.jsonl")
    if os.path.exists(last_path):
        with open(last_path) as f:
            last = json.load(f)
        age = dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(last["at"])
        staged = staged_share(a.dsn, last["docs"])
        if staged < 0.9 * len(last["docs"]) and age < dt.timedelta(days=2):
            log("the last held-only manifest is still being staged; nothing new", manifest=last["name"],
                staged=staged, pages=len(last["docs"]))
            return
    batch_filter = ""
    if a.batches:
        pairs = sorted(batch_pair(n) for n in read_batches(a.batches))
        batch_filter = ("\n      AND (s.batch, s.batch_version) IN ("
                        + ", ".join(f"('{b}', {v})" for b, v in pairs) + ")")
    index = staged_pairs(a.scan_server)
    queued = set()
    for path in (docs_path, os.path.join(a.state, "quality-docs.txt"), os.path.join(a.state, "ocr-docs.txt")):
        if os.path.exists(path):
            with open(path) as f:
                queued |= {line.strip() for line in f if line.strip()}
    p = subprocess.run(["psql", a.dsn, "-X", "-q", "-v", "ON_ERROR_STOP=1", "-c",
                        QUALITY_SQL.format(strata=int(a.strata), slack=int(a.slack), batch_filter=batch_filter)],
                       capture_output=True, text=True, timeout=3600)
    if p.returncode:
        sys.exit(f"psql failed: {p.stderr.strip()[-500:]}")
    candidates = list(csv.reader(io.StringIO(p.stdout)))
    picked = pick_held_issues(candidates, queued, index, lambda row: scan_set_of(a.scan_server, row),
                              a.strata, a.max_pages)
    if not picked:
        log("no held quality pages left in these strata", strata=a.strata, selection=selection)
        return
    rows, pages = [], []
    for r, st in picked:
        doc, batch, bv, decision, rate = r[:5]
        rows.append(row_of({"doc_id": doc, "batch": batch, "batch_version": int(bv), "language": "eng"},
                           {doc: {"lang": "eng", "decision": decision, "damage_rate": float(rate)}}))
        pages.append(held_page(r, st, index[(batch, doc)], selection))
    body = manifest_bytes(rows, selection=selection)
    name = HELD_ONLY_PREFIX + dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dt%H%M%S")
    issues = len({issue_of(r["doc_id"]) for r in rows})
    if a.what_if:
        log("would queue a held-only quality manifest", manifest=name, pages=len(rows), issues=issues,
            selection=selection, bytes=len(body))
        return
    url = f"{a.scan_server.rstrip('/')}/manifests/{name}/manifest.parquet"
    req = urllib.request.Request(url, data=body, method="PUT",
                                 headers={"User-Agent": USER_AGENT, "Content-Type": "application/octet-stream"})
    with urllib.request.urlopen(req, timeout=120) as r:
        if r.status not in (200, 201):
            sys.exit(f"the scan server answered {r.status} for {url}")
    with open(pages_path, "a") as f:
        f.write("".join(json.dumps(pg, sort_keys=True) + "\n" for pg in pages))
    with open(docs_path, "a") as f:
        f.write("".join(f"{r['doc_id']}\n" for r in rows))
    with open(last_path + ".tmp", "w") as f:
        json.dump({"name": name, "at": dt.datetime.now(dt.timezone.utc).isoformat(), "selection": selection,
                   "docs": [r["doc_id"] for r in rows]}, f)
    os.replace(last_path + ".tmp", last_path)
    log("queued a held-only quality manifest", manifest=name, pages=len(rows), issues=issues, selection=selection)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build")
    b.add_argument("--state", required=True)
    b.add_argument("--days", type=int, default=14)
    b.add_argument("--max-pages", type=int, default=1000)
    b.add_argument("--reasons", default="user,bulk")
    b.add_argument("--curated-url", default="/srv/usnm-lake/curated")
    b.add_argument("--curated-copy", default="/srv/curated")
    b.add_argument("--scan-server", default=os.environ.get("SCAN_SERVER") or None,
                   help="the scan server's base URL (else SCAN_SERVER)")
    b.add_argument("--what-if", action="store_true")
    b.add_argument("--check-workers", type=int, default=CHECK_WORKERS,
                   help="sidecar checks against the scan server at a time")
    b.add_argument("--claims-lock", help="the quality follower's kept.tsv.lock: OCR's claims are published under it")
    q = sub.add_parser("build-quality")
    q.add_argument("--state", required=True)
    q.add_argument("--dsn", required=True, help="usnm_quality, a role that may read page_summary")
    q.add_argument("--strata", type=int, default=1, help="issues per (title, decade) stratum to take")
    q.add_argument("--batches", help="take pages only from these batches: one a line, or the bucket probe's TSV")
    q.add_argument("--max-pages", type=int, default=2000)
    q.add_argument("--slack", type=int, default=20, help="extra issues read per stratum to refill it")
    q.add_argument("--scan-server", default=os.environ.get("SCAN_SERVER") or None,
                   help="the scan server's base URL (else SCAN_SERVER)")
    q.add_argument("--what-if", action="store_true")
    q.add_argument("--non-english", action="store_true",
                   help="all non-English pages, descending page damage; keep their true language/scan retention")
    q.add_argument("--held-only", action="store_true",
                   help="only pages whose scans are already on the scan server (#2139): no LoC request; "
                        "tagged held-only-v1, appended to <state>/held-only-pages.jsonl for quality_feed.py run")
    q.add_argument("--quarantine-root", default=DEFAULT_QUARANTINE_ROOT,
                   help="campaign root whose quarantined documents are excluded from non-English acquisition")
    a = ap.parse_args(argv)
    if not a.scan_server:
        ap.error("the scan server's URL is not set: pass --scan-server or set SCAN_SERVER")
    if a.cmd == "build-quality":
        if a.non_english and a.batches:
            sys.exit("--non-english covers the corpus; do not combine it with --batches")
        if a.held_only and a.non_english:
            sys.exit("--held-only is the English-ranked quality pass; do not combine it with --non-english")
        if not 1 <= a.max_pages <= 20000 or not 1 <= a.strata <= 1000:
            sys.exit("--max-pages 1 to 20000, --strata 1 to 1000")
        cmd_build_held(a) if a.held_only else cmd_build_quality(a)
        return
    if not 1 <= a.max_pages <= 20000 or not 1 <= a.days <= 60:
        sys.exit("--max-pages 1 to 20000, --days 1 to 60")
    cmd_build(a)


if __name__ == "__main__":
    main()
