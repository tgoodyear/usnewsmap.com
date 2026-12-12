import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import letter_key as lk  # noqa: E402

EQ = {"ſ": "s", "ꝛ": "r"}
GLYPHS = {"a", "b", "c", "d", "e", "h", "n", "s", "t", "ſ", "T"}


def loc_word(text, x, y, line, w=40, h=20):
    return {"text": text, "box": [x, y, w, h], "line": line, "line_box": [0, y, 400, y + h]}


def tess_word(text, x, y, line, conf=99.0, w=40, h=20):
    step = w / max(1, len(text))
    chars = [{"text": ch, "box": [round(x + k * step), y, round(x + (k + 1) * step), y + h], "conf": conf} for k, ch in enumerate(text)]
    return {"text": text, "box": [x, y, w, h], "line": line, "line_box": [0, y - 2, 400, y + h + 2], "band": [y, y + h], "chars": chars}


class Selection(unittest.TestCase):
    def setUp(self):
        # line 0: the task's line; line 1: agreed words; line 2: a disagreement
        self.loc = [loc_word("the", 0, 0, 0), loc_word("cat", 50, 0, 0),
                    loc_word("Haſe", 0, 40, 1), loc_word("and", 50, 40, 1),
                    loc_word("hen", 0, 80, 2)]
        self.tess = [tess_word("the", 0, 0, 0), tess_word("cat", 50, 0, 0),
                     tess_word("Hase", 0, 40, 1), tess_word("and.", 50, 40, 1),
                     tess_word("ben", 0, 80, 2)]

    def found(self, task_words, min_conf=90):
        return lk.instances("p", self.loc, self.tess, task_words, GLYPHS, EQ, 0.5, min_conf)

    def test_agreement_only(self):
        got = self.found([])
        words = {x["word"] for x in got}
        self.assertIn(2, words)  # Haſe = Hase once ſ is s
        self.assertIn(3, words)  # and = and. once punctuation goes
        self.assertNotIn(4, words)  # hen against ben
        self.assertEqual({x["g"] for x in got if x["word"] == 0}, {"t", "h", "e"})

    def test_case_is_kept(self):
        self.tess[0] = tess_word("The", 0, 0, 0)
        self.assertNotIn(0, {x["word"] for x in self.found([])})

    def test_task_line_is_left_out_whole(self):
        got = self.found([1])  # the task's word is "cat" on line 0
        self.assertFalse([x for x in got if x["word"] in (0, 1)], "nothing from the task's line, not even its neighbours")
        self.assertTrue([x for x in got if x["word"] == 2])

    def test_tesseract_line_over_the_task_line_is_left_out(self):
        # Tesseract put "Hase" on the task's line (its line box overlaps the ALTO line of the task)
        self.tess[2] = dict(self.tess[2], line=0)
        got = self.found([1])
        self.assertFalse([x for x in got if x["word"] == 2])

    def test_low_confidence_letters_are_left_out(self):
        self.tess[3]["chars"][1]["conf"] = 50.0
        got = [x for x in self.found([]) if x["word"] == 3]
        self.assertEqual([x["g"] for x in got], ["a", "d"])

    def test_headline_type_is_left_out(self):
        self.loc.append(loc_word("the", 100, 120, 3, h=60))
        big = tess_word("the", 100, 120, 3, h=60)
        self.tess.append(big)
        got = self.found([])
        self.assertTrue(got)
        self.assertFalse([x for x in got if x["word"] == 5], "a line three times the page's usual height is not body type")

    def test_ligature_letters_are_left_out(self):
        self.loc[3] = loc_word("ach", 50, 40, 1)
        self.tess[3] = tess_word("ach", 50, 40, 1)
        got = lk.instances("p", self.loc, self.tess, [], GLYPHS, EQ, 0.5, 90, ligatures=["ch"])
        self.assertEqual([x["g"] for x in got if x["word"] == 3], ["a"])
        # a reader's "st" for a printed ſt ligature: matched through the equivalents, as agreement is
        self.loc[3] = loc_word("aſt", 50, 40, 1)
        self.tess[3] = tess_word("ast", 50, 40, 1)
        got = lk.instances("p", self.loc, self.tess, [], GLYPHS, EQ, 0.5, 90, ligatures=["ſt"])
        self.assertEqual([x["g"] for x in got if x["word"] == 3], ["a"])

    def test_ligature_is_its_own_glyph(self):
        self.loc[3] = loc_word("act", 50, 40, 1)
        self.tess[3] = tess_word("act", 50, 40, 1)
        got = [x for x in lk.instances("p", self.loc, self.tess, [], GLYPHS | {"ct"}, EQ, 0.5, 90, ligatures=["ct"])
               if x["word"] == 3]
        self.assertEqual([x["g"] for x in got], ["ct", "a"])
        c, t = self.tess[3]["chars"][1], self.tess[3]["chars"][2]
        self.assertEqual(got[0]["box"], [c["box"][0], min(c["box"][1], t["box"][1]), t["box"][2], max(c["box"][3], t["box"][3])])
        # not listed as a glyph: left out whole, as before
        got = lk.instances("p", self.loc, self.tess, [], GLYPHS, EQ, 0.5, 90, ligatures=["ct"])
        self.assertEqual([x["g"] for x in got if x["word"] == 3], ["a"])
        # a letter in it below --min-conf drops the ligature
        self.tess[3]["chars"][2]["conf"] = 50.0
        got = lk.instances("p", self.loc, self.tess, [], GLYPHS | {"ct"}, EQ, 0.5, 90, ligatures=["ct"])
        self.assertEqual([x["g"] for x in got if x["word"] == 3], ["a"])

    def test_longest_ligature_wins(self):
        self.loc[3] = loc_word("affi", 50, 40, 1)
        self.tess[3] = tess_word("affi", 50, 40, 1)
        got = lk.instances("p", self.loc, self.tess, [], GLYPHS | {"ff", "fi", "ffi"}, EQ, 0.5, 90, ligatures=["ff", "ffi", "fi"])
        self.assertEqual([x["g"] for x in got if x["word"] == 3], ["ffi", "a"])

    def test_equivalent_ligature_takes_the_spelling_read(self):
        eq = dict(EQ, **{"ſ": "s"})
        for word, want in (("aſſ", "ſſ"), ("aſs", "ſs")):
            self.loc[3] = loc_word(word, 50, 40, 1)
            self.tess[3] = tess_word(word, 50, 40, 1)
            got = lk.instances("p", self.loc, self.tess, [], GLYPHS | {"ſs", "ſſ"}, eq, 0.5, 90, ligatures=["ſs", "ſſ"])
            self.assertEqual([x["g"] for x in got if x["word"] == 3], [want, "a"], word)

    def test_ligature_glyphs(self):
        self.assertEqual(lk.ligature_glyphs({"glyph_ligatures": ["ß", "ct", "ſt"]}), ["ct", "ſt"])

    def test_only_listed_glyphs(self):
        self.assertFalse([x for x in self.found([]) if x["g"] in (".", "H")])


