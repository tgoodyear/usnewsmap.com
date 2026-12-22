"""Tests for line_clip.py and build_tasks.py --clip-band and --clip-gap: python3 -m unittest discover -s edge/check/tools."""
import json
import os
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(__file__))
import line_clip  # noqa: E402

# chr-rare/rare-v1 .../sn83020866_1828-03-20_ed-1_seq-1_P1_TL00132: LoC's word boxes in the 110-pixel line image. Two of them
# reach into the next printed line, so the TextLine box (and the line image) covers two lines.
TL00132 = [[13, 13, 83, 28], [108, 21, 179, 66], [304, 15, 151, 82], [474, 28, 91, 19], [567, 18, 100, 33]]


class Rule(unittest.TestCase):
    def test_band_leaves_out_tall_boxes(self):
        self.assertEqual(line_clip.printed_band(TL00132), (18, 47, 33))

    def test_own_box_widens_the_band(self):
        self.assertEqual(line_clip.printed_band(TL00132, TL00132[0]), (13, 47, 33))
        self.assertEqual(line_clip.printed_band(TL00132, TL00132[2]), (18, 47, 33))  # a tall box does not

    def test_two_line_crop_is_cut_below(self):
        """The word 4ᏍᏗ: the crop was the whole 110-pixel line image; the top is within half a word height of the band."""
        top, bottom, cut = line_clip.clip_span(0, 110, line_clip.printed_band(TL00132, TL00132[0]))
        self.assertTrue(cut)
        self.assertEqual(top, 0)
        self.assertAlmostEqual(bottom, 47 + 3.3)

    def test_one_line_crop_is_kept(self):
        boxes = [[0, 6, 50, 20], [60, 7, 40, 20], [110, 4, 60, 24]]
        self.assertEqual(line_clip.clip_span(0, 34, line_clip.printed_band(boxes, boxes[0])), (0, 34, False))

    def test_small_cut_is_not_kept(self):
        """A side past REACH but a cut under SHRINK leaves the crop as it is."""
        band = (10, 90, 20)
        self.assertEqual(line_clip.clip_span(0, 101, band), (0, 101, False))
        self.assertEqual(line_clip.clip_span(0, 101, band, shrink=0.05), (0, 92, True))

    def test_even_count_median(self):
        """Two short and two tall boxes: the median height is the middle pair's mean, so the tall ones are left out."""
        boxes = [[0, 10, 30, 20], [40, 10, 30, 20], [80, 10, 30, 100], [120, 10, 30, 100]]
        self.assertEqual(line_clip.printed_band(boxes), (10, 30, 60))
        self.assertEqual(line_clip.clip_span(0, 140, line_clip.printed_band(boxes)), (0, 36, True))

    def test_no_boxes(self):
        self.assertIsNone(line_clip.printed_band([]))
        self.assertEqual(line_clip.clip_span(0, 50, None), (0, 50, False))


# de/rz-controls-v1 1857_114_0453_r1l96: frak2021 read "echte" where the page prints a longer word. Its box starts 63 pixels
# after the word before it, and the letters it dropped are in that gap.
ECHTE = [[1059, 19, 86, 44], [1208, 19, 83, 39], [1322, 20, 70, 42]]


class Gap(unittest.TestCase):
    def test_runs_to_the_words_beside_it(self):
        self.assertEqual(line_clip.gap_span(ECHTE, ECHTE[1], 9), (1145, 1322, True))

    def test_cap(self):
        """No side runs further than GAP_MAX median word heights (2 x 40) from the box."""
        boxes = [[0, 10, 20, 40], [300, 10, 80, 40], [700, 10, 50, 40]]
        self.assertEqual(line_clip.gap_span(boxes, boxes[1], 10), (220, 460, True))
        self.assertEqual(line_clip.gap_span(boxes, boxes[1], 10, gap_max=0.5), (280, 400, True))

    def test_close_words_keep_the_plain_span(self):
        boxes = [[0, 10, 95, 40], [100, 10, 80, 40], [186, 10, 50, 40]]
        self.assertEqual(line_clip.gap_span(boxes, boxes[1], 10), (90, 190, False))

    def test_word_of_another_line_is_not_beside(self):
        """A box that shares no more than half the shorter height is on another printed line."""
        boxes = [[0, 35, 60, 40], [100, 10, 80, 40], [300, 10, 50, 40]]
        self.assertEqual(line_clip.gap_span(boxes, boxes[1], 10), (90, 260, True))  # right: capped at 180 + 80

    def test_line_end(self):
        """With no word on a side the crop runs to the printed line's box when the row has one, and stays plain when not."""
        boxes = [[60, 10, 80, 40], [150, 10, 50, 40]]
        self.assertEqual(line_clip.gap_span(boxes, boxes[0], 10, line=[12, 8, 400, 44]), (12, 150, True))
        self.assertEqual(line_clip.gap_span(boxes, boxes[0], 10, line=[55, 8, 400, 44]), (50, 150, False))  # closer than the pad
        self.assertEqual(line_clip.gap_span(boxes, boxes[0], 10), (50, 150, False))
        self.assertEqual(line_clip.gap_span(boxes, boxes[1], 10), (140, 210, False))
        self.assertEqual(line_clip.gap_span(boxes, boxes[1], 10, line=[12, 8, 400, 44]), (140, 280, True))  # the cap

    def test_no_height(self):
        self.assertEqual(line_clip.gap_span(ECHTE, [1208, 19, 83, 0], 9), (1199, 1300, False))
        self.assertEqual(line_clip.gap_span([], [5, 5, 10, 10], 4), (1, 19, False))


