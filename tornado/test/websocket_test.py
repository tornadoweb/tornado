import asyncio
import contextlib
import datetime
import functools
import gc
import socket
import traceback
import typing
import unittest

from tornado import gen
from tornado.concurrent import Future
from tornado.httpclient import HTTPError, HTTPRequest
from tornado.httputil import HTTPHeaders
from tornado.iostream import IOStream
from tornado.locks import Event
from tornado.log import app_log, gen_log
from tornado.netutil import Resolver
from tornado.simple_httpclient import SimpleAsyncHTTPClient
from tornado.tcpserver import TCPServer
from tornado.template import DictLoader
from tornado.test.util import (
    AsyncHTTPTestCase,
    AsyncTestCase,
    TestCase,
    abstract_base_test,
    assert_memory_budget,
    ignore_deprecation,
    refusing_port,
    skipNotCPython,
)
from tornado.testing import ExpectLog, bind_unused_port, gen_test
from tornado.web import Application, RequestHandler

try:
    import tornado.websocket  # noqa: F401
    from tornado.util import _websocket_mask_int, _websocket_mask_loop
except ImportError:
    # The unittest module presents misleading errors on ImportError
    # (it acts as if websocket_test could not be found, hiding the underlying
    # error).  If we get an ImportError here (which could happen due to
    # TORNADO_EXTENSION=1), print some extra information before failing.
    traceback.print_exc()
    raise

from tornado.websocket import (
    WebSocketClosedError,
    WebSocketError,
    WebSocketHandler,
    websocket_connect,
)

try:
    from tornado import speedups
except ImportError:
    speedups = None  # type: ignore


class TestWebSocketHandler(WebSocketHandler):
    """Base class for testing handlers that exposes the on_close event.

    This allows for tests to see the close code and reason on the
    server side.

    """

    def initialize(self, close_future=None, compression_options=None):
        self.close_future = close_future
        self.compression_options = compression_options

    def get_compression_options(self):
        return self.compression_options

    def on_close(self):
        if self.close_future is not None:
            self.close_future.set_result((self.close_code, self.close_reason))


class EchoHandler(TestWebSocketHandler):
    @gen.coroutine
    def on_message(self, message):
        try:
            yield self.write_message(message, isinstance(message, bytes))
        except asyncio.CancelledError:
            pass
        except WebSocketClosedError:
            pass


class ErrorInOnMessageHandler(TestWebSocketHandler):
    def on_message(self, message):
        1 / 0


class ErrorInAsyncOnMessageHandler(TestWebSocketHandler):
    async def on_message(self, message):
        await asyncio.sleep(0)
        1 / 0


class CancelledInOnMessageHandler(TestWebSocketHandler):
    def on_message(self, message):
        raise asyncio.CancelledError()


class CancelledInAsyncOnMessageHandler(TestWebSocketHandler):
    async def on_message(self, message):
        fut: Future[None] = Future()
        fut.cancel()
        await fut


class HeaderHandler(TestWebSocketHandler):
    def open(self):
        methods_to_test = [
            functools.partial(self.write, "This should not work"),
            functools.partial(self.redirect, "http://localhost/elsewhere"),
            functools.partial(self.set_header, "X-Test", ""),
            functools.partial(self.set_cookie, "Chocolate", "Chip"),
            functools.partial(self.set_status, 503),
            self.flush,
            self.finish,
        ]
        for method in methods_to_test:
            try:
                # In a websocket context, many RequestHandler methods
                # raise RuntimeErrors.
                method()  # type: ignore
                raise Exception("did not get expected exception")
            except RuntimeError:
                pass
        self.write_message(self.request.headers.get("X-Test", ""))


class HeaderEchoHandler(TestWebSocketHandler):
    def set_default_headers(self):
        self.set_header("X-Extra-Response-Header", "Extra-Response-Value")

    def prepare(self):
        for k, v in self.request.headers.get_all():
            if k.lower().startswith("x-test"):
                self.set_header(k, v)


class NonWebSocketHandler(RequestHandler):
    def get(self):
        self.write("ok")


class RedirectHandler(RequestHandler):
    def get(self):
        self.redirect("/echo")


class CloseReasonHandler(TestWebSocketHandler):
    def open(self):
        self.on_close_called = False
        self.close(1001, "goodbye")


class AsyncPrepareHandler(TestWebSocketHandler):
    @gen.coroutine
    def prepare(self):
        yield gen.moment

    def on_message(self, message):
        self.write_message(message)


class PathArgsHandler(TestWebSocketHandler):
    def open(self, arg):
        self.write_message(arg)


class CoroutineOnMessageHandler(TestWebSocketHandler):
    def initialize(self, **kwargs):  # type: ignore[override]
        super().initialize(**kwargs)
        self.sleeping = 0

    @gen.coroutine
    def on_message(self, message):
        if self.sleeping > 0:
            self.write_message("another coroutine is already sleeping")
        self.sleeping += 1
        yield gen.sleep(0.01)
        self.sleeping -= 1
        self.write_message(message)


class RenderMessageHandler(TestWebSocketHandler):
    def on_message(self, message):
        self.write_message(self.render_string("message.html", message=message))


class SubprotocolHandler(TestWebSocketHandler):
    def initialize(self, **kwargs):  # type: ignore[override]
        super().initialize(**kwargs)
        self.select_subprotocol_called = False

    def select_subprotocol(self, subprotocols):
        if self.select_subprotocol_called:
            raise Exception("select_subprotocol called twice")
        self.select_subprotocol_called = True
        if "goodproto" in subprotocols:
            return "goodproto"
        return None

    def open(self):
        if not self.select_subprotocol_called:
            raise Exception("select_subprotocol not called")
        self.write_message("subprotocol=%s" % self.selected_subprotocol)


class OpenCoroutineHandler(TestWebSocketHandler):
    def initialize(self, test, **kwargs):  # type: ignore[override]
        super().initialize(**kwargs)
        self.test = test
        self.open_finished = False

    @gen.coroutine
    def open(self):
        yield self.test.message_sent.wait()
        yield gen.sleep(0.010)
        self.open_finished = True

    def on_message(self, message):
        if not self.open_finished:
            raise Exception("on_message called before open finished")
        self.write_message("ok")


class ErrorInOpenHandler(TestWebSocketHandler):
    def open(self):
        raise Exception("boom")


class ErrorInAsyncOpenHandler(TestWebSocketHandler):
    async def open(self):
        await asyncio.sleep(0)
        raise Exception("boom")


class NoDelayHandler(TestWebSocketHandler):
    def open(self):
        self.set_nodelay(True)
        self.write_message("hello")


class WebSocketBaseTestCase(AsyncHTTPTestCase):
    def setUp(self):
        super().setUp()
        self.conns_to_close = []

    def tearDown(self):
        for conn in self.conns_to_close:
            conn.close()
        super().tearDown()

    @gen.coroutine
    def ws_connect(self, path, **kwargs):
        ws = yield websocket_connect(
            "ws://127.0.0.1:%d%s" % (self.get_http_port(), path), **kwargs
        )
        self.conns_to_close.append(ws)
        raise gen.Return(ws)


