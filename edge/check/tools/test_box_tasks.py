"""Tests for box_tasks.py. Run: python3 tools/test_box_tasks.py"""
import importlib.util
import json
import os
import sys
import tempfile
import unittest
import unittest.mock

sys.path.insert(0, os.path.dirname(__file__))
import box_tasks as bt  # noqa: E402

HAVE_NUMPY = importlib.util.find_spec("numpy") and importlib.util.find_spec("PIL")
if HAVE_NUMPY:
    import numpy as np
    from PIL import Image, ImageDraw


def page(lines=8, tilt=0, headline=False, gap=40):
    """A picture of printed lines made of letter-sized bars: two groups of words with a wide gap in the middle."""
    im = Image.new("L", (900, 60 + lines * 40 + (120 if headline else 0)), 235)
    d = ImageDraw.Draw(im)
    top = 20
    if headline:
        d.rectangle((60, 20, 840, 110), fill=20)
        top = 140
    boxes = []
    for i in range(lines):
        y = top + i * 40
        for x0, n in ((40, 12), (460 + gap, 12)):
            for k in range(n):
                x = x0 + k * 30
                d.rectangle((x, y + round(tilt * x), x + 25, y + 20 + round(tilt * x)), fill=20)
        boxes.append((y, y + 20))
    return im, boxes


@unittest.skipUnless(HAVE_NUMPY, "needs numpy and Pillow")
class Strips(unittest.TestCase):
    def test_two_strips_on_different_lines_each_inside_its_picture(self):
        im, lines = page()
        got = bt.strips(np.asarray(im), "s", "r", 2)
        self.assertEqual(len(got), 2)
        rows = []
        for fo, cr in got:
            self.assertTrue(cr[0] <= fo[0] < fo[2] <= cr[2] and cr[1] <= fo[1] < fo[3] <= cr[3])
            inside = [i for i, (a, b) in enumerate(lines) if fo[1] <= a and b <= fo[3]]
            self.assertEqual(len(inside), 1, "one whole line")
            rows += inside
            self.assertTrue(fo[2] <= 500 or fo[0] >= 400, "split in the gap, through no word")
        self.assertEqual(len(set(rows)), 2)

    def test_the_same_seed_gives_the_same_strips_and_another_seed_others(self):
        grey = np.asarray(page(lines=20)[0])
        self.assertEqual(bt.strips(grey, "s", "r", 2), bt.strips(grey, "s", "r", 2))
        self.assertGreater(len({str(bt.strips(grey, str(k), "r", 2)) for k in range(6)}), 1)

    def test_a_headline_is_never_a_strip(self):
        grey = np.asarray(page(headline=True)[0])
        for seed in range(20):
            for fo, _ in bt.strips(grey, str(seed), "r", 2):
                self.assertGreater(fo[1], 115)

    def test_a_tilted_line_is_still_whole(self):
        im, lines = page(tilt=0.01)
        got = bt.strips(np.asarray(im), "s", "r", 2)
        self.assertTrue(got)
        for fo, _ in got:
            mid = (fo[0] + fo[2]) / 2
            self.assertEqual(sum(fo[1] <= a + 0.01 * mid and b + 0.01 * mid <= fo[3] for a, b in lines), 1)

    def test_a_printed_rule_is_never_a_strip_and_a_column_rule_ends_the_line(self):
        im, _ = page()
        d = ImageDraw.Draw(im)
        d.rectangle((20, 100, 880, 121), fill=20)  # over the third line
        d.rectangle((868, 0, 870, im.height), fill=20)
        d.rectangle((880, 0, 895, im.height), fill=235)
        for y in range(20, 340, 40):
            d.rectangle((882, y, 895, y + 20), fill=20)  # the next column's first letters
        for seed in range(20):
            for fo, _ in bt.strips(np.asarray(im), str(seed), "r", 2):
                self.assertFalse(fo[1] <= 100 and fo[3] >= 121)
                self.assertLess(fo[2], 880)

    def test_a_strip_never_reaches_the_word_across_the_split(self):
        # word gaps from 6 px on a 20 px line, the narrowest the split takes, where the padding is as wide as half the gap
        for wide in (6, 7, 8, 9):
            grey = np.full((60, 420), 235, np.uint8)
            for k in range(9):
                grey[20:40, 200 - 20 * k - 17:200 - 20 * k] = 20
                grey[20:40, 200 + wide + 20 * k:200 + wide + 20 * k + 17] = 20
            for side in (False, True):
                with unittest.mock.patch.object(bt, "text_lines", side_effect=[[], [(20, 40)]] if side else [[(20, 40)], []]):
                    (x0, _, x1, _), _ = bt.strips(grey, "s", "r", 1)[0]
                cols = np.flatnonzero(grey[30, x0:x1] < 100) + x0
                self.assertTrue((cols >= 200 + wide).all() if side else (cols < 200).all(), (wide, side, x0, x1))

    def test_blank_and_solid_pictures_give_nothing(self):
        self.assertEqual(bt.strips(np.full((200, 300), 235, np.uint8), "s", "r", 2), [])
        self.assertEqual(bt.strips(np.zeros((200, 300), np.uint8), "s", "r", 2), [])


