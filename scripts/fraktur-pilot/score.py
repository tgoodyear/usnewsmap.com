#!/usr/bin/env python3
"""Applies the frozen decision rule of #325 to what read_pages.py wrote, and nothing else.

    score.py --command rows --work DIR --pilot ocr/fraktur-pilot --out rows.jsonl
    score.py --command look --work DIR --pilot ocr/fraktur-pilot --out look.json
    score.py --command report --work DIR --pilot ocr/fraktur-pilot --qe scored.jsonl \\
        --results results.json --table pages.tsv [--labels labels.tsv --look look.json]

`rows` writes one line per reading for usnm-core's `qe` example, which adds the language-model
score. `look` draws the windows for the machine-assisted look. `report` calls each window, page and
pair, and writes the weighted shares with their intervals. The rule is set out in
docs/notes/2027-01-01-fraktur-share.md and was committed before any page was read.

Standard library, and wordfreq 3.1.1 for the word lists. It makes no network request.
"""
import argparse
import csv
import hashlib
import json
import math
import random
import re
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path

# Each sample's roman model, its Fraktur reader, then any second Fraktur reader.
READERS = {
    "ger": ("deu", "deu_latf"),
    "dan": ("dan", "frak2021", "Fraktur"),
    "fin": ("fin", "frak2021", "Fraktur"),
    "lit": ("lit", "frak2021", "Fraktur"),
}
WORDFREQ = {"ger": "de", "dan": "da", "fin": "fi", "lit": "lt"}
QE_LANG = {"ger": "deu", "dan": "dan", "fin": "fin"}

GRID_X, GRID_Y, WINDOW = 5, 6, 1000
CLASSES = ("antiqua", "bastarda", "fraktur", "gotico_antiqua", "greek", "hebrew", "italic", "rotunda",
           "schwabacher", "textura", "other_font", "not_a_font")
BLACK = [CLASSES.index(c) for c in ("fraktur", "schwabacher", "textura", "bastarda", "rotunda")]
ROMAN = [CLASSES.index(c) for c in ("antiqua", "italic")]
TYPE_MASS = 0.5  # of the network's probability on blackletter and roman together
RATIO, MIN_KNOWN = 1.25, 10  # the readers' signal in a window
MIN_WINDOWS, HIGH, LOW = 6, 0.8, 0.2  # a page's call
GAIN = 1.25
DRAWS, SEED = 2000, 325
LOOK = {"ger": 60, "dan": 20, "fin": 20, "lit": 20}
TYPES = ("fraktur", "latin", "mixed", "undecided")


# ---- text

def fold(word, strip):
    """Lower case, long s as s; with strip, no diacritics, because no Fraktur model writes ø, å or
    most Lithuanian letters."""
    word = word.casefold().replace("ſ", "s")
    if strip:
        word = unicodedata.normalize("NFKD", word.replace("ø", "o").replace("æ", "ae").replace("ł", "l"))
        word = "".join(c for c in word if not unicodedata.combining(c))
    return word


def words_of(text, strip):
    text = unicodedata.normalize("NFC", text)
    return [fold(w, strip) for w in re.findall(r"[^\W\d_]+", text)]


def lexicon(sample):
    from wordfreq import top_n_list
    strip = sample != "ger"
    both = top_n_list(WORDFREQ[sample], 100_000) + top_n_list("en", 30_000)
    return {w for t in both for w in words_of(t, strip) if len(w) >= 4}


def read_tsv(path):
    """[(x centre, y centre, confidence, text)] for the words of a Tesseract TSV file."""
    out = []
    with open(path, encoding="utf-8", newline="") as f:
        for r in csv.DictReader(f, delimiter="\t", quoting=csv.QUOTE_NONE):
            if r["level"] == "5" and r["text"] and r["text"].strip():
                out.append((int(r["left"]) + int(r["width"]) / 2, int(r["top"]) + int(r["height"]) / 2,
                            float(r["conf"]), r["text"]))
    return out


# ---- typeface

