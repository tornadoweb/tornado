import datetime
import logging
import os
import platform
import shutil
import socket
import subprocess
import sys
import tempfile
import textwrap

from tornado import gen
from tornado.iostream import IOStream, StreamClosedError
from tornado.log import app_log
from tornado.tcpserver import TCPServer
from tornado.test.util import (
    AsyncTestCase,
    TestCase,
    skipIfNonUnix,
    skipIfNoSubprocess,
)
from tornado.testing import ExpectLog, bind_unused_port, gen_test


class TCPServerTest(AsyncTestCase):
    @gen_test
    def test_handle_stream_coroutine_logging(self):
        # handle_stream may be a coroutine and any exception in its
        # Future will be logged.
        class TestServer(TCPServer):
            @gen.coroutine
            def handle_stream(self, stream, address):
                yield stream.read_bytes(len(b"hello"))
                stream.close()
                1 / 0

        server = client = None
        try:
            sock, port = bind_unused_port()
            server = TestServer()
            server.add_socket(sock)
            client = IOStream(socket.socket())
            with ExpectLog(app_log, "Exception in callback"):
                yield client.connect(("localhost", port))
                yield client.write(b"hello")
                yield client.read_until_close()
                yield gen.moment
        finally:
            if server is not None:
                server.stop()
            if client is not None:
                client.close()

    @gen_test
    def test_handle_stream_native_coroutine(self):
        # handle_stream may be a native coroutine.

        class TestServer(TCPServer):
            async def handle_stream(self, stream, address):
                stream.write(b"data")
                stream.close()

        sock, port = bind_unused_port()
        server = TestServer()
        server.add_socket(sock)
        client = IOStream(socket.socket())
        yield client.connect(("localhost", port))
        result = yield client.read_until_close()
        self.assertEqual(result, b"data")
        server.stop()
        client.close()

    @gen_test
    async def test_ssl_wrap_error_closes_connection(self):
        # If wrapping an accepted connection in TLS fails, the connection is
        # closed instead of being left open with no stream (so the client
        # used to hang until its own timeout). Dict-form ssl_options are
        # loaded for every connection, so a certificate rotation caught
        # half-done can cause this.
        test_dir = os.path.dirname(__file__)
        certfile = os.path.join(test_dir, "test.crt")
        tmpdir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmpdir)
        removed_keyfile = os.path.join(tmpdir, "removed.key")
        shutil.copy(os.path.join(test_dir, "test.key"), removed_keyfile)
        for desc, keyfile in [
            # A certificate is not a key: ssl.SSLError (not SSL_ERROR_EOF).
            ("not a key", certfile),
            # A file removed after the server was created: an OSError.
            ("removed", removed_keyfile),
        ]:
            with self.subTest(keyfile=desc):
                sock, port = bind_unused_port()
                server = TCPServer(ssl_options=dict(certfile=certfile, keyfile=keyfile))
                if keyfile == removed_keyfile:
                    os.remove(removed_keyfile)
                server.add_socket(sock)
                client = IOStream(socket.socket())
                try:
                    # The error is still logged.
                    with ExpectLog(
                        logging.getLogger("asyncio"),
                        "Exception in callback",
                        level=logging.ERROR,
                    ):
                        await client.connect(("127.0.0.1", port))
                        try:
                            await gen.with_timeout(
                                datetime.timedelta(seconds=5),
                                client.read_until_close(),
                            )
                        except StreamClosedError:
                            # A reset instead of a clean close is fine too.
                            pass
                finally:
                    server.stop()
                    client.close()

    def test_stop_twice(self):
        sock, port = bind_unused_port()
        server = TCPServer()
        server.add_socket(sock)
        server.stop()
        server.stop()

    @gen_test
    def test_stop_in_callback(self):
        # Issue #2069: calling server.stop() in a loop callback should not
        # raise EBADF when the loop handles other server connection
        # requests in the same loop iteration

        class TestServer(TCPServer):
            @gen.coroutine
            def handle_stream(self, stream, address):
                server.stop()
                yield stream.read_until_close()

        sock, port = bind_unused_port()
        server = TestServer()
        server.add_socket(sock)
        server_addr = ("localhost", port)
        N = 40
        clients = [IOStream(socket.socket()) for i in range(N)]
        connected_clients = []

        @gen.coroutine
        def connect(c):
            try:
                yield c.connect(server_addr)
            except OSError:
                pass
            else:
                connected_clients.append(c)

        yield [connect(c) for c in clients]

        self.assertGreater(len(connected_clients), 0, "all clients failed connecting")
        try:
            if len(connected_clients) == N:
                # Ideally we'd make the test deterministic, but we're testing
                # for a race condition in combination with the system's TCP stack...
                self.skipTest(
                    "at least one client should fail connecting "
                    "for the test to be meaningful"
                )
        finally:
            for c in connected_clients:
                c.close()

        # Here tearDown() would re-raise the EBADF encountered in the IO loop


