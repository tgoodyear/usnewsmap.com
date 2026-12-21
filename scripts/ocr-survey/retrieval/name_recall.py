"""Name search recall (#2586): how often a search finds a printed name, year or full name in each reading of a page.

Truth and readings are JSON lines, one page each: {"page": "<lccn>/<date>/ed-N/seq-N", "text": "..."}. A truth row may
hold the human text of only part of the page (an article); a reading row holds the reading's whole page.

  name_recall.py --truth T.jsonl --reading L=loc.jsonl --reading T=ours.jsonl --out result.json [--seed 2601] [--draws 1000]
  name_recall.py --truth T.jsonl --label-sample 200 --seed 2601 --out sample.tsv

Terms come from the truth only (name_terms, name_pairs, years). A term is found when it occurs anywhere in the reading's
text for that page, after both go through tokens(), which match the search analyzer: line-end hyphens joined between
letters, split on anything not a letter or digit, lower case and ASCII-folded. A full name (two adjacent name terms) is
found only as two adjacent tokens, as a phrase search finds it. Fuzzy: a term is found when a token within one edit occurs.

Recall is pooled over a page set's terms (found / terms). Intervals: pages resampled with replacement, the 26th and 975th
of 1,000 sorted draws (see interval()). Only pages present in both the truth and the reading are scored, and the rest
are counted.
"""
import argparse
import hashlib
import json
import random
import re
import sys
import unicodedata

# Capitalised words that are not names: function words, honorifics, months and days (#2586, frozen with the plan).
STOP = frozenset("""
The And Of In On At To For By With From As But Or Not Nor No Is It Its He She They We You His Her Hers Him Them Their
Our Your This That These Those There Then Than Thus When Where Which Who Whom Whose What Why How All Any Each Every
Some Such Now Yet Also Here Was Were Are Has Had Have Been Being Will Would Shall Should Can Could May Might Must Let
One Two Three Four Five Six Seven Eight Nine Ten Upon Into Over Under After Before Since Until While Among About Last
Mr Mrs Miss Dr Messrs Rev Hon Gen Col Capt Maj Lieut Sergt Judge Sir Madam Mme Prof Gov Sen Esq
January February March April May June July August September October November December
Jan Feb Mar Apr Jun Jul Aug Sep Sept Oct Nov Dec Monday Tuesday Wednesday Thursday Friday Saturday Sunday
""".split())
END = (".", "!", "?", ":")
# A period after a title or an initial ("Mr. Smith", "J. Brown") does not end a sentence.
TITLES = frozenset("Mr Mrs Dr Messrs Rev Hon Gen Col Capt Maj Lieut Sergt Sir Mme Prof Gov Sen Esq St Jr Sr".split())
# A line-end hyphen joins two lines only between letters, as production's rejoin_hyphenation does
# (crates/usnm-core/src/text.rs), so a wrapped "1862-\n1863" stays two years.
HYPHEN = re.compile(r"(?<=[^\W\d_])[-¬‐‑⸗][ \t]*\r?\n\s*(?=[^\W\d_])")
WORD = re.compile(r"[^\W_]+")
CLOSE = "\"')]}\u201d\u2019"
EDGE = re.compile(r"^[^\w]+|[^\w]+$")
# Letters with no decomposition, transliterated as production's fold() does (Lucene's ASCII folding).
FOLD = str.maketrans({"æ": "ae", "œ": "oe", "ø": "o", "ł": "l", "ß": "ss", "đ": "d", "ð": "d", "þ": "th", "ı": "i"})


def joined(text):
    return HYPHEN.sub("", text)


def fold(token):
    """Lower case and ASCII-fold one token, as the search analyzer does: García -> garcia, Æsop -> aesop."""
    d = unicodedata.normalize("NFKD", token.lower().translate(FOLD))
    return "".join(c for c in d if not unicodedata.combining(c))


def tokens(text):
    return [fold(t) for t in WORD.findall(joined(text))]


def _raw(text):
    return joined(text).split()


def _ends(w):
    w = w.rstrip(CLOSE)
    if not w.endswith(END):
        return False
    core = EDGE.sub("", w)
    return not (w.endswith(".") and (core in TITLES or (len(core) == 1 and core.isupper())))


def _is_name(core):
    return len(core) >= 3 and core.isalpha() and core[0].isupper() and core[1:].islower() and core not in STOP


def name_terms(text):
    """Capitalised words that are not the first word, don't follow a sentence end, and aren't in STOP (lower-cased)."""
    raw, out = _raw(text), []
    for i, w in enumerate(raw):
        if i == 0 or _ends(raw[i - 1]):
            continue
        core = EDGE.sub("", w)
        if _is_name(core):
            out.append(fold(core))
    return out


def name_pairs(text):
    """Two adjacent name terms with no punctuation between them, as one full name."""
    raw, out = _raw(text), []
    for i in range(1, len(raw) - 1):
        a, b = raw[i], raw[i + 1]
        # No punctuation between the two: none after the first word, none before the second.
        if _ends(raw[i - 1]) or not a[-1].isalnum() or not b[0].isalnum():
            continue
        ca, cb = EDGE.sub("", a), EDGE.sub("", b)
        if _is_name(ca) and _is_name(cb):
            out.append((fold(ca), fold(cb)))
    return out


def years(text):
    return [t for t in tokens(text) if len(t) == 4 and t.isdigit() and 1700 <= int(t) <= 1929]


