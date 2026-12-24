# Tests for tornado.simple_httpclient
#
# Most of our tests actually live in HTTPClientCommonTestCase in httpclient_test.py.
# New tests should be added there unless they deal with implementation details specific
# to SimpleAsyncHTTPClient.
#
# Subclasses of AsyncHTTPTestCase in this file should override get_http_client to return
# an instance of SimpleAsyncHTTPClient. Tests that do not do this will actually be run
# with the default HTTP client instead, which is sometimes overridden to be a different
# implementation.
import collections
import errno
import gzip
import logging
import os
import pickle
import random
import re
import socket
import ssl
import sys
import typing
import urllib.parse
from contextlib import closing

from tornado import gen, version
from tornado.concurrent import Future
from tornado.escape import json_decode, to_unicode, utf8
from tornado.httpclient import AsyncHTTPClient, HTTPResponse
from tornado.httpserver import HTTPServer
from tornado.http1connection import _MAX_1XX_RESPONSES
from tornado.httputil import HTTPHeaders, ResponseStartLine
from tornado.ioloop import IOLoop
from tornado.iostream import IOStream, UnsatisfiableReadError
from tornado.locks import Event
from tornado.log import app_log, gen_log
from tornado.netutil import Resolver, bind_sockets
from tornado.queues import Queue
from tornado.simple_httpclient import (
    HTTPStreamClosedError,
    HTTPTimeoutError,
    SimpleAsyncHTTPClient,
)
from tornado.tcpserver import TCPServer
from tornado.test import httpclient_test
from tornado.test.httpclient_test import (
    ChunkHandler,
    CountdownHandler,
    HelloWorldHandler,
    RedirectHandler,
    UserAgentHandler,
)
from tornado.test.util import (
    AsyncHTTPSTestCase,
    AsyncHTTPTestCase,
    AsyncTestCase,
    TestCase,
    abstract_base_test,
    refusing_port,
    skipIfNoIPv6,
)
from tornado.testing import ExpectLog, gen_test
from tornado.web import Application, RequestHandler, stream_request_body, url


class SimpleHTTPClientCommonTestCase(httpclient_test.HTTPClientCommonTestCase):
    def get_http_client(self):
        client = SimpleAsyncHTTPClient(force_instance=True)
        self.assertTrue(isinstance(client, SimpleAsyncHTTPClient))
        return client


class TriggerHandler(RequestHandler):
    def initialize(self, queue, wake_callback):
        self.queue = queue
        self.wake_callback = wake_callback

    @gen.coroutine
    def get(self):
        logging.debug("queuing trigger")
        event = Event()
        self.queue.append(event.set)
        if self.get_argument("wake", "true") == "true":
            self.wake_callback()
        yield event.wait()


class SlowCountdownHandler(RequestHandler):
    # Like CountdownHandler, but waits before each redirect.
    async def get(self, count):
        count = int(count)
        if count > 0:
            delay = self.get_argument("delay")
            await gen.sleep(float(delay))
            self.redirect(
                self.reverse_url("slow_countdown", count - 1) + "?delay=" + delay
            )
        else:
            self.write("Zero")


class ContentLengthHandler(RequestHandler):
    def get(self):
        self.stream = self.detach()
        IOLoop.current().spawn_callback(self.write_response)

    @gen.coroutine
    def write_response(self):
        yield self.stream.write(
            utf8(
                "HTTP/1.0 200 OK\r\nContent-Length: %s\r\n\r\nok"
                % self.get_argument("value")
            )
        )
        self.stream.close()


class HeadHandler(RequestHandler):
    def head(self):
        self.set_header("Content-Length", "7")


class OptionsHandler(RequestHandler):
    def options(self):
        self.set_header("Access-Control-Allow-Origin", "*")
        self.write("ok")


class NoContentHandler(RequestHandler):
    def get(self):
        self.set_status(204)
        self.finish()


class SeeOtherPostHandler(RequestHandler):
    def post(self):
        redirect_code = int(self.request.body)
        assert redirect_code in (302, 303), "unexpected body %r" % self.request.body
        self.set_header("Location", "/see_other_get")
        self.set_status(redirect_code)


class SeeOtherGetHandler(RequestHandler):
    def get(self):
        if self.request.body:
            raise Exception("unexpected body %r" % self.request.body)
        self.write("ok")


class HostEchoHandler(RequestHandler):
    def get(self):
        self.write(self.request.headers["Host"])


class NoContentLengthHandler(RequestHandler):
    def get(self):
        if self.request.version.startswith("HTTP/1"):
            # Emulate the old HTTP/1.0 behavior of returning a body with no
            # content-length.  Tornado handles content-length at the framework
            # level so we have to go around it.
            stream = self.detach()
            stream.write(b"HTTP/1.0 200 OK\r\n\r\n" b"hello")
            stream.close()
        else:
            self.finish("HTTP/1 required")


class EchoPostHandler(RequestHandler):
    def post(self):
        self.write(self.request.body)


class EchoFramingHandler(RequestHandler):
    SUPPORTED_METHODS = ("POST", "PUT", "PATCH", "DELETE", "OTHER")

    def _echo(self):
        self.write(
            {
                "method": self.request.method,
                "content_length": self.request.headers.get("Content-Length"),
                "transfer_encoding": self.request.headers.get("Transfer-Encoding"),
                "body": to_unicode(self.request.body),
            }
        )

    post = put = patch = delete = other = _echo


@stream_request_body
class RespondInPrepareHandler(RequestHandler):
    def prepare(self):
        self.set_status(403)
        self.finish("forbidden")


