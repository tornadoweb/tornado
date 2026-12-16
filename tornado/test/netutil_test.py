import errno
import signal
import socket
import ssl
import sys
import time
import typing
import unittest
import unittest.mock
from subprocess import Popen

import tornado.netutil
from tornado import gen
from tornado.log import gen_log
from tornado.netutil import (
    BlockingResolver,
    OverrideResolver,
    ThreadedResolver,
    _client_ssl_defaults,
    _client_ssl_noverify,
    _server_ssl_defaults,
    add_accept_handler,
    bind_sockets,
    is_valid_ip,
    ssl_options_to_context,
)
from tornado.test.util import (
    AsyncTestCase,
    TestCase,
    abstract_base_test,
    ignore_deprecation,
    skipIfNoNetwork,
    skipIfNoSubprocess,
)
from tornado.testing import ExpectLog, bind_unused_port, gen_test

try:
    import pycares  # type: ignore
except ImportError:
    pycares = None
else:
    from tornado.platform.caresresolver import CaresResolver


@abstract_base_test
class _ResolverTestMixin(AsyncTestCase):
    resolver: typing.Any = None

    @gen_test
    def test_localhost(self):
        addrinfo = yield self.resolver.resolve("localhost", 80, socket.AF_UNSPEC)
        # Most of the time localhost resolves to either the ipv4 loopback
        # address alone, or ipv4+ipv6. But some versions of pycares will only
        # return the ipv6 version, so we have to check for either one alone.
        self.assertTrue(
            ((socket.AF_INET, ("127.0.0.1", 80)) in addrinfo)
            or ((socket.AF_INET6, ("::1", 80)) in addrinfo),
            f"loopback address not found in {addrinfo}",
        )


# It is impossible to quickly and consistently generate an error in name
# resolution, so test this case separately, using mocks as needed.
@abstract_base_test
class _ResolverErrorTestMixin(AsyncTestCase):
    resolver: typing.Any = None

    @gen_test
    def test_bad_host(self):
        with self.assertRaises(IOError):
            yield self.resolver.resolve("an invalid domain", 80, socket.AF_UNSPEC)


def _failing_getaddrinfo(*args):
    """Dummy implementation of getaddrinfo for use in mocks"""
    raise socket.gaierror(errno.EIO, "mock: lookup failed")


@skipIfNoNetwork
class BlockingResolverTest(_ResolverTestMixin):
    def setUp(self):
        super().setUp()
        self.resolver = BlockingResolver()


# getaddrinfo-based tests need mocking to reliably generate errors;
# some configurations are slow to produce errors and take longer than
# our default timeout.
class BlockingResolverErrorTest(_ResolverErrorTestMixin):
    def setUp(self):
        super().setUp()
        self.resolver = BlockingResolver()
        self.real_getaddrinfo = socket.getaddrinfo
        socket.getaddrinfo = _failing_getaddrinfo

    def tearDown(self):
        socket.getaddrinfo = self.real_getaddrinfo
        super().tearDown()


class OverrideResolverTest(_ResolverTestMixin):
    def setUp(self):
        super().setUp()
        mapping = {
            ("google.com", 80): ("1.2.3.4", 80),
            ("google.com", 80, socket.AF_INET): ("1.2.3.4", 80),
            ("google.com", 80, socket.AF_INET6): (
                "2a02:6b8:7c:40c:c51e:495f:e23a:3",
                80,
            ),
        }
        self.resolver = OverrideResolver(BlockingResolver(), mapping)

    @gen_test
    def test_resolve_multiaddr(self):
        result = yield self.resolver.resolve("google.com", 80, socket.AF_INET)
        self.assertIn((socket.AF_INET, ("1.2.3.4", 80)), result)

        result = yield self.resolver.resolve("google.com", 80, socket.AF_INET6)
        self.assertIn(
            (socket.AF_INET6, ("2a02:6b8:7c:40c:c51e:495f:e23a:3", 80, 0, 0)), result
        )


