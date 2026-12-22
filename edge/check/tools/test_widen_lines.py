"""Tests for widen_lines.py: python3 -m unittest discover -s edge/check/tools."""
import argparse
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import random
import sys
import tempfile
import unittest
import unittest.mock

sys.path.insert(0, os.path.dirname(__file__))
import recompute_marks as rm  # noqa: E402
import widen_lines as wl  # noqa: E402

HAVE_NUMPY = importlib.util.find_spec("numpy") and importlib.util.find_spec("PIL")
TASK = "cs/s/sn1_1883-04-25_ed-1_seq-6~7"


@unittest.skipUnless(HAVE_NUMPY, "needs numpy and Pillow")
class Cut(unittest.TestCase):
    def test_finds_the_picture_and_moves_the_box(self):
        from PIL import Image, ImageDraw
        rng = random.Random(1)
        page = Image.new("L", (1400, 900), 230)
        draw = ImageDraw.Draw(page)
        for _ in range(3000):
            x, y = rng.randrange(1400), rng.randrange(900)
            draw.rectangle([x, y, x + rng.randrange(2, 14), y + rng.randrange(2, 14)], fill=rng.randrange(20, 220))
        word, crop = [903, 401, 90, 30], (888, 391, 1008, 441)
        with tempfile.TemporaryDirectory() as d:
            page.save(os.path.join(d, "page.png"))
            with open(os.path.join(d, "bad.jp2"), "wb") as f:  # a copy that can't be read doesn't stop the search
                f.write(b"not a picture")
            key = "cs/s/lines/sn1_w7.jpg"
            os.makedirs(os.path.join(d, "old/cs/s/lines"))
            page.crop(crop).save(os.path.join(d, "old", key), quality=95)
            box = [(word[0] - crop[0]) / 120, (word[1] - crop[1]) / 50, word[2] / 120, word[3] / 50]
            rows = [{"id": TASK, "line": key, "box": box, "scans": [os.path.join(d, "bad.jp2"), os.path.join(d, "page.png")]},
                    {"id": "cs/s/wide~1", "line": key, "box": [0, 0, 0.2, 1], "scans": []},
                    {"id": "cs/s/none~1", "line": key, "box": box, "scans": []},
                    {"id": "cs/s/noclip~1", "line": "cs/s/lines/gone.jpg", "box": box, "scans": [os.path.join(d, "page.png")]}]
            with open(os.path.join(d, "rows.jsonl"), "w") as f:
                f.writelines(json.dumps(r) + "\n" for r in rows)
            out = os.path.join(d, "out")
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(wl.main(["cut", "--rows", os.path.join(d, "rows.jsonl"), "--clips", os.path.join(d, "old"), "--out-dir", out]), 0)
            [p] = [json.loads(l) for l in open(os.path.join(out, "patches.jsonl"))]
            self.assertEqual(p["line"], f"cs/s/lines/sn1_1883-04-25_ed-1_seq-6_w7_{p['sha256'][:12]}_c.jpg")
            with Image.open(os.path.join(out, "clips", p["line"])) as img:
                w, h = img.size
            self.assertGreaterEqual(w, 598)  # 20 word heights
            self.assertGreaterEqual(h, 148)  # the word and two heights on each side
            x0, y0 = int(903 + 45 - w / 2), int(401 - 60)
            self.assertAlmostEqual(p["box"][0] * w + x0, 903, delta=2)
            self.assertAlmostEqual(p["box"][1] * h + y0, 401, delta=2)
            self.assertAlmostEqual(p["box"][2] * w, 90, delta=1)
            left = json.load(open(os.path.join(out, "report.json")))["left_tasks"]
            self.assertEqual({k: v["reason"] for k, v in left.items()}, {"cs/s/wide~1": "shows enough already", "cs/s/none~1": "no page scan",
                                                                               "cs/s/noclip~1": "line picture can't be read (FileNotFoundError)"})
            os.remove(os.path.join(d, "rows.jsonl"))  # a failed cut leaves no patches from the run before
            with self.assertRaises(FileNotFoundError), contextlib.redirect_stdout(io.StringIO()):
                wl.main(["cut", "--rows", os.path.join(d, "rows.jsonl"), "--clips", os.path.join(d, "old"), "--out-dir", out])
            self.assertEqual(sorted(os.listdir(out)), ["clips"])

    def test_the_best_match_wins_and_two_equal_ones_are_left_alone(self):
        import numpy as np
        from PIL import Image
        rng = np.random.default_rng(3)
        pixels = rng.integers(0, 255, (400, 600)).astype(np.uint8)
        clip = pixels[250:300, 400:520].copy()
        near = np.clip(clip + rng.normal(0, 12, clip.shape), 0, 255).astype(np.uint8)
        pixels[40:90, 40:160] = near  # a close copy, above MIN_SCORE
        (x, y), best, other = wl.Page(Image.fromarray(pixels)).find(clip.astype(np.float32))
        self.assertEqual((x, y), (400, 250))
        self.assertGreater(best, other)
        self.assertGreaterEqual(other, wl.MIN_SCORE)
        img, reason, _ = wl.widen(wl.Page(Image.fromarray(pixels)), Image.fromarray(clip), {"box": [0.1, 0.2, 0.8, 0.6]})
        self.assertEqual((img, reason), (None, "found in more than one place"))

    def test_a_second_match_that_differs_only_in_coarse_brightness_is_found(self):
        """Small brightness steps, one for each 4x4 block, barely change the match at full size but spoil it on a smaller copy."""
        import numpy as np
        from PIL import Image
        rng = np.random.default_rng(5)
        noise = rng.integers(-40, 41, (32, 48)).astype(float)
        noise -= np.kron(noise.reshape(8, 4, 12, 4).mean(axis=(1, 3)), np.ones((4, 4)))  # every block has the same average
        clip = (128 + noise).round().astype(np.uint8)
        second = (128 + noise + np.kron(rng.choice([-6, 6], (8, 12)), np.ones((4, 4)))).round().astype(np.uint8)
        pixels = rng.integers(0, 255, (300, 400)).astype(np.uint8)
        pixels[40:72, 60:108] = clip
        pixels[200:232, 300:348] = second
        page = wl.Page(Image.fromarray(pixels))
        place, best, other = page.find(clip)
        self.assertEqual((place, round(best, 4)), ((60, 40), 1.0))
        self.assertAlmostEqual(other, np.corrcoef(clip.ravel(), second.ravel())[0, 1], places=5)
        self.assertGreaterEqual(other, wl.MIN_SCORE)
        self.assertEqual(wl.widen(page, Image.fromarray(clip), {"box": [0.1, 0.2, 0.8, 0.6]})[1], "found in more than one place")

    def test_every_place_is_scored_as_a_plain_correlation(self):
        import numpy as np
        rng = np.random.default_rng(6)
        page, clip = rng.integers(0, 256, (45, 61)).astype(float) - 128, rng.integers(0, 256, (17, 20)).astype(float) - 128
        page[:20, :25] = 100  # a flat corner scores 0
        want = [[np.corrcoef(page[y:y + 17, x:x + 20].ravel(), clip.ravel())[0, 1] if np.ptp(page[y:y + 17, x:x + 20]) else 0.0
                 for x in range(42)] for y in range(29)]
        np.testing.assert_allclose(wl.correlations(page, clip), want, atol=1e-9)

    def test_matches_on_both_sides_of_a_band_edge_are_found(self):
        import numpy as np
        from PIL import Image
        rng = np.random.default_rng(7)
        pixels = rng.integers(0, 255, (wl.BAND + 200, 300)).astype(np.uint8)
        clip = rng.integers(0, 255, (40, 60)).astype(np.uint8)
        pixels[wl.BAND - 1:wl.BAND + 39, 20:80] = clip
        pixels[wl.BAND + 100:wl.BAND + 140, 200:260] = clip
        place, best, other = wl.Page(Image.fromarray(pixels)).find(clip)
        self.assertEqual((place, round(best, 5), round(other, 5)), ((20, wl.BAND - 1), 1.0, 1.0))

    def test_a_blank_picture_is_not_searched_for(self):
        import numpy as np
        from PIL import Image
        page = wl.Page(Image.new("L", (600, 400), 255))
        with unittest.mock.patch.object(wl, "correlations", side_effect=AssertionError("searched")):
            self.assertEqual(page.find(np.full((48, 120), 255, dtype=np.uint8)), ((0, 0), 0.0, 0.0))

    def test_a_picture_from_another_page_is_not_found(self):
        import numpy as np
        from PIL import Image
        rng = np.random.default_rng(2)
        page = wl.Page(Image.fromarray(rng.integers(0, 255, (400, 600), dtype=np.uint8)))
        other = Image.fromarray(rng.integers(0, 255, (50, 120), dtype=np.uint8))
        img, reason, score = wl.widen(page, other, {"box": [0.1, 0.2, 0.8, 0.6]})
        self.assertIsNone(img)
        self.assertEqual(reason, "not found on the scan")
        self.assertLess(score, wl.MIN_SCORE)


