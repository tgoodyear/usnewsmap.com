"""The pure logic of scripts/data/build-english-words.py, build-damage-words.py and
build-gazetteer.py: how words are folded and sorted into lists, which local lists must exist,
and how Census place names lose their legal suffix. wordfreq is not installed in CI, so `build`
runs against a small synthetic stand-in module."""
import importlib.util
import re
import sys
import tempfile
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def load(name):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


english = load("build-english-words")
damage = load("build-damage-words")
gazetteer = load("build-gazetteer")


class Fold(unittest.TestCase):
    def test_lowercases_and_drops_accents(self):
        self.assertEqual(english.fold("Café"), "cafe")
        self.assertEqual(english.fold("é"), "e")  # a combining accent on its own
        self.assertEqual(english.fold("İstanbul"), "istanbul")

    def test_transliterates_letters_with_no_decomposition(self):
        self.assertEqual(english.fold("Straße"), "strasse")
        self.assertEqual(english.fold("Æther"), "aether")
        self.assertEqual(english.fold("Ø"), "o")
        self.assertEqual(english.fold("ſhip"), "ship")

    def test_expands_compatibility_forms(self):
        self.assertEqual(english.fold("ﬁne"), "fine")

    def test_empty_and_non_latin_text(self):
        self.assertEqual(english.fold(""), "")
        self.assertEqual(english.fold("Я"), "я")

    def test_agrees_with_the_rust_fold_it_mirrors(self):
        # The lists are matched against what crates/usnm-core folds, so the two tables must not drift.
        src = (ROOT / "crates/usnm-core/src/text.rs").read_text()
        body = src[src.index("fn push_folded"):]
        body = body[:body.index("\n}\n")]
        rust = {}
        for line in body.splitlines():
            pattern, arrow, arm = line.partition("=>")
            chars = re.findall(r"'(.)'", pattern)
            pushed = re.search(r"""out\.push(?:_str)?\(['"]([^'"]*)['"]\)""", arm)
            if arrow and chars and pushed:
                rust.update({c: pushed.group(1) for c in chars})
        self.assertGreater(len(rust), 5)
        self.assertEqual(rust, english.SPECIAL)


def fake_wordfreq(tables):
    """A wordfreq with `tables` = {language: {word: frequency}}; absent languages are empty."""
    module = types.ModuleType("wordfreq")
    module.get_frequency_dict = lambda lang, wordlist="best": dict(tables.get(lang, {}))
    module.top_n_list = lambda lang, n, wordlist="best": sorted(tables.get(lang, {}), key=lambda w: -tables[lang][w])[:n]
    return module


class Build(unittest.TestCase):
    def build(self, tables, top=100, ratio=10.0):
        saved = sys.modules.get("wordfreq")
        sys.modules["wordfreq"] = fake_wordfreq(tables)
        try:
            return english.build(top, ratio)
        finally:
            if saved is None:
                del sys.modules["wordfreq"]
            else:
                sys.modules["wordfreq"] = saved

    TABLES = {
        "en": {"the": 0.05, "railroad": 0.001, "november": 0.0005, "television": 0.0004,
               "war": 0.0010, "der": 0.000001, "naïve": 0.0001, "naive": 0.0002, "don't": 0.01,
               "1990": 0.002, "zebra": 0.00001},
        "de": {"the": 0.0001, "der": 0.03, "war": 0.02, "november": 0.0006, "zebra": 0.00001},
        "fr": {"télévision": 0.003},
        "es": {"railroad": 0.0001},
    }

    def test_splits_words_into_english_shared_and_neither(self):
        words, shared = self.build(self.TABLES)
        self.assertEqual(words, ["naive", "railroad", "the", "zebra"])
        # november: German uses it 1.2x as often; television: French 7.5x; both within the ratio.
        self.assertEqual(shared, ["november", "television"])

    def test_a_word_another_language_uses_far_more_is_in_neither_list(self):
        words, shared = self.build(self.TABLES)
        for word in ("war", "der"):
            self.assertNotIn(word, words)
            self.assertNotIn(word, shared)

    def test_a_tighter_ratio_drops_shared_words(self):
        _, shared = self.build(self.TABLES, ratio=1.1)
        self.assertEqual(shared, [])

    def test_a_tie_with_another_language_counts_as_english(self):
        words, _ = self.build({"en": {"zebra": 0.5}, "de": {"zebra": 0.5}})
        self.assertEqual(words, ["zebra"])

    def test_spellings_that_fold_together_add_their_frequencies(self):
        # "naïve" and "naive" fold to one word: 0.0003 against French 0.00025 passes, 0.0002 alone would not.
        tables = {"en": {"naïve": 0.0001, "naive": 0.0002}, "fr": {"naive": 0.00025}}
        self.assertEqual(self.build(tables)[0], ["naive"])
        self.assertEqual(self.build({"en": {"naive": 0.0002}, "fr": {"naive": 0.00025}})[0], [])

    def test_only_the_top_n_english_words_are_candidates(self):
        words, _ = self.build(self.TABLES, top=2)
        self.assertEqual(words, ["the"])  # railroad is third

    def test_words_with_apostrophes_or_digits_are_never_listed(self):
        words, shared = self.build(self.TABLES)
        self.assertFalse({"don't", "dont", "1990"} & set(words + shared))

    def test_output_is_sorted(self):
        words, shared = self.build(self.TABLES)
        self.assertEqual(words, sorted(words))
        self.assertEqual(shared, sorted(shared))

    def test_no_english_words_gives_empty_lists(self):
        self.assertEqual(self.build({}), ([], []))


