"""The pure parts of scripts/ci/ocr-engine-cgroup-smoke.py: image ids, cgroup limits and the
conformance output check. Nothing here starts Podman or reads the real /sys/fs/cgroup."""
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path


def load(name):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


smoke = load("ocr-engine-cgroup-smoke")
DIGEST = "ab" * 32
CASES = ["hello", "text_line", "tesseract_dpi", "blank_page", "corrupt_image", "unknown_profile",
         "deadline", "deadline_cgroup", "protocol", "stdout_noise", "oversized_output",
         "stdin_eof", "contract_n_minus_1"]


def output(cases=CASES, outcomes=None, summary=None, noise=()):
    outcomes = outcomes or {}
    lines = list(noise)
    lines += [json.dumps({"case": c, "outcome": outcomes.get(c, "pass")}) for c in cases]
    lines.append(json.dumps(summary if summary is not None else {"passed": len(cases), "failed": 0}))
    return "\n".join(lines)


class NormalizeImageId(unittest.TestCase):
    def test_adds_or_keeps_the_sha256_prefix(self):
        self.assertEqual(smoke.normalize_image_id(DIGEST), f"sha256:{DIGEST}")
        self.assertEqual(smoke.normalize_image_id(f"sha256:{DIGEST}"), f"sha256:{DIGEST}")

    def test_rejects_anything_that_is_not_a_full_lowercase_digest(self):
        for bad in ("", "sha256:", DIGEST[:-1], DIGEST + "0", DIGEST.upper(), "g" * 64,
                    f"sha512:{DIGEST}", f" {DIGEST}", f"sha256:sha256:{DIGEST}", "localhost/test:latest"):
            with self.subTest(bad=bad), self.assertRaises(RuntimeError):
                smoke.normalize_image_id(bad)


class CgroupLimit(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.scope = self.root / "machine.slice" / "libpod-abc123.scope"
        self.leaf = self.scope / "container"
        self.leaf.mkdir(parents=True)

    def limit(self, resource="memory.max", leaf=None, container="abc123"):
        return smoke.cgroup_limit(leaf or self.leaf, container, resource, root=self.root)

    def test_the_tightest_limit_between_leaf_and_scope_wins(self):
        (self.leaf / "memory.max").write_text("536870912\n")
        (self.scope / "memory.max").write_text("268435456\n")
        (self.root / "memory.max").write_text("1\n")  # above the scope: never consulted
        self.assertEqual(self.limit(), 268435456)

    def test_max_means_no_limit_at_that_level(self):
        (self.leaf / "pids.max").write_text("max\n")
        (self.scope / "pids.max").write_text("64\n")
        self.assertEqual(self.limit("pids.max"), 64)

    def test_every_level_unlimited_or_absent_reports_max(self):
        (self.scope / "pids.max").write_text("max\n")
        self.assertEqual(self.limit("pids.max"), "max")
        self.assertEqual(self.limit("memory.max"), "max")  # no file anywhere

    def test_a_leaf_outside_the_root_is_refused(self):
        with tempfile.TemporaryDirectory() as other:
            with self.assertRaisesRegex(RuntimeError, "outside"):
                self.limit(leaf=Path(other))

    def test_a_tree_without_the_podman_scope_is_refused(self):
        with self.assertRaisesRegex(RuntimeError, "no Podman scope"):
            self.limit(container="other")

    def test_a_scope_of_another_container_is_not_accepted(self):
        (self.scope / "memory.max").write_text("1\n")
        with self.assertRaises(RuntimeError):
            self.limit(container="abc12")

    def test_a_non_numeric_limit_is_an_error_not_a_silent_skip(self):
        (self.leaf / "memory.max").write_text("lots\n")
        with self.assertRaises(ValueError):
            self.limit()


class ValidateCaseOutput(unittest.TestCase):
    def test_a_clean_run_returns_every_case(self):
        cases = smoke.validate_case_output(output())
        self.assertEqual([c["case"] for c in cases], CASES)

    def test_non_json_noise_between_lines_is_ignored(self):
        self.assertEqual(len(smoke.validate_case_output(output(noise=["starting", "{not json", ""]))), len(CASES))

    def test_the_two_environment_dependent_cases_may_skip(self):
        out = output(outcomes={"deadline_cgroup": "skip", "contract_n_minus_1": "skip"})
        self.assertEqual(len(smoke.validate_case_output(out)), len(CASES))

    def test_any_other_case_that_does_not_pass_fails(self):
        for case in set(CASES) - {"deadline_cgroup", "contract_n_minus_1"}:
            with self.subTest(case=case), self.assertRaisesRegex(RuntimeError, "did not pass"):
                smoke.validate_case_output(output(outcomes={case: "skip"}))

    def test_the_deadline_case_must_itself_pass(self):
        with self.assertRaisesRegex(RuntimeError, "did not pass"):
            smoke.validate_case_output(output(outcomes={"deadline": "fail"}))

    def test_a_missing_or_extra_case_fails(self):
        with self.assertRaisesRegex(RuntimeError, "unexpected conformance cases"):
            smoke.validate_case_output(output(cases=CASES[:-1]))
        with self.assertRaisesRegex(RuntimeError, "unexpected conformance cases"):
            smoke.validate_case_output(output(cases=CASES + ["extra"]))

    def test_a_missing_or_failing_summary_fails(self):
        for summary in (None, {"passed": 0, "failed": 0}, {"passed": 12, "failed": 1}):
            with self.subTest(summary=summary), self.assertRaisesRegex(RuntimeError, "conformance failed"):
                out = output(summary=summary) if summary is not None else "\n".join(output().splitlines()[:-1])
                smoke.validate_case_output(out)

    def test_empty_output_fails(self):
        with self.assertRaises(RuntimeError):
            smoke.validate_case_output("")


if __name__ == "__main__":
    unittest.main()