class Choosing(unittest.TestCase):
    def inst(self, page, g, word):
        return {"g": g, "page": page, "word": word, "char": 0, "box": [0, 0, 5, 5], "band": [0, 5]}

    def test_ligature_without_print_is_left_out(self):
        pages = {"t1/d1/ed-1/seq-1": {}}
        pool = {"t1/d1/ed-1/seq-1": {"a": [self.inst("t1/d1/ed-1/seq-1", "a", 1)]}}
        got = lk.choose("t1/d1/ed-1/seq-1", pool, pages, ["a", "b", "ct"], 3, "s", "Font", no_font=["ct"])
        self.assertEqual([(e["g"], e["level"]) for e in got], [("a", "page"), ("b", "font")])
        # with the quality checks on, a ligature whose only crop failed its ink snap is left out too
        pool["t1/d1/ed-1/seq-1"]["ct"] = [self.inst("t1/d1/ed-1/seq-1", "ct", 2)]
        snaps = {lk.ikey(pool["t1/d1/ed-1/seq-1"]["ct"][0]): {"ok": False}}
        got = lk.choose("t1/d1/ed-1/seq-1", pool, pages, ["b", "ct"], 3, "s", "Font", snaps, no_font=["ct"])
        self.assertEqual([(e["g"], e["level"]) for e in got], [("b", "font")])

    def test_levels_in_order(self):
        pages = {"t1/d1/ed-1/seq-1": {}, "t1/d1/ed-1/seq-2": {}, "t1/d2/ed-1/seq-1": {}, "t2/d1/ed-1/seq-1": {}}
        pool = {"t1/d1/ed-1/seq-1": {"a": [self.inst("t1/d1/ed-1/seq-1", "a", 1)]},
                "t1/d1/ed-1/seq-2": {"a": [self.inst("t1/d1/ed-1/seq-2", "a", 2)], "b": [self.inst("t1/d1/ed-1/seq-2", "b", 3)]},
                "t1/d2/ed-1/seq-1": {"b": [self.inst("t1/d2/ed-1/seq-1", "b", 4)], "c": [self.inst("t1/d2/ed-1/seq-1", "c", 5)]},
                "t2/d1/ed-1/seq-1": {"d": [self.inst("t2/d1/ed-1/seq-1", "d", 6)]}}
        got = {e["g"]: e for e in lk.choose("t1/d1/ed-1/seq-1", pool, pages, ["a", "b", "c", "d"], 3, "s", "Font")}
        self.assertEqual(got["a"]["level"], "page")
        self.assertEqual([x["word"] for x in got["a"]["picks"]], [1], "the page's own letter, not the issue's too")
        self.assertEqual(got["b"]["level"], "issue")
        self.assertEqual(got["c"]["level"], "title")
        self.assertEqual(got["d"]["level"], "font", "another title is never a source")
        got = {e["g"]: e for e in lk.choose("t1/d1/ed-1/seq-1", pool, pages, ["d"], 3, "s", None)}
        self.assertEqual(got["d"]["level"], "none")

    def test_order_is_sha256_and_capped(self):
        page = "t/d/ed-1/seq-1"
        cand = [self.inst(page, "e", k) for k in range(10)]
        pool, pages = {page: {"e": cand}}, {page: {}}
        a = lk.choose(page, pool, pages, ["e"], 3, "seed", None)[0]["picks"]
        b = lk.choose(page, {page: {"e": list(reversed(cand))}}, pages, ["e"], 3, "seed", None)[0]["picks"]
        self.assertEqual(len(a), 3)
        self.assertEqual(a, b, "the input order doesn't matter")
        self.assertEqual(a, sorted(cand, key=lambda x: lk.rank("seed", x))[:3])
        c = lk.choose(page, pool, pages, ["e"], 3, "other", None)[0]["picks"]
        self.assertNotEqual([x["word"] for x in a], [x["word"] for x in c], "the seed decides")