@abstract_base_test
class SimpleHTTPClientTestMixin(AsyncTestCase):
    # See comments on TestIOStreamWebMixin
    def get_http_port(self) -> int:
        raise NotImplementedError()

    def fetch(
        self, path: str, raise_error: bool = False, **kwargs: typing.Any
    ) -> HTTPResponse:
        # To be filled in by mixing in AsyncHTTPTestCase or AsyncHTTPSTestCase
        raise NotImplementedError()

    def get_url(self, path: str) -> str:
        raise NotImplementedError()

    def get_protocol(self) -> str:
        raise NotImplementedError()

    def get_http_server(self) -> HTTPServer:
        raise NotImplementedError()

    def create_client(self, **kwargs):
        raise NotImplementedError()

    def mixin_get_app(self):
        # callable objects to finish pending /trigger requests
        self.triggers: typing.Deque[typing.Callable[[], None]] = collections.deque()
        return Application(
            [
                url(
                    "/trigger",
                    TriggerHandler,
                    dict(queue=self.triggers, wake_callback=self.stop),
                ),
                url("/chunk", ChunkHandler),
                url("/countdown/([0-9]+)", CountdownHandler, name="countdown"),
                url(
                    "/slow_countdown/([0-9]+)",
                    SlowCountdownHandler,
                    name="slow_countdown",
                ),
                url("/hello", HelloWorldHandler),
                url("/content_length", ContentLengthHandler),
                url("/head", HeadHandler),
                url("/options", OptionsHandler),
                url("/no_content", NoContentHandler),
                url("/see_other_post", SeeOtherPostHandler),
                url("/see_other_get", SeeOtherGetHandler),
                url("/host_echo", HostEchoHandler),
                url("/no_content_length", NoContentLengthHandler),
                url("/echo_post", EchoPostHandler),
                url("/echo_framing", EchoFramingHandler),
                url("/respond_in_prepare", RespondInPrepareHandler),
                url("/redirect", RedirectHandler),
                url("/user_agent", UserAgentHandler),
            ],
            gzip=True,
        )

    def test_singleton(self):
        # Class "constructor" reuses objects on the same IOLoop
        self.assertIs(SimpleAsyncHTTPClient(), SimpleAsyncHTTPClient())
        # unless force_instance is used
        self.assertIsNot(
            SimpleAsyncHTTPClient(), SimpleAsyncHTTPClient(force_instance=True)
        )
        # different IOLoops use different objects
        with closing(IOLoop(make_current=False)) as io_loop2:

            async def make_client():
                await gen.sleep(0)
                return SimpleAsyncHTTPClient()

            client1 = self.io_loop.run_sync(make_client)
            client2 = io_loop2.run_sync(make_client)
            self.assertIsNot(client1, client2)

    def test_connection_limit(self):
        with closing(self.create_client(max_clients=2)) as client:
            self.assertEqual(client.max_clients, 2)
            seen = []
            # Send 4 requests.  Two can be sent immediately, while the others
            # will be queued
            for i in range(4):

                def cb(fut, i=i):
                    seen.append(i)
                    self.stop()

                client.fetch(self.get_url("/trigger")).add_done_callback(cb)
            self.wait(condition=lambda: len(self.triggers) == 2)
            self.assertEqual(len(client.queue), 2)

            # Finish the first two requests and let the next two through
            self.triggers.popleft()()
            self.triggers.popleft()()
            self.wait(condition=lambda: (len(self.triggers) == 2 and len(seen) == 2))
            self.assertEqual(set(seen), {0, 1})
            self.assertEqual(len(client.queue), 0)

            # Finish all the pending requests
            self.triggers.popleft()()
            self.triggers.popleft()()
            self.wait(condition=lambda: len(seen) == 4)
            self.assertEqual(set(seen), {0, 1, 2, 3})
            self.assertEqual(len(self.triggers), 0)

    @gen_test
    def test_redirect_connection_limit(self):
        # following redirects should not consume additional connections
        with closing(self.create_client(max_clients=1)) as client:
            response = yield client.fetch(self.get_url("/countdown/3"), max_redirects=3)
            response.rethrow()

    def test_max_redirects(self):
        response = self.fetch("/countdown/5", max_redirects=3)
        self.assertEqual(302, response.code)
        # We requested 5, followed three redirects for 4, 3, 2, then the last
        # unfollowed redirect is to 1.
        self.assertTrue(response.request.url.endswith("/countdown/5"))
        self.assertTrue(response.effective_url.endswith("/countdown/2"))
        self.assertTrue(response.headers["Location"].endswith("/countdown/1"))

    def test_redirect_unsupported_scheme(self):
        # A redirect that can't be followed fails the request instead of
        # leaving it unfinished.
        for location in ["ftp://example.com/", "h:5"]:
            with self.subTest(location):
                with self.assertRaises(ValueError) as cm:
                    self.fetch("/redirect?url=" + urllib.parse.quote(location))
                self.assertIn("Unsupported url scheme", str(cm.exception))

    def test_redirect_invalid_url(self):
        # A Location that isn't a valid URL fails the request with the
        # ValueError (rather than logging it and closing the connection).
        for location in ["//x[/", "//user@example.com:99999/", "//user@/"]:
            with self.subTest(location):
                with self.assertRaises(ValueError):
                    self.fetch("/redirect?url=" + urllib.parse.quote(location))

    def test_invalid_host_or_port(self):
        for bad_url in ["http://127.0.0.1:99999/", "http:///", "http://user@/"]:
            with self.subTest(bad_url):
                with self.assertRaises(ValueError):
                    self.fetch(bad_url)

    def test_header_reuse(self):
        # Apps may reuse a headers object if they are only passing in constant
        # headers like user-agent.  The header object should not be modified.
        headers = HTTPHeaders({"User-Agent": "Foo"})
        self.fetch("/hello", headers=headers)
        self.assertEqual(list(headers.get_all()), [("User-Agent", "Foo")])

    def test_default_user_agent(self):
        response = self.fetch("/user_agent", method="GET")
        self.assertEqual(200, response.code)
        self.assertEqual(response.body.decode(), f"Tornado/{version}")

    def test_invalid_url_characters(self):
        # Spaces and control characters would produce a malformed request
        # line (and urlsplit would silently remove some of them).
        for path in [
            "/hello world",
            "/hello\x00",
            "/hello\x0b",
            "/hello\x7f",
            "/hel\tlo",
        ]:
            with self.subTest(path=path):
                with self.assertRaises(ValueError):
                    self.fetch(path, raise_error=True)

    def test_see_other_redirect(self):
        for code in (302, 303):
            response = self.fetch("/see_other_post", method="POST", body="%d" % code)
            self.assertEqual(200, response.code)
            self.assertTrue(response.request.url.endswith("/see_other_post"))
            self.assertTrue(response.effective_url.endswith("/see_other_get"))
            # request is the original request, is a POST still
            self.assertEqual("POST", response.request.method)

    @gen_test
    def test_connect_timeout(self):
        timeout = 0.1

        cleanup_event = Event()
        test = self

        class TimeoutResolver(Resolver):
            async def resolve(self, *args, **kwargs):
                await cleanup_event.wait()
                # Return something valid so the test doesn't raise during shutdown.
                return [(socket.AF_INET, ("127.0.0.1", test.get_http_port()))]

        with closing(self.create_client(resolver=TimeoutResolver())) as client:
            with self.assertRaises(HTTPTimeoutError) as cm:
                yield client.fetch(
                    self.get_url("/hello"),
                    connect_timeout=timeout,
                    request_timeout=3600,
                    raise_error=True,
                )
            self.assertEqual(str(cm.exception), "Timeout while resolving 127.0.0.1")

        # Let the hanging coroutine clean up after itself. We need to
        # wait more than a single IOLoop iteration for the SSL case,
        # which logs errors on unexpected EOF.
        cleanup_event.set()
        yield gen.sleep(0.2)

    def test_request_timeout(self):
        timeout = 0.1
        if os.name == "nt" or os.environ.get("EMULATION") == "1":
            timeout = 0.5

        with self.assertRaises(HTTPTimeoutError):
            self.fetch("/trigger?wake=false", request_timeout=timeout, raise_error=True)
        # trigger the hanging request to let it clean up after itself
        self.triggers.popleft()()
        self.io_loop.run_sync(lambda: gen.sleep(0))

    @skipIfNoIPv6
    def test_ipv6(self):
        [sock] = bind_sockets(0, "::1", family=socket.AF_INET6)
        port = sock.getsockname()[1]
        self.get_http_server().add_socket(sock)
        url = "%s://[::1]:%d/hello" % (self.get_protocol(), port)

        # ipv6 is currently enabled by default but can be disabled
        with self.assertRaises(Exception):
            self.fetch(url, allow_ipv6=False, raise_error=True)

        response = self.fetch(url)
        self.assertEqual(response.body, b"Hello world!")

    def test_multiple_content_length_accepted(self):
        response = self.fetch("/content_length?value=2,2")
        self.assertEqual(response.body, b"ok")
        response = self.fetch("/content_length?value=2,%202,2")
        self.assertEqual(response.body, b"ok")

        with ExpectLog(
            gen_log, ".*Multiple unequal Content-Lengths", level=logging.INFO
        ):
            with self.assertRaises(HTTPStreamClosedError):
                self.fetch("/content_length?value=2,4", raise_error=True)
            with self.assertRaises(HTTPStreamClosedError):
                self.fetch("/content_length?value=2,%202,3", raise_error=True)

    def test_head_request(self):
        response = self.fetch("/head", method="HEAD")
        self.assertEqual(response.code, 200)
        self.assertEqual(response.headers["content-length"], "7")
        self.assertFalse(response.body)

    def test_options_request(self):
        response = self.fetch("/options", method="OPTIONS")
        self.assertEqual(response.code, 200)
        self.assertEqual(response.headers["content-length"], "2")
        self.assertEqual(response.headers["access-control-allow-origin"], "*")
        self.assertEqual(response.body, b"ok")

    def test_no_content(self):
        response = self.fetch("/no_content")
        self.assertEqual(response.code, 204)
        # 204 status shouldn't have a content-length
        #
        # Tests with a content-length header are included below
        # in HTTP204NoContentTestCase.
        self.assertNotIn("Content-Length", response.headers)

    def test_host_header(self):
        host_re = re.compile(b"^127.0.0.1:[0-9]+$")
        response = self.fetch("/host_echo")
        self.assertTrue(host_re.match(response.body))

        url = self.get_url("/host_echo").replace("http://", "http://me:secret@")
        response = self.fetch(url)
        self.assertTrue(host_re.match(response.body), response.body)

    def test_connection_refused(self):
        cleanup_func, port = refusing_port()
        self.addCleanup(cleanup_func)
        with ExpectLog(gen_log, ".*", required=False):
            with self.assertRaises(socket.error) as cm:
                self.fetch("http://127.0.0.1:%d/" % port, raise_error=True)

        # cygwin returns EPERM instead of ECONNREFUSED here, and on windows
        # refusing_port gives a different error (see its docstring).
        if sys.platform not in ("cygwin", "win32"):
            contains_errno = str(errno.ECONNREFUSED) in str(cm.exception)
            self.assertTrue(contains_errno, cm.exception)
            # This is usually "Connection refused".
            expected_message = os.strerror(errno.ECONNREFUSED)
            self.assertTrue(expected_message in str(cm.exception), cm.exception)

    def test_queue_timeout(self):
        with closing(self.create_client(max_clients=1)) as client:
            # Wait for the trigger request to block, not complete.
            fut1 = client.fetch(self.get_url("/trigger"), request_timeout=10)
            self.wait()
            with self.assertRaises(HTTPTimeoutError) as cm:
                self.io_loop.run_sync(
                    lambda: client.fetch(
                        self.get_url("/hello"), request_timeout=0.1, raise_error=True
                    )
                )

            self.assertEqual(str(cm.exception), "Timeout in request queue")
            self.triggers.popleft()()
            self.io_loop.run_sync(lambda: fut1)

    @gen_test
    def test_queue_time_counts_against_request_timeout(self):
        # The request_timeout covers the whole fetch, so it is not restarted
        # when the request leaves the queue.
        timeout = 0.5
        if os.name == "nt" or os.environ.get("EMULATION") == "1":
            timeout = 1.0

        with closing(self.create_client(max_clients=1)) as client:
            fut1 = client.fetch(self.get_url("/trigger?wake=false"))
            while not self.triggers:
                yield gen.sleep(0.01)
            start = self.io_loop.time()
            fut2 = client.fetch(
                self.get_url("/trigger?wake=false"), request_timeout=timeout
            )
            # Spend half of the timeout in the queue, then let the second
            # request through to a handler that never finishes.
            yield gen.sleep(timeout / 2)
            self.triggers.popleft()()
            yield fut1
            with self.assertRaises(HTTPTimeoutError) as cm:
                yield fut2
            self.assertEqual(str(cm.exception), "Timeout during request")
            # Restarting the timer would take about 1.5 * timeout.
            self.assertLess(self.io_loop.time() - start, timeout * 1.4)
            self.triggers.popleft()()
            yield gen.sleep(0)

    @gen_test
    def test_queue_time_does_not_count_against_connect_timeout(self):
        timeout = 0.2
        if os.name == "nt" or os.environ.get("EMULATION") == "1":
            timeout = 0.5

        with closing(self.create_client(max_clients=1)) as client:
            fut1 = client.fetch(self.get_url("/trigger?wake=false"))
            while not self.triggers:
                yield gen.sleep(0.01)
            fut2 = client.fetch(self.get_url("/hello"), connect_timeout=timeout)
            # Wait in the queue for longer than the connect_timeout.
            yield gen.sleep(timeout * 2)
            self.triggers.popleft()()
            yield fut1
            response = yield fut2
            self.assertEqual(response.body, b"Hello world!")

    def test_no_content_length(self):
        response = self.fetch("/no_content_length")
        if response.body == b"HTTP/1 required":
            self.skipTest("requires HTTP/1.x")
        else:
            self.assertEqual(b"hello", response.body)

    def sync_body_producer(self, write):
        write(b"1234")
        write(b"5678")

    @gen.coroutine
    def async_body_producer(self, write):
        yield write(b"1234")
        yield gen.moment
        yield write(b"5678")

    def test_sync_body_producer_chunked(self):
        response = self.fetch(
            "/echo_post", method="POST", body_producer=self.sync_body_producer
        )
        response.rethrow()
        self.assertEqual(response.body, b"12345678")

    def test_sync_body_producer_content_length(self):
        response = self.fetch(
            "/echo_post",
            method="POST",
            body_producer=self.sync_body_producer,
            headers={"Content-Length": "8"},
        )
        response.rethrow()
        self.assertEqual(response.body, b"12345678")

    def test_async_body_producer_chunked(self):
        response = self.fetch(
            "/echo_post", method="POST", body_producer=self.async_body_producer
        )
        response.rethrow()
        self.assertEqual(response.body, b"12345678")

    def test_async_body_producer_content_length(self):
        response = self.fetch(
            "/echo_post",
            method="POST",
            body_producer=self.async_body_producer,
            headers={"Content-Length": "8"},
        )
        response.rethrow()
        self.assertEqual(response.body, b"12345678")

    def test_native_body_producer_chunked(self):
        async def body_producer(write):
            await write(b"1234")
            import asyncio

            await asyncio.sleep(0)
            await write(b"5678")

        response = self.fetch("/echo_post", method="POST", body_producer=body_producer)
        response.rethrow()
        self.assertEqual(response.body, b"12345678")

    def fetch_framing(self, method, **kwargs):
        response = self.fetch(
            "/echo_framing", method=method, allow_nonstandard_methods=True, **kwargs
        )
        response.rethrow()
        return json_decode(response.body)

    def test_body_producer_chunked_any_method(self):
        # Without a Content-Length, a body_producer's output is chunked
        # whatever the method. (It used to be chunked only for POST, PUT
        # and PATCH, and sent without framing for other methods.)
        for method in ("POST", "PUT", "PATCH", "DELETE", "OTHER"):
            with self.subTest(method=method):
                result = self.fetch_framing(
                    method, body_producer=self.async_body_producer
                )
                self.assertEqual(result["method"], method)
                self.assertEqual(result["transfer_encoding"], "chunked")
                self.assertIsNone(result["content_length"])
                self.assertEqual(result["body"], "12345678")

    def test_body_producer_content_length_any_method(self):
        for method in ("POST", "DELETE", "OTHER"):
            with self.subTest(method=method):
                result = self.fetch_framing(
                    method,
                    body_producer=self.async_body_producer,
                    headers={"Content-Length": "8"},
                )
                self.assertIsNone(result["transfer_encoding"])
                self.assertEqual(result["content_length"], "8")
                self.assertEqual(result["body"], "12345678")

    def test_no_body_framing(self):
        # With allow_nonstandard_methods, POST, PUT and PATCH may be sent
        # without a body. They get an explicit empty body, while other
        # methods get no framing headers at all.
        for method in ("POST", "PUT", "PATCH"):
            with self.subTest(method=method):
                result = self.fetch_framing(method)
                self.assertEqual(result["content_length"], "0")
                self.assertIsNone(result["transfer_encoding"])
                self.assertEqual(result["body"], "")
        for method in ("DELETE", "OTHER"):
            with self.subTest(method=method):
                result = self.fetch_framing(method)
                self.assertIsNone(result["content_length"])
                self.assertIsNone(result["transfer_encoding"])
                self.assertEqual(result["body"], "")

    def test_native_body_producer_content_length(self):
        async def body_producer(write):
            await write(b"1234")
            import asyncio

            await asyncio.sleep(0)
            await write(b"5678")

        response = self.fetch(
            "/echo_post",
            method="POST",
            body_producer=body_producer,
            headers={"Content-Length": "8"},
        )
        response.rethrow()
        self.assertEqual(response.body, b"12345678")

    def test_100_continue_early_response(self):
        def body_producer(write):
            raise Exception("should not be called")

        response = self.fetch(
            "/respond_in_prepare",
            method="POST",
            body_producer=body_producer,
            expect_100_continue=True,
        )
        self.assertEqual(response.code, 403)

    def test_streaming_follow_redirects(self):
        # When following redirects, header and streaming callbacks
        # should only be called for the final result.
        # TODO(bdarnell): this test belongs in httpclient_test instead of
        # simple_httpclient_test, but it fails with the version of libcurl
        # available on travis-ci. Move it when that has been upgraded
        # or we have a better framework to skip tests based on curl version.
        headers: list[str] = []
        chunk_bytes: list[bytes] = []
        self.fetch(
            "/redirect?url=/hello",
            header_callback=headers.append,
            streaming_callback=chunk_bytes.append,
        )
        chunks = list(map(to_unicode, chunk_bytes))
        self.assertEqual(chunks, ["Hello world!"])
        # Make sure we only got one set of headers.
        num_start_lines = len([h for h in headers if h.startswith("HTTP/")])
        self.assertEqual(num_start_lines, 1)

    def test_streaming_callback_coroutine(self: typing.Any):
        headers: list[str] = []
        chunk_bytes: list[bytes] = []

        import asyncio

        async def _put_chunk(chunk):
            await asyncio.sleep(0)
            chunk_bytes.append(chunk)

        self.fetch(
            "/chunk",
            header_callback=headers.append,
            streaming_callback=_put_chunk,
        )
        chunks = list(map(to_unicode, chunk_bytes))
        self.assertEqual("".join(chunks), "asdfqwer")
        # Make sure we only got one set of headers.
        num_start_lines = len([h for h in headers if h.startswith("HTTP/")])
        self.assertEqual(num_start_lines, 1)

    def test_streaming_callback_error(self: typing.Any):
        # The exception is logged once, and the fetch fails.
        def streaming_callback(chunk):
            raise ValueError("error in streaming_callback")

        with ExpectLog(app_log, "Uncaught exception"):
            with self.assertRaises(HTTPStreamClosedError):
                self.fetch("/hello", streaming_callback=streaming_callback)

    def test_streaming_callback_coroutine_cancelled(self: typing.Any):
        async def streaming_callback(chunk):
            fut: Future[None] = Future()
            fut.cancel()
            await fut

        with ExpectLog(app_log, "Uncaught exception"):
            with self.assertRaises(HTTPStreamClosedError):
                self.fetch("/hello", streaming_callback=streaming_callback)

    def test_header_callback_error(self: typing.Any):
        def header_callback(line):
            raise ValueError("error in header_callback")

        with ExpectLog(app_log, "Uncaught exception"):
            with self.assertRaises(HTTPStreamClosedError):
                self.fetch("/hello", header_callback=header_callback)