def windows(width, height):
    """The centred window of each cell of a 5 x 6 grid, at most 1000 pixels a side."""
    out = []
    for row in range(GRID_Y):
        for col in range(GRID_X):
            box = []
            for size, n, i in ((width, GRID_X, col), (height, GRID_Y, row)):
                side = min(WINDOW, size)
                at = min(max(round((i + 0.5) * size / n - side / 2), 0), size - side)
                box.append((at, at + side))
            (x0, x1), (y0, y1) = box
            out.append((x0, y0, x1, y1))
    return out


def call_osd(script):
    return {"Fraktur": "black", "Latin": "roman"}.get(script)


def call_typegroup(p):
    if not p:
        return None
    b, r = sum(p[i] for i in BLACK), sum(p[i] for i in ROMAN)
    if b + r < TYPE_MASS or b == r:
        return None
    return "black" if b > r else "roman"


def call_readers(fraktur, native):
    """Known words the Fraktur and the roman reader found in the window."""
    if fraktur >= MIN_KNOWN and fraktur >= RATIO * native:
        return "black"
    if native >= MIN_KNOWN and native >= RATIO * fraktur:
        return "roman"
    return None


def call_window(signals):
    """What at least two of the three signals say, or None."""
    for c in ("black", "roman"):
        if sum(s == c for s in signals) >= 2:
            return c
    return None


def call_page(calls):
    """(type, blackletter share of the decided windows or None)."""
    n = sum(c is not None for c in calls)
    if n < MIN_WINDOWS:
        return "undecided", None
    share = sum(c == "black" for c in calls) / n
    return ("fraktur" if share >= HIGH else "latin" if share <= LOW else "mixed"), share


def call_gain(fraktur, native, qe_f=None, qe_n=None):
    """gain, loss or same. fraktur and native are {known, oov}; qe_* hold qe-v1's measures, where the
    rule uses them. The known-word count and the error score must point the same way. qe-v1's own
    pair decision is not used: its omission guard is a known-word count again, and would always agree."""
    def better(a, b, qa, qb):
        if a["known"] < MIN_KNOWN or a["known"] < GAIN * b["known"]:
            return False
        x, y = (qa.get("lm_oov"), qb.get("lm_oov")) if qa and qb else (a["oov"], b["oov"])
        return x is not None and (y is None or x < y)
    if better(fraktur, native, qe_f, qe_n):
        return "gain"
    return "loss" if better(native, fraktur, qe_n, qe_f) else "same"


# ---- estimates

def betainc(a, b, x):
    """Regularised incomplete beta function, by Lentz's continued fraction."""
    if x <= 0 or x >= 1:
        return 0.0 if x <= 0 else 1.0
    if x > (a + 1) / (a + b + 2):
        return 1 - betainc(b, a, 1 - x)
    front = math.exp(a * math.log(x) + b * math.log1p(-x) + math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b))
    c, d = 1.0, 1 - (a + b) * x / (a + 1)
    d = 1 / (d if abs(d) > 1e-30 else 1e-30)
    f = d
    for m in range(1, 500):
        for num in (m * (b - m) * x / ((a + 2 * m - 1) * (a + 2 * m)),
                    -(a + m) * (a + b + m) * x / ((a + 2 * m) * (a + 2 * m + 1))):
            d = 1 + num * d
            d = 1 / (d if abs(d) > 1e-30 else 1e-30)
            c = 1 + num / c
            c = c if abs(c) > 1e-30 else 1e-30
            f *= c * d
        if abs(c * d - 1) < 1e-12:
            break
    return front * f / a


def beta_quantile(q, a, b):
    lo, hi = 0.0, 1.0
    for _ in range(80):
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if betainc(a, b, mid) < q else (lo, mid)
    return (lo + hi) / 2


def share_interval(p, n, level=0.95):
    """Clopper-Pearson with an effective sample size (Korn and Graubard)."""
    if n <= 0:
        return None
    x, t = p * n, (1 - level) / 2
    return (0.0 if x <= 1e-9 else beta_quantile(t, x, n - x + 1),
            1.0 if n - x <= 1e-9 else beta_quantile(1 - t, x + 1, n - x))