HOCR = """<html><body><div class='ocr_page' title='bbox 0 0 200 100'>
<span class='ocr_line' id='l1' title='bbox 10 10 120 30; baseline 0 0'>
<span class='ocrx_word' id='w1' title='bbox 10 10 40 30; x_wconf 96'><span class='ocrx_cinfo' title='x_bboxes 10 10 20 30; x_conf 99.5'>T</span><span class='ocrx_cinfo' title='x_bboxes 20 12 30 30; x_conf 80.1'>o</span></span>
<span class='ocrx_word' id='w2' title='bbox 50 10 80 30; x_wconf 96'><span class='ocrx_cinfo' title='x_bboxes 50 12 60 30; x_conf 97'>&amp;</span></span>
</span></div></body></html>"""


def word_image(draw):
    from PIL import Image, ImageDraw
    im = Image.new("L", (60, 30), 255)
    draw(ImageDraw.Draw(im))
    return im


class InkSnap(unittest.TestCase):
    BAND = [5, 25]

    def test_a_clean_letter_is_refitted_to_its_ink(self):
        im = word_image(lambda d: (d.rectangle((10, 6, 17, 24), outline=0, width=2), d.rectangle((25, 6, 32, 24), outline=0, width=2)))
        sn = lk.ink_snap(im, (100, 200), [108, 204, 121, 226], self.BAND)  # a loose LSTM box around the first letter
        self.assertTrue(sn["ok"], sn)
        self.assertEqual(sn["fit"], [110, 206, 118, 225])
        self.assertEqual(len(sn["shape"]), lk.SHAPE * lk.SHAPE)
        keep = sn["keep"]  # the letter's own ink, for masking the picture: not the second letter
        self.assertEqual(keep.getpixel((10, 10)), 255)
        self.assertEqual(keep.getpixel((25, 10)), 0)

    def test_a_broken_stroke_joins(self):
        im = word_image(lambda d: (d.rectangle((10, 6, 17, 14), outline=0, width=2), d.rectangle((10, 16, 17, 25), outline=0, width=2)))  # a one-pixel gap
        sn = lk.ink_snap(im, (0, 0), [9, 5, 16, 26], self.BAND)
        self.assertTrue(sn["ok"], sn)
        self.assertEqual(sn["fit"][1], 6)
        self.assertEqual(sn["fit"][3], 26)
        self.assertEqual(sn["fit"][2], 18)

    def test_a_joined_neighbour_fails(self):
        im = word_image(lambda d: d.rectangle((10, 6, 40, 24), outline=0, width=2))  # one piece across three letters' boxes
        self.assertEqual(lk.ink_snap(im, (0, 0), [8, 5, 22, 26], self.BAND)["why"], "joined")

    def test_ink_cut_at_the_edge_fails(self):
        im = word_image(lambda d: d.rectangle((0, 6, 8, 24), outline=0, width=2))
        self.assertEqual(lk.ink_snap(im, (0, 0), [0, 5, 9, 26], self.BAND)["why"], "cut")

    def test_foreign_ink_fails(self):
        # a C-shaped letter, and a rule from outside reaching into its open side without touching it
        def draw(d):
            d.rectangle((10, 6, 11, 24), fill=0)
            d.rectangle((10, 6, 17, 7), fill=0)
            d.rectangle((10, 23, 17, 24), fill=0)
            d.rectangle((15, 14, 50, 15), fill=0)
        im = word_image(draw)
        self.assertTrue(lk.ink_snap(im, (0, 0), [9, 5, 19, 26], self.BAND)["ok"], "a little foreign ink is allowed")
        self.assertEqual(lk.ink_snap(im, (0, 0), [9, 5, 19, 26], self.BAND, foreign=0.05)["why"], "foreign")

    def test_small_and_dark_fail(self):
        self.assertEqual(lk.ink_snap(word_image(lambda d: d.rectangle((10, 12, 13, 15), fill=0)), (0, 0), [9, 10, 15, 17], self.BAND)["why"], "small")
        self.assertEqual(lk.ink_snap(word_image(lambda d: d.rectangle((10, 6, 17, 24), fill=0)), (0, 0), [9, 5, 18, 26], self.BAND)["why"], "dark")

    def test_nothing_inside(self):
        self.assertEqual(lk.ink_snap(word_image(lambda d: None), (0, 0), [9, 5, 18, 26], self.BAND)["why"], "no_ink")


