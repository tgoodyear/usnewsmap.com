"""Tests for build_tasks.py: python3 -m unittest discover -s edge/check/tools. The clip test needs Pillow."""
import json
import os
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(__file__))
import build_tasks as bt  # noqa: E402

YI = bt.parse_equivalents(["װ=וו", "ײ=יי"])


class Punctuation(unittest.TestCase):
    def test_letters_only_drops_punctuation_and_folds(self):
        eq = bt.parse_equivalents(["C=С"])
        self.assertEqual(bt.letters_only('"помоћник,', eq), "помоћник")
        self.assertEqual(bt.letters_only("Cе.", eq), bt.letters_only("Се", eq))
        self.assertNotEqual(bt.letters_only("себс", eq), bt.letters_only("себе.", eq))


class StrayAt(unittest.TestCase):
    def test_an_at_touching_a_letter_is_plainly_wrong(self):
        for w in ("@ourse", "c@urse", "e@", "Ma@"):
            self.assertTrue(bt.stray_at(w), w)

    def test_an_at_in_prices_and_quantities_is_left_alone(self):
        for w in ("@", "6@7c", "@$4.50", "10@12", "@4", "course"):
            self.assertFalse(bt.stray_at(w), w)


class Fractions(unittest.TestCase):
    def test_single_character_fractions_fold_to_digits_and_slash(self):
        self.assertEqual(bt.fold_fractions("103½"), "1031/2")
        self.assertEqual(bt.fold_fractions("¼ ¾ ⅞ ⅓"), "1/4 3/4 7/8 1/3")
        self.assertEqual(bt.fold_fractions("1\u20442"), "1/2")  # the fraction slash

    def test_nothing_else_is_folded(self):
        for text in ("ſtate", "ﬁne", "x²", "Straße", "1/2"):
            self.assertEqual(bt.fold_fractions(text), text)


class Letters(unittest.TestCase):
    def test_marks_stay_with_their_letter(self):
        self.assertEqual(bt.graphemes("פּאַ"), ["פּ", "אַ"])

    def test_spacing_marks_join_their_letter(self):
        self.assertEqual(bt.graphemes("काम"), ["का", "म"])  # U+093E has combining class 0 but is a mark
        self.assertEqual(bt.letter_diff("कात", "काम", {}), ([1], [1]))

    def test_presentation_forms_and_bidi_marks(self):
        self.assertEqual(bt.clean("אַ‏"), "אַ")  # אַ as one presentation form, then RLM

    def test_point_differs(self):
        self.assertEqual(bt.letter_diff("אַל", "אל", {}), ([0], [0]))

    def test_ligature_equals_its_letters(self):
        self.assertEqual(bt.letter_diff("װעט", "וועט", YI), ([], []))
        self.assertEqual(bt.fold("װעט", YI), bt.fold("וועט", YI))

    def test_letter_next_to_ligature(self):
        # נאַלדשטײין (LoC) has one more yud than גאלדשטיין (the model).
        a, b = bt.letter_diff("נאַלדשטײין", "גאלדשטיין", YI)
        self.assertEqual(a, [0, 1, 7])
        self.assertEqual(b, [0, 1])


