"""The HTTP client of a scenario. Every byte that the application sends must belong to an answer."""
from contextlib import suppress
from http.client import HTTPConnection, HTTPResponse
from io import BufferedReader
import socket


class Line(BufferedReader):
    """One connection, as its socket and as the file that every answer on it is read from."""

    def __init__(self, sock, asked):
        super().__init__(sock.makefile("rb", buffering=0))
        self.sock, self.sendall, self.settimeout = sock, sock.sendall, sock.settimeout
        self.asked, self.reading, self.over = asked, False, False

    def makefile(self, *_):
        self.reading = True
        return self

    def close(self):
        """An answer is read, or nothing more is asked here, or both. More may still arrive, which `silent` finds."""
        self.over |= not self.reading
        self.reading = False
        if self.over:
            with suppress(OSError):
                self.sock.shutdown(socket.SHUT_WR)

    def silent(self):
        self.settimeout(0)
        with suppress(OSError):  # It broke, or an answer never came, which the request itself has said.
            if self.peek(1):
                raise ValueError(f"the application wrote more than its answer to {self.asked}")

    def end(self):
        super().close()
        self.sock.close()


class Response(HTTPResponse):
    def begin(self):
        super().begin()
        # Other 1xx answers only announce the real one.
        while 100 <= self.status < 200 and self.status != 101:
            self.headers = None
            super().begin()


class Client(HTTPConnection):
    response_class = Response

    def __init__(self, port):
        super().__init__("127.0.0.1", port)
        self.lines = []

    def connect(self):
        super().connect()
        self.sock = Line(self.sock, self.asked)
        self.lines.append(self.sock)

    def request(self, method, url, *args, **options):
        self.asked = f"{method} {url}"
        if self.sock:
            self.sock.silent()
            self.sock.settimeout(self.timeout)
            self.sock.asked = self.asked
        super().request(method, url, *args, **options)

    def getresponse(self):
        # Linux confirms the first part of an answer only after 40 ms, and many servers send no second one before that.
        if quick := getattr(socket, "TCP_QUICKACK", None):
            self.sock.sock.setsockopt(socket.IPPROTO_TCP, quick, 1)
        return super().getresponse()

    def end(self, check=True):
        """Close every connection. By now the application has sent all that it will."""
        self.close()
        lines, self.lines = self.lines, []
        try:
            for line in lines if check else ():
                line.silent()
        finally:
            for line in lines:
                line.end()
