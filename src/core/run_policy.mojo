from std.python import Python


struct RunPolicy(Copyable, Movable):
    """How long one attempt of a service may take, and what happens after an attempt that failed."""

    var timeout_ms: Int  # 0 means no limit.
    var max_attempts: Int
    var retry_delay_ms: Int  # Doubles after every further attempt, up to max_delay_ms().

    def __init__(out self, timeout_ms: Int = 0, max_attempts: Int = 3, retry_delay_ms: Int = 0):
        self.timeout_ms = timeout_ms
        self.max_attempts = max_attempts
        self.retry_delay_ms = retry_delay_ms

    def check(self) raises:
        if self.timeout_ms < 0 or self.retry_delay_ms < 0:
            raise Error("A service timeout or retry delay cannot be negative")
        if self.max_attempts < 1:
            raise Error("A service needs at least one attempt")

    @staticmethod
    def max_delay_ms() -> Int:
        return 3_600_000

    def delay_after(self, attempt: Int) -> Int:
        """Milliseconds to wait after this failed attempt, counted from 1."""
        var delay = self.retry_delay_ms
        for _ in range(1, attempt):
            if delay >= self.max_delay_ms():
                break
            delay *= 2
        # A longer first delay was asked for, so the limit only applies to what doubling adds.
        return min(delay, max(self.retry_delay_ms, self.max_delay_ms()))


def format_ms(milliseconds: Int) raises -> String:
    """`1500` as `1.5 s`, for messages."""
    return String(Python.import_module("builtins").format(Float64(milliseconds) / 1000, ",.10g")) + " s"