class BuildTasks(unittest.TestCase):
    def run_build(self, d: str, name: str, extra: list, lang: str, a_is: str, b_is: str) -> tuple:
        """Run build_tasks.py on d/lines.jsonl into d/name; ({task id: task}, {task id: its word clip's size}, stdout)."""
        from PIL import Image
        out = os.path.join(d, name)
        p = subprocess.run([sys.executable, os.path.join(os.path.dirname(__file__), "build_tasks.py"), "--lines", os.path.join(d, "lines.jsonl"),
                            "--images", d, "--lang", lang, "--set", "t1", "--a-is", a_is, "--b-is", b_is,
                            "--language-config", os.path.join(d, "cfg.json"), "--out-dir", out, *extra],
                           check=True, capture_output=True, text=True)
        tasks = {}
        with open(os.path.join(out, "tasks.jsonl"), encoding="utf-8") as f:
            for raw in f:
                t = json.loads(raw)
                tasks[t["id"]] = t
        sizes = {}
        for k, t in tasks.items():
            with Image.open(os.path.join(out, "clips", t["word"])) as im:
                sizes[k] = im.size
        return tasks, sizes, p.stdout

    def test_clip_gap(self):
        """--clip-gap widens a clip to the words beside it and to the line box at a line end, and the task's mark follows the
        widened clip; nothing else changes, and every clip keeps the line image's height."""
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("Pillow not installed")
        with tempfile.TemporaryDirectory() as d:
            Image.new("L", (460, 60), 255).save(os.path.join(d, "l1.png"))
            words = [("ten", [60, 10, 50, 40]), ("dieſe", [120, 10, 86, 40]), ("echte", [269, 10, 83, 40]), ("Sache", [360, 10, 80, 40])]
            line = {"id": "p1_l1", "image": "l1.png", "page": "rz/1857_114_0453", "source": "https://example.org/", "label": "L",
                    "a": " ".join(t for t, _ in words), "a_words": [{"text": t, "box": b} for t, b in words],
                    "b": "Beamten dieſe Geſchlechte Suche", "line_box": [6, 8, 442, 44]}
            with open(os.path.join(d, "lines.jsonl"), "w", encoding="utf-8") as f:
                f.write(json.dumps(line, ensure_ascii=False) + "\n")
            with open(os.path.join(d, "cfg.json"), "w", encoding="utf-8") as f:
                json.dump({"name": "German", "dir": "ltr"}, f)
            plain, plain_sizes, plain_out = self.run_build(d, "plain", [], "de", "tesseract", "reference")
            gap, gap_sizes, gap_out = self.run_build(d, "gap", ["--clip-gap"], "de", "tesseract", "reference")
            self.assertEqual(sorted(plain), ["de/t1/p1_l1~0", "de/t1/p1_l1~2", "de/t1/p1_l1~3"])
            self.assertEqual([plain[k]["word"] for k in sorted(plain)],
                             ["de/t1/words/p1_l1_w0.jpg", "de/t1/words/p1_l1_w2.jpg", "de/t1/words/p1_l1_w3.jpg"])
            # "ten" at the line start runs to the line box, "echte" to the word before it (the next one is inside its pad), "Sache" has no room and is kept
            self.assertEqual([gap[k]["word"] for k in sorted(gap)],
                             ["de/t1/words/p1_l1_w0_g.jpg", "de/t1/words/p1_l1_w2_g.jpg", "de/t1/words/p1_l1_w3.jpg"])
            for k in plain:
                self.assertEqual({f: v for f, v in plain[k].items() if f not in ("word", "box")},
                                 {f: v for f, v in gap[k].items() if f not in ("word", "box")})
            # the mark is reading a's box on a plain clip, and the clip's own left and right edges on a widened one
            self.assertEqual([plain[k]["box"] for k in sorted(plain)], [[round(60 / 460, 4), 0.1667, round(50 / 460, 4), 0.6667],
                             [round(269 / 460, 4), 0.1667, round(83 / 460, 4), 0.6667], [round(360 / 460, 4), 0.1667, round(80 / 460, 4), 0.6667]])
            self.assertEqual([gap[k]["box"] for k in sorted(gap)], [[round(6 / 460, 4), 0.1667, round(114 / 460, 4), 0.6667],
                             [round(206 / 460, 4), 0.1667, round(156 / 460, 4), 0.6667], [round(360 / 460, 4), 0.1667, round(80 / 460, 4), 0.6667]])
            self.assertEqual([plain_sizes[k] for k in sorted(plain)], [(50 + 20, 60), (83 + 20, 60), (80 + 20, 60)])
            self.assertEqual([gap_sizes[k] for k in sorted(gap)], [(120 - 6, 60), (352 + 10 - 206, 60), (80 + 20, 60)])
            self.assertIn("2 word clips widened", gap_out)
            self.assertNotIn("widened", plain_out)

    def test_clip_band(self):
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("Pillow not installed")
        with tempfile.TemporaryDirectory() as d:
            Image.new("L", (680, 110), 255).save(os.path.join(d, "l1.png"))
            texts = ["ᏜᏍᏗ", "ᏕᎦᎳᏫᎦᎬᏰᎵ", "ᏗᎪᏪᏢᏍᏆ", "ᏣᎭᎩᏃ", "ᎠᏥᏅ"]
            line = {"id": "p1_l1", "image": "l1.png", "page": "sn1/1828-03-20/ed-1/seq-1", "source": "https://example.org/", "label": "L",
                    "a": " ".join(texts), "a_words": [{"text": t, "box": b} for t, b in zip(texts, TL00132)],
                    "b": "ᏍᏍᏗ ᏕᎦᎳᏫᎦᎬᏰᎵ ᏗᎪᏪᏢᏍᏆ ᏣᎭᎩᏃ ᎠᏥᏅ", "words": [0]}
            with open(os.path.join(d, "lines.jsonl"), "w", encoding="utf-8") as f:
                f.write(json.dumps(line, ensure_ascii=False) + "\n")
            with open(os.path.join(d, "cfg.json"), "w", encoding="utf-8") as f:
                json.dump({"name": "Cherokee", "dir": "ltr"}, f)
            runs = {}
            for name, extra in (("plain", []), ("clip", ["--clip-band"]), ("both", ["--clip-band", "--clip-gap"])):
                out = os.path.join(d, name)
                subprocess.run([sys.executable, os.path.join(os.path.dirname(__file__), "build_tasks.py"), "--lines", os.path.join(d, "lines.jsonl"),
                                "--images", d, "--lang", "chr", "--set", "t1", "--a-is", "loc", "--b-is", "ours",
                                "--language-config", os.path.join(d, "cfg.json"), "--out-dir", out, *extra], check=True, capture_output=True)
                t = json.loads(open(os.path.join(out, "tasks.jsonl"), encoding="utf-8").readline())
                runs[name] = (t, Image.open(os.path.join(out, "clips", t["word"])).size)
            (plain, plain_size), (clip, clip_size) = runs["plain"], runs["clip"]
            self.assertEqual(plain["word"], "chr/t1/words/p1_l1_w0.jpg")
            self.assertEqual(clip["word"], "chr/t1/words/p1_l1_w0_b.jpg")
            self.assertEqual({k: v for k, v in plain.items() if k != "word"}, {k: v for k, v in clip.items() if k != "word"})
            self.assertEqual(plain_size, (83 + 2 * 7, 110))
            self.assertEqual(clip_size, (83 + 2 * 7, 51))
            both, both_size = runs["both"]  # the word after it starts 12 pixels on: the cut clip is also run to that edge
            self.assertEqual(both["word"], "chr/t1/words/p1_l1_w0_b_g.jpg")
            self.assertEqual(both_size, (108 - (13 - 7), 51))