def n_eff(ws):
    return sum(ws) ** 2 / sum(w * w for w in ws) if ws else 0.0


def share(rows, test):
    """{n, hits, n_eff, share, low, high} of the weight on rows that pass test."""
    ws = [r["weight"] for r in rows]
    hits = [r for r in rows if test(r)]
    out = {"pages": len(rows), "hits": len(hits), "n_eff": round(n_eff(ws), 1)}
    if rows:
        p = min(1.0, sum(r["weight"] for r in hits) / sum(ws))
        lo, hi = share_interval(p, n_eff(ws))
        out.update(share=round(p, 4), low=round(lo, 4), high=round(hi, 4))
    return out


def replicates(rows, draws=DRAWS, seed=SEED):
    """Rao-Wu bootstrap weights: within each stratum n-1 pages drawn with replacement. A stratum
    taken whole keeps its weights. The finite population is otherwise ignored, which widens the
    interval a little."""
    rng = random.Random(seed)
    strata = defaultdict(list)
    for i, r in enumerate(rows):
        strata[r["stratum"]].append(i)
    for _ in range(draws):
        ws = [r["weight"] for r in rows]
        for idx in strata.values():
            n = len(idx)
            if rows[idx[0]]["whole"] or n < 2:
                continue
            counts = Counter(rng.choices(idx, k=n - 1))
            for i in idx:
                ws[i] *= counts[i] * n / (n - 1)
        yield ws


def bootstrap(rows, stat, keep=None):
    """{value, low, high} of stat(rows, weights) over the kept rows. Drawing happens before the
    subset is taken, so a page type's own sampling counts."""
    def at(ws):
        pairs = [(r, w) for r, w in zip(rows, ws) if w > 0 and (keep is None or keep(r))]
        return stat([r for r, _ in pairs], [w for _, w in pairs]) if pairs else None
    value = at([r["weight"] for r in rows])
    if value is None:
        return None
    vals = sorted(v for v in map(at, replicates(rows)) if v is not None)
    return {"value": round(value, 4), "low": round(vals[int(0.025 * len(vals))], 4),
            "high": round(vals[min(len(vals) - 1, int(0.975 * len(vals)))], 4)}


def total_ratio(top, bottom):
    def stat(rows, ws):
        b = sum(w * r[bottom] for r, w in zip(rows, ws))
        return sum(w * r[top] for r, w in zip(rows, ws)) / b if b else None
    return stat


def mean_of(f):
    return lambda rows, ws: sum(w * f(r) for r, w in zip(rows, ws)) / sum(ws)


def median_of(f):
    def stat(rows, ws):
        half, seen = sum(ws) / 2, 0.0
        for v, w in sorted((f(r), w) for r, w in zip(rows, ws)):
            seen += w
            if seen >= half:
                return v
        return None
    return stat


# ---- inputs

def load_pages(pilot):
    with open(Path(pilot) / "summary.json", encoding="utf-8") as f:
        summary = json.load(f)
    strata = {(s, t["decade"], t["lccn"]): t for s, v in summary["samples"].items() for t in v["strata"]}
    with open(Path(pilot) / "pages.jsonl", encoding="utf-8") as f:
        pages = [json.loads(line) for line in f]
    for p in pages:
        t = strata[p["sample"], p["decade"], p["lccn"]]
        p["stratum"] = (p["sample"], p["decade"], p["lccn"])
        p["weight"] = t["eligible"] / t["selected"]
        p["whole"] = t["eligible"] == t["selected"]
    return pages


def measure(words, lex, strip):
    """Known words, all words of 4 letters or more, and the share out of the lexicon."""
    ws = [w for w in words_of(" ".join(words), strip) if len(w) >= 4]
    known = sum(w in lex for w in ws)
    return {"known": known, "words": len(ws), "oov": 1 - known / len(ws) if ws else None}


