import base64
import collections
import copy
import functools
import re
import socket
import ssl
import sys
import time
import urllib.parse
from collections.abc import Awaitable, Callable
from io import BytesIO
from types import TracebackType
from typing import Any, Optional, Type, cast

from tornado import gen, httputil, version
from tornado.escape import _unicode
from tornado.http1connection import HTTP1Connection, HTTP1ConnectionParameters
from tornado.httpclient import (
    AsyncHTTPClient,
    HTTPError,
    HTTPRequest,
    HTTPResponse,
    _RequestProxy,
    main,
)
from tornado.ioloop import IOLoop
from tornado.iostream import IOStream, StreamClosedError
from tornado.log import gen_log
from tornado.netutil import (
    OverrideResolver,
    Resolver,
    _client_ssl_defaults,
    _client_ssl_noverify,
    is_valid_ip,
)
from tornado.tcpclient import TCPClient

# Control characters and spaces are not allowed anywhere in a URL. urlsplit
# silently removes some of them (tabs and newlines), and the rest would be sent
# as-is, producing a malformed request line.
_FORBIDDEN_URL_CHARS_RE = re.compile(r"[\x00-\x20\x7f]")


class HTTPTimeoutError(HTTPError):
    """Error raised by SimpleAsyncHTTPClient on timeout.

    For historical reasons, this is a subclass of `.HTTPClientError`
    which simulates a response code of 599.

    .. versionadded:: 5.1
    """

    def __init__(self, message: str) -> None:
        super().__init__(599, message=message)

    def __str__(self) -> str:
        return self.message or "Timeout"


class HTTPStreamClosedError(HTTPError):
    """Error raised by SimpleAsyncHTTPClient when the underlying stream is closed.

    When a more specific exception is available (such as `ConnectionResetError`),
    it may be raised instead of this one.

    For historical reasons, this is a subclass of `.HTTPClientError`
    which simulates a response code of 599.

    .. versionadded:: 5.1
    """

    def __init__(self, message: str) -> None:
        super().__init__(599, message=message)

    def __str__(self) -> str:
        return self.message or "Stream closed"


