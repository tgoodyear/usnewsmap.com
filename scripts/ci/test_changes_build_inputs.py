"""The BuildInputs cases of test_changes.py, as a module of their own.

scripts/ci/run-unit-tests.py gives each module to one shard, and test_changes.py took longer than a
third of all the script tests together, which no balance of the shards could hide. Its largest
class runs from here, in whichever shard the weights choose; test_changes.py leaves it out. The
cases run several at a time: each works in its own copy of the scratch clone.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_changes  # noqa: E402
from parallel_cases import ParallelSuite  # noqa: E402


def load_tests(loader, tests, pattern):
    return ParallelSuite(loader.loadTestsFromTestCase(test_changes.BuildInputs))


if __name__ == "__main__":
    import unittest

    unittest.main()
