import io
import json
import os
import sys
import tarfile
import tempfile
import unittest
from collections import Counter

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import tess_pick as tp  # noqa: E402
import english_pages as ep  # noqa: E402

try:
    import PIL  # noqa: F401
    HAVE_PIL = True
except ImportError:
    HAVE_PIL = False


def w(text, x, y, line, ww=50, h=20):
    return {"text": text, "box": [x, y, ww, h], "line": line, "line_box": [0, y, 1000, y + h], "conf": 90.0}


class Args:
    lang, set, min_iou, max_other, min_page_aligned = "en-read", "t", 0.5, 0.2, 0.5


def page(**kw):
    return dict({"page": "sn1/1900-01-01/ed-1/seq-1", "page_id": "sn1_1900-01-01_ed-1_seq-1", "date": "1900-01-01"}, **kw)


class TessAlto(unittest.TestCase):
    def test_held_alto_words_scale_to_the_scan_and_keep_confidence(self):
        xml = (b'<alto xmlns="http://www.loc.gov/standards/alto/ns-v3#"><Layout><Page WIDTH="1000" HEIGHT="2000">'
               b'<PrintSpace><TextBlock><TextLine><String HPOS="100" VPOS="200" WIDTH="50" HEIGHT="20" WC="0.93" CONTENT="Wiarus"/>'
               b'<SP/><String HPOS="160" VPOS="200" WIDTH="40" HEIGHT="20" CONTENT="dnia"/><HYP CONTENT="-"/></TextLine>'
               b'<TextLine><String HPOS="100" VPOS="240" WIDTH="30" HEIGHT="20" WC="0.5" CONTENT="  "/></TextLine>'
               b'</TextBlock></PrintSpace></Page></Layout></alto>')
        words = tp.parse_tess_alto(xml, (2000, 4000))
        self.assertEqual([w["text"] for w in words], ["Wiarus", "dnia-"])
        self.assertEqual(words[0]["box"], [200.0, 400.0, 100.0, 40.0])
        self.assertEqual((words[0]["conf"], words[1]["conf"]), (93.0, -1.0))
        self.assertEqual(words[0]["line_box"], words[1]["line_box"])


class Normalise(unittest.TestCase):
    def test_as_score2122(self):
        self.assertEqual(tp.normalise("The,"), "the")
        self.assertEqual(tp.normalise("‘Tis"), "tis")
        self.assertEqual(tp.normalise("don’t"), "don't")
        self.assertEqual(tp.normalise("U.S."), "u s")
        self.assertEqual(tp.normalise("$5"), "$5")
        self.assertEqual(tp.normalise("ſo"), "so")  # NFKC: the long s is s
        self.assertEqual(tp.normalise("—"), "")


class Align(unittest.TestCase):
    def test_mutual_best_pair(self):
        pairs, why, unpaired = tp.align([w("the", 0, 0, 0)], [w("tbe", 4, 1, 0)], 0.5, 0.2)
        self.assertEqual(list(pairs), [0])
        self.assertEqual(pairs[0][0], 0)
        self.assertEqual((why, unpaired), ({}, 0))

    def test_split_is_left_out(self):
        loc = [w("together", 0, 0, 0, ww=100)]
        tess = [w("to", 0, 0, 0, ww=45), w("gether", 50, 0, 0, ww=50)]
        pairs, why, _ = tp.align(loc, tess, 0.5, 0.2)
        self.assertEqual((pairs, why), ({}, {0: "split_or_joined"}))

    def test_join_is_left_out(self):
        loc = [w("to", 0, 0, 0, ww=45), w("gether", 50, 0, 0, ww=50)]
        tess = [w("together", 0, 0, 0, ww=100)]
        pairs, why, _ = tp.align(loc, tess, 0.5, 0.2)
        self.assertEqual(pairs, {})
        self.assertEqual(set(why.values()), {"split_or_joined"})

    def test_no_overlap_and_low_overlap(self):
        pairs, why, unpaired = tp.align([w("a", 0, 0, 0), w("b", 500, 0, 0)], [w("b", 530, 0, 0)], 0.5, 0.2)
        self.assertEqual(why, {0: "no_tesseract_word", 1: "low_overlap"})
        self.assertEqual(unpaired, 1)


