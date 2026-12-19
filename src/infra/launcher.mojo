from std.python import Python, PythonObject


trait LaunchMonitor:
    def renew(self) raises -> Bool:
        ...

struct ServiceLauncher:
    """
    Infrastructure Layer: Handles the execution of external service instances.
    Enables Ararat to orchestrate Docker, Singularity, and Local processes.
    Supports services running across heterogeneous compute continuum execution environments.
    """
    
    def __init__(out self):
        pass

    def _command(self, platform: String, image: String, params: String) raises -> PythonObject:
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
            cmd_list.append(image)
        else:
            cmd_list.append(sys.executable)
            cmd_list.append(image)
            
        if params != "":
            var param_args = shlex.split(params)
            for i in range(len(param_args)):
                cmd_list.append(param_args[i])
        return cmd_list^

    def _report_output(self, stdout: PythonObject) raises -> String:
        var trimmed = stdout.strip()
        var text = String(trimmed)
        if text != "":
            print(text)
        print("   [Launcher] Service execution completed successfully.")
        return String(trimmed[:256])

    def launch_container(mut self, platform: String, image: String, params: String) raises -> String:
        """Launch a service using an argument list and return its stdout summary."""
        var subprocess = Python.import_module("subprocess")
        var cmd_list = self._command(platform, image, params)
        var max_retries = 3
        var attempt = 0
        var success = False
        var captured_out = String("")
        
        while attempt < max_retries and not success:
            attempt += 1
            try:
                if attempt > 1:
                    print("   [Launcher] Retry attempt " + String(attempt) + "/" + String(max_retries) + " for " + image)
                var proc = subprocess.run(cmd_list, shell=False, check=True, capture_output=True, text=True)
                captured_out = self._report_output(proc.stdout)
                success = True
            except err:
                if attempt == max_retries:
                    print("   [Launcher] ERROR: All " + String(max_retries) + " attempts failed for " + image + ": " + String(err))
                    raise Error(String(err))
        return captured_out

    def launch_monitored[M: LaunchMonitor](
        self, platform: String, image: String, lease_ms: Int, monitor: M
    ) raises -> Tuple[Bool, String]:
        """Run the service with the usual retry limit while renewing its claim."""
        var command = self._command(platform, image, "")
        for attempt in range(1, 4):
            if attempt > 1:
                print("   [Launcher] Retry attempt " + String(attempt) + "/3 for " + image)
            var result = self._monitored_attempt(command, lease_ms, monitor)
            if result[0]:
                return (True, self._report_output(result[1]))
        print("   [Launcher] ERROR: All 3 attempts failed for " + image)
        return (False, String(""))

    def _monitored_attempt[M: LaunchMonitor](
        self, command: PythonObject, lease_ms: Int, monitor: M
    ) raises -> Tuple[Bool, PythonObject]:
        var subprocess = Python.import_module("subprocess")
        var clock = Python.import_module("time")
        var tempfile = Python.import_module("tempfile")
        # Time is read before each renewal, so the claim outlives confirmed_ns + lease_ns.
        var lease_ns = lease_ms * 1_000_000
        var confirmed_ns = Int(py=clock.monotonic_ns())
        if not monitor.renew():
            raise Error("Worker claim expired before service launch")

        # Files avoid blocking the subprocess if it writes more than a pipe can buffer.
        var output = tempfile.TemporaryFile(mode="w+t", encoding="utf-8")
        var process = Python.none()
        try:
            # Use the same argument list as the unmonitored launcher.
            try:
                process = subprocess.Popen(command, shell=False, stdout=output, stderr=subprocess.DEVNULL)
            except error:
                print("   [Launcher] Could not start service: " + String(error))
                return (False, Python.none())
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
                clock.sleep(0.025)

            if Int(py=process.returncode) != 0:
                return (False, Python.none())
            output.seek(0)
            return (True, output.read())
        finally:
            if process is not None and process.poll() is None:
                process.kill()
                process.wait()
            output.close()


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

