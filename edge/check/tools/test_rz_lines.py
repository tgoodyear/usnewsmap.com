"""Tests for rz_lines.py: python3 -m unittest discover -s edge/check/tools. The tool run needs Pillow (and skips without it)."""
import json
import os
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import rz_lines as rz  # noqa: E402

try:
    from PIL import Image
except ImportError:  # the tool run below needs it
    Image = None


def line(i, box, text="eins zwei drei"):
    return {"id": f"l{i}", "text": text, "box": box}


def word(text, box):
    return {"text": text, "box": box}


def ids(words):
    return [w["text"] for w in words]


class Assign(unittest.TestCase):
    def test_a_word_goes_to_the_line_that_covers_most_of_it(self):
        """Loose GT boxes that overlap by 20 pixels: v1 gave "unten" (centre at y 142) to both lines."""
        lines = [line(1, [100, 100, 800, 50]), line(2, [100, 130, 800, 50])]
        words = [word("oben", [120, 104, 90, 40]), word("unten", [300, 124, 90, 36]), word("Rand", [500, 112, 90, 40])]
        got = rz.assign_words(lines, words)
        self.assertEqual(ids(got["l1"]), ["oben", "Rand"])  # Rand: l1 covers 38 of its 40 pixels, l2 only 22
        self.assertEqual(ids(got["l2"]), ["unten"])  # l2 covers 30 of its 36 pixels, l1 covers 26

    def test_minimum_overlap(self):
        """A word under half covered by every line goes to none; exactly half is enough."""
        lines = [line(1, [0, 100, 500, 40])]
        self.assertEqual(ids(rz.assign_words(lines, [word("halb", [10, 80, 60, 40])])["l1"]), ["halb"])
        self.assertEqual(ids(rz.assign_words(lines, [word("weniger", [10, 79, 60, 40])])["l1"]), [])
        self.assertEqual(ids(rz.assign_words(lines, [word("flach", [10, 110, 60, 0])])["l1"]), [])

    def test_the_line_must_hold_the_word_centre_sideways(self):
        """Two columns at the same height: a word belongs to the column its centre is in."""
        lines = [line(1, [0, 100, 400, 40]), line(2, [420, 100, 400, 40])]
        got = rz.assign_words(lines, [word("links", [330, 102, 80, 36]), word("rechts", [395, 102, 80, 36]),
                                      word("fern", [900, 102, 80, 36])])
        self.assertEqual((ids(got["l1"]), ids(got["l2"])), (["links"], ["rechts"]))

    def test_equal_cover_goes_to_the_nearer_middle_then_the_earlier_line(self):
        lines = [line(1, [0, 100, 500, 100]), line(2, [0, 100, 500, 44]), line(3, [0, 100, 500, 44])]
        self.assertEqual(ids(rz.assign_words(lines, [word("eins", [10, 102, 60, 40])])["l2"]), ["eins"])

    def test_words_are_left_to_right(self):
        lines = [line(1, [0, 100, 500, 40])]
        got = rz.assign_words(lines, [word("b", [200, 100, 50, 40]), word("a", [10, 100, 50, 40])])
        self.assertEqual(ids(got["l1"]), ["a", "b"])


class Crowded(unittest.TestCase):
    def test_tolerance(self):
        """Two words overlapping sideways by more than a fifth of the narrower one: 20 of 100 pixels is not, 21 is."""
        self.assertFalse(rz.crowded([word("a", [0, 0, 100, 40]), word("b", [80, 0, 150, 40])]))
        self.assertTrue(rz.crowded([word("a", [0, 0, 100, 40]), word("b", [79, 0, 150, 40])]))
        self.assertTrue(rz.crowded([word("a", [0, 0, 400, 40]), word("b", [450, 0, 50, 40]), word("c", [100, 30, 50, 40])]))
        self.assertFalse(rz.crowded([word("a", [0, 0, 100, 40])]))
        self.assertFalse(rz.crowded([]))