def qe_missing(rows, qe):
    """The German readings that succeeded in pairs and have no qe record with an lm_oov field. Without
    this check the gain rule would quietly fall back to the out-of-list share. The field may be empty,
    because a reading without words has no score."""
    models = READERS["ger"]
    return [(r["doc_id"], m) for r in rows if r["sample"] == "ger" and all(r[f"ok_{x}"] for x in models)
            for m in models if "lm_oov" not in (qe.get((r["doc_id"], m)) or {})]


def page_row(page, work, lex, qe):
    """Every call and count for one page, or None while one of its readings is missing."""
    strip = page["sample"] != "ger"
    models = READERS[page["sample"]]
    ocr = Path(work) / "ocr" / page["doc_id"]
    image = Path(work) / "image" / f"{page['doc_id']}.json"
    if not image.exists() or any(not (ocr / f"{m}.json").exists() for m in models):
        return None
    row = {k: page[k] for k in ("doc_id", "sample", "decade", "lccn", "stratum", "weight", "whole")}
    words = {}
    for m in models:
        meta = json.loads((ocr / f"{m}.json").read_text(encoding="utf-8"))
        ok = meta["status"] == 0 and (ocr / f"{m}.tsv").exists()
        words[m] = read_tsv(ocr / f"{m}.tsv") if ok else []
        row[f"ok_{m}"], row[f"seconds_{m}"] = ok, meta["seconds"]
        got = measure([w[3] for w in words[m]], lex, strip)
        row[f"read_{m}"] = got
        row[f"known_{m}"] = got["known"]
        row[f"conf_{m}"] = round(sum(w[2] for w in words[m]) / len(words[m]), 2) if words[m] else None
    native, fraktur = models[0], models[1]
    both = row[f"ok_{native}"] and row[f"ok_{fraktur}"]
    calls = defaultdict(list)
    for w in json.loads(image.read_text(encoding="utf-8"))["windows"]:
        x0, y0, x1, y1 = w["box"]
        n = {m: measure([t for x, y, _, t in words[m] if x0 <= x < x1 and y0 <= y < y1], lex, strip)["known"]
             for m in (native, fraktur)}
        s = (call_osd(w["osd"]), call_typegroup(w["typegroup"]), call_readers(n[fraktur], n[native]) if both else None)
        for name, c in zip(("osd", "typegroup", "readers"), s):
            calls[name].append(c)
        calls["type"].append(call_window(s))
        calls["image"].append(s[0] if s[0] == s[1] else None)
    row["windows"] = {k: v for k, v in calls.items()}
    for k, v in calls.items():
        row[f"{k}_page"], row[f"{k}_share"] = call_page(v)
    row["decided"] = sum(c is not None for c in calls["type"])
    for m in models[1:]:
        q = [qe.get((page["doc_id"], x)) for x in (m, native)]
        ok = row[f"ok_{m}"] and row[f"ok_{native}"]
        row[f"gain_{m}"] = (call_gain(row[f"read_{m}"], row[f"read_{native}"], *(q if page["sample"] == "ger" else ()))
                            if ok else "failed")
        scores = [x.get("lm_oov") if x else None for x in q]
        row[f"lm_lower_{m}"] = scores[0] < scores[1] if ok and None not in scores else None
    return row


# ---- commands

def write_rows(pages, a):
    with open(a.out, "w", encoding="utf-8") as f:
        for p in pages:
            if p["sample"] not in QE_LANG:
                continue
            for m in READERS[p["sample"]]:
                t = Path(a.work) / "ocr" / p["doc_id"] / f"{m}.txt"
                if t.exists():
                    f.write(json.dumps({"doc_id": p["doc_id"], "model": m, "lang": QE_LANG[p["sample"]],
                                        "text": t.read_text(encoding="utf-8", errors="replace")}) + "\n")


