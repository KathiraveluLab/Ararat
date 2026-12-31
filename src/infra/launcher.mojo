from std.collections import List
from std.python import Python, PythonObject
from src.core.run_policy import RunPolicy, format_ms
from src.infra.json_exchange import JsonExchange


trait LaunchMonitor:
    def renew(self) raises -> Bool:
        ...


struct Unclaimed(LaunchMonitor):
    """For a service that no other worker can take over, as in the in-memory backend."""

    def __init__(out self):
        pass

    def renew(self) raises -> Bool:
        return True


def is_claim_lost(message: String) -> Bool:
    """Whether launch_monitored gave up because the claim was gone, and not because of the service."""
    return message.startswith("Worker claim ")


def _kill_marked_processes(marker: String) raises:
    """
    Kill every process that inherited the marker variable. This reaches children the service left behind
    or moved to their own session. The service stays in the worker's process group, so Ctrl-C still stops both.
    """
    var os = Python.import_module("os")
    var pathlib = Python.import_module("pathlib")
    var clock = Python.import_module("time")
    var kill_signal = Python.import_module("signal").SIGKILL
    var builtins = Python.import_module("builtins")
    var needle = builtins.str(marker).encode()
    var give_up = Int(py=clock.monotonic_ns()) + 5_000_000_000
    # A process may start another one during a pass, so repeat until a pass finds none.
    while Int(py=clock.monotonic_ns()) < give_up:
        var found = False
        for entry in pathlib.Path("/proc").glob("[0-9]*"):
            try:
                if needle in entry.joinpath("environ").read_bytes():
                    os.kill(builtins.int(entry.name), kill_signal)
                    found = True
            except:
                pass  # The process has exited or belongs to another user.
        if not found:
            return
        clock.sleep(0.01)
    print("   [Launcher] Some processes of the stopped service are still running.")


def _remove_container(name: String) raises:
    """Killing the `docker run` client leaves its container running, so remove the container as well."""
    var subprocess = Python.import_module("subprocess")
    var result = subprocess.run(
        Python.list("docker", "rm", "--force", name), capture_output=True, text=True, timeout=20
    )
    if Int(py=result.returncode) != 0 and "No such container" not in String(result.stderr):
        raise Error(String(result.stderr.strip()))


def stop_marked_services(marker: String) raises:
    """
    Stop the services of a worker that ended without stopping them itself. All their processes
    inherited `marker` from it.
    """
    var pathlib = Python.import_module("pathlib")
    var needle = PythonObject(marker).encode()
    var containers = List[String]()
    for entry in pathlib.Path("/proc").glob("[0-9]*"):
        try:
            if needle in entry.joinpath("environ").read_bytes():
                for argument in entry.joinpath("cmdline").read_bytes().decode("utf-8", "replace").split("\0"):
                    if String(argument).startswith("--name=ararat-"):
                        containers.append(String(argument.removeprefix("--name=")))
        except:
            pass  # The process has exited or belongs to another user.
    _kill_marked_processes(marker)
    for i in range(len(containers)):
        try:
            _remove_container(containers[i])
        except error:
            print("   [Launcher] Could not remove container " + containers[i] + ": " + String(error))


def output_summary(output: String) raises -> String:
    """The start of a service's output, short enough to store on its node."""
    var text = Python.import_module("builtins").str(output).strip()
    return String(text[:256])


def command_line(arguments: String) raises -> String:
    """The JSON list of a node's arguments in the form the launcher takes them."""
    if arguments == "":
        return ""
    return String(Python.import_module("shlex").join(Python.import_module("json").loads(arguments)))


