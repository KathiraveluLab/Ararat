"""
Counts how often a program waits for Neo4j. Used by compare_versions.py and tests/test_round_trips.py.

A step of a workflow takes a few milliseconds, and most of them are spent on messages that travel to the database and
back. The time depends on the machine, but the number of round trips does not, so it shows a change reliably.
"""

import socket
import threading
import time
from urllib.parse import urlparse


class RoundTrips:
    """
    A TCP proxy in front of Neo4j. Point the driver at `uri`. A round trip begins when the client sends something after
    the database had the last word, so messages that the driver sends together count once.
    """

    def __init__(self, target):
        url = urlparse(target)
        if url.scheme not in ("bolt", "neo4j"):
            raise ValueError(f"Cannot count the round trips of {target}: only an unencrypted connection can be read")
        self.target = (url.hostname, url.port or 7687)
        self.lock = threading.Lock()
        self.started = []  # time.perf_counter_ns() of each. On one machine, all processes share this clock.
        self.sockets = []
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.uri = f"bolt://127.0.0.1:{self.listener.getsockname()[1]}"
        threading.Thread(target=self._accept, daemon=True).start()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def between(self, began, ended):
        """How many round trips began in this time, on all connections together."""
        with self.lock:
            return sum(began <= moment <= ended for moment in self.started)

    def close(self):
        with self.lock:
            sockets, self.sockets = self.sockets, None
        for connection in [self.listener, *(sockets or [])]:
            self._close(connection)

    @staticmethod
    def _close(connection):
        try:
            connection.shutdown(socket.SHUT_RDWR)  # Wakes a thread that waits for this socket.
        except OSError:
            pass
        connection.close()

    def _accept(self):
        while True:
            try:
                client, _ = self.listener.accept()
            except OSError:
                return  # Closed.
            try:
                server = socket.create_connection(self.target)
            except OSError:
                client.close()
                continue
            for connection in (client, server):
                # Pass on small messages at once, or the proxy would slow down what it looks at.
                connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            with self.lock:
                if self.sockets is not None:
                    self.sockets += [client, server]
            waiting = threading.Event()  # Set while the database has something to answer.
            for source, sink, asks in ((client, server, True), (server, client, False)):
                threading.Thread(target=self._copy, args=(source, sink, asks, waiting), daemon=True).start()

    def _copy(self, source, sink, asks, waiting):
        try:
            while data := source.recv(65536):
                if not asks:
                    waiting.clear()
                elif not waiting.is_set():
                    waiting.set()
                    with self.lock:
                        self.started.append(time.perf_counter_ns())
                sink.sendall(data)
        except OSError:
            pass
        self._close(source)
        self._close(sink)