class WebSocketTest(WebSocketBaseTestCase):
    def get_app(self):
        self.close_future: Future[None] = Future()
        return Application(
            [
                ("/echo", EchoHandler, dict(close_future=self.close_future)),
                ("/non_ws", NonWebSocketHandler),
                ("/redirect", RedirectHandler),
                ("/header", HeaderHandler, dict(close_future=self.close_future)),
                (
                    "/header_echo",
                    HeaderEchoHandler,
                    dict(close_future=self.close_future),
                ),
                (
                    "/close_reason",
                    CloseReasonHandler,
                    dict(close_future=self.close_future),
                ),
                (
                    "/error_in_on_message",
                    ErrorInOnMessageHandler,
                    dict(close_future=self.close_future),
                ),
                (
                    "/error_in_async_on_message",
                    ErrorInAsyncOnMessageHandler,
                    dict(close_future=self.close_future),
                ),
                (
                    "/cancelled_in_on_message",
                    CancelledInOnMessageHandler,
                    dict(close_future=self.close_future),
                ),
                (
                    "/cancelled_in_async_on_message",
                    CancelledInAsyncOnMessageHandler,
                    dict(close_future=self.close_future),
                ),
                (
                    "/async_prepare",
                    AsyncPrepareHandler,
                    dict(close_future=self.close_future),
                ),
                (
                    "/path_args/(.*)",
                    PathArgsHandler,
                    dict(close_future=self.close_future),
                ),
                (
                    "/coroutine",
                    CoroutineOnMessageHandler,
                    dict(close_future=self.close_future),
                ),
                ("/render", RenderMessageHandler, dict(close_future=self.close_future)),
                (
                    "/subprotocol",
                    SubprotocolHandler,
                    dict(close_future=self.close_future),
                ),
                (
                    "/open_coroutine",
                    OpenCoroutineHandler,
                    dict(close_future=self.close_future, test=self),
                ),
                ("/error_in_open", ErrorInOpenHandler),
                (
                    "/error_in_async_open",
                    ErrorInAsyncOpenHandler,
                    dict(close_future=self.close_future),
                ),
                ("/nodelay", NoDelayHandler),
            ],
            template_loader=DictLoader({"message.html": "<b>{{ message }}</b>"}),
        )

    def get_http_client(self):
        # These tests require HTTP/1; force the use of SimpleAsyncHTTPClient.
        return SimpleAsyncHTTPClient()

    def tearDown(self):
        super().tearDown()
        RequestHandler._template_loaders.clear()

    def test_http_request(self):
        # WS server, HTTP client.
        response = self.fetch("/echo")
        self.assertEqual(response.code, 400)

    def test_missing_websocket_key(self):
        response = self.fetch(
            "/echo",
            headers={
                "Connection": "Upgrade",
                "Upgrade": "WebSocket",
                "Sec-WebSocket-Version": "13",
            },
        )
        self.assertEqual(response.code, 400)

    def test_bad_websocket_version(self):
        response = self.fetch(
            "/echo",
            headers={
                "Connection": "Upgrade",
                "Upgrade": "WebSocket",
                "Sec-WebSocket-Version": "12",
            },
        )
        self.assertEqual(response.code, 426)

    @gen_test
    def test_websocket_gen(self):
        ws = yield self.ws_connect("/echo")
        yield ws.write_message("hello")
        response = yield ws.read_message()
        self.assertEqual(response, "hello")

    def test_websocket_callbacks(self):
        with ignore_deprecation():
            websocket_connect(
                "ws://127.0.0.1:%d/echo" % self.get_http_port(), callback=self.stop
            )
        ws = self.wait().result()
        ws.write_message("hello")
        ws.read_message(self.stop)
        response = self.wait().result()
        self.assertEqual(response, "hello")
        self.close_future.add_done_callback(lambda f: self.stop())
        ws.close()
        self.wait()

    @gen_test
    def test_binary_message(self):
        ws = yield self.ws_connect("/echo")
        ws.write_message(b"hello \xe9", binary=True)
        response = yield ws.read_message()
        self.assertEqual(response, b"hello \xe9")

    @gen_test
    def test_unicode_message(self):
        ws = yield self.ws_connect("/echo")
        ws.write_message("hello \u00e9")
        response = yield ws.read_message()
        self.assertEqual(response, "hello \u00e9")

    @gen_test
    def test_error_in_closed_client_write_message(self):
        ws = yield self.ws_connect("/echo")
        ws.close()
        with self.assertRaises(WebSocketClosedError):
            ws.write_message("hello \u00e9")

    @gen_test
    def test_render_message(self):
        ws = yield self.ws_connect("/render")
        ws.write_message("hello")
        response = yield ws.read_message()
        self.assertEqual(response, "<b>hello</b>")

    @gen_test
    def test_error_in_on_message(self):
        ws = yield self.ws_connect("/error_in_on_message")
        ws.write_message("hello")
        with ExpectLog(app_log, "Uncaught exception"):
            response = yield ws.read_message()
        self.assertIsNone(response)
        # on_close is still called.
        yield self.close_future

    @gen_test
    def test_error_in_async_on_message(self):
        ws = yield self.ws_connect("/error_in_async_on_message")
        ws.write_message("hello")
        with ExpectLog(app_log, "Uncaught exception"):
            response = yield ws.read_message()
        self.assertIsNone(response)
        yield self.close_future

    @gen_test
    def test_cancelled_in_on_message(self):
        ws = yield self.ws_connect("/cancelled_in_on_message")
        ws.write_message("hello")
        with ExpectLog(app_log, "Uncaught exception"):
            response = yield ws.read_message()
        self.assertIsNone(response)
        yield self.close_future

    @gen_test
    def test_cancelled_in_async_on_message(self):
        ws = yield self.ws_connect("/cancelled_in_async_on_message")
        ws.write_message("hello")
        with ExpectLog(app_log, "Uncaught exception"):
            response = yield ws.read_message()
        self.assertIsNone(response)
        yield self.close_future

    @gen_test
    def test_websocket_http_fail(self):
        with self.assertRaises(HTTPError) as cm:
            yield self.ws_connect("/notfound")
        self.assertEqual(cm.exception.code, 404)

    @gen_test
    def test_websocket_http_success(self):
        with self.assertRaises(WebSocketError):
            yield self.ws_connect("/non_ws")

    @gen_test
    def test_websocket_http_redirect(self):
        with self.assertRaises(HTTPError):
            yield self.ws_connect("/redirect")

    @gen_test
    def test_websocket_network_fail(self):
        cleanup_func, port = refusing_port()
        self.addCleanup(cleanup_func)
        with self.assertRaises(IOError):
            with ExpectLog(gen_log, ".*", required=False):
                yield websocket_connect(
                    "ws://127.0.0.1:%d/" % port, connect_timeout=3600
                )

    @gen_test
    def test_websocket_close_buffered_data(self):
        with contextlib.closing(
            (yield websocket_connect("ws://127.0.0.1:%d/echo" % self.get_http_port()))
        ) as ws:
            ws.write_message("hello")
            ws.write_message("world")
            # Close the underlying stream.
            ws.stream.close()

    @gen_test
    def test_websocket_headers(self):
        # Ensure that arbitrary headers can be passed through websocket_connect.
        with contextlib.closing(
            (
                yield websocket_connect(
                    HTTPRequest(
                        "ws://127.0.0.1:%d/header" % self.get_http_port(),
                        headers={"X-Test": "hello"},
                    )
                )
            )
        ) as ws:
            response = yield ws.read_message()
            self.assertEqual(response, "hello")

    @gen_test
    def test_websocket_header_echo(self):
        # Ensure that headers can be returned in the response.
        # Specifically, that arbitrary headers passed through websocket_connect
        # can be returned.
        with contextlib.closing(
            (
                yield websocket_connect(
                    HTTPRequest(
                        "ws://127.0.0.1:%d/header_echo" % self.get_http_port(),
                        headers={"X-Test-Hello": "hello"},
                    )
                )
            )
        ) as ws:
            self.assertEqual(ws.headers.get("X-Test-Hello"), "hello")
            self.assertEqual(
                ws.headers.get("X-Extra-Response-Header"), "Extra-Response-Value"
            )

    @gen_test
    def test_server_close_reason(self):
        ws = yield self.ws_connect("/close_reason")
        msg = yield ws.read_message()
        # A message of None means the other side closed the connection.
        self.assertIs(msg, None)
        self.assertEqual(ws.close_code, 1001)
        self.assertEqual(ws.close_reason, "goodbye")
        # The on_close callback is called no matter which side closed.
        code, reason = yield self.close_future
        # The client echoed the close code it received to the server,
        # so the server's close code (returned via close_future) is
        # the same.
        self.assertEqual(code, 1001)

    @gen_test
    def test_client_close_reason(self):
        ws = yield self.ws_connect("/echo")
        ws.close(1001, "goodbye")
        code, reason = yield self.close_future
        self.assertEqual(code, 1001)
        self.assertEqual(reason, "goodbye")

    @gen_test
    def test_write_after_close(self):
        ws = yield self.ws_connect("/close_reason")
        msg = yield ws.read_message()
        self.assertIs(msg, None)
        with self.assertRaises(WebSocketClosedError):
            ws.write_message("hello")

    @gen_test
    def test_async_prepare(self):
        # Previously, an async prepare method triggered a bug that would
        # result in a timeout on test shutdown (and a memory leak).
        ws = yield self.ws_connect("/async_prepare")
        ws.write_message("hello")
        res = yield ws.read_message()
        self.assertEqual(res, "hello")

    @gen_test
    def test_path_args(self):
        ws = yield self.ws_connect("/path_args/hello")
        res = yield ws.read_message()
        self.assertEqual(res, "hello")

    @gen_test
    def test_coroutine(self):
        ws = yield self.ws_connect("/coroutine")
        # Send both messages immediately, coroutine must process one at a time.
        yield ws.write_message("hello1")
        yield ws.write_message("hello2")
        res = yield ws.read_message()
        self.assertEqual(res, "hello1")
        res = yield ws.read_message()
        self.assertEqual(res, "hello2")

    @gen_test
    def test_check_origin_valid_no_path(self):
        port = self.get_http_port()

        url = "ws://127.0.0.1:%d/echo" % port
        headers = {"Origin": "http://127.0.0.1:%d" % port}

        with contextlib.closing(
            (yield websocket_connect(HTTPRequest(url, headers=headers)))
        ) as ws:
            ws.write_message("hello")
            response = yield ws.read_message()
            self.assertEqual(response, "hello")

    @gen_test
    def test_connect_does_not_modify_request(self):
        # websocket_connect adds its own headers to a copy of the request,
        # so the same request can be used to connect again.
        url = "ws://127.0.0.1:%d/nodelay" % self.get_http_port()
        headers = {"X-Test": "1"}
        request = HTTPRequest(url, headers=headers)
        for i in range(2):
            with contextlib.closing((yield websocket_connect(request))) as ws:
                response = yield ws.read_message()
                self.assertEqual(response, "hello")
            self.assertEqual(request.url, url)
            self.assertEqual(dict(request.headers), {"X-Test": "1"})
            self.assertEqual(headers, {"X-Test": "1"})

    @gen_test
    def test_check_origin_valid_with_path(self):
        port = self.get_http_port()

        url = "ws://127.0.0.1:%d/echo" % port
        headers = {"Origin": "http://127.0.0.1:%d/something" % port}

        with contextlib.closing(
            (yield websocket_connect(HTTPRequest(url, headers=headers)))
        ) as ws:
            ws.write_message("hello")
            response = yield ws.read_message()
            self.assertEqual(response, "hello")

    @gen_test
    def test_check_origin_invalid_partial_url(self):
        port = self.get_http_port()

        url = "ws://127.0.0.1:%d/echo" % port
        headers = {"Origin": "127.0.0.1:%d" % port}

        with self.assertRaises(HTTPError) as cm:
            yield websocket_connect(HTTPRequest(url, headers=headers))
        self.assertEqual(cm.exception.code, 403)

    @gen_test
    def test_check_origin_invalid(self):
        port = self.get_http_port()

        url = "ws://127.0.0.1:%d/echo" % port
        # Host is 127.0.0.1, which should not be accessible from some other
        # domain
        headers = {"Origin": "http://somewhereelse.com"}

        with self.assertRaises(HTTPError) as cm:
            yield websocket_connect(HTTPRequest(url, headers=headers))

        self.assertEqual(cm.exception.code, 403)

    @gen_test
    def test_check_origin_invalid_subdomains(self):
        port = self.get_http_port()

        # CaresResolver may return ipv6-only results for localhost, but our
        # server is only running on ipv4. Test for this edge case and skip
        # the test if it happens.
        addrinfo = yield Resolver().resolve("localhost", port)
        families = {addr[0] for addr in addrinfo}
        if socket.AF_INET not in families:
            self.skipTest("localhost does not resolve to ipv4")
            return

        url = "ws://localhost:%d/echo" % port
        # Subdomains should be disallowed by default.  If we could pass a
        # resolver to websocket_connect we could test sibling domains as well.
        headers = {"Origin": "http://subtenant.localhost"}

        with self.assertRaises(HTTPError) as cm:
            yield websocket_connect(HTTPRequest(url, headers=headers))

        self.assertEqual(cm.exception.code, 403)

    @gen_test
    def test_subprotocols(self):
        ws = yield self.ws_connect(
            "/subprotocol", subprotocols=["badproto", "goodproto"]
        )
        self.assertEqual(ws.selected_subprotocol, "goodproto")
        res = yield ws.read_message()
        self.assertEqual(res, "subprotocol=goodproto")

    @gen_test
    def test_subprotocols_not_offered(self):
        ws = yield self.ws_connect("/subprotocol")
        self.assertIs(ws.selected_subprotocol, None)
        res = yield ws.read_message()
        self.assertEqual(res, "subprotocol=None")

    @gen_test
    def test_open_coroutine(self):
        self.message_sent = Event()
        ws = yield self.ws_connect("/open_coroutine")
        yield ws.write_message("hello")
        self.message_sent.set()
        res = yield ws.read_message()
        self.assertEqual(res, "ok")

    @gen_test
    def test_error_in_open(self):
        with ExpectLog(app_log, "Uncaught exception"):
            ws = yield self.ws_connect("/error_in_open")
            res = yield ws.read_message()
        self.assertIsNone(res)

    @gen_test
    def test_error_in_async_open(self):
        with ExpectLog(app_log, "Uncaught exception"):
            ws = yield self.ws_connect("/error_in_async_open")
            res = yield ws.read_message()
        self.assertIsNone(res)
        # on_close() is not called when open() fails.
        yield gen.sleep(0.01)
        self.assertFalse(self.close_future.done())

    @gen_test
    def test_nodelay(self):
        ws = yield self.ws_connect("/nodelay")
        res = yield ws.read_message()
        self.assertEqual(res, "hello")