class Classify(unittest.TestCase):
    def run_page(self, loc, tess, **kw):
        stats = Counter()
        return tp.page_candidates(page(**kw), loc, tess, Args, stats)

    def test_reasons(self):
        loc = [w("The", 0, 0, 0), w("tbe", 60, 0, 0), w("foun-", 120, 0, 0), w("dation", 0, 30, 1),
               w("U.S.", 60, 30, 1), w("—", 120, 30, 1), w("cat,", 180, 30, 1)]
        tess = [w("the", 0, 0, 0), w("the", 60, 0, 0), w("foun", 120, 0, 0), w("datlon", 0, 30, 1),
                w("US", 60, 30, 1), w("a", 120, 30, 1), w("cat.", 180, 30, 1)]
        rows, c = self.run_page(loc, tess)
        self.assertEqual([(r["loc"], r["tesseract"]) for r in rows], [("tbe", "the")])
        rows2, _ = self.run_page([w("a", 0, 0, 0), w("Tbe,", 60, 0, 0)], [w("a", 0, 0, 0), w("the.", 60, 0, 0)])
        self.assertEqual([(r["loc"], r["tesseract"], r["norm"]["loc"]) for r in rows2], [("Tbe,", "the.", "tbe")])  # raw shown
        self.assertEqual((c["agree_after_normalisation"], c["left_out_hyphen_cut"], c["left_out_several_words"],
                          c["left_out_punctuation_only"], c["disagree"]), (2, 2, 1, 1, 1))
        self.assertEqual(rows[0]["norm"], {"loc": "tbe", "tesseract": "the"})

    def test_page_with_boxes_that_do_not_line_up_is_left_out(self):
        loc = [w("a", 0, 0, 0), w("b", 60, 0, 0), w("c", 120, 0, 0)]
        tess = [w("a", 0, 300, 0)]
        rows, c = self.run_page(loc, tess)
        self.assertEqual((rows, c["page_alignment_failed"]), ([], 1))

    def test_gold_page_carries_truth(self):
        loc = [w("tbe", 0, 0, 0), w("cat", 60, 0, 0), w("sbt", 120, 0, 0)]
        tess = [w("the", 0, 0, 0), w("cat", 60, 0, 0), w("sat", 120, 0, 0)]
        regions = [{"id": "r1", "box": [0, 0, 100, 40], "text": "The cat"}]
        rows, c = self.run_page(loc, tess, regions=regions)
        self.assertEqual([(r["loc"], r["truth"], r["truth_word"], r["region"]) for r in rows], [("tbe", "tesseract", "the", "r1")])
        self.assertEqual(c["outside_truth"], 1)

    def test_sample_weights_and_rank(self):
        rows = [{"id": f"en/t/p~{k}"} for k in range(10)]
        got = tp.sample(rows, 3, "2122")
        self.assertEqual(len(got), 3)
        self.assertTrue(all(r["page_candidates"] == 10 and r["page_sampled"] == 3 for r in got))
        self.assertEqual([r["id"] for r in got], [r["id"] for r in tp.sample(list(reversed(rows)), 3, "2122")])

    def test_gold_sample_fills_quotas_round_robin(self):
        rows = {f"p{k}": [{"id": f"en-read/g/p{k}~{i}", "truth": c} for i, c in enumerate(["tesseract"] * 5 + ["loc"] * 5 + ["neither"])]
                for k in range(3)}
        got = tp.gold_sample(rows, tp.parse_quota("tesseract=4,loc=3,neither=1"), "2122")
        flat = [r for v in got.values() for r in v]
        self.assertEqual(Counter(r["truth"] for r in flat), Counter(tesseract=4, loc=3, neither=1))
        self.assertLessEqual(max(sum(r["truth"] == "tesseract" for r in v) for v in got.values()), 2)
        self.assertTrue(all(r["page_candidates"] == 11 for r in flat))
        with self.assertRaises(SystemExit):
            tp.parse_quota("tess=1")

    def test_word_box_reaching_into_line_above_is_cut_to_the_line(self):
        r = {"loc_box": [100, 100, 80, 20], "tess_box": [95, 60, 90, 60], "line_box": [0, 98, 1000, 122], "line_med_h": 20}
        box, cut = tp.word_geometry(r, (2000, 2000), True, 0.25)
        self.assertTrue(cut)
        self.assertEqual((box[1], box[1] + box[3]), (96, 120))  # the LoC line band, a tenth of a word height above
        self.assertEqual(tp.word_geometry(r, (2000, 2000), False, 0.25), ([95, 60, 90, 60], False))

    def test_loc_box_reaching_into_another_line_uses_tesseracts(self):
        r = {"loc_box": [100, 60, 80, 60], "tess_box": [100, 100, 80, 20], "line_box": [0, 60, 1000, 122], "line_med_h": 20}
        box, cut = tp.word_geometry(r, (2000, 2000), True, 0.25)
        self.assertEqual((cut, box[1], box[3]), (True, 98, 22))

    def test_offset_box_inside_the_line_is_not_cut(self):
        r = {"loc_box": [100, 98, 80, 24], "tess_box": [100, 108, 80, 14], "line_box": [0, 96, 1000, 124], "line_med_h": 22}
        self.assertEqual(tp.word_geometry(r, (2000, 2000), True, 0.25), ([100, 98, 80, 24], False))

    def test_box_a_few_pixels_past_the_line_band_is_not_cut(self):
        r = {"loc_box": [100, 106, 80, 18], "tess_box": [100, 96, 80, 28], "line_box": [0, 104, 1000, 124], "line_med_h": 18}
        self.assertEqual(tp.word_geometry(r, (2000, 2000), True, 0.25), ([100, 96, 80, 28], False))

    def test_small_change_keeps_old_box(self):
        r = {"loc_box": [100, 100, 80, 20], "tess_box": [100, 98, 80, 23], "line_box": [0, 98, 1000, 122]}
        self.assertEqual(tp.word_geometry(r, (2000, 2000), True, 0.25), ([100, 98, 80, 23], False))

    def test_side_is_balanced_and_keyed(self):
        sides = Counter(tp.side("k", f"en/t/p~{k}") for k in range(400))
        self.assertTrue(150 < sides["tesseract"] < 250)
        self.assertNotEqual([tp.side("k", f"x{k}") for k in range(20)], [tp.side("j", f"x{k}") for k in range(20)])

    def test_hyphen_cut_marks_next_line_start(self):
        ws = [w("a", 0, 0, 0), w("foun-", 60, 0, 0), w("dation", 0, 30, 1), w("x", 60, 30, 1)]
        self.assertEqual(tp.hyphen_cut(ws), {1, 2})


