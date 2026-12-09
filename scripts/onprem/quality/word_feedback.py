#!/usr/bin/env python3
"""Roll readers' word marks up into quality.word_feedback (#2044).

Reads the closed day files the API writes (`days/<day>.jsonl`, one mark a line:
`{"v":1,"doc_id":...,"word_id":...,"verdict":"right"|"wrong"}`, with a `"browser_key"` of 32
hex digits when the browser sent one) from a local copy, counts a day's marks per word, and
names each word's engine from the stored ALTO file its id points at
(`<alto dir>/<doc_id>.<node>.<stamp>.xml`, read to the end of its `Description` only). The
marks that carry a key are also counted per word and key (quality.word_feedback_keyed), so
that the keys on a word can be counted across days. It reads files and writes only the
database; a day it is given replaces that day's rows.

  word_feedback.py --days DIR --alto DIR --dsn DSN [--day YYYY-MM-DD ...]
  word_feedback.py --days DIR --alto DIR --print      # the SQL, without running it

Without --day, every day file in DIR is loaded. Lines that aren't a version 1 mark are counted
and left out, as are the marks in SKIP. A line whose key has another shape is not a mark.
"""
import argparse
import collections
import glob
import html
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import load  # noqa: E402

# Marks that were sent while checking a deploy, not by a reader (#2044). The store is
# create-only, so they stay in their day file; each entry leaves out that many marks of that
# (day, doc_id, word_id, verdict). The verdict is part of the key because a day file's lines
# are in no fixed order: a reader's mark with the other verdict must never be the one left out.
# They were sent without a browser key, so a mark that carries one is never left out.
SKIP = {
    ("2026-11-17", "2017270200_1891-10-08_ed-1_seq-2", "20261012T034307209479Z:0:0:0", "right"): 1,
}

COLS = ["day", "doc_id", "word_id", "stamp", "engine", "marks_right", "marks_wrong"]
KEYED_COLS = ["day", "doc_id", "word_id", "browser_key", "marks_right", "marks_wrong"]
DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
WORD_RE = re.compile(r"^([0-9]{8}T[0-9]{6,12}Z):\d{1,6}:\d{1,6}:\d{1,6}$")
NODE_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
MARK_KEYS = {"v", "doc_id", "word_id", "verdict"}
# The one shape the API stores (#2044): 128 random bits as lowercase hex.
# Matched whole (`fullmatch`): `$` would let a trailing newline through.
BROWSER_KEY_RE = re.compile(r"[0-9a-f]{32}")
# A Description is a few KiB; a file whose head is longer than this names no engine.
HEAD_BYTES = 256 * 1024
SOFTWARE_RE = re.compile(r"<(?:\w+:)?processingSoftware>(.*?)</(?:\w+:)?processingSoftware>", re.S)


def field(xml, tag):
    m = re.search(rf"<(?:\w+:)?{tag}>(.*?)</(?:\w+:)?{tag}>", xml, re.S)
    return html.unescape(m.group(1)).strip() if m else ""


def engine_of(head):
    """`name version` of the OCR step's software in an ALTO Description, or None.

    ALTO 2 and 3 put the OCR step in `ocrProcessingStep`; ALTO 4 in a `Processing` whose
    category is `contentGeneration`. Where neither is there, the first software named is taken.
    """
    head = head.split("<Layout", 1)[0]
    scopes = re.findall(r"<(?:\w+:)?ocrProcessingStep>(.*?)</(?:\w+:)?ocrProcessingStep>", head, re.S)
    scopes += [p for p in re.findall(r"<(?:\w+:)?Processing\b[^>]*>(.*?)</(?:\w+:)?Processing>", head, re.S)
               if field(p, "processingCategory") == "contentGeneration"]
    for scope in scopes + [head]:
        for sw in SOFTWARE_RE.findall(scope):
            name, version = field(sw, "softwareName"), field(sw, "softwareVersion")
            if name:
                return f"{name} {version}".strip()
    return None


def alto_files(alto_dir):
    """{(doc_id, stamp): path} of the stored files in a directory, from one listing of it.

    A doc id, a node and a stamp hold no dot, so `<doc_id>.<node>.<stamp>.xml` splits one way.
    Where two nodes stored a file with one stamp, the greatest node by name is taken,
    the file `layout.rs::newest` serves.
    """
    files, nodes = {}, {}
    with os.scandir(alto_dir) as entries:
        for name in sorted(e.name for e in entries):
            parts = name.split(".")
            if len(parts) != 4 or parts[3] != "xml" or not NODE_RE.match(parts[1]):
                continue
            # Compare the node itself, as `layout.rs::newest` does: whole names can order
            # differently (`node1.` sorts after `node1-a.` by name, but `node1` is the shorter node).
            key = (parts[0], parts[2])
            if key not in nodes or parts[1] > nodes[key]:
                nodes[key] = parts[1]
                files[key] = os.path.join(alto_dir, name)
    return files


def alto_engine(files, doc_id, stamp):
    """The engine of the stored file with this stamp; None when `alto_files` lists no such file."""
    path = files.get((doc_id, stamp))
    if path is None:
        return None
    with open(path, "rb") as f:
        return engine_of(f.read(HEAD_BYTES).decode("utf-8", "replace"))


