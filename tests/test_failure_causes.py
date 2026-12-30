"""Tests that a failed service is reported with its cause, whichever backend ran it."""

import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest


ROOT = Path(__file__).resolve().parents[1]
MOJO = shutil.which("mojo")
BACKENDS = ("memory", "neo4j")


@unittest.skipUnless(MOJO, "requires Mojo")
class TestFailureCauses(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        directory = TemporaryDirectory()
        cls.addClassCleanup(directory.cleanup)
        cls.shared = Path(directory.name)

    def setUp(self):
        directory = TemporaryDirectory(dir=self.shared)
        self.addCleanup(directory.cleanup)
        self.scratch = Path(directory.name)

    def service(self, code):
        script = self.scratch / "service.py"
        script.write_text(code, encoding="utf-8")
        return script

    def run_mojo(self, *arguments, **environment):
        return subprocess.run(
            [MOJO, "-I", str(ROOT), *map(str, arguments)], cwd=ROOT, env=dict(os.environ, **environment),
            capture_output=True, text=True, timeout=120,
        )

    def launch(self, backend, image, platform="local", **environment):
        process = self.run_mojo(ROOT / "tests" / "launcher_probe.mojo", backend, platform, image, **environment)
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        return process.stdout

    @staticmethod
    def shown_stderr(output):
        return [line.removeprefix("      | ") for line in output.splitlines() if line.startswith("      | ")]

    def test_exception_is_reported_with_its_traceback(self):
        cause = "exit code 1: ValueError: reading out of range"
        image = self.service("raise ValueError('reading out of range')\n")
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                output = self.launch(backend, image)
                self.assertIn(f"\nRESULT False {cause}\n", output)
                self.assertIn(f"ERROR: All 3 attempts failed for {image}: {cause}\n", output)
                for attempt in (1, 2, 3):
                    self.assertIn(f"Attempt {attempt}/3 failed: {cause}\n", output)
                # The traceback is printed once, not for every attempt.
                self.assertEqual(output.count("Last lines of stderr:"), 1)
                shown = self.shown_stderr(output)
                self.assertEqual(shown[0], "Traceback (most recent call last):")
                self.assertEqual(shown[-1], "ValueError: reading out of range")

    def test_service_that_fails_silently_is_reported_by_its_exit_code(self):
        image = self.service("raise SystemExit(3)\n")
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                output = self.launch(backend, image)
                self.assertIn("\nRESULT False exit code 3\n", output)
                self.assertNotIn("Last lines of stderr", output)

    def test_killed_service_is_reported_by_its_signal(self):
        code = (
            "import os, signal, sys\n"
            "print('allocating the model', file=sys.stderr, flush=True)\n"
            "os.kill(os.getpid(), signal.SIGKILL)\n"
        )
        image = self.service(code)
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                output = self.launch(backend, image)
                self.assertIn("\nRESULT False killed by signal 9 (SIGKILL): allocating the model\n", output)

    def test_attempts_that_fail_differently_are_each_reported(self):
        count = self.scratch / "count"
        code = (
            "from pathlib import Path\n"
            f"count = Path({str(count)!r})\n"
            "attempt = int(count.read_text()) + 1 if count.exists() else 1\n"
            "count.write_text(str(attempt % 3))\n"
            "raise SystemExit(f'failure number {attempt}')\n"
        )
        image = self.service(code)
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                output = self.launch(backend, image)
                for attempt in (1, 2, 3):
                    self.assertIn(f"Attempt {attempt}/3 failed: exit code 1: failure number {attempt}\n", output)
                self.assertEqual(self.shown_stderr(output), ["failure number 3"])

    def test_service_that_recovers_still_succeeds(self):
        count = self.scratch / "count"
        code = (
            "from pathlib import Path\n"
            f"count = Path({str(count)!r})\n"
            "if not count.exists():\n"
            "    count.touch()\n"
            "    raise SystemExit('sensor is warming up')\n"
            "count.unlink()\n"
            "print('service output')\n"
        )
        image = self.service(code)
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                output = self.launch(backend, image)
                self.assertIn("Attempt 1/3 failed: exit code 1: sensor is warming up\n", output)
                self.assertIn("\nRESULT True service output\n", output)
                self.assertNotIn("Last lines of stderr", output)

    def test_stderr_that_is_not_utf8_does_not_hide_the_failure(self):
        code = "import sys\nsys.stderr.buffer.write(b'temp\\xe9rature too high\\n')\nraise SystemExit(4)\n"
        image = self.service(code)
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                output = self.launch(backend, image)
                self.assertIn("\nRESULT False exit code 4: temp\N{REPLACEMENT CHARACTER}rature too high\n", output)

    def test_stderr_that_is_not_utf8_does_not_fail_a_service_that_succeeds(self):
        code = "import sys\nsys.stderr.buffer.write(b'\\xff\\xfe\\n')\nprint('service output')\n"
        image = self.service(code)
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                output = self.launch(backend, image)
                self.assertIn("\nRESULT True service output\n", output)
                self.assertNotIn("failed", output)

    def test_long_stderr_is_shortened(self):
        code = (
            "import sys\n"
            "for number in range(100):\n"
            "    print('line', number, file=sys.stderr)\n"
            "raise SystemExit('x' * 1000)\n"
        )
        image = self.service(code)
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                output = self.launch(backend, image)
                self.assertIn(f"\nRESULT False exit code 1: {'x' * 300}\n", output)
                shown = self.shown_stderr(output)
                self.assertEqual(shown[:-1], [f"line {number}" for number in range(81, 100)])

    def test_missing_container_runtime_is_named(self):
        self.scratch.joinpath("bin").mkdir()
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                # Mojo needs its own folder on PATH, but nothing else.
                path = f"{self.scratch / 'bin'}{os.pathsep}{Path(MOJO).parent}"
                if shutil.which("docker", path=path):
                    self.skipTest("docker is installed next to Mojo")
                output = self.launch(backend, "sensor-image", platform="docker", PATH=path)
                self.assertRegex(output, r"\nRESULT False .*No such file or directory: 'docker'\n")

    def test_stderr_of_a_long_running_service_does_not_fill_the_disk(self):
        # The service reports how large the file behind its own stderr is after writing 24 MiB to it.
        code = (
            "import os, sys, time\n"
            "for _ in range(12):\n"
            "    sys.stderr.write(('x' * 1023 + '\\n') * 2048)\n"
            "    time.sleep(0.1)\n"
            "time.sleep(0.3)\n"
            "raise SystemExit(f'size {os.fstat(2).st_size}')\n"
        )
        output = self.launch("neo4j", self.service(code))
        size = int(output.rsplit("RESULT False exit code 1: size ", 1)[1].splitlines()[0])
        self.assertLess(size, 4 * 1024 * 1024)

    def test_container_runtime_gets_an_argument_list(self):
        # Prints its name and its arguments, except the container name, which is new for every attempt.
        script = "#!/bin/sh\necho \"${0##*/}\"\nfor a; do case $a in --name=*) ;; *) echo \"[$a]\";; esac; done\n"
        folder = self.scratch / "bin"
        folder.mkdir()
        path = f"{folder}{os.pathsep}{os.environ['PATH']}"
        for name in ("docker", "apptainer", "singularity"):  # Singularity comes last: it is preferred once it is there.
            (folder / name).write_text(script, encoding="utf-8")
            (folder / name).chmod(0o755)
            options = "[--rm]\n" if name == "docker" else ""
            for backend in BACKENDS:
                with self.subTest(name=name, backend=backend):
                    platform = "apptainer" if name == "singularity" else name
                    output = self.launch(backend, "lab/model.sif; echo hacked", platform=platform, PATH=path)
                    self.assertIn(f"\n{name}\n[run]\n{options}[lab/model.sif; echo hacked]\n", output)

    def test_shell_characters_in_a_script_name_are_not_run(self):
        for backend in BACKENDS:
            with self.subTest(backend):
                output = self.launch(backend, "missing.py; echo hacked")
                self.assertNotIn("\nhacked\n", output)
                self.assertRegex(output, r"can't open file '.*missing\.py; echo hacked'")

    def test_cli_summary_names_the_cause(self):
        workflow = self.scratch / "workflow.yaml"
        workflow.write_text(
            "nodes:\n"
            f"  - {{id: 0, name: Sensor, platform: local, image: {self.service('raise SystemExit(5)')}}}\n"
            "edges: []\n",
            encoding="utf-8",
        )
        process = self.run_mojo("main.mojo", workflow, "--iterations", "1")
        self.assertNotEqual(process.returncode, 0)
        self.assertIn("-> Node 0 (Sensor) failed in iteration 1: exit code 5\n", process.stdout)


if __name__ == "__main__":
    unittest.main()
