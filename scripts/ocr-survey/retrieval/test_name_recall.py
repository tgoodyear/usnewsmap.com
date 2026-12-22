import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import name_recall as nr  # noqa: E402


class Rules(unittest.TestCase):
    def test_tokens_join_line_end_hyphens_and_lower(self):
        self.assertEqual(nr.tokens("Phila-\ndelphia, PA."), ["philadelphia", "pa"])

    def test_name_terms_skip_first_word_sentence_starts_and_stop_words(self):
        t = "Yesterday Mr. Smith met John Brown. Then Mary went to The Hague on Monday with ACME and Co."
        self.assertEqual(nr.name_terms(t), ["smith", "john", "brown", "mary", "hague"])
        self.assertEqual(nr.name_terms("and J. Brown met Dr. Hale. Bates left"), ["brown", "hale"])

    def test_name_terms_strip_quotes_and_need_three_letters(self):
        self.assertEqual(nr.name_terms('said "Jones," and Ed left'), ["jones"])

    def test_pairs_need_adjacent_names_without_punctuation(self):
        self.assertEqual(nr.name_pairs("and John Brown, Mary Smith left"), [("john", "brown"), ("mary", "smith")])
        self.assertEqual(nr.name_pairs("and Brown. Mary left"), [])

    def test_hyphen_joins_letters_only(self):
        self.assertEqual(nr.tokens("born 1862-\n1863 in Bos-\nton"), ["born", "1862", "1863", "in", "boston"])

    def test_fold_matches_search_analyzer(self):
        self.assertEqual(nr.tokens("García Æsop Straße"), ["garcia", "aesop", "strasse"])
        self.assertEqual(nr.name_terms("met García"), ["garcia"])
        self.assertEqual(nr.page_counts("met García", "met Garcia")["name"], [1, 1])

    def test_pairs_reject_punctuation_before_second_word(self):
        self.assertEqual(nr.name_pairs("and John (Brown) left"), [])
        self.assertEqual(nr.name_pairs('and John "Brown" left'), [])

    def test_interval_skips_empty_draws_and_small_draw_counts_stay_ordered(self):
        rows = [{"k": [0, 0]}, {"k": [2, 1]}, {"k": [2, 2]}]
        lo, hi = nr.interval(rows, "k", "s", 20)
        self.assertLessEqual(lo, hi)
        self.assertIsNone(nr.interval([{"k": [0, 0]}], "k", "s", 20))
        self.assertEqual(nr.interval(rows, "k", "s", 1)[0], nr.interval(rows, "k", "s", 1)[1])

    def test_crlf_hyphen_joins(self):
        self.assertEqual(nr.page_counts("met Philadelphia", "Phila-\r\ndelphia")["name"], [1, 1])

    def test_closing_quote_keeps_sentence_end(self):
        self.assertEqual(nr.name_terms('and "Brown." Yesterday left'), ["brown"])
        self.assertEqual(nr.name_terms('and "Mr." Smith left'), ["smith"])

    def test_pairs_ignore_punctuation_outside_the_pair(self):
        self.assertEqual(nr.name_pairs("and [John Brown] left"), [("john", "brown")])

    def test_articles_stay_apart(self):
        c = nr.page_counts(["and John", "and Brown left"], "John and Brown")
        self.assertEqual((c["name"], c["full_name"]), ([2, 2], [0, 0]))

    def test_years_in_range(self):
        self.assertEqual(nr.years("born 1699, wed 1850 and died 1930 or 1929"), ["1850", "1929"])

    def test_within_one(self):
        for a, b in [("smith", "smith"), ("smith", "smyth"), ("smith", "smth"), ("smith", "smiths")]:
            self.assertTrue(nr.within_one(a, b), (a, b))
        for a, b in [("smith", "smiht"), ("smith", "sm"), ("smith", "jones")]:
            self.assertFalse(nr.within_one(a, b), (a, b))


class Scoring(unittest.TestCase):
    def test_page_counts(self):
        truth = "Today John Brown of Boston wrote in 1862."
        c = nr.page_counts(truth, "to-day John Browne of Bos-\nton wrote in 1802")
        self.assertEqual(c["name"], [3, 2])
        self.assertEqual(c["name_fuzzy"], [3, 3])
        self.assertEqual(c["full_name"], [1, 0])
        self.assertEqual(c["year"], [1, 0])

    def test_cli_scores_only_shared_pages_and_is_reproducible(self):
        d = tempfile.mkdtemp()
        def w(name, rows):
            p = os.path.join(d, name)
            with open(p, "w") as f:
                f.write("".join(json.dumps(r) + "\n" for r in rows))
            return p
        truth = w("t.jsonl", [{"page": "a", "text": "and John Brown"}, {"page": "b", "text": "met Mary Smith"}])
        rd = w("r.jsonl", [{"page": "a", "text": "and John Brown"}])
        out1, out2 = os.path.join(d, "o1.json"), os.path.join(d, "o2.json")
        for out in (out1, out2):
            self.assertEqual(nr.main(["--truth", truth, "--reading", f"L={rd}", "--out", out, "--draws", "50"]), 0)
        r1 = json.load(open(out1))
        self.assertEqual(r1, json.load(open(out2)))
        s = r1["scores"]["L"]
        self.assertEqual((s["pages"], s["truth_pages_missing"]), (1, 1))
        self.assertEqual(s["full_name"]["recall"], 1.0)
        self.assertEqual(s["name"]["ci95"], [1.0, 1.0])

    def test_label_sample(self):
        d = tempfile.mkdtemp()
        t = os.path.join(d, "t.jsonl")
        with open(t, "w") as f:
            f.write(json.dumps({"page": "a", "text": "and John Brown met Mary Smith"}) + "\n")
        out = os.path.join(d, "s.tsv")
        nr.main(["--truth", t, "--label-sample", "3", "--out", out])
        lines = open(out).read().splitlines()
        self.assertEqual(lines[0], "page\tindex\tterm\tis_name")
        self.assertEqual(len(lines), 4)


if __name__ == "__main__":
    unittest.main()