@skipIfNoNetwork
class ThreadedResolverTest(_ResolverTestMixin):
    def setUp(self):
        super().setUp()
        self.resolver = ThreadedResolver()

    def tearDown(self):
        self.resolver.close()
        # ThreadedResolver uses a global thread pool, so we have to shut it down
        if ThreadedResolver._threadpool is not None:
            ThreadedResolver._threadpool.shutdown(wait=True)
            ThreadedResolver._threadpool = None
        super().tearDown()


class ThreadedResolverErrorTest(_ResolverErrorTestMixin):
    def setUp(self):
        super().setUp()
        self.resolver = BlockingResolver()
        self.real_getaddrinfo = socket.getaddrinfo
        socket.getaddrinfo = _failing_getaddrinfo

    def tearDown(self):
        socket.getaddrinfo = self.real_getaddrinfo
        super().tearDown()


@skipIfNoNetwork
@unittest.skipIf(sys.platform == "win32", "preexec_fn not available on win32")
@skipIfNoSubprocess
class ThreadedResolverImportTest(TestCase):
    def test_import(self):
        TIMEOUT = 5

        # Test for a deadlock when importing a module that runs the
        # ThreadedResolver at import-time. See resolve_test.py for
        # full explanation.
        command = [sys.executable, "-c", "import tornado.test.resolve_test_helper"]

        start = time.time()
        popen = Popen(command, preexec_fn=lambda: signal.alarm(TIMEOUT))
        while time.time() - start < TIMEOUT:
            return_code = popen.poll()
            if return_code is not None:
                self.assertEqual(0, return_code)
                return  # Success.
            time.sleep(0.05)

        self.fail("import timed out")


# We do not test errors with CaresResolver:
# Some DNS-hijacking ISPs (e.g. Time Warner) return non-empty results
# with an NXDOMAIN status code.  Most resolvers treat this as an error;
# C-ares returns the results, making the "bad_host" tests unreliable.
# C-ares will try to resolve even malformed names, such as the
# name with spaces used in this test.
@skipIfNoNetwork
@unittest.skipIf(pycares is None, "pycares module not present")
@unittest.skipIf(sys.platform == "win32", "pycares doesn't return loopback on windows")
@unittest.skipIf(sys.platform == "darwin", "pycares doesn't return 127.0.0.1 on darwin")
class CaresResolverTest(_ResolverTestMixin):
    def setUp(self):
        super().setUp()
        self.resolver = CaresResolver()


class IsValidIPTest(TestCase):
    def test_is_valid_ip(self):
        self.assertTrue(is_valid_ip("127.0.0.1"))
        self.assertTrue(is_valid_ip("4.4.4.4"))
        self.assertTrue(is_valid_ip("::1"))
        self.assertTrue(is_valid_ip("2620:0:1cfe:face:b00c::3"))
        self.assertFalse(is_valid_ip("www.google.com"))
        self.assertFalse(is_valid_ip("localhost"))
        self.assertFalse(is_valid_ip("4.4.4.4<"))
        self.assertFalse(is_valid_ip(" 127.0.0.1"))
        self.assertFalse(is_valid_ip(""))
        self.assertFalse(is_valid_ip(" "))
        self.assertFalse(is_valid_ip("\n"))
        self.assertFalse(is_valid_ip("\x00"))
        self.assertFalse(is_valid_ip("a" * 100))


class TestPortAllocation(TestCase):
    def test_same_port_allocation(self):
        sockets = bind_sockets(0, "localhost")
        try:
            port = sockets[0].getsockname()[1]
            self.assertTrue(all(s.getsockname()[1] == port for s in sockets[1:]))
        finally:
            for sock in sockets:
                sock.close()

    @unittest.skipIf(
        not hasattr(socket, "SO_REUSEPORT"), "SO_REUSEPORT is not supported"
    )
    def test_reuse_port(self):
        sockets: list[socket.socket] = []
        sock, port = bind_unused_port(reuse_port=True)
        try:
            sockets = bind_sockets(port, "127.0.0.1", reuse_port=True)
            self.assertTrue(all(s.getsockname()[1] == port for s in sockets))
        finally:
            sock.close()
            for sock in sockets:
                sock.close()