class Consensus(unittest.TestCase):
    def snap(self, shape, rel=(0.4, 0.8)):
        return {"ok": True, "shape": shape, "rel": list(rel)}

    def test_the_odd_shape_out_is_dropped(self):
        base = bytes([1] * 100 + [0] * 300)
        near = [bytes([1] * (100 + k) + [0] * (300 - k)) for k in range(5)]
        odd = bytes([0] * 300 + [1] * 100)
        cands = [{"page": "p", "word": k, "char": 0} for k in range(6)]
        snaps = {lk.ikey(c): self.snap(sh) for c, sh in zip(cands, near + [odd])}
        kept = lk.shape_filter(cands, snaps, 1.5)
        self.assertNotIn(("p", 5, 0), kept)
        self.assertEqual(len(kept), 5)
        self.assertIn(min(kept, key=kept.get), [lk.ikey(c) for c in cands[:5]], "the medoid is one of the alike shapes")
        self.assertTrue(base)

    def test_size_against_the_median(self):
        pooled = [("page", {"page": "p", "word": k, "char": 0}) for k in range(4)]
        snaps = {("p", k, 0): self.snap(b"", (0.4, 0.8)) for k in range(3)}
        snaps[("p", 3, 0)] = self.snap(b"", (0.4, 2.0))
        self.assertEqual([x["word"] for _, x in lk.size_filter(pooled, snaps, (0.6, 1.6))], [0, 1, 2])

    def test_choose_takes_survivors_from_the_best_level_and_falls_back_to_the_font(self):
        pages = {"t/d1/ed-1/seq-1": {}, "t/d2/ed-1/seq-1": {}}
        inst = lambda page, g, w: {"g": g, "page": page, "word": w, "char": 0}
        pool = {"t/d1/ed-1/seq-1": {"a": [inst("t/d1/ed-1/seq-1", "a", 1)], "b": [inst("t/d1/ed-1/seq-1", "b", 2)]},
                "t/d2/ed-1/seq-1": {"a": [inst("t/d2/ed-1/seq-1", "a", 3)], "b": [inst("t/d2/ed-1/seq-1", "b", 4)]}}
        sh = bytes(400)
        snaps = {("t/d1/ed-1/seq-1", 1, 0): {"ok": False, "why": "joined"}, ("t/d2/ed-1/seq-1", 3, 0): self.snap(sh),
                 ("t/d1/ed-1/seq-1", 2, 0): {"ok": False, "why": "dark"}, ("t/d2/ed-1/seq-1", 4, 0): {"ok": False, "why": "cut"}}
        got = {e["g"]: e for e in lk.choose("t/d1/ed-1/seq-1", pool, pages, ["a", "b"], 3, "s", "F", snaps)}
        self.assertEqual((got["a"]["level"], [x["word"] for x in got["a"]["picks"]]), ("title", [3]), "the page's own a failed its ink snap")
        self.assertEqual(got["b"]["level"], "font", "no b passed anywhere")


class Twins(unittest.TestCase):
    def snaps(self, sizes):
        return {("p", i, 0): {"ok": True, "rel": r} for i, r in enumerate(sizes)}

    def test_base_letter(self):
        self.assertEqual([lk.base_letter(g) for g in "ŻìùłЗa"], ["Z", "i", "u", "ł", "З", "a"])

    def test_a_marked_letter_wider_than_its_base_is_dropped(self):
        sn = self.snaps([(0.5, 1.0), (1.2, 1.0), (0.55, 1.0)])
        pooled = [("page", {"page": "p", "word": i, "char": 0, "g": "Ż"}) for i in range(3)]
        kept, drops = lk.twin_filter("Ż", pooled, sn, {"Z": (0.5, 1.0)})
        self.assertEqual([x["word"] for _, x in kept], [0, 2])
        self.assertEqual(drops["wider_than_base"], 1)

    def test_a_crop_nearer_the_other_case_height_is_dropped(self):
        sn = self.snaps([(0.5, 0.95), (0.5, 0.66), (0.5, 0.9)])
        pooled = [("page", {"page": "p", "word": i, "char": 0, "g": "З"}) for i in range(3)]
        kept, drops = lk.twin_filter("З", pooled, sn, {"З": (0.5, 0.92), "з": (0.45, 0.65)})
        self.assertEqual([x["word"] for _, x in kept], [0, 2])
        self.assertEqual(drops["other_case_height"], 1)
        # cases of the same height (o/O in some faces): no case check
        kept, _ = lk.twin_filter("o", pooled, sn, {"o": (0.5, 0.9), "O": (0.5, 0.92)})
        self.assertEqual(len(kept), 3)

    def test_sizes_are_per_title_with_the_build_as_fallback(self):
        sn = {("a/1/ed-1/seq-1", i, 0): {"ok": True, "rel": (0.4, 1.0)} for i in range(5)}
        sn.update({("b/1/ed-1/seq-1", i, 0): {"ok": True, "rel": (0.8, 1.0)} for i in range(5)})
        cands = [{"page": p, "word": i, "char": 0, "g": "Z"} for p in ("a/1/ed-1/seq-1", "b/1/ed-1/seq-1") for i in range(5)]
        cands += [{"page": "a/1/ed-1/seq-1", "word": 9, "char": 0, "g": "z"}]
        sn[("a/1/ed-1/seq-1", 9, 0)] = {"ok": True, "rel": (0.3, 0.6)}
        sizes = lk.title_sizes(cands, sn)
        self.assertEqual(lk.sizes_for("b/2/ed-1/seq-3", sizes)["Z"], (0.8, 1.0), "title b's own Z, not the build's")
        self.assertEqual(lk.sizes_for("a/2/ed-1/seq-3", sizes)["Z"], (0.4, 1.0))
        w, h = lk.sizes_for("c/2/ed-1/seq-3", sizes)["Z"]
        self.assertAlmostEqual(w, 0.6, msg="an unknown title falls back to the build")
        self.assertEqual(h, 1.0)
        # a wide Ż on title b passes against b's Z, though it would fail against the build's or title a's
        pooled = [("page", {"page": "b/1/ed-1/seq-1", "word": 7, "char": 0, "g": "Ż"})]
        sn[("b/1/ed-1/seq-1", 7, 0)] = {"ok": True, "rel": (0.95, 1.1)}
        kept, _ = lk.twin_filter("Ż", pooled, sn, lk.sizes_for("b/1/ed-1/seq-1", sizes))
        self.assertEqual(len(kept), 1)

    def test_glyph_sizes_need_enough_candidates(self):
        sn = self.snaps([(0.5, 1.0)] * 5 + [(0.3, 0.6)] * 2)
        cands = [{"page": "p", "word": i, "char": 0, "g": "Z" if i < 5 else "z"} for i in range(7)]
        self.assertEqual(lk.glyph_sizes(cands, sn), {"Z": (0.5, 1.0)})


