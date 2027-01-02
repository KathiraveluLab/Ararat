"""Several worker processes of one run, started from the same program."""

from std.collections import List
from std.os import abort
from std.python import Python, PythonObject
from src.infra.launcher import failure_cause, stop_marked_services


# What a worker tells the main process, and what the main process tells a worker.
comptime READY = "r"
comptime COMPLETED = "+"
comptime NOT_COMPLETED = "-"
comptime ENDED = "x"  # Not sent: the connection of a worker closes when its process ends.
comptime GO = "g"
comptime RUN_ID_BYTES = 36  # Before the first GO. It is a UUID.

comptime _INTERRUPT = -1  # Marks the socket in the selector that belongs to no worker.


struct WorkerEvent(Copyable, Movable):
    var worker: Int
    var kind: String

    def __init__(out self, worker: Int, kind: String):
        self.worker = worker
        self.kind = kind


struct WorkerChannel(Movable):
    """The worker's side of the connection to the main process."""

    var _socket: PythonObject

    def __init__(out self, socket: PythonObject):
        self._socket = socket

    def wait_for_run(self) raises -> String:
        """Block until the main process has a workflow, and return its run ID. Empty if this worker should end."""
        var id = self._socket.recv(RUN_ID_BYTES, Python.import_module("socket").MSG_WAITALL)
        return String(id.decode()) if len(id) == RUN_ID_BYTES else String("")

    def wait_for_turn(self) raises -> Bool:
        """Block until the main process wants one more pass. False if this worker should end."""
        return len(self._socket.recv(1)) > 0

    def tell(self, kind: String) raises:
        _ = self._socket.sendall(PythonObject(kind).encode())


struct _Process(Copyable, Movable):
    var pid: PythonObject
    var socket: PythonObject
    var output: PythonObject
    var partial_line: PythonObject
    var alive: Bool

    def __init__(out self, pid: PythonObject, socket: PythonObject, output: PythonObject) raises:
        self.pid = pid
        self.socket = socket
        self.output = output
        self.partial_line = PythonObject("").encode()
        self.alive = True


