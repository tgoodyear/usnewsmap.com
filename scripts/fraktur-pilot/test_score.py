"""The Fraktur pilot's decision rule and its weighted estimates, on made-up calls."""

import argparse
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parent


def load(name):
    spec = importlib.util.spec_from_file_location(f"fraktur_{name}", HERE / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


score = load("score")
# read_pages imports score by its plain name, which other tests may use for another file.
with mock.patch.dict(sys.modules, {"score": score}):
    read_pages = load("read_pages")


def probs(**kw):
    return [kw.get(c, 0.0) for c in score.CLASSES]


def page(stratum, weight, hit, whole=False):
    return {"stratum": stratum, "weight": weight, "hit": hit, "whole": whole, "a": 20 if hit else 10, "b": 10}


class Windows(unittest.TestCase):
    def test_grid_stays_on_the_page(self):
        for size in ((5000, 7000), (1200, 900), (300, 8000)):
            got = score.windows(*size)
            self.assertEqual(len(got), 30)
            for x0, y0, x1, y1 in got:
                self.assertTrue(0 <= x0 < x1 <= size[0] and 0 <= y0 < y1 <= size[1])
                self.assertEqual((x1 - x0, y1 - y0), (min(1000, size[0]), min(1000, size[1])))

    def test_signals(self):
        self.assertEqual([score.call_osd(s) for s in ("Fraktur", "Latin", "Cyrillic", None)],
                         ["black", "roman", None, None])
        self.assertEqual(score.call_typegroup(probs(fraktur=0.3, schwabacher=0.3, antiqua=0.2)), "black")
        self.assertEqual(score.call_typegroup(probs(antiqua=0.4, italic=0.2, fraktur=0.3)), "roman")
        self.assertIsNone(score.call_typegroup(probs(fraktur=0.4, not_a_font=0.6)))
        self.assertIsNone(score.call_typegroup(None))
        self.assertEqual([score.call_readers(*x) for x in ((20, 10), (10, 20), (12, 11), (9, 0), (10, 0))],
                         ["black", "roman", None, None, "black"])

    def test_two_signals_must_agree(self):
        self.assertEqual(score.call_window(("black", "black", "roman")), "black")
        self.assertEqual(score.call_window((None, "roman", "roman")), "roman")
        self.assertIsNone(score.call_window(("black", "roman", None)))


class Pages(unittest.TestCase):
    def test_types(self):
        def call(b, r):
            return score.call_page(["black"] * b + ["roman"] * r + [None] * (30 - b - r))[0]
        self.assertEqual([call(5, 0), call(6, 0), call(8, 2), call(7, 3), call(2, 8), call(0, 20)],
                         ["undecided", "fraktur", "fraktur", "mixed", "latin", "latin"])

    def test_gain_needs_both_measures(self):
        more, less = {"known": 125, "oov": 0.2}, {"known": 100, "oov": 0.4}
        self.assertEqual(score.call_gain(more, less), "gain")
        self.assertEqual(score.call_gain(less, more), "loss")
        self.assertEqual(score.call_gain({**more, "oov": 0.5}, less), "same")
        self.assertEqual(score.call_gain({"known": 124, "oov": 0.2}, less), "same")
        self.assertEqual(score.call_gain({"known": 9, "oov": 0.2}, {"known": 0, "oov": 1.0}), "same")
        self.assertEqual(score.call_gain({"known": 10, "oov": 0.2}, {"known": 0, "oov": None}), "gain")
        # The language model decides where it is given, whatever the word lists say.
        self.assertEqual(score.call_gain(more, less, {"lm_oov": 5.0}, {"lm_oov": 4.0}), "same")
        self.assertEqual(score.call_gain(more, less, {"lm_oov": 3.0}, {"lm_oov": 4.0}), "gain")

    def test_folding(self):
        self.assertEqual(score.words_of("Waſſer über 3 Føroyar", False), ["wasser", "über", "føroyar"])
        self.assertEqual(score.words_of("på ærø įžanga žmonės", True), ["pa", "aero", "izanga", "zmones"])



class Readings(unittest.TestCase):
    def readers(self, status):
        """The readers' calls for a page of two windows where only deu_latf finds words, with deu's exit status."""
        with tempfile.TemporaryDirectory() as tmp:
            ocr, image = Path(tmp) / "ocr" / "p", Path(tmp) / "image"
            ocr.mkdir(parents=True)
            image.mkdir()
            head = "level\tleft\ttop\twidth\theight\tconf\ttext\n"
            words = "".join(f"5\t{10 * i}\t10\t8\t8\t90\tunser\n" for i in range(20))
            for m, code, text in (("deu", status, ""), ("deu_latf", 0, words)):
                (ocr / f"{m}.json").write_text(json.dumps({"status": code, "seconds": 1}), encoding="utf-8")
                if code == 0:
                    (ocr / f"{m}.tsv").write_text(head + text, encoding="utf-8")
            one = {"box": [0, 0, 1000, 1000], "osd": "Fraktur", "typegroup": None}
            (image / "p.json").write_text(json.dumps({"windows": [one, one]}), encoding="utf-8")
            keys = {"doc_id": "p", "sample": "ger", "decade": 1880, "lccn": "a", "stratum": "a", "weight": 1.0,
                    "whole": False}
            return score.page_row(keys, tmp, {"unser"}, {})["windows"]["readers"]

    def test_a_failed_reading_casts_no_vote(self):
        self.assertEqual(self.readers(0), ["black", "black"])
        self.assertEqual(self.readers(1), [None, None])

    def test_report_needs_every_german_qe_record(self):
        rows = [{"doc_id": "p", "sample": "ger", "ok_deu": True, "ok_deu_latf": True},
                {"doc_id": "q", "sample": "ger", "ok_deu": False, "ok_deu_latf": True},
                {"doc_id": "r", "sample": "dan", "ok_dan": True, "ok_frak2021": True}]
        self.assertEqual(score.qe_missing(rows, {}), [("p", "deu"), ("p", "deu_latf")])
        # A reading without words has the field, but no score.
        qe = {("p", "deu"): {"lm_oov": None}, ("p", "deu_latf"): {"oov": 0.2}}
        self.assertEqual(score.qe_missing(rows, qe), [("p", "deu_latf")])

    def test_labels_of_both_formats(self):
        published = Path(__file__).parents[2] / "ocr/fraktur-pilot/results/look.tsv"
        with open(published, encoding="utf-8") as f:
            labels = score.read_labels(f)
        self.assertEqual((labels[1], labels[3], sorted(labels)), ("black", "roman", list(range(1, len(labels) + 1))))
        self.assertEqual(score.read_labels(["1\tblack\n", "\n", "2 no text\n"]), {1: "black", 2: "no text"})


class ReadPages(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def read(self, outcome, timeout=10):
        """run_ocr on one page with a Tesseract that ends with `outcome`: (the error or None, its arguments)."""
        commands = []

        def run(command, **_):
            commands.append(command)
            if outcome == "timeout":
                raise subprocess.TimeoutExpired(command, timeout)
            return subprocess.CompletedProcess(command, outcome, "", "Failed loading language" if outcome else "")

        a = argparse.Namespace(out=self.tmp, scans="/scans", tessdata="/models", timeout=timeout)
        page = {"doc_id": "p", "scan_path": "p.jp2"}
        with mock.patch.object(read_pages, "decode"), mock.patch.object(read_pages.subprocess, "run", run), \
                mock.patch.object(read_pages.time, "time", side_effect=[0, timeout]):
            try:
                read_pages.run_ocr((page, "Fraktur", a))
            except RuntimeError as e:
                return str(e), commands
        return None, commands

    def test_a_failed_reading_is_reported_and_tried_again(self):
        error, _ = self.read(1)
        self.assertIn("p Fraktur: 1 Failed loading language", error)
        meta = json.loads((self.tmp / "ocr/p/Fraktur.json").read_text())
        self.assertEqual((meta["status"], meta["stderr"]), (1, "Failed loading language"))
        error, commands = self.read(0)
        self.assertEqual((error, len(commands)), (None, 1))
        self.assertEqual(self.read(0), (None, []), "a good reading is kept")

    def test_a_timeout_is_reported_until_a_longer_one_is_given(self):
        self.assertIn("timeout", self.read("timeout")[0])
        error, commands = self.read(0)
        self.assertIn("passed 10 s in an earlier run", error)
        self.assertEqual(commands, [])
        self.assertEqual(self.read(0, timeout=20)[0], None)

    def test_a_folder_with_only_models_still_gives_text_and_tsv(self):
        _, [command] = self.read(0)
        # Nothing after the folder may be a config file, because the folder may have none.
        self.assertEqual(command[command.index("/models") + 1:],
                         ["-c", "tessedit_create_txt=1", "-c", "tessedit_create_tsv=1"])

    def test_models_are_looked_for_where_tessdata_best_has_them(self):
        (self.tmp / "script").mkdir()
        for name in ("dan", "script/Fraktur"):
            (self.tmp / f"{name}.traineddata").touch()
        self.assertEqual(read_pages.missing_models(self.tmp, ["dan", "Fraktur", "dan"]), [])
        self.assertEqual(read_pages.missing_models(self.tmp, ["osd"]), ["osd.traineddata"])
        _, commands = self.read(0)
        self.assertEqual(commands[0][commands[0].index("-l") + 1], "script/Fraktur")


class Estimates(unittest.TestCase):
    def test_interval(self):
        # Clopper-Pearson for 8 of 10 and for none of 20, from standard tables.
        lo, hi = score.share_interval(0.8, 10)
        self.assertAlmostEqual(lo, 0.4439, 3)
        self.assertAlmostEqual(hi, 0.9748, 3)
        lo, hi = score.share_interval(0.0, 20)
        self.assertEqual(lo, 0.0)
        self.assertAlmostEqual(hi, 0.1684, 3)
        self.assertEqual(score.share_interval(1.0, 20)[1], 1.0)

    def test_weighted_share(self):
        rows = [page("a", 9.0, True)] + [page("b", 1.0, False)] * 3
        got = score.share(rows, lambda r: r["hit"])
        self.assertEqual((got["pages"], got["hits"], got["share"]), (4, 1, 0.75))
        self.assertAlmostEqual(got["n_eff"], 144 / 84, 1)

    def test_bootstrap(self):
        rows = [page("a", 5.0, i % 2 == 0) for i in range(40)]
        got = score.bootstrap(rows, score.total_ratio("a", "b"))
        self.assertEqual(got["value"], 1.5)
        self.assertTrue(1.2 < got["low"] < 1.5 < got["high"] < 1.8)
        self.assertEqual(got, score.bootstrap(rows, score.total_ratio("a", "b")))
        whole = [page("a", 1.0, i % 2 == 0, whole=True) for i in range(4)]
        got = score.bootstrap(whole, score.total_ratio("a", "b"))
        self.assertEqual(got["low"], got["high"])

    def test_pilot_weights_add_up_to_the_frame(self):
        pages = score.load_pages(HERE.parents[1] / "ocr" / "fraktur-pilot")
        total = {}
        for p in pages:
            total[p["sample"]] = total.get(p["sample"], 0) + p["weight"]
        self.assertEqual(sorted(total), sorted(score.READERS))
        self.assertGreater(total["ger"], 40_000)


if __name__ == "__main__":
    unittest.main()
