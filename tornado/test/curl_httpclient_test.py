# Tests for tornado.curl_httpclient
#
# Most of our tests actually live in HTTPClientCommonTestCase in httpclient_test.py.
# New tests should be added there unless they deal with implementation details specific
# to CurlAsyncHTTPClient.
#
# Subclasses of AsyncHTTPTestCase in this file should override get_http_client to return
# an instance of CurlAsyncHTTPClient. Tests that do not do this will actually be run
# with the default HTTP client instead, which is sometimes overridden to be a different
# implementation.
import asyncio
from contextlib import contextmanager
import gc
import gzip
from hashlib import md5
import os
import ssl
import unittest
from unittest import mock
import weakref

from tornado import gen
from tornado.escape import utf8
from tornado.httpclient import HTTPError
from tornado.httputil import HTTPHeaders
from tornado.log import app_log
from tornado.iostream import IOStream, StreamClosedError
from tornado.netutil import add_accept_handler, ssl_options_to_context
from tornado.test import httpclient_test
from tornado.test.util import (
    AsyncHTTPSTestCase,
    AsyncHTTPTestCase,
    AsyncTestCase,
    assert_linear_scaling,
    curl_uses_schannel,
    skipNotCPython,
)
from tornado.testing import ExpectLog, bind_unused_port, gen_test
from tornado.web import Application, RequestHandler

try:
    import pycurl
except ImportError:
    pycurl = None  # type: ignore

if pycurl is not None:
    from tornado.curl_httpclient import (
        CurlAsyncHTTPClient,
        CurlError,
        _CurlStreamingBuffer,
    )


def create_client(**kwargs):
    return CurlAsyncHTTPClient(
        force_instance=True, defaults=dict(allow_ipv6=False), **kwargs
    )


@unittest.skipIf(pycurl is None, "pycurl module not present")
class CurlHTTPClientCommonTestCase(httpclient_test.HTTPClientCommonTestCase):
    decompresses_brotli = pycurl is not None and "brotli" in pycurl.version

    def get_http_client(self):
        client = CurlAsyncHTTPClient(defaults=dict(allow_ipv6=False))
        # make sure AsyncHTTPClient magic doesn't give us the wrong class
        self.assertTrue(isinstance(client, CurlAsyncHTTPClient))
        return client

    def test_unexpected_encoding_refused(self):
        # libcurl would decode this gzip response even though only deflate
        # was requested, so it must be refused instead.
        with self.assertRaises(HTTPError) as cm:
            self.fetch(
                "/gzip_bomb?size=1024",
                decompress_response={"deflate"},
                raise_error=True,
            )
        self.assertIn("Content-Encoding 'gzip'", str(cm.exception))

    def test_streaming_pause_and_resume(self):
        # With a small buffer the transfer is paused and resumed many times
        # over one response. libcurl re-delivers the chunk that was in
        # flight when it was paused, so that chunk must not be consumed
        # twice.
        chunks: list[bytes] = []
        with mock.patch.object(_CurlStreamingBuffer, "max_buffer_size", 1024):
            response = self.fetch("/large_body", streaming_callback=chunks.append)
        self.assertEqual(response.code, 200)
        self.assertEqual(b"".join(chunks), httpclient_test.large_body())

    def test_concurrent_paused_streams(self):
        # Several streaming requests in flight at once, each pausing and
        # resuming repeatedly: pausing one transfer must not disturb another.
        client = create_client(max_clients=4)
        buffers = [bytearray() for _ in range(8)]
        try:
            with mock.patch.object(_CurlStreamingBuffer, "max_buffer_size", 1024):
                self.io_loop.run_sync(
                    lambda: gen.multi(
                        [
                            client.fetch(
                                self.get_url("/large_body"),
                                streaming_callback=buf.extend,
                            )
                            for buf in buffers
                        ]
                    )
                )
        finally:
            client.close()
        for buf in buffers:
            self.assertEqual(bytes(buf), httpclient_test.large_body())

    @skipNotCPython
    def test_client_not_leaked_by_write_callbacks(self):
        # The WRITEFUNCTION callbacks installed for both the buffered and
        # the streaming path hold references to the client and to the curl
        # handle. They must not keep the client alive after close().

        def use_and_close_a_client():
            client = create_client()
            self.io_loop.run_sync(lambda: client.fetch(self.get_url("/hello")))
            self.io_loop.run_sync(
                lambda: client.fetch(
                    self.get_url("/large_body"),
                    streaming_callback=lambda chunk: None,
                )
            )
            client.close()
            return weakref.ref(client)

        ref = use_and_close_a_client()
        gc.collect()
        self.assertIsNone(ref())

    def test_streaming_callback_exception(self):
        # An exception in the streaming_callback is logged, and does not
        # stop the transfer or leave it paused forever.
        chunks: list[bytes] = []

        def streaming_callback(chunk):
            chunks.append(chunk)
            if len(chunks) == 1:
                raise ZeroDivisionError()

        with mock.patch.object(_CurlStreamingBuffer, "max_buffer_size", 1024):
            with ExpectLog(app_log, "Exception in callback"):
                response = self.fetch(
                    "/large_body", streaming_callback=streaming_callback
                )
        self.assertEqual(response.code, 200)
        self.assertEqual(b"".join(chunks), httpclient_test.large_body())


