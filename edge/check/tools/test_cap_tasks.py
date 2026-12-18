import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import cap_tasks  # noqa: E402


def rows(spec):
    """spec: {lccn: n} -> task rows with ids lccn-k."""
    return [{"id": f"{t}-{k}", "page": f"{t}/1900-01-01/ed-1/seq-{k}"} for t, n in spec.items() for k in range(n)]


class Cap(unittest.TestCase):
    def test_no_title_over_half_is_unchanged(self):
        r = rows({"a": 3, "b": 2, "c": 1})
        kept, rep = cap_tasks.cap(r)
        self.assertEqual(kept, r)
        self.assertEqual(rep["dropped"], 0)
        self.assertNotIn("capped_title", rep)

    def test_tie_at_half_is_unchanged(self):
        kept, rep = cap_tasks.cap(rows({"a": 4, "b": 4}))
        self.assertEqual(rep["dropped"], 0)

    def test_largest_title_cut_to_the_others_total(self):
        r = rows({"a": 10, "b": 3, "c": 2})
        kept, rep = cap_tasks.cap(r)
        self.assertEqual(rep["capped_title"], "a")
        self.assertEqual(rep["after"], {"a": 5, "b": 3, "c": 2})
        self.assertEqual(rep["dropped"], 5)
        want = sorted((x["id"] for x in r if x["id"].startswith("a-")),
                      key=lambda i: hashlib.sha256(f"cap:{i}".encode()).hexdigest())[5:]  # lowest hashes dropped
        self.assertEqual(sorted(x["id"] for x in kept if x["id"].startswith("a-")), sorted(want))
        self.assertEqual([x for x in r if x in kept], kept)  # input order kept

    def test_single_title_keeps_nothing(self):
        kept, rep = cap_tasks.cap(rows({"a": 4}))
        self.assertEqual(kept, [])
        self.assertEqual(rep["dropped"], 4)

    def test_cli_writes_input_lines_unchanged(self):
        r = rows({"a": 6, "b": 2})
        with tempfile.TemporaryDirectory() as d:
            src, out, rep = (os.path.join(d, n) for n in ("t.jsonl", "o.jsonl", "r.json"))
            lines = [json.dumps(x, separators=(",", ":"), ensure_ascii=False) for x in r]
            open(src, "w", encoding="utf-8").write("\n".join(lines) + "\n")
            subprocess.run([sys.executable, "-I", os.path.join(os.path.dirname(os.path.abspath(__file__)), "cap_tasks.py"),
                            "--tasks", src, "--out", out, "--report", rep], check=True, capture_output=True)
            got = open(out, encoding="utf-8").read().splitlines()
            self.assertEqual(len(got), 4)
            self.assertTrue(set(got) <= set(lines))
            report = json.load(open(rep))
            self.assertEqual(report["sha256_out"], hashlib.sha256(open(out, "rb").read()).hexdigest())

    def test_cli_keeps_crlf_and_unterminated_last_line(self):
        r = rows({"a": 1, "b": 1})
        with tempfile.TemporaryDirectory() as d:
            src, out, rep = (os.path.join(d, n) for n in ("t.jsonl", "o.jsonl", "r.json"))
            raw = (json.dumps(r[0]) + "\r\n" + json.dumps(r[1])).encode()
            open(src, "wb").write(raw)
            subprocess.run([sys.executable, "-I", os.path.join(os.path.dirname(os.path.abspath(__file__)), "cap_tasks.py"),
                            "--tasks", src, "--out", out, "--report", rep], check=True, capture_output=True)
            self.assertEqual(open(out, "rb").read(), raw)

    def test_duplicate_ids_refused(self):
        with tempfile.TemporaryDirectory() as d:
            src = os.path.join(d, "t.jsonl")
            open(src, "w").write(json.dumps({"id": "x", "page": "a/1/2/3"}) + "\n" + json.dumps({"id": "x", "page": "a/1/2/3"}) + "\n")
            p = subprocess.run([sys.executable, "-I", os.path.join(os.path.dirname(os.path.abspath(__file__)), "cap_tasks.py"),
                                "--tasks", src, "--out", os.path.join(d, "o"), "--report", os.path.join(d, "r")],
                               capture_output=True, text=True)
            self.assertNotEqual(p.returncode, 0)
            self.assertIn("duplicate", p.stderr)


if __name__ == "__main__":
    unittest.main()
