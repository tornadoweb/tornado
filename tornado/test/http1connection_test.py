import logging
import socket

from tornado import gen, httputil
from tornado.http1connection import HTTP1Connection, HTTP1ServerConnection
from tornado.httputil import HTTPMessageDelegate, HTTPServerConnectionDelegate
from tornado.iostream import IOStream, StreamClosedError
from tornado.locks import Event
from tornado.log import app_log, gen_log
from tornado.netutil import add_accept_handler
from tornado.test.util import AsyncTestCase
from tornado.testing import ExpectLog, bind_unused_port, gen_test


class HTTP1ConnectionTest(AsyncTestCase):
    code: int | None = None

    def setUp(self):
        super().setUp()
        self.asyncSetUp()

    @gen_test
    def asyncSetUp(self):
        yield self._make_streams()

    @gen.coroutine
    def _make_streams(self):
        listener, port = bind_unused_port()
        event = Event()

        def accept_callback(conn, addr):
            self.server_stream = IOStream(conn)
            self.addCleanup(self.server_stream.close)
            event.set()

        add_accept_handler(listener, accept_callback)
        self.client_stream = IOStream(socket.socket())
        self.addCleanup(self.client_stream.close)
        yield [self.client_stream.connect(("127.0.0.1", port)), event.wait()]
        self.io_loop.remove_handler(listener)
        listener.close()

    @gen_test
    def test_1xx_does_not_read_a_second_body(self):
        # An informational (1xx) response is followed by the real response,
        # which is read by a recursive call to _read_message. Once that
        # returns, the outer call has nothing left to do: it must not fall
        # through and read a second body, which would finish the delegate
        # a second time and start a spurious read-until-close.
        conn = HTTP1Connection(self.client_stream, True)
        self.server_stream.write(b"HTTP/1.1 100 CONTINUE\r\n\r\n")
        self.server_stream.write(b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\nhello")
        self.server_stream.close()

        body = []
        finish_count = []
        close_count = []

        class Delegate(HTTPMessageDelegate):
            def data_received(self, data):
                body.append(data)

            def finish(self):
                finish_count.append(1)

            def on_connection_close(self):
                close_count.append(1)

        yield conn.read_response(Delegate())
        self.assertEqual(b"".join(body), b"hello")
        self.assertEqual(len(finish_count), 1)
        # The delegate finished normally, so it must not also be told the
        # connection closed on it.
        self.assertEqual(len(close_count), 0)

    @gen_test
    def test_http10_no_content_length(self):
        # Regression test for a bug in which can_keep_alive would crash
        # for an HTTP/1.0 (not 1.1) response with no content-length.
        conn = HTTP1Connection(self.client_stream, True)
        self.server_stream.write(b"HTTP/1.0 200 Not Modified\r\n\r\nhello")
        self.server_stream.close()

        event = Event()
        test = self
        body = []

        class Delegate(HTTPMessageDelegate):
            def headers_received(self, start_line, headers):
                test.code = start_line.code

            def data_received(self, data):
                body.append(data)

            def finish(self):
                event.set()

        yield conn.read_response(Delegate())
        yield event.wait()
        self.assertEqual(self.code, 200)
        self.assertEqual(b"".join(body), b"hello")

    def check_delegate_error(self, method):
        # If a delegate method raises, the exception is logged, the delegate is
        # told that the connection is closed, and read_response returns False
        # (rather than raising) with the connection closed.
        conn = HTTP1Connection(self.client_stream, True)
        self.server_stream.write(b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\nhello")
        close_count = []

        class Delegate(HTTPMessageDelegate):
            def headers_received(self, start_line, headers):
                if method == "headers_received":
                    raise ValueError("error in headers_received")

            def data_received(self, chunk):
                if method == "data_received":
                    raise ValueError("error in data_received")

            def finish(self):
                if method == "finish":
                    raise ValueError("error in finish")

            def on_connection_close(self):
                close_count.append(1)

        with ExpectLog(app_log, "Uncaught exception"):
            result = yield conn.read_response(Delegate())
        self.assertIs(result, False)
        self.assertEqual(len(close_count), 1)
        self.assertTrue(self.client_stream.closed())

    @gen_test
    def test_error_in_headers_received(self):
        yield from self.check_delegate_error("headers_received")

    @gen_test
    def test_error_in_data_received(self):
        yield from self.check_delegate_error("data_received")

    @gen_test
    def test_error_in_finish(self):
        yield from self.check_delegate_error("finish")

    @gen_test
    def test_chunked_body_tiny_chunks(self):
        # A body made of many tiny chunks is coalesced into a few
        # data_received calls, and reading it yields to the IOLoop
        # periodically even though all of the data is already available.
        conn = HTTP1Connection(self.client_stream, True)
        num_chunks = 5000
        yield self.server_stream.write(
            b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
            + b"1\r\nx\r\n" * num_chunks
            + b"0\r\n\r\n"
        )
        self.server_stream.close()
        # Give the data time to arrive so that the body can be read
        # without waiting for the network.
        yield gen.sleep(0.1)

        body = []
        ticks = [0]
        done = [False]
        io_loop = self.io_loop

        # Count IOLoop iterations while the body is being read.
        def tick():
            if not done[0]:
                ticks[0] += 1
                io_loop.add_callback(tick)

        class Delegate(HTTPMessageDelegate):
            def headers_received(self, start_line, headers):
                io_loop.add_callback(tick)

            def data_received(self, data):
                body.append(data)

            def finish(self):
                done[0] = True

        yield conn.read_response(Delegate())
        self.assertEqual(b"".join(body), b"x" * num_chunks)
        self.assertLess(len(body), 10)
        self.assertGreater(ticks[0], 10)

    @gen_test
    def test_chunked_body_many_trailer_lines(self):
        # Like a body of many tiny chunks, a trailer section of many short
        # lines is read without monopolizing the IOLoop.
        conn = HTTP1Connection(self.client_stream, True)
        num_lines = 10000
        yield self.server_stream.write(
            b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
            + b"1\r\nx\r\n0\r\n"
            + b"a:\r\n" * num_lines
            + b"\r\n"
        )
        self.server_stream.close()
        # Give the data time to arrive so that the trailers can be read
        # without waiting for the network.
        yield gen.sleep(0.1)

        ticks = [0]
        done = [False]
        io_loop = self.io_loop

        def tick():
            if not done[0]:
                ticks[0] += 1
                io_loop.add_callback(tick)

        class Delegate(HTTPMessageDelegate):
            def headers_received(self, start_line, headers):
                io_loop.add_callback(tick)

            def finish(self):
                done[0] = True

        result = yield conn.read_response(Delegate())
        self.assertIs(result, True)
        self.assertGreater(ticks[0], 10)

    @gen_test
    def test_chunked_body_extensions_and_trailers(self):
        conn = HTTP1Connection(self.client_stream, True)
        yield self.server_stream.write(
            b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n"
            b"Trailer: Server-Timing\r\n\r\n"
            b"3;name=value\r\nfoo\r\n0\r\nServer-Timing: db;dur=53\r\n\r\n"
        )
        self.server_stream.close()
        body = []

        class Delegate(HTTPMessageDelegate):
            def data_received(self, data):
                body.append(data)

        result = yield conn.read_response(Delegate())
        self.assertIs(result, True)
        self.assertEqual(b"".join(body), b"foo")

    @gen_test
    def test_chunked_body_bad_chunk_terminator(self):
        conn = HTTP1Connection(self.client_stream, True)
        self.server_stream.write(
            b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
            b"3\r\nfooXX0\r\n\r\n"
        )
        with ExpectLog(gen_log, ".*improperly terminated chunk", level=logging.INFO):
            result = yield conn.read_response(HTTPMessageDelegate())
        self.assertIs(result, False)

    @gen_test
    def test_server_connection_cancel_closes_stream(self):
        closed = []

        class Delegate(HTTPServerConnectionDelegate):
            def start_request(self, server_conn, request_conn):
                return HTTPMessageDelegate()

            def on_close(self, server_conn):
                closed.append(server_conn)

        server_conn = HTTP1ServerConnection(self.server_stream)
        server_conn.start_serving(Delegate())
        yield gen.moment
        self.assertFalse(self.server_stream.closed())
        assert server_conn._serving_future is not None
        server_conn._serving_future.cancel()
        yield server_conn._serving_future
        self.assertTrue(self.server_stream.closed())
        self.assertEqual(closed, [server_conn])

    @gen_test
    def test_write_headers_invalid_reason_phrase(self):
        for i, invalid_reason in enumerate(
            [
                "Bad\x00Request",
                "Bad\x07Request",
                "Bad\rRequest",
                "Bad\nRequest",
                "Bad\r\nRequest",
                "Bad\x1fRequest",
            ]
        ):
            if i > 0:
                yield self._make_streams()
            with self.subTest(reason=invalid_reason):
                conn = HTTP1Connection(self.server_stream, False)

                class Delegate(HTTPMessageDelegate):
                    def finish(self):
                        start_line = httputil.ResponseStartLine(
                            "HTTP/1.1", 400, invalid_reason
                        )
                        conn.write_headers(start_line, httputil.HTTPHeaders())
                        conn.finish()

                with ExpectLog(gen_log, "Exception in write_headers"):
                    yield self.client_stream.write(b"GET / HTTP/1.1\r\n\r\n")
                    yield conn.read_response(Delegate())
                    resp = yield self.client_stream.read_until_regex(b"\r?\n\r?\n")
                    self.assertIn(b"500 Internal Server Error", resp)

    @gen_test
    def test_write_headers_invalid_header_value_server(self):
        start_line = httputil.ResponseStartLine("HTTP/1.1", 200, "OK")
        # Other invalid characters are rejected by HTTPHeaders; write_headers
        # only guards against what would corrupt the message framing.
        for i, invalid_val in enumerate(
            [
                "bad\rvalue",
                "bad\nvalue",
                "bad\r\nX-Injected: 1",
                "bad\u20acvalue",
            ]
        ):
            if i > 0:
                yield self._make_streams()
            with self.subTest(val=invalid_val):
                conn = HTTP1Connection(self.server_stream, False)

                class Delegate(HTTPMessageDelegate):
                    def finish(self):
                        headers = httputil.HTTPHeaders()
                        headers._as_list["X-Test"] = [invalid_val]
                        conn.write_headers(start_line, headers)
                        conn.finish()

                with ExpectLog(gen_log, "Exception in write_headers"):
                    yield self.client_stream.write(b"GET / HTTP/1.1\r\n\r\n")
                    yield conn.read_response(Delegate())
                    resp = yield self.client_stream.read_until_regex(b"\r?\n\r?\n")
                    self.assertIn(b"500 Internal Server Error", resp)

    @gen_test
    def test_write_headers_no_body_status_framing(self):
        # A 1xx or 204 response must not have Content-Length or
        # Transfer-Encoding (RFC 9110 sections 8.6 and 6.1). A zero
        # Content-Length is dropped; anything else is replaced with a 500.
        cases = [
            (code, headers, ok)
            for code in (103, 204)
            for headers, ok in [
                ({}, True),
                ({"Content-Length": "0"}, True),
                ({"Content-Length": "4"}, False),
                ({"Content-Length": "x"}, False),
                ({"Transfer-Encoding": "chunked"}, False),
            ]
        ]
        for i, (code, headers, ok) in enumerate(cases):
            if i > 0:
                yield self._make_streams()
            with self.subTest(code=code, headers=headers):
                conn = HTTP1Connection(self.server_stream, False)
                start_line = httputil.ResponseStartLine("HTTP/1.1", code, "")

                class Delegate(HTTPMessageDelegate):
                    def finish(self):
                        conn.write_headers(start_line, httputil.HTTPHeaders(headers))
                        if code == 103:
                            conn.write_headers(
                                httputil.ResponseStartLine("HTTP/1.1", 200, "OK"),
                                httputil.HTTPHeaders({"Content-Length": "0"}),
                            )
                        conn.finish()

                yield self.client_stream.write(b"GET / HTTP/1.1\r\n\r\n")
                if ok:
                    yield conn.read_response(Delegate())
                    resp = yield self.client_stream.read_until_regex(b"\r\n\r\n")
                    self.assertTrue(resp.startswith(b"HTTP/1.1 %d " % code), resp)
                    self.assertNotIn(b"content-length", resp.lower())
                    self.assertNotIn(b"transfer-encoding", resp.lower())
                else:
                    with ExpectLog(gen_log, "Exception in write_headers"):
                        yield conn.read_response(Delegate())
                        resp = yield self.client_stream.read_until_regex(b"\r\n\r\n")
                    self.assertIn(b"500 Internal Server Error", resp)

    @gen_test
    def test_write_headers_invalid_header_name(self):
        # CR or LF in a header name (which HTTPHeaders would have rejected)
        # gets the same treatment as in a value.
        start_line = httputil.ResponseStartLine("HTTP/1.1", 200, "OK")
        for i, invalid_name in enumerate(["X\rTest", "X\nTest", "X\r\nX-Injected"]):
            if i > 0:
                yield self._make_streams()
            with self.subTest(name=invalid_name):
                conn = HTTP1Connection(self.server_stream, False)

                class Delegate(HTTPMessageDelegate):
                    def finish(self):
                        headers = httputil.HTTPHeaders()
                        headers._as_list[invalid_name] = ["value"]
                        conn.write_headers(start_line, headers)
                        conn.finish()

                with ExpectLog(gen_log, "Exception in write_headers"):
                    yield self.client_stream.write(b"GET / HTTP/1.1\r\n\r\n")
                    yield conn.read_response(Delegate())
                    resp = yield self.client_stream.read_until_regex(b"\r?\n\r?\n")
                    self.assertIn(b"500 Internal Server Error", resp)
                    self.assertNotIn(b"Injected", resp)

        client_conn = HTTP1Connection(self.client_stream, True)
        for invalid_name in ["X\rTest", "X\nTest", "X\r\nX-Injected"]:
            with self.subTest(name=invalid_name, side="client"):
                headers = httputil.HTTPHeaders()
                headers._as_list[invalid_name] = ["value"]
                with self.assertRaises(ValueError):
                    client_conn.write_headers(
                        httputil.RequestStartLine("GET", "/", "HTTP/1.1"), headers
                    )

    @gen_test
    def test_write_headers_valid_reason_phrase(self):
        # The reason phrase grammar (RFC 9112 section 4) allows spaces,
        # tabs, VCHAR and obs-text, and it may be empty. "<" is allowed here
        # even though RequestHandler.set_status rejects it.
        for i, reason in enumerate(
            ["", "OK", "Not Found", "Tab\there", "R\xe9ason", "A <b>tag</b>"]
        ):
            if i > 0:
                yield self._make_streams()
            with self.subTest(reason=reason):
                conn = HTTP1Connection(self.server_stream, False)
                start_line = httputil.ResponseStartLine("HTTP/1.1", 200, reason)

                class Delegate(HTTPMessageDelegate):
                    def finish(self):
                        conn.write_headers(
                            start_line, httputil.HTTPHeaders({"Content-Length": "0"})
                        )
                        conn.finish()

                yield self.client_stream.write(b"GET / HTTP/1.1\r\n\r\n")
                yield conn.read_response(Delegate())
                resp = yield self.client_stream.read_until(b"\r\n")
                self.assertEqual(
                    resp, b"HTTP/1.1 200 " + reason.encode("latin1") + b"\r\n"
                )

    @gen_test
    def test_write_headers_header_value_whitespace(self):
        conn = HTTP1Connection(self.server_stream, False)
        start_line = httputil.ResponseStartLine("HTTP/1.1", 200, "OK")

        class Delegate(HTTPMessageDelegate):
            def finish(self):
                headers = httputil.HTTPHeaders({"X-Test": "  whitespace  "})
                conn.write_headers(start_line, headers)
                conn.finish()

        yield self.client_stream.write(b"GET / HTTP/1.1\r\n\r\n")
        yield conn.read_response(Delegate())
        resp = yield self.client_stream.read_until_regex(b"\r?\n\r?\n")
        self.assertIn(b"200 OK", resp)
        self.assertIn(b"X-Test: whitespace", resp)

    @gen_test
    def test_write_headers_invalid_header_value_client(self):
        client_conn = HTTP1Connection(self.client_stream, True)
        start_line = httputil.RequestStartLine("GET", "/", "HTTP/1.1")

        for invalid_val in [
            "bad\rvalue",
            "bad\nvalue",
            "bad\r\nX-Injected: 1",
            "bad\u20acvalue",
        ]:
            with self.subTest(val=invalid_val):
                headers = httputil.HTTPHeaders()
                headers._as_list["X-Test"] = [invalid_val]
                with self.assertRaises(ValueError):
                    client_conn.write_headers(start_line, headers)

        for valid_val in [
            "",
            "good-value",
            "good value with spaces",
            "caf\xe9",
        ]:
            with self.subTest(val=valid_val):
                headers = httputil.HTTPHeaders({"X-Test": valid_val})
                fut = client_conn.write_headers(start_line, headers)
                yield fut

    @gen_test
    def test_client_body_requires_framing(self):
        # Without Content-Length or chunked encoding a request has no body
        # (RFC 9112 section 6.3), so writing one is an error. Without
        # has_body, POST, PUT and PATCH are chunked and other methods are not.
        cases = [(m, False) for m in ("GET", "POST", "PUT", "DELETE", "OTHER")] + [
            (m, None) for m in ("GET", "DELETE", "OTHER")
        ]
        for method, has_body in cases:
            for in_headers in (False, True):
                with self.subTest(
                    method=method, has_body=has_body, in_headers=in_headers
                ):
                    yield self._make_streams()
                    conn = HTTP1Connection(self.client_stream, True)
                    start_line = httputil.RequestStartLine(method, "/", "HTTP/1.1")
                    headers = httputil.HTTPHeaders({"Host": "example.com"})
                    with self.assertRaises(httputil.HTTPOutputError):
                        if in_headers:
                            yield conn.write_headers(
                                start_line, headers, b"body", has_body=has_body
                            )
                        else:
                            yield conn.write_headers(
                                start_line, headers, has_body=has_body
                            )
                            yield conn.write(b"body")
                    self.assertTrue(self.client_stream.closed())
                    data = yield self.server_stream.read_until_close()
                    self.assertNotIn(b"body", data)

    @gen_test
    def test_client_no_body(self):
        # has_body=False sends no framing headers, even for POST.
        for method in ("GET", "POST"):
            with self.subTest(method=method):
                yield self._make_streams()
                conn = HTTP1Connection(self.client_stream, True)
                yield conn.write_headers(
                    httputil.RequestStartLine(method, "/", "HTTP/1.1"),
                    httputil.HTTPHeaders({"Host": "example.com"}),
                    has_body=False,
                )
                conn.finish()
                self.client_stream.close()
                data = yield self.server_stream.read_until_close()
                self.assertEqual(
                    data,
                    method.encode() + b" / HTTP/1.1\r\nHost: example.com\r\n\r\n",
                )

    @gen_test
    def test_client_chunked(self):
        # A body without Content-Length is chunked when has_body is true
        # (for any method), or when it is omitted for POST, PUT and PATCH.
        cases = [(m, True) for m in ("GET", "POST", "DELETE", "OTHER")] + [
            (m, None) for m in ("POST", "PUT", "PATCH")
        ]
        for method, has_body in cases:
            with self.subTest(method=method, has_body=has_body):
                yield self._make_streams()
                conn = HTTP1Connection(self.client_stream, True)
                yield conn.write_headers(
                    httputil.RequestStartLine(method, "/", "HTTP/1.1"),
                    httputil.HTTPHeaders({"Host": "example.com"}),
                    has_body=has_body,
                )
                yield conn.write(b"body")
                conn.finish()
                self.client_stream.close()
                data = yield self.server_stream.read_until_close()
                self.assertEqual(
                    data,
                    method.encode() + b" / HTTP/1.1\r\nHost: example.com\r\n"
                    b"Transfer-Encoding: chunked\r\n\r\n4\r\nbody\r\n0\r\n\r\n",
                )

    @gen_test
    def test_client_content_length(self):
        # Content-Length takes precedence over has_body's chunking.
        conn = HTTP1Connection(self.client_stream, True)
        yield conn.write_headers(
            httputil.RequestStartLine("DELETE", "/", "HTTP/1.1"),
            httputil.HTTPHeaders({"Host": "example.com", "Content-Length": "4"}),
            has_body=True,
        )
        yield conn.write(b"body")
        conn.finish()
        self.client_stream.close()
        data = yield self.server_stream.read_until_close()
        self.assertEqual(
            data,
            b"DELETE / HTTP/1.1\r\nHost: example.com\r\nContent-Length: 4"
            b"\r\n\r\nbody",
        )

    @gen_test
    def test_server_no_body_responses(self):
        # Responses to HEAD, and 1xx, 204 and 304 responses, end after the
        # headers whatever their Content-Length (RFC 9112 section 6.3), so
        # writing a body for them is an error.
        cases = [
            ("HEAD", 200, {}),
            ("HEAD", 200, {"Content-Length": "4"}),
            ("GET", 204, {}),
            ("GET", 204, {"Content-Length": "0"}),
            ("GET", 304, {"Content-Length": "4"}),
        ]
        for method, code, headers in cases:
            with self.subTest(method=method, code=code, headers=headers):
                yield self._make_streams()
                conn = HTTP1Connection(self.server_stream, False)
                result = []

                class Delegate(HTTPMessageDelegate):
                    def finish(self):
                        conn.write_headers(
                            httputil.ResponseStartLine("HTTP/1.1", code, ""),
                            httputil.HTTPHeaders(headers),
                        )
                        try:
                            conn.write(b"body")
                        except httputil.HTTPOutputError as e:
                            result.append(e)

                yield self.client_stream.write(
                    method.encode() + b" / HTTP/1.1\r\nConnection: close\r\n\r\n"
                )
                yield conn.read_response(Delegate())
                self.assertEqual(len(result), 1)
                yield self.client_stream.read_until(b"\r\n\r\n")
                # The connection is closed without sending the body.
                with self.assertRaises(StreamClosedError):
                    yield self.client_stream.read_bytes(1, partial=True)

    @gen_test
    def test_write_headers_invalid_1xx_then_final_response(self):
        # If an informational response is replaced with a 500, the final
        # response that follows must not be sent after it.
        conn = HTTP1Connection(self.server_stream, False)
        futures = []

        class Delegate(HTTPMessageDelegate):
            def finish(self):
                headers = httputil.HTTPHeaders()
                headers._as_list["Link"] = ["bad\rvalue"]
                conn.write_headers(
                    httputil.ResponseStartLine("HTTP/1.1", 103, "Early Hints"),
                    headers,
                )
                futures.append(
                    conn.write_headers(
                        httputil.ResponseStartLine("HTTP/1.1", 200, "OK"),
                        httputil.HTTPHeaders(
                            {"Content-Length": "5", "X-Smuggled": "yes"}
                        ),
                        b"hello",
                    )
                )
                conn.finish()

        with ExpectLog(
            gen_log, "Exception in write_headers; sending 500 instead of 103"
        ):
            yield self.client_stream.write(b"GET / HTTP/1.1\r\n\r\n")
            yield conn.read_response(Delegate())
            resp = yield self.client_stream.read_until(b"\r\n\r\n")
        self.assertEqual(
            resp,
            b"HTTP/1.1 500 Internal Server Error\r\n"
            b"Content-Length: 0\r\nConnection: close\r\n\r\n",
        )
        with self.assertRaises(StreamClosedError):
            yield self.client_stream.read_bytes(1)
        self.assertIsInstance(futures[0].exception(), StreamClosedError)

    @gen_test
    def test_write_headers_invalid_http10_keep_alive(self):
        # The replacement 500 closes the connection, so it must not tell an
        # HTTP/1.0 client that asked for keep-alive that it will stay open.
        conn = HTTP1Connection(self.server_stream, False)

        class Delegate(HTTPMessageDelegate):
            def finish(self):
                headers = httputil.HTTPHeaders()
                headers._as_list["X-Test"] = ["bad\rvalue"]
                conn.write_headers(
                    httputil.ResponseStartLine("HTTP/1.1", 200, "OK"), headers
                )
                conn.finish()

        with ExpectLog(gen_log, "Exception in write_headers"):
            yield self.client_stream.write(
                b"GET / HTTP/1.0\r\nConnection: keep-alive\r\n\r\n"
            )
            yield conn.read_response(Delegate())
            resp = yield self.client_stream.read_until(b"\r\n\r\n")
        self.assertEqual(
            resp,
            b"HTTP/1.1 500 Internal Server Error\r\n"
            b"Content-Length: 0\r\nConnection: close\r\n\r\n",
        )
        with self.assertRaises(StreamClosedError):
            yield self.client_stream.read_bytes(1)

    @gen_test
    def test_write_headers_invalid_then_write_body(self):
        # A streaming response whose headers are invalid: the 500 replaces
        # it, the body writes that follow report StreamClosedError (as if
        # the client had gone away) instead of raising HTTPOutputError, and
        # the connection is closed after the 500 even though the request
        # asked for keep-alive.
        conn = HTTP1Connection(self.server_stream, False)
        start_line = httputil.ResponseStartLine("HTTP/1.1", 200, "OK")
        write_futures = []

        class Delegate(HTTPMessageDelegate):
            def finish(self):
                headers = httputil.HTTPHeaders()
                headers._as_list["X-Test"] = ["bad\rvalue"]
                conn.write_headers(start_line, headers)
                write_futures.append(conn.write(b"first"))
                write_futures.append(conn.write(b"second"))
                conn.finish()

        with ExpectLog(
            gen_log, "Exception in write_headers; sending 500 instead of 200"
        ):
            yield self.client_stream.write(
                b"GET / HTTP/1.1\r\nConnection: keep-alive\r\n\r\n"
            )
            yield conn.read_response(Delegate())
            resp = yield self.client_stream.read_until(b"\r\n\r\n")
        self.assertEqual(
            resp,
            b"HTTP/1.1 500 Internal Server Error\r\n"
            b"Content-Length: 0\r\nConnection: close\r\n\r\n",
        )
        # Nothing follows the 500, and the server closes the connection.
        with self.assertRaises(StreamClosedError):
            yield self.client_stream.read_bytes(1)
        self.assertEqual(len(write_futures), 2)
        for f in write_futures:
            self.assertIsInstance(f.exception(), StreamClosedError)