class DigestAuthHandler(RequestHandler):
    def initialize(self, username, password, charset=None):
        self.username = username
        self.password = password
        self.charset = charset

    def get(self):
        realm = "test"
        opaque = "asdf"
        # Real implementations would use a random nonce.
        nonce = "1234"

        auth_header = self.request.headers.get("Authorization", None)
        if auth_header is not None:
            auth_mode, params = auth_header.split(" ", 1)
            assert auth_mode == "Digest"
            param_dict = {}
            for pair in params.split(","):
                k, v = pair.strip().split("=", 1)
                if v[0] == '"' and v[-1] == '"':
                    v = v[1:-1]
                param_dict[k] = v
            assert param_dict["realm"] == realm
            assert param_dict["opaque"] == opaque
            assert param_dict["nonce"] == nonce
            assert param_dict["username"] == self.username
            assert param_dict["uri"] == self.request.path
            h1 = md5(utf8(f"{self.username}:{realm}:{self.password}")).hexdigest()
            h2 = md5(utf8(f"{self.request.method}:{self.request.path}")).hexdigest()
            digest = md5(utf8(f"{h1}:{nonce}:{h2}")).hexdigest()
            if digest == param_dict["response"]:
                self.write("ok")
            else:
                self.write("fail")
        else:
            self.set_status(401)
            challenge = f'Digest realm="{realm}", nonce="{nonce}", opaque="{opaque}"'
            if self.charset is not None:
                challenge += f', charset="{self.charset}"'
            self.set_header("WWW-Authenticate", challenge)


class CustomReasonHandler(RequestHandler):
    def get(self):
        self.set_status(200, "Custom reason")


class CustomFailReasonHandler(RequestHandler):
    def get(self):
        self.set_status(400, "Custom reason")


class NonUtf8HeaderHandler(RequestHandler):
    def get(self):
        self.set_header("X-Test", "caf\u00e9")