class SimpleHTTPClientTestCase(AsyncHTTPTestCase, SimpleHTTPClientTestMixin):
    def setUp(self):
        super().setUp()
        self.http_client = self.create_client()

    def get_app(self):
        return self.mixin_get_app()

    def create_client(self, **kwargs):
        return SimpleAsyncHTTPClient(force_instance=True, **kwargs)

    @gen_test
    def test_request_timeout_after_redirect(self):
        timeout = 0.1
        if os.name == "nt" or os.environ.get("EMULATION") == "1":
            timeout = 0.5

        with closing(self.create_client()) as client:
            future = client.fetch(
                self.get_url("/redirect?url=%2Ftrigger%3Fwake%3Dfalse"),
                request_timeout=timeout,
            )
            try:
                with self.assertRaisesRegex(HTTPTimeoutError, "Timeout during request"):
                    yield gen.with_timeout(self.io_loop.time() + timeout * 5, future)
            finally:
                if not future.done():
                    future.cancel()
                if self.triggers:
                    self.triggers.popleft()()
                yield gen.sleep(0)

    @gen_test
    def test_request_timeout_covers_redirects(self):
        # Each redirect takes less than the request_timeout, but the whole
        # chain of three takes longer, so the fetch times out.
        timeout = 0.5
        if os.name == "nt" or os.environ.get("EMULATION") == "1":
            timeout = 1.0
        delay = timeout * 0.6

        with closing(self.create_client()) as client:
            with self.assertRaises(HTTPTimeoutError):
                yield client.fetch(
                    self.get_url("/slow_countdown/3?delay=%s" % delay),
                    request_timeout=timeout,
                )
            # Let the handler that was interrupted finish.
            yield gen.sleep(delay)

    @gen_test
    def test_request_timeout_covers_redirect_in_queue(self):
        # A redirect that waits in the queue still times out at the
        # request_timeout of the original request.
        timeout, delay = 0.6, 0.4
        if os.name == "nt" or os.environ.get("EMULATION") == "1":
            timeout, delay = 1.2, 0.8

        with closing(self.create_client(max_clients=1)) as client:
            start = self.io_loop.time()
            fut1 = client.fetch(
                self.get_url("/slow_countdown/1?delay=%s" % delay),
                request_timeout=timeout,
            )
            # This request gets the connection when the first one redirects,
            # so the redirect has to wait in the queue.
            fut2 = client.fetch(self.get_url("/trigger?wake=false"))
            with self.assertRaises(HTTPTimeoutError) as cm:
                yield fut1
            self.assertEqual(str(cm.exception), "Timeout in request queue")
            # Restarting the timer at the redirect would take timeout + delay.
            self.assertLess(self.io_loop.time() - start, timeout + delay / 2)
            while not self.triggers:
                yield gen.sleep(0.01)
            self.triggers.popleft()()
            yield fut2

    @gen_test
    def test_connect_timeout_restarts_on_redirect(self):
        # The redirect comes after more than the connect_timeout, but each
        # connection gets its own connect_timeout.
        timeout = 0.2
        if os.name == "nt" or os.environ.get("EMULATION") == "1":
            timeout = 0.5

        with closing(self.create_client()) as client:
            response = yield client.fetch(
                self.get_url("/slow_countdown/1?delay=%s" % (timeout * 2)),
                connect_timeout=timeout,
            )
            self.assertEqual(response.body, b"Zero")


