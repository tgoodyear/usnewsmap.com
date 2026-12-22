import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import vote  # noqa: E402


class Fold(unittest.TestCase):
    def test_strips_edge_punctuation_and_symbols_keeps_case(self):
        self.assertEqual(vote.fold("„Smith,"), "Smith")
        self.assertEqual(vote.fold("$5.00"), "5.00")
        self.assertEqual(vote.fold("O'Brien"), "O'Brien")

    def test_nfc(self):
        self.assertEqual(vote.fold("été"), "été")

    def test_reading_joins_tokens_and_hyphen(self):
        self.assertEqual(vote.fold_reading("  Smith,  Jones. "), "Smith Jones")
        self.assertEqual(vote.fold_reading("con-\ntinued"), "continued")
        self.assertEqual(vote.fold_reading("...") , "")


class Choose(unittest.TestCase):
    def test_s3_majority(self):
        self.assertEqual(vote.choose("S3", "tbe", "the", "the"), "the")
        self.assertEqual(vote.choose("S3", "the", "tne", "the"), "the")
        self.assertEqual(vote.choose("S3", "tbe", "tne", "thc"), "tbe")
        self.assertEqual(vote.choose("S3", "tbe", "the", None), "tbe")

    def test_s5_falls_back_to_q(self):
        self.assertEqual(vote.choose("S5", "tbe", "tne", "the"), "the")
        self.assertEqual(vote.choose("S5", "tbe", "tne", None), "tbe")

    def test_s5_keeps_t_when_t_and_l_agree(self):
        self.assertEqual(vote.choose("S5", "the", "the", "tbe"), "the")

    def test_s4_nearest_tie_gives_t(self):
        self.assertEqual(vote.choose("S4", "abc", "xyz", "xyc"), "xyz")
        self.assertEqual(vote.choose("S4", "ab", "ac", "ad"), "ab")
        self.assertEqual(vote.choose("S4", "ab", "ac", None), "ab")

    def test_s2_without_q_is_none(self):
        self.assertIsNone(vote.choose("S2", "a", "b", None))

    def test_ensemble_never_invents_beyond_q(self):
        for t, l, q in (("a", "b", "c"), ("a", "b", "a"), ("a", "b", "b"), ("a", "b", None)):
            for rule in ("S3", "S4", "S5"):
                self.assertIn(vote.choose(rule, t, l, q), {t, l, q})


class Score(unittest.TestCase):
    def rows(self):
        return [
            {"id": "w1", "page": "p1", "truth": "the", "ours": "tbe", "other": "the"},   # Q fixes
            {"id": "w2", "page": "p1", "truth": "and", "ours": "and", "other": "aud"},   # Q keeps
            {"id": "w3", "page": "p2", "truth": "was", "ours": "was", "other": "wus"},   # Q breaks
            {"id": "w4", "page": "p2", "truth": "for", "ours": "tor", "other": "fur"},   # neither
        ]

    def qwen(self):
        return {"w1": "the", "w2": "and", "w3": "wus", "w4": None}

    def test_counts(self):
        recs = vote.words(self.rows(), self.qwen())
        s = vote.summary(recs, 2611, 50)
        self.assertEqual(s["words"], 4)
        self.assertEqual(s["no_q"], 1)
        self.assertEqual(s["accuracy"]["S0"], 0.5)
        self.assertEqual(s["accuracy"]["S3"], 0.5)
        self.assertEqual(s["primary"]["fixed"], 1)
        self.assertEqual(s["primary"]["broken"], 1)
        self.assertEqual(s["primary"]["S3_minus_S0"], 0.0)

    def test_q_matched_neither(self):
        recs = vote.words(self.rows(), {"w1": "thc"})
        self.assertEqual(sum(r["q_neither"] for r in recs), 1)

    def test_bootstrap_bounds_ordered(self):
        recs = vote.words(self.rows(), self.qwen())
        lo, hi = vote.boot_diff(recs, "S3", "S0", 2611, 200)
        self.assertLessEqual(lo, hi)
        self.assertIsNotNone(vote.boot_diff(recs, "S3", "S0", 2611, 1))
        self.assertIsNone(vote.boot_diff([], "S3", "S0", 2611, 10))

    def test_decision(self):
        self.assertEqual(vote.decision({"S3_minus_S0": 0.03, "ci95": [0.01, 0.05]}), "S3 goes to a canary plan")
        self.assertEqual(vote.decision({"S3_minus_S0": 0.03, "ci95": [-0.01, 0.05]}), "no change")
        self.assertEqual(vote.decision({"S3_minus_S0": 0.01, "ci95": [0.005, 0.02]}), "no change")
        self.assertEqual(vote.decision({"S3_minus_S0": None, "ci95": None}), "no data")

    def test_exact_threshold_gain_passes(self):
        # S0 right on 280 of 500 words, S3 on 290: a gain of exactly 0.02.
        recs = [{"page": i % 50, "S0": i < 280, "S3": i < 290, "S1": False, "S2": False} for i in range(500)]
        self.assertEqual(vote.gain(recs, "S3", "S0"), 0.02)
        self.assertEqual(vote.decision({"S3_minus_S0": vote.gain(recs, "S3", "S0"), "ci95": [0.02, 0.02]}),
                         "S3 goes to a canary plan")

    def test_qwen_loader(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "q.jsonl")
            with open(p, "w", encoding="utf-8") as f:
                for r in ({"id": "a", "kind": "word", "text": "the,", "status": "ok"},
                          {"id": "a", "kind": "line", "text": "whole line"},
                          {"id": "b", "kind": "word", "text": "x", "status": "failed"},
                          {"id": "c", "kind": "word", "text": "  "}):
                    f.write(json.dumps(r) + "\n")
            q = vote.load_qwen(p)
        self.assertEqual(q, {"a": "the", "b": None, "c": None})

    def test_main_filters_and_writes(self):
        with tempfile.TemporaryDirectory() as d:
            t, q, o, x = (os.path.join(d, n) for n in ("t.jsonl", "q.jsonl", "o.json", "x.txt"))
            with open(t, "w", encoding="utf-8") as f:
                for r in self.rows():
                    f.write(json.dumps(dict(r, lang="en-read", set="tess-loc-v1")) + "\n")
                f.write(json.dumps({"id": "z", "lang": "sr", "set": "s", "page": "p9",
                                    "truth": "x", "ours": "x", "other": "y"}) + "\n")
            with open(q, "w", encoding="utf-8") as f:
                f.write(json.dumps({"id": "w1", "kind": "word", "text": "the"}) + "\n")
            with open(x, "w", encoding="utf-8") as f:
                f.write("w4\n")
            vote.main(["--truth", t, "--qwen", q, "--out", o, "--lang", "en-read",
                       "--exclude", x, "--draws", "20"])
            with open(o, encoding="utf-8") as f:
                s = json.load(f)
        self.assertEqual(s["words"], 3)
        self.assertEqual(s["inputs"]["lang"], ["en-read"])
        self.assertIn(s["decision"], ("no change", "S3 goes to a canary plan"))


if __name__ == "__main__":
    unittest.main()