class NativeCoroutineOnMessageHandler(TestWebSocketHandler):
    def initialize(self, **kwargs):  # type: ignore[override]
        super().initialize(**kwargs)
        self.sleeping = 0

    async def on_message(self, message):
        if self.sleeping > 0:
            self.write_message("another coroutine is already sleeping")
        self.sleeping += 1
        await gen.sleep(0.01)
        self.sleeping -= 1
        self.write_message(message)


class WebSocketNativeCoroutineTest(WebSocketBaseTestCase):
    def get_app(self):
        return Application([("/native", NativeCoroutineOnMessageHandler)])

    @gen_test
    def test_native_coroutine(self):
        ws = yield self.ws_connect("/native")
        # Send both messages immediately, coroutine must process one at a time.
        yield ws.write_message("hello1")
        yield ws.write_message("hello2")
        res = yield ws.read_message()
        self.assertEqual(res, "hello1")
        res = yield ws.read_message()
        self.assertEqual(res, "hello2")


class SlowCallbackHandler(TestWebSocketHandler):
    """Blocks in ``open()`` or ``on_message()`` until the test releases it."""

    def initialize(  # type: ignore[override]
        self, test, slow_open, close_on_message=False, **kwargs
    ):
        super().initialize(**kwargs)
        self.test = test
        self.slow_open = slow_open
        self.close_on_message = close_on_message

    async def _slow(self):
        self.test.started.set()
        await self.test.release.wait()
        # The handler can still be used (although the connection may be
        # closed) until the coroutine returns.
        if not self.close_on_message:
            self.set_nodelay(True)
        self.render_string("message.html", message="x")
        self.test.finished.set()

    async def open(self):
        if self.slow_open:
            await self._slow()

    async def on_message(self, message):
        self.test.messages.append(message)
        if self.close_on_message:
            self.close(1000)
        await self._slow()

    def on_close(self):
        self.test.messages_at_close = list(self.test.messages)
        super().on_close()