class SSLContextDefaultsTest(TestCase):
    def test_no_compression(self):
        # Tornado relies on Python's default of OP_NO_COMPRESSION (set for
        # every SSLContext since Python 3.6) to prevent CRIME-style attacks
        # on TLS compression. Check every kind of context Tornado creates.
        with ignore_deprecation():
            # Some older protocol constants are deprecated.
            versions = [
                getattr(ssl, name)
                for name in [
                    "PROTOCOL_TLS",
                    "PROTOCOL_TLS_SERVER",
                    "PROTOCOL_TLS_CLIENT",
                    "PROTOCOL_TLSv1_2",
                ]
                if hasattr(ssl, name)
            ]
        contexts = {
            "client defaults": _client_ssl_defaults(),
            "client noverify": _client_ssl_noverify(),
            "server defaults": _server_ssl_defaults(),
        }
        for server_side in (None, True, False):
            with ignore_deprecation():
                # server_side=None uses the deprecated PROTOCOL_TLS.
                ctx = ssl_options_to_context({}, server_side=server_side)
            contexts["dict, server_side=%s" % server_side] = ctx
            for version in versions:
                with ignore_deprecation():
                    ctx = ssl_options_to_context(
                        dict(ssl_version=version), server_side=server_side
                    )
                contexts["dict, %r, server_side=%s" % (version, server_side)] = ctx
        for name, ctx in contexts.items():
            with self.subTest(name):
                self.assertTrue(ctx.options & ssl.OP_NO_COMPRESSION)


class _ResourceErrorSocket(socket.socket):
    """A listening socket whose first ``fail`` accept() calls raise EMFILE."""

    fail = 0
    attempts = 0

    def accept(self) -> tuple[socket.socket, typing.Any]:
        self.attempts += 1
        if self.fail > 0:
            self.fail -= 1
            raise OSError(errno.EMFILE, "Too many open files")
        return super().accept()


class AcceptHandlerTest(AsyncTestCase):
    def setUp(self):
        super().setUp()
        self.listener = _ResourceErrorSocket(socket.AF_INET, socket.SOCK_STREAM)
        self.listener.setblocking(False)
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(128)
        self.port = self.listener.getsockname()[1]
        self.accepted: list[socket.socket] = []
        self.clients: list[socket.socket] = []
        patcher = unittest.mock.patch.object(
            tornado.netutil, "_ACCEPT_RETRY_DELAY", 0.2
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        for s in self.accepted + self.clients + [self.listener]:
            s.close()
        super().tearDown()

    def connect(self):
        client = socket.create_connection(("127.0.0.1", self.port))
        self.clients.append(client)

    @gen_test
    async def test_accept_works(self):
        add_accept_handler(self.listener, lambda c, a: self.accepted.append(c))
        self.connect()
        self.connect()
        while len(self.accepted) < 2:
            await gen.sleep(0.01)

    @gen_test
    async def test_out_of_fds_pauses(self):
        # When accept() fails with EMFILE the listening socket stays readable.
        # The handler must not be called again in a tight loop (each call
        # logging the error); it pauses, then accepts the waiting connection.
        self.listener.fail = 1
        add_accept_handler(self.listener, lambda c, a: self.accepted.append(c))
        with ExpectLog(gen_log, "Error accepting connection", required=True):
            self.connect()
            start = self.io_loop.time()
            while not self.accepted:
                await gen.sleep(0.01)
        self.assertGreaterEqual(self.io_loop.time() - start, 0.15)
        # One failed call and one successful one; a spinning handler would
        # have made thousands of attempts during the pause.
        self.assertLessEqual(self.listener.attempts, 4)

    @gen_test
    async def test_remove_while_paused(self):
        self.listener.fail = 1
        remove = add_accept_handler(self.listener, lambda c, a: self.accepted.append(c))
        with ExpectLog(gen_log, "Error accepting connection", required=True):
            self.connect()
            while self.listener.attempts == 0:
                await gen.sleep(0.01)
        remove()
        await gen.sleep(0.4)
        self.assertEqual(self.accepted, [])
        self.assertEqual(self.listener.attempts, 1)
