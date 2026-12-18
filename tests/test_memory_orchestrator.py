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


if __name__ == "__main__":
    unittest.main()