class Page(unittest.TestCase):
    def setUp(self):
        heights = [40, 40, 40, 40, 40, 90]
        self.lines = [line(i, [0, 100 * i, 600, h]) for i, h in enumerate(heights)]
        self.lines[1]["text"] = "zu kurz"
        self.lines[2]["text"] = "Ελληνικά δεν είναι"
        self.words = ([word(f"w0{k}", [10 + 100 * k, 2, 80, 36]) for k in range(3)]  # l0: three words side by side
                      + [word("w30", [10, 302, 200, 36]), word("w31", [150, 306, 200, 36])]  # l3: two that overlap sideways
                      + [word("w50", [10, 520, 80, 36])])  # l5: a merged line; l4 has no words

    def test_usable_merged_and_unused(self):
        usable, merged, unused = rz.page_lines(self.lines, self.words, "seed", "1857_114_0453")
        self.assertEqual([(ln["id"], ids(ws)) for ln, ws in usable], [("l0", ["w00", "w01", "w02"])])
        self.assertEqual([(m["line"], m["median"]) for m in merged], [("l5", 40)])
        self.assertEqual(unused, {"l3": "crowded", "l4": "no words"})

    def test_a_line_of_specks_is_unread(self):
        """Words whose median height is under a quarter of the GT line box's height: the engine boxed specks."""
        self.assertFalse(rz.unread(40, [word("a", [0, 0, 50, 10])]))  # exactly a quarter is enough
        self.assertTrue(rz.unread(40, [word("a", [0, 0, 50, 9])]))
        self.assertFalse(rz.unread(87, [word("m", [0, 0, 2, 3]), word("Landes", [9, 0, 90, 60]), word("im", [120, 0, 30, 50])]))
        self.assertTrue(rz.unread(87, [word("m", [0, 0, 2, 3]), word("alei", [9, 0, 7, 8]), word("im", [120, 0, 30, 50])]))
        specks = [word("m", [10, 420, 2, 3]), word("alei", [200, 425, 7, 8])]
        usable, _, unused = rz.page_lines(self.lines, self.words + specks, "seed", "1857_114_0453")
        self.assertEqual(unused, {"l3": "crowded", "l4": "unread"})
        self.assertEqual([ln["id"] for ln, _ in usable], ["l0"])
        # a line that is crowded and unread keeps the reason "crowded"
        specks = [word("m", [10, 420, 7, 8]), word("alei", [12, 425, 7, 8])]
        self.assertEqual(rz.page_lines(self.lines, self.words + specks, "seed", "1857_114_0453")[2], {"l3": "crowded", "l4": "crowded"})

    def test_order_is_by_seed(self):
        lines = [line(i, [0, 100 * i, 600, 40]) for i in range(6)]
        words = [word(f"w{i}", [10, 100 * i + 2, 80, 36]) for i in range(6)]
        got = [ln["id"] for ln, _ in rz.page_lines(lines, words, "seed", "p")[0]]
        self.assertEqual(got, sorted((f"l{i}" for i in range(6)), key=lambda i: rz.md5("seed" + "p" + i)))
        self.assertNotEqual(got, [ln["id"] for ln, _ in rz.page_lines(lines, words, "other", "p")[0]])

    def test_rounds(self):
        usable = {"p1": ["a", "b", "c"], "p2": ["d"], "p3": []}
        self.assertEqual(rz.rounds(["p2", "p3", "p1", "p4"], usable, 3), [("p2", 0), ("p1", 0), ("p1", 1)])
        self.assertEqual(rz.rounds(["p1", "p2"], usable, 9), [("p1", 0), ("p2", 0), ("p1", 1), ("p1", 2)])


