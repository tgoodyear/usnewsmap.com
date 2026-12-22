"""Cut a word crop that reaches into another printed line to its own line (the Cherokee sets; en-read's rule, #2122).

tess_pick.py --clip-band does this for en-read. The Cherokee sets have one box per word (LoC's), and their LoC TextLine
box is the tall one when a word box in it reaches into the next line, so the printed line is taken from the line's word
boxes instead: the median word height `med`, and the median top and median bottom of the words no taller than
TALL * med. The word's own box is added to that band when it is no taller than TALL * med, so an offset word keeps its
letters. A side of the crop is cut only when it reaches more than half a word height past the band, and then to the
band plus a tenth of a word height; and the cut is kept only when it makes the crop more than `shrink` shorter.

Widen a word crop sideways to the words beside it (build_tasks.py --clip-gap): a set whose word boxes are an OCR
engine's own has a box that ends where the engine's reading ends, so a letter the engine dropped at an edge of the word
is printed in the gap beside the box, outside a crop made from the box and a small pad. `gap_span` runs the crop to the
edge of the nearest word on each side of the same printed line, or to the printed line's own box at a line end, at most
GAP_MAX median word heights from the box.

Give a line picture more of the page around it (`context_window`): an OCR line that holds one or two words makes a line
picture that is the word crop again, which shows the checker nothing new. When the word fills more than CONTEXT_SHARE of
the line picture's width, the picture is cut wider and taller, so the words beside it and the lines above and below show.
Standard library only.
"""

TALL = 1.6  # a word box taller than this many median word heights reaches into another line (as merged_lines.py, tess_pick.py)
REACH = 0.5  # a side is cut only when it reaches more than this many word heights past the line
MARGIN = 0.1  # and is cut to the line plus this many word heights
SHRINK = 0.25  # the cut is kept only when it makes the crop more than this much shorter
GAP_MAX = 2.0  # a crop is widened at most this many median word heights past the word's box on a side
CONTEXT_SHARE = 1 / 3  # a line picture is widened when the word fills more than this share of its width
CONTEXT_WORDS = 3.5  # and is then at least this many times the word's width
CONTEXT_HEIGHTS = 20  # and at least this many word heights wide
CONTEXT_ABOVE = 2  # with this many word heights of page above and below the word
CONTEXT_MAX = 1600  # pixels: word heights alone never widen it past this (the widest line picture that is stored)
CONTEXT_SUFFIX = "_c"  # a widened picture's clip key ends in this: clips are cached for good, so a key is never reused
SAME_LINE = 0.5  # a word is beside another when their boxes share more than this much of the shorter one's height


def _median(v: list) -> float:
    """The median; for an even count, the mean of the middle pair (so two short boxes and two tall ones give a height
    between them, and the tall ones are left out of the band)."""
    s = sorted(v)
    m = len(s) // 2
    return s[m] if len(s) % 2 else (s[m - 1] + s[m]) / 2


def printed_band(boxes: list, own: list = None):
    """(y0, y1, med): the printed line of a TextLine from its words' boxes [x, y, w, h], in the boxes' units, with the
    median word height; `own`, the word's own box, widens the band when it is no taller than TALL * med. None when
    there are no boxes."""
    boxes = [b for b in boxes if b and b[3] > 0]
    if not boxes:
        return None
    med = _median([b[3] for b in boxes])
    normal = [b for b in boxes if b[3] <= TALL * med]
    y0, y1 = _median([b[1] for b in normal]), _median([b[1] + b[3] for b in normal])
    if own and 0 < own[3] <= TALL * med:
        y0, y1 = min(y0, own[1]), max(y1, own[1] + own[3])
    return y0, y1, med


def clip_span(top: float, bottom: float, band, shrink: float = SHRINK):
    """(top, bottom, cut): the crop's vertical span, cut to the line `band` (printed_band's result) on a side that reaches
    more than REACH word heights past it, to the band plus MARGIN word heights. `cut` is False, and the span unchanged,
    when nothing reaches that far or the cut makes the crop no more than `shrink` shorter."""
    if band is None:
        return top, bottom, False
    y0, y1, med = band
    t = max(top, y0 - MARGIN * med) if y0 - top > REACH * med else top
    b = min(bottom, y1 + MARGIN * med) if bottom - y1 > REACH * med else bottom
    if b <= t or (t, b) == (top, bottom) or (b - t) >= (1 - shrink) * (bottom - top):
        return top, bottom, False
    return t, b, True


def gap_span(boxes: list, own: list, pad: float, gap_max: float = GAP_MAX, line: list = None):
    """(left, right, widened): the crop's horizontal span for the word box `own` among its line's word boxes `boxes`
    ([x, y, w, h]). Each side runs to the edge of the nearest word beside it on the same printed line (a box that starts,
    or ends, on that side of `own` and shares more than SAME_LINE of the shorter height). With no word on a side it runs
    to that edge of the printed line's box `line` when one is given, and keeps the plain span when none is. No side runs
    further than `gap_max` median word heights from `own`. A side whose neighbour or line edge is closer than `pad`
    keeps the plain span, the box and `pad`, and so does a box with no height. `widened` is True when either side is
    wider than the plain span. The caller clamps the span to the image."""
    x, y, w, h = own
    left, right = x - pad, x + w + pad
    heights = [b[3] for b in boxes if b and b[3] > 0]
    if h <= 0 or not heights:
        return left, right, False
    reach = gap_max * _median(heights)
    beside = [b for b in boxes if b and b[3] > 0 and min(b[1] + b[3], y + h) - max(b[1], y) > SAME_LINE * min(b[3], h)]
    before = [b[0] + b[2] for b in beside if b[0] < x]
    after = [b[0] for b in beside if b[0] + b[2] > x + w]
    wide_left = max(before) if before else (line[0] if line else left)
    wide_right = min(after) if after else (line[0] + line[2] if line else right)
    new_left, new_right = min(left, max(wide_left, x - reach)), max(right, min(wide_right, x + w + reach))
    return new_left, new_right, (new_left, new_right) != (left, right)


def context_window(crop: tuple, word: list, size: tuple):
    """(x0, y0, x1, y1), whole pixels: the window to cut instead of the line picture `crop` (x0, y0, x1, y1) for the word box
    `word` [x, y, w, h] on a page of `size` (width, height), or None when the word fills no more than CONTEXT_SHARE of the
    crop's width and the crop stays as it is. The window holds the whole crop, is centred on the word, and moves sideways to
    stay on the page."""
    x, y, w, h = word
    x0, y0, x1, y1 = crop
    if w <= 0 or h <= 0 or w <= CONTEXT_SHARE * (x1 - x0):
        return None
    W, H = size
    width = min(W, max(CONTEXT_WORDS * w, min(CONTEXT_HEIGHTS * h, CONTEXT_MAX), x1 - x0))
    left = min(max(0, x + w / 2 - width / 2), W - width)
    window = (max(0, min(x0, int(left))), max(0, min(y0, int(y - CONTEXT_ABOVE * h))),
              min(W, max(x1, int(left + width))), min(H, max(y1, int(y + h + CONTEXT_ABOVE * h))))
    return window if window != (x0, y0, x1, y1) else None


def context_key(key: str) -> str:
    """The clip key of a widened line picture: `key` with CONTEXT_SUFFIX before its extension."""
    stem, dot, ext = key.rpartition(".")
    return f"{stem}{CONTEXT_SUFFIX}{dot}{ext}"


def is_context_key(key: str) -> bool:
    """True for a widened line picture's key: its height is not the line's."""
    return str(key or "").rpartition(".")[0].endswith(CONTEXT_SUFFIX)
