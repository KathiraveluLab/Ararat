"""
Comparing two versions of Ararat. The live test needs mojo with a C compiler, git, and an empty, disposable Neo4j in
ARARAT_RECOVERY_TEST_URI, like those in test_neo4j_worker_recovery.py.
"""

import contextlib
import io
import json
import math
import os
from pathlib import Path
import random
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts import compare_versions as versions  # noqa: E402
from scripts.paired_comparison import compare, interval, min_rounds, rank_sum_counts  # noqa: E402

URI = os.getenv("ARARAT_RECOVERY_TEST_URI")


class TestInterval(unittest.TestCase):
    def test_distribution_of_the_rank_sum(self):
        # With three ranks, only the sum 3 has two patterns: {3} and {1, 2}.
        self.assertEqual(rank_sum_counts(3), [1, 1, 1, 2, 1, 1, 1])
        for n in range(1, 12):
            self.assertEqual(sum(rank_sum_counts(n)), 2 ** n)

    def test_known_interval(self):
        # Critical value of the signed-rank test for n = 10 and 95%: 8, so 8 averages are left out at each end.
        values = list(range(1, 11))
        averages = sorted((values[i] + values[j]) / 2 for i in range(10) for j in range(i, 10))
        self.assertEqual(interval(values, 0.95), (5.5, averages[8], averages[-9]))

    def test_too_few_rounds_are_refused(self):
        self.assertEqual((min_rounds(0.95), min_rounds(0.99)), (6, 8))
        with self.assertRaisesRegex(ValueError, "needs at least 8 rounds, not 7"):
            interval([0.0] * 7)
        self.assertEqual(interval([1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0])[1:], (1.0, 8.0))

    def test_interval_holds_what_it_promises(self):
        """Skewed noise with a true ratio of 1.2. The interval may miss it in 1% of the cases, not in many more."""
        source, missed = random.Random(7), 0
        for _ in range(1000):
            differences = [math.log(1.2) + source.expovariate(1) - source.expovariate(1) for _ in range(10)]
            low, high = interval(differences)[1:]
            missed += not low <= math.log(1.2) <= high
        self.assertLess(missed, 25)

    def test_verdicts(self):
        base = [100.0, 101, 99, 100, 102, 98, 100, 101, 99, 100]
        noisy = [60.0, 180, 95, 140, 70, 130, 90, 160, 80, 120]
        for head, margin, verdict in (
            ([x * 1.3 for x in base], 0.1, "slower"), ([x * 0.5 for x in base], 0.1, "faster"),
            ([x * 1.03 for x in base], 0.1, "same"), ([x * 1.03 for x in base], 0.01, "slower"),
            (noisy, 0.1, "unclear"),
        ):
            with self.subTest(verdict=verdict, margin=margin):
                self.assertEqual(compare(base, head, margin).verdict, verdict)
        # One stalled round makes ten rounds undecided, but does not matter in the default of 15.
        self.assertEqual(compare(base, [*base[:9], 5000.0], 0.1).verdict, "unclear")
        rounds = versions.parse_arguments(["0.0.2"]).rounds
        self.assertEqual(compare([100.0] * rounds, [5000.0] + [100.0] * (rounds - 1), 0.1).verdict, "same")


class TestResults(unittest.TestCase):
    def test_differences_name_the_value(self):
        old = versions.flatten({"score": 597.4, "steps": [{"tier": "EDGE"}, {"tier": "FOG"}], "only_old": 1})
        new = versions.flatten({"score": 597.4 + 1e-12, "steps": [{"tier": "EDGE"}, {"tier": "CLOUD"}], "only_new": 1})
        self.assertEqual(versions.differences(old, new), (["steps.1.tier: FOG -> CLOUD"], 3))
        self.assertFalse(versions.is_equal(True, 1.5))

    def test_published_files_still_have_the_expected_sections(self):
        """Without this, a renamed section would silently leave nothing to compare."""
        found = versions.published_results(ROOT)
        self.assertEqual(set(found), set(versions.PUBLISHED))
        for name, values in found.items():
            self.assertGreater(len(values), 8, name)
        self.assertEqual(found["policy_results.json"]["continuum_spillover.fg_final_mean_lat_ms"], 15.5)
        self.assertEqual(found["benchmark_results.json"]["eu12_selected_city"], "Paris")

    def test_report_and_exit_code(self):
        def report(different, head):
            times = {"Step": ([10.0] * 10, [head] * 10)}
            trips = {"Step": [3, 4.25], "In memory": [0, 0]}
            checks = {"0.0.2 and HEAD": (different, 30)}
            base, new = (type("Version", (), {"ref": ref, "commit": "c" * 40}) for ref in ("0.0.2", "HEAD"))
            with patch.object(versions, "run", return_value="Mojo"):
                return versions.build_report(base, new, times, trips, checks, 10, 0.1, "5.26")

        text = versions.format_report(report([], 13.0))
        self.assertRegex(text, r"Step +10\.000 +13\.000 +\+30% +\+30% to \+30%  slower\n")
        self.assertIn("Placement results in 0.0.2 and HEAD: all 30 equal\n", text)
        self.assertNotIn("unclear", text)
        self.assertRegex(text, r"\nRound trips to Neo4j +base +head\nStep +3 +4\.25\n\n")
        self.assertNotIn("In memory", text)
        text = versions.format_report(report([f"x.{i}: 1 -> 2" for i in range(12)], 10.0))
        self.assertIn("12 of 30 differ\n   x.0: 1 -> 2\n", text)
        self.assertIn("   ... and 2 more\n", text)

    def test_arguments(self):
        for arguments, message in (
            (["0.0.2", "--rounds", "7"], "--rounds must be at least 8"),
            (["0.0.2", "--margin", "0"], "--margin must be between 0 and 10"),
            (["0.0.2", "--only", "speed"], "invalid choice: 'speed'"),
        ):
            error = io.StringIO()
            with self.subTest(message=message), contextlib.redirect_stderr(error), self.assertRaises(SystemExit):
                versions.parse_arguments(arguments)
            self.assertIn(message, error.getvalue())