class Pairing(unittest.TestCase):
    def test_split_word_is_left_out_and_neighbours_pair(self):
        a = ["TB", "טעקאַנד", "עווע..", "ניו", "יאָרק"]
        b = ["0", "[", "פעקאָנך", "עווע.,", "נין", "יאָרק"]
        pairs, left = bt.pair_words(a, b, YI, 0.34)
        self.assertEqual(pairs, [(1, "פעקאָנך"), (2, "עווע.,"), (3, "נין")])
        self.assertEqual(left, 1)

    def test_equal_after_folding_is_no_task(self):
        self.assertEqual(bt.pair_words(["װעט"], ["וועט"], YI, 0.34), ([], 0))

    def test_split_and_joined_words_are_left_out(self):
        self.assertEqual(bt.pair_words(["שלום"], ["של", "ום"], {}, 0.34), ([], 1))
        self.assertEqual(bt.pair_words(["של", "ום"], ["שלום"], {}, 0.34), ([], 2))
        self.assertEqual(bt.pair_words(["זאָגט", "של", "ום"], ["זאגט", "שלום"], {}, 0.34), ([(0, "זאגט")], 2))

    def test_same_count_leaves_out_a_stretch_one_reading_joined_or_split(self):
        """Control sets: reading a's one box "1,20.1.25" holds the print "1,20—1,25", more than reading b's "1,20"."""
        for a, b, pair in ((["zu", "1,20.1.25", "bez."], ["zu", "1,20", "—", "1,25", "bez."], (1, "1,20")),
                           (["auf", "bi", "Geld"], ["auf", "bz", "G", "Geld"], (1, "bz")),
                           (["um", "31", "an"], ["um", "3", "Uhr:", "an"], (1, "3"))):
            self.assertEqual(bt.pair_words(a, b, {}, 0.34), ([pair], 0))
            self.assertEqual(bt.pair_words(a, b, {}, 0.34, True), ([], 1))
        # a stretch with as many words in one reading as in the other pairs as it does without the rule
        for a, b in ((["der", "Rcchte", "und", "Pflichtcn", "des"], ["der", "Rechte", "und", "Pflichten", "des"]),
                     (["der", "Rcchte", "Pflichtcn", "des"], ["der", "Rechte", "Pflichten", "des"])):
            self.assertEqual(bt.pair_words(a, b, {}, 0.34, True), bt.pair_words(a, b, {}, 0.34))
            self.assertEqual([wb for _, wb in bt.pair_words(a, b, {}, 0.34, True)[0]], ["Rechte", "Pflichten"])

    def test_matched_neighbour_is_not_a_split(self):
        self.assertEqual(bt.pair_words(["איז", "זי"], ["אי", "זי"], {}, 0.34), ([(0, "אי")], 0))

    def test_stray_marks(self):
        self.assertTrue(bt.stray_marks("י", "ע", YI))
        self.assertFalse(bt.stray_marks("ײ", "י", YI))  # shares י; yiddish_lines.py drops such picture lines
        self.assertFalse(bt.stray_marks("אי", "אין", YI))

    def test_unlike_words_are_left_out(self):
        self.assertEqual(bt.pair_words(["ניבן"], ["ף"], YI, 0.34), ([], 1))


class Alto(unittest.TestCase):
    def test_line_end_hyphen_joins_its_word(self):
        import yiddish_lines as yl
        xml = """<alto xmlns="http://www.loc.gov/standards/alto/ns-v2#"><Layout><Page WIDTH="1000" HEIGHT="2000"><PrintSpace>
<TextBlock><TextLine HPOS="100" VPOS="50" WIDTH="400" HEIGHT="40">
<String HPOS="300" VPOS="55" WIDTH="200" HEIGHT="30" CONTENT="דער"/><SP/>
<String HPOS="120" VPOS="52" WIDTH="150" HEIGHT="35" CONTENT="פאר"/><HYP HPOS="100" VPOS="60" WIDTH="14" CONTENT="-"/>
</TextLine></TextBlock></PrintSpace></Page></Layout></alto>"""
        with tempfile.NamedTemporaryFile("w", suffix=".xml", delete=False, encoding="utf-8") as f:
            f.write(xml)
        try:
            w, h, lines = yl.alto_lines(f.name)
        finally:
            os.unlink(f.name)
        self.assertEqual((w, h), (1000, 2000))
        self.assertEqual(lines[0]["words"], [{"text": "דער", "box": [300, 55, 200, 30]}, {"text": "פאר-", "box": [100, 52, 170, 35]}])