class SimpleHTTPSClientTestCase(AsyncHTTPSTestCase, SimpleHTTPClientTestMixin):
    def setUp(self):
        super().setUp()
        self.http_client = self.create_client()

    def get_app(self):
        return self.mixin_get_app()

    def create_client(self, **kwargs):
        return SimpleAsyncHTTPClient(
            force_instance=True, defaults=dict(validate_cert=False), **kwargs
        )

    def wait_for_server_connections(self) -> None:
        """Wait for the server to close all of its connections.

        When the client rejects the server's certificate, its fetch fails
        as soon as it sends its alert, but the server only logs the
        failure once it reads that alert (or the close that follows it).
        Without this wait the server's "SSL Error" log can land after the
        test's ``ExpectLog`` block has exited, where the test's log check
        reports it as unexpected. Every connection closes this way (the
        handshake never completes), so this ends promptly.
        """

        async def wait() -> None:
            while self.http_server._connections:
                await gen.sleep(0.01)

        self.io_loop.run_sync(wait)

    def test_ssl_options(self):
        resp = self.fetch("/hello", ssl_options={"cert_reqs": ssl.CERT_NONE})
        self.assertEqual(resp.body, b"Hello world!")

    def test_ssl_context(self):
        ssl_ctx = ssl.create_default_context(ssl.Purpose.SERVER_AUTH)
        ssl_ctx.check_hostname = False
        ssl_ctx.verify_mode = ssl.CERT_NONE
        resp = self.fetch("/hello", ssl_options=ssl_ctx)
        self.assertEqual(resp.body, b"Hello world!")

    def test_ssl_options_handshake_fail(self):
        with ExpectLog(
            gen_log, "SSL Error|Uncaught exception", level=logging.INFO, required=False
        ):
            with self.assertRaises(ssl.SSLError):
                self.fetch(
                    "/hello",
                    ssl_options=dict(cert_reqs=ssl.CERT_REQUIRED),
                    raise_error=True,
                )
            self.wait_for_server_connections()

    def test_ssl_context_handshake_fail(self):
        # Only server-side TLS alerts may be logged; a connection reset need
        # not produce any log after the client consumes its SSL error.
        with ExpectLog(
            gen_log, "SSL Error|Uncaught exception", level=logging.INFO, required=False
        ):
            # CERT_REQUIRED is set by default.
            ctx = ssl.create_default_context(ssl.Purpose.SERVER_AUTH)
            with self.assertRaises(ssl.SSLError):
                self.fetch("/hello", ssl_options=ctx, raise_error=True)
            self.wait_for_server_connections()

    def test_error_logging(self):
        # No stack traces are logged for SSL errors (in this case,
        # failure to validate the testing self-signed cert).
        # The SSLError is exposed through ssl.SSLError.
        # Any server-side TLS alert must not log a stack trace. The client
        # reports its validation error only through the request result.
        with ExpectLog(gen_log, ".*", level=logging.INFO, required=False) as expect_log:
            with self.assertRaises(ssl.SSLError):
                self.fetch("/", validate_cert=True, raise_error=True)
            self.wait_for_server_connections()
        self.assertFalse(expect_log.logged_stack)


class CreateAsyncHTTPClientTestCase(AsyncTestCase):
    def setUp(self):
        super().setUp()
        self.saved = AsyncHTTPClient._save_configuration()

    def tearDown(self):
        AsyncHTTPClient._restore_configuration(self.saved)
        super().tearDown()

    def test_max_clients(self):
        AsyncHTTPClient.configure(SimpleAsyncHTTPClient)
        with closing(AsyncHTTPClient(force_instance=True)) as client:
            self.assertEqual(client.max_clients, 10)  # type: ignore
        with closing(AsyncHTTPClient(max_clients=11, force_instance=True)) as client:
            self.assertEqual(client.max_clients, 11)  # type: ignore

        # Now configure max_clients statically and try overriding it
        # with each way max_clients can be passed
        AsyncHTTPClient.configure(SimpleAsyncHTTPClient, max_clients=12)
        with closing(AsyncHTTPClient(force_instance=True)) as client:
            self.assertEqual(client.max_clients, 12)  # type: ignore
        with closing(AsyncHTTPClient(max_clients=13, force_instance=True)) as client:
            self.assertEqual(client.max_clients, 13)  # type: ignore
        with closing(AsyncHTTPClient(max_clients=14, force_instance=True)) as client:
            self.assertEqual(client.max_clients, 14)  # type: ignore


