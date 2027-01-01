"""Run a module's unittest cases several at a time.

For cases that spend their time waiting on child processes and share nothing: each works in its own
temporary directory, and none changes this process's environment or working directory. The
module's load_tests returns ParallelSuite(cases) instead of a TestSuite. Each case runs once, and
its outcome reaches the caller's result in the order of the cases, as from a serial run.
"""
import os
import unittest
from concurrent.futures import ThreadPoolExecutor

# Two CI jobs can share one machine, so a module doesn't take every processor.
MOST_WORKERS = 4
OUTCOMES = ("addSuccess", "addError", "addFailure", "addSkip", "addExpectedFailure",
            "addUnexpectedSuccess", "addSubTest", "addDuration")


def workers() -> int:
    return max(1, min(MOST_WORKERS, len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity")
                      else os.cpu_count() or 1))


class Recorder(unittest.TestResult):
    """Keeps one case's outcome calls, so they can be made again on another result."""

    def __init__(self):
        super().__init__()
        self.calls = []


def _record(name):
    def outcome(self, *args):
        self.calls.append((name, args))
    return outcome


for _name in OUTCOMES:
    setattr(Recorder, _name, _record(_name))


def run_case(case) -> list:
    recorder = Recorder()
    case.run(recorder)
    return recorder.calls


class ParallelSuite(unittest.TestSuite):
    """A flat suite of cases without setUpClass or setUpModule, which it would not call."""

    def run(self, result, debug=False):
        # With unittest -f, nothing may start after a failure, so the cases run one at a time.
        if getattr(result, "failfast", False):
            return super().run(result, debug)
        cases = list(self)
        pool = ThreadPoolExecutor(workers())
        try:
            for case, calls in zip(cases, pool.map(run_case, cases), strict=True):
                if result.shouldStop:
                    break
                result.startTest(case)
                for name, args in calls:
                    # addDuration is newer than some Pythons' results.
                    getattr(result, name, lambda *_: None)(*args)
                result.stopTest(case)
        finally:
            pool.shutdown(cancel_futures=True)
        return result
