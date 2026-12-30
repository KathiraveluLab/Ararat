"""Tests for claim renewal while the monitored launcher runs a service."""

import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest


ROOT = Path(__file__).resolve().parents[1]
MOJO = shutil.which("mojo")


@unittest.skipUnless(MOJO, "requires Mojo")
class TestLaunchMonitorRenewal(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.scratch = Path(directory.name)
        self.pid_file = self.scratch / "service.pid"
        self.done_file = self.scratch / "service.done"

    def service(self, seconds):
        script = self.scratch / "service.py"
        script.write_text(
            "from pathlib import Path\nimport os, time\n"
            f"Path({str(self.pid_file)!r}).write_text(str(os.getpid()))\n"
            f"time.sleep({seconds})\n"
            f"Path({str(self.done_file)!r}).touch()\n"
            "print('service output')\n",
            encoding="utf-8",
        )
        return script

    def run_probe(self, lease_ms, replies, script):
        process = subprocess.run(
            [MOJO, "-I", str(ROOT), str(ROOT / "tests" / "launcher_probe.mojo"),
             "neo4j", "local", str(script), str(lease_ms), replies],
            cwd=ROOT, capture_output=True, text=True, timeout=90,
        )
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        return process.stdout

    def assert_service_stopped(self):
        self.assertFalse(self.done_file.exists(), "service ran to the end")
        with self.assertRaises(ProcessLookupError):
            os.kill(int(self.pid_file.read_text()), 0)

    def test_renewal_error_is_retried_while_the_lease_lasts(self):
        output = self.run_probe(900, "ok,error,ok", self.service(1.2))
        self.assertIn("Could not renew worker claim, retrying: database unavailable", output)
        self.assertIn("RESULT True service output", output)
        self.assertTrue(self.done_file.exists())
        renewals = [line.split()[1] for line in output.splitlines() if line.startswith("RENEW ")]
        self.assertEqual(renewals[:3], ["ok", "error", "ok"])

    def test_service_starts_once_the_database_is_back(self):
        output = self.run_probe(900, "error,error,ok", self.service(0))
        self.assertEqual(output.count("Could not renew worker claim, retrying: database unavailable"), 2)
        self.assertIn("RESULT True service output", output)

    def test_service_does_not_start_without_a_confirmed_claim(self):
        for replies, reason in (
            ("error", "could not be renewed before it expired: database unavailable"),
            ("lost", "expired before service launch"),
        ):
            with self.subTest(replies):
                output = self.run_probe(900, replies, self.service(0))
                self.assertIn("RAISED Worker claim " + reason, output)
                self.assertFalse(self.pid_file.exists(), "the service was started")

    def test_service_is_stopped_before_the_lease_runs_out_when_renewal_keeps_failing(self):
        output = self.run_probe(900, "ok,error", self.service(20))
        self.assertIn("RAISED Worker claim could not be renewed before it expired: database unavailable", output)
        self.assertNotIn("RESULT", output)
        self.assert_service_stopped()

    def test_lost_claim_stops_the_service_without_retrying(self):
        output = self.run_probe(900, "ok,lost,ok", self.service(20))
        self.assertIn("RAISED Worker claim expired during service execution", output)
        renewals = [line.split()[1] for line in output.splitlines() if line.startswith("RENEW ")]
        self.assertEqual(renewals, ["ok", "lost"])
        self.assert_service_stopped()

    def test_claim_lost_after_a_renewal_error_is_not_retried_again(self):
        output = self.run_probe(900, "ok,error,lost,ok", self.service(20))
        self.assertIn("RAISED Worker claim expired during service execution", output)
        renewals = [line.split()[1] for line in output.splitlines() if line.startswith("RENEW ")]
        self.assertEqual(renewals, ["ok", "error", "lost"])
        self.assert_service_stopped()


if __name__ == "__main__":
    unittest.main()