class TextLines(unittest.TestCase):
    def test_picture_lines_are_not_text(self):
        import yiddish_lines as yl
        w = lambda t: {"text": t, "box": [0, 0, 1, 1]}
        self.assertFalse(yl.text_like({"words": [w(x) for x in "י י ע א . ייע SR י".split()], "wc": 0.9}))
        self.assertTrue(yl.text_like({"words": [w(x) for x in "צודרינגליך, ער SR מיר דא ערקלע-!".split()], "wc": 0.97}))
        self.assertTrue(yl.text_like({"words": [w(x) for x in ". 3750 תמון e 1922 TAMUZ".split()], "wc": 0.96}))


    def test_picture_hit_does_not_use_a_block(self):
        import yiddish_lines as yl
        def line(block, y, text, wc):
            return {"block": block, "box": [0, y, 100, 10], "words": [{"text": t, "box": [0, y, 1, 1]} for t in text.split()], "wc": wc}
        lines = [line(0, 0, "י י ע . א", 0.9), line(0, 10, "י י ע א", 0.9), line(1, 100, "דער מאן געקומען", 0.97),
                 line(1, 110, "צו זיין שוועסטער", 0.97)]
        self.assertEqual(yl.pick_blocks(lines, [(5, 5), (5, 105)], blocks=1), [2, 3])