class HTTP100ContinueTestCase(AsyncHTTPTestCase):
    def respond_100(self, request):
        self.http1 = request.version.startswith("HTTP/1.")
        if not self.http1:
            request.connection.write_headers(
                ResponseStartLine("", 200, "OK"), HTTPHeaders()
            )
            request.connection.finish()
            return
        self.request = request
        fut = self.request.connection.stream.write(b"HTTP/1.1 100 CONTINUE\r\n\r\n")
        fut.add_done_callback(self.respond_200)

    def respond_200(self, fut):
        fut.result()
        fut = self.request.connection.stream.write(
            b"HTTP/1.1 200 OK\r\nContent-Length: 1\r\n\r\nA"
        )
        fut.add_done_callback(lambda f: self.request.connection.stream.close())

    def get_app(self):
        # Not a full Application, but works as an HTTPServer callback
        return self.respond_100

    def test_100_continue(self):
        res = self.fetch("/")
        if not self.http1:
            self.skipTest("requires HTTP/1.x")
        self.assertEqual(res.body, b"A")


class HTTP1xxLimitTestCase(AsyncHTTPTestCase):
    """A server may send informational (1xx) responses before the real one,
    but only a small number of them.
    """

    def get_http_client(self):
        client = SimpleAsyncHTTPClient(force_instance=True)
        self.assertTrue(isinstance(client, SimpleAsyncHTTPClient))
        return client

    def get_app(self):
        # Not a full Application, but works as an HTTPServer callback
        def respond(request):
            self.http1 = request.version.startswith("HTTP/1.")
            if not self.http1:
                request.connection.write_headers(
                    ResponseStartLine("", 200, "OK"), HTTPHeaders()
                )
                request.connection.finish()
                return
            num_1xx = int(request.arguments["num"][-1])
            stream = request.connection.detach()
            stream.write(b"HTTP/1.1 100 CONTINUE\r\n\r\n" * num_1xx)
            stream.write(b"HTTP/1.1 200 OK\r\nContent-Length: 1\r\n\r\nA")
            stream.close()

        return respond

    def test_1xx_within_limit(self):
        # A handful of 1xx responses is allowed.
        res = self.fetch("/?num=%d" % _MAX_1XX_RESPONSES)
        if not self.http1:
            self.skipTest("requires HTTP/1.x")
        self.assertEqual(res.body, b"A")

    def test_too_many_1xx(self):
        # Each 1xx response is processed recursively, so an unbounded
        # number of them would exhaust the stack. Past the limit this must
        # be reported as an error instead.
        with ExpectLog(
            gen_log,
            "Malformed HTTP message from None: Too many 1xx responses",
            level=logging.INFO,
        ):
            with self.assertRaises(HTTPStreamClosedError):
                self.fetch("/?num=%d" % (_MAX_1XX_RESPONSES + 1), raise_error=True)


class Repeated100ContinueTestCase(AsyncTestCase):
    """A server may send more than one 1xx response before the real one,
    including several 100 Continues (RFC 9110 section 15.2). With
    expect_100_continue, the body must be sent exactly once.
    """

    BODY = b"0123456789"

    def setUp(self):
        super().setUp()
        [listener] = bind_sockets(0, "127.0.0.1", socket.AF_INET)
        self.port = listener.getsockname()[1]
        self.received: Queue[bytes] = Queue()
        test = self

        class RawServer(TCPServer):
            async def handle_stream(self, stream, address):
                received = await stream.read_until(b"\r\n\r\n")
                # Unless after_body is set, send every 1xx and the final
                # response at once, so the client handles all of them
                # before it reads the 200.
                stream.write(test.interim)
                if test.after_body:
                    # Wait for the (chunked) body, then send more 1xx.
                    received += await stream.read_until(b"0\r\n\r\n")
                    stream.write(test.after_body)
                stream.write(b"HTTP/1.1 200 OK\r\nContent-Length: 1\r\n\r\nA")
                received += await stream.read_until_close()
                test.received.put(received)

        self.server = RawServer()
        self.server.add_sockets([listener])
        self.client = SimpleAsyncHTTPClient(force_instance=True)

    def tearDown(self):
        self.client.close()
        self.server.stop()
        super().tearDown()

    async def fetch(
        self, interim: bytes, after_body: bytes = b"", **kwargs
    ) -> tuple[HTTPResponse, bytes]:
        self.interim = interim
        self.after_body = after_body
        response = await self.client.fetch(
            "http://127.0.0.1:%d/" % self.port,
            method="POST",
            expect_100_continue=True,
            raise_error=False,
            **kwargs,
        )
        received = await self.received.get()
        return response, received

    def producer(self, calls):
        async def body_producer(write):
            calls.append(None)
            await write(self.BODY)

        return body_producer

    async def check(
        self, interim: bytes, expected_body: bytes, after_body: bytes = b"", **kwargs
    ) -> None:
        response, received = await self.fetch(interim, after_body, **kwargs)
        response.rethrow()
        self.assertEqual(response.body, b"A")
        headers, _, body = received.partition(b"\r\n\r\n")
        self.assertIn(b"\r\nExpect: 100-continue\r\n", headers + b"\r\n")
        self.assertEqual(body, expected_body)

    @gen_test
    async def test_chunked_body_producer(self):
        chunked = b"a\r\n" + self.BODY + b"\r\n0\r\n\r\n"
        for num in (1, 2, _MAX_1XX_RESPONSES):
            with self.subTest(num=num):
                calls: list[None] = []
                await self.check(
                    b"HTTP/1.1 100 Continue\r\n\r\n" * num,
                    chunked,
                    body_producer=self.producer(calls),
                )
                self.assertEqual(len(calls), 1)

    @gen_test
    async def test_body_producer_with_content_length(self):
        for num in (1, 2, _MAX_1XX_RESPONSES):
            with self.subTest(num=num):
                calls: list[None] = []
                await self.check(
                    b"HTTP/1.1 100 Continue\r\n\r\n" * num,
                    self.BODY,
                    body_producer=self.producer(calls),
                    headers={"Content-Length": str(len(self.BODY))},
                )
                self.assertEqual(len(calls), 1)

    @gen_test
    async def test_body(self):
        for num in (1, 2, _MAX_1XX_RESPONSES):
            with self.subTest(num=num):
                await self.check(
                    b"HTTP/1.1 100 Continue\r\n\r\n" * num,
                    self.BODY,
                    body=self.BODY,
                )

    @gen_test
    async def test_100_after_body(self):
        # A second 100 Continue that arrives after the body has been sent
        # is ignored too.
        calls: list[None] = []
        await self.check(
            b"HTTP/1.1 100 Continue\r\n\r\n",
            b"a\r\n" + self.BODY + b"\r\n0\r\n\r\n",
            after_body=b"HTTP/1.1 100 Continue\r\n\r\n",
            body_producer=self.producer(calls),
        )
        self.assertEqual(len(calls), 1)

    @gen_test
    async def test_other_1xx_mixed(self):
        # Only a 100 releases the body; other 1xx responses are skipped,
        # before or after it.
        calls: list[None] = []
        await self.check(
            b"HTTP/1.1 103 Early Hints\r\nLink: </a>\r\n\r\n"
            b"HTTP/1.1 100 Continue\r\n\r\n"
            b"HTTP/1.1 103 Early Hints\r\n\r\n"
            b"HTTP/1.1 100 Continue\r\n\r\n",
            b"a\r\n" + self.BODY + b"\r\n0\r\n\r\n",
            body_producer=self.producer(calls),
        )
        self.assertEqual(len(calls), 1)


