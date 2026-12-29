from std.python import Python, PythonObject
from src.infra.json_exchange import JsonExchange


trait LaunchMonitor:
    def renew(self) raises -> Bool:
        ...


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


def output_summary(output: String) raises -> String:
    """The start of a service's output, short enough to store on its node."""
    var text = Python.import_module("builtins").str(output).strip()
    return String(text[:256])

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
        mut self, platform: String, image: String, params: String, mut exchange: JsonExchange
    ) raises -> String:
        """The same for a service that exchanges JSON. An attempt without usable JSON counts as failed."""
        var subprocess = Python.import_module("subprocess")
        var cmd_list = self._command(platform, image, params, exchange)
        var max_retries = 3
        var attempt = 0
        var success = False
        var captured_out = String("")
        
        while attempt < max_retries and not success:
            attempt += 1
            var stderr = Python.import_module("builtins").bytes()
            try:
                if attempt > 1:
                    print("   [Launcher] Retry attempt " + String(attempt) + "/" + String(max_retries) + " for " + image)
                exchange.prepare_attempt()
                var proc = subprocess.run(cmd_list, shell=False, capture_output=True)
                stderr = proc.stderr
                if Int(py=proc.returncode) != 0:
                    raise Error(failure_cause(Int(py=proc.returncode), stderr))
                exchange.collect_output()
                var text = proc.stdout.decode("utf-8")
                captured_out = self._report_output(text.replace("\r\n", "\n").replace("\r", "\n"))
                success = True
            except err:
                print("   [Launcher] Attempt " + String(attempt) + "/" + String(max_retries) + " failed: " + String(err))
                if attempt == max_retries:
                    print_stderr(stderr)
                    print("   [Launcher] ERROR: All " + String(max_retries) + " attempts failed for " + image + ": " + String(err))
                    raise Error(String(err))
        return output_summary(captured_out)

    def launch_monitored[M: LaunchMonitor](
        self, platform: String, image: String, lease_ms: Int, monitor: M
    ) raises -> Tuple[Bool, String]:
        """
        Run the service with the usual retry limit while renewing its claim.
        Returns True and its complete stdout, or False and why the last attempt failed.
        Raises an error that is_claim_lost recognizes if the claim is lost. The service is
        stopped by then.
        """
        var no_exchange = JsonExchange()
        return self.launch_monitored(platform, image, lease_ms, monitor, no_exchange)

    def launch_monitored[M: LaunchMonitor](
        self, platform: String, image: String, lease_ms: Int, monitor: M, mut exchange: JsonExchange
    ) raises -> Tuple[Bool, String]:
        """The same for a service that exchanges JSON. An attempt without usable JSON counts as failed."""
        var command = self._command(platform, image, "", exchange)
        var cause = String("")
        for attempt in range(1, 4):
            if attempt > 1:
                print("   [Launcher] Retry attempt " + String(attempt) + "/3 for " + image)
            exchange.prepare_attempt()
            var result = self._monitored_attempt(command, lease_ms, monitor)
            if result[0]:
                try:
                    exchange.collect_output()
                except error:
                    cause = String(error)
                if not exchange.rejected:
                    return (True, self._report_output(result[1]))
            else:
                cause = String(result[1])
            print("   [Launcher] Attempt " + String(attempt) + "/3 failed: " + cause)
            if attempt == 3:
                print_stderr(result[2])
        print("   [Launcher] ERROR: All 3 attempts failed for " + image + ": " + cause)
        return (False, cause^)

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
        self, command: PythonObject, lease_ms: Int, monitor: M
    ) raises -> Tuple[Bool, PythonObject, PythonObject]:
        """Returns whether the service succeeded, its stdout or the cause of the failure, and the end of its stderr."""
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
            # Use the same argument list as the unmonitored launcher.
            try:
                process = subprocess.Popen(
                    arguments, shell=False, stdout=output, stderr=errors, env=environment
                )
            except error:
                return (False, PythonObject("Could not start service: " + String(error)), read_tail(errors))
            var interval_ns = lease_ns // 3
            var retry_ns = interval_ns // 3
            var next_heartbeat = Int(py=clock.monotonic_ns()) + interval_ns
            while process.poll() is None:
                var now = Int(py=clock.monotonic_ns())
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
                clock.sleep(0.025)

            var stderr = read_tail(errors)
            if Int(py=process.returncode) != 0:
                return (False, PythonObject(failure_cause(Int(py=process.returncode), stderr)), stderr)
            output.seek(0)
            var text: PythonObject
            try:
                text = output.read()
            except error:
                return (False, PythonObject("Could not read service output: " + String(error)), stderr)
            return (True, text, stderr)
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

    def exec_shell_script(mut self, script_path: String) raises:
        """
        Executes a standalone research script safely without shell injection.
        """
        var subprocess = Python.import_module("subprocess")
        var builtins = Python.import_module("builtins")
        var sys = Python.import_module("sys")

        print("   [Launcher] Executing Script: " + script_path)
        var cmd_list = builtins.list()
        if script_path.endswith(".py"):
            cmd_list.append(sys.executable)
            cmd_list.append(script_path)
        elif script_path.endswith(".sh"):
            cmd_list.append("bash")
            cmd_list.append(script_path)
        else:
            cmd_list.append(script_path)

        subprocess.run(cmd_list, shell=False, check=True)


def failure_cause(returncode: Int, stderr: PythonObject) raises -> String:
    """One line that says how a service ended, with the last line it wrote to stderr."""
    var cause = "exit code " + String(returncode)
    if returncode < 0:
        cause = "killed by signal " + String(-returncode)
        try:
            cause += " (" + String(Python.import_module("signal").Signals(-returncode).name) + ")"
        except:
            pass  # Real-time signals have no name.
    var lines = _stderr_lines(stderr)
    if len(lines) > 0:
        cause += ": " + String(lines[len(lines) - 1].strip()[:300])
    return cause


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
