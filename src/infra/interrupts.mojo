"""Lets a program that started other processes clean up when it is interrupted."""

from std.python import Python, PythonObject


comptime PATIENCE = 3  # Seconds until a call that does not return is broken off.
comptime NEXT_CALL = 1  # The same for each call after that, for example to close the database session.


struct Interrupts(Movable):
    """
    While this is active, Ctrl-C, SIGTERM and a closed terminal no longer end the program. They are only
    noted, so that they cannot break off a database call half way: closing its session would then wait
    for an answer that was already read. The program has to look at `arrived` or call `check()`. If it
    still has not reacted after a few seconds, for example because the database host does not answer,
    the Python call that is running raises an error, and then every second the one that is running by then.
    """

    var arrived: PythonObject  # A socket that can be read once there was a signal, and from then on.
    var _writer: PythonObject
    var _signals: PythonObject  # Those that were not ignored before, for example by nohup.

    def __init__(out self) raises:
        var signal = Python.import_module("signal")
        var pair = Python.import_module("socket").socketpair()
        self.arrived = pair[0]
        self._writer = pair[1]
        self.arrived.setblocking(False)
        self._writer.setblocking(False)
        self._signals = Python.list()
        # The number of each signal is written here at once, also while no Python code runs.
        _ = signal.set_wakeup_fd(self._writer.fileno(), warn_on_full_buffer=False)
        _ = signal.signal(signal.SIGALRM, signal.default_int_handler)
        var start_timer = Python.evaluate(
            "lambda number, frame: __import__('signal').setitimer(0, {}, {})".format(PATIENCE, NEXT_CALL)
        )
        for number in Python.list(signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            if signal.getsignal(number) is not signal.SIG_IGN:
                _ = signal.signal(number, start_timer)
                self._signals.append(number)

    def received(self) raises -> Int:
        """The first signal that arrived, or 0. It is still reported when asked again."""
        var socket = Python.import_module("socket")
        try:
            var numbers = self.arrived.recv(1, socket.MSG_PEEK)
            return Int(py=numbers[0]) if len(numbers) > 0 else 0
        except:
            return 0  # Nothing to read.

    def check(self) raises:
        if self.received() != 0:
            raise Error("The run was interrupted")

    def ignore(self) raises:
        """Do not let the timer or a second Ctrl-C stop the cleanup half way."""
        var signal = Python.import_module("signal")
        for number in self._signals:
            _ = signal.signal(number, signal.SIG_IGN)
        _ = signal.setitimer(signal.ITIMER_REAL, 0)

    def end(self) raises:
        """From now on the signals end the program again."""
        var signal = Python.import_module("signal")
        _ = signal.set_wakeup_fd(-1)
        for number in self._signals:
            _ = signal.signal(number, signal.SIG_DFL)
        _ = signal.setitimer(signal.ITIMER_REAL, 0)


def exit_by_signal(number: Int) raises:
    """End like a program that does not handle the signal, so that a shell script stops as well."""
    var os = Python.import_module("os")
    var signal = Python.import_module("signal")
    _ = signal.signal(number, signal.SIG_DFL)
    _ = os.kill(os.getpid(), number)