class RedirectBodyTestCase(AsyncTestCase):
    """When a redirect turns the request into a GET, no body is sent.

    The redirected request is received by a raw server, which would see
    body bytes even when they come without Content-Length or
    Transfer-Encoding (a normal HTTP server would ignore them).
    """

    BODY = b"0123456789"

    def setUp(self):
        super().setUp()
        [listener] = bind_sockets(0, "127.0.0.1", socket.AF_INET)
        self.port = listener.getsockname()[1]
        self.received: Queue[bytes] = Queue()
        test = self

        class RawServer(TCPServer):
            async def handle_stream(self, stream, address):
                received = await stream.read_until(b"\r\n\r\n")
                if received.startswith(b"GET /dest ") or received.startswith(
                    test.method.encode() + b" /dest "
                ):
                    # Ask for the body if the client offers to wait,
                    # as a destination that wants it would.
                    if b"\r\nexpect:" in received.lower():
                        stream.write(b"HTTP/1.1 100 Continue\r\n\r\n")
                    stream.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
                    received += await stream.read_until_close()
                    test.received.put(received)
                else:
                    stream.write(
                        b"HTTP/1.1 %d Redirect\r\nLocation: /dest\r\n"
                        b"Content-Length: 0\r\n\r\n" % test.status
                    )
                    await stream.read_until_close()

        self.server = RawServer()
        self.server.add_sockets([listener])
        self.client = SimpleAsyncHTTPClient(force_instance=True)

    def tearDown(self):
        self.client.close()
        self.server.stop()
        super().tearDown()

    def producer(self, calls):
        async def body_producer(write):
            calls.append(None)
            await write(self.BODY)

        return body_producer

    async def fetch(self, method: str, status: int, **kwargs) -> tuple[bytes, bytes]:
        self.method = method
        self.status = status
        response = await self.client.fetch(
            "http://127.0.0.1:%d/" % self.port, method=method, **kwargs
        )
        self.assertEqual(response.body, b"ok")
        received = await self.received.get()
        headers, _, body = received.partition(b"\r\n\r\n")
        return headers, body

    async def check_get_without_body(self, method: str, status: int, **kwargs):
        headers, body = await self.fetch(method, status, **kwargs)
        self.assertTrue(headers.startswith(b"GET /dest "), headers)
        lower = headers.lower()
        for name in [b"content-length", b"content-type", b"transfer-encoding"]:
            self.assertNotIn(b"\r\n" + name + b":", lower)
        self.assertNotIn(b"\r\nexpect:", lower)
        self.assertEqual(body, b"")

    @gen_test
    async def test_body_producer(self):
        # A POST with a body_producer follows a redirect to GET
        # (this used to fail with "Body must be None for method GET").
        for status in (301, 302, 303):
            with self.subTest(status=status):
                calls: list[None] = []
                await self.check_get_without_body(
                    "POST", status, body_producer=self.producer(calls)
                )
                self.assertEqual(len(calls), 1)

    @gen_test
    async def test_body_producer_nonstandard_methods(self):
        # With allow_nonstandard_methods the producer used to be called
        # again for the GET, and its output sent without framing.
        cases = [("POST", 301), ("POST", 302), ("POST", 303)] + [
            (method, 303) for method in ("PUT", "PATCH", "DELETE", "OTHER")
        ]
        for method, status in cases:
            for content_length in (False, True):
                with self.subTest(
                    method=method, status=status, content_length=content_length
                ):
                    calls: list[None] = []
                    headers = {}
                    if content_length:
                        headers["Content-Length"] = str(len(self.BODY))
                    await self.check_get_without_body(
                        method,
                        status,
                        body_producer=self.producer(calls),
                        headers=headers,
                        allow_nonstandard_methods=True,
                    )
                    self.assertEqual(len(calls), 1)

    @gen_test
    async def test_expect_100_continue(self):
        for status in (301, 302, 303):
            with self.subTest(status=status, body="static"):
                await self.check_get_without_body(
                    "POST", status, body=self.BODY, expect_100_continue=True
                )
            with self.subTest(status=status, body="producer"):
                calls: list[None] = []
                await self.check_get_without_body(
                    "POST",
                    status,
                    body_producer=self.producer(calls),
                    expect_100_continue=True,
                    allow_nonstandard_methods=True,
                )
                # The producer runs only once the server asks for the body
                # with a 100, which the redirecting server never does.
                self.assertEqual(len(calls), 0)

    @gen_test
    async def test_expect_header(self):
        # An Expect header set by hand is dropped as well.
        await self.check_get_without_body(
            "POST", 303, body=self.BODY, headers={"Expect": "100-continue"}
        )

    @gen_test
    async def test_method_preserved(self):
        # When the method is kept, so is the body, in every form.
        chunked = b"a\r\n" + self.BODY + b"\r\n0\r\n\r\n"
        cases = [("POST", 307), ("POST", 308)] + [
            (method, status)
            for method in ("PUT", "PATCH")
            for status in (301, 302, 307, 308)
        ]
        for method, status in cases:
            for expect in (False, True):
                with self.subTest(method=method, status=status, expect=expect):
                    headers, body = await self.fetch(
                        method, status, body=self.BODY, expect_100_continue=expect
                    )
                    self.assertTrue(headers.startswith(method.encode() + b" /dest "))
                    self.assertEqual(b"\r\nexpect:" in headers.lower(), expect, headers)
                    self.assertEqual(body, self.BODY)
                    calls: list[None] = []
                    headers, body = await self.fetch(
                        method,
                        status,
                        body_producer=self.producer(calls),
                        expect_100_continue=expect,
                    )
                    self.assertEqual(body, chunked)
                    # Once for the redirecting server (if it did not
                    # answer before asking for the body), once for the
                    # destination.
                    self.assertEqual(len(calls), 1 if expect else 2)


def gzip_members() -> list[bytes]:
    # Each member is bigger than the connection's chunk_size (64KB), so that
    # decompression goes through the max_length path of _GzipMessageDelegate.
    # The first is incompressible, but seeded so that the handler and the
    # test generate the same bytes without keeping them around.
    return [random.Random(0).randbytes(100000), b"hello " * 20000]


class GzipResponseHandler(RequestHandler):
    def body(self, kind: str) -> bytes:
        body = b"".join(gzip.compress(m) for m in gzip_members())
        if kind == "truncated":
            return body[:-1]
        trailers = {
            "concatenated": b"",
            "trailing_nul": b"\0",
            "trailing_garbage": b"garbage",
        }
        return body + trailers[kind]

    def get(self, kind: str) -> None:
        # Set Content-Encoding manually to avoid automatic gzip encoding.
        self.set_header("Content-Encoding", "gzip")
        self.write(self.body(kind))

    def head(self, kind: str) -> None:
        self.set_header("Content-Encoding", "gzip")
        self.set_header("Content-Length", str(len(self.body(kind))))


class GzipResponseTestCase(AsyncHTTPTestCase):
    def get_http_client(self):
        return SimpleAsyncHTTPClient(force_instance=True)

    def get_app(self):
        return Application([url("/(.*)", GzipResponseHandler)])

    def test_concatenated(self):
        response = self.fetch("/concatenated")
        self.assertEqual(response.body, b"".join(gzip_members()))

    def test_head(self):
        response = self.fetch("/concatenated", method="HEAD")
        self.assertEqual(response.code, 200)
        self.assertEqual(response.body, b"")

    def test_invalid(self):
        for kind in ["trailing_nul", "trailing_garbage", "truncated"]:
            with self.subTest(kind=kind):
                with ExpectLog(
                    gen_log,
                    "Malformed HTTP message from None: invalid gzip data",
                    level=logging.INFO,
                ):
                    with self.assertRaises(HTTPStreamClosedError):
                        self.fetch("/" + kind, raise_error=True)


class HTTP204NoContentTestCase(AsyncHTTPTestCase):
    def respond_204(self, request):
        self.http1 = request.version.startswith("HTTP/1.")
        if not self.http1:
            # Close the request cleanly in HTTP/2; it will be skipped anyway.
            request.connection.write_headers(
                ResponseStartLine("", 200, "OK"), HTTPHeaders()
            )
            request.connection.finish()
            return

        # A 204 response never has a body, even if doesn't have a content-length
        # (which would otherwise mean read-until-close).  We simulate here a
        # server that sends no content length and does not close the connection.
        #
        # Tests of a 204 response with no Content-Length header are included
        # in SimpleHTTPClientTestMixin.
        stream = request.connection.detach()
        stream.write(b"HTTP/1.1 204 No content\r\n")
        if request.arguments.get("error", [False])[-1]:
            stream.write(b"Content-Length: 5\r\n")
        else:
            stream.write(b"Content-Length: 0\r\n")
        stream.write(b"\r\n")
        stream.close()

    def get_app(self):
        return self.respond_204

    def test_204_no_content(self):
        resp = self.fetch("/")
        if not self.http1:
            self.skipTest("requires HTTP/1.x")
        self.assertEqual(resp.code, 204)
        self.assertEqual(resp.body, b"")

    def test_204_invalid_content_length(self):
        # 204 status with non-zero content length is malformed
        with ExpectLog(
            gen_log, ".*Response with code 204 should not have body", level=logging.INFO
        ):
            with self.assertRaises(HTTPStreamClosedError):
                self.fetch("/?error=1", raise_error=True)
                if not self.http1:
                    self.skipTest("requires HTTP/1.x")
                if not isinstance(self.http_client, SimpleAsyncHTTPClient):
                    self.skipTest("curl client accepts invalid headers")