class Row(unittest.TestCase):
    def test_row(self):
        ln = {"id": "r1l96", "text": "dieſe Geſchlechte", "box": [1000, 500, 600, 40]}
        row, crop = rz.line_row("1857_114_0453", ln, [word("dieſe", [1059.0, 506.0, 86.0, 38.0]), word("echte", [1208.0, 507.0, 83.0, 36.0])],
                                (3000, 4000))
        self.assertEqual(crop, (994, 494, 1606, 546))  # the line box and 15% of its height on every side
        self.assertEqual(row["line_box"], [6, 6, 600, 40])
        self.assertEqual(row["a_words"], [{"text": "dieſe", "box": [65, 12, 86, 38]}, {"text": "echte", "box": [214, 13, 83, 36]}])
        self.assertEqual((row["id"], row["image"], row["page"]), ("1857_114_0453_r1l96", "lines/1857_114_0453_r1l96.png",
                                                                  "reichsanzeiger/1857_114_0453"))
        self.assertEqual((row["a"], row["b"], row["a_is"], row["b_is"]), ("dieſe echte", "dieſe Geſchlechte", "tesseract", "reference"))
        self.assertEqual(row["label"], "Deutscher Reichsanzeiger, 1857, issue 114, page 453")

    def test_a_word_box_is_cut_to_the_line_image(self):
        """frak2021's box can start above the line image, be taller than it, or run past its end. The line image is the
        GT line's, so the row's box is the part inside it and the mark on the line clip stays on the image."""
        ln = {"id": "l1", "text": "x", "box": [100, 100, 500, 40]}
        row, crop = rz.line_row("1857_114_0453", ln, [word("oben", [120.0, 90.0, 60.0, 40.0]), word("hoch", [200.0, 80.0, 60.0, 90.0]),
                                                      word("ende", [560.0, 104.0, 80.0, 30.0])], (3000, 4000))
        self.assertEqual(crop, (94, 94, 606, 146))
        self.assertEqual([w["box"] for w in row["a_words"]], [[26, 0, 60, 36], [106, 0, 60, 52], [466, 10, 46, 30]])
        self.assertEqual(rz.fit([5, 6, 20, 10], 512, 52), [5, 6, 20, 10])

    def test_row_at_the_page_edge(self):
        ln = {"id": "l1", "text": "x", "box": [2, 3, 600, 40]}
        row, crop = rz.line_row("1857_114_0453", ln, [], (604, 4000))
        self.assertEqual((crop, row["line_box"]), ((0, 0, 604, 49), [2, 3, 600, 40]))


PAGE = """<?xml version="1.0"?>
<PcGts xmlns="http://schema.primaresearch.org/PAGE/gts/pagecontent/2019-07-15"><Page imageWidth="1000" imageHeight="1400">
<TextRegion id="r1"><Coords points="0,0 1000,0 1000,1400 0,1400"/>
{lines}
<TextEquiv><Unicode>region text</Unicode></TextEquiv></TextRegion></Page></PcGts>"""
TEXTLINE = ('<TextLine id="{id}"><Coords points="{x},{y} {x1},{y} {x1},{y1} {x},{y1}"/>'
            "<TextEquiv><Unicode>{text}</Unicode></TextEquiv></TextLine>")
ALTO = """<?xml version="1.0"?>
<alto xmlns="http://www.loc.gov/standards/alto/ns-v3#"><Layout><Page><PrintSpace><TextBlock><TextLine>
{words}
</TextLine></TextBlock></PrintSpace></Page></Layout></alto>"""


def page_xml(lines):
    return PAGE.format(lines="\n".join(TEXTLINE.format(id=i, x=b[0], y=b[1], x1=b[0] + b[2], y1=b[1] + b[3], text=t) for i, b, t in lines))


def alto_xml(words):
    return ALTO.format(words="\n".join(f'<String CONTENT="{t}" HPOS="{b[0]}" VPOS="{b[1]}" WIDTH="{b[2]}" HEIGHT="{b[3]}"/>'
                                       for t, b in words))


