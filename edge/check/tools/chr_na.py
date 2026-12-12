"""The Cherokee Phoenix's word-initial Ꮎ (na), for check.usnewsmap.com's Cherokee sets (edge/check/README.md, "Ꮎ at the
start of a word").

Before 1835 the Phoenix prints Ꮎ G-shaped at the start of a word, and OCR reads it as Ꮐ (nah), Ꮹ, Ꮳ or Ᏻ. The New
Testament settles which words those are (#1620: "that" is ᎾᏍᎩ, never ᏀᏍᎩ). `fix_word` is the Ꮎ rule of
usnm_core::cherokee_type::fix_word: a word wholly of syllabary letters that is not in the attested vocabulary, and starts
with one of those four letters, is read with Ꮎ first when that gives a vocabulary word. The Rust rule tries Ꭺ as Ꮩ first;
that rule is not applied here, but a word it would change is left alone, as the Rust does.

The build tools (build_tasks.py, from_tap_data.py) apply it to both readings of a chr, chr-lines or chr-rare task, and
letter_key.py labels the first letter of such an agreed word Ꮎ. Set ENABLED to False to undo all of it (if a speaker
disagrees), and rebuild.
"""
import os
import re

ENABLED = True
LANGS = ("chr", "chr-lines", "chr-rare")
NA = "Ꮎ"
READ_AS = "ᏩᏣᏳᏀ"  # Ꮹ wa, Ꮳ tsa, Ᏻ yu, Ꮐ nah: INITIAL_NA_READ_AS in cherokee_type.rs
GO, DO = "Ꭺ", "Ꮩ"
MAX_GO_LETTERS = 6
WORD = re.compile("[Ꭰ-Ᏽᏸ-ᏽꭰ-ꮿ]+")
WORDLIST = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "..", "ocr", "ja-ocr", "wordlists", "chr-attested.txt")


def applies(lang: str) -> bool:
    return ENABLED and lang in LANGS


def load(path: str = None) -> frozenset:
    """The attested vocabulary (chr-attested.txt, one word a line, in capitals)."""
    with open(path or WORDLIST, encoding="utf-8") as f:
        return frozenset(w.strip() for w in f if w.strip())


def _go_as_do_known(w: str, known) -> bool:
    at = [i for i, c in enumerate(w) if c == GO]
    if not at or len(at) > MAX_GO_LETTERS:
        return False
    for mask in range(1, 1 << len(at)):
        r = list(w)
        for bit, i in enumerate(at):
            if mask >> bit & 1:
                r[i] = DO
        if "".join(r) in known:
            return True
    return False


def fix_word(word: str, known) -> str:
    """`word` with its first letter read as Ꮎ, or None to leave it. Keeps the word's case."""
    if not word or not WORD.fullmatch(word):
        return None
    caps = word.upper()
    if caps in known or caps[0] not in READ_AS or _go_as_do_known(caps, known):
        return None
    if NA + caps[1:] not in known:
        return None
    return (NA + caps[1:]).lower() if caps != word else NA + caps[1:]


def fix_text(text: str, known) -> str:
    """`text` with fix_word applied to each run of syllabary letters; everything else is left as it is."""
    return WORD.sub(lambda m: fix_word(m.group(0), known) or m.group(0), text)
