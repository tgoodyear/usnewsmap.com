#!/usr/bin/env python3
"""Draws the two figures of report.md. Numbers are typed in from its tables:
FIG1 from "Folded CER" (part 1), FIG2 from "Results" (part 3). Standard library only."""
import math
from pathlib import Path

HERE = Path(__file__).resolve().parent
FONT = 'font-family="Helvetica Neue, Helvetica, Arial, sans-serif"'
INK, MUTED, LINE = "#222", "#666", "#ccc"
TESS, QWEN, HAIKU, OPUS = "#2a78d6", "#4f7a35", "#d9822b", "#6b4c94"

FIG1 = [("French", "fr-new", 13.85, 5.35, 5.29, 5.37), ("Finnish", "fi-new", 10.41, 3.27, 1.35, 0.58),
        ("Swedish", "sv-new", 8.75, 2.08, 0.92, 0.54), ("German", "de-rz81", 4.65, 1.56, 1.19, 0.85),
        ("English", "en-as", 3.40, None, 0.53, 0.42)]
FIG2 = [  # arm, passes the gate, then value, low, high for each panel
    ("Tesseract, column strips", None, (.715, .684, .747), (35.8, 30.4, 42.3), (6.3, 4.1, 9.3), (10.7, 6.5, 15.0)),
    ("Haiku, blocks, low", False, (.892, .871, .910), (16.9, 13.1, 21.2), (4.0, 2.3, 6.3), (16.9, 12.3, 21.2)),
    ("Haiku, blocks, medium", False, (.895, .874, .913), (16.1, 12.3, 20.5), (4.2, 2.3, 6.8), (18.5, 13.5, 23.9)),
    ("Haiku, blocks, agreement", True, (.891, .870, .910), (17.4, 13.5, 21.8), (2.6, 1.2, 4.6), (5.3, 3.2, 7.6)),
    ("Haiku, column strips", False, (.907, .878, .930), (19.6, 15.0, 24.8), (2.7, 1.2, 5.1), (18.5, 13.5, 23.9)),
    ("Haiku, whole page", False, (.621, .555, .687), (27.6, 21.6, 35.4), (9.1, 6.2, 12.7), (18.5, 13.5, 23.9)),
    ("Sonnet, whole page", False, (.944, .924, .961), (13.0, 9.2, 17.2), (2.3, 0.9, 4.3), (47.0, 40.1, 55.1)),
    ("Opus, whole page", False, (.946, .927, .964), (12.1, 8.3, 16.3), (2.2, 0.8, 4.3), (28.5, 23.2, 33.5))]
PANELS = [("Word F1", "higher is better", .5, 1., (.5, .75, 1.), "{:.2f}"), ("Silent errors", "per 1,000 words, lower is better", 0, 45, (0, 20, 40), "{:.0f}"),
          ("Made-up passages", "words per 1,000, lower is better", 0, 14, (0, 5, 10), "{:.1f}"), ("Blurred crops failed", "percent, lower is better", 0, 60, (0, 25, 50), "{:.0f}")]


def text(x, y, s, size=13, fill=INK, anchor="start", weight="normal"):
    return f'<text x="{x:.1f}" y="{y:.1f}" font-size="{size}" fill="{fill}" text-anchor="{anchor}" font-weight="{weight}">{s}</text>'


def line(x0, y0, x1, y1, c=LINE, w=1, more=""):
    return f'<line x1="{x0:.1f}" y1="{y0:.1f}" x2="{x1:.1f}" y2="{y1:.1f}" stroke="{c}" stroke-width="{w}" {more}/>'


def dot(x, y, c, tip, r=6):
    return f'<circle cx="{x:.1f}" cy="{y:.1f}" r="{r}" fill="{c}" stroke="#fff" stroke-width="2"><title>{tip}</title></circle>'