class CloseDuringCallbackTest(WebSocketBaseTestCase):
    # on_close() runs when the client goes away while an open() or
    # on_message() coroutine is still running, without waiting for (or
    # cancelling) that coroutine.
    def get_app(self):
        self.close_future: Future[tuple[int | None, str | None]] = Future()
        self.started = Event()
        self.release = Event()
        self.finished = Event()
        self.messages: list[str | bytes] = []
        self.messages_at_close: list[str | bytes] | None = None
        kwargs = dict(close_future=self.close_future, test=self)
        return Application(
            [
                ("/slow_open", SlowCallbackHandler, dict(kwargs, slow_open=True)),
                ("/slow_message", SlowCallbackHandler, dict(kwargs, slow_open=False)),
                (
                    "/server_close",
                    SlowCallbackHandler,
                    dict(kwargs, slow_open=False, close_on_message=True),
                ),
            ],
            template_loader=DictLoader({"message.html": "{{ message }}"}),
        )

    @gen.coroutine
    def check_closed_while_running(self):
        code, reason = yield self.close_future
        # The coroutine is still running, and it was not cancelled.
        self.assertFalse(self.finished.is_set())
        self.release.set()
        yield self.finished.wait()
        return code, reason

    @gen_test
    def test_close_frame_during_on_message(self):
        ws = yield self.ws_connect("/slow_message")
        yield ws.write_message("hello")
        yield self.started.wait()
        ws.close(1001, "going away")
        code, reason = yield self.check_closed_while_running()
        self.assertEqual((code, reason), (1001, "going away"))
        self.assertEqual(self.messages, ["hello"])

    @gen.coroutine
    def check_close_right_behind_message(self, close_frame):
        # When a message and the close arrive together, on_message() starts
        # running before on_close() is called.
        stream = IOStream(socket.socket())
        self.conns_to_close.append(stream)
        yield stream.connect(("127.0.0.1", self.get_http_port()))
        # Send the handshake and a text frame (masked with an all-zero mask)
        # in one write so they are read together.
        yield stream.write(
            b"GET /slow_message HTTP/1.1\r\nHost: 127.0.0.1\r\n"
            b"Upgrade: websocket\r\nConnection: Upgrade\r\n"
            b"Sec-WebSocket-Version: 13\r\n"
            b"Sec-WebSocket-Key: MDEyMzQ1Njc4OWFiY2RlZg==\r\n\r\n"
            b"\x81\x85\x00\x00\x00\x00hello" + close_frame
        )
        if not close_frame:
            stream.socket.shutdown(socket.SHUT_WR)
        code, reason = yield self.close_future
        self.assertEqual(self.messages_at_close, ["hello"])
        self.release.set()
        yield self.finished.wait()
        return code

    @gen_test
    def test_close_frame_right_behind_message(self):
        code = yield self.check_close_right_behind_message(
            b"\x88\x82\x00\x00\x00\x00\x03\xe8"
        )
        self.assertEqual(code, 1000)

    @gen_test
    def test_disconnect_right_behind_message(self):
        code = yield self.check_close_right_behind_message(b"")
        self.assertIsNone(code)

    @gen_test
    def test_disconnect_during_on_message(self):
        ws = yield self.ws_connect("/slow_message")
        yield ws.write_message("hello")
        yield self.started.wait()
        ws.protocol.stream.close()
        code, reason = yield self.check_closed_while_running()
        self.assertEqual((code, reason), (None, None))

    @gen_test
    def test_close_frame_during_open(self):
        ws = yield self.ws_connect("/slow_open")
        yield self.started.wait()
        ws.close(1000)
        code, reason = yield self.check_closed_while_running()
        self.assertEqual((code, reason), (1000, None))
        self.assertEqual(self.messages, [])

    @gen_test
    def test_disconnect_during_open(self):
        ws = yield self.ws_connect("/slow_open")
        yield self.started.wait()
        ws.protocol.stream.close()
        code, reason = yield self.check_closed_while_running()
        self.assertEqual((code, reason), (None, None))

    @gen_test
    def test_callback_can_render_after_server_close(self):
        ws = yield self.ws_connect("/server_close")
        yield ws.write_message("hello")
        self.assertIsNone((yield ws.read_message()))
        yield self.check_closed_while_running()

    @gen_test
    def test_messages_wait_for_callback(self):
        # Flow control is unchanged: a message that arrives while on_message()
        # is running is not delivered until it returns, and a close frame
        # queued behind it is not seen before that message is handled.
        ws = yield self.ws_connect("/slow_message")
        yield ws.write_message("first")
        yield self.started.wait()
        self.started.clear()
        yield ws.write_message("second")
        ws.close(1000)
        yield gen.sleep(0.05)
        self.assertEqual(self.messages, ["first"])
        self.assertFalse(self.close_future.done())
        self.release.set()
        code, reason = yield self.close_future
        self.assertEqual(self.messages, ["first", "second"])
        self.assertEqual(code, 1000)


class PermissiveOriginHandler(EchoHandler):
    def check_origin(self, origin):
        return True


class TokenOriginHandler(EchoHandler):
    def prepare(self):
        self.token_authenticated = self.get_argument("token", None) == "secret"

    def check_origin(self, origin):
        return self.token_authenticated


class TrustedOriginOverrideHandler(EchoHandler):
    def check_trusted_origin(self, origin):
        return origin.endswith(".example.com") and "evil" not in origin