@unittest.skipIf(pycurl is None, "pycurl module not present")
class CurlHTTPClientTestCase(AsyncHTTPTestCase):
    http_client: "CurlAsyncHTTPClient"

    def setUp(self):
        super().setUp()
        self.http_client = create_client()

    def get_app(self):
        return Application(
            [
                ("/digest", DigestAuthHandler, {"username": "foo", "password": "bar"}),
                (
                    "/digest_non_ascii",
                    DigestAuthHandler,
                    # Without charset="UTF-8" (RFC 7616 section 3.3), the
                    # encoding of non-ascii credentials is unspecified. Libcurl
                    # uses UTF-8 by default, but on windows it delegates digest
                    # auth to SSPI, which uses ISO-8859-1 and fails if the
                    # password cannot be encoded that way.
                    {"username": "foo", "password": "barユ£", "charset": "UTF-8"},
                ),
                ("/custom_reason", CustomReasonHandler),
                ("/custom_fail_reason", CustomFailReasonHandler),
                ("/non_utf8_header", NonUtf8HeaderHandler),
            ]
        )

    def test_digest_auth(self):
        response = self.fetch(
            "/digest", auth_mode="digest", auth_username="foo", auth_password="bar"
        )
        self.assertEqual(response.body, b"ok")

    def test_custom_reason(self):
        response = self.fetch("/custom_reason")
        self.assertEqual(response.reason, "Custom reason")

    def test_debug_non_utf8(self):
        for debug_type, prefix in ((0, ""), (1, "< "), (2, "> ")):
            with self.subTest(debug_type=debug_type):
                with self.assertLogs("tornado.curl_httpclient", "DEBUG") as logs:
                    self.http_client._curl_debug(debug_type, b"caf\xe9\r\n\x00\xff")
                self.assertEqual(
                    [record.getMessage() for record in logs.records],
                    [prefix + "b'caf\\xe9\\r\\n\\x00\\xff'"],
                )

    def test_debug_utf8(self):
        for debug_type, expected in (
            (0, ["caf\u00e9\r\nsecond"]),
            (1, ["< caf\u00e9", "< second"]),
            (2, ["> caf\u00e9", "> second"]),
        ):
            with self.subTest(debug_type=debug_type):
                with self.assertLogs("tornado.curl_httpclient", "DEBUG") as logs:
                    self.http_client._curl_debug(
                        debug_type, utf8("caf\u00e9\r\nsecond\r\n")
                    )
                self.assertEqual(
                    [record.getMessage() for record in logs.records], expected
                )

    def test_debug_binary_data(self):
        with self.assertLogs("tornado.curl_httpclient", "DEBUG") as logs:
            for debug_type in (3, 4, 5, 6):
                self.http_client._curl_debug(debug_type, b"\x00\xff")
        self.assertEqual(
            [record.getMessage() for record in logs.records], ["> b'\\x00\\xff'"]
        )

    def test_debug_non_utf8_response_header(self):
        with self.assertLogs("tornado.curl_httpclient", "DEBUG") as logs:
            response = self.fetch("/non_utf8_header")
        self.assertEqual(response.code, 200)
        self.assertEqual(response.headers["X-Test"], "caf\u00e9")
        self.assertIn(
            "< b'X-Test: caf\\xe9\\r\\n'",
            [record.getMessage() for record in logs.records],
        )

    def test_fail_custom_reason(self):
        response = self.fetch("/custom_fail_reason")
        self.assertEqual(str(response.error), "HTTP 400: Custom reason")

    def test_digest_auth_non_ascii(self):
        response = self.fetch(
            "/digest_non_ascii",
            auth_mode="digest",
            auth_username="foo",
            auth_password="barユ£",
        )
        self.assertEqual(response.body, b"ok")

    def test_streaming_callback_not_permitted(self):
        @gen.coroutine
        def _recv_chunk(chunk):
            yield gen.moment

        with self.assertRaises(TypeError):
            self.fetch("/digest", streaming_callback=_recv_chunk)

        import asyncio

        async def _async_recv_chunk(chunk):
            await asyncio.sleep(0)

        with self.assertRaises(TypeError):
            self.fetch("/digest", streaming_callback=_async_recv_chunk)


@contextmanager
def _ignore_proxy_env_vars():
    # libcurl consults the (lowercase or uppercase) *_proxy environment
    # variables to decide whether and how to proxy a request, which can
    # override or interfere with the proxy settings the tests configure
    # explicitly. Hide them for the duration of the test so the results
    # don't depend on the environment the tests happen to run in.
    proxy_vars = [
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "no_proxy",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
    ]
    saved = {name: os.environ.pop(name) for name in proxy_vars if name in os.environ}
    try:
        yield
    finally:
        os.environ.update(saved)


class ProxyAuthEchoHandler(RequestHandler):
    def get(self):
        if self.request.headers.get("Proxy-Authorization", None) is not None:
            self.write(f"proxy auth: {self.request.headers['Proxy-Authorization']}")
        else:
            self.write("no proxy auth")


