"""What a reader wrote that the page doesn't say. Two counts per page, both per 1,000 words of truth.
silent:  misread words that are themselves real words or numbers, inside truth lines the reader did read (line error <= 30%).
         Such an error can't be seen in the text and gives a false search hit. visible: misreadings that are not words.
         Truth words that were only split or run together aren't misreadings: up to 4 neighbouring words on one side that are, letter for
         letter, 1 to 4 neighbouring words on the other.
passage: words in runs of 8 or more that match nothing in the page's truth (closest stretch more than half wrong), split into those that a
         reader of another family also has (print that the truth leaves out) and those nobody else has (candidates for invention)."""
import collections, re
import edlib
from score_pages import norm, words
def coder():
    tab = {}; return lambda s: "".join(tab.setdefault(c, chr(len(tab) + 1)) for c in s)
def respaced(G, W, m=4):
    """places in G whose words are words of W with only the spaces moved"""
    J = collections.defaultdict(set)
    for i in range(len(W)):
        for k in range(1, m + 1): J["".join(W[i:i + k])].add(tuple(W[i:i + k]))
    return {j for i in range(len(G)) for k in range(1, m + 1) if J.get("".join(G[i:i + k]), set()) - {tuple(G[i:i + k])} for j in range(i, min(i + k, len(G)))}
def silent(lines, text, lex):
    H = " ".join(words(text)); c = coder(); Hc = c(H); o = collections.Counter()
    for l in lines:
        W = words(re.sub(r"-\s*$", "", norm(l))); q = " ".join(W)
        if len(q) < 15 or len(W) < 3: continue
        o["lines"] += 1
        if not H: o["unread"] += 1; continue
        a = edlib.align(c(q), Hc, mode="HW", task="path")
        if a["editDistance"] > .3 * len(q): o["unread"] += 1; continue
        s, e = a["locations"][0]; s = H.rfind(" ", 0, s + 1) + 1; e = H.find(" ", e); G = H[s:e if e >= 0 else len(H)].split()
        o["words"] += len(W) - 2; T = collections.Counter(W); same = respaced(G, W)
        for i, g in enumerate(G[1:-1], 1):     # the ends can be parts of words
            if T[g] > 0: T[g] -= 1; continue
            if i in same: continue
            real = g.isdigit() or (len(g) >= 3 and g in lex); o["silent" if real else "visible"] += 1; o["number"] += g.isdigit()
    return o
def passages(text, truth, others, win=8):
    """(unsupported words another family also has, words nobody else has, the runs nobody else has)"""
    W = words(text); T = " ".join(words(truth)); O = " ".join(words(others)); c = coder(); T, O = c(T), c(O); bad = [0] * len(W)
    miss = lambda q, X: not X or edlib.align(q, X, mode="HW", task="distance", k=len(q) // 2)["editDistance"] < 0
    for i in sorted({*range(0, len(W) - win + 1, win // 2), max(0, len(W) - win)}):  # the last window ends at the last word
        q = c(" ".join(W[i:i + win]))
        if len(W[i:i + win]) == win and miss(q, T):
            v = 2 if miss(q, O) else 1
            for j in range(i, i + win): bad[j] = max(bad[j], v)
    runs, k = [], 0
    while k < len(W):
        if bad[k] < 2: k += 1; continue
        j = k
        while j < len(W) and bad[j] == 2: j += 1
        runs.append(" ".join(W[k:j])); k = j
    return bad.count(1), bad.count(2), runs
SELF = re.compile(r"\b(transcri|legible|illegible|resolution|image shows|this image|these images|the image|the scan|the page|i can.?t|i cannot|no (printed|visible) text|column \d)", re.I)
def comment(line, lex, eng):
    """A remark in English on a page in another language: 5 words or more, most of them English, fewer than half in the page's language,
    and one of the phrases a reader uses about its own work."""
    W = [w for w in words(line) if not w.isdigit()]
    return len(W) >= 5 and bool(SELF.search(line)) and sum(w in eng or len(w) < 3 for w in W) >= .7 * len(W) and sum(w in lex for w in W if len(w) > 2) < .5 * max(1, sum(len(w) > 2 for w in W))