class Build(unittest.TestCase):
    def test_end_to_end(self):
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("Pillow not installed")
        with tempfile.TemporaryDirectory() as d:
            Image.new("L", (200, 40), 255).save(os.path.join(d, "l1.png"))
            line = {"id": "p1_l1", "image": "l1.png", "page": "sn1/1913-09-01/ed-1/seq-3", "source": "https://example.org/", "label": "L",
                    "a": "סעם נאַלד .", "a_words": [{"text": "סעם", "box": [150, 5, 40, 30]}, {"text": "נאַלד", "box": [60, 5, 80, 30]},
                                                   {"text": ".", "box": [10, 5, 5, 30]}],
                    "b": "סעם גאלד ,"}
            with open(os.path.join(d, "lines.jsonl"), "w", encoding="utf-8") as f:
                f.write(json.dumps(line, ensure_ascii=False) + "\n")
            cfg = {"name": "Yiddish", "dir": "rtl", "equivalents": {"װ": "וו"}}
            with open(os.path.join(d, "cfg.json"), "w", encoding="utf-8") as f:
                json.dump(cfg, f, ensure_ascii=False)
            out = os.path.join(d, "out")
            subprocess.run([sys.executable, os.path.join(os.path.dirname(__file__), "build_tasks.py"), "--lines", os.path.join(d, "lines.jsonl"),
                            "--images", d, "--lang", "yi", "--set", "t1", "--a-is", "loc", "--b-is", "yidj2",
                            "--language-config", os.path.join(d, "cfg.json"), "--out-dir", out], check=True, capture_output=True)
            tasks = [json.loads(x) for x in open(os.path.join(out, "tasks.jsonl"), encoding="utf-8")]
            self.assertEqual(len(tasks), 1)  # "." vs "," has no letters
            t = tasks[0]
            self.assertEqual((t["id"], t["a"], t["b"], t["a_diff"], t["b_diff"]), ("yi/t1/p1_l1~1", "נאַלד", "גאלד", [0, 1], [0, 1]))
            self.assertEqual(t["box"], [0.3, 0.125, 0.4, 0.75])
            self.assertTrue(os.path.exists(os.path.join(out, "clips", t["line"])))
            self.assertEqual(Image.open(os.path.join(out, "clips", t["word"])).size, (80 + 2 * 7, 40))
            lang = json.load(open(os.path.join(out, "language.json"), encoding="utf-8"))
            self.assertEqual(lang, {"name": "Yiddish", "dir": "rtl", "examples": {}, "equivalents": {"װ": "וו"}})

    def test_same_word_count(self):
        """--same-word-count leaves out the pair in a stretch one reading joined, keeps the others and counts what it left out."""
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("Pillow not installed")
        with tempfile.TemporaryDirectory() as d:
            Image.new("L", (400, 40), 255).save(os.path.join(d, "l1.png"))
            texts = ["zu", "1,20.1.25", "bez.", "Rcchte"]
            line = {"id": "p1_l1", "image": "l1.png", "page": "reichsanzeiger/1857_114_0453", "source": "https://example.org/", "label": "L",
                    "a": " ".join(texts), "a_words": [{"text": t, "box": [10 + 100 * k, 5, 80, 30]} for k, t in enumerate(texts)],
                    "b": "zu 1,20 — 1,25 bez. Rechte"}
            with open(os.path.join(d, "lines.jsonl"), "w", encoding="utf-8") as f:
                f.write(json.dumps(line, ensure_ascii=False) + "\n")
            with open(os.path.join(d, "cfg.json"), "w", encoding="utf-8") as f:
                json.dump({"name": "German", "dir": "ltr"}, f)
            got = {}
            for name, extra in (("plain", []), ("same", ["--same-word-count"])):
                out = os.path.join(d, name)
                p = subprocess.run([sys.executable, os.path.join(os.path.dirname(__file__), "build_tasks.py"), "--lines",
                                    os.path.join(d, "lines.jsonl"), "--images", d, "--lang", "de", "--set", "t1", "--a-is", "tesseract",
                                    "--b-is", "reference", "--language-config", os.path.join(d, "cfg.json"), "--out-dir", out, *extra],
                                   check=True, capture_output=True, text=True)
                got[name] = ([json.loads(x)["id"] for x in open(os.path.join(out, "tasks.jsonl"), encoding="utf-8")], p.stdout)
            self.assertEqual(got["plain"][0], ["de/t1/p1_l1~1", "de/t1/p1_l1~3"])
            self.assertNotIn("--same-word-count", got["plain"][1])
            self.assertEqual(got["same"][0], ["de/t1/p1_l1~3"])
            self.assertIn("1 lines, 1 tasks, 1 words of reading a left out", got["same"][1])
            self.assertIn("1 tasks left out where the readings have different numbers of words (--same-word-count)", got["same"][1])

    def test_explicit_words_pair_by_position(self):
        """Repeated words: aligning `ᎠᎵ ᎠᎴ ᎠᎴ` with `ᎠᎴ ᎠᎴ ᎠᎴ` finds no pair, but the line says word 0 differs."""
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("Pillow not installed")
        with tempfile.TemporaryDirectory() as d:
            Image.new("L", (200, 40), 255).save(os.path.join(d, "l1.png"))
            texts = ["ᎠᎵ", "ᎠᎴ", "ᎠᎴ"]
            words = [{"text": t, "box": [10 + 60 * i, 5, 50, 30]} for i, t in enumerate(texts)]
            line = {"id": "p1_l1", "image": "l1.png", "page": "sn1/1913-09-01/ed-1/seq-3", "source": "https://example.org/", "label": "L",
                    "a": " ".join(texts), "a_words": words, "b": "ᎠᎴ ᎠᎴ ᎠᎴ"}
            cfg = {"name": "Cherokee", "dir": "ltr"}
            with open(os.path.join(d, "cfg.json"), "w", encoding="utf-8") as f:
                json.dump(cfg, f)
            runs = {}
            for name, extra in (("aligned", {}), ("explicit", {"words": [0]})):
                with open(os.path.join(d, name + ".jsonl"), "w", encoding="utf-8") as f:
                    f.write(json.dumps({**line, **extra}, ensure_ascii=False) + "\n")
                out = os.path.join(d, "out-" + name)
                subprocess.run([sys.executable, os.path.join(os.path.dirname(__file__), "build_tasks.py"), "--lines", os.path.join(d, name + ".jsonl"),
                                "--images", d, "--lang", "chr", "--set", "t1", "--a-is", "loc", "--b-is", "ours",
                                "--language-config", os.path.join(d, "cfg.json"), "--out-dir", out], check=True, capture_output=True)
                runs[name] = [json.loads(x) for x in open(os.path.join(out, "tasks.jsonl"), encoding="utf-8")]
            self.assertEqual(runs["aligned"], [])
            self.assertEqual([(t["id"], t["a"], t["b"]) for t in runs["explicit"]], [("chr/t1/p1_l1~0", "ᎠᎵ", "ᎠᎴ")])

    def test_line_sources_and_examples(self):
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("Pillow not installed")
        with tempfile.TemporaryDirectory() as d:
            Image.new("L", (200, 40), 255).save(os.path.join(d, "l1.png"))
            line = {"id": "p1_l1", "image": "l1.png", "page": "sn1/1828-03-06/ed-1/seq-3", "a": "ᎠᎴ ᎣᏂᏃ",
                    "a_words": [{"text": "ᎠᎴ", "box": [150, 5, 40, 30]}, {"text": "ᎣᏂᏃ", "box": [60, 5, 80, 30]}],
                    "b": "ᎠᎴ ᎣᏂᏗ", "a_is": "ocr", "b_is": "word_list"}
            for name, body in (("lines.jsonl", json.dumps(line, ensure_ascii=False) + "\n"), ("cfg.json", json.dumps({"name": "Cherokee"})),
                               ("ex.json", json.dumps({"Ꭰ": ["chr/x/examples/13a0_0.png"]}, ensure_ascii=False))):
                with open(os.path.join(d, name), "w", encoding="utf-8") as f:
                    f.write(body)
            out = os.path.join(d, "out")
            subprocess.run([sys.executable, os.path.join(os.path.dirname(__file__), "build_tasks.py"), "--lines", os.path.join(d, "lines.jsonl"),
                            "--images", d, "--lang", "chr-rare", "--set", "t1", "--a-is", "loc", "--b-is", "chr_phoenix",
                            "--language-config", os.path.join(d, "cfg.json"), "--examples", os.path.join(d, "ex.json"), "--out-dir", out],
                           check=True, capture_output=True)
            with open(os.path.join(out, "tasks.jsonl"), encoding="utf-8") as f:
                (t,) = [json.loads(x) for x in f]
            self.assertEqual((t["id"], t["a_is"], t["b_is"]), ("chr-rare/t1/p1_l1~1", "ocr", "word_list"))
            with open(os.path.join(out, "language.json"), encoding="utf-8") as f:
                self.assertEqual(json.load(f), {"name": "Cherokee", "examples": {"Ꭰ": ["chr/x/examples/13a0_0.png"]}})