class WebSocketOriginTest(WebSocketBaseTestCase):
    # Origin checks for websockets are always enabled, independent of the
    # cross_origin_protection setting. (Basic Origin/Host comparisons are
    # covered in WebSocketTest).
    def get_app(self):
        # xsrf_cookies is deprecated but still tested.
        with ignore_deprecation():
            return self._get_app()

    def _get_app(self):
        return Application(
            [
                ("/echo", EchoHandler),
                ("/permissive", PermissiveOriginHandler),
                ("/token", TokenOriginHandler),
                ("/trusted_override", TrustedOriginOverrideHandler),
            ],
            trusted_origins=["http://trusted.example.com"],
            # xsrf_cookies must not interfere with websockets, which are GET
            # requests and cannot carry an XSRF token.
            xsrf_cookies=True,
        )

    def get_http_client(self):
        # Some tests here send handshakes with self.fetch, and the websocket
        # handshake requires HTTP/1; force the use of SimpleAsyncHTTPClient.
        return SimpleAsyncHTTPClient()

    @gen.coroutine
    def connect_with_headers(self, path, headers):
        url = "ws://127.0.0.1:%d%s" % (self.get_http_port(), path)
        ws = yield websocket_connect(HTTPRequest(url, headers=headers))
        self.conns_to_close.append(ws)
        yield ws.write_message("hello")
        response = yield ws.read_message()
        self.assertEqual(response, "hello")

    @gen.coroutine
    def assert_rejected(self, path, headers):
        url = "ws://127.0.0.1:%d%s" % (self.get_http_port(), path)
        with self.assertRaises(HTTPError) as cm:
            yield websocket_connect(HTTPRequest(url, headers=headers))
        self.assertEqual(cm.exception.code, 403)

    @gen_test
    def test_same_origin_with_xsrf_cookies(self):
        yield self.connect_with_headers(
            "/echo", {"Origin": "http://127.0.0.1:%d" % self.get_http_port()}
        )

    @gen_test
    def test_no_origin(self):
        # Non-browser clients are allowed.
        yield self.connect_with_headers("/echo", {})

    @gen_test
    def test_trusted_origin(self):
        yield self.connect_with_headers(
            "/echo", {"Origin": "http://trusted.example.com"}
        )

    @gen_test
    def test_trusted_origin_cross_site(self):
        yield self.connect_with_headers(
            "/echo",
            {"Origin": "http://trusted.example.com", "Sec-Fetch-Site": "cross-site"},
        )

    @gen_test
    def test_sec_fetch_site_same_origin(self):
        # Sec-Fetch-Site takes precedence over the Origin/Host comparison
        # (which may fail if a proxy rewrites the Host header).
        yield self.connect_with_headers(
            "/echo",
            {"Origin": "http://proxied.example.com", "Sec-Fetch-Site": "same-origin"},
        )

    @gen_test
    def test_sec_fetch_site_cross_site(self):
        yield self.assert_rejected(
            "/echo",
            {"Origin": "http://evil.example.com", "Sec-Fetch-Site": "cross-site"},
        )

    @gen_test
    def test_sec_fetch_site_same_site(self):
        yield self.assert_rejected(
            "/echo",
            {"Origin": "http://sub.example.com", "Sec-Fetch-Site": "same-site"},
        )

    @gen_test
    def test_check_origin_override(self):
        yield self.connect_with_headers(
            "/permissive",
            {"Origin": "http://evil.example.com", "Sec-Fetch-Site": "cross-site"},
        )

    def test_mixed_case_upgrade_header(self):
        # The Upgrade header is case-insensitive; a mixed-case value must not
        # bypass the origin check.
        response = self.fetch(
            "/echo",
            headers={
                "Upgrade": "WebSocket",
                "Connection": "Upgrade",
                "Origin": "http://evil.example.com",
                "Sec-WebSocket-Version": "13",
                "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ==",
            },
        )
        self.assertEqual(response.code, 403)

    @gen_test
    def test_check_origin_after_prepare(self):
        # check_origin may depend on state set in prepare (e.g. by
        # authentication). This handler allows any origin if a token is
        # present.
        yield self.connect_with_headers(
            "/token?token=secret",
            {"Origin": "http://evil.example.com", "Sec-Fetch-Site": "cross-site"},
        )
        yield self.connect_with_headers(
            "/token?token=secret", {"Origin": "http://evil.example.com"}
        )
        yield self.assert_rejected(
            "/token",
            {"Origin": "http://evil.example.com", "Sec-Fetch-Site": "cross-site"},
        )

    @gen_test
    def test_check_trusted_origin_override(self):
        # The default check_origin calls check_trusted_origin.
        yield self.connect_with_headers(
            "/trusted_override",
            {"Origin": "http://sub.example.com", "Sec-Fetch-Site": "same-site"},
        )
        yield self.assert_rejected(
            "/trusted_override",
            {"Origin": "http://evil.example.com", "Sec-Fetch-Site": "cross-site"},
        )


@abstract_base_test
class CompressionTestMixin(WebSocketBaseTestCase):
    MESSAGE = "Hello world. Testing 123 123"

    def get_app(self):
        class LimitedHandler(TestWebSocketHandler):
            @property
            def max_message_size(self):
                return 1024

            def on_message(self, message):
                self.write_message(str(len(message)))

        return Application(
            [
                (
                    "/echo",
                    EchoHandler,
                    dict(compression_options=self.get_server_compression_options()),
                ),
                (
                    "/limited",
                    LimitedHandler,
                    dict(compression_options=self.get_server_compression_options()),
                ),
            ]
        )

    def get_server_compression_options(self):
        return None

    def get_client_compression_options(self):
        return None

    def verify_wire_bytes(self, bytes_in: int, bytes_out: int) -> None:
        raise NotImplementedError()

    @gen_test
    def test_message_sizes(self):
        ws = yield self.ws_connect(
            "/echo", compression_options=self.get_client_compression_options()
        )
        # Send the same message three times so we can measure the
        # effect of the context_takeover options.
        for i in range(3):
            ws.write_message(self.MESSAGE)
            response = yield ws.read_message()
            self.assertEqual(response, self.MESSAGE)
        self.assertEqual(ws.protocol._message_bytes_out, len(self.MESSAGE) * 3)
        self.assertEqual(ws.protocol._message_bytes_in, len(self.MESSAGE) * 3)
        self.verify_wire_bytes(ws.protocol._wire_bytes_in, ws.protocol._wire_bytes_out)

    @gen_test
    def test_size_limit(self):
        ws = yield self.ws_connect(
            "/limited", compression_options=self.get_client_compression_options()
        )
        # Small messages pass through.
        ws.write_message("a" * 128)
        response = yield ws.read_message()
        self.assertEqual(response, "128")
        # This message is too big after decompression, but it compresses
        # down to a size that will pass the initial checks.
        ws.write_message("a" * 2048)
        response = yield ws.read_message()
        self.assertIsNone(response)


@skipNotCPython
class CompressedMessageMemoryTest(WebSocketBaseTestCase):
    MAX_MESSAGE_SIZE = 1024 * 1024

    def get_app(self):
        return Application(
            [("/", EchoHandler, dict(compression_options={}))],
            websocket_max_message_size=self.MAX_MESSAGE_SIZE,
        )

    @gen_test
    def test_compression_bomb(self):
        # A small compressed message that decompresses to far more than
        # max_message_size must be rejected without decompressing it all
        # into memory. (Peak memory is about twice max_message_size as of
        # 2026-10.)
        ws = yield self.ws_connect("/", compression_options={})
        message = b"\0" * (16 * self.MAX_MESSAGE_SIZE)
        with assert_memory_budget(
            self.MAX_MESSAGE_SIZE,
            max_ratio=3,
            msg="Decompressing a message is not bounded by max_message_size",
        ):
            ws.write_message(message, binary=True)
            response = yield ws.read_message()
        self.assertIsNone(response)
        self.assertEqual(ws.close_code, 1009)


class InvalidCompressedDataTest(WebSocketBaseTestCase):
    def get_app(self):
        return Application([("/", EchoHandler, dict(compression_options={}))])

    @gen_test
    def test_invalid_compressed_data(self):
        # A compressed message that isn't valid deflate data closes the
        # connection (and is not logged as an uncaught exception).
        ws = yield self.ws_connect("/", compression_options={})
        ws.protocol._write_frame(True, 0x1, b"\xff\xff\xff", flags=ws.protocol.RSV1)
        response = yield ws.read_message()
        self.assertIsNone(response)
        self.assertEqual(ws.close_code, 1007)

    @gen_test
    def test_control_frame_between_compressed_fragments(self):
        # Control frames may be interleaved with the fragments of a
        # message. They are never compressed, so they must not reset the
        # compression flag taken from the message's first frame.
        ws = yield self.ws_connect("/", compression_options={})
        message = "Hello world. Testing 123 123"
        assert ws.protocol._compressor is not None
        data = ws.protocol._compressor.compress(message.encode())
        ws.protocol._write_frame(False, 0x1, data[:5], flags=ws.protocol.RSV1)
        ws.protocol._write_frame(True, 0x9, b"ping")
        ws.protocol._write_frame(True, 0x0, data[5:])
        response = yield ws.read_message()
        self.assertEqual(response, message)