ALTO = """<alto xmlns="http://www.loc.gov/standards/alto/ns-v3#"><Layout><Page WIDTH="400" HEIGHT="200"><PrintSpace><TextBlock>
<TextLine><String CONTENT="The" HPOS="10" VPOS="10" WIDTH="50" HEIGHT="20"/><SP/><String CONTENT="tbe" HPOS="70" VPOS="10" WIDTH="50" HEIGHT="20"/><SP/><String CONTENT="cat" HPOS="130" VPOS="10" WIDTH="50" HEIGHT="20"/></TextLine>
</TextBlock></PrintSpace></Page></Layout></alto>"""
TSV_HEAD = "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n"


@unittest.skipUnless(HAVE_PIL, "needs Pillow")
@unittest.skipUnless(os.path.exists(os.path.join(HERE, "..", "languages", "en-read.json")),
                     "languages/en-read.json is not on main yet")
class Build(unittest.TestCase):
    def test_build_writes_blind_tasks_and_reports(self):
        from PIL import Image
        with tempfile.TemporaryDirectory() as d:
            Image.new("L", (400, 200), 255).save(os.path.join(d, "p.png"))
            open(os.path.join(d, "p.xml"), "w").write(ALTO)
            rows = [(10, "The"), (70, "the"), (130, "cat")]
            tsv = TSV_HEAD + "".join(f"5\t1\t1\t1\t1\t{k}\t{x + 2}\t11\t48\t19\t91.5\t{t}\n" for k, (x, t) in enumerate(rows, 1))
            open(os.path.join(d, "p.tsv"), "w").write(tsv)
            with open(os.path.join(d, "pages.jsonl"), "w") as f:
                f.write(json.dumps(page(alto="p.xml", image="p.png", tsv="p.tsv", damage_rate=0.3)) + "\n")
            cfg = os.path.join(HERE, "..", "languages", "en-read.json")
            out = os.path.join(d, "out")
            tp.main(["--pages", os.path.join(d, "pages.jsonl"), "--set", "t", "--language-config", cfg, "--out-dir", out])
            tasks = [json.loads(l) for l in open(os.path.join(out, "tasks.jsonl"))]
            self.assertEqual(len(tasks), 1)
            t = tasks[0]
            self.assertEqual(t["id"], "en-read/t/sn1_1900-01-01_ed-1_seq-1~1")
            self.assertEqual({t["a"], t["b"]}, {"tbe", "the"})
            p = t["private"]
            self.assertEqual({p["a_is"]: t["a"], p["b_is"]: t["b"]}, {"loc": "tbe", "tesseract": "the"})
            self.assertEqual((p["page_candidates"], p["page_sampled"], p["strata"]), (1, 1, {"damage_band": "bad", "decade": 1900}))
            for k in ("line", "word"):
                self.assertTrue(os.path.exists(os.path.join(out, "clips", t[k])))
            self.assertTrue(all(0 <= v <= 1 for v in t["box"]))
            rep = json.load(open(os.path.join(out, "report.json")))
            self.assertEqual((rep["disagree"], rep.get("agree_after_normalisation", 0), rep["agree_exact"]), (1, 0, 2))
            pages = [json.loads(l) for l in open(os.path.join(out, "pages.jsonl"))]
            self.assertEqual((pages[0]["disagree"], pages[0]["sampled"]), (1, 1))
            self.assertTrue(os.path.exists(os.path.join(out, "side-key.private")))
            self.assertNotIn("examples", json.load(open(cfg)))