@unittest.skipUnless(URI and shutil.which("mojo") and shutil.which("git"), "requires ARARAT_RECOVERY_TEST_URI, mojo and git")
class TestLive(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from neo4j import GraphDatabase

        cls.environment = {
            "NEO4J_URI": URI, "NEO4J_USER": os.getenv("ARARAT_RECOVERY_TEST_USER", "neo4j"),
            "NEO4J_PASSWORD": os.environ["ARARAT_RECOVERY_TEST_PASSWORD"],
        }
        auth = (cls.environment["NEO4J_USER"], cls.environment["NEO4J_PASSWORD"])
        cls.driver = GraphDatabase.driver(URI, auth=auth, notifications_min_severity="OFF")
        cls.addClassCleanup(cls.driver.close)

    def query(self, cypher):
        with self.driver.session() as session:
            return session.run(cypher).data()

    def compare(self, *arguments):
        process = subprocess.run(
            [sys.executable, ROOT / "scripts" / "compare_versions.py", *map(str, arguments)],
            cwd=ROOT, env={**os.environ, **self.environment}, capture_output=True, text=True, timeout=600,
        )
        return process.returncode, process.stdout, process.stderr

    def test_every_measurement_works_and_leaves_nothing_behind(self):
        with TemporaryDirectory() as scratch:
            directory = Path(scratch)
            database = versions.Database.__new__(versions.Database)
            database.driver = self.driver
            with patch.dict(os.environ, self.environment):
                version = versions.Version("HEAD", directory / "head")
                service = directory / "service.py"
                service.write_text("print('done')")
                self.addCleanup(database.reset)
                times = {}
                jobs = [(key, 3) for _, key, _ in versions.WORKLOADS]
                jobs += [(key, 0) for key in (*versions.WORKER_WORKLOADS, "http")]
                for workload, repeats in jobs:
                    times.update(versions.one_round(version, database, workload, repeats, service))
            self.assertEqual(len(times), len(versions.WORKLOADS) + len(versions.WORKER_WORKLOADS) + 3)
            self.assertGreater(min(times.values()), 0)
            self.query("CREATE CONSTRAINT left_behind IF NOT EXISTS FOR (n:Other) REQUIRE n.id IS UNIQUE")
            self.assertGreater(len(database.indexes()), 5)
            database.reset()
            self.assertEqual(database.indexes(), {})
            # A lost or repeated task must not end up as a good time.
            with self.assertRaisesRegex(versions.CompareError, "Each task has to run exactly once"):
                versions.check_records(version, database, versions.WORKER_TASKS)

    def test_a_version_is_the_same_as_itself(self):
        with TemporaryDirectory() as scratch:
            output = Path(scratch) / "report.json"
            code, text, error = self.compare("HEAD", "HEAD", "--rounds", 8, "--only", "cycle_check", "--margin", 9, "--json", output)
            self.assertEqual(code, 0, text + error)
            report = json.loads(output.read_text(encoding="utf-8"))
        self.assertEqual(report["round_trips"], {"Check for cycles": {"base": 2, "head": 2}})
        row, = report["times"].values()
        self.assertEqual((row["verdict"], len(row["samples"]["base"]), len(row["samples"]["head"])), ("same", 8, 8))
        self.assertTrue(all(check["compared"] and not check["different"] for check in report["results"].values()), text)
        self.assertEqual(self.query("MATCH (n) RETURN count(n) AS n"), [{"n": 0}])

    def test_problems_are_explained(self):
        code, _, error = self.compare("no-such-version")
        self.assertEqual(code, 2)
        self.assertIn("'no-such-version' is not a commit, branch or tag here", error)
        self.addCleanup(self.query, "MATCH (n:Mine) DELETE n")
        self.query("CREATE (:Mine)")
        code, _, error = self.compare("HEAD")
        self.assertEqual(code, 2)
        self.assertIn("is not empty", error)
        self.assertEqual(self.query("MATCH (n:Mine) RETURN count(n) AS n"), [{"n": 1}])


if __name__ == "__main__":
    unittest.main()