def parse_mark(line):
    """(doc_id, word_id, stamp, verdict, browser_key) of a version 1 mark, or None.

    The key is None for a mark that carries none, as every mark stored before #2044 does.
    """
    try:
        m = json.loads(line)
    except ValueError:
        return None
    if not isinstance(m, dict) or set(m) - {"browser_key"} != MARK_KEYS or m["v"] != 1 or isinstance(m["v"], bool):
        return None
    key = m.get("browser_key")
    if "browser_key" in m and not (isinstance(key, str) and BROWSER_KEY_RE.fullmatch(key)):
        return None
    doc, word, verdict = m["doc_id"], m["word_id"], m["verdict"]
    if not (isinstance(doc, str) and isinstance(word, str) and load.DOC_RE.match(doc)):
        return None
    w = WORD_RE.match(word)
    if not w or verdict not in ("right", "wrong"):
        return None
    return doc, word, w.group(1), verdict, key


def day_rows(day, lines, engine):
    """A day's rows, its rows per browser key, and how many lines were left out as unreadable
    and as skipped.

    `engine(doc_id, stamp)` names a stored file's engine. Every mark is in the first rows,
    with a key or without; the second rows hold only the marks that carry one.
    """
    skip = {k[1:]: n for k, n in SKIP.items() if k[0] == day}
    counts = collections.defaultdict(lambda: [0, 0])
    keyed = collections.defaultdict(lambda: [0, 0])
    stamps = {}
    bad = skipped = 0
    for line in lines:
        if not line.strip():
            continue
        mark = parse_mark(line)
        if mark is None:
            bad += 1
            continue
        doc, word, stamp, verdict, key = mark
        if key is None and skip.get((doc, word, verdict), 0) > 0:
            skip[(doc, word, verdict)] -= 1
            skipped += 1
            continue
        counts[(doc, word)][verdict == "wrong"] += 1
        stamps[(doc, word)] = stamp
        if key is not None:
            keyed[(doc, word, key)][verdict == "wrong"] += 1
    engines = {}
    rows = []
    for (doc, word), (right, wrong) in sorted(counts.items()):
        stamp = stamps[(doc, word)]
        if (doc, stamp) not in engines:
            engines[(doc, stamp)] = engine(doc, stamp)
        rows.append((day, doc, word, stamp, engines[(doc, stamp)], right, wrong))
    key_rows = [(day, doc, word, key, right, wrong) for (doc, word, key), (right, wrong) in sorted(keyed.items())]
    return rows, key_rows, bad, skipped


def day_sql(day, rows, key_rows):
    """One transaction that replaces a day's rows.

    Deleting the day's rows from quality.word_feedback removes its rows in
    quality.word_feedback_keyed too (ON DELETE CASCADE).
    """
    if not DAY_RE.match(day):
        raise ValueError(f"not a day: {day!r}")
    cols = ", ".join(COLS)
    keyed_cols = ", ".join(KEYED_COLS)
    return (
        "BEGIN;\n"
        f"DELETE FROM quality.word_feedback WHERE day = '{day}';\n"
        f"COPY quality.word_feedback ({cols}) FROM STDIN WITH (FORMAT csv);\n"
        + load.csv_rows(rows)
        + "\\.\n"
        f"COPY quality.word_feedback_keyed ({keyed_cols}) FROM STDIN WITH (FORMAT csv);\n"
        + load.csv_rows(key_rows)
        + "\\.\n"
        "COMMIT;\n"
    )


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--days", required=True, help="a local copy of the feedback store's days/ directory")
    ap.add_argument("--alto", required=True, help="a local copy of the curated store's ocr-local/alto/ directory")
    ap.add_argument("--day", action="append", help="load only this day (repeatable)")
    out = ap.add_mutually_exclusive_group(required=True)
    out.add_argument("--dsn")
    out.add_argument("--print", action="store_true", help="print the SQL instead of running it")
    a = ap.parse_args(argv)
    days = a.day or sorted(os.path.basename(p)[:-6] for p in glob.glob(os.path.join(glob.escape(a.days), "*.jsonl")))
    for day in days:
        if not DAY_RE.match(day):
            sys.exit(f"not a day: {day!r}")
    if not days:
        # A timer runs this from the store's first day on: with no closed day there is
        # nothing to load, and the ALTO directory (large) is not listed.
        note = {"msg": "word feedback: no day files"}
        print(json.dumps(note), file=sys.stderr if a.print else sys.stdout, flush=True)
        return
    # The directory is listed once for the run, and a file's head is read once, however many
    # days name it.
    files = alto_files(a.alto)
    engines = {}

    def engine(doc, stamp):
        if (doc, stamp) not in engines:
            engines[(doc, stamp)] = alto_engine(files, doc, stamp)
        return engines[(doc, stamp)]

    for day in days:
        with open(os.path.join(a.days, f"{day}.jsonl"), encoding="utf-8", errors="replace") as f:
            rows, key_rows, bad, skipped = day_rows(day, f, engine)
        sql = day_sql(day, rows, key_rows)
        if a.print:
            sys.stdout.write(sql)
        else:
            load.psql(a.dsn, sql)
        # `browser_keys` is the day's distinct keys; `keyed_marks` the marks that carried one.
        note = {"msg": "word feedback day", "day": day, "words": len(rows), "marks": sum(r[5] + r[6] for r in rows),
                "keyed_marks": sum(r[4] + r[5] for r in key_rows), "browser_keys": len({r[3] for r in key_rows}),
                "no_engine": sum(r[4] is None for r in rows), "unreadable": bad, "skipped": skipped}
        print(json.dumps(note, sort_keys=True), file=sys.stderr if a.print else sys.stdout, flush=True)


if __name__ == "__main__":
    main()