class HostnameMappingTestCase(AsyncHTTPTestCase):
    def setUp(self):
        super().setUp()
        self.http_client = SimpleAsyncHTTPClient(
            hostname_mapping={
                "www.example.com": "127.0.0.1",
                ("foo.example.com", 8000): ("127.0.0.1", self.get_http_port()),
            }
        )

    def get_app(self):
        return Application(
            [
                url("/hello", HelloWorldHandler),
                url("/redirect", httpclient_test.RedirectHandler),
            ]
        )

    def test_hostname_mapping(self):
        response = self.fetch("http://www.example.com:%d/hello" % self.get_http_port())
        response.rethrow()
        self.assertEqual(response.body, b"Hello world!")

    def test_port_mapping(self):
        response = self.fetch("http://foo.example.com:8000/hello")
        response.rethrow()
        self.assertEqual(response.body, b"Hello world!")

    def test_redirect_strips_userinfo_from_ipv6_url(self):
        # Removing the userinfo from a cross-origin redirect keeps the
        # brackets around an IPv6 address. (The mapping sends the request to
        # the test server, so this doesn't need IPv6.)
        self.http_client.close()
        self.http_client = SimpleAsyncHTTPClient(
            hostname_mapping={("::1", 8000): ("127.0.0.1", self.get_http_port())}
        )
        response = self.fetch(
            "/redirect?url=" + urllib.parse.quote("http://user@[::1]:8000/hello")
        )
        response.rethrow()
        self.assertEqual(response.effective_url, "http://[::1]:8000/hello")
        self.assertEqual(response.body, b"Hello world!")


class ClientCertHandler(RequestHandler):
    def get(self):
        self._respond()

    def post(self):
        self._respond()

    def _respond(self):
        cert = self.request.get_ssl_certificate()
        self.write(
            dict(
                host=self.request.host,
                has_cert=bool(cert),
                body=to_unicode(self.request.body),
            )
        )


class ClientCertRedirectTestCase(AsyncHTTPSTestCase):
    # A TLS client certificate is not sent to another origin after a
    # redirect, like the Authorization header and auth_username. Two
    # hostnames are mapped to the same test server, which asks for (but
    # does not require) a client certificate and reports whether it got one.
    module_dir = os.path.dirname(__file__)
    cert = os.path.join(module_dir, "test.crt")
    key = os.path.join(module_dir, "test.key")

    def get_app(self):
        return Application(
            [
                url("/cert", ClientCertHandler),
                url("/redirect", httpclient_test.RedirectHandler),
            ]
        )

    def get_ssl_options(self):
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(self.cert, self.key)
        ctx.load_verify_locations(self.cert)
        ctx.verify_mode = ssl.CERT_OPTIONAL
        return ctx

    def get_http_client(self):
        return self.make_client()

    def make_client(self, **defaults):
        port = self.get_http_port()
        return SimpleAsyncHTTPClient(
            force_instance=True,
            hostname_mapping={
                ("a.example.com", 443): ("127.0.0.1", port),
                ("b.example.com", 443): ("127.0.0.1", port),
                ("a.example.com", 8443): ("127.0.0.1", port),
            },
            defaults=dict(validate_cert=False, **defaults),
        )

    def redirect_url(self, target, status=302, origin="a.example.com"):
        return f"https://{origin}/redirect?" + urllib.parse.urlencode(
            dict(url=target, status=status)
        )

    def fetch_json(self, url, client=None, **kwargs):
        client = client or self.http_client
        response = self.io_loop.run_sync(lambda: client.fetch(url, **kwargs))
        return json_decode(response.body)

    def cert_kwargs(self):
        return dict(client_cert=self.cert, client_key=self.key)

    def test_direct(self):
        # Both hostnames accept the certificate when it is sent directly.
        for host in ["a.example.com", "b.example.com"]:
            result = self.fetch_json(f"https://{host}/cert", **self.cert_kwargs())
            self.assertTrue(result["has_cert"], host)
        result = self.fetch_json("https://b.example.com/cert")
        self.assertFalse(result["has_cert"])

    def test_same_origin_redirect_keeps_cert(self):
        result = self.fetch_json(
            self.redirect_url("https://a.example.com/cert"), **self.cert_kwargs()
        )
        self.assertEqual(result["host"], "a.example.com")
        self.assertTrue(result["has_cert"])

    def test_relative_redirect_keeps_cert(self):
        result = self.fetch_json(self.redirect_url("/cert"), **self.cert_kwargs())
        self.assertEqual(result["host"], "a.example.com")
        self.assertTrue(result["has_cert"])

    def test_cross_origin_redirect_drops_cert(self):
        result = self.fetch_json(
            self.redirect_url("https://b.example.com/cert"), **self.cert_kwargs()
        )
        self.assertEqual(result["host"], "b.example.com")
        self.assertFalse(result["has_cert"])

    def test_other_port_drops_cert(self):
        # The port is part of the origin.
        result = self.fetch_json(
            self.redirect_url("https://a.example.com:8443/cert"), **self.cert_kwargs()
        )
        self.assertFalse(result["has_cert"])

    def test_cross_origin_307_drops_cert(self):
        # The body is still sent (as it is for other credentials), but
        # without the certificate.
        result = self.fetch_json(
            self.redirect_url("https://b.example.com/cert", status=307),
            method="POST",
            body="action=rotate",
            **self.cert_kwargs(),
        )
        self.assertEqual(result["host"], "b.example.com")
        self.assertEqual(result["body"], "action=rotate")
        self.assertFalse(result["has_cert"])

    def test_cert_not_restored_on_return(self):
        # Once dropped, the certificate stays off for the rest of the
        # redirect chain, even on a later hop back to the original origin.
        url = self.redirect_url(
            self.redirect_url("https://a.example.com/cert"), origin="b.example.com"
        )
        result = self.fetch_json(self.redirect_url(url), **self.cert_kwargs())
        self.assertEqual(result["host"], "a.example.com")
        self.assertFalse(result["has_cert"])

    def test_ssl_options_dict(self):
        ssl_options = dict(
            certfile=self.cert, keyfile=self.key, cert_reqs=ssl.CERT_NONE
        )
        result = self.fetch_json(
            self.redirect_url("https://a.example.com/cert"), ssl_options=ssl_options
        )
        self.assertTrue(result["has_cert"])
        result = self.fetch_json(
            self.redirect_url("https://b.example.com/cert"), ssl_options=ssl_options
        )
        self.assertFalse(result["has_cert"])
        # The caller's dict is not modified.
        self.assertEqual(ssl_options["certfile"], self.cert)

    def test_ssl_options_context_unchanged(self):
        # A certificate loaded into an SSLContext cannot be removed, so the
        # context is used as-is (as documented). Applications that need
        # control over this can set follow_redirects=False.
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        ctx.load_cert_chain(self.cert, self.key)
        result = self.fetch_json(
            self.redirect_url("https://b.example.com/cert"), ssl_options=ctx
        )
        self.assertTrue(result["has_cert"])

    def test_client_defaults(self):
        client = self.make_client(**self.cert_kwargs())
        with closing(client):
            result = self.fetch_json(
                self.redirect_url("https://a.example.com/cert"), client=client
            )
            self.assertTrue(result["has_cert"])
            result = self.fetch_json(
                self.redirect_url("https://b.example.com/cert"), client=client
            )
            self.assertFalse(result["has_cert"])

    def test_client_defaults_ssl_options_dict(self):
        client = self.make_client(
            ssl_options=dict(
                certfile=self.cert, keyfile=self.key, cert_reqs=ssl.CERT_NONE
            )
        )
        with closing(client):
            result = self.fetch_json(
                self.redirect_url("https://a.example.com/cert"), client=client
            )
            self.assertTrue(result["has_cert"])
            result = self.fetch_json(
                self.redirect_url("https://b.example.com/cert"), client=client
            )
            self.assertFalse(result["has_cert"])