def draw_look(rows):
    """One window from each of LOOK's pages, in hash order, among windows at least one signal called.
    The calls are left out, so that whoever labels them cannot see them."""
    def key(*parts):
        return hashlib.sha256(":".join(map(str, ("325", *parts))).encode()).hexdigest()
    out = []
    for sample, n in LOOK.items():
        have = [(r, [i for i in range(len(r["windows"]["type"]))
                     if any(r["windows"][s][i] for s in ("osd", "typegroup", "readers"))])
                for r in rows if r["sample"] == sample]
        have = sorted((x for x in have if x[1]), key=lambda x: key(x[0]["doc_id"]))[:n]
        out += [{"doc_id": r["doc_id"], "window": min(i, key=lambda k: key(r["doc_id"], k))} for r, i in have]
    return sorted(out, key=lambda x: key("sheet", x["doc_id"]))


def read_labels(lines):
    """Window number to label, from two columns (number, label) or from the published look.tsv, which has
    a header and more columns."""
    lines = [line.strip() for line in lines if line.strip()]
    head = lines[0].split("\t")
    if head[0] == "number":
        rows = (dict(zip(head, line.split("\t"), strict=True)) for line in lines[1:])
        return {int(r["number"]): r["label"] for r in rows}
    return {int(n): t for n, t in (line.split(None, 1) for line in lines)}


def compare_look(rows, look, labels):
    """Each signal and the combined call against the labels, as counts."""
    by = {r["doc_id"]: r for r in rows}
    out = {k: Counter() for k in ("osd", "typegroup", "readers", "type", "image")}
    for n, d in enumerate(look, 1):
        for k, c in out.items():
            c[f"{labels[n]}/{by[d['doc_id']]['windows'][k][d['window']] or 'none'}"] += 1
    return {k: dict(sorted(v.items())) for k, v in out.items()}


def type_block(rows, field="type"):
    page, sh = f"{field}_page", f"{field}_share"
    decided = [r for r in rows if r[page] != "undecided"]
    out = {"all": {t: share(rows, lambda r, t=t: r[page] == t) for t in TYPES},
           "decided": {t: share(decided, lambda r, t=t: r[page] == t) for t in TYPES[:3]}}
    out["area"] = bootstrap(rows, mean_of(lambda r: r[sh]), lambda r: r[sh] is not None)
    return out


def gain_block(rows, fraktur, native, keep=lambda r: True):
    """How the two readings of the kept pages compare. Pages where a run failed are counted apart."""
    ok = [r for r in rows if r[f"gain_{fraktur}"] != "failed"]
    kept = [r for r in ok if keep(r)]
    f, n = f"known_{fraktur}", f"known_{native}"
    out = {"failed": sum(keep(r) for r in rows) - len(kept)}
    out.update({g: share(kept, lambda r, g=g: r[f"gain_{fraktur}"] == g) for g in ("gain", "same", "loss")})
    if not kept:
        return out
    out["known_words_ratio"] = bootstrap(ok, total_ratio(f, n), keep)
    out["median_page_ratio"] = bootstrap(ok, median_of(lambda r: (r[f] + 1) / (r[n] + 1)), keep)
    out["known_words_per_page"] = {m: round(mean_of(lambda r, k=k: r[k])(kept, [r["weight"] for r in kept]), 1)
                                   for m, k in ((fraktur, f), (native, n))}
    for name, get in (("out_of_lexicon", lambda r, m: r[f"read_{m}"]["oov"]), ("confidence", lambda r, m: r[f"conf_{m}"])):
        both = [r for r in kept if get(r, fraktur) is not None and get(r, native) is not None]
        if both:
            out[name] = {m: round(mean_of(lambda r, m=m: get(r, m))(both, [r["weight"] for r in both]), 4)
                         for m in (fraktur, native)}
    scored = [r for r in kept if r[f"lm_lower_{fraktur}"] is not None]
    if scored:
        out["language_model_score_lower"] = share(scored, lambda r: r[f"lm_lower_{fraktur}"])
    return out


def agreement(rows):
    pairs = (("osd", "typegroup"), ("osd", "readers"), ("typegroup", "readers"))
    out = {}
    for a, b in pairs:
        pages = Counter((r[f"{a}_page"], r[f"{b}_page"]) for r in rows)
        win = Counter((x, y) for r in rows for x, y in zip(r["windows"][a], r["windows"][b]) if x and y)
        out[f"{a}/{b}"] = {"pages": {f"{x}/{y}": n for (x, y), n in sorted(pages.items())},
                           "windows_both_called": sum(win.values()),
                           "windows_agree": sum(n for (x, y), n in win.items() if x == y)}
    return out