class SimpleAsyncHTTPClient(AsyncHTTPClient):
    """Non-blocking HTTP client with no external dependencies.

    This class implements an HTTP 1.1 client on top of Tornado's IOStreams.
    Some features found in the curl-based AsyncHTTPClient are not yet
    supported.  In particular, proxies are not supported, connections
    are not reused, and callers cannot select the network interface to be
    used.

    This implementation supports the following arguments, which can be passed
    to ``configure()`` to control the global singleton, or to the constructor
    when ``force_instance=True``.

    ``max_clients`` is the number of concurrent requests that can be
    in progress; when this limit is reached additional requests will be
    queued. Note that time spent waiting in this queue still counts
    against the ``request_timeout``, but not against the ``connect_timeout``.

    ``defaults`` is a dict of parameters that will be used as defaults on all
    `.HTTPRequest` objects submitted to this client.

    ``hostname_mapping`` is a dictionary mapping hostnames to IP addresses.
    It can be used to make local DNS changes when modifying system-wide
    settings like ``/etc/hosts`` is not possible or desirable (e.g. in
    unittests). ``resolver`` is similar, but using the `.Resolver` interface
    instead of a simple mapping.

    ``max_buffer_size`` (default 100MB) is the number of bytes
    that can be read into memory at once. ``max_body_size``
    (defaults to ``max_buffer_size``) is the largest response body
    that the client will accept.  Without a
    ``streaming_callback``, the smaller of these two limits
    applies; with a ``streaming_callback`` only ``max_body_size``
    does.

    .. versionchanged:: 4.2
        Added the ``max_body_size`` argument.

    .. versionchanged:: 6.7
        Time spent in the queue no longer counts against the
        ``connect_timeout`` (as it had since Tornado 3.2), so a queued
        request with ``request_timeout=0`` can wait in the queue
        indefinitely. The ``request_timeout`` is also no longer restarted
        when a request leaves the queue or follows a redirect, so it covers
        the whole chain of redirects, while each connection gets its own
        ``connect_timeout``.
    """

    def initialize(  # type: ignore
        self,
        max_clients: int = 10,
        hostname_mapping: dict[str, str] | None = None,
        max_buffer_size: int = 104857600,
        resolver: Resolver | None = None,
        defaults: dict[str, Any] | None = None,
        max_header_size: int | None = None,
        max_body_size: int | None = None,
    ) -> None:
        super().initialize(defaults=defaults)
        self.max_clients = max_clients
        self.queue: collections.deque[
            tuple[object, HTTPRequest, Callable[[HTTPResponse], None]]
        ] = collections.deque()
        self.active: dict[
            object, tuple[HTTPRequest, Callable[[HTTPResponse], None]]
        ] = {}
        # Values are (request, callback, timeout_handle, queue_start_time).
        self.waiting: dict[
            object, tuple[HTTPRequest, Callable[[HTTPResponse], None], object, float]
        ] = {}
        self.max_buffer_size = max_buffer_size
        self.max_header_size = max_header_size
        self.max_body_size = max_body_size
        # TCPClient could create a Resolver for us, but we have to do it
        # ourselves to support hostname_mapping.
        if resolver:
            self.resolver = resolver
            self.own_resolver = False
        else:
            self.resolver = Resolver()
            self.own_resolver = True
        if hostname_mapping is not None:
            self.resolver = OverrideResolver(
                resolver=self.resolver, mapping=hostname_mapping
            )
        self.tcp_client = TCPClient(resolver=self.resolver)

    def close(self) -> None:
        super().close()
        if self.own_resolver:
            self.resolver.close()
        self.tcp_client.close()

    def fetch_impl(
        self,
        request: HTTPRequest,
        callback: Callable[[HTTPResponse], None],
        *,
        queue_start_time: float | None = None,
    ) -> None:
        key = object()
        # A redirect passes the start time of the original request, so the
        # request_timeout covers the whole chain of redirects.
        if queue_start_time is None:
            queue_start_time = self.io_loop.time()
        self.queue.append((key, request, callback))
        assert request.request_timeout is not None
        timeout_handle = None
        if len(self.active) >= self.max_clients and request.request_timeout:
            # Time spent in the queue counts against request_timeout, but not
            # against connect_timeout, which starts when the connection does.
            timeout_handle = self.io_loop.add_timeout(
                queue_start_time + request.request_timeout,
                functools.partial(self._on_timeout, key, "in request queue"),
            )
        self.waiting[key] = (request, callback, timeout_handle, queue_start_time)
        self._process_queue()
        if self.queue:
            gen_log.debug(
                "max_clients limit reached, request queued. "
                "%d active, %d queued requests." % (len(self.active), len(self.queue))
            )

    def _process_queue(self) -> None:
        while self.queue and len(self.active) < self.max_clients:
            key, request, callback = self.queue.popleft()
            if key not in self.waiting:
                continue
            queue_start_time = self.waiting[key][3]
            self._remove_timeout(key)
            self.active[key] = (request, callback)
            release_callback = functools.partial(self._release_fetch, key)
            self._handle_request(
                request, release_callback, callback, queue_start_time=queue_start_time
            )

    def _connection_class(self) -> type:
        return _HTTPConnection

    def _handle_request(
        self,
        request: HTTPRequest,
        release_callback: Callable[[], None],
        final_callback: Callable[[HTTPResponse], None],
        queue_start_time: float | None = None,
    ) -> None:
        self._connection_class()(
            self,
            request,
            release_callback,
            final_callback,
            self.max_buffer_size,
            self.tcp_client,
            self.max_header_size,
            self.max_body_size,
            queue_start_time=queue_start_time,
        )

    def _release_fetch(self, key: object) -> None:
        del self.active[key]
        self._process_queue()

    def _remove_timeout(self, key: object) -> None:
        if key in self.waiting:
            request, callback, timeout_handle, _ = self.waiting[key]
            if timeout_handle is not None:
                self.io_loop.remove_timeout(timeout_handle)
            del self.waiting[key]

    def _on_timeout(self, key: object, info: str | None = None) -> None:
        """Timeout callback of request.

        Construct a timeout HTTPResponse when a timeout occurs.

        :arg object key: A simple object to mark the request.
        :info string key: More detailed timeout information.
        """
        request, callback, timeout_handle, _ = self.waiting[key]
        self.queue.remove((key, request, callback))

        error_message = f"Timeout {info}" if info else "Timeout"
        timeout_response = HTTPResponse(
            request,
            599,
            error=HTTPTimeoutError(error_message),
            request_time=self.io_loop.time() - request.start_time,
        )
        self.io_loop.add_callback(callback, timeout_response)
        del self.waiting[key]


