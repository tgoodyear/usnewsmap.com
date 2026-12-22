"""boinc/scripts/provenance-export.py: the TSV cell cleaning, the TSV writer and the tar member
writer. `export` itself needs the server's database and is not run here."""
import importlib.util
import io
import tarfile
import unittest
from pathlib import Path


def load(name):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


export = load("provenance-export")


def select_columns(sql):
    """The top-level comma-separated expressions between SELECT and the first FROM."""
    body = sql[len("SELECT "):sql.index(" FROM ")]
    columns, depth, current = [], 0, ""
    for ch in body:
        depth += ch == "("
        depth -= ch == ")"
        if ch == "," and depth == 0:
            columns.append(current.strip())
            current = ""
        else:
            current += ch
    return columns + [current.strip()]


class Clean(unittest.TestCase):
    def test_tabs_newlines_and_carriage_returns_become_spaces(self):
        self.assertEqual(export.clean("a\tb\nc\r\nd"), "a b c  d")

    def test_non_strings_are_written_as_text(self):
        self.assertEqual(export.clean(7), "7")
        self.assertEqual(export.clean(None), "None")
        self.assertEqual(export.clean(b"x"), "b'x'")

    def test_plain_and_empty_text_is_unchanged(self):
        self.assertEqual(export.clean("Intel(R) Xeon(R) CPU E5-2680"), "Intel(R) Xeon(R) CPU E5-2680")
        self.assertEqual(export.clean(""), "")


class Tsv(unittest.TestCase):
    def test_header_first_then_one_line_per_row_with_a_final_newline(self):
        data = export.tsv(["id", "name"], [(1, "a"), (2, "b")])
        self.assertEqual(data, b"id\tname\n1\ta\n2\tb\n")

    def test_no_rows_is_just_the_header(self):
        self.assertEqual(export.tsv(["id"], []), b"id\n")

    def test_a_hostile_cell_cannot_add_columns_or_rows(self):
        data = export.tsv(["id", "model"], [(1, "x\ty\nz")])
        lines = data.decode().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[1].split("\t"), ["1", "x y z"])

    def test_non_ascii_text_is_utf8(self):
        self.assertEqual(export.tsv(["n"], [("é",)]), "n\né\n".encode("utf-8"))

    def test_generator_rows_are_accepted(self):
        self.assertEqual(export.tsv(["n"], ((i,) for i in range(2))), b"n\n0\n1\n")


class Add(unittest.TestCase):
    def read_back(self, writes):
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as tar:
            for args in writes:
                export.add(tar, *args)
        buffer.seek(0)
        with tarfile.open(fileobj=buffer) as tar:
            return {m.name: (tar.extractfile(m).read(), m.mtime, m.size) for m in tar.getmembers()}

    def test_members_keep_name_content_size_and_the_given_mtime(self):
        got = self.read_back([("wu.tsv", b"id\n1\n", 1_700_000_000), ("bundles/x_ocr_bundle_json", b"{}", 5)])
        self.assertEqual(got["wu.tsv"], (b"id\n1\n", 1_700_000_000, 5))
        self.assertEqual(got["bundles/x_ocr_bundle_json"], (b"{}", 5, 2))

    def test_an_empty_member_is_allowed(self):
        self.assertEqual(self.read_back([("empty", b"", 0)])["empty"], (b"", 0, 0))


class QueriesMatchTheirHeaders(unittest.TestCase):
    # The fetch script and the quality-feed reader pick columns by header name, so a header that
    # drifts from its SELECT silently mislabels data.
    def test_workunit_query(self):
        self.assertEqual(len(select_columns(export.WU_SQL)), len(export.WU_HEADER))

    def test_app_version_query(self):
        self.assertEqual(len(select_columns(export.AV_SQL)), len(export.AV_HEADER))

    def test_the_helper_splits_only_at_top_level_commas(self):
        self.assertEqual(select_columns("SELECT a, COALESCE(b, ''), c FROM t"), ["a", "COALESCE(b, '')", "c"])


if __name__ == "__main__":
    unittest.main()