@abstract_base_test
class UncompressedTestMixin(CompressionTestMixin):
    """Specialization of CompressionTestMixin when we expect no compression."""

    def verify_wire_bytes(self, bytes_in, bytes_out):
        # Bytes out includes the 4-byte mask key per message.
        self.assertEqual(bytes_out, 3 * (len(self.MESSAGE) + 6))
        self.assertEqual(bytes_in, 3 * (len(self.MESSAGE) + 2))


class NoCompressionTest(UncompressedTestMixin):
    pass


# If only one side tries to compress, the extension is not negotiated.
class ServerOnlyCompressionTest(UncompressedTestMixin):
    def get_server_compression_options(self):
        return {}


class ClientOnlyCompressionTest(UncompressedTestMixin):
    def get_client_compression_options(self):
        return {}


class DefaultCompressionTest(CompressionTestMixin):
    def get_server_compression_options(self):
        return {}

    def get_client_compression_options(self):
        return {}

    def verify_wire_bytes(self, bytes_in, bytes_out):
        self.assertLess(bytes_out, 3 * (len(self.MESSAGE) + 6))
        self.assertLess(bytes_in, 3 * (len(self.MESSAGE) + 2))
        # Bytes out includes the 4 bytes mask key per message.
        self.assertEqual(bytes_out, bytes_in + 12)


class RawHandshakeMixin(WebSocketBaseTestCase):
    async def raw_handshake(
        self, extensions: str, path: str = "/echo"
    ) -> tuple[str, HTTPHeaders]:
        stream = IOStream(socket.socket())
        self.conns_to_close.append(stream)
        await stream.connect(("127.0.0.1", self.get_http_port()))
        stream.write(
            b"GET " + path.encode() + b" HTTP/1.1\r\nHost: 127.0.0.1\r\n"
            b"Upgrade: websocket\r\nConnection: Upgrade\r\n"
            b"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
            b"Sec-WebSocket-Version: 13\r\n"
            b"Sec-WebSocket-Extensions: " + extensions.encode() + b"\r\n\r\n"
        )
        data = await stream.read_until(b"\r\n\r\n")
        start_line, _, headers = data.decode().partition("\r\n")
        return start_line, HTTPHeaders.parse(headers)

    async def handshake(self, extensions: str) -> HTTPHeaders:
        start_line, headers = await self.raw_handshake(extensions)
        self.assertEqual(start_line, "HTTP/1.1 101 Switching Protocols")
        return headers


class InvalidCompressionOfferTest(RawHandshakeMixin):
    def get_app(self):
        return Application([("/echo", EchoHandler, dict(compression_options={}))])

    @gen_test
    async def test_invalid_offers(self):
        # The server declines offers it can't accept, as RFC 7692 requires,
        # instead of failing the handshake.
        for params in [
            "server_max_window_bits=abc",
            "server_max_window_bits=16",
            "server_max_window_bits=8",  # newer zlibs can't compress with 8
            "client_max_window_bits=7",
            "server_max_window_bits=" + "1" * 5000,
            "foo=1",
            "server_max_window_bits=+15",
            "server_max_window_bits=1_5",
            "server_max_window_bits*=utf-8''15%0A",
            "server_max_window_bits*=utf-8''15%0D%0AX-Injected:%20y",
            "server_no_context_takeover=1",
            "client_no_context_takeover*=utf-8''%0D%0AX-Injected:%20y",
        ]:
            with self.subTest(params[:40]):
                headers = await self.handshake("permessage-deflate; " + params)
                self.assertNotIn("Sec-WebSocket-Extensions", headers)

    @gen_test
    async def test_malformed_extensions_header(self):
        # Headers that _parse_header rejects with ValueError used to become a
        # 500 response and an error log. Now all extensions are declined, so
        # the handshake succeeds without them. The mixed RFC 2231
        # continuations only fail before Python 3.13.5, which accepts them
        # (and then declines the unknown parameter).
        for extensions in [
            "permessage-deflate; a*=1; a*1=2",
            "x; a*=1; a*1=2",
            "permessage-deflate; a*=idna''%ff",
            "x; a*=idna''%ff",
            "permessage-deflate, x; a*=idna''%ff",
        ]:
            with self.subTest(extensions):
                headers = await self.handshake(extensions)
                self.assertNotIn("Sec-WebSocket-Extensions", headers)

    @gen_test
    async def test_second_offer_accepted(self):
        headers = await self.handshake(
            "permessage-deflate; server_max_window_bits=abc, permessage-deflate"
        )
        self.assertEqual(headers["Sec-WebSocket-Extensions"], "permessage-deflate")

    @gen_test
    async def test_no_context_takeover_accepted(self):
        # Valueless parameters are accepted and echoed back.
        headers = await self.handshake(
            "permessage-deflate; server_no_context_takeover; client_no_context_takeover"
        )
        self.assertEqual(
            headers["Sec-WebSocket-Extensions"],
            "permessage-deflate; client_no_context_takeover; server_no_context_takeover",
        )


class HandshakeValueErrorTest(RawHandshakeMixin):
    def get_app(self):
        class Handler(EchoHandler):
            def set_header(self, name, value):
                if name == "Sec-WebSocket-Extensions":
                    raise ValueError("simulated invalid header")
                super().set_header(name, value)

        return Application([("/echo", Handler, dict(compression_options={}))])

    @gen_test
    async def test_value_error_before_upgrade(self):
        # A ValueError raised before the connection is upgraded used to
        # crash in _abort() (there is no stream yet), producing a 500 and
        # an error log. Now it's a 400.
        start_line, headers = await self.raw_handshake("permessage-deflate")
        self.assertEqual(start_line, "HTTP/1.1 400 Bad Request")
        self.assertNotIn("Upgrade", headers)
        self.assertNotIn("Sec-WebSocket-Accept", headers)


class ClientNoContextTakeoverTest(WebSocketBaseTestCase):
    MESSAGE = "Hello world. Testing 123 123"

    def get_app(self):
        class Handler(EchoHandler):
            def set_header(self, name, value):
                # Our client doesn't offer client_no_context_takeover, but
                # a server may require it anyway.
                if name == "Sec-WebSocket-Extensions":
                    value += "; client_no_context_takeover"
                super().set_header(name, value)

        return Application([("/", Handler, dict(compression_options={}))])

    @gen_test
    def test_client_no_context_takeover(self):
        ws = yield self.ws_connect("/", compression_options={})
        self.assertIsNotNone(ws.protocol._compressor)
        sizes = []
        for i in range(3):
            before = ws.protocol._wire_bytes_out
            ws.write_message(self.MESSAGE)
            response = yield ws.read_message()
            self.assertEqual(response, self.MESSAGE)
            sizes.append(ws.protocol._wire_bytes_out - before)
        # Without context takeover, repeated messages don't get smaller.
        self.assertEqual(sizes, [sizes[0]] * 3)