class ResolveTimeoutTestCase(AsyncHTTPTestCase):
    def setUp(self):
        self.cleanup_event = Event()
        test = self

        # Dummy Resolver subclass that never finishes.
        class BadResolver(Resolver):
            @gen.coroutine
            def resolve(self, *args, **kwargs):
                yield test.cleanup_event.wait()
                # Return something valid so the test doesn't raise during cleanup.
                return [(socket.AF_INET, ("127.0.0.1", test.get_http_port()))]

        super().setUp()
        self.http_client = SimpleAsyncHTTPClient(resolver=BadResolver())

    def get_app(self):
        return Application([url("/hello", HelloWorldHandler)])

    def test_resolve_timeout(self):
        with self.assertRaises(HTTPTimeoutError) as cm:
            self.fetch("/hello", connect_timeout=0.1, raise_error=True)
        self.assertEqual(str(cm.exception), "Timeout while resolving 127.0.0.1")

        # Let the hanging coroutine clean up after itself
        self.cleanup_event.set()
        self.io_loop.run_sync(lambda: gen.sleep(0))


class TLSHandshakeTimeoutTestCase(AsyncTestCase):
    # The server accepts the connection but never responds to the TLS
    # handshake. The client's socket must be closed when the connect
    # timeout expires (#2785).
    @gen_test
    def test_tls_handshake_timeout(self):
        [listener] = bind_sockets(0, "127.0.0.1", socket.AF_INET)
        port = listener.getsockname()[1]
        streams: Queue[IOStream] = Queue()

        class SilentServer(TCPServer):
            def handle_stream(self, stream, address):
                streams.put(stream)

        server = SilentServer()
        server.add_sockets([listener])
        try:
            with closing(SimpleAsyncHTTPClient(force_instance=True)) as client:
                # The timeout must be long enough for the TCP connection to
                # be established (which can be slow on windows), so that it
                # expires during the TLS handshake.
                with self.assertRaises(HTTPTimeoutError) as cm:
                    yield client.fetch(
                        "https://127.0.0.1:%d/" % port,
                        connect_timeout=0.5,
                        validate_cert=False,
                    )
                self.assertEqual(
                    str(cm.exception),
                    "Timeout during TLS handshake with 127.0.0.1:%d" % port,
                )
            server_stream = yield streams.get()
            # This only completes once the client has closed its socket.
            yield server_stream.read_until_close()
        finally:
            server.stop()


class MaxHeaderSizeTest(AsyncHTTPTestCase):
    def get_app(self):
        class SmallHeaders(RequestHandler):
            def get(self):
                self.set_header("X-Filler", "a" * 100)
                self.write("ok")

        class LargeHeaders(RequestHandler):
            def get(self):
                self.set_header("X-Filler", "a" * 1000)
                self.write("ok")

        return Application([("/small", SmallHeaders), ("/large", LargeHeaders)])

    def get_http_client(self):
        return SimpleAsyncHTTPClient(max_header_size=1024)

    def test_small_headers(self):
        response = self.fetch("/small")
        response.rethrow()
        self.assertEqual(response.body, b"ok")

    def test_large_headers(self):
        with ExpectLog(gen_log, "Unsatisfiable read", level=logging.INFO):
            with self.assertRaises(UnsatisfiableReadError):
                self.fetch("/large", raise_error=True)


class SimpleHTTPClientMaxBodySizeTestCase(
    httpclient_test.HTTPClientMaxBodySizeTestCase
):
    refusal_log_format = "Malformed HTTP message from None: {reason}"

    def get_http_client(self):
        return SimpleAsyncHTTPClient(max_body_size=httpclient_test.MAX_BODY_SIZE)


class MaxBodySizeUntilCloseTest(AsyncHTTPTestCase):
    """Responses without Content-Length or Transfer-Encoding are read until
    the connection closes; ``max_body_size`` must still be enforced there.
    """

    def get_app(self):
        class LargeBody(RequestHandler):
            def get(self):
                # Tornado manages Content-Length at the framework level, so
                # detach the stream to emulate an HTTP/1.0 server that
                # signals the end of the body by closing the connection.
                stream = self.detach()
                stream.write(b"HTTP/1.0 200 OK\r\n\r\n" + b"a" * (1024 * 100))
                stream.close()

        return Application([("/large", LargeBody)])

    def get_http_client(self):
        return SimpleAsyncHTTPClient(max_body_size=1024 * 64)

    def test_large_body_until_close(self):
        # The body exceeds max_body_size, so this must be reported as an
        # error rather than silently returning an over-large body.
        with ExpectLog(
            gen_log,
            "Malformed HTTP message from None: Body too long",
            level=logging.INFO,
        ):
            with self.assertRaises(HTTPStreamClosedError):
                self.fetch("/large", raise_error=True)


class MaxBufferSizeUntilCloseTest(AsyncHTTPTestCase):
    """A read-until-close body that overflows the stream's read buffer must
    be an error, not a silently truncated response.
    """

    def get_app(self):
        class LargeBody(RequestHandler):
            def get(self):
                stream = self.detach()
                stream.write(b"HTTP/1.0 200 OK\r\n\r\n" + b"a" * (1024 * 100))
                stream.close()

        return Application([("/large", LargeBody)])

    def get_http_client(self):
        # 100KB body with a 64KB buffer. max_body_size is large enough to
        # allow the body; it is the buffer that overflows.
        return SimpleAsyncHTTPClient(
            max_body_size=1024 * 1024, max_buffer_size=1024 * 64
        )

    def test_large_body_until_close(self):
        # The body fits within max_body_size, so it must be delivered in
        # full: the stream's read buffer limit applies to a single read,
        # not to the total size of the body. This matches the behavior of
        # MaxBufferSizeTest for responses with a Content-Length.
        response = self.fetch("/large")
        response.rethrow()
        self.assertEqual(response.body, b"a" * (1024 * 100))


class MaxBufferSizeTest(AsyncHTTPTestCase):
    def get_app(self):
        class LargeBody(RequestHandler):
            def get(self):
                self.write("a" * 1024 * 100)

        return Application([("/large", LargeBody)])

    def get_http_client(self):
        # 100KB body with 64KB buffer
        return SimpleAsyncHTTPClient(
            max_body_size=1024 * 100, max_buffer_size=1024 * 64
        )

    def test_large_body(self):
        response = self.fetch("/large")
        response.rethrow()
        self.assertEqual(response.body, b"a" * 1024 * 100)


class LongChunkSizeLineTest(AsyncHTTPTestCase):
    def get_app(self):
        class LongChunkSizeLine(RequestHandler):
            def get(self):
                stream = self.detach()
                stream.write(
                    b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
                    + b"1" * 100
                    + b"\r\n"
                )

        return Application([("/", LongChunkSizeLine)])

    def get_http_client(self):
        return SimpleAsyncHTTPClient()

    def test_long_chunk_size_line(self):
        # A chunk size line too long to read fails the request right away
        # (not when the request times out), and isn't logged as an
        # uncaught exception. The server leaves the connection open, so
        # before the fix the request failed only when it timed out.
        with ExpectLog(gen_log, "Unsatisfiable read", level=logging.INFO):
            with self.assertRaises(UnsatisfiableReadError):
                self.fetch("/", raise_error=True, request_timeout=60)


class ChunkedWithContentLengthTest(AsyncHTTPTestCase):
    def get_app(self):
        class ChunkedWithContentLength(RequestHandler):
            def get(self):
                # Add an invalid Transfer-Encoding to the response
                self.set_header("Transfer-Encoding", "chunked")
                self.write("Hello world")

        return Application([("/chunkwithcl", ChunkedWithContentLength)])

    def get_http_client(self):
        return SimpleAsyncHTTPClient()

    def test_chunked_with_content_length(self):
        # Make sure the invalid headers are detected
        with ExpectLog(
            gen_log,
            (
                "Malformed HTTP message from None: Message "
                "with both Transfer-Encoding and Content-Length"
            ),
            level=logging.INFO,
        ):
            with self.assertRaises(HTTPStreamClosedError):
                self.fetch("/chunkwithcl", raise_error=True)


class HTTPErrorPickleTest(TestCase):
    def test_pickle(self):
        # These subclasses have constructors that don't match their args,
        # which broke the default exception unpickling.
        for e in [HTTPTimeoutError("Timeout"), HTTPStreamClosedError("Closed")]:
            with self.subTest(e=e):
                e2 = pickle.loads(pickle.dumps(e))
                self.assertIs(type(e2), type(e))
                self.assertEqual(e2.code, 599)
                self.assertEqual(e2.args, e.args)
                self.assertEqual(str(e2), str(e))
