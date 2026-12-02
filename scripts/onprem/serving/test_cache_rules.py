"""cache-rules.json, which infra/cloudflare applies: the dynamic bypass must exempt every path the
static rule caches, or those paths would never be cached."""

import json
from pathlib import Path
import re
import unittest

HERE = Path(__file__).resolve().parent
DESIRED = json.loads((HERE / "cache-rules.json").read_text())


class CacheRules(unittest.TestCase):
    def test_final_bypass_exempts_every_static_prefix(self):
        static, bypass = DESIRED[0], DESIRED[-1]
        self.assertEqual(bypass["ref"], "usnm_dynamic_bypass")
        prefixes = re.findall(r'starts_with\(http\.request\.uri\.path, "([^"]+)"\)',
                              static["expression"])
        self.assertIn("/search-preview/", prefixes)
        exempt = bypass["expression"].split(" and not (", 1)[1]
        for path in prefixes:
            self.assertIn(f'starts_with(http.request.uri.path, "{path}")', exempt)


if __name__ == "__main__":
    unittest.main()
