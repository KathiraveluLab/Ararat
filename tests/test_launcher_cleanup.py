"""Tests for what the launcher stops when a worker loses its claim or a service runs into its timeout."""

import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest


ROOT = Path(__file__).resolve().parents[1]
MOJO = shutil.which("mojo")
CLAIM_LOST = "RAISED Worker claim expired during service execution"

# Appends to a file while it runs, so a test can tell whether it is still running. Ends by itself after 30 s.
BEAT = """
import os, sys, time
with open(sys.argv[1] + ".pid", "w") as pid:
    pid.write(str(os.getpid()))
until = time.monotonic() + 30
while time.monotonic() < until:
    with open(sys.argv[1], "a") as beats:
        beats.write(".")
    time.sleep(0.02)
"""

# Stands in for the Docker CLI. As with the real one, the container is not a child of `docker run`
# and does not get its environment, so only `docker rm` stops it.
DOCKER = """#!{python}
import json, os, pathlib, signal, subprocess, sys
state = pathlib.Path({state!r})
with (state / "calls").open("a") as calls:
    calls.write(json.dumps(sys.argv[1:]) + "\\n")
if sys.argv[1] == "rm":
    if (state / "rm_fails").exists():
        sys.exit("Cannot connect to the Docker daemon")
    os.kill(int((state / sys.argv[-1]).read_text()), signal.SIGKILL)
    sys.exit(0)
if sys.argv[-1] == "failing-image":
    sys.exit(1)
name = next(argument for argument in sys.argv if argument.startswith("--name=")).removeprefix("--name=")
container = subprocess.Popen(
    [sys.executable, str(state / "beat.py"), str(state / "container")], env={{}}, start_new_session=True,
)
(state / name).write_text(str(container.pid))
container.wait()
"""