@unittest.skipIf(pycurl is None, "pycurl module not present")
class CurlHTTPClientReuseProxyAuthTestCase(AsyncHTTPTestCase):
    def setUp(self):
        self.enterContext(_ignore_proxy_env_vars())
        super().setUp()

    def get_app(self):
        # Note that we don't properly support proxy-style requests, but it works well enough
        # for this test if we start the url matcher with a wildcard.
        return Application([(".*/proxy_auth", ProxyAuthEchoHandler)])

    def get_http_client(self):
        # max_clients=1 forces us to reuse curl "easy handles". This is a regression test for
        # a bug in which proxy credentials were not cleared between requests.
        return CurlAsyncHTTPClient(
            force_instance=True,
            defaults=dict(
                allow_ipv6=False,
            ),
            max_clients=1,
        )

    def test_reuse_proxy_credentials(self):
        # Proxy credentials used on one request should not be automatically reused
        # by another request.
        response = self.fetch(
            "/proxy_auth",
            proxy_host="127.0.0.1",
            proxy_port=self.get_http_port(),
            proxy_username="foo",
            proxy_password="bar",
        )
        self.assertEqual(response.body, b"proxy auth: Basic Zm9vOmJhcg==")
        response = self.fetch(
            "/proxy_auth",
            proxy_host="127.0.0.1",
            proxy_port=self.get_http_port(),
        )
        self.assertEqual(response.body, b"no proxy auth")


class ClientCertEchoHandler(RequestHandler):
    def get(self):
        cert = self.request.get_ssl_certificate()
        if cert is not None:
            assert isinstance(cert, dict)
            self.write(f"client cert: {cert['subject']}")
        else:
            self.write("no client cert")


@unittest.skipIf(pycurl is None, "pycurl module not present")
@unittest.skipIf(
    curl_uses_schannel(), "schannel cannot load PEM client certificates from files"
)
class CurlHTTPClientReuseCertsTestCase(AsyncHTTPSTestCase):
    def setUp(self):
        self.enterContext(_ignore_proxy_env_vars())
        super().setUp()

    def get_app(self):
        return Application([(".*/client_cert", ClientCertEchoHandler)])

    def get_http_client(self):
        return CurlAsyncHTTPClient(
            force_instance=True,
            defaults=dict(
                allow_ipv6=False,
                validate_cert=False,
            ),
            max_clients=1,
        )

    def get_httpserver_options(self):
        ssl_ctx = ssl_options_to_context(self.get_ssl_options(), server_side=True)
        ssl_ctx.verify_mode = ssl.CERT_OPTIONAL
        return dict(ssl_options=ssl_ctx)

    def get_ssl_options(self):
        opts = super().get_ssl_options()
        opts["ca_certs"] = os.path.join(os.path.dirname(__file__), "test.crt")
        return opts

    def test_reuse_certs(self):
        # Client certs used on one request should not be automatically reused
        # by another request.
        response = self.fetch(
            self.get_url("/client_cert"),
            client_cert=os.path.join(os.path.dirname(__file__), "test.crt"),
            client_key=os.path.join(os.path.dirname(__file__), "test.key"),
        )
        self.assertEqual(
            response.body, b"client cert: ((('commonName', 'foo.example.com'),),)"
        )
        response = self.fetch(self.get_url("/client_cert"))
        self.assertEqual(response.body, b"no client cert")


@unittest.skipIf(pycurl is None, "pycurl module not present")
class CurlHTTPClientMaxBodySizeTestCase(httpclient_test.HTTPClientMaxBodySizeTestCase):
    # curl_httpclient does not log when it refuses a body; the message is
    # carried by the CurlError instead.
    def get_http_client(self):
        # max_clients=1 so that each test also reuses the curl handle left
        # behind by the one before it.
        return create_client(max_body_size=httpclient_test.MAX_BODY_SIZE, max_clients=1)

    def test_refusal_message(self):
        # The generic test only checks that the body was refused; make sure
        # the error says why, since libcurl's own message for a short write
        # ("Failure writing output to destination") would not.
        with self.assertRaises(CurlError) as cm:
            self.fetch("/bomb", raise_error=True)
        self.assertIn("max_body_size", str(cm.exception))

    def test_redirect_body_not_counted(self):
        # libcurl discards the body of a redirect that it follows, so a
        # redirect carrying a large body of its own does not count towards
        # the limit for the response that follows it. Not shared:
        # simple_httpclient applies max_body_size to the redirect response
        # too, and refuses this one before following it.
        response = self.fetch("/body_bearing_redirect")
        response.rethrow()
        self.assertEqual(response.body, b"a" * httpclient_test.MAX_BODY_SIZE)