@abstract_base_test
class MaskFunctionMixin(TestCase):
    # Subclasses should define self.mask(mask, data)
    def mask(self, mask: bytes, data: bytes) -> bytes:
        raise NotImplementedError()

    def test_mask(self: typing.Any):
        self.assertEqual(self.mask(b"abcd", b""), b"")
        self.assertEqual(self.mask(b"abcd", b"b"), b"\x03")
        self.assertEqual(self.mask(b"abcd", b"54321"), b"TVPVP")
        self.assertEqual(self.mask(b"ZXCV", b"98765432"), b"c`t`olpd")
        # Include test cases with \x00 bytes (to ensure that the C
        # extension isn't depending on null-terminated strings) and
        # bytes with the high bit set (to smoke out signedness issues).
        self.assertEqual(
            self.mask(b"\x00\x01\x02\x03", b"\xff\xfb\xfd\xfc\xfe\xfa"),
            b"\xff\xfa\xff\xff\xfe\xfb",
        )
        self.assertEqual(
            self.mask(b"\xff\xfb\xfd\xfc", b"\x00\x01\x02\x03\x04\x05"),
            b"\xff\xfa\xff\xff\xfb\xfe",
        )

    def test_lengths(self: typing.Any):
        # Cover every alignment of the tail as well as longer inputs.
        mask = b"\x9b\x31\xe7\x04"
        for n in list(range(40)) + [255, 256, 1000, 65537]:
            data = bytes((i * 7 + 3) & 0xFF for i in range(n))
            expected = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
            with self.subTest(n=n):
                self.assertEqual(self.mask(mask, data), expected)

    def test_length_validation(self: typing.Any):
        # Test all lengths of mask that are not 4 bytes.
        for mask in (b"", b"a", b"ab", b"abc", b"abcde", b"abcdef"):
            with self.subTest(mask=mask):
                with self.assertRaises(ValueError):
                    self.mask(mask, b"data asdf")


class PythonIntMaskFunctionTest(MaskFunctionMixin):
    def mask(self, mask, data):
        return _websocket_mask_int(mask, data)


class PythonLoopMaskFunctionTest(MaskFunctionMixin):
    def mask(self, mask, data):
        return _websocket_mask_loop(mask, data)


@unittest.skipIf(speedups is None, "tornado.speedups module not present")
class CythonMaskFunctionTest(MaskFunctionMixin):
    def mask(self, mask, data):
        return speedups.websocket_mask(mask, data)


class ServerPeriodicPingTest(WebSocketBaseTestCase):
    def get_app(self):
        class PingHandler(TestWebSocketHandler):
            def on_pong(self, data):
                self.write_message("got pong")

        return Application(
            [("/", PingHandler)],
            websocket_ping_interval=0.01,
            websocket_ping_timeout=0,
        )

    @gen_test
    def test_server_ping(self):
        ws = yield self.ws_connect("/")
        for i in range(3):
            response = yield ws.read_message()
            self.assertEqual(response, "got pong")
        # TODO: test that the connection gets closed if ping responses stop.


class ClientPeriodicPingTest(WebSocketBaseTestCase):
    def get_app(self):
        class PingHandler(TestWebSocketHandler):
            def on_ping(self, data):
                self.write_message("got ping")

        return Application([("/", PingHandler)])

    @gen_test
    def test_client_ping(self):
        ws = yield self.ws_connect("/", ping_interval=0.01, ping_timeout=0)
        for i in range(3):
            response = yield ws.read_message()
            self.assertEqual(response, "got ping")
        ws.close()


class ServerPingTimeoutTest(WebSocketBaseTestCase):
    def get_app(self):
        self.handlers: list[WebSocketHandler] = []
        test = self

        class PingHandler(TestWebSocketHandler):
            def initialize(self, close_future=None, compression_options=None):
                self.handlers = test.handlers
                # capture the handler instance so we can interrogate it later
                self.handlers.append(self)
                return super().initialize(
                    close_future=close_future, compression_options=compression_options
                )

        app = Application([("/", PingHandler)])
        return app

    @staticmethod
    def install_hook(ws):
        """Optionally suppress the client's "pong" response."""

        ws.drop_pongs = False
        ws.pongs_received = 0

        def wrapper(fcn):
            def _inner(opcode: int, data: bytes):
                if opcode == 0xA:  # NOTE: 0x9=ping, 0xA=pong
                    ws.pongs_received += 1
                    if ws.drop_pongs:
                        # prevent pong responses
                        return
                # leave all other responses unchanged
                return fcn(opcode, data)

            return _inner

        ws.protocol._handle_message = wrapper(ws.protocol._handle_message)

    @gen_test
    def test_client_ping_timeout(self):
        # websocket client
        interval = 0.2
        ws = yield self.ws_connect(
            "/", ping_interval=interval, ping_timeout=interval / 4
        )
        self.install_hook(ws)

        # websocket handler (server side)
        handler = self.handlers[0]

        for _ in range(5):
            # wait for the ping period
            yield gen.sleep(interval)

            # connection should still be open from the server end
            self.assertIsNone(handler.close_code)
            self.assertIsNone(handler.close_reason)

            # connection should still be open from the client end
            assert ws.protocol.close_code is None

        # Check that our hook is intercepting messages; allow for
        # some variance in timing (due to e.g. cpu load)
        self.assertGreaterEqual(ws.pongs_received, 4)

        # suppress the pong response message
        ws.drop_pongs = True

        # give the server time to register this
        yield gen.sleep(interval * 1.5)

        # connection should be closed from the server side
        self.assertEqual(handler.close_code, 1000)
        self.assertEqual(handler.close_reason, "ping timed out")

        # client should have received a close operation
        self.assertEqual(ws.protocol.close_code, 1000)


class UnawaitedWriteTest(WebSocketBaseTestCase):
    # Awaiting the Future returned by write_message is optional, so a write
    # that fails because the connection closed before it was sent must not
    # be logged as an unretrieved exception if nobody awaits it.
    def get_app(self):
        test = self
        self.handler_future: Future[WebSocketHandler] = Future()

        class Handler(TestWebSocketHandler):
            def open(self):
                test.handler_future.set_result(self)

        return Application([("/", Handler)])

    def write_then_close(self, handler):
        # Larger than the socket buffers, so part of it is still unsent
        # (the client never reads) when the connection closes.
        handler.write_message(b"x" * (16 << 20), binary=True)
        handler.ws_connection.stream.close()

    @gen_test
    def test_unawaited_write_on_closed_connection(self):
        errors = []
        asyncio.get_running_loop().set_exception_handler(
            lambda loop, context: errors.append(context)
        )
        ws = yield self.ws_connect("/")
        handler = yield self.handler_future
        self.write_then_close(handler)
        yield ws.read_message()
        for i in range(3):
            yield gen.moment
        gc.collect()
        self.assertEqual(errors, [])

    @gen_test
    def test_awaited_write_on_closed_connection(self):
        # Awaiting the Future still raises WebSocketClosedError.
        ws = yield self.ws_connect("/")
        handler = yield self.handler_future
        fut = handler.write_message(b"x" * (16 << 20), binary=True)
        handler.ws_connection.stream.close()
        with self.assertRaises(WebSocketClosedError):
            yield fut
        yield ws.read_message()


