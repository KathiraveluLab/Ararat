#!/usr/bin/env python3
"""
AraratOrchestrator is also driven straight from Mojo (run_use_cases.mojo), where the
workflow parser's checks do not run. These tests call it through a small probe.
"""

import os
import shutil
import subprocess
import unittest

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
MOJO = shutil.which("mojo")


@unittest.skipUnless(MOJO, "mojo binary not installed in host environment")
class TestMemoryOrchestratorAPI(unittest.TestCase):
    def probe_run(self, *args):
        res = subprocess.run(
            [MOJO, "run", "-I", ".", "tests/fixtures/memory_orchestrator_probe.mojo", *args],
            cwd=REPO, capture_output=True, text=True, timeout=300,
        )
        return res.returncode, (res.stdout or "") + (res.stderr or "")

    def test_duplicate_node_ids_are_rejected(self):
        # Node state is keyed by id, so a second node with the same id would never run.
        rc, out = self.probe_run("duplicate-id")
        self.assertNotEqual(rc, 0, msg=out)
        self.assertIn("Duplicate node ID: 0", out)
        self.assertNotIn("TRIGGER_EXECUTION", out)

    def test_any_join_mode_runs_on_one_healthy_source(self):
        rc, out = self.probe_run("join-mode", "ANY")
        self.assertEqual(rc, 0, msg=out)
        self.assertIn("Node 2 :: TRIGGER_EXECUTION", out)

    def test_unknown_join_mode_is_rejected(self):
        # Anything but ALL or ANY used to be scheduled as ALL without a word.
        for mode in ("any", "SOME"):
            with self.subTest(mode=mode):
                rc, out = self.probe_run("join-mode", mode)
                self.assertNotEqual(rc, 0, msg=out)
                self.assertIn("Unsupported join_mode '" + mode + "' for node ID 2", out)
                self.assertNotIn("TRIGGER_EXECUTION", out)

    def test_hot_swap_reorders_the_next_pass(self):
        rc, out = self.probe_run("hot-swap")
        self.assertEqual(rc, 0, msg=out)
        passes = []
        for line in out.splitlines():
            if line == "PASS":
                passes.append([])
            elif line.endswith(":: TRIGGER_EXECUTION"):
                passes[-1].append(int(line.split()[3]))
        # The original chain, the same chain reversed, then a loop whose closing edge
        # (2 -> 0) must be found again so that node 0 is not left waiting on node 2.
        self.assertEqual(passes, [[0, 1, 2], [2, 1, 0], [0, 1, 2]], msg=out)
        self.assertNotIn("Blocked downstream", out)

    def test_long_chain_listed_backwards_runs_in_one_sweep(self):
        # Each node is listed before its producer. A pass that rescans every node and every
        # hyperedge for each step takes minutes here; following the hyperedges takes milliseconds.
        n = 3000
        rc, out = self.probe_run("reversed-chain", str(n))
        self.assertEqual(rc, 0, msg=out[-2000:])
        ran = [int(line.split()[3]) for line in out.splitlines() if line.endswith(":: TRIGGER_EXECUTION")]
        self.assertEqual(ran, list(range(n)))
        self.assertNotIn("Blocked downstream", out)


if __name__ == "__main__":
    unittest.main()