@unittest.skipIf(pycurl is None, "pycurl module not present")
class CurlStreamingBufferTest(AsyncTestCase):
    """Unit tests for the buffer that feeds a ``streaming_callback``."""

    def setUp(self):
        super().setUp()
        self.timeouts_requested: list[int] = []
        test = self

        class FakeClient:
            io_loop = test.io_loop
            max_body_size = 1024 * 1024

            def _set_timeout(self, msecs):
                test.timeouts_requested.append(msecs)

        self.client = FakeClient()

    def make_buffer(self, curl, callback):
        return _CurlStreamingBuffer(
            self.client,  # type: ignore[arg-type]
            curl,
            callback,
        )

    def test_unpause_asks_for_a_socket_action(self):
        # Only libcurl 8.x reports through the timer callback that an
        # unpaused transfer is runnable again; older versions leave it
        # stalled unless we ask for a socket_action ourselves.
        paused = []

        class FakeCurl:
            def pause(self, flags):
                paused.append(flags)

        chunks: list[bytes] = []
        buf = self.make_buffer(FakeCurl(), chunks.append)
        with mock.patch.object(_CurlStreamingBuffer, "max_buffer_size", 4):
            self.assertEqual(buf.write(b"hello"), 5)
            self.assertEqual(buf.write(b"world"), pycurl.WRITEFUNC_PAUSE)
        buf.flush()
        self.assertEqual(chunks, [b"hello"])
        self.assertEqual(paused, [pycurl.PAUSE_CONT])
        self.assertEqual(self.timeouts_requested, [0])

    def test_body_too_large(self):
        # Exceeding the client's max_body_size makes write() report a short
        # write, which libcurl turns into a failed transfer, and records why
        # so that _finish can say so.
        class FakeCurl:
            def pause(self, flags):
                raise AssertionError("should not pause")

        chunks: list[bytes] = []
        buf = self.make_buffer(FakeCurl(), chunks.append)
        self.client.max_body_size = 8
        self.assertEqual(buf.write(b"12345"), 5)
        self.assertFalse(buf.body_too_large)
        # 5 + 5 > 8, so this chunk is refused rather than truncated.
        self.assertEqual(buf.write(b"67890"), 0)
        self.assertTrue(buf.body_too_large)
        buf.flush()
        self.assertEqual(chunks, [b"12345"])

    def test_unpause_error_is_ignored(self):
        # When a transfer fails while it is paused, libcurl reports the
        # failure from curl_easy_pause instead of from the write callback.
        # That is not an error in the flush itself, and must not be raised
        # into the IOLoop: _finish will pass the failure to the callback.
        class FakeCurl:
            def pause(self, flags):
                raise pycurl.error(pycurl.E_WRITE_ERROR, "write error")

        chunks: list[bytes] = []
        buf = self.make_buffer(FakeCurl(), chunks.append)
        with mock.patch.object(_CurlStreamingBuffer, "max_buffer_size", 4):
            self.assertEqual(buf.write(b"hello"), 5)
            # The buffer is full, so this chunk is left with libcurl.
            self.assertEqual(buf.write(b"world"), pycurl.WRITEFUNC_PAUSE)
        self.assertTrue(buf.paused)
        buf.flush()
        self.assertEqual(chunks, [b"hello"])
        self.assertFalse(buf.paused)
        # A failed unpause is not worth a socket_action.
        self.assertEqual(self.timeouts_requested, [])


def _raw_response(headers: bytes, body: bytes = b"ok", status: bytes = b"200 OK"):
    return (
        b"HTTP/1.1 "
        + status
        + b"\r\nContent-Length: %d\r\nConnection: close\r\n" % len(body)
        + headers
        + b"\r\n"
        + body
    )