class FloodTest(WebSocketBaseTestCase):
    def get_app(self):
        test = self
        self.handler_future: Future[WebSocketHandler] = Future()
        self.pings: list[bytes] = []
        self.num_messages = 0

        class Handler(TestWebSocketHandler):
            def open(self):
                test.handler_future.set_result(self)

            def on_message(self, message):
                test.num_messages += 1

            def on_ping(self, data):
                test.pings.append(data)

        return Application([("/", Handler)])

    @gen_test
    def test_many_small_messages_yield(self):
        # Reading many small frames that have all arrived at once yields
        # to the IOLoop periodically instead of blocking it until they have
        # all been processed.
        num_messages = 5000
        # Masked binary frames with a one-byte payload and an all-zero mask.
        frames = b"\x82\x81\x00\x00\x00\x00x" * num_messages
        stream = IOStream(socket.socket())
        self.conns_to_close.append(stream)
        yield stream.connect(("127.0.0.1", self.get_http_port()))
        stream.write(
            b"GET / HTTP/1.1\r\nHost: 127.0.0.1\r\nUpgrade: websocket\r\n"
            b"Connection: Upgrade\r\nSec-WebSocket-Version: 13\r\n"
            b"Sec-WebSocket-Key: MDEyMzQ1Njc4OWFiY2RlZg==\r\n\r\n" + frames
        )
        yield self.handler_future

        ticks = [0]

        def tick():
            if self.num_messages < num_messages:
                ticks[0] += 1
                self.io_loop.add_callback(tick)

        tick()
        while self.num_messages < num_messages:
            yield gen.sleep(0.01)
        self.assertGreater(ticks[0], 10)

    @gen_test
    def test_pong_most_recent_ping(self):
        # While a pong is waiting to be sent, we only respond to the most
        # recent of any further pings.
        ws = yield self.ws_connect("/")
        handler = yield self.handler_future
        protocol = handler.ws_connection
        assert protocol is not None
        written: list[tuple[int, bytes]] = []
        write_futures: list[Future[None]] = []

        def write_frame(fin, opcode, data, flags=0):
            written.append((opcode, data))
            write_futures.append(Future())
            return write_futures[-1]

        protocol._write_frame = write_frame

        for data in [b"1", b"2", b"3"]:
            ws.ping(data)
        while len(self.pings) < 3:
            yield gen.sleep(0.01)
        self.assertEqual(self.pings, [b"1", b"2", b"3"])
        # Only the first pong has been written; the second is skipped and the
        # third is sent once the first has been.
        self.assertEqual(written, [(0xA, b"1")])
        write_futures[0].set_result(None)
        yield gen.moment
        self.assertEqual(written, [(0xA, b"1"), (0xA, b"3")])
        write_futures[1].set_result(None)
        yield gen.moment
        self.assertEqual(written, [(0xA, b"1"), (0xA, b"3")])

        # Once nothing is outstanding, pings are answered immediately.
        ws.ping(b"4")
        while len(self.pings) < 4:
            yield gen.sleep(0.01)
        self.assertEqual(written[-1], (0xA, b"4"))


class PingCalculationTest(TestCase):
    def test_ping_sleep_time(self):
        from tornado.websocket import WebSocketProtocol13

        now = datetime.datetime(2025, 1, 1, 12, 0, 0, tzinfo=datetime.UTC)
        interval = 10  # seconds
        last_ping_time = datetime.datetime(2025, 1, 1, 11, 59, 54, tzinfo=datetime.UTC)
        sleep_time = WebSocketProtocol13.ping_sleep_time(
            last_ping_time=last_ping_time.timestamp(),
            interval=interval,
            now=now.timestamp(),
        )
        self.assertEqual(sleep_time, 4)


class ManualPingTest(WebSocketBaseTestCase):
    def get_app(self):
        class PingHandler(TestWebSocketHandler):
            def on_ping(self, data):
                self.write_message(data, binary=isinstance(data, bytes))

        return Application([("/", PingHandler)])

    @gen_test
    def test_manual_ping(self):
        ws = yield self.ws_connect("/")

        self.assertRaises(ValueError, ws.ping, "a" * 126)

        ws.ping("hello")
        resp = yield ws.read_message()
        # on_ping always sees bytes.
        self.assertEqual(resp, b"hello")

        ws.ping(b"binary hello")
        resp = yield ws.read_message()
        self.assertEqual(resp, b"binary hello")


class MaxMessageSizeTest(WebSocketBaseTestCase):
    def get_app(self):
        return Application([("/", EchoHandler)], websocket_max_message_size=1024)

    @gen_test
    def test_large_message(self):
        ws = yield self.ws_connect("/")

        # Write a message that is allowed.
        msg = "a" * 1024
        ws.write_message(msg)
        resp = yield ws.read_message()
        self.assertEqual(resp, msg)

        # Write a message that is too large.
        ws.write_message(msg + "b")
        resp = yield ws.read_message()
        # A message of None means the other side closed the connection.
        self.assertIs(resp, None)
        self.assertEqual(ws.close_code, 1009)
        self.assertEqual(ws.close_reason, "message too big")
        # TODO: Needs tests of messages split over multiple
        # continuation frames.


class FakeHandshakeServer(TCPServer):
    """Answers a websocket handshake request with a fixed 101 response."""

    def __init__(
        self,
        connection: bytes = b"Upgrade",
        upgrade: bytes = b"websocket",
        accept: bytes | None = None,
        extra: bytes = b"",
    ) -> None:
        super().__init__()
        self.connection = connection
        self.upgrade = upgrade
        self.accept = accept
        self.extra = extra
        # Set when the handler for the client connection has finished.
        self.handler_future: Future[None] = Future()

    async def handle_stream(self, stream: IOStream, address: typing.Any) -> None:
        try:
            request = await stream.read_until(b"\r\n\r\n")
            key = b""
            for line in request.split(b"\r\n"):
                name, _, value = line.partition(b":")
                if name.strip().lower() == b"sec-websocket-key":
                    key = value.strip()
            accept = self.accept
            if accept is None:
                from tornado.websocket import WebSocketProtocol13

                accept = WebSocketProtocol13.compute_accept_value(key).encode()
            stream.write(
                b"HTTP/1.1 101 Switching Protocols\r\n"
                b"Upgrade: " + self.upgrade + b"\r\n"
                b"Connection: " + self.connection + b"\r\n"
                b"Sec-WebSocket-Accept: " + accept + b"\r\n" + self.extra + b"\r\n"
            )
            await stream.read_until_close()
        finally:
            self.handler_future.set_result(None)


class WebSocketClientHandshakeTest(AsyncTestCase):
    def setUp(self):
        super().setUp()
        self.servers = []

    def tearDown(self):
        for server in self.servers:
            server.stop()
        super().tearDown()

    def start_fake_server(
        self, **kwargs: typing.Any
    ) -> tuple[FakeHandshakeServer, int]:
        server = FakeHandshakeServer(**kwargs)
        sock, port = bind_unused_port()
        server.add_socket(sock)
        self.servers.append(server)
        return server, port

    @gen_test
    def test_connection_header_token_list(self):
        # RFC 6455 section 4.1: Connection is a comma-separated token list,
        # so common values like "keep-alive, Upgrade" must be accepted.
        server, port = self.start_fake_server(connection=b"keep-alive, Upgrade")
        ws = yield websocket_connect("ws://127.0.0.1:%d/" % port)
        self.assertEqual(ws.headers["Connection"], "keep-alive, Upgrade")
        ws.close()
        ws.stream.close()
        yield server.handler_future

    @gen_test
    def test_upgrade_header_case_insensitive(self):
        server, port = self.start_fake_server(upgrade=b"WebSocket")
        ws = yield websocket_connect("ws://127.0.0.1:%d/" % port)
        ws.close()
        ws.stream.close()
        yield server.handler_future

    @gen_test
    def test_connection_header_without_upgrade_token(self):
        server, port = self.start_fake_server(connection=b"keep-alive")
        with self.assertRaises(WebSocketError) as cm:
            yield websocket_connect("ws://127.0.0.1:%d/" % port)
        self.assertIn("Connection", str(cm.exception))
        yield server.handler_future

    @gen_test
    def test_invalid_accept_header(self):
        server, port = self.start_fake_server(accept=b"invalid")
        with self.assertRaises(WebSocketError) as cm:
            yield websocket_connect("ws://127.0.0.1:%d/" % port)
        self.assertIn("Sec-WebSocket-Accept", str(cm.exception))
        yield server.handler_future

    @gen_test
    def test_unsupported_extension(self):
        server, port = self.start_fake_server(
            extra=b"Sec-WebSocket-Extensions: x-unknown\r\n"
        )
        with self.assertRaises(WebSocketError):
            yield websocket_connect("ws://127.0.0.1:%d/" % port)
        yield server.handler_future