class Caps(unittest.TestCase):
    def test_caps_apply_per_source_page_and_issue_and_only_with_checks(self):
        inst = lambda page, w: {"g": "a", "page": page, "word": w, "char": 0}
        pages = ["t/d1/ed-1/seq-1", "t/d1/ed-1/seq-2", "t/d1/ed-1/seq-3", "t/d2/ed-1/seq-1", "t/d2/ed-1/seq-2", "t/d3/ed-1/seq-1"]
        pool = {p: {"a": [inst(p, w) for w in range(5)]} for p in pages}
        lv = dict(lk.levels_for(pages[0], pool, dict.fromkeys(pages), "a", "s", (4, 2, 3)))
        self.assertEqual(len(lv["page"]), 4)
        self.assertEqual(len(lv["issue"]), 4, "2 from each of the issue's two other pages")
        self.assertEqual(len(lv["title"]), 6, "3 from each of the two other issues")
        self.assertEqual(len(dict(lk.levels_for(pages[0], pool, dict.fromkeys(pages), "a", "s", None))["page"]), 5)
        got = lk.choose(pages[0], pool, dict.fromkeys(pages), ["a"], 5, "s", None, caps=(1, 1, 1))
        self.assertEqual(len(got[0]["picks"]), 5, "without checks, the caps don't apply")


class LineFromId(unittest.TestCase):
    def test_line_based_ids_give_the_loc_line_and_reading(self):
        t = {"id": "sr/loc-boinc-tess-v1/sn85055101_1906-01-18_ed-1_seq-1_l42~3", "a": "Срби", "b": "Cрби", "a_is": "loc", "b_is": "tesseract"}
        self.assertEqual(lk.task_line_from_id(t), (t["id"], 42, "Срби"))
        t2 = dict(t, a_is="yidj2", b_is="loc", b="loc-word")
        self.assertEqual(lk.task_line_from_id(t2)[2], "loc-word")

    def test_phoenix_ids_give_the_textline_id(self):
        t = {"id": "chr/phoenix-nt-v1/sn83020866_1828-03-06_ed-1_seq-4_P4_TL00082~0", "a": "ref", "b": "ᎤᏓ", "a_is": "reference", "b_is": "loc"}
        self.assertEqual(lk.task_line_from_id(t), (t["id"], "P4_TL00082", "ᎤᏓ"))
        t2 = {"id": "chr-rare/nah-v1/sn83020866_1828-03-06_ed-1_seq-1_P1_TL00163~1", "a": "x", "b": "y", "a_is": "na", "b_is": "nah"}
        self.assertEqual(lk.task_line_from_id(t2), (t2["id"], "P1_TL00163", None))

    def test_alto_line_ids_in_parse_alto_order(self):
        xml = (b'<alto><Layout><Page WIDTH="10" HEIGHT="10"><TextBlock><TextLine ID="A"><String CONTENT="x" HPOS="0" VPOS="0" WIDTH="1" HEIGHT="1"/>'
               b'</TextLine><TextLine ID="B"/></TextBlock></Page></Layout></alto>')
        self.assertEqual(lk.alto_line_ids(xml), ["A", "B"])

    def test_line_holds_ignores_format_marks_and_needs_the_whole_word_unless_by_id(self):
        self.assertTrue(lk.line_holds("חג", ["מיטווארן", "חג\u200e"], {}))
        self.assertFalse(lk.line_holds("Срби", ["Србија"], {}), "a numbered line needs the whole word")
        self.assertTrue(lk.line_holds("ᏜᎯᏰᏃ", ["-", "1(ᏜᎯᏰᏃ", "ᎾᏍᎩ"], {}, part_of_word=True))
        self.assertFalse(lk.line_holds("ᏜᎯᏰᏃ", ["-", "1(ᏜᎯᏰᏃ"], {}))
        self.assertFalse(lk.line_holds("Срби", ["другo", "нешто"], {}, part_of_word=True))

    def test_no_line_or_no_loc_side_gives_none(self):
        self.assertIsNone(lk.task_line_from_id({"id": "it/tess-loc-v1/x_ed-1_seq-1~12", "a": "x", "a_is": "loc"}))
        self.assertIsNone(lk.task_line_from_id({"id": "sr/s/x_l4~1", "a": "x", "b": "y", "a_is": "tesseract", "b_is": "yidj2"}))