@unittest.skipUnless(HAVE_NUMPY, "needs numpy and Pillow")
class Files(unittest.TestCase):
    def test_a_repeated_region_id_is_refused(self):
        with tempfile.TemporaryDirectory() as d:
            with open(f"{d}/regions.jsonl", "w") as f:
                for p in ("p1", "p2"):
                    f.write(json.dumps({"region_id": "r1", "page_id": p, "image_path": "x.png"}) + "\n")
            with self.assertRaises(SystemExit) as e:
                bt.main(["--regions", f"{d}/regions.jsonl", "--root", d, "--set", "t", "--seed", "s", "--pages", "1", "--language-config", "none", "--out-dir", f"{d}/out"])
            self.assertIn("r1", str(e.exception))

    def test_the_files_load_sh_takes(self):
        with tempfile.TemporaryDirectory() as d:
            rows = []
            for k in range(5):
                page()[0].save(f"{d}/p{k}.png")
                rows.append({"region_id": f"r{k}", "page_id": f"page{k}", "image_path": f"p{k}.png", "source": "https://example.test/"})
            rows.append({"region_id": "gone", "page_id": "gone", "image_path": "gone.png"})
            with open(f"{d}/regions.jsonl", "w") as f:
                f.write("\n".join(map(json.dumps, rows)))
            with open(f"{d}/lang.json", "w") as f:
                json.dump({"name": "Word boxes"}, f)
            args = ["--regions", f"{d}/regions.jsonl", "--root", d, "--set", "t-v1", "--seed", "s", "--language-config", f"{d}/lang.json", "--out-dir"]
            bt.main(args + [f"{d}/out", "--pages", "9"])
            with open(f"{d}/out/tasks.jsonl") as f:
                tasks = [json.loads(x) for x in f]
            self.assertEqual(len(tasks), 10)
            self.assertEqual(len({t["id"] for t in tasks}), 10)
            for t in tasks:
                self.assertEqual(t["kind"], "boxes")
                self.assertTrue(all(0 <= v <= 1 for v in t["focus"]))
                x0, y0, x1, y1 = t["private"]["crop_px"]
                with Image.open(os.path.join(d, "out", "clips", t["crop"])) as im:
                    self.assertEqual(im.size, (x1 - x0, y1 - y0))
                self.assertNotIn(t["private"]["page_id"], json.dumps({k: v for k, v in t.items() if k != "private"}))
            with open(f"{d}/out/report.json") as f:
                self.assertEqual(json.load(f)["no_picture"], ["gone"])
            bt.main(args + [f"{d}/few", "--pages", "2"])
            with open(f"{d}/few/report.json") as f:
                self.assertEqual(json.load(f)["pages"], 2)


if __name__ == "__main__":
    unittest.main()
