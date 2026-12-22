"""How the example page sampler shares its pages between places."""

import importlib.util
import pathlib
import unittest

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


if __name__ == "__main__":
    unittest.main()