ALTO8 = ('<alto xmlns="http://www.loc.gov/standards/alto/ns-v3#"><Layout><Page WIDTH="500" HEIGHT="200"><PrintSpace>'
         '<TextBlock><TextLine>' + "<SP/>".join(
             f'<String CONTENT="{t}" HPOS="{10 + 60 * k}" VPOS="10" WIDTH="50" HEIGHT="20"/>'
             for k, t in enumerate(["The", "tbe", "cat", "sat", "on", "mat", "dog", "run"]))
         + '</TextLine></TextBlock></PrintSpace></Page></Layout></alto>')
TESS8 = ["The", "the", "cot", "sot", "an", "rnat", "dop", "rum"]
# Qwen's reading of each LoC word's crop, by word number; 3 has none.
QWEN8 = {1: "the", 2: "Cat.", 4: " ", 5: "—", 6: "big dog", 7: "ran"}


class MaybeSpeck(unittest.TestCase):
    def test_box_size_and_ink(self):
        self.assertTrue(tp.maybe_speck([0, 0, 19, 18], 0.1))  # the L'Italia mark read as 9 and mm
        self.assertTrue(tp.maybe_speck([0, 0, 46, 20], 0.6))
        self.assertFalse(tp.maybe_speck([0, 0, 46, 20], 0.59))
        self.assertFalse(tp.maybe_speck([0, 0, 61, 20], 0.9))
        self.assertFalse(tp.maybe_speck([0, 0, 8, 20], 0.9))  # a narrow letter: i, l, 1

    @unittest.skipUnless(HAVE_PIL, "needs Pillow")
    def test_dark_share_counts_the_box_not_its_padding(self):
        from PIL import Image
        img = Image.new("L", (200, 100), 230)
        img.paste(20, (50, 40, 70, 60))
        self.assertAlmostEqual(tp.dark_share(img, [50, 40, 40, 20]), 0.5)