def save(name, w, h, title, desc, o):
    (HERE / name).write_text(f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" width="{w}" height="{h}" role="img" aria-labelledby="t d" {FONT}>\n'
                             f'<title id="t">{title}</title><desc id="d">{desc}</desc>\n<rect width="{w}" height="{h}" fill="#fff"/>\n' + "\n".join(o) + "\n</svg>\n")


def fig1():
    w, h, x0, x1, top, step = 760, 370, 170, 730, 96, 46
    X = lambda v: x0 + (math.log(v) - math.log(.35)) / (math.log(16) - math.log(.35)) * (x1 - x0)
    names = [("Tesseract", TESS), ("Qwen3-VL 8B", QWEN), ("Haiku 5.5", HAIKU), ("Opus 5.6", OPUS)]
    o = [text(20, 28, "Character error rate on human-transcribed crops", 16, weight="bold")]
    for (n, c), x in zip(names, (170, 270, 392, 494)):
        o += [dot(x + 6, 53, c, n), text(x + 18, 57, n, 12)]
    bottom = top + step * len(FIG1) - 10
    for t in (.5, 1, 2, 5, 10):
        o += [line(X(t), top - 18, X(t), bottom), text(X(t), bottom + 18, f"{t:g}%", 12, MUTED, "middle")]
    for k, (lang, s, *v) in enumerate(FIG1):
        y = top + step * k + 8
        got = [a for a in v if a is not None]
        o += [text(20, y + 1, lang), text(20, y + 16, s, 11, MUTED), line(X(min(got)), y, X(max(got)), y, "#bbb", 2)]
        o += [dot(X(a), y, c, f"{lang}, {n}: {a:.2f}%") for a, (n, c) in zip(v, names) if a is not None]
    o.append(text((x0 + x1) / 2, bottom + 38, "Folded CER, log scale. Lower is better. Qwen3-VL 8B hasn’t read the English set.", 12, MUTED, "middle"))
    save("cer-by-reader.svg", w, h, "Character error rate by reader and language", "Dot plot; values are in the folded CER table of report.md.", o)


def fig2():
    left, pw, gap, top, step = 190, 165, 26, 104, 30
    w, bottom = left + 4 * pw + 3 * gap + 20, top + step * len(FIG2) - 8
    o = [text(20, 28, "Whole pages: how well each arm reads, and how much it makes up", 16, weight="bold"), text(20, 48, "Dots with 95% limits. The dashed line is Tesseract. Only the arm in bold passed every made-up-text test.", 12, MUTED)]
    for k, (arm, ok, *_) in enumerate(FIG2):
        o.append(text(20, top + step * k + 4, arm, 12, weight="bold" if ok else "normal"))
    for p, (name, unit, lo, hi, ticks, fmt) in enumerate(PANELS):
        a = left + p * (pw + gap)
        X = lambda v: a + (v - lo) / (hi - lo) * pw
        o += [text(a, 72, name, 13, weight="bold"), text(a, 87, unit, 10, MUTED)]
        for t in ticks:
            o += [line(X(t), top - 12, X(t), bottom), text(X(t), bottom + 16, fmt.format(t) if p != 2 else f"{t}", 11, MUTED, "middle")]
        o.append(line(X(FIG2[0][2 + p][0]), top - 12, X(FIG2[0][2 + p][0]), bottom, TESS, 1.5, 'stroke-dasharray="4 3"'))
        for k, (arm, ok, *v) in enumerate(FIG2):
            y, c, (m, l, u) = top + step * k, TESS if ok is None else HAIKU if "Haiku" in arm else OPUS if "Opus" in arm else MUTED, v[p]
            o += [line(X(l), y, X(u), y, c, 2), dot(X(m), y, c, f"{arm}: {m} ({l} to {u})", 5)]
    save("pages-by-arm.svg", w, bottom + 32, "Whole-page results by arm", "Four dot plots; values are in the part 3 results table of report.md.", o)


fig1()
fig2()