class Reading(unittest.TestCase):
    def test_parse_hocr(self):
        words = lk.parse_hocr(HOCR)
        self.assertEqual([w["text"] for w in words], ["To", "&"])
        self.assertEqual(words[0]["box"], [10, 10, 30, 20])
        self.assertEqual(words[0]["line_box"], [10, 10, 120, 30])
        self.assertEqual(words[0]["band"], [10, 30], "from the letters, not the line box")
        self.assertEqual(words[0]["chars"][1], {"text": "o", "box": [20, 12, 30, 30], "conf": 80.1})

    def test_issue_and_title(self):
        self.assertEqual(lk.issue_of("sn1/1900-01-01/ed-1/seq-3"), "sn1/1900-01-01/ed-1")
        self.assertEqual(lk.title_of("sn1/1900-01-01/ed-1/seq-3"), "sn1")


class Build(unittest.TestCase):
    def fixture(self, d, task, alto_ids=False, words=("To", "Tas"), wordlist=None):
        """A one-page set in d: two printed lines, 'To' (line 0) and 'Tas' (line 1); returns (pages, hocr, build dir, cfg)."""
        from PIL import Image, ImageDraw
        im = Image.new("RGB", (200, 100), "white")
        dr = ImageDraw.Draw(im)
        for box in ((12, 12, 17, 27), (22, 16, 27, 27), (12, 62, 17, 77), (22, 66, 27, 77), (32, 66, 37, 77)):
            dr.rectangle(box, outline="black", width=2)  # a letter's ink inside each char box
        im.save(os.path.join(d, "p.png"))
        line = lambda n: f"<TextLine ID='P1_TL0000{n}'>" if alto_ids else "<TextLine>"
        alto = ("<alto><Layout><Page WIDTH='200' HEIGHT='100'><PrintSpace><TextBlock>"
                + line(1) + f"<String CONTENT='{words[0]}' HPOS='10' VPOS='10' WIDTH='30' HEIGHT='20'/></TextLine>"
                + line(2) + f"<String CONTENT='{words[1]}' HPOS='10' VPOS='60' WIDTH='30' HEIGHT='20'/></TextLine>"
                "</TextBlock></PrintSpace></Page></Layout></alto>")
        open(os.path.join(d, "p.xml"), "w", encoding="utf-8").write(alto)
        hocr = os.path.join(d, "hocr")
        os.makedirs(hocr)
        line2 = ("<span class='ocr_line' title='bbox 10 60 120 80'><span class='ocrx_word' title='bbox 10 60 40 80'>"
                 "<span class='ocrx_cinfo' title='x_bboxes 10 60 20 80; x_conf 99'>T</span>"
                 "<span class='ocrx_cinfo' title='x_bboxes 20 62 30 80; x_conf 99'>a</span>"
                 "<span class='ocrx_cinfo' title='x_bboxes 30 62 40 80; x_conf 99'>s</span></span></span>")
        open(os.path.join(hocr, "t_d_ed-1_seq-1.hocr"), "w").write(HOCR.replace("</div>", line2 + "</div>"))
        pages = os.path.join(d, "pages.jsonl")
        open(pages, "w").write(json.dumps({"page": "t/d/ed-1/seq-1", "page_id": "t_d_ed-1_seq-1", "alto": "p.xml", "image": "p.png"}) + "\n")
        bd = os.path.join(d, "set")
        os.makedirs(bd)
        open(os.path.join(bd, "tasks.jsonl"), "w").write(json.dumps(task) + "\n")
        open(os.path.join(bd, "language.json"), "w").write("{}")
        open(os.path.join(bd, "side-key.private"), "w").write("secret")
        cfg = os.path.join(d, "en.json")
        json.dump({"glyphs": ["T", "o", "a"], "glyph_font": "IM Fell English"}, open(cfg, "w"))
        return pages, hocr, bd, cfg

    def build(self, d, task, *extra, alto_ids=False, words=("To", "Tas")):
        pages, hocr, bd, cfg = self.fixture(d, task, alto_ids, words)
        out = os.path.join(d, "set-key")
        lk.main(["--pages", pages, "--hocr-dir", hocr, "--build-dir", bd, "--out-dir", out, "--language-config", cfg,
                 "--min-conf", "90", "--jobs", "1", *extra])
        return out

    def glyph_levels(self, out):
        body = json.loads(open(os.path.join(out, "tasks.jsonl")).read())
        m = json.load(open(os.path.join(out, "clips", body["key"])))
        return {g["g"]: g["level"] for g in m["glyphs"]}

    def test_line_from_id_leaves_the_numbered_line_out(self):
        task = {"id": "s/x_l1~0", "lang": "sr", "set": "s1", "page": "t/d/ed-1/seq-1", "a": "Tas", "b": "Tes", "a_is": "loc", "b_is": "tesseract"}
        with tempfile.TemporaryDirectory() as d:
            got = self.glyph_levels(self.build(d, task, "--line-from-id"))
            self.assertEqual(got["T"], "page")  # from "To", line 0
            self.assertEqual(got["a"], "font", "a is only on the task's line, which is left out")

    def test_line_from_id_takes_a_textline_id(self):
        task = {"id": "c/x_P1_TL00002~0", "lang": "chr", "set": "s1", "page": "t/d/ed-1/seq-1", "a": "ref", "b": "Tas", "a_is": "reference", "b_is": "loc"}
        with tempfile.TemporaryDirectory() as d:
            got = self.glyph_levels(self.build(d, task, "--line-from-id", alto_ids=True))
            self.assertEqual((got["T"], got["a"]), ("page", "font"))

    def test_a_cherokee_reading_read_with_na_still_holds_its_line(self):
        # the set was built reading LoC's ᏀᏍᎩᎢ as ᎾᏍᎩᎢ (chr_na.py); the ALTO still has ᏀᏍᎩᎢ
        task = {"id": "c/x_P1_TL00002~0", "lang": "chr", "set": "s1", "page": "t/d/ed-1/seq-1", "a": "ref", "b": "ᎾᏍᎩᎢ", "a_is": "reference", "b_is": "loc"}
        with tempfile.TemporaryDirectory() as d:
            words = os.path.join(d, "words.txt")
            open(words, "w", encoding="utf-8").write("ᎾᏍᎩᎢ\n")
            self.build(d, task, "--line-from-id", "--wordlist", words, alto_ids=True, words=("To", "ᏀᏍᎩᎢ"))
        with tempfile.TemporaryDirectory() as d:
            words = os.path.join(d, "words.txt")
            open(words, "w", encoding="utf-8").write("ᎾᏍᎩᎢ\n")
            with self.assertRaises(SystemExit):  # the wrong line still stops
                self.build(d, dict(task, id="c/x_P1_TL00001~0"), "--line-from-id", "--wordlist", words, alto_ids=True, words=("To", "ᏀᏍᎩᎢ"))

    def test_a_line_set_without_the_flag_or_on_the_wrong_line_stops(self):
        task = {"id": "s/x_l1~0", "lang": "sr", "set": "s1", "page": "t/d/ed-1/seq-1", "a": "Tas", "b": "Tes", "a_is": "loc", "b_is": "tesseract"}
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(SystemExit):
                self.build(d, task)  # no loc_word and no --line-from-id
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(SystemExit):
                self.build(d, dict(task, id="s/x_l0~0"), "--line-from-id")  # line 0 holds "To", not "Tas"

    def test_build_patches_bodies_and_writes_keys(self):
        with tempfile.TemporaryDirectory() as d:
            task = {"id": "x~1", "lang": "en-read", "set": "s1", "page": "t/d/ed-1/seq-1", "a": "Tas", "b": "Tes", "private": {"loc_word": 1}}
            pages, hocr, bd, cfg = self.fixture(d, task)
            out = os.path.join(d, "set-key")
            lk.main(["--pages", pages, "--hocr-dir", hocr, "--build-dir", bd, "--out-dir", out, "--language-config", cfg, "--min-conf", "90", "--jobs", "1"])
            body = json.loads(open(os.path.join(out, "tasks.jsonl")).read())
            self.assertEqual(list(body), ["id", "lang", "set", "page", "a", "b", "key", "private"])
            self.assertEqual(body["key"], "en-read/s1/key-v1/t_d_ed-1_seq-1.json")
            m = json.load(open(os.path.join(out, "clips", body["key"])))
            got = {g["g"]: g for g in m["glyphs"]}
            self.assertEqual(got["T"]["level"], "page")  # from "To", line 0; the task's line (1) is left out
            self.assertEqual(len(got["T"]["crops"]), 1)
            self.assertEqual(got["o"]["level"], "font", "o is under --min-conf")
            self.assertEqual(got["a"]["level"], "font", "a is only on the task's line")
            self.assertTrue(os.path.exists(os.path.join(out, "clips", m["sprite"])))
            self.assertFalse(os.path.exists(os.path.join(out, "side-key.private")), "secrets stay behind")
            rep = json.load(open(os.path.join(out, "letter-key-report.json")))
            self.assertEqual(rep["glyph_levels_per_task"], {"page": 1, "issue": 0, "title": 0, "font": 2, "none": 0})
            with self.assertRaises(SystemExit):
                lk.main(["--pages", pages, "--hocr-dir", hocr, "--build-dir", bd, "--out-dir", out, "--language-config", cfg])
            # a rebuild under a new name replaces the key, never keeps the old one
            out2 = os.path.join(d, "set-key2")
            lk.main(["--pages", pages, "--hocr-dir", hocr, "--build-dir", out, "--out-dir", out2, "--language-config", cfg, "--key-name", "key-v2", "--jobs", "1"])
            body2 = json.loads(open(os.path.join(out2, "tasks.jsonl")).read())
            self.assertEqual(body2["key"], "en-read/s1/key-v2/t_d_ed-1_seq-1.json")
            self.assertEqual(list(body2), list(body))
            with self.assertRaises(SystemExit):
                lk.main(["--pages", pages, "--hocr-dir", hocr, "--build-dir", bd, "--out-dir", os.path.join(d, "y"), "--language-config", cfg, "--key-name", "key..v3"])
            # a task without its ALTO word can't have its line left out: the build refuses
            del task["private"]
            open(os.path.join(bd, "tasks.jsonl"), "w").write(json.dumps(task) + "\n")
            with self.assertRaises(SystemExit):
                lk.main(["--pages", pages, "--hocr-dir", hocr, "--build-dir", bd, "--out-dir", os.path.join(d, "x"), "--language-config", cfg])