@unittest.skipUnless(MOJO and sys.platform == "linux", "requires Mojo on Linux")
class TestStoppedServices(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(self.stop_beats)
        self.scratch = Path(directory.name)
        self.lost = self.scratch / "claim_lost"
        self.beat = self.scratch / "beat.py"
        self.beat.write_text(BEAT, encoding="utf-8")

    def stop_beats(self):
        """Stop what a test left running. It would still write to the directory while that is deleted."""
        for path in self.scratch.glob("*.pid"):
            try:
                os.kill(int(path.read_text()), signal.SIGKILL)
            except ProcessLookupError:
                pass
        time.sleep(0.1)

    def start(self, platform, image, *policy, backend="neo4j", **options):
        worker = subprocess.Popen(
            [MOJO, "-I", str(ROOT), str(ROOT / "tests" / "launcher_probe.mojo"),
             backend, platform, str(image), "300", f"file:{self.lost}", *map(str, policy)],
            cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, **options,
        )
        self.addCleanup(worker.communicate)
        self.addCleanup(worker.kill)
        return worker

    def output(self, worker):
        return worker.communicate(timeout=60)[0]

    def wait_for_beat(self, *names):
        until = time.monotonic() + 60
        while not all((self.scratch / name).exists() for name in names):
            self.assertLess(time.monotonic(), until, "service did not start")
            time.sleep(0.02)

    def is_running(self, name):
        path = self.scratch / name
        before = path.stat().st_size
        time.sleep(0.5)
        return path.stat().st_size > before

    def service(self, ending):
        """A service that starts a child, and a second one in a session of its own whose parent exits."""
        script = self.scratch / "service.py"
        beat = f"[sys.executable, {str(self.beat)!r}, "
        script.write_text(
            "import subprocess, sys, time\nfrom pathlib import Path\n"
            f"subprocess.Popen({beat}{str(self.scratch / 'child')!r}])\n"
            "subprocess.run([sys.executable, '-c', 'import subprocess, sys; "
            "subprocess.Popen(sys.argv[1:], start_new_session=True)', "
            f"*{beat}{str(self.scratch / 'detached')!r}]])\n"
            f"while not all(Path({str(self.scratch)!r}, name).exists() for name in ('child', 'detached')):\n"
            "    time.sleep(0.02)\n"
            f"{ending}\n",
            encoding="utf-8",
        )
        return script

    def install_docker(self):
        folder = self.scratch / "bin"
        folder.mkdir()
        docker = folder / "docker"
        docker.write_text(DOCKER.format(python=sys.executable, state=str(self.scratch)), encoding="utf-8")
        docker.chmod(0o755)
        return dict(os.environ, PATH=f"{folder}{os.pathsep}{os.environ['PATH']}")

    def docker_calls(self):
        return [json.loads(line) for line in (self.scratch / "calls").read_text().splitlines()]

    def test_every_process_of_the_service_is_stopped(self):
        bystander = subprocess.Popen([sys.executable, str(self.beat), str(self.scratch / "bystander")])
        self.addCleanup(bystander.wait)
        self.addCleanup(bystander.kill)
        worker = self.start("local", self.service("time.sleep(30)"))
        self.wait_for_beat("child", "detached", "bystander")
        self.lost.touch()
        self.assertIn(CLAIM_LOST, self.output(worker))
        self.assertFalse(self.is_running("child"))
        self.assertFalse(self.is_running("detached"))
        self.assertTrue(self.is_running("bystander"), "a process of another program was stopped")

    def test_every_process_is_stopped_after_a_timeout(self):
        for backend in ("memory", "neo4j"):
            with self.subTest(backend):
                self.stop_beats()
                for name in ("child", "detached"):
                    (self.scratch / name).unlink(missing_ok=True)
                service = self.service("print('reading sensor', file=sys.stderr, flush=True)\ntime.sleep(30)")
                output = self.output(self.start("local", service, 3_000, 1, 0, backend=backend))
                self.assertIn("RESULT False timed out after 3 s: reading sensor", output)
                self.assertFalse(self.is_running("child"))
                self.assertFalse(self.is_running("detached"))

    def test_container_is_removed_after_each_timeout(self):
        environment = self.install_docker()
        for backend in ("memory", "neo4j"):
            with self.subTest(backend):
                (self.scratch / "calls").unlink(missing_ok=True)
                worker = self.start("docker", "sensor-image", 1_500, 2, 0, backend=backend, env=environment)
                self.assertIn("RESULT False timed out after 1.5 s", self.output(worker))
                self.assertFalse(self.is_running("container"))
                calls = self.docker_calls()
                self.assertEqual([call[0] for call in calls], ["run", "rm", "run", "rm"])
                for run, remove in (calls[:2], calls[2:]):
                    self.assertEqual(remove, ["rm", "--force", run[1].removeprefix("--name=")])

    def test_background_process_of_a_completed_service_is_left_alone(self):
        worker = self.start("local", self.service("print('service output')"), start_new_session=True)
        self.wait_for_beat("child", "detached")
        self.assertIn("RESULT True service output", self.output(worker))
        self.assertTrue(self.is_running("child"))

    def test_ctrl_c_still_stops_the_service_with_the_worker(self):
        # A terminal sends SIGINT to the whole process group, so the service has to stay in the worker's group.
        worker = self.start("local", self.service("time.sleep(30)"), start_new_session=True)
        self.wait_for_beat("child")
        os.killpg(worker.pid, signal.SIGINT)
        self.output(worker)
        self.assertNotEqual(worker.returncode, 0)
        self.assertFalse(self.is_running("child"))

    def test_docker_container_is_removed(self):
        worker = self.start("docker", "sensor-image", env=self.install_docker())
        self.wait_for_beat("container")
        self.lost.touch()
        self.assertIn(CLAIM_LOST, self.output(worker))
        self.assertFalse(self.is_running("container"))
        run, remove = self.docker_calls()
        name = run[1].removeprefix("--name=")
        self.assertEqual(run, ["run", f"--name={name}", "--rm", "sensor-image"])
        self.assertEqual(remove, ["rm", "--force", name])

    def test_failure_to_remove_the_container_does_not_hide_the_lost_claim(self):
        environment = self.install_docker()
        (self.scratch / "rm_fails").touch()
        worker = self.start("docker", "sensor-image", env=environment)
        self.wait_for_beat("container")
        self.lost.touch()
        output = self.output(worker)
        self.assertRegex(output, r"Could not remove container ararat-\w+: Cannot connect to the Docker daemon")
        self.assertIn(CLAIM_LOST, output)

    def test_each_docker_attempt_has_its_own_container_name(self):
        worker = self.start("docker", "failing-image", env=self.install_docker())
        self.assertIn("RESULT False", self.output(worker))
        calls = self.docker_calls()
        self.assertEqual([call[0] for call in calls], ["run"] * 3)
        self.assertEqual(len({call[1] for call in calls}), 3)


if __name__ == "__main__":
    unittest.main()
