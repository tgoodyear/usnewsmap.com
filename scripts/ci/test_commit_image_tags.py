"""scripts/ci/commit-image-tags.sh: a commit tag the registry has is kept, not rebuilt.

A stub `az` answers for the tags named in FAKE_TAGS and fails for the others.
"""

import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/ci/commit-image-tags.sh"
SHA = "a" * 40
DIGEST = "sha256:" + "1" * 64
AZ = """#!/bin/sh
# az acr repository show --name REGISTRY --image IMAGE --query digest -o tsv
[ "$5" = "$FAKE_REGISTRY" ] || { echo "unexpected registry $5" >&2; exit 2; }
for pair in $FAKE_TAGS; do
  [ "${pair%%=*}" = "$7" ] && { echo "${pair#*=}"; exit 0; }
done
echo "ERROR: manifest not found" >&2
exit 1
"""


class CommitImageTags(unittest.TestCase):
    def run_script(self, tags: dict[str, str]) -> dict[str, str]:
        with tempfile.TemporaryDirectory() as tmp:
            az = Path(tmp) / "az"
            az.write_text(AZ)
            az.chmod(0o755)
            out = Path(tmp) / "out"
            env = {
                **os.environ,
                "PATH": f"{tmp}{os.pathsep}{os.environ['PATH']}",
                "ACR": "example.azurecr.io",
                "FAKE_REGISTRY": "example",
                "GITHUB_SHA": SHA,
                "GITHUB_OUTPUT": str(out),
                "FAKE_TAGS": " ".join(f"{k}={v}" for k, v in tags.items()),
            }
            subprocess.run([str(SCRIPT)], check=True, env=env, capture_output=True, text=True)
            lines = out.read_text().splitlines() if out.exists() else []
            return dict(line.split("=", 1) for line in lines)

    def test_no_tag_in_the_registry_builds_every_image(self):
        self.assertEqual(self.run_script({}), {})

    def test_existing_tags_are_kept_with_their_digests(self):
        other = "sha256:" + "2" * 64
        got = self.run_script({f"usnewsmap-api:{SHA}": DIGEST, f"usnewsmap-ja-ocr:{SHA}": other})
        self.assertEqual(got, {"api": DIGEST, "ja_ocr": other})

    def test_another_commits_tag_does_not_count(self):
        self.assertEqual(self.run_script({f"usnewsmap-api:{'b' * 40}": DIGEST}), {})

    def test_an_answer_that_is_not_a_digest_counts_as_missing(self):
        self.assertEqual(self.run_script({f"usnewsmap-ingest:{SHA}": "null"}), {})

    def test_publish_keeps_existing_commit_tags_when_it_does_not_move_main(self):
        ci = (ROOT / ".github/workflows/ci.yml").read_text()
        publish = ci[ci.index("\n  publish:\n"):ci.index("\n  roll:\n")]
        have = publish[publish.index("id: have"):]
        self.assertRegex(have, r"if: steps\.head\.outputs\.current != 'true'\n\s+run: scripts/ci/commit-image-tags\.sh")
        builds = re.findall(r"if: steps\.have\.outputs\.(\w+) == ''\n\s+(?:id: api\n\s+)?uses: docker/build-push-action",
                            publish)
        self.assertEqual(builds, ["api", "ingest", "ja_ocr"])
        self.assertIn("subject-digest: ${{ steps.api.outputs.digest || steps.have.outputs.api }}", publish)


if __name__ == "__main__":
    unittest.main()