class WordInitialNa(unittest.TestCase):
    """Cherokee: both readers read a G-shaped Ꮎ as Ꮐ, and the key labels that crop Ꮎ (chr_na.py)."""

    def test_first_letter_of_a_corrected_word_is_labelled_na(self):
        import chr_na
        known = frozenset({"ᎾᏍᎩ"})
        loc = [loc_word("ᏀᏍᎩ", 0, 0, 0), loc_word("ᏀᏍᎨ", 50, 0, 0), loc_word("ᎾᏍᎩ", 100, 0, 0)]
        tess = [tess_word("ᏀᏍᎩ", 0, 0, 0), tess_word("ᏀᏍᎨ", 50, 0, 0), tess_word("ᎾᏍᎩ", 100, 0, 0)]
        glyphs = set("ᎾᏀᏍᎩᎨ")
        got = lambda relabel: sorted((x["word"], x["char"], x["g"]) for x in lk.instances(  # noqa: E731
            "p", loc, tess, [], glyphs, {}, 0.5, 90, relabel=relabel))
        plain = got(None)
        self.assertIn((0, 0, "Ꮐ"), plain)
        fixed = got(lambda w: chr_na.fix_word(w, known))
        self.assertIn((0, 0, "Ꮎ"), fixed)  # ᏀᏍᎩ is ᎾᏍᎩ: its first letter shows under Ꮎ
        self.assertIn((1, 0, "Ꮐ"), fixed)  # ᏀᏍᎨ is no Ꮎ word: left as read
        self.assertEqual([x for x in fixed if x[:2] != (0, 0)], [x for x in plain if x[:2] != (0, 0)])

    def test_the_rule_reads_the_printed_run_not_the_normalised_word(self):
        import chr_na
        known = frozenset({"ᎾᏍᎩ"})
        words = ["Ꮐ-ᏍᎩ", "ᏀᏍᎩ-ᎠᎴ", "ᎠᎴ-ᏀᏍᎩ", "1(ᏀᏍᎩ"]
        loc = [loc_word(w, 60 * i, 0, 0) for i, w in enumerate(words)]
        tess = [tess_word(w, 60 * i, 0, 0) for i, w in enumerate(words)]
        glyphs = set("ᎾᏀᏍᎩᎠᎴ")
        got = sorted((x["word"], x["char"], x["g"]) for x in lk.instances(
            "p", loc, tess, [], glyphs, {}, 0.5, 90, relabel=lambda w: chr_na.fix_word(w, known)))
        self.assertIn((0, 0, "Ꮐ"), got)  # fix_text leaves Ꮐ-ᏍᎩ as it is, and so does the key
        self.assertIn((1, 0, "Ꮎ"), got)  # fix_text reads ᏀᏍᎩ-ᎠᎴ as ᎾᏍᎩ-ᎠᎴ
        self.assertIn((2, 3, "Ꮎ"), got)  # and a later run: ᎠᎴ-ᏀᏍᎩ as ᎠᎴ-ᎾᏍᎩ
        self.assertIn((3, 2, "Ꮎ"), got)  # and after a figure and bracket: 1(ᏀᏍᎩ as 1(ᎾᏍᎩ
        self.assertNotIn((2, 3, "Ꮐ"), got)
        self.assertEqual(chr_na.fix_text("Ꮐ-ᏍᎩ ᏀᏍᎩ-ᎠᎴ", known), "Ꮐ-ᏍᎩ ᎾᏍᎩ-ᎠᎴ")


if __name__ == "__main__":
    unittest.main()