def within_one(a, b):
    """Levenshtein distance of at most 1."""
    if a == b:
        return True
    la, lb = len(a), len(b)
    if abs(la - lb) > 1:
        return False
    if la > lb:
        a, b, la, lb = b, a, lb, la
    i = 0
    while i < la and a[i] == b[i]:
        i += 1
    return a[i + 1:] == b[i + 1:] if la == lb else a[i:] == b[i + 1:]


class Reading:
    def __init__(self, text):
        self.toks = tokens(text)
        self.set = set(self.toks)
        self.pairs = set(zip(self.toks, self.toks[1:]))
        self.by_len = {}
        for t in self.set:
            self.by_len.setdefault(len(t), set()).add(t)

    def has(self, term, fuzzy=False):
        if term in self.set:
            return True
        if not fuzzy:
            return False
        return any(within_one(term, t) for n in (len(term) - 1, len(term), len(term) + 1) for t in self.by_len.get(n, ()))


def page_counts(truth_texts, reading):
    """Counts for one page. truth_texts is the page's article texts (or one text): terms are taken per article, so a
    full name never spans two articles and each article's first word is skipped, then pooled for the page."""
    if isinstance(truth_texts, str):
        truth_texts = [truth_texts]
    r = Reading(reading if isinstance(reading, str) else "\n".join(reading))
    names = [t for x in truth_texts for t in name_terms(x)]
    pairs = [t for x in truth_texts for t in name_pairs(x)]
    yrs = [t for x in truth_texts for t in years(x)]
    return {
        "name": [len(names), sum(r.has(t) for t in names)],
        "name_fuzzy": [len(names), sum(r.has(t, fuzzy=True) for t in names)],
        "full_name": [len(pairs), sum(p in r.pairs for p in pairs)],
        "year": [len(yrs), sum(r.has(t) for t in yrs)],
    }


def pooled(rows, key):
    n = sum(r[key][0] for r in rows)
    return (sum(r[key][1] for r in rows) / n) if n else None


def interval(rows, key, seed, draws):
    """Percentile interval over the draws that hold at least one term (a draw with none has no recall, and is left out).

    With n such draws the bounds are the sorted values at ranks floor(0.025 n) + 1 and floor(0.975 n): the 26th and
    975th of 1,000. None when no draw holds a term."""
    rng, vals = random.Random(seed), []
    for _ in range(draws):
        v = pooled([rows[rng.randrange(len(rows))] for _ in rows], key)
        if v is not None:
            vals.append(v)
    if not vals:
        return None
    vals.sort()
    n = len(vals)
    lo = int(n * 0.025)
    return [vals[lo], vals[max(int(n * 0.975) - 1, lo)]]


def load(path):
    """{page: [text, ...]}, one text per row in file order (a truth page's articles stay apart)."""
    out = {}
    for line in open(path, encoding="utf-8"):
        if line.strip():
            r = json.loads(line)
            out.setdefault(r["page"], []).append(r["text"])
    return out


def sha256(path):
    return hashlib.sha256(open(path, "rb").read()).hexdigest()


def score(truth, readings, seed, draws):
    out = {}
    for name, rd in readings.items():
        pages = sorted(set(truth) & set(rd))
        rows = [page_counts(truth[p], rd[p]) for p in pages]
        res = {"pages": len(pages), "truth_pages_missing": len(set(truth) - set(rd)), "per_page": dict(zip(pages, rows))}
        for k in ("name", "name_fuzzy", "full_name", "year"):
            res[k] = {"terms": sum(r[k][0] for r in rows), "found": sum(r[k][1] for r in rows), "recall": pooled(rows, k),
                      "ci95": interval(rows, k, f"{seed}:{name}:{k}", draws) if rows else None}
        out[name] = res
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--truth", required=True)
    ap.add_argument("--reading", action="append", default=[], help="NAME=PATH, repeatable")
    ap.add_argument("--out", required=True)
    ap.add_argument("--seed", default="2601")
    ap.add_argument("--draws", type=int, default=1000)
    ap.add_argument("--label-sample", type=int, help="write N capitalised words, seeded, to hand-label as name or not")
    a = ap.parse_args(argv)
    if a.draws < 1:
        ap.error("--draws must be at least 1")
    truth = load(a.truth)
    if a.label_sample:
        items = [(p, f"{j}.{i}", t) for p in sorted(truth) for j, x in enumerate(truth[p]) for i, t in enumerate(name_terms(x))]
        items.sort(key=lambda x: hashlib.sha256(f"{a.seed}:{x[0]}:{x[1]}".encode()).hexdigest())
        with open(a.out, "w", encoding="utf-8") as f:
            f.write("page\tindex\tterm\tis_name\n")
            for p, i, t in items[: a.label_sample]:
                f.write(f"{p}\t{i}\t{t}\t\n")
        return 0
    readings = {}
    for spec in a.reading:
        name, _, path = spec.partition("=")
        if not name or not path:
            ap.error(f"--reading takes NAME=PATH, got {spec!r}")
        readings[name] = load(path)
    res = {"truth_sha256": sha256(a.truth), "readings_sha256": {s.partition("=")[0]: sha256(s.partition("=")[2]) for s in a.reading},
           "seed": a.seed, "draws": a.draws, "scores": score(truth, readings, a.seed, a.draws)}
    json.dump(res, open(a.out, "w", encoding="utf-8"), indent=1)
    return 0


if __name__ == "__main__":
    sys.exit(main())