class DamageWordLocalLists(unittest.TestCase):
    def test_local_list_skips_blank_lines_and_caps_at_top_real(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "xx.txt").write_text("\n".join(["alpha", "", "beta"] + [f"w{i}" for i in range(damage.TOP_REAL + 5)]) + "\n")
            original, damage.LOCAL_DIR = damage.LOCAL_DIR, Path(d)
            try:
                words = damage.local_list("xx")
            finally:
                damage.LOCAL_DIR = original
        self.assertEqual(words[:3], ["alpha", "beta", "w0"])
        self.assertEqual(len(words), damage.TOP_REAL)

    def test_every_local_and_attested_code_has_its_file_and_no_blank_or_spaced_words(self):
        for code in damage.LOCAL_CODES:
            with self.subTest(code=code):
                words = damage.local_list(code)
                self.assertTrue(words)
                self.assertFalse([w for w in words if any(c.isspace() for c in w)])
        for code in damage.LOCAL_ATTESTED_CODES:
            with self.subTest(attested=code):
                lines = (damage.LOCAL_DIR / f"{code}-attested.txt").read_text(encoding="utf-8").splitlines()
                self.assertTrue(lines)
                self.assertEqual(lines, sorted(lines), "the attested list is documented as sorted")

    def test_no_code_is_listed_twice(self):
        codes = damage.WORDFREQ_CODES + damage.LOCAL_CODES
        self.assertEqual(len(codes), len(set(codes)))


class PlaceName(unittest.TestCase):
    def test_drops_only_the_suffix_the_lsad_names(self):
        self.assertEqual(gazetteer.place_name("AL", "Abbeville city", "25"), "Abbeville")
        self.assertEqual(gazetteer.place_name("AK", "Abanda CDP", "57"), "Abanda")
        self.assertEqual(gazetteer.place_name("ID", "Boise City city", "25"), "Boise City")
        self.assertEqual(gazetteer.place_name("AK", "Juneau city and borough", "53"), "Juneau")

    def test_special_cases_win_and_can_leave_a_place_out(self):
        self.assertEqual(gazetteer.place_name("HI", "Urban Honolulu CDP", "57"), "Honolulu")
        self.assertEqual(gazetteer.place_name("GA", "Macon-Bibb County", "00"), "Macon")
        self.assertIsNone(gazetteer.place_name("GA", "Echols County consolidated government", "00"))

    def test_the_same_name_in_another_state_is_not_special(self):
        with self.assertRaises(SystemExit):
            gazetteer.place_name("TX", "Macon-Bibb County", "00")

    def test_an_unknown_lsad_or_a_name_without_its_suffix_stops_the_build(self):
        for lsad, name in (("99", "Nowhere city"), ("25", "Nowhere town"), ("43", "Nowhere")):
            with self.subTest(lsad=lsad, name=name), self.assertRaises(SystemExit):
                gazetteer.place_name("AL", name, lsad)

    def test_a_suffix_must_be_at_the_end(self):
        with self.assertRaises(SystemExit):
            gazetteer.place_name("AL", "city Abbeville", "25")


if __name__ == "__main__":
    unittest.main()
