"""Tests for chr_na.py: python3 -I -m unittest discover -s edge/check/tools."""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import chr_na  # noqa: E402

KNOWN = frozenset({"ᎾᏍᎩ", "ᎾᏍᎩᏂ", "ᏩᏍᏓ", "ᏀᏍᏓ", "ᏙᎾ", "ᎾᎪᎢ"})


class FixWord(unittest.TestCase):
    def test_a_g_shaped_first_letter_is_na_when_that_is_a_known_word(self):
        for read in ("ᏀᏍᎩ", "ᏩᏍᎩ", "ᏣᏍᎩ", "ᏳᏍᎩ"):
            self.assertEqual(chr_na.fix_word(read, KNOWN), "ᎾᏍᎩ", read)

    def test_known_words_and_other_letters_are_left(self):
        self.assertIsNone(chr_na.fix_word("ᎾᏍᎩ", KNOWN))
        self.assertIsNone(chr_na.fix_word("ᏩᏍᏓ", KNOWN))  # known as read, even though ᎾᏍᏓ might be
        self.assertIsNone(chr_na.fix_word("ᎠᏍᎩ", KNOWN))  # Ꭰ is not a letter Ꮎ is read as
        self.assertIsNone(chr_na.fix_word("ᏀᏍᎨ", KNOWN))  # no known word with Ꮎ first
        self.assertIsNone(chr_na.fix_word("ᏀᏍᎩ.", KNOWN))  # only words wholly of syllabary letters
        self.assertIsNone(chr_na.fix_word("", KNOWN))

    def test_the_go_as_do_rule_comes_first_as_in_the_rust(self):
        # ᏀᎪᎢ: ᏀᏙᎢ isn't known, so Ꮎ applies; with ᏀᏙᎢ known the Rust takes Ꭺ as Ꮩ and Ꮎ is left alone
        self.assertEqual(chr_na.fix_word("ᏀᎪᎢ", KNOWN), "ᎾᎪᎢ")
        self.assertIsNone(chr_na.fix_word("ᏀᎪᎢ", KNOWN | {"ᏀᏙᎢ"}))

    def test_small_letters_keep_their_case(self):
        self.assertEqual(chr_na.fix_word("ꮐꮝꭹ", KNOWN), "ꮎꮝꭹ")

    def test_fix_text_changes_each_word_and_nothing_else(self):
        self.assertEqual(chr_na.fix_text("ᏀᏍᎩ, ᏩᏍᎩᏂ ᏀᏍᎨ x", KNOWN), "ᎾᏍᎩ, ᎾᏍᎩᏂ ᏀᏍᎨ x")

    def test_the_switch(self):
        self.assertTrue(all(chr_na.applies(x) for x in ("chr", "chr-lines", "chr-rare")))
        self.assertFalse(chr_na.applies("de"))
        with mock.patch.object(chr_na, "ENABLED", False):
            self.assertFalse(chr_na.applies("chr"))

    def test_the_repository_word_list(self):
        known = chr_na.load()
        self.assertEqual(chr_na.fix_word("ᏀᏍᎩ", known), "ᎾᏍᎩ")


if __name__ == "__main__":
    unittest.main()
