"""scripts/ci/no-case-collisions.py: no two paths that a case-insensitive disk would merge (#2431)."""

import importlib.util
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("check", HERE / "no-case-collisions.py")
check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check)


class Collisions(unittest.TestCase):
    def test_paths_that_differ_only_in_case(self):
        self.assertEqual(check.collisions(["docs/README.md", "docs/Readme.md"]), [("docs/README.md", "docs/Readme.md")])
        self.assertEqual(check.collisions(["A/x.txt", "a/x.txt"]), [("A/x.txt", "a/x.txt")])

    def test_modules_that_differ_in_case_and_extension(self):
        # The pair behind #2431: "./DeepZoom" found deepzoom.ts on macOS.
        self.assertEqual(
            check.collisions(["web/src/pageview/DeepZoom.tsx", "web/src/pageview/deepzoom.ts"]),
            [("web/src/pageview/DeepZoom.tsx", "web/src/pageview/deepzoom.ts")],
        )
        self.assertEqual(len(check.collisions(["src/Map.jsx", "src/map.mjs"])), 1)

    def test_same_case_with_two_extensions_is_allowed(self):
        self.assertEqual(check.collisions(["src/a.ts", "src/a.d.ts", "src/a.test.ts"]), [])
        self.assertEqual(check.collisions(["src/Foo.tsx", "src/Foo.css", "src/foo.md"]), [])

    def test_distinct_names_pass(self):
        self.assertEqual(check.collisions(["src/DeepZoom.tsx", "src/deepzoomGeometry.ts"]), [])


if __name__ == "__main__":
    unittest.main()
