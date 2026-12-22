"""How the example page sampler shares its pages between places."""

import importlib.util
import pathlib
import unittest
from unittest import mock

spec = importlib.util.spec_from_file_location(
    "sample_pages", pathlib.Path(__file__).with_name("sample_pages.py"))
sample_pages = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sample_pages)


def places(*hits):
    return [{"place_id": f"P{i:02}", "hits": h} for i, h in enumerate(hits)]


class Allocate(unittest.TestCase):
    def test_places_with_hits_left_take_what_others_cannot_fill(self):
        self.assertEqual(sample_pages.allocate(places(13, *[1] * 11), n=24, cap=12),
                         {"P00": 13, **{f"P{i:02}": 1 for i in range(1, 12)}})

    def test_every_page_is_used_up_to_the_hits_there_are(self):
        for hits in ([], [0], [3], [30], [1] * 5, [20, 7, 3], [500, 2, 1], [9] * 30, [1000] + [1] * 40):
            for n in (1, 5, 24):
                with self.subTest(hits=hits, n=n):
                    share = sample_pages.allocate(places(*hits), n=n, cap=12)
                    top = sorted(hits, reverse=True)[:12]
                    self.assertEqual(sum(share.values()), min(n, sum(top)))
                    self.assertTrue(all(0 < k <= hits[int(p[1:])] for p, k in share.items()))

    def test_each_top_place_gets_a_page_and_the_most_hits_get_most(self):
        share = sample_pages.allocate(places(5, 100, 20), n=12, cap=12)
        self.assertEqual(set(share), {"P00", "P01", "P02"})
        self.assertGreater(share["P01"], share["P02"])


class Hits(unittest.TestCase):
    def read(self, there_are, k):
        """Ask for `k` pages of a place with `there_are`; returns the pages and the request sizes."""
        asked = []

        def get(base, path, params):
            start = int(params.get("cursor", 0))
            end = min(start + params["limit"], there_are)
            asked.append(params["limit"])
            return {"place": {"name": "Omaha"}, "items": list(range(start, end)),
                    "next_cursor": str(end) if end < there_are else None}

        with mock.patch.object(sample_pages, "get", get):
            place, items = sample_pages.hits("", {"q": "comet"}, "P00", k)
        self.assertEqual(place, {"name": "Omaha"})
        return items, asked

    def test_a_large_share_is_read_in_several_requests(self):
        self.assertEqual(self.read(500, 120), (list(range(120)), [50, 50, 20]))

    def test_reading_stops_when_the_place_has_no_more(self):
        self.assertEqual(self.read(60, 120), (list(range(60)), [50, 50]))


if __name__ == "__main__":
    unittest.main()