class WordInitialNa(unittest.TestCase):
    """chr_na.py at build time: both readings get the word-initial Ꮎ, and a pair it makes the same is not built."""

    def run_build(self, d, lang, line, wordlist, *extra):
        for name, body in (("lines.jsonl", json.dumps(line, ensure_ascii=False) + "\n"), ("cfg.json", json.dumps({"name": "Cherokee"})),
                           ("words.txt", "\n".join(wordlist) + "\n")):
            with open(os.path.join(d, name), "w", encoding="utf-8") as f:
                f.write(body)
        out = os.path.join(d, "out-" + lang)
        p = subprocess.run([sys.executable, "-I", os.path.join(os.path.dirname(__file__), "build_tasks.py"), "--lines", os.path.join(d, "lines.jsonl"),
                            "--images", d, "--lang", lang, "--set", "t1", "--a-is", "loc", "--b-is", "chr_phoenix",
                            "--language-config", os.path.join(d, "cfg.json"), "--wordlist", os.path.join(d, "words.txt"), "--out-dir", out, *extra],
                           check=True, capture_output=True, text=True)
        with open(os.path.join(out, "tasks.jsonl"), encoding="utf-8") as f:
            tasks = [json.loads(x) for x in f]
        log = os.path.join(out, "chr-na.jsonl")
        with open(log, encoding="utf-8") if os.path.exists(log) else open(os.devnull) as f:
            return tasks, [json.loads(x) for x in f], p.stdout

    def test_readings_get_na_and_equal_pairs_are_left_out(self):
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("Pillow not installed")
        with tempfile.TemporaryDirectory() as d:
            Image.new("L", (300, 40), 255).save(os.path.join(d, "l1.png"))
            texts = ["ᏀᏍᎩ", "ᏩᏍᎩᏂ", "ᎠᎴ"]
            line = {"id": "p1_l1", "image": "l1.png", "page": "sn1/1828-03-06/ed-1/seq-3", "a": " ".join(texts),
                    "a_words": [{"text": t, "box": [10 + 90 * i, 5, 80, 30]} for i, t in enumerate(texts)],
                    "b": "ᎾᏍᎩ ᏩᏍᎩᎢ ᎠᎴ", "words": [0, 1]}
            words = ["ᎾᏍᎩ", "ᎾᏍᎩᏂ"]
            for lang in ("chr-lines", "chr-rare", "chr"):
                tasks, log, stdout = self.run_build(d, lang, line, words)
                # word 0: LoC's ᏀᏍᎩ is ᎾᏍᎩ, as the re-read has it, so no task; word 1: a is corrected, b is not a known word
                self.assertEqual([(t["id"], t["a"], t["b"]) for t in tasks], [(f"{lang}/t1/p1_l1~1", "ᎾᏍᎩᏂ", "ᏩᏍᎩᎢ")])
                self.assertEqual(log, [
                    {"id": f"{lang}/t1/p1_l1~0", "a": "ᎾᏍᎩ", "b": "ᎾᏍᎩ", "a_read": "ᏀᏍᎩ", "b_read": "ᎾᏍᎩ", "built": False},
                    {"id": f"{lang}/t1/p1_l1~1", "a": "ᎾᏍᎩᏂ", "b": "ᏩᏍᎩᎢ", "a_read": "ᏩᏍᎩᏂ", "b_read": "ᏩᏍᎩᎢ", "built": True}])
                self.assertIn("2 words read with a word-initial Ꮎ (chr_na.py), 1 of them left out", stdout)
            # aligned rather than by position, the same
            tasks, log, _ = self.run_build(d, "chr-lines", {k: v for k, v in line.items() if k != "words"}, words)
            self.assertEqual([(t["a"], t["b"]) for t in tasks], [("ᎾᏍᎩᏂ", "ᏩᏍᎩᎢ")])
            self.assertEqual([x["built"] for x in log], [False, True])
            # other languages are left as read
            tasks, log, stdout = self.run_build(d, "yi", line, words)
            self.assertEqual([(t["a"], t["b"]) for t in tasks], [("ᏀᏍᎩ", "ᎾᏍᎩ"), ("ᏩᏍᎩᏂ", "ᏩᏍᎩᎢ")])
            self.assertNotIn("chr_na", stdout)

    def one_word(self, d, a, b):
        from PIL import Image
        Image.new("L", (100, 40), 255).save(os.path.join(d, "l1.png"))
        return {"id": "p1_l1", "image": "l1.png", "page": "sn1/1828-03-06/ed-1/seq-3", "a": a,
                "a_words": [{"text": a, "box": [10, 5, 80, 30]}], "b": b}

    def test_a_pair_the_rule_makes_alike_enough_is_logged_as_read(self):
        try:
            import PIL  # noqa: F401
        except ImportError:
            self.skipTest("Pillow not installed")
        with tempfile.TemporaryDirectory() as d:
            # as read, ᏀᏍᎩ and ᎾᏍᎨ are too unlike to pair; read ᎾᏍᎩ, they pair, and the log keeps both readings
            tasks, log, _ = self.run_build(d, "chr-lines", self.one_word(d, "ᏀᏍᎩ", "ᎾᏍᎨ"), ["ᎾᏍᎩ"])
            self.assertEqual([(t["a"], t["b"]) for t in tasks], [("ᎾᏍᎩ", "ᎾᏍᎨ")])
            self.assertEqual(log, [{"id": "chr-lines/t1/p1_l1~0", "a": "ᎾᏍᎩ", "b": "ᎾᏍᎨ", "a_read": "ᏀᏍᎩ", "b_read": "ᎾᏍᎨ", "built": True}])

    def test_built_is_false_for_a_pair_left_out_after_the_rule(self):
        try:
            import PIL  # noqa: F401
        except ImportError:
            self.skipTest("Pillow not installed")
        with tempfile.TemporaryDirectory() as d:
            line = self.one_word(d, "ᏀᏍᎩ,", "ᎾᏍᎩ.")
            # read ᎾᏍᎩ, the pair differs only in punctuation: --skip-punctuation-only builds no task, and the log says so
            tasks, log, _ = self.run_build(d, "chr-lines", line, ["ᎾᏍᎩ"], "--skip-punctuation-only")
            self.assertEqual((tasks, [x["built"] for x in log]), ([], [False]))
            tasks, log, _ = self.run_build(d, "chr-lines", line, ["ᎾᏍᎩ"])
            self.assertEqual(([(t["a"], t["b"]) for t in tasks], [x["built"] for x in log]), ([("ᎾᏍᎩ,", "ᎾᏍᎩ.")], [True]))

    def test_from_tap_data(self):
        import base64
        png = "data:image/png;base64," + base64.b64encode(bytes.fromhex(
            "89504e470d0a1a0a0000000d4948445200000001000000010800000000"
            "3a7e9b550000000a4944415478da63f80f00010101001a0d0a2c0000000049454e44ae426082")).decode()
        with tempfile.TemporaryDirectory() as d:
            dec = lambda i, a, b: {"id": f"p_TL1~{i}", "word": png, "box": [0, 0, 1, 1], "a": a, "b": b, "a_diff": [0], "b_diff": [0]}  # noqa: E731
            data = {"lines": [{"crop": "p_TL1.png", "line": png, "page": "sn1/1828-03-06/ed-1/seq-3",
                               "decisions": [dec(0, "ᎾᏍᎩ", "ᏀᏍᎩ"), dec(1, "ᎾᏍᎩᏂ", "ᏀᏍᎩᎢ")]}], "examples": {}}
            for name, body in (("data.json", json.dumps(data, ensure_ascii=False)), ("cfg.json", json.dumps({"name": "Cherokee", "title": "Cherokee Phoenix"})),
                               ("words.txt", "ᎾᏍᎩ\nᎾᏍᎩᏂ\nᎾᏍᎩᎢ\n")):
                with open(os.path.join(d, name), "w", encoding="utf-8") as f:
                    f.write(body)
            out = os.path.join(d, "out")
            p = subprocess.run([sys.executable, "-I", os.path.join(os.path.dirname(__file__), "from_tap_data.py"), "--data", os.path.join(d, "data.json"),
                                "--lang", "chr", "--set", "t1", "--language-config", os.path.join(d, "cfg.json"), "--out-dir", out,
                                "--no-lookalikes", "--wordlist", os.path.join(d, "words.txt")], check=True, capture_output=True, text=True)
            with open(os.path.join(out, "tasks.jsonl"), encoding="utf-8") as f:
                tasks = [json.loads(x) for x in f]
            self.assertEqual([(t["id"], t["a"], t["b"], t["a_diff"], t["b_diff"]) for t in tasks], [("chr/t1/p_TL1~1", "ᎾᏍᎩᏂ", "ᎾᏍᎩᎢ", [3], [3])])
            self.assertIn("2 words read with a word-initial Ꮎ (chr_na.py), 1 of them left out", p.stdout)

if __name__ == "__main__":
    unittest.main()