def report(rows):
    out = {}
    for sample, models in READERS.items():
        mine = [r for r in rows if r["sample"] == sample]
        if not mine:
            continue
        native = models[0]
        s = out[sample] = {"pages": len(mine), "types": type_block(mine), "image_signals_only": type_block(mine, "image"),
                           "agreement": agreement(mine),
                           "seconds": {m: {"mean": round(sum(r[f"seconds_{m}"] for r in mine) / len(mine), 1),
                                           "over_600": sum(r[f"seconds_{m}"] > 600 for r in mine),
                                           "failed": sum(not r[f"ok_{m}"] for r in mine)} for m in models}}
        s["readers"] = {}
        for m in models[1:]:
            g = s["readers"][m] = {"all": gain_block(mine, m, native)}
            for t in TYPES:
                g[t] = gain_block(mine, m, native, lambda r, t=t: r["type_page"] == t)
            g["fraktur_by_image_signals"] = gain_block(mine, m, native, lambda r: r["image_page"] == "fraktur")
        s["decades"] = {}
        for d in sorted({r["decade"] for r in mine}):
            part = [r for r in mine if r["decade"] == d]
            s["decades"][d] = {"types": type_block(part), "readers": {m: gain_block(part, m, native) for m in models[1:]}}
    return out


TABLE = ("doc_id", "sample", "decade", "weight", "decided", "type_page", "type_share", "osd_page", "typegroup_page",
         "readers_page")


def write_table(rows, path):
    with open(path, "w", encoding="utf-8") as f:
        f.write("\t".join(TABLE + ("roman_model", "known_roman", "fraktur_model", "known_fraktur", "gain")) + "\n")
        for r in sorted(rows, key=lambda r: (r["sample"], r["doc_id"])):
            native, fraktur = READERS[r["sample"]][:2]
            vals = [r[k] for k in TABLE] + [native, r[f"known_{native}"], fraktur, r[f"known_{fraktur}"],
                                            r[f"gain_{fraktur}"]]
            f.write("\t".join("" if v is None else f"{v:.3f}" if isinstance(v, float) else str(v) for v in vals) + "\n")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--command", required=True, choices=["rows", "look", "report"])
    ap.add_argument("--work", required=True)
    ap.add_argument("--pilot", required=True)
    ap.add_argument("--out")
    ap.add_argument("--qe")
    ap.add_argument("--results")
    ap.add_argument("--table")
    ap.add_argument("--look")
    ap.add_argument("--labels")
    a = ap.parse_args()
    pages = load_pages(a.pilot)
    if a.command == "rows":
        return write_rows(pages, a)
    qe = {}
    if a.qe:
        with open(a.qe, encoding="utf-8") as f:
            for r in map(json.loads, f):
                # The qe example leaves the field out when it has no table for the language.
                qe[r["doc_id"], r["model"]] = r.get("qe")
    lex = {s: lexicon(s) for s in READERS}
    rows = [page_row(p, a.work, lex[p["sample"]], qe) for p in pages]
    missing = sum(r is None for r in rows)
    if missing:
        raise SystemExit(f"{missing} pages are not read yet")
    if a.command == "look":
        Path(a.out).write_text(json.dumps(draw_look(rows), indent=1) + "\n", encoding="utf-8")
        return
    lacking = qe_missing(rows, qe)
    if lacking:
        raise SystemExit(f"{len(lacking)} German readings have no qe record (--qe), the first is {lacking[0]}")
    out = report(rows)
    if a.labels:
        with open(a.labels, encoding="utf-8") as f:
            labels = read_labels(f)
        out["look"] = compare_look(rows, json.loads(Path(a.look).read_text(encoding="utf-8")), labels)
    Path(a.results).write_text(json.dumps(out, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    write_table(rows, a.table)


if __name__ == "__main__":
    main()