@skipIfNonUnix
@skipIfNoSubprocess
class TestMultiprocess(TestCase):
    # These tests verify that the two multiprocess examples from the
    # TCPServer docs work. Both tests start a server with three worker
    # processes, each of which prints its task id to stdout (a single
    # byte, so we don't have to worry about atomicity of the shared
    # stdout stream) and then exits.
    def run_subproc(self, code: str) -> tuple[str, str]:
        args = [sys.executable, "-Werror::DeprecationWarning"]
        if sys.platform == "darwin" and platform.machine() == "x86_64":
            # os.fork() warns when the process is multi-threaded, but it asks
            # the OS for the thread count, so OS-level threads that have no
            # Python state are counted too. An x86_64 interpreter on macOS
            # starts with a second such thread before any user code runs, so
            # the warning says nothing about what tornado is doing:
            #     arch -x86_64 python3.15 -Werror -c 'import os; os.fork()'
            # fails, while the arm64 half of the same universal2 build passes.
            # Reported as https://github.com/python/cpython/issues/157870; run
            # that one-liner to check whether this is still needed. Ignore just
            # that one message; every other DeprecationWarning stays fatal, and
            # arm64 macOS keeps the strict check. A filter's message field
            # matches the start of the warning text.
            args.append("-Wignore:This process (pid=:DeprecationWarning")
        try:
            result = subprocess.run(
                args,
                capture_output=True,
                input=code,
                encoding="utf8",
                check=True,
            )
        except subprocess.CalledProcessError as e:
            raise RuntimeError(
                f"Process returned {e.returncode} stdout={e.stdout} stderr={e.stderr}"
            ) from e
        return result.stdout, result.stderr

    def test_listen_single(self):
        # As a sanity check, run the single-process version through this test
        # harness too.
        code = textwrap.dedent("""
            import asyncio
            from tornado.tcpserver import TCPServer

            async def main():
                server = TCPServer()
                server.listen(0, address='127.0.0.1')

            asyncio.run(main())
            print('012', end='')
        """)
        out, err = self.run_subproc(code)
        self.assertEqual("".join(sorted(out)), "012")
        self.assertEqual(err, "")

    def test_bind_start(self):
        code = textwrap.dedent("""
            import warnings

            from tornado.ioloop import IOLoop
            from tornado.process import task_id
            from tornado.tcpserver import TCPServer

            warnings.simplefilter("ignore", DeprecationWarning)

            server = TCPServer()
            server.bind(0, address='127.0.0.1')
            server.start(3)
            IOLoop.current().run_sync(lambda: None)
            print(task_id(), end='')
        """)
        out, err = self.run_subproc(code)
        self.assertEqual("".join(sorted(out)), "012")
        self.assertEqual(err, "")

    def test_add_sockets(self):
        code = textwrap.dedent("""
            import asyncio
            from tornado.netutil import bind_sockets
            from tornado.process import fork_processes, task_id
            from tornado.ioloop import IOLoop
            from tornado.tcpserver import TCPServer

            sockets = bind_sockets(0, address='127.0.0.1')
            fork_processes(3)
            async def post_fork_main():
                server = TCPServer()
                server.add_sockets(sockets)
            asyncio.run(post_fork_main())
            print(task_id(), end='')
        """)
        out, err = self.run_subproc(code)
        self.assertEqual("".join(sorted(out)), "012")
        self.assertEqual(err, "")

    def test_listen_multi_reuse_port(self):
        code = textwrap.dedent("""
            import asyncio
            import socket
            from tornado.netutil import bind_sockets
            from tornado.process import task_id, fork_processes
            from tornado.tcpserver import TCPServer

            # Pick an unused port which we will be able to bind to multiple times.
            (sock,) = bind_sockets(0, address='127.0.0.1',
                family=socket.AF_INET, reuse_port=True)
            port = sock.getsockname()[1]

            fork_processes(3)

            async def main():
                server = TCPServer()
                server.listen(port, address='127.0.0.1', reuse_port=True)
            asyncio.run(main())
            print(task_id(), end='')
            """)
        out, err = self.run_subproc(code)
        self.assertEqual("".join(sorted(out)), "012")
        self.assertEqual(err, "")