struct WorkerProcesses(Movable):
    """
    Starts workers as copies of this process, passes on what they print, and stops them. A copy needs
    no program file and no second compilation, so it works the same with `mojo run` and with a program
    built by `mojo build`. Start all workers before the first database connection is opened: two
    processes cannot share one.
    """

    var run_id: String
    var _processes: List[_Process]
    var _selector: PythonObject
    var _interrupted: PythonObject  # Interrupts.arrived. Waiting for a worker ends with an error when it can be read.

    def __init__(out self, interrupted: PythonObject) raises:
        self.run_id = String(Python.import_module("uuid").uuid4().hex[:8])
        self._processes = List[_Process]()
        self._selector = Python.none()
        self._interrupted = interrupted.copy()

    def __len__(self) -> Int:
        return len(self._processes)

    def alive(self) -> Int:
        var count = 0
        for k in range(len(self._processes)):
            count += Int(self._processes[k].alive)
        return count

    def start(mut self) raises -> Optional[WorkerChannel]:
        """
        Start one more worker. Returns its channel in the new process and nothing in this one.
        The new process must never return from what it does next: call end_worker at its end.
        """
        var os = Python.import_module("os")
        var signal = Python.import_module("signal")
        var pair = Python.import_module("socket").socketpair()
        var output = os.pipe()
        # Until the new process has put the defaults back, a signal must not be handled as in this one.
        var blocked = signal.pthread_sigmask(signal.SIG_BLOCK, signal.valid_signals())
        var pid: PythonObject
        try:
            pid = os.fork()
        except error:
            _ = signal.pthread_sigmask(signal.SIG_SETMASK, blocked)
            raise Error("[Workers] Could not start another worker: " + String(error))
        if Int(py=pid) == 0:
            try:
                self._become_worker(output[1])
                _ = pair[0].close()
                _ = os.close(output[0])
                _ = signal.pthread_sigmask(signal.SIG_SETMASK, blocked)
                return WorkerChannel(pair[1])
            except error:
                end_worker(String(error))
        _ = signal.pthread_sigmask(signal.SIG_SETMASK, blocked)
        _ = pair[1].close()
        _ = os.close(output[1])
        _ = os.set_blocking(output[0], False)
        self._processes.append(_Process(pid, pair[0], output[0]))
        return None

    def _become_worker(self, output: PythonObject) raises:
        var os = Python.import_module("os")
        var signal = Python.import_module("signal")
        # In a process group of its own, a worker can be stopped together with a service that it is just
        # starting. Ctrl-C then only reaches the main process, which stops the workers before one of them
        # can take the end of its service for a failure of the node. Nobody can type into such a group.
        os.setpgid(0, 0)
        var nothing = os.open(os.devnull, os.O_RDONLY)
        _ = os.dup2(nothing, 0)
        _ = os.close(nothing)
        _ = signal.set_wakeup_fd(-1)
        for number in Python.list(signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            if signal.getsignal(number) is not signal.SIG_IGN:
                _ = signal.signal(number, signal.SIG_DFL)
        # If the main process is gone, printing must not end a worker before it has saved its result.
        _ = signal.signal(signal.SIGPIPE, signal.SIG_IGN)
        # A worker that holds the other end of an earlier worker's connection would keep it open.
        for k in range(len(self._processes)):
            _ = self._processes[k].socket.close()
            _ = os.close(self._processes[k].output)
        _ = os.dup2(output, 1)
        _ = os.dup2(output, 2)
        _ = os.close(output)
        # Services inherit this, so that they can be found if this worker cannot stop them any more.
        os.environ[self._marker(len(self._processes))] = "1"

    def _marker(self, worker: Int) -> String:
        return "ARARAT_WORKER_" + self.run_id + "_" + String(worker)

    def tell_run(self, run_id: String) raises:
        """Tell every worker which run it belongs to. None of them starts a pass before it knows."""
        if run_id.byte_length() != RUN_ID_BYTES:
            raise Error("[Workers] Not a run ID: " + run_id)
        for k in range(len(self._processes)):
            self._send(k, run_id)

    def go(self, worker: Int) raises:
        """Let a worker do one pass."""
        self._send(worker, GO)

    def _send(self, worker: Int, text: String) raises:
        try:
            _ = self._processes[worker].socket.sendall(PythonObject(text).encode())
        except:
            pass  # It has just ended, which next_events will report.

    def next_events(mut self, seconds: Optional[Float64]) raises -> List[WorkerEvent]:
        """
        Wait until a worker reports something, at most `seconds`. Prints what the workers print in the meantime.
        """
        var selectors = Python.import_module("selectors")
        if self._selector is None:
            self._selector = selectors.DefaultSelector()
            _ = self._selector.register(self._interrupted, selectors.EVENT_READ, _INTERRUPT)
            for k in range(len(self._processes)):
                _ = self._selector.register(self._processes[k].output, selectors.EVENT_READ, k)
                _ = self._selector.register(self._processes[k].socket, selectors.EVENT_READ, k)
        var clock = Python.import_module("time")
        var until = Float64(py=clock.monotonic()) + seconds.or_else(0)
        while True:
            var timeout = Python.none()
            if seconds:
                timeout = PythonObject(max(0.0, until - Float64(py=clock.monotonic())))
            var ready = self._selector.select(timeout)
            var events = self._read(ready)
            # A worker that prints all the time must not hold up the caller.
            if len(events) > 0 or len(ready) == 0 or (seconds and Float64(py=clock.monotonic()) >= until):
                return events^

    def _read(mut self, ready: PythonObject) raises -> List[WorkerEvent]:
        var events = List[WorkerEvent]()
        for item in ready:
            var k = Int(py=item[0].data)
            if k == _INTERRUPT:
                raise Error("The run was interrupted")
            if not self._processes[k].alive:
                continue
            # A worker prints before it reports, so this keeps the order.
            self._pass_on_output(k)
            if item[0].fileobj is not self._processes[k].socket:
                continue
            var received = self._receive(k)
            for i in range(len(received)):
                events.append(WorkerEvent(k, String(chr(Int(py=received[i])))))
            if len(received) == 0:
                self._processes[k].alive = False
                events.append(WorkerEvent(k, ENDED))
        return events^

    def _receive(self, worker: Int) raises -> PythonObject:
        try:
            return self._processes[worker].socket.recv(64)
        except:
            return PythonObject("").encode()  # A worker that ends with an unread message resets the connection.

    def _pass_on_output(mut self, worker: Int) raises:
        """Print the complete lines of a worker, each with the worker's number in front."""
        ref process = self._processes[worker]
        var newline = PythonObject("\n").encode()
        var os = Python.import_module("os")
        while True:
            var data: PythonObject
            try:
                data = os.read(process.output, 1 << 16)
            except:
                return  # Nothing more for now.
            if len(data) == 0:
                if len(process.partial_line) > 0:
                    data = newline
                else:
                    return
            var parts = (process.partial_line + data).rpartition(newline)
            process.partial_line = parts[2]
            if len(parts[1]) > 0:
                var prefix = "[worker " + String(worker + 1) + "] "
                var lines = parts[0].decode("utf-8", "replace")
                print(prefix + String(lines.replace("\n", "\n" + prefix)))

    def close_ended(mut self, worker: Int) raises -> String:
        """Clean up after a worker that has ended. Returns how it ended, or nothing if it ended normally."""
        ref process = self._processes[worker]
        var os = Python.import_module("os")
        self._pass_on_output(worker)
        var ended = os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOWAIT)
        var normally = ended.si_code == os.CLD_EXITED and ended.si_status == 0
        if not normally:
            # Its service would go on without anyone who could save the result, maybe next to its own repetition.
            stop_marked_services(self._marker(worker) + "=")
            _kill_group(process.pid)
        var code = Int(py=os.waitstatus_to_exitcode(os.waitpid(process.pid, 0)[1]))
        self._disconnect(worker)
        if normally:
            return ""
        return failure_cause(code, PythonObject("").encode())

    def _disconnect(mut self, worker: Int) raises:
        ref process = self._processes[worker]
        process.alive = False
        if self._selector is not None:
            _ = self._selector.unregister(process.output)
            _ = self._selector.unregister(process.socket)
        _ = process.socket.close()
        _ = Python.import_module("os").close(process.output)

    def stop(mut self) raises:
        """End workers that have nothing to do. One that does not end within five seconds is killed."""
        var socket = Python.import_module("socket")
        var clock = Python.import_module("time")
        for k in range(len(self._processes)):
            if self._processes[k].alive:
                try:
                    _ = self._processes[k].socket.shutdown(socket.SHUT_WR)
                except:
                    pass  # It has ended by itself.
        var until = Float64(py=clock.monotonic()) + 5
        while self.alive() > 0 and Float64(py=clock.monotonic()) < until:
            var events = self.next_events(0.5)
            for i in range(len(events)):
                if events[i].kind == ENDED:
                    _ = self.close_ended(events[i].worker)
        if self.alive() > 0:
            self.kill()

    def kill(mut self) raises:
        """End all workers at once, together with the services they are running."""
        var os = Python.import_module("os")
        var sigkill = Python.import_module("signal").SIGKILL
        for k in range(len(self._processes)):
            if self._processes[k].alive:
                _ = os.kill(self._processes[k].pid, sigkill)
        if len(self._processes) > 0:
            # First of all, because this finds the names of containers in the commands of their clients.
            stop_marked_services("ARARAT_WORKER_" + self.run_id + "_")
        for k in range(len(self._processes)):
            if self._processes[k].alive:
                self._pass_on_output(k)
                _kill_group(self._processes[k].pid)
                _ = os.waitpid(self._processes[k].pid, 0)
                self._disconnect(k)


def _kill_group(worker_pid: PythonObject) raises:
    """
    Kill what a worker started and did not move to another group. Call this before waitpid: until then
    the number cannot belong to anyone else.
    """
    try:
        _ = Python.import_module("os").killpg(worker_pid, Python.import_module("signal").SIGKILL)
    except:
        pass  # The worker was killed before it had a group, so it has started nothing.


def end_worker(problem: String = ""):
    """End a worker process without running what the main process still has to do."""
    try:
        if problem != "":
            print("[Workers] This worker ends because of an error: " + problem)
        _ = Python.import_module("os")._exit(1 if problem != "" else 0)
    except:
        pass
    abort("a worker process could not end")
