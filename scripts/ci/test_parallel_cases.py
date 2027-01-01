"""scripts/ci/parallel_cases.py, and the split of test_changes.py's cases over two modules."""
import sys
import threading
import unittest
from collections import Counter
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import parallel_cases  # noqa: E402
import test_changes  # noqa: E402
import test_changes_build_inputs  # noqa: E402


def outcomes():
    """A new case class with every kind of outcome, and the names of the cases that ran."""
    ran = []

    class Outcomes(unittest.TestCase):
        def setUp(self):
            ran.append(self._testMethodName)

        def test_error(self):
            raise OSError("broken")

        def test_failure(self):
            self.fail("wrong")

        def test_pass(self):
            pass

        def test_skip(self):
            self.skipTest("not here")

        def test_subtests(self):
            for n in range(4):
                with self.subTest(n=n):
                    self.assertEqual(n % 2, 0)

        @unittest.expectedFailure
        def test_expected(self):
            self.fail("known")

        @unittest.expectedFailure
        def test_unexpected(self):
            pass

    return Outcomes, ran


def ids(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from ids(item)
        else:
            yield item.id()


class Parallel(unittest.TestCase):
    def summary(self, suite_class):
        case, ran = outcomes()
        result = suite_class(unittest.defaultTestLoader.loadTestsFromTestCase(case)).run(unittest.TestResult())
        self.assertEqual(Counter(ran), Counter(unittest.defaultTestLoader.getTestCaseNames(case)))
        return {"ran": result.testsRun, "ok": result.wasSuccessful(),
                "unexpected": [test.id() for test in result.unexpectedSuccesses],
                **{kind: [(test.id(), text.strip().splitlines()[-1]) for test, text in getattr(result, kind)]
                   for kind in ("errors", "failures", "skipped", "expectedFailures")}}

    def test_every_outcome_is_reported_as_a_serial_run_reports_it(self):
        serial = self.summary(unittest.TestSuite)
        self.assertEqual(serial["ran"], 7)
        self.assertEqual(len(serial["failures"]), 3)
        self.assertFalse(serial["ok"])
        self.assertEqual(self.summary(parallel_cases.ParallelSuite), serial)

    def test_failfast_starts_no_case_after_a_failure(self):
        for first, last in (("test_failure", "test_pass"), ("test_subtests", "test_pass")):
            with self.subTest(first=first):
                case, ran = outcomes()
                result = unittest.TestResult()
                result.failfast = True
                parallel_cases.ParallelSuite([case(first), case(last)]).run(result)
                self.assertEqual((ran, result.testsRun, len(result.failures)), ([first], 1, 1))

    def test_cases_run_at_the_same_time(self):
        together = threading.Barrier(2, timeout=60)

        class Meet(unittest.TestCase):
            def test_a(self):
                together.wait()

            def test_b(self):
                together.wait()

        with patch.object(parallel_cases, "workers", return_value=2):
            suite = parallel_cases.ParallelSuite(unittest.defaultTestLoader.loadTestsFromTestCase(Meet))
            result = suite.run(unittest.TestResult())
        self.assertEqual((result.testsRun, result.errors), (2, []))


class ChangesSplit(unittest.TestCase):
    def test_every_changes_case_is_in_exactly_one_of_the_two_modules(self):
        loader = unittest.defaultTestLoader
        classes = [value for value in vars(test_changes).values()
                   if isinstance(value, type) and issubclass(value, unittest.TestCase)]
        written = Counter(case.id() for value in classes for case in loader.loadTestsFromTestCase(value))
        rest = Counter(ids(test_changes.load_tests(loader, None, None)))
        build_inputs = Counter(ids(test_changes_build_inputs.load_tests(loader, None, None)))
        self.assertGreater(len(build_inputs), 0)
        self.assertEqual(rest + build_inputs, written)
        self.assertEqual(set(written.values()), {1})

    def test_the_parallel_cases_need_no_class_or_module_set_up(self):
        for name in ("setUpClass", "tearDownClass"):
            self.assertNotIn(name, vars(test_changes.BuildInputs))
        for name in ("setUpModule", "tearDownModule"):
            self.assertFalse(hasattr(test_changes, name))


if __name__ == "__main__":
    unittest.main()