struct ServiceLauncher:
    """
    Infrastructure Layer: Handles the execution of external service instances.
    Enables Ararat to orchestrate Docker, Singularity, and Local processes.
    Supports services running across heterogeneous compute continuum execution environments.
    """
    
    def __init__(out self):
        pass

    def _command(
        self, platform: String, image: String, params: String, exchange: JsonExchange
    ) raises -> PythonObject:
        var shlex = Python.import_module("shlex")
        var shutil = Python.import_module("shutil")
        var builtins = Python.import_module("builtins")
        var sys = Python.import_module("sys")

        print("   [Launcher] Initializing " + platform + " instance: " + image)
        
        var cmd_list = builtins.list()
        if platform == "docker":
            cmd_list.append("docker")
            cmd_list.append("run")
            cmd_list.append("--rm")
            cmd_list.extend(exchange.mount_arguments(platform))
            cmd_list.append(image)
        elif platform == "singularity" or platform == "apptainer":
            var sing_bin = shutil.which("singularity")
            var app_bin = shutil.which("apptainer")
            if sing_bin is not None:
                cmd_list.append("singularity")
            elif app_bin is not None:
                cmd_list.append("apptainer")
            else:
                cmd_list.append("singularity")
            cmd_list.append("run")
            cmd_list.extend(exchange.mount_arguments(platform))
            cmd_list.append(image)
        else:
            cmd_list.append(sys.executable)
            cmd_list.append(image)
            
        if params != "":
            var param_args = shlex.split(params)
            for i in range(len(param_args)):
                cmd_list.append(param_args[i])
        cmd_list.extend(exchange.service_arguments())
        return cmd_list^

    def _report_output(self, stdout: PythonObject) raises -> String:
        """Print the output and return all of it, unchanged, so that callers can hash what the service wrote."""
        var text = String(stdout.strip())
        if text != "":
            print(text)
        print("   [Launcher] Service execution completed successfully.")
        return String(stdout)

    def launch_container(mut self, platform: String, image: String, params: String) raises -> String:
        """Launch a service using an argument list and return its stdout summary."""
        var no_exchange = JsonExchange()
        return self.launch_container(platform, image, params, no_exchange)

    def launch_container(
        mut self, platform: String, image: String, params: String, mut exchange: JsonExchange,
        policy: RunPolicy = RunPolicy(),
    ) raises -> String:
        """The same for a service that exchanges JSON. An attempt without usable JSON counts as failed."""
        # The lease only sets how often Unclaimed is asked, which costs nothing.
        var result = self._launch(platform, image, params, 60_000, Unclaimed(), exchange, policy)
        if not result[0]:
            raise Error(result[1])
        return output_summary(result[1].replace("\r\n", "\n").replace("\r", "\n"))

    def launch_monitored[M: LaunchMonitor](
        self, platform: String, image: String, lease_ms: Int, monitor: M, mut exchange: JsonExchange,
        policy: RunPolicy = RunPolicy(), params: String = "",
    ) raises -> Tuple[Bool, String, String]:
        """
        Run the service while renewing its claim. An attempt of a json_io service without usable JSON
        counts as failed. Returns True and the complete stdout, or False, why the last attempt failed,
        and the failure_reason to record: service_failed, invalid_json or timed_out.
        Raises an error that is_claim_lost recognizes if the claim is lost. The service is
        stopped by then.
        """
        return self._launch(platform, image, params, lease_ms, monitor, exchange, policy)

    def _launch[M: LaunchMonitor](
        self, platform: String, image: String, params: String, lease_ms: Int, monitor: M,
        mut exchange: JsonExchange, policy: RunPolicy,
    ) raises -> Tuple[Bool, String, String]:
        policy.check()
        var command = self._command(platform, image, params, exchange)
        var limit = String(policy.max_attempts)
        var cause = String("")
        var reason = String("")
        for attempt in range(1, policy.max_attempts + 1):
            if attempt > 1:
                self._wait_before_retry(policy.delay_after(attempt - 1), lease_ms, monitor)
                print("   [Launcher] Retry attempt " + String(attempt) + "/" + limit + " for " + image)
            exchange.prepare_attempt()
            var result = self._monitored_attempt(command, lease_ms, monitor, policy.timeout_ms)
            reason = result[3]
            if result[0]:
                try:
                    exchange.collect_output()
                    return (True, self._report_output(result[1]), String(""))
                except error:
                    cause = String(error)
                    reason = "invalid_json"
            else:
                cause = String(result[1])
            print("   [Launcher] Attempt " + String(attempt) + "/" + limit + " failed: " + cause)
            if attempt == policy.max_attempts:
                print_stderr(result[2])
        var failed = String("The only attempt") if policy.max_attempts == 1 else "All " + limit + " attempts"
        print("   [Launcher] ERROR: " + failed + " failed for " + image + ": " + cause)
        return (False, cause^, reason^)

    def _wait_before_retry[M: LaunchMonitor](self, delay_ms: Int, lease_ms: Int, monitor: M) raises:
        """Keep the claim while waiting, so that no other worker takes the node over in between."""
        if delay_ms == 0:
            return
        print("   [Launcher] Waiting " + format_ms(delay_ms) + " before the next attempt")
        var clock = Python.import_module("time")
        var until = Int(py=clock.monotonic_ns()) + delay_ms * 1_000_000
        while True:
            _ = self._confirm_claim(lease_ms, monitor)
            var left_ns = until - Int(py=clock.monotonic_ns())
            if left_ns <= 0:
                return
            clock.sleep(Float64(min(left_ns, lease_ms * 1_000_000 // 3)) / 1e9)

    def _confirm_claim[M: LaunchMonitor](self, lease_ms: Int, monitor: M) raises -> Int:
        """
        Renews the claim before a service starts. The database may be briefly unreachable, so
        an error is retried while the claim can still be valid. Returns the time read before
        the renewal that succeeded: the claim outlives it by the lease.
        """
        var clock = Python.import_module("time")
        var lease_ns = lease_ms * 1_000_000
        var retry_ns = lease_ns // 9
        var started_ns = Int(py=clock.monotonic_ns())
        while True:
            var asked_ns = Int(py=clock.monotonic_ns())
            var renewed: Bool
            try:
                renewed = monitor.renew()
            except error:
                if asked_ns + retry_ns >= started_ns + lease_ns:
                    raise Error("Worker claim could not be renewed before it expired: " + String(error))
                print("   [Launcher] Could not renew worker claim, retrying: " + String(error))
                clock.sleep(Float64(retry_ns) / 1e9)
                continue
            if not renewed:
                raise Error("Worker claim expired before service launch")
            return asked_ns

    def _monitored_attempt[M: LaunchMonitor](
        self, command: PythonObject, lease_ms: Int, monitor: M, timeout_ms: Int
    ) raises -> Tuple[Bool, PythonObject, PythonObject, String]:
        """
        Returns whether the service succeeded, its stdout or the cause of the failure, the end of its
        stderr, and the failure_reason.
        """
        var subprocess = Python.import_module("subprocess")
        var clock = Python.import_module("time")
        var tempfile = Python.import_module("tempfile")
        # Time is read before each renewal, so the claim outlives confirmed_ns + lease_ns.
        var lease_ns = lease_ms * 1_000_000
        var confirmed_ns = self._confirm_claim(lease_ms, monitor)

        # Files avoid blocking the subprocess if it writes more than a pipe can buffer.
        # newline="" keeps line endings as written: the output is hashed for provenance.
        var output = tempfile.TemporaryFile(mode="w+t", encoding="utf-8", newline="")
        var errors = open_stderr_file()
        var process = Python.none()
        var service_id = String(Python.import_module("uuid").uuid4().hex)
        var environment = Python.import_module("os").environ.copy()
        environment["ARARAT_SERVICE_" + service_id] = "1"
        var is_docker = String(command[0]) == "docker"
        var arguments = command.copy()
        if is_docker:
            arguments.insert(2, "--name=ararat-" + service_id)
        try:
            try:
                process = subprocess.Popen(
                    arguments, shell=False, stdout=output, stderr=errors, env=environment
                )
            except error:
                return (False, PythonObject("Could not start service: " + String(error)), read_tail(errors), String("service_failed"))
            var interval_ns = lease_ns // 3
            var retry_ns = interval_ns // 3
            var started_ns = Int(py=clock.monotonic_ns())
            var next_heartbeat = started_ns + interval_ns
            while process.poll() is None:
                var now = Int(py=clock.monotonic_ns())
                if timeout_ms > 0 and now - started_ns >= timeout_ms * 1_000_000:
                    # The service is stopped below, together with what it started.
                    var tail = read_tail(errors)
                    var cause = "timed out after " + format_ms(timeout_ms) + last_line(tail)
                    return (False, PythonObject(cause), tail, String("timed_out"))
                if now >= next_heartbeat:
                    var renewed: Bool
                    try:
                        renewed = monitor.renew()
                    except error:
                        # The database may be briefly unreachable. Keep the service while the claim is
                        # still known to be valid, and stop it before the claim can expire.
                        if now + retry_ns >= confirmed_ns + lease_ns:
                            raise Error("Worker claim could not be renewed before it expired: " + String(error))
                        print("   [Launcher] Could not renew worker claim, retrying: " + String(error))
                        next_heartbeat = now + retry_ns
                        continue
                    if not renewed:
                        raise Error("Worker claim expired during service execution")
                    confirmed_ns = now
                    next_heartbeat = now + interval_ns
                keep_tail(errors)
                # Look often at first, so that a short service is not held up.
                clock.sleep(min(0.025, 0.001 + Float64(now - started_ns) / 2e10))

            var stderr = read_tail(errors)
            if Int(py=process.returncode) != 0:
                return (False, PythonObject(failure_cause(Int(py=process.returncode), stderr)), stderr, String("service_failed"))
            output.seek(0)
            var text: PythonObject
            try:
                text = output.read()
            except error:
                return (False, PythonObject("Could not read service output: " + String(error)), stderr, String("service_failed"))
            return (True, text, stderr, String(""))
        finally:
            if process is not None and process.poll() is None:
                process.kill()
                process.wait()
                self._stop_leftovers(service_id, is_docker)
            output.close()
            errors.close()

    def _stop_leftovers(self, service_id: String, is_docker: Bool):
        """Stop what outlives the killed service. A problem here must not hide why the service was stopped."""
        try:
            _kill_marked_processes("ARARAT_SERVICE_" + service_id)
        except error:
            print("   [Launcher] Could not stop the processes of the service: " + String(error))
        if is_docker:
            try:
                _remove_container("ararat-" + service_id)
            except error:
                print("   [Launcher] Could not remove container ararat-" + service_id + ": " + String(error))


def failure_cause(returncode: Int, stderr: PythonObject) raises -> String:
    """One line that says how a service ended, with the last line it wrote to stderr."""
    var cause = "exit code " + String(returncode)
    if returncode < 0:
        cause = "killed by signal " + String(-returncode)
        try:
            cause += " (" + String(Python.import_module("signal").Signals(-returncode).name) + ")"
        except:
            pass  # Real-time signals have no name.
    return cause + last_line(stderr)


def last_line(stderr: PythonObject) raises -> String:
    """The last line a service wrote to stderr after a colon, or nothing if it wrote none."""
    var lines = _stderr_lines(stderr)
    return ": " + String(lines[len(lines) - 1].strip()[:300]) if len(lines) > 0 else String("")


def print_stderr(stderr: PythonObject) raises:
    """Print the last lines a failed service wrote to stderr."""
    var lines = _stderr_lines(stderr)[-20:]
    if len(lines) > 0:
        print("   [Launcher] Last lines of stderr:")
    for line in lines:
        print("      | " + String(line))


def _stderr_lines(stderr: PythonObject) raises -> PythonObject:
    # A service may write any bytes to stderr. They must not hide the failure they come with.
    var lines = Python.list()
    for line in stderr.decode("utf-8", "replace").splitlines():
        if String(line.strip()) != "":
            lines.append(line.rstrip())
    return lines^


def open_stderr_file() raises -> PythonObject:
    """A temporary file in append mode, so that a service keeps writing at its end after keep_tail empties it."""
    var fcntl = Python.import_module("fcntl")
    var file = Python.import_module("tempfile").TemporaryFile(mode="w+b", buffering=0)
    fcntl.fcntl(file, fcntl.F_SETFL, fcntl.fcntl(file, fcntl.F_GETFL) | Python.import_module("os").O_APPEND)
    return file^


def read_tail(file: PythonObject) raises -> PythonObject:
    """The last 8 KiB of the file."""
    var size = Int(py=file.seek(0, 2))
    file.seek(max(0, size - 8192))
    return file.read()


def keep_tail(file: PythonObject) raises:
    """Cut the file down to its end once it is over 1 MiB, so a service that logs for days cannot fill the disk."""
    if Int(py=Python.import_module("os").fstat(file.fileno()).st_size) > 1_048_576:
        var tail = read_tail(file)
        file.truncate(0)
        file.write(tail)