@unittest.skipUnless(HAVE_PIL, "needs Pillow")
class SpeckReview(unittest.TestCase):
    """speck-review.jsonl lists what a person should look at; --leave-out takes out what they found unreadable."""

    def build(self, d, out, *extra):
        out = os.path.join(d, out)
        tp.main(["--pages", os.path.join(d, "pages.jsonl"), "--lang", "it", "--set", "t", "--per-page", "1", "--language-config",
                 os.path.join(HERE, "..", "languages", "it.json"), "--out-dir", out, *extra])
        read = lambda n: [json.loads(l) for l in open(os.path.join(out, n))]
        return read("tasks.jsonl"), read("speck-review.jsonl"), json.load(open(os.path.join(out, "report.json")))

    def test_listed_then_left_out(self):
        from PIL import Image
        with tempfile.TemporaryDirectory() as d:
            img = Image.new("L", (500, 200), 230)
            for k in range(8):
                img.paste(20, (12 + 60 * k, 11, 58 + 60 * k, 29))  # every word a solid blob
            img.save(os.path.join(d, "p.png"))
            open(os.path.join(d, "p.xml"), "w").write(ALTO8)
            open(os.path.join(d, "p.tsv"), "w").write(TSV_HEAD + "".join(
                f"5\t1\t1\t1\t1\t{k}\t{12 + 60 * (k - 1)}\t11\t48\t19\t91.5\t{t}\n" for k, t in enumerate(TESS8, 1)))
            with open(os.path.join(d, "pages.jsonl"), "w") as f:
                f.write(json.dumps(page(alto="p.xml", image="p.png", tsv="p.tsv", damage_rate=0.1)) + "\n")
            tasks, review, rep = self.build(d, "first")
            self.assertEqual([r["id"] for r in review], [tasks[0]["id"]])
            self.assertEqual(review[0]["word"], tasks[0]["word"])
            self.assertEqual(rep["speck_review"], 1)

            ids = os.path.join(d, "unreadable.txt")
            open(ids, "w").write("# looked at\n" + tasks[0]["id"] + "\n")
            again, _, rep2 = self.build(d, "second", "--leave-out", ids)
            self.assertEqual(len(again), 1)  # the page's next word stands in
            self.assertNotEqual(again[0]["id"], tasks[0]["id"])
            self.assertEqual((rep2["left_out_unreadable"], rep2["disagree"]), (1, rep["disagree"]))
            self.assertEqual(rep2["candidates"], rep["candidates"] - 1)
            self.assertEqual(again[0]["private"]["page_candidates"], rep["candidates"] - 1)

            open(ids, "a").write("it/t/no-such-word~1\n")
            with self.assertRaises(SystemExit):
                self.build(d, "second", "--leave-out", ids)
            kept = [json.loads(l) for l in open(os.path.join(d, "second", "tasks.jsonl"))]
            self.assertEqual(kept, again)  # a refused build leaves the earlier one as it was