class _HTTPConnection(httputil.HTTPMessageDelegate):
    _SUPPORTED_METHODS = {"GET", "HEAD", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"}

    def __init__(
        self,
        client: SimpleAsyncHTTPClient | None,
        request: HTTPRequest,
        release_callback: Callable[[], None],
        final_callback: Callable[[HTTPResponse], None],
        max_buffer_size: int,
        tcp_client: TCPClient,
        max_header_size: int,
        max_body_size: int,
        queue_start_time: float | None = None,
    ) -> None:
        self.io_loop = IOLoop.current()
        self.start_time = self.io_loop.time()
        self.start_wall_time = time.time()
        # When the request (or the original request, for a redirect) entered
        # the client's queue. request_timeout is measured from here, while
        # connect_timeout uses start_time.
        self._queue_start_time = (
            self.start_time if queue_start_time is None else queue_start_time
        )
        self.client = client
        self.request = request
        self.release_callback = release_callback
        self.final_callback = final_callback
        self.max_buffer_size = max_buffer_size
        self.tcp_client = tcp_client
        self.max_header_size = max_header_size
        self.max_body_size = max_body_size
        self.code: int | None = None
        self.headers: httputil.HTTPHeaders | None = None
        self.chunks = bytearray()
        self._decompressor = None
        # Timeout handle returned by IOLoop.add_timeout
        self._timeout: object = None
        self._sockaddr = None
        # Set when the request body has been written. With
        # expect_100_continue, the body is written in response to a
        # 100 Continue, and the server may send more than one of those.
        self._body_written = False
        IOLoop.current().add_future(
            gen.convert_yielded(self.run()), lambda f: f.result()
        )

    async def run(self) -> None:
        try:
            # Only gzip is implemented (by HTTP1Connection).
            self._decompress_encodings = httputil._decompress_encodings(
                self.request.decompress_response, {"gzip"}, {"gzip"}
            )
            url = _unicode(self.request.url)
            if _FORBIDDEN_URL_CHARS_RE.search(url):
                raise ValueError("Invalid character in url: %r" % url)
            # Convert a non-ASCII hostname with IDNA here, so the resolver, the
            # Host header, and TLS (SNI and certificate checks) all see the same
            # ASCII name, and percent-encode the rest of the URL.
            url = httputil._url_to_ascii(url)
            self.parsed = urllib.parse.urlsplit(url)
            if self.parsed.scheme not in ("http", "https"):
                raise ValueError("Unsupported url scheme: %s" % self.request.url)
            # urlsplit results have hostname and port results, but they
            # didn't support ipv6 literals until python 2.7.
            netloc = self.parsed.netloc
            if "@" in netloc:
                userpass, _, netloc = netloc.rpartition("@")
            host, port = httputil.split_host_and_port(netloc)
            if not host:
                raise ValueError("No host in url: %s" % self.request.url)
            if port is not None and port > 65535:
                # getaddrinfo would quietly wrap the port around.
                raise ValueError("Port out of range in url: %s" % self.request.url)
            if port is None:
                port = 443 if self.parsed.scheme == "https" else 80
            if re.match(r"^\[.*\]$", host):
                # raw ipv6 addresses in urls are enclosed in brackets
                host = host[1:-1]
            self.parsed_hostname = host  # save final host for _on_connect

            if self.request.allow_ipv6 is False:
                af = socket.AF_INET
            else:
                af = socket.AF_UNSPEC

            ssl_options = self._get_ssl_options(self.parsed.scheme)

            source_ip = None
            if self.request.network_interface:
                if is_valid_ip(self.request.network_interface):
                    source_ip = self.request.network_interface
                else:
                    raise ValueError(
                        "Unrecognized IPv4 or IPv6 address for network_interface, got %r"
                        % (self.request.network_interface,)
                    )

            deadlines: list[float] = []
            if self.request.connect_timeout:
                deadlines.append(self.start_time + self.request.connect_timeout)
            if self.request.request_timeout:
                deadlines.append(self._queue_start_time + self.request.request_timeout)
            try:
                stream = await self.tcp_client.connect(
                    host,
                    port,
                    af=af,
                    ssl_options=ssl_options,
                    max_buffer_size=self.max_buffer_size,
                    source_ip=source_ip,
                    timeout=(
                        min(deadlines) - self.io_loop.time() if deadlines else None
                    ),
                )
            except TimeoutError as e:
                # TCPClient's timeout messages describe which phase of
                # the connection timed out (DNS, TCP, or TLS).
                raise HTTPTimeoutError(str(e) or "Timeout while connecting") from None

            if self.final_callback is None:
                # final_callback is cleared if we've hit our timeout.
                stream.close()
                return
            self.stream = stream
            self.stream.set_close_callback(self.on_connection_close)
            self._remove_timeout()
            if self.final_callback is None:
                return
            if self.request.request_timeout:
                self._timeout = self.io_loop.add_timeout(
                    self._queue_start_time + self.request.request_timeout,
                    functools.partial(self._on_timeout, "during request"),
                )
            if (
                self.request.method not in self._SUPPORTED_METHODS
                and not self.request.allow_nonstandard_methods
            ):
                raise KeyError("unknown method %s" % self.request.method)
            for key in (
                "proxy_host",
                "proxy_port",
                "proxy_username",
                "proxy_password",
                "proxy_auth_mode",
            ):
                if getattr(self.request, key, None):
                    raise NotImplementedError("%s not supported" % key)
            if "Connection" not in self.request.headers:
                self.request.headers["Connection"] = "close"
            if "Host" not in self.request.headers:
                if "@" in self.parsed.netloc:
                    self.request.headers["Host"] = self.parsed.netloc.rpartition("@")[
                        -1
                    ]
                else:
                    self.request.headers["Host"] = self.parsed.netloc
            username, password = None, None
            if self.parsed.username is not None:
                username = urllib.parse.unquote(self.parsed.username)
                password = urllib.parse.unquote(self.parsed.password or "")
            elif self.request.auth_username is not None:
                username = self.request.auth_username
                password = self.request.auth_password or ""
            if username is not None:
                assert password is not None
                if self.request.auth_mode not in (None, "basic"):
                    raise ValueError(
                        "unsupported auth_mode %s" % self.request.auth_mode
                    )
                self.request.headers["Authorization"] = "Basic " + _unicode(
                    base64.b64encode(
                        httputil.encode_username_password(username, password)
                    )
                )
            if self.request.user_agent:
                self.request.headers["User-Agent"] = self.request.user_agent
            elif self.request.headers.get("User-Agent") is None:
                self.request.headers["User-Agent"] = f"Tornado/{version}"
            if not self.request.allow_nonstandard_methods:
                # Some HTTP methods nearly always have bodies while others
                # almost never do. Fail in this case unless the user has
                # opted out of sanity checks with allow_nonstandard_methods.
                body_expected = self.request.method in ("POST", "PATCH", "PUT")
                body_present = (
                    self.request.body is not None
                    or self.request.body_producer is not None
                )
                if (body_expected and not body_present) or (
                    body_present and not body_expected
                ):
                    raise ValueError(
                        "Body must %sbe None for method %s (unless "
                        "allow_nonstandard_methods is true)"
                        % ("not " if body_expected else "", self.request.method)
                    )
            if self.request.expect_100_continue:
                self.request.headers["Expect"] = "100-continue"
            if self.request.body is not None:
                self.request.headers["Content-Length"] = str(len(self.request.body))
            elif (
                self.request.body_producer is None
                and self.request.allow_nonstandard_methods
                and self.request.method in ("POST", "PUT", "PATCH")
            ):
                # Send an explicit empty body for methods that normally have
                # one, as RFC 9110 section 8.6 recommends.
                self.request.headers["Content-Length"] = "0"
            if (
                self.request.method == "POST"
                and "Content-Type" not in self.request.headers
            ):
                self.request.headers["Content-Type"] = (
                    "application/x-www-form-urlencoded"
                )
            if self._decompress_encodings:
                self.request.headers["Accept-Encoding"] = ", ".join(
                    sorted(self._decompress_encodings)
                )
            req_path = (self.parsed.path or "/") + (
                ("?" + self.parsed.query) if self.parsed.query else ""
            )
            self.connection = self._create_connection(stream)
            start_line = httputil.RequestStartLine(self.request.method, req_path, "")
            # With body_producer the caller may set Content-Length; if it
            # doesn't, the connection chooses the framing (chunked for
            # HTTP/1.1).
            self.connection.write_headers(
                start_line,
                self.request.headers,
                has_body=(
                    self.request.body is not None
                    or self.request.body_producer is not None
                ),
            )
            if self.request.expect_100_continue:
                await self.connection.read_response(self)
            else:
                await self._write_body(True)
        except Exception:
            if not self._handle_exception(*sys.exc_info()):
                raise

    def _get_ssl_options(self, scheme: str) -> None | dict[str, Any] | ssl.SSLContext:
        if scheme == "https":
            client_cert = self.request.client_cert
            client_key = self.request.client_key
            ssl_options = self.request.ssl_options
            if getattr(self.request, "_omit_client_cert", False):
                # After a cross-origin redirect (see finish()). An
                # SSLContext is used as-is: a certificate loaded into it
                # cannot be removed.
                client_cert = client_key = None
                if isinstance(ssl_options, dict):
                    ssl_options = {
                        k: v
                        for k, v in ssl_options.items()
                        if k not in ("certfile", "keyfile")
                    }
            if ssl_options is not None:
                return ssl_options
            # If we are using the defaults, don't construct a
            # new SSLContext.
            if (
                self.request.validate_cert
                and self.request.ca_certs is None
                and client_cert is None
                and client_key is None
            ):
                return _client_ssl_defaults()
            if (
                not self.request.validate_cert
                and client_cert is None
                and client_key is None
            ):
                # ca_certs is irrelevant when we're not validating.
                return _client_ssl_noverify()
            ssl_ctx = ssl.create_default_context(
                ssl.Purpose.SERVER_AUTH, cafile=self.request.ca_certs
            )
            if not self.request.validate_cert:
                ssl_ctx.check_hostname = False
                ssl_ctx.verify_mode = ssl.CERT_NONE
            if client_cert is not None:
                ssl_ctx.load_cert_chain(client_cert, client_key)
            return ssl_ctx
        return None

    def _on_timeout(self, info: str | None = None) -> None:
        """Timeout callback of _HTTPConnection instance.

        Raise a `HTTPTimeoutError` when a timeout occurs.

        :info string key: More detailed timeout information.
        """
        self._timeout = None
        error_message = f"Timeout {info}" if info else "Timeout"
        if self.final_callback is not None:
            self._handle_exception(
                HTTPTimeoutError, HTTPTimeoutError(error_message), None
            )

    def _remove_timeout(self) -> None:
        if self._timeout is not None:
            self.io_loop.remove_timeout(self._timeout)
            self._timeout = None

    def _create_connection(self, stream: IOStream) -> HTTP1Connection:
        stream.set_nodelay(True)
        connection = HTTP1Connection(
            stream,
            True,
            HTTP1ConnectionParameters(
                no_keep_alive=True,
                max_header_size=self.max_header_size,
                max_body_size=self.max_body_size,
                decompress=self._decompress_encodings,
            ),
            self._sockaddr,
        )
        return connection

    async def _write_body(self, start_read: bool) -> None:
        self._body_written = True
        if self.request.body is not None:
            self.connection.write(self.request.body)
        elif self.request.body_producer is not None:
            fut = self.request.body_producer(self.connection.write)
            if fut is not None:
                await fut
        self.connection.finish()
        if start_read:
            try:
                await self.connection.read_response(self)
            except StreamClosedError:
                if not self._handle_exception(*sys.exc_info()):
                    raise

    def _release(self) -> None:
        if self.release_callback is not None:
            release_callback = self.release_callback
            self.release_callback = None  # type: ignore
            release_callback()

    def _run_callback(self, response: HTTPResponse) -> None:
        self._release()
        if self.final_callback is not None:
            final_callback = self.final_callback
            self.final_callback = None  # type: ignore
            self.io_loop.add_callback(final_callback, response)

    def _handle_exception(
        self,
        typ: "Optional[Type[BaseException]]",
        value: BaseException | None,
        tb: TracebackType | None,
    ) -> bool:
        if self.final_callback is not None:
            self._remove_timeout()
            if isinstance(value, StreamClosedError):
                if value.real_error is None:
                    value = HTTPStreamClosedError("Stream closed")
                else:
                    value = value.real_error
            self._run_callback(
                HTTPResponse(
                    self.request,
                    599,
                    error=value,
                    request_time=self.io_loop.time() - self.start_time,
                    start_time=self.start_wall_time,
                )
            )

            if hasattr(self, "stream"):
                # TODO: this may cause a StreamClosedError to be raised
                # by the connection's Future.  Should we cancel the
                # connection more gracefully?
                self.stream.close()
            return True
        else:
            # If our callback has already been called, we are probably
            # catching an exception that is not caused by us but rather
            # some child of our callback. Rather than drop it on the floor,
            # pass it along, unless it's just the stream being closed.
            return isinstance(value, StreamClosedError)

    def on_connection_close(self) -> None:
        if self.final_callback is not None:
            if self.stream.error:
                # This is called from the connection's read loop, which
                # only logs exceptions, so the error must go to
                # _handle_exception instead of being raised.
                error = self.stream.error
                self._handle_exception(type(error), error, error.__traceback__)
                return
            try:
                raise HTTPStreamClosedError("Connection closed")
            except HTTPStreamClosedError:
                self._handle_exception(*sys.exc_info())

    async def headers_received(
        self,
        first_line: httputil.ResponseStartLine | httputil.RequestStartLine,
        headers: httputil.HTTPHeaders,
    ) -> None:
        assert isinstance(first_line, httputil.ResponseStartLine)
        if self.request.expect_100_continue and first_line.code == 100:
            # A server may send several 1xx responses (RFC 9110 section 15.2),
            # including more than one 100 Continue. Only the first one
            # releases the body; writing it again would send a second copy
            # of the body (and a second chunked terminator).
            if not self._body_written:
                await self._write_body(False)
            return
        self.code = first_line.code
        self.reason = first_line.reason
        self.headers = headers

        if self._should_follow_redirect():
            return

        if self.request.header_callback is not None:
            # Reassemble the start line.
            self.request.header_callback("%s %s %s\r\n" % first_line)
            for k, v in self.headers.get_all():
                self.request.header_callback(f"{k}: {v}\r\n")
            self.request.header_callback("\r\n")

    def _should_follow_redirect(self) -> bool:
        if self.request.follow_redirects:
            assert self.request.max_redirects is not None
            return (
                self.code in (301, 302, 303, 307, 308)
                and self.request.max_redirects > 0
                and self.headers is not None
                and self.headers.get("Location") is not None
            )
        return False

    def finish(self) -> None:
        assert self.code is not None
        data = bytes(self.chunks)
        self._remove_timeout()
        original_request = getattr(self.request, "original_request", self.request)
        if self._should_follow_redirect():
            assert isinstance(self.request, _RequestProxy)
            assert self.headers is not None
            new_request = copy.copy(self.request.request)
            # Header values are decoded as latin1; recover the original bytes.
            # Like browsers, interpret them as UTF-8 and reject the redirect
            # if they are not. Spaces are encoded rather than rejected, as
            # browsers and curl do for redirects. The result is converted to
            # an ASCII URL (with an IDNA hostname) as in run().
            try:
                location = (
                    self.headers["Location"]
                    .encode("latin1")
                    .decode("utf-8")
                    .replace(" ", "%20")
                )
                new_request.url = httputil._url_to_ascii(
                    urllib.parse.urljoin(self.request.url, location)
                )
                parsed_new_url = urllib.parse.urlsplit(new_request.url)
            except ValueError as e:
                # Includes UnicodeDecodeError, invalid IDN hostnames, and URLs
                # that urllib can't parse (such as "//x["). This is called from
                # the connection's read loop, which only logs exceptions, so
                # the error must go to _handle_exception.
                self._handle_exception(type(e), e, e.__traceback__)
                return
            new_request.headers = self.request.headers.copy()
            # Compare the ASCII forms, so that an IDN hostname written in
            # Unicode in one URL and with IDNA in the other is the same host.
            # The original URL was already converted successfully in run().
            parsed_orig_url = urllib.parse.urlsplit(
                httputil._url_to_ascii(original_request.url)
            )
            if (
                parsed_orig_url.scheme != parsed_new_url.scheme
                or parsed_orig_url.netloc != parsed_new_url.netloc
            ):
                # Cross-origin redirect: strip auth headers.
                # Note that while there is no formal specification of headers that should be
                # stripped here, libcurl strips the Authorization and Cookie headers, so we
                # do the same.
                # Reference:
                # https://github.com/curl/curl/blob/01d8191b25a05e8fa91553a6c0d48acb99907d26/lib/http.c#L1827-L1828
                #
                # Note that checking for cross-origin redirects is a crude heuristic. It is both
                # too weak (e.g. cookies that have a path attribute may need to be stripped even on
                # same-origin redirects) and too strong (e.g. cookies may be kept on cross-host
                # redirects within the same domain). However, we cannot know the full details of
                # the cookie policy at this layer, so we use the same heuristic as libcurl.
                # Applications that need more control over behavior on redirects can set
                # follow_redirects=False and handle 3xx responses themselves.
                new_request.auth_username = None
                new_request.auth_password = None
                # Don't present a TLS client certificate to the new origin.
                # This is checked in _get_ssl_options instead of clearing
                # client_cert here, so that it also covers certificates set
                # in the client's defaults. Like the cleared fields above,
                # it stays in effect for the rest of the redirect chain.
                new_request._omit_client_cert = True  # type: ignore
                if "@" in parsed_new_url.netloc:
                    # Strip the userinfo. This keeps the rest of the netloc
                    # as it was (unlike rebuilding it from the hostname and
                    # port, which would drop an IPv6 address's brackets).
                    # The port is checked when the new request starts.
                    new_netloc = parsed_new_url.netloc.rpartition("@")[2]
                    parsed_new_url = parsed_new_url._replace(netloc=new_netloc)
                new_request.url = urllib.parse.urlunsplit(parsed_new_url)
                for h in ["Authorization", "Cookie"]:
                    # The Proxy-Authorization header is not cleared on redirects.
                    # simple_httpclient does not currently support proxies, but if it
                    # did, it would use the same proxy configuration for the redirected
                    # request (same as libcurl does, as noted above).
                    try:
                        del new_request.headers[h]
                    except KeyError:
                        pass
            assert self.request.max_redirects is not None
            new_request.max_redirects = self.request.max_redirects - 1
            del new_request.headers["Host"]
            # https://tools.ietf.org/html/rfc7231#section-6.4
            #
            # The original HTTP spec said that after a 301 or 302
            # redirect, the request method should be preserved.
            # However, browsers implemented this by changing the
            # method to GET, and the behavior stuck. 303 redirects
            # always specified this POST-to-GET behavior, arguably
            # for *all* methods, but libcurl < 7.70 only does this
            # for POST, while libcurl >= 7.70 does it for other methods.
            if (self.code == 303 and self.request.method != "HEAD") or (
                self.code in (301, 302) and self.request.method == "POST"
            ):
                new_request.method = "GET"
                new_request.body = None  # type: ignore
                # Drop the body in every form: a body_producer would
                # otherwise be called again, and the Expect header
                # would ask for a body that is no longer sent.
                new_request.body_producer = None
                new_request.expect_100_continue = False
                for h in [
                    "Content-Length",
                    "Content-Type",
                    "Content-Encoding",
                    "Transfer-Encoding",
                    "Expect",
                ]:
                    try:
                        del new_request.headers[h]
                    except KeyError:
                        pass
            new_request.original_request = original_request  # type: ignore
            assert self.final_callback is not None
            final_callback = self.final_callback
            self.final_callback = None  # type: ignore
            self._release()
            assert self.client is not None
            request_proxy = _RequestProxy(new_request, self.client.defaults)
            # Pass the original start time so that a redirect does not
            # restart the request_timeout.
            self.client.fetch_impl(
                cast(HTTPRequest, request_proxy),
                final_callback,
                queue_start_time=self._queue_start_time,
            )
            self._on_end_request()
            return
        if self.request.streaming_callback:
            buffer = BytesIO()
        else:
            buffer = BytesIO(data)  # TODO: don't require one big string?
        response = HTTPResponse(
            original_request,
            self.code,
            reason=getattr(self, "reason", None),
            headers=self.headers,
            request_time=self.io_loop.time() - self.start_time,
            start_time=self.start_wall_time,
            buffer=buffer,
            effective_url=self.request.url,
        )
        self._run_callback(response)
        self._on_end_request()

    def _on_end_request(self) -> None:
        self.stream.close()

    def data_received(self, chunk: bytes) -> Awaitable[None] | None:
        if self._should_follow_redirect():
            # We're going to follow a redirect so just discard the body.
            return None
        if self.request.streaming_callback is not None:
            return self.request.streaming_callback(chunk)
        else:
            self.chunks += chunk
            return None


if __name__ == "__main__":
    AsyncHTTPClient.configure(SimpleAsyncHTTPClient)
    main()
