"""Opt-in pytest transport for hosts without TCP (-p tests.unix_loopback).

Keep the fixture servers, clients, HTTP and SOCKS protocols intact. Only
loopback port-zero binds and connections to these fixtures are translated
to anonymous pipe pairs. No connections to host ports are supported.
"""
import itertools
import os
from queue import SimpleQueue
import select
import socket

_base = socket.socket
_ports = itertools.count(20000)
_bound = {}
_inherited = {}


class LoopbackSocket(_base):
    def __init__(self, family=-1, type=-1, proto=-1, fileno=None):
        self.local = self.signal = self.writer = None
        self.fixture = family in (-1, socket.AF_INET) and type in (-1, socket.SOCK_STREAM) and fileno is None
        if self.fixture:
            family, type, proto = socket.AF_UNIX, socket.SOCK_STREAM, 0
        super().__init__(family, type, proto, fileno)

    def _pair(self):
        # Keep the fd and timeout so server selectors and clients work normally.
        peer = LoopbackSocket(socket.AF_UNIX)
        peer.fixture = True
        for endpoint, remote in ((self, peer), (peer, self)):
            reader, remote.writer = os.pipe()
            os.dup2(reader, endpoint.fileno(), inheritable=False)
            os.close(reader)
            endpoint.settimeout(endpoint.gettimeout())
        return peer

    def bind(self, address):
        if not isinstance(address, tuple):
            return super().bind(address)
        if address != ('127.0.0.1', 0):
            raise PermissionError('only ephemeral fixture servers are supported')
        self.local = ('127.0.0.1', next(_ports))
        self.signal, self.pending = self._pair(), SimpleQueue()
        _bound[self.local] = self

    def listen(self, backlog=1):
        if not self.local:
            super().listen(backlog)

    def getsockname(self):
        return self.local or super().getsockname()

    def accept(self):
        if not self.local:
            return super().accept()
        self.recv(1)
        return self.pending.get(), self.local

    def connect(self, address):
        if not isinstance(address, tuple):
            return super().connect(address)
        if _inherited.get(address):
            reader, self.writer = _inherited[address].pop(0)
            os.dup2(reader, self.fileno(), inheritable=False)
            os.close(reader)
            self.settimeout(self.gettimeout())
            return
        server = _bound.get(address)
        if server is None:
            raise ConnectionRefusedError('not a fixture server')
        server.pending.put(self._pair())
        server.signal.sendall(b'x')

    def send(self, data, flags=0):
        assert not flags
        return os.write(self.writer, data) if self.fixture else super().send(data, flags)

    def sendall(self, data, flags=0):
        if not self.fixture:
            return super().sendall(data, flags)
        while data:
            data = data[self.send(data, flags):]

    def recv(self, size, flags=0):
        assert not flags
        if not self.fixture:
            return super().recv(size, flags)
        timeout = self.gettimeout()
        if timeout and not select.select([self], [], [], timeout)[0]:
            raise TimeoutError
        return os.read(self.fileno(), size)

    def recvfrom(self, size, flags=0):
        if not self.fixture:
            return super().recvfrom(size, flags)
        return LoopbackSocket.recv(self, size, flags), None

    def recv_into(self, buffer, nbytes=0, flags=0):
        if not self.fixture:
            return super().recv_into(buffer, nbytes, flags)
        data = LoopbackSocket.recv(self, nbytes or len(buffer), flags)
        buffer[:len(data)] = data
        return len(data)

    def shutdown(self, how):
        if not self.fixture:
            return super().shutdown(how)
        if how in (socket.SHUT_WR, socket.SHUT_RDWR) and self.writer is not None:
            os.close(self.writer)
            self.writer = None

    def _real_close(self):
        if self.fixture:
            self.shutdown(socket.SHUT_RDWR)
        super()._real_close()

    def close(self):
        if self.signal:
            _bound.pop(self.local, None)
            self.signal.close()
            self.signal = None
        super().close()

    def setsockopt(self, level, name, *args):
        if self.fixture and (level, name) in (
                (socket.IPPROTO_TCP, socket.TCP_NODELAY), (socket.SOL_SOCKET, socket.SO_REUSEADDR),
                (socket.SOL_SOCKET, socket.SO_REUSEPORT)):
            return
        return super().setsockopt(level, name, *args)


socket.socket = LoopbackSocket


def pytest_unconfigure():
    socket.socket = _base


def _inherit(pairs):
    """A fresh Python interpreter has no access to the parent registry."""
    for port, reader, writer in pairs:
        _inherited.setdefault(('127.0.0.1', port), []).append((reader, writer))


def spawn_python(command, *, connections, **kwargs):
    """Give a fixture subprocess a bounded set of local HTTP streams."""
    import subprocess
    from contextlib import ExitStack
    assert command[1] == '-c'
    pairs = []
    with ExitStack() as stack:
        for address in list(_bound):
            for _ in range(connections):
                client = stack.enter_context(LoopbackSocket())
                client.connect(address)
                pairs.append((address[1], client.fileno(), client.writer))
        prefix = f'from tests.unix_loopback import _inherit\n_inherit({pairs!r})\n'
        return subprocess.Popen([*command[:2], prefix + command[2], *command[3:]],
                                pass_fds=tuple(fd for _, r, w in pairs for fd in (r, w)), **kwargs)