@unittest.skipUnless(HAVE_PIL, "needs Pillow")
class OursReadings(unittest.TestCase):
    """--list-ours-crops and --ours-readings (#2309): Qwen's reading of a disputed word's crop as ours."""

    def setUp(self):
        from PIL import Image
        self.tmp = tempfile.TemporaryDirectory()
        d = self.d = self.tmp.name
        Image.new("L", (500, 200), 255).save(os.path.join(d, "p.png"))
        open(os.path.join(d, "p.xml"), "w").write(ALTO8)
        tsv = TSV_HEAD + "".join(f"5\t1\t1\t1\t1\t{k}\t{12 + 60 * (k - 1)}\t11\t48\t19\t91.5\t{t}\n"
                                 for k, t in enumerate(TESS8, 1))
        open(os.path.join(d, "p.tsv"), "w").write(tsv)
        with open(os.path.join(d, "pages.jsonl"), "w") as f:
            f.write(json.dumps(page(alto="p.xml", image="p.png", tsv="p.tsv", damage_rate=0.1)) + "\n")
        self.cfg = os.path.join(HERE, "..", "languages", "it.json")

    def tearDown(self):
        self.tmp.cleanup()

    def build(self, out, *extra):
        out = os.path.join(self.d, out)
        tp.main(["--pages", os.path.join(self.d, "pages.jsonl"), "--lang", "it", "--set", "qwen-loc-v1",
                 "--language-config", self.cfg, "--out-dir", out, "--side-key", self.key(), *extra])
        read = lambda n: [json.loads(l) for l in open(os.path.join(out, n))] if os.path.exists(os.path.join(out, n)) else None
        return read("tasks.jsonl"), json.load(open(os.path.join(out, "report.json"))), read("pages.jsonl")[0]

    def key(self):
        path = os.path.join(self.d, "side.private")
        open(path, "w").write("k\n")
        return path

    def readings(self, crops, texts=QWEN8, extra=()):
        path = os.path.join(self.d, "qwen.jsonl")
        with open(path, "w") as f:
            for c in crops:
                k = int(c["id"].rsplit("~", 1)[1])
                if k in texts:
                    f.write(json.dumps({"crop_key": c["crop_key"], "text": texts[k], "reader": "qwen",
                                        "build": "qwen3-vl-8b-q4km/q8b-cap/v3", "unit": "u1"}) + "\n")
            f.writelines(json.dumps(r) + "\n" for r in extra)
        return path

    def listed(self):
        self.build("list", "--list-ours-crops", os.path.join(self.d, "crops.jsonl"))
        return [json.loads(l) for l in open(os.path.join(self.d, "crops.jsonl"))]

    def test_crop_list_then_ours_readings(self):
        plain, rep1, _ = self.build("plain", "--per-page", "100")
        self.assertEqual(len(plain), 7)
        self.assertTrue(all({t["private"]["a_is"], t["private"]["b_is"]} == {"tesseract", "loc"} for t in plain))
        self.assertTrue(all("tess_word_text" not in t["private"] and "ours" not in t["private"] for t in plain))
        self.assertNotIn("ours_candidates", rep1)

        lst = os.path.join(self.d, "crops.jsonl")
        tasks, rep, _ = self.build("list", "--list-ours-crops", lst)
        self.assertIsNone(tasks)  # the listing run writes no tasks
        crops = [json.loads(l) for l in open(lst)]
        self.assertEqual(len(crops), 7)
        self.assertEqual(rep["ours_crops_listed"], 7)
        # the listed keys are the word clip keys the tasks use, and the clips are the same pictures
        self.assertEqual({c["crop_key"] for c in crops}, {t["word"] for t in plain})
        for c in crops:
            with open(os.path.join(self.d, "list", "clips", c["crop_key"]), "rb") as a, \
                    open(os.path.join(self.d, "plain", "clips", c["crop_key"]), "rb") as b:
                self.assertEqual(a.read(), b.read())

        tasks, rep, pg = self.build("ours", "--per-page", "100", "--ours-readings", self.readings(crops))
        self.assertEqual(sorted(t["id"] for t in tasks), ["it/qwen-loc-v1/sn1_1900-01-01_ed-1_seq-1~1",
                                                          "it/qwen-loc-v1/sn1_1900-01-01_ed-1_seq-1~7"])
        by_word = {int(t["id"].rsplit("~", 1)[1]): t for t in tasks}
        for k, loc, qwen, tess in ((1, "tbe", "the", "the"), (7, "run", "ran", "rum")):
            t, p = by_word[k], by_word[k]["private"]
            self.assertEqual({p["a_is"], p["b_is"]}, {"qwen", "loc"})
            self.assertEqual({p["a_is"]: t["a"], p["b_is"]: t["b"]}, {"loc": loc, "qwen": qwen})
            self.assertEqual(p["tess_word_text"], tess)
            self.assertEqual(p["normalised"], {"loc": loc, "tesseract": tess, "qwen": qwen})
            self.assertEqual(p["ours"], {"reader": "qwen", "build": "qwen3-vl-8b-q4km/q8b-cap/v3", "unit": "u1"})
            self.assertEqual((p["page_candidates"], p["page_sampled"]), (2, 2))
            self.assertIn(t["word"], {c["crop_key"] for c in crops})
        counts = {"candidates": 7, "no_ours_reading": 1, "ours_agrees_loc": 1, "ours_left_out_empty": 1,
                  "ours_left_out_punctuation_only": 1, "ours_left_out_several_words": 1, "ours_candidates": 2,
                  "sampled": 2}
        self.assertEqual({k: rep[k] for k in counts}, counts)
        self.assertEqual({k: pg[k] for k in counts}, counts)
        self.assertEqual(rep["ours_reader"], "qwen")
        self.assertEqual(rep["ours_rows_unmatched"], 0)

    def test_leave_out_with_readings_from_a_list_with_or_without_the_word(self):
        crops = os.path.join(self.d, "crops.jsonl")
        ids = os.path.join(self.d, "unreadable.txt")
        open(ids, "w").write("it/qwen-loc-v1/sn1_1900-01-01_ed-1_seq-1~7\n")
        for listed_with in ((), ("--leave-out", ids)):
            self.build("list", "--list-ours-crops", crops, *listed_with)
            rows = [json.loads(l) for l in open(crops)]
            self.assertEqual(any(r["id"].endswith("~7") for r in rows), not listed_with)
            tasks, rep, _ = self.build("out", "--ours-readings", self.readings(rows), "--leave-out", ids)
            self.assertFalse(any(t["id"].endswith("~7") for t in tasks))
            self.assertEqual((rep["left_out_unreadable"], rep["ours_rows_unmatched"]), (1, 0))
            self.assertEqual(rep["candidates"], sum(rep.get(k, 0) for k in tp.OURS_COUNTS))
            self.assertEqual(rep["candidates"], rep["disagree"] - 1)

    def test_bidi_controls_are_cleaned_before_the_checks(self):
        # word 3 (LoC "sat") read as "sat" plus a left-to-right mark agrees with LoC once cleaned, as the task
        # text would be; word 4 read as the mark alone is empty, not a task with a blank choice
        texts = {**QWEN8, 3: "sat\u200e", 4: "\u200e"}
        tasks, rep, _ = self.build("ours", "--per-page", "100", "--ours-readings", self.readings(self.listed(), texts))
        self.assertEqual(sorted(int(t["id"].rsplit("~", 1)[1]) for t in tasks), [1, 7])
        self.assertTrue(all(t["a"] and t["b"] and t["a"] != t["b"] for t in tasks))
        counts = {"no_ours_reading": 0, "ours_agrees_loc": 2, "ours_left_out_empty": 1, "ours_candidates": 2}
        self.assertEqual({k: rep[k] for k in counts}, counts)

    def test_rows_matching_no_disputed_word_are_counted(self):
        stray = {"crop_key": "0" * 64 + ".png", "text": "cat", "reader": "qwen"}
        tasks, rep, _ = self.build("ours", "--per-page", "100",
                                   "--ours-readings", self.readings(self.listed(), extra=[stray]))
        self.assertEqual(len(tasks), 2)
        self.assertEqual(rep["ours_rows_unmatched"], 1)

    def test_sampling_is_among_the_words_still_disputed(self):
        crops = self.listed()
        tasks, rep, pg = self.build("ours", "--per-page", "1", "--ours-readings", self.readings(crops))
        kept = ["it/qwen-loc-v1/sn1_1900-01-01_ed-1_seq-1~1", "it/qwen-loc-v1/sn1_1900-01-01_ed-1_seq-1~7"]
        self.assertEqual([t["id"] for t in tasks], [min(kept, key=lambda i: tp.en_pick.rank("2122", i))])
        self.assertEqual((tasks[0]["private"]["page_candidates"], tasks[0]["private"]["page_sampled"]), (2, 1))
        self.assertEqual((pg["ours_candidates"], pg["sampled"]), (2, 1))

    def test_watch_flags_wins_far_from_both_readings(self):
        import ours_watch as ow
        texts = {**QWEN8, 7: "Relevance"}
        tasks, _, _ = self.build("ours", "--per-page", "100", "--ours-readings", self.readings(self.listed(), texts))
        by_word = {int(t["id"].rsplit("~", 1)[1]): t for t in tasks}

        def settled(t, winner):
            p = t["private"]
            return {"id": t["id"], "set": "qwen-loc-v1", "page": t["page"], "a": t["a"], "b": t["b"],
                    "a_is": p["a_is"], "b_is": p["b_is"], "settled": 1, "outcome": "a" if p["a_is"] == winner else "b"}
        export = [settled(by_word[1], "qwen"), settled(by_word[7], "qwen"),
                  {"id": "it/tess-loc-v1/x~1", "set": "tess-loc-v1", "settled": 1, "outcome": "a", "a_is": "loc"}]
        rep = ow.watch(export, {t["id"]: t for t in tasks}, "qwen-loc-v1")
        self.assertEqual((rep["reader"], rep["tasks"], rep["settled"], rep["ours_wins"]), ("qwen", 2, 2, 2))
        self.assertEqual(rep["ours_wins_far_from_both"], 1)
        self.assertEqual(rep["to_check"][0]["id"], by_word[7]["id"])
        self.assertEqual((rep["to_check"][0]["ours"], rep["to_check"][0]["loc"]), ("relevance", "run"))
        # "the" for LoC's "tbe" is one edit from LoC and none from Tesseract: not flagged; a LoC win is never flagged
        export[1] = settled(by_word[7], "loc")
        rep = ow.watch(export, {t["id"]: t for t in tasks}, "qwen-loc-v1")
        self.assertEqual((rep["ours_wins"], rep["ours_wins_far_from_both"], rep["outcomes"]), (1, 0, {"loc": 1, "qwen": 1}))
        # a bad crop whose LoC reading has a stray @ is a defect, not a Qwen win; a win missing from the build is
        # counted in ours_wins but not in the share's denominator
        bad = dict(settled(by_word[7], "qwen"), outcome="bad_crop", a="@ourse", b="relevance")
        gone = dict(settled(by_word[1], "qwen"), id="it/qwen-loc-v1/elsewhere~1")
        rep = ow.watch([settled(by_word[1], "qwen"), bad, gone], {t["id"]: t for t in tasks}, "qwen-loc-v1")
        self.assertEqual(rep["outcomes"], {"bad_crop": 1, "qwen": 2})
        self.assertEqual((rep["ours_wins"], rep["ours_wins_in_build"], rep["tasks_missing_from_build"]), (2, 1, 1))
        self.assertEqual((rep["ours_wins_far_from_both"], rep["ours_wins_far_from_both_share"], rep["to_check"]), (0, 0.0, []))

    def test_bad_readings_files_are_refused(self):
        for rows in ([{"crop_key": "a", "text": "x", "reader": "loc"}],
                     [{"crop_key": "a", "text": "x", "reader": "qwen"}, {"crop_key": "b", "text": "y", "reader": "xiaomi"}],
                     [{"crop_key": "a", "text": "x", "reader": "qwen"}, {"crop_key": "a", "text": "y", "reader": "qwen"}],
                     [{"crop_key": "a", "reader": "qwen"}], []):
            path = os.path.join(self.d, "bad.jsonl")
            with open(path, "w") as f:
                f.writelines(json.dumps(r) + "\n" for r in rows)
            with self.assertRaises(SystemExit):
                tp.load_ours(path)