class Context(unittest.TestCase):
    def test_a_line_with_other_words_keeps_its_picture(self):
        self.assertIsNone(line_clip.context_window((0, 90, 300, 130), [50, 100, 100, 20], (5000, 7000)))

    def test_a_one_word_line_is_widened_round_the_word(self):
        """sn83045348 1883-04-25 page 6: the line picture was the word crop again."""
        x0, y0, x1, y1 = line_clip.context_window((990, 1990, 1110, 2040), [1000, 2000, 100, 30], (5000, 7000))
        self.assertEqual((x0, x1), (750, 1350))  # 20 word heights, centred
        self.assertEqual((y0, y1), (1940, 2090))

    def test_stays_on_the_page_and_holds_the_old_picture(self):
        window = line_clip.context_window((0, 0, 130, 45), [10, 5, 110, 30], (5000, 7000))
        self.assertEqual(window, (0, 0, 600, 95))
        self.assertEqual(line_clip.context_window((880, 100, 1000, 150), [890, 110, 100, 30], (1000, 7000))[2], 1000)

    def test_no_wider_window_on_a_small_image(self):
        self.assertIsNone(line_clip.context_window((0, 0, 120, 50), [10, 10, 100, 30], (120, 50)))

    def test_key(self):
        self.assertEqual(line_clip.context_key("cs/s/lines/sn1.x_w7_b.jpg"), "cs/s/lines/sn1.x_w7_b_c.jpg")


if __name__ == "__main__":
    unittest.main()