class Files(unittest.TestCase):
    def test_gt_lines_and_alto_words(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "p.xml")
            with open(path, "w", encoding="utf-8") as f:
                f.write(page_xml([("l1", [100, 200, 800, 40], "eins  zwei drei"), ("l2", [100, 260, 800, 44], "")]))
            self.assertEqual(rz.gt_lines(path), [{"id": "l1", "text": "eins zwei drei", "box": [100, 200, 800, 40]},
                                                 {"id": "l2", "text": "", "box": [100, 260, 800, 44]}])
        self.assertEqual(rz.alto_words(alto_xml([("eins", [110, 204, 70, 34])]).encode()),
                         [{"text": "eins", "box": [110.0, 204.0, 70.0, 34.0]}])


class Tool(unittest.TestCase):
    """rz_lines.py on two pages whose frak2021 ALTO is already in OUT/alto (so the engine is not run)."""

    def build(self, d, out, extra=(), images=True, check=True):
        return subprocess.run([sys.executable, os.path.join(HERE, "rz_lines.py"), "--gt-dir", os.path.join(d, "gt"),
                               *(["--images", os.path.join(d, "img")] if images else []), "--gpu-study-pages",
                               os.path.join(d, "gpu.txt"), "--out", out, "--engine-cmd", "false", "--lines", "3", *extra],
                              check=check, capture_output=True, text=True)

    @unittest.skipUnless(Image, "Pillow not installed")
    def test_build_and_picks(self):
        with tempfile.TemporaryDirectory() as d:
            for sub in ("gt", "img", "out/alto", "again/alto", "reuse/alto", "short/alto", "gone/alto"):
                os.makedirs(os.path.join(d, sub))
            with open(os.path.join(d, "gpu.txt"), "w", encoding="utf-8") as f:
                f.write("reichsanzeiger/1860_001_0003\nother/1857_114_0453\n")
            texts = {"l0": "eins zwei drei", "l1": "vier fünf sechs", "l2": "sieben acht neun", "l3": "zehn elf zwölf", "l4": "und so weiter",
                     "l5": "noch ein Satz"}
            for stem in ("1857_114_0453", "1859_020_0081", "1860_001_0003", "1930_001_0001"):
                with open(os.path.join(d, "gt", stem + ".xml"), "w", encoding="utf-8") as f:
                    f.write(page_xml([(i, [100, 200 + 60 * k, 800, 40], t) for k, (i, t) in enumerate(texts.items())]))
                Image.new("L", (1000, 1400), 255).save(os.path.join(d, "img", stem + ".jpg"))
            # every line gets three words side by side, but on the first page l2 gets two that overlap sideways, and l5 gets
            # three specks, 8 pixels high on a 40-pixel line
            for stem in ("1857_114_0453", "1859_020_0081"):
                words = []
                for k, t in enumerate(texts.values()):
                    crowd = stem == "1857_114_0453" and k == 2
                    words += [(w, [110 + 250 * j, 520, 7, 8] if k == 5 else [110 + (60 if crowd else 250) * j, 203 + 60 * k, 200, 34])
                              for j, w in enumerate(t.split())]
                for out in ("out", "again", "reuse", "short") + (("gone",) if stem == "1857_114_0453" else ()):
                    with open(os.path.join(d, out, "alto", stem + ".xml"), "w", encoding="utf-8") as f:
                        f.write(alto_xml(words))
            p = self.build(d, os.path.join(d, "out"))
            self.assertIn("2 non-GPU-study pages in 1850-1920", p.stderr)
            self.assertIn("3 lines from 2 pages (2 pages with a usable line); 0 merged GT lines, 1 crowded lines and 2 unread lines left out", p.stderr)
            with open(os.path.join(d, "out", "lines.jsonl"), encoding="utf-8") as f:
                rows = [json.loads(r) for r in f]
            self.assertEqual(len(rows), 3)
            self.assertNotIn("1857_114_0453_l2", [r["id"] for r in rows])
            self.assertEqual({r["page"] for r in rows[:2]}, {"reichsanzeiger/1857_114_0453", "reichsanzeiger/1859_020_0081"})
            for r in rows:
                self.assertEqual(r["line_box"], [6, 6, 800, 40])
                self.assertEqual(r["a"], r["b"])
                self.assertEqual([w["box"][1:] for w in r["a_words"]], [[9, 200, 34]] * 3)
                with Image.open(os.path.join(d, "out", r["image"])) as im:
                    self.assertEqual(im.size, (812, 52))
            with open(os.path.join(d, "out", "picks.tsv"), encoding="utf-8") as f:
                picks = f.read().splitlines()
            self.assertEqual(picks[0], "page\tline\trank\tours_words\tgt_words")
            self.assertEqual([p.split("\t")[0] + "_" + p.split("\t")[1] for p in picks[1:]], [r["id"] for r in rows])
            # a second build from the first one's picks, with the crowded line and a line of specks added as picks the rules
            # no longer allow
            with open(os.path.join(d, "picks.tsv"), "w", encoding="utf-8") as f:
                f.write("\n".join(picks[:2] + ["1857_114_0453\tl2\t9\t3\t3"] + picks[2:] + ["1859_020_0081\tl5\t9\t3\t3"]) + "\n")
            p = self.build(d, os.path.join(d, "again"), ["--picks", os.path.join(d, "picks.tsv"), "--lines", "1"])
            self.assertIn("2 earlier picks no longer usable", p.stderr)
            with open(os.path.join(d, "again", "lines.jsonl"), encoding="utf-8") as f:
                self.assertEqual([json.loads(r) for r in f], rows)
            with open(os.path.join(d, "again", "dropped-picks.tsv"), encoding="utf-8") as f:
                self.assertEqual(f.read().splitlines(), ["page\tline\treason", "1857_114_0453\tl2\tcrowded", "1859_020_0081\tl5\tunread"])
            # a third build with no page images: the first build's line images are taken byte for byte
            picks_arg = ["--picks", os.path.join(d, "picks.tsv"), "--line-images", os.path.join(d, "out")]
            p = self.build(d, os.path.join(d, "reuse"), picks_arg, images=False)
            self.assertIn("2 earlier picks no longer usable; 3 line images taken from the earlier build", p.stderr)
            with open(os.path.join(d, "reuse", "lines.jsonl"), encoding="utf-8") as f:
                self.assertEqual([json.loads(r) for r in f], rows)
            for r in rows:
                with open(os.path.join(d, "out", r["image"]), "rb") as f, open(os.path.join(d, "reuse", r["image"]), "rb") as g:
                    self.assertEqual(f.read(), g.read())
            # an earlier line image of another size stops the build, and so does --line-images without --picks
            Image.new("L", (812, 50), 255).save(os.path.join(d, "out", rows[1]["image"]))
            p = self.build(d, os.path.join(d, "short"), picks_arg, images=False, check=False)
            self.assertNotEqual(p.returncode, 0)
            self.assertIn(f"{rows[1]['id']}: the earlier line image is 812x50, this build crops 812x52", p.stderr)
            self.assertFalse(os.path.exists(os.path.join(d, "short", "lines.jsonl")))
            p = self.build(d, os.path.join(d, "short"), ["--line-images", os.path.join(d, "out")], images=False, check=False)
            self.assertIn("--line-images needs --picks", p.stderr)
            # a picked line on a page this build did not read (no page image, no kept ALTO) stops the build
            p = self.build(d, os.path.join(d, "gone"), picks_arg, images=False, check=False)
            self.assertNotEqual(p.returncode, 0)
            self.assertIn("1859_020_0081: no image", p.stderr)
            self.assertRegex(p.stderr, r"1859_020_0081: line l\d is picked, but this build did not read the page")
            self.assertFalse(os.path.exists(os.path.join(d, "gone", "lines.jsonl")))


if __name__ == "__main__":
    unittest.main()