class FakeSite:
    def __init__(self, bodies: dict, stale=()):
        self.bodies, self.stale, self.clips, self.posts = bodies, stale, {}, 0

    def dump_records(self, texts=None):
        if texts is not None:
            texts.update({i: json.dumps(b) for i, b in self.bodies.items()})
        return [{"id": i, "lang": "cs", "set": "s", **b} for i, b in self.bodies.items()]

    def put_clip(self, key, data):
        self.clips[key] = data

    def post_tasks(self, lines):
        self.posts += 1
        for l in lines:
            t = json.loads(l)
            assert t.pop("if_body") == json.dumps(self.bodies[t["id"]])
            if t["id"] not in self.stale:
                self.bodies[t["id"]] = {k: v for k, v in t.items() if k not in ("id", "lang", "set")}
        return {"tasks": len(lines) - len(self.stale), "stale": list(self.stale)}


class Load(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.d = tmp.name
        self.body = {"line": "cs/s/lines/a.jpg", "word": "cs/s/words/a.jpg", "box": [0.1, 0.2, 1, 0.6], "a": "vi", "b": "vá", "private": {"a_is": "loc"}}
        self.other = {"line": "cs/s/lines/b.jpg", "box": [0, 0, 0.1, 1], "a": "x", "b": "y"}
        key = "cs/s/lines/a_c.jpg"
        os.makedirs(os.path.join(self.d, "clips/cs/s/lines"))
        with open(os.path.join(self.d, "clips", key), "wb") as f:
            f.write(b"jpeg")
        patch = {"id": TASK, "old_line": self.body["line"], "old_box": [0.1, 0.2, 1.0, 0.6], "line": key, "box": [0.4, 0.4, 0.2, 0.2],
                 "sha256": hashlib.sha256(b"jpeg").hexdigest()}
        with open(os.path.join(self.d, "patches.jsonl"), "w") as f:
            f.write(json.dumps(patch) + "\n")

    def run_load(self, site, yes=True):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return wl.load(argparse.Namespace(out_dir=self.d, yes=yes), site)

    def test_changes_only_line_and_box(self):
        site = FakeSite({TASK: dict(self.body), "cs/s/o~1": dict(self.other)})
        self.assertEqual(self.run_load(site), 0)
        self.assertEqual(site.bodies, {TASK: {**self.body, "line": "cs/s/lines/a_c.jpg", "box": [0.4, 0.4, 0.2, 0.2]}, "cs/s/o~1": self.other})
        self.assertEqual(list(site.bodies[TASK]), list(self.body))
        self.assertEqual(site.clips, {"cs/s/lines/a_c.jpg": b"jpeg"})

    def test_without_yes_nothing_is_sent(self):
        site = FakeSite({TASK: dict(self.body)})
        self.assertEqual(self.run_load(site, yes=False), 0)
        self.assertEqual((site.clips, site.posts, site.bodies), ({}, 0, {TASK: self.body}))

    def test_refuses_another_picture_or_box_before_sending(self):
        for change in ({"line": "cs/s/lines/z.jpg"}, {"box": [0.1, 0.2, 0.9, 0.6]}):
            site = FakeSite({TASK: {**self.body, **change}})
            with self.assertRaises(rm.Refused):
                self.run_load(site)
            self.assertEqual((site.clips, site.posts), ({}, 0))

    def test_a_load_that_stopped_part_way_can_be_run_again(self):
        done = {**self.body, "line": "cs/s/lines/a_c.jpg", "box": [0.4, 0.4, 0.2, 0.2]}
        site = FakeSite({TASK: dict(done)})
        self.assertEqual(self.run_load(site), 0)
        self.assertEqual((site.clips, site.posts, site.bodies), ({}, 0, {TASK: done}))

    def test_a_body_changed_meanwhile_is_reported(self):
        self.assertEqual(self.run_load(FakeSite({TASK: dict(self.body)}, stale=(TASK,))), 1)


if __name__ == "__main__":
    unittest.main()