@unittest.skipIf(pycurl is None, "pycurl module not present")
class CurlContentEncodingCheckTest(AsyncTestCase):
    # The check in _curl_header_callback that refuses a Content-Encoding the
    # caller did not enable. These responses can't be produced by a Tornado
    # server, so they come from a raw socket.

    def setUp(self):
        super().setUp()
        self.responses: dict[str, bytes] = {}
        sock, self.port = bind_unused_port()
        self.stop_accepting = add_accept_handler(sock, self.accept)
        self.sock = sock
        self.client = create_client()

    def tearDown(self):
        self.client.close()
        self.stop_accepting()
        self.sock.close()
        super().tearDown()

    def accept(self, conn, addr):
        self.io_loop.add_future(
            asyncio.ensure_future(self.serve(IOStream(conn))), lambda f: f.result()
        )

    async def serve(self, stream):
        try:
            request = await stream.read_until(b"\r\n\r\n", max_bytes=65536)
            path = request.split(b" ")[1].decode()
            await stream.write(self.responses[path])
        except StreamClosedError:
            pass
        finally:
            stream.close()

    async def fetch(self, path, **kwargs):
        return await self.client.fetch(
            "http://127.0.0.1:%d%s" % (self.port, path), raise_error=False, **kwargs
        )

    async def assert_refused(self, path, encoding, **kwargs):
        chunks: list[bytes] = []
        with self.assertRaises(HTTPError) as cm:
            await self.fetch(path, streaming_callback=chunks.append, **kwargs)
        self.assertIn("Content-Encoding %r not enabled" % encoding, str(cm.exception))
        # The response is refused before any of its body is delivered.
        self.assertEqual(chunks, [])

    @gen_test
    async def test_gzip_decoded(self):
        self.responses["/"] = _raw_response(
            b"Content-Encoding: gzip\r\n", gzip.compress(b"hello")
        )
        response = await self.fetch("/")
        self.assertEqual(response.code, 200)
        self.assertEqual(response.body, b"hello")

    @gen_test
    async def test_identity_and_empty_accepted(self):
        self.responses["/"] = _raw_response(
            b"Content-Encoding: , IDENTITY ,,\r\nContent-Encoding: identity\r\n"
        )
        response = await self.fetch("/", decompress_response={"deflate"})
        self.assertEqual(response.code, 200)
        self.assertEqual(response.body, b"ok")

    @gen_test
    async def test_refused(self):
        self.responses["/"] = _raw_response(
            b"Content-Encoding: gzip\r\n", gzip.compress(b"hello")
        )
        await self.assert_refused("/", "gzip", decompress_response={"deflate"})

    @gen_test
    async def test_refused_in_list(self):
        self.responses["/"] = _raw_response(
            b"Content-Encoding: identity, GZip\r\n" + b"X: y\r\n" * 100,
            gzip.compress(b"hello"),
        )
        await self.assert_refused("/", "gzip", decompress_response={"deflate"})

    @gen_test
    async def test_refused_in_repeated_header(self):
        self.responses["/"] = _raw_response(
            b"Content-Encoding: identity\r\nX: y\r\nContent-Encoding: gzip\r\n",
            gzip.compress(b"hello"),
        )
        await self.assert_refused("/", "gzip", decompress_response={"deflate"})

    @gen_test
    async def test_refused_in_continuation_line(self):
        # Recent versions of libcurl join an obs-fold continuation line to
        # the line before it; older ones pass it on, and HTTPHeaders refuses
        # it. Either way the body must not be decoded.
        self.responses["/"] = _raw_response(
            b"Content-Encoding: identity,\r\n gzip\r\n", gzip.compress(b"hello")
        )
        chunks: list[bytes] = []
        with self.assertRaises(HTTPError):
            await self.fetch(
                "/", decompress_response={"deflate"}, streaming_callback=chunks.append
            )
        self.assertEqual(chunks, [])

    @gen_test
    async def test_status_line_inside_block_refused(self):
        # libcurl accepts "HTTP/x: y" as a header line. It is not a new
        # status line, and treating it as one would clear the headers seen
        # before it, including a Content-Encoding that libcurl acts on.
        for line in [b"HTTP/x: y", b"HTTP/1.1 200 OK: x"]:
            with self.subTest(line):
                self.responses["/"] = _raw_response(
                    b"Content-Encoding: gzip\r\n" + line + b"\r\n",
                    gzip.compress(b"hello"),
                )
                chunks: list[bytes] = []
                with self.assertRaises(HTTPError):
                    await self.fetch(
                        "/",
                        decompress_response={"deflate"},
                        streaming_callback=chunks.append,
                    )
                self.assertEqual(chunks, [])

    @gen_test
    async def test_status_line_inside_block_not_a_new_response(self):
        # Even with decoding off, such a line does not silently drop the
        # headers before it.
        self.responses["/"] = _raw_response(b"X-Before: 1\r\nHTTP/1.1 200 OK: x\r\n")
        with self.assertRaises(HTTPError) as cm:
            await self.fetch("/", decompress_response=False)
        self.assertIn("invalid response header", str(cm.exception))

    def test_header_line_sequences(self):
        # Line sequences as libcurl passes them to the header callback,
        # including ones that only some versions of libcurl produce, so
        # this doesn't depend on the installed version.
        cases = [
            # A line of only whitespace is not the end of the block, so
            # "HTTP/x: y" after it doesn't clear the Content-Encoding.
            (
                [
                    b"HTTP/1.1 200 OK\r\n",
                    b" \r\n",
                    b"Content-Encoding: gzip\r\n",
                    b"HTTP/x: y\r\n",
                    b"\r\n",
                ],
                False,
            ),
            (
                [
                    b"HTTP/1.1 200 OK\r\n",
                    b"\t\r\n",
                    b"Content-Encoding: gzip\r\n",
                    b"\r\n",
                ],
                False,
            ),
            # Trailers, then the next response of a redirect.
            (
                [
                    b"HTTP/1.1 302 Found\r\n",
                    b"Location: /final\r\n",
                    b"\r\n",
                    b"X-Trailer: 1\r\n",
                    b"HTTP/1.1 200 OK\r\n",
                    b"Content-Encoding: deflate\r\n",
                    b"\r\n",
                ],
                True,
            ),
            (
                [
                    b"HTTP/1.1 100 Continue\r\n",
                    b"\r\n",
                    b"HTTP/1.1 200 OK\r\n",
                    b" \r\n",
                    b"Content-Encoding: identity\r\n",
                    b"\n",
                ],
                True,
            ),
            # The first line must be a status line.
            ([b"X: y\r\n", b"\r\n"], False),
            ([b"\r\n"], False),
            # HTTP/2 status lines have no reason phrase.
            ([b"HTTP/2 200 \r\n", b"content-encoding: deflate\r\n", b"\r\n"], True),
            # A block that starts with a line we don't take for a status
            # line (libcurl's CURLOPT_HTTP200ALIASES) is still checked.
            (
                [
                    b"HTTP/1.1 302 Found\r\n",
                    b"\r\n",
                    b"X-Alias:200\r\n",
                    b"Content-Encoding: gzip\r\n",
                    b"\r\n",
                ],
                False,
            ),
            # A Content-Encoding trailer doesn't affect anything.
            (
                [
                    b"HTTP/1.1 302 Found\r\n",
                    b"\r\n",
                    b"Content-Encoding: gzip\r\n",
                    b"HTTP/1.1 200 OK\r\n",
                    b"\r\n",
                ],
                True,
            ),
            # libcurl 8.11 ends the block at a line starting with CR.
            (
                [
                    b"HTTP/1.1 200 OK\r\n",
                    b"Content-Encoding: gzip\r\n",
                    b"\r \r\n",
                ],
                False,
            ),
            (
                [
                    b"HTTP/1.1 200 OK\r\n",
                    b"Content-Encoding: gzip\r\n",
                    b"\rX: y\r\n",
                ],
                False,
            ),
        ]
        client = create_client()
        self.addCleanup(client.close)
        for lines, accepted in cases:
            with self.subTest(lines=lines):
                headers = HTTPHeaders()
                info = {
                    "unexpected_encoding": None,
                    "invalid_header": None,
                    "header_state": "start",
                }
                ok = True
                for line in lines:
                    result = client._curl_header_callback(
                        headers, None, frozenset({"deflate"}), info, line
                    )
                    if result is not None:
                        ok = False
                        break
                self.assertEqual(ok, accepted)

    def test_whitespace_lines_scale_linearly(self):
        # Older versions of libcurl pass whitespace-only (obs-fold) lines
        # on by themselves. They must not re-run the encoding check.
        client = create_client()
        self.addCleanup(client.close)

        def f(n):
            headers = HTTPHeaders()
            info = {
                "unexpected_encoding": None,
                "invalid_header": None,
                "header_state": "start",
            }
            lines = [
                b"HTTP/1.1 200 OK\r\n",
                b"Content-Encoding: " + b"," * (20 * n) + b"\r\n",
            ]
            lines += [b" \r\n"] * n + [b"\r\n"]
            for line in lines:
                result = client._curl_header_callback(
                    headers, None, frozenset({"deflate"}), info, line
                )
                self.assertIsNone(result)

        assert_linear_scaling(
            f, 400, 4000, max_ratio=20, msg="whitespace lines do not scale linearly"
        )

    @gen_test
    async def test_redirect_after_trailers(self):
        # libcurl passes trailers to the header callback with no blank line
        # after them, so the next response's status line follows directly.
        chunked = b"5\r\nmoved\r\n0\r\nX-Trailer: 1\r\n\r\n"
        for decompress in [True, False]:
            with self.subTest(decompress=decompress):
                self.responses["/redirect"] = (
                    b"HTTP/1.1 302 Found\r\nLocation: /final\r\n"
                    b"Transfer-Encoding: chunked\r\nTrailer: X-Trailer\r\n\r\n"
                    + chunked
                )
                self.responses["/final"] = _raw_response(b"")
                response = await self.fetch("/redirect", decompress_response=decompress)
                self.assertEqual(response.code, 200)
                self.assertEqual(response.body, b"ok")

    @gen_test
    async def test_100_continue_then_response(self):
        # A 1xx block is followed by the real status line, which must still
        # be accepted.
        self.responses["/"] = b"HTTP/1.1 100 Continue\r\n\r\n" + _raw_response(
            b"Content-Encoding: gzip\r\n", gzip.compress(b"hello")
        )
        response = await self.fetch("/")
        self.assertEqual(response.code, 200)
        self.assertEqual(response.body, b"hello")
        self.assertEqual(response.headers["Content-Encoding"], "gzip")

    @gen_test
    async def test_refused_after_redirect(self):
        self.responses["/redirect"] = _raw_response(
            b"Location: /final\r\n", b"", b"302 Found"
        )
        self.responses["/final"] = _raw_response(
            b"Content-Encoding: gzip\r\n", gzip.compress(b"hello")
        )
        await self.assert_refused("/redirect", "gzip", decompress_response={"deflate"})

    @gen_test
    async def test_refused_on_redirect_response(self):
        # The encoding of a redirect's own (discarded) body is checked too.
        self.responses["/redirect"] = _raw_response(
            b"Location: /final\r\nContent-Encoding: gzip\r\n",
            gzip.compress(b"moved"),
            b"302 Found",
        )
        self.responses["/final"] = _raw_response(b"")
        await self.assert_refused("/redirect", "gzip", decompress_response={"deflate"})

    def test_check_scales_linearly(self):
        # The check used to run after every header line, re-splitting the
        # whole Content-Encoding value each time, so one long value
        # followed by many short lines (or many repeated Content-Encoding
        # lines) took time proportional to their product, all on the
        # IOLoop. libcurl 8.x refuses more than 5000 header lines.
        shapes = {
            "long value": lambda n: b"Content-Encoding: "
            + b"," * (20 * n)
            + b"\r\n"
            + b"a: 1\r\n" * n,
            "repeated header": lambda n: b"Content-Encoding: ,\r\n" * n,
        }
        for name, build in shapes.items():
            with self.subTest(name):

                def f(n):
                    self.responses["/"] = _raw_response(build(n))
                    response = self.io_loop.run_sync(lambda: self.fetch("/"))
                    self.assertEqual(response.code, 200)

                assert_linear_scaling(
                    f,
                    400,
                    4000,
                    max_ratio=20,
                    msg="Content-Encoding check (%s) does not scale linearly" % name,
                )