class Prepare(unittest.TestCase):
    def test_member_doc_and_canonical(self):
        self.assertEqual(ep.member_doc("batch/data/sn1/00123/1900010101/0001/../x"), None)
        self.assertEqual(ep.member_doc("./sn83020866/1828/04/03/ed-1/seq-1/ocr.xml"), "sn83020866_1828-04-03_ed-1_seq-1")
        self.assertEqual(ep.member_doc("sn1/1900-01-01/ed-1/seq-2/ocr.xml"), "sn1_1900-01-01_ed-1_seq-2")
        self.assertIsNone(ep.member_doc("sn1/1900/01/01/ed-1/seq-2/ocr.txt"))
        self.assertEqual(ep.canonical("sn1_1900-01-01_ed-01_seq-002"), "sn1_1900-01-01_ed-1_seq-2")

    def test_scan_path_flat_then_held_layout(self):
        with tempfile.TemporaryDirectory() as d:
            row = {"doc_id": "sn1_1900-01-02_ed-1_seq-03", "batch": "x_y", "format": "jp2"}
            self.assertIsNone(ep.scan_path(d, row))
            held = os.path.join(d, "buffer", "x_y", "sn1", "1900-01-02", "1")
            os.makedirs(held)
            open(os.path.join(held, "3.jp2"), "w").close()
            self.assertEqual(ep.scan_path(d, row), os.path.join(held, "3.jp2"))
            open(os.path.join(d, "sn1_1900-01-02_ed-1_seq-03.jp2"), "w").close()
            self.assertEqual(ep.scan_path(d, row), os.path.join(d, "sn1_1900-01-02_ed-1_seq-03.jp2"))

    def test_status_136_as_the_worker_reads_it(self):
        self.assertTrue(ep.is_status_136(136) and ep.is_status_136(-8))
        self.assertFalse(ep.is_status_136(1) or ep.is_status_136(-9))

    def test_scan_path_jpeg_format_is_a_jpg_file(self):
        with tempfile.TemporaryDirectory() as d:
            held = os.path.join(d, "keep", "x_y", "sn1", "1900-01-02", "1")
            os.makedirs(held)
            open(os.path.join(held, "3.jpg"), "w").close()
            self.assertEqual(ep.scan_path(d, {"doc_id": "sn1_1900-01-02_ed-1_seq-3", "batch": "x_y", "format": "jpeg"}),
                             os.path.join(held, "3.jpg"))

    def test_read_members_stops_at_the_last_wanted(self):
        with tempfile.TemporaryDirectory() as d:
            arc = os.path.join(d, "x_ver01.tar.bz2")
            with tarfile.open(arc, "w:bz2") as tf:
                for name, body in (("sn1/1900/01/01/ed-1/seq-1/ocr.xml", b"<a/>"), ("sn1/1900/01/01/ed-1/seq-2/ocr.xml", b"<b/>"),
                                   ("sn1/1900/01/01/ed-1/seq-3/ocr.xml", b"<c/>")):
                    ti = tarfile.TarInfo(name)
                    ti.size = len(body)
                    tf.addfile(ti, io.BytesIO(body))
            got = ep.read_members(arc, {"sn1_1900-01-01_ed-1_seq-2"}, d)
            self.assertEqual(list(got), ["sn1_1900-01-01_ed-1_seq-2"])
            with open(os.path.join(d, "sn1_1900-01-01_ed-1_seq-2.xml"), "rb") as f:
                self.assertEqual(f.read(), b"<b/>")
            self.assertFalse(os.path.exists(os.path.join(d, "sn1_1900-01-01_ed-1_seq-3.xml")))


if __name__ == "__main__":
    unittest.main()
