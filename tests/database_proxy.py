"""A TCP proxy between a worker and Neo4j, so that a test can take the database away from the worker alone."""

import socket
import threading
import time
from urllib.parse import urlparse


class DatabaseProxy:
    def __init__(self, uri):
        target = urlparse(uri)
        self.target = (target.hostname, target.port or 7687)
        self.lock = threading.Lock()
        self.connections = set()
        self.lose_reply_to = None  # Cut the connection instead of answering a request with these bytes.
        self.replies_lost = 0
        self.requests = 0  # Roughly: what arrived from the worker in one piece.
        self.answers = True  # While this is False, replies are held back but the connections stay open.
        self.listener = None
        self.port = 0
        self.restore()

    @property
    def uri(self):
        return f"bolt://127.0.0.1:{self.port}"

    def restore(self):
        """Accept connections, on the same port as before."""
        listener = socket.create_server(("127.0.0.1", self.port))
        self.port = listener.getsockname()[1]
        self.listener = listener
        threading.Thread(target=self._accept, args=(listener,), daemon=True).start()

    def cut(self):
        """Drop every connection and refuse new ones until restore()."""
        self._close(self.listener)
        with self.lock:
            connections, self.connections = self.connections, set()
        for connection in connections:
            self._close(connection)

    @staticmethod
    def _close(connection):
        try:
            connection.shutdown(socket.SHUT_RDWR)  # Wakes a thread that waits for this socket.
        except OSError:
            pass
        connection.close()

    def _accept(self, listener):
        while True:
            try:
                client, _ = listener.accept()
            except OSError:
                return
            server = socket.create_connection(self.target)
            with self.lock:
                self.connections |= {client, server}
            state = {"swallow": False}
            for source, sink, asks in ((client, server, True), (server, client, False)):
                threading.Thread(target=self._copy, args=(source, sink, asks, state), daemon=True).start()

    def _copy(self, source, sink, asks, state):
        try:
            while data := source.recv(65536):
                self.requests += asks
                if asks and self.lose_reply_to is not None and self.lose_reply_to in data:
                    self.lose_reply_to = None
                    state["swallow"] = True
                elif not asks and state["swallow"]:
                    # The first bytes can be sent before the transaction is committed. Cutting the
                    # connection at once would roll it back.
                    time.sleep(0.5)
                    self.replies_lost += 1
                    break
                while not asks and not self.answers:
                    time.sleep(0.01)
                sink.sendall(data)
        except OSError:
            pass
        self._close(source)
        self._close(sink)
