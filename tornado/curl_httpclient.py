#
# Copyright 2009 Facebook
#
# Licensed under the Apache License, Version 2.0 (the "License"); you may
# not use this file except in compliance with the License. You may obtain
# a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
# WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
# License for the specific language governing permissions and limitations
# under the License.

"""Non-blocking HTTP client implementation using pycurl."""

import collections
import functools
import inspect
import logging
import re
import threading
import time
from collections.abc import Callable
from io import BytesIO
from typing import Any

import pycurl

from tornado import gen, httputil, ioloop
from tornado.escape import native_str, utf8
from tornado.httpclient import (
    AsyncHTTPClient,
    HTTPError,
    HTTPRequest,
    HTTPResponse,
    main,
)
from tornado.log import app_log

curl_log = logging.getLogger("tornado.curl_httpclient")

CR_OR_LF_RE = re.compile(b"\r|\n")

# The content-codings libcurl can decode, keyed by the name of the library
# that implements each one as it appears in pycurl.version.
_CURL_ENCODING_LIBRARIES = {
    "gzip": "zlib",
    "deflate": "zlib",
    "br": "brotli",
    "zstd": "zstd",
}
_CURL_SUPPORTED_ENCODINGS = frozenset(
    encoding
    for encoding, library in _CURL_ENCODING_LIBRARIES.items()
    if re.search(r"(^|\s)%s/" % library, pycurl.version)
)


class _CurlStreamingBuffer:
    """Delivers response body chunks from libcurl to a ``streaming_callback``.

    libcurl runs its write callback from inside
    ``curl_multi_socket_action``, where it is not safe to run application
    code (which may reenter this client, or raise exceptions that libcurl
    would turn into transfer errors). Chunks are therefore queued here and
    delivered later from the `.IOLoop`.

    Queuing alone would let the amount of buffered data grow with whatever
    the server chooses to send, which is a problem when
    ``decompress_response`` is in use: a "decompression bomb" lets a server
    turn a few kilobytes on the wire into gigabytes of decompressed data,
    all of which would pile up in the `.IOLoop`'s callback queue before any
    of it reached the application. To bound this, the transfer is paused
    once more than `max_buffer_size` bytes are waiting, and resumed after
    the callback has consumed them.
    """

    # Pause the transfer while at least this many bytes are waiting to be
    # delivered. This bounds our own queue only: a paused libcurl still
    # finishes decoding the socket read it already has (there is no way to
    # tell its decoder to stop) and buffers the result internally, so the
    # real high-water mark is one read's worth of expansion -- roughly 16MB
    # for gzip at libcurl's default CURLOPT_BUFFERSIZE. libcurl limits that
    # buffer to 64MB and fails the transfer with CURLE_TOO_LARGE past it,
    # which a codec with a higher ratio than deflate's (brotli, say) will
    # reach. That is libcurl's call to make; we just avoid holding a copy.
    max_buffer_size = 1024 * 1024

    def __init__(
        self,
        client: "CurlAsyncHTTPClient",
        curl: pycurl.Curl,
        callback: Callable[[bytes], Any],
    ) -> None:
        self.client = client
        self.io_loop = client.io_loop
        # Set to None in finish(); the handle may be reused after that.
        self.curl: pycurl.Curl | None = curl
        self.callback = callback
        self.chunks: collections.deque[bytes] = collections.deque()
        self.size = 0
        self.total = 0
        self.body_too_large = False
        self.paused = False
        self.flush_scheduled = False

    def write(self, chunk: bytes) -> int:
        """libcurl ``WRITEFUNCTION`` callback."""
        if self.total + len(chunk) > self.client.max_body_size:
            # max_body_size applies here as well as to a buffered response:
            # it is a safeguard for applications that do not impose a limit
            # of their own on what they do with the chunks. Writing less
            # than we were given makes libcurl fail the transfer.
            self.body_too_large = True
            return 0
        if self.size >= self.max_buffer_size:
            # Tell libcurl to stop reading from the socket until flush()
            # resumes it. This chunk is not consumed here: libcurl holds
            # on to it and passes it to us again when we unpause.
            self.paused = True
            return pycurl.WRITEFUNC_PAUSE
        self.chunks.append(chunk)
        self.size += len(chunk)
        self.total += len(chunk)
        self._schedule_flush()
        return len(chunk)

    def _schedule_flush(self) -> None:
        if not self.flush_scheduled:
            self.flush_scheduled = True
            self.io_loop.add_callback(self.flush)

    def flush(self) -> None:
        """Pass everything we have buffered to the ``streaming_callback``."""
        self.flush_scheduled = False
        try:
            while self.chunks:
                chunk = self.chunks.popleft()
                self.size -= len(chunk)
                self.callback(chunk)
        finally:
            if self.chunks:
                # The callback raised; deliver the rest (and unpause) later.
                self._schedule_flush()
            elif self.paused:
                self.paused = False
                if self.curl is not None:
                    try:
                        # Note that this may call write() again
                        # (synchronously) with data libcurl buffered while
                        # paused, so it must come after our own buffer has
                        # been drained.
                        self.curl.pause(pycurl.PAUSE_CONT)
                    except pycurl.error:
                        # The transfer failed while it was paused (libcurl
                        # reports the pending error here). Nothing to do:
                        # _finish will pass the error to the callback.
                        pass
                    else:
                        # Ask for a socket_action so the unpaused transfer
                        # makes progress. libcurl has notified us of this
                        # itself (through the timer callback) since 7.69,
                        # which is below the version we require, so this is
                        # redundant there and costs one timeout per
                        # max_buffer_size of body. But without it a libcurl
                        # older than that stalls until unrelated socket
                        # activity happens to wake the transfer, and a
                        # streaming fetch that used to work would hang.
                        self.client._set_timeout(0)

    def finish(self) -> None:
        """Deliver any remaining data at the end of the request.

        The curl handle may be reset and reused after this, so we must not
        touch it again.
        """
        self.curl = None
        self.paused = False
        self.flush()


class CurlAsyncHTTPClient(AsyncHTTPClient):
    def initialize(  # type: ignore
        self,
        max_clients: int = 10,
        defaults: dict[str, Any] | None = None,
        max_body_size: int = 104857600,
    ) -> None:
        super().initialize(defaults=defaults)
        self.max_body_size = max_body_size
        self._multi = pycurl.CurlMulti()
        self._multi.setopt(pycurl.M_TIMERFUNCTION, self._set_timeout)
        self._multi.setopt(pycurl.M_SOCKETFUNCTION, self._handle_socket)
        self._curls = [self._curl_create() for i in range(max_clients)]
        self._free_list = self._curls[:]
        self._requests: collections.deque[
            tuple[HTTPRequest, Callable[[HTTPResponse], None], float]
        ] = collections.deque()
        self._fds: dict[int, int] = {}
        self._timeout: object | None = None

        # Work around a bug in libcurl 7.29.0: Some fields in the curl
        # multi object are initialized lazily, and its destructor will
        # segfault if it is destroyed without having been used.  Add
        # and remove a dummy handle to make sure everything is
        # initialized.
        dummy_curl_handle = pycurl.Curl()
        self._multi.add_handle(dummy_curl_handle)
        self._multi.remove_handle(dummy_curl_handle)

    def close(self) -> None:
        if self._timeout is not None:
            self.io_loop.remove_timeout(self._timeout)
        for curl in self._curls:
            curl.close()
        self._multi.close()
        super().close()

        # Set below properties to None to reduce the reference count of current
        # instance, because those properties hold some methods of current
        # instance that will case circular reference.
        self._multi = None  # type: ignore

    def fetch_impl(
        self, request: HTTPRequest, callback: Callable[[HTTPResponse], None]
    ) -> None:
        self._requests.append((request, callback, self.io_loop.time()))
        self._process_queue()
        self._set_timeout(0)

    def _handle_socket(
        self, event: int, fd: int, multi: pycurl.CurlMulti, data: Any | None
    ) -> None:
        """Called by libcurl when it wants to change the file descriptors
        it cares about.
        """
        event_map = {
            pycurl.POLL_NONE: ioloop.IOLoop.NONE,
            pycurl.POLL_IN: ioloop.IOLoop.READ,
            pycurl.POLL_OUT: ioloop.IOLoop.WRITE,
            pycurl.POLL_INOUT: ioloop.IOLoop.READ | ioloop.IOLoop.WRITE,
        }
        if event == pycurl.POLL_REMOVE:
            if fd in self._fds:
                self.io_loop.remove_handler(fd)
                del self._fds[fd]
        else:
            ioloop_event = event_map[event]
            # libcurl sometimes closes a socket and then opens a new
            # one using the same FD without giving us a POLL_NONE in
            # between.  This is a problem with the epoll IOLoop,
            # because the kernel can tell when a socket is closed and
            # removes it from the epoll automatically, causing future
            # update_handler calls to fail.  Since we can't tell when
            # this has happened, always use remove and re-add
            # instead of update.
            if fd in self._fds:
                self.io_loop.remove_handler(fd)
            self.io_loop.add_handler(fd, self._handle_events, ioloop_event)
            self._fds[fd] = ioloop_event

    def _set_timeout(self, msecs: int) -> None:
        """Called by libcurl to schedule a timeout."""
        if self._timeout is not None:
            self.io_loop.remove_timeout(self._timeout)
        self._timeout = self.io_loop.add_timeout(
            self.io_loop.time() + msecs / 1000.0, self._handle_timeout
        )

    def _handle_events(self, fd: int, events: int) -> None:
        """Called by IOLoop when there is activity on one of our
        file descriptors.
        """
        action = 0
        if events & ioloop.IOLoop.READ:
            action |= pycurl.CSELECT_IN
        if events & ioloop.IOLoop.WRITE:
            action |= pycurl.CSELECT_OUT
        while True:
            try:
                ret, num_handles = self._multi.socket_action(fd, action)
            except pycurl.error as e:
                if isinstance(e.args[0], int):
                    ret = e.args[0]
            if ret != pycurl.E_CALL_MULTI_PERFORM:
                break
        self._finish_pending_requests()

    def _handle_timeout(self) -> None:
        """Called by IOLoop when the requested timeout has passed."""
        self._timeout = None
        while True:
            try:
                ret, num_handles = self._multi.socket_action(pycurl.SOCKET_TIMEOUT, 0)
            except pycurl.error as e:
                if isinstance(e.args[0], int):
                    ret = e.args[0]
            if ret != pycurl.E_CALL_MULTI_PERFORM:
                break
        self._finish_pending_requests()

        # In theory, we shouldn't have to do this because curl will
        # call _set_timeout whenever the timeout changes.  However,
        # sometimes after _handle_timeout we will need to reschedule
        # immediately even though nothing has changed from curl's
        # perspective.  This is because when socket_action is
        # called with SOCKET_TIMEOUT, libcurl decides internally which
        # timeouts need to be processed by using a monotonic clock
        # (where available) while tornado uses python's time.time()
        # to decide when timeouts have occurred.  When those clocks
        # disagree on elapsed time (as they will whenever there is an
        # NTP adjustment), tornado might call _handle_timeout before
        # libcurl is ready.  After each timeout, resync the scheduled
        # timeout with libcurl's current state.
        new_timeout = self._multi.timeout()
        if new_timeout >= 0:
            self._set_timeout(new_timeout)

    def _finish_pending_requests(self) -> None:
        """Process any requests that were completed by the last
        call to multi.socket_action.
        """
        while True:
            num_q, ok_list, err_list = self._multi.info_read()
            for curl in ok_list:
                self._finish(curl)
            for curl, errnum, errmsg in err_list:
                self._finish(curl, errnum, errmsg)
            if num_q == 0:
                break
        self._process_queue()

    def _process_queue(self) -> None:
        while True:
            started = 0
            while self._free_list and self._requests:
                started += 1
                curl = self._free_list.pop()
                request, callback, queue_start_time = self._requests.popleft()
                # TODO: Don't smuggle extra data on an attribute of the Curl object.
                curl.info = {  # type: ignore
                    "headers": httputil.HTTPHeaders(),
                    "buffer": BytesIO(),
                    "streaming_buffer": None,
                    "body_too_large": False,
                    "unexpected_encoding": None,
                    "invalid_header": None,
                    "header_state": "start",
                    "request": request,
                    "callback": callback,
                    "queue_start_time": queue_start_time,
                    "curl_start_time": time.time(),
                    "curl_start_ioloop_time": self.io_loop.current().time(),
                }
                try:
                    self._curl_setup_request(
                        curl,
                        request,
                        curl.info["buffer"],  # type: ignore
                        curl.info["headers"],  # type: ignore
                    )
                except Exception as e:
                    # If there was an error in setup, pass it on
                    # to the callback. Note that allowing the
                    # error to escape here will appear to work
                    # most of the time since we are still in the
                    # caller's original stack frame, but when
                    # _process_queue() is called from
                    # _finish_pending_requests the exceptions have
                    # nowhere to go.
                    curl.reset()
                    self._free_list.append(curl)
                    callback(HTTPResponse(request=request, code=599, error=e))
                else:
                    self._multi.add_handle(curl)

            if not started:
                break

    def _finish(
        self,
        curl: pycurl.Curl,
        curl_error: int | None = None,
        curl_message: str | None = None,
    ) -> None:
        info = curl.info  # type: ignore
        curl.info = None  # type: ignore
        self._multi.remove_handle(curl)
        streaming_buffer = info["streaming_buffer"]
        body_too_large = info["body_too_large"]
        if streaming_buffer is not None:
            body_too_large = body_too_large or streaming_buffer.body_too_large
            # Make sure everything that was received reaches the
            # streaming_callback before the final response.
            try:
                streaming_buffer.finish()
            except Exception:
                self.handle_callback_exception(info["request"].streaming_callback)
        buffer = info["buffer"]
        if curl_error:
            assert curl_message is not None
            if body_too_large:
                curl_message = "body exceeded max_body_size of %d bytes" % (
                    self.max_body_size,
                )
            elif info["unexpected_encoding"] is not None:
                curl_message = (
                    "Content-Encoding %r not enabled by decompress_response"
                    % (info["unexpected_encoding"],)
                )
            elif info["invalid_header"] is not None:
                curl_message = "invalid response header: %s" % (info["invalid_header"],)
            error: CurlError | None = CurlError(curl_error, curl_message)
            assert error is not None
            code = error.code
            effective_url = None
            buffer.close()
            buffer = None
        else:
            error = None
            code = curl.getinfo(pycurl.HTTP_CODE)
            effective_url = curl.getinfo(pycurl.EFFECTIVE_URL)
            buffer.seek(0)
        # the various curl timings are documented at
        # http://curl.haxx.se/libcurl/c/curl_easy_getinfo.html
        time_info = dict(
            queue=info["curl_start_ioloop_time"] - info["queue_start_time"],
            namelookup=curl.getinfo(pycurl.NAMELOOKUP_TIME),
            connect=curl.getinfo(pycurl.CONNECT_TIME),
            appconnect=curl.getinfo(pycurl.APPCONNECT_TIME),
            pretransfer=curl.getinfo(pycurl.PRETRANSFER_TIME),
            starttransfer=curl.getinfo(pycurl.STARTTRANSFER_TIME),
            total=curl.getinfo(pycurl.TOTAL_TIME),
            redirect=curl.getinfo(pycurl.REDIRECT_TIME),
        )
        try:
            info["callback"](
                HTTPResponse(
                    request=info["request"],
                    code=code,
                    headers=info["headers"],
                    buffer=buffer,
                    effective_url=effective_url,
                    error=error,
                    reason=info["headers"].get("X-Http-Reason", None),
                    request_time=self.io_loop.time() - info["curl_start_ioloop_time"],
                    start_time=info["curl_start_time"],
                    time_info=time_info,
                )
            )
        except Exception:
            self.handle_callback_exception(info["callback"])
        curl.reset()
        self._free_list.append(curl)

    def handle_callback_exception(self, callback: Any) -> None:
        app_log.error("Exception in callback %r", callback, exc_info=True)

    def _curl_create(self) -> pycurl.Curl:
        return pycurl.Curl()

    def _curl_setup_request(
        self,
        curl: pycurl.Curl,
        request: HTTPRequest,
        buffer: BytesIO,
        headers: httputil.HTTPHeaders,
    ) -> None:
        if curl_log.isEnabledFor(logging.DEBUG):
            curl.setopt(pycurl.VERBOSE, 1)
            curl.setopt(pycurl.DEBUGFUNCTION, self._curl_debug)
        curl.setopt(pycurl.PROTOCOLS, pycurl.PROTO_HTTP | pycurl.PROTO_HTTPS)
        curl.setopt(pycurl.REDIR_PROTOCOLS, pycurl.PROTO_HTTP | pycurl.PROTO_HTTPS)

        # libcurl only accepts ASCII URLs (and only converts IDN hostnames when
        # it is built with IDN support), so do the conversion ourselves.
        curl.setopt(pycurl.URL, httputil._url_to_ascii(native_str(request.url)))

        # libcurl's magic "Expect: 100-continue" behavior causes delays
        # with servers that don't support it (which include, among others,
        # Google's OpenID endpoint).  Additionally, this behavior has
        # a bug in conjunction with the curl_multi_socket_action API
        # (https://sourceforge.net/tracker/?func=detail&atid=100976&aid=3039744&group_id=976),
        # which increases the delays.  It's more trouble than it's worth,
        # so just turn off the feature (yes, setting Expect: to an empty
        # value is the official way to disable this) unless the caller asked
        # for it.
        if request.expect_100_continue:
            request.headers["Expect"] = "100-continue"
        elif "Expect" not in request.headers:
            request.headers["Expect"] = ""

        # libcurl adds Pragma: no-cache by default; disable that too
        if "Pragma" not in request.headers:
            request.headers["Pragma"] = ""

        encoded_headers = [
            b"%s: %s"
            % (native_str(k).encode("ASCII"), native_str(v).encode("ISO8859-1"))
            for k, v in request.headers.get_all()
        ]
        for line in encoded_headers:
            if CR_OR_LF_RE.search(line):
                raise ValueError("Illegal characters in header (CR or LF): %r" % line)
        curl.setopt(pycurl.HTTPHEADER, encoded_headers)

        decompress_encodings = httputil._decompress_encodings(
            request.decompress_response,
            {"gzip", "deflate"},
            _CURL_SUPPORTED_ENCODINGS,
        )
        curl.setopt(
            pycurl.HEADERFUNCTION,
            functools.partial(
                self._curl_header_callback,
                headers,
                request.header_callback,
                decompress_encodings,
                curl.info,  # type: ignore
            ),
        )
        write_function: Callable[[bytes], int]
        if request.streaming_callback:

            if gen.is_coroutine_function(
                request.streaming_callback
            ) or inspect.iscoroutinefunction(request.streaming_callback):
                raise TypeError(
                    "'CurlAsyncHTTPClient' does not support async streaming_callbacks."
                )

            streaming_buffer = _CurlStreamingBuffer(
                self, curl, request.streaming_callback
            )
            curl.info["streaming_buffer"] = streaming_buffer  # type: ignore
            write_function = streaming_buffer.write
        else:
            # Count the buffered body against max_body_size, as
            # _CurlStreamingBuffer does for the streaming case. Here the
            # whole body is held in memory, so a response that decompresses
            # past the limit cannot be retrieved at all -- only refused
            # before it exhausts memory. libcurl's CURLOPT_MAXFILESIZE is
            # no help: outside of very recent versions it is measured
            # against the compressed size, which a bomb keeps small.
            def write_function(chunk: bytes) -> int:
                if buffer.tell() + len(chunk) > self.max_body_size:
                    curl.info["body_too_large"] = True  # type: ignore
                    # Writing less than we were given makes libcurl fail
                    # the transfer with CURLE_WRITE_ERROR; _finish uses the
                    # flag above to replace its message with ours.
                    return 0
                return buffer.write(chunk)

        curl.setopt(pycurl.WRITEFUNCTION, write_function)
        curl.setopt(pycurl.FOLLOWLOCATION, request.follow_redirects)
        curl.setopt(pycurl.MAXREDIRS, request.max_redirects)
        assert request.connect_timeout is not None
        curl.setopt(pycurl.CONNECTTIMEOUT_MS, int(1000 * request.connect_timeout))
        assert request.request_timeout is not None
        curl.setopt(pycurl.TIMEOUT_MS, int(1000 * request.request_timeout))
        if request.user_agent:
            curl.setopt(pycurl.USERAGENT, native_str(request.user_agent))
        else:
            curl.setopt(pycurl.USERAGENT, "Mozilla/5.0 (compatible; pycurl)")
        if request.network_interface:
            curl.setopt(pycurl.INTERFACE, request.network_interface)
        if decompress_encodings:
            curl.setopt(pycurl.ENCODING, ",".join(sorted(decompress_encodings)))
        else:
            # With no ENCODING, libcurl ignores Content-Encoding entirely.
            curl.setopt(pycurl.ENCODING, None)
        if request.proxy_host and request.proxy_port:
            curl.setopt(pycurl.PROXY, request.proxy_host)
            curl.setopt(pycurl.PROXYPORT, request.proxy_port)
            if request.proxy_username:
                assert request.proxy_password is not None
                credentials = httputil.encode_username_password(
                    request.proxy_username, request.proxy_password
                )
                curl.setopt(pycurl.PROXYUSERPWD, credentials)

            if request.proxy_auth_mode is None or request.proxy_auth_mode == "basic":
                curl.setopt(pycurl.PROXYAUTH, pycurl.HTTPAUTH_BASIC)
            elif request.proxy_auth_mode == "digest":
                curl.setopt(pycurl.PROXYAUTH, pycurl.HTTPAUTH_DIGEST)
            else:
                raise ValueError(
                    "Unsupported proxy_auth_mode %s" % request.proxy_auth_mode
                )
        else:
            try:
                curl.unsetopt(pycurl.PROXY)
            except TypeError:  # not supported, disable proxy
                curl.setopt(pycurl.PROXY, "")
            curl.unsetopt(pycurl.PROXYUSERPWD)
        if request.validate_cert:
            curl.setopt(pycurl.SSL_VERIFYPEER, 1)
            curl.setopt(pycurl.SSL_VERIFYHOST, 2)
        else:
            curl.setopt(pycurl.SSL_VERIFYPEER, 0)
            curl.setopt(pycurl.SSL_VERIFYHOST, 0)
        if request.ca_certs is not None:
            curl.setopt(pycurl.CAINFO, request.ca_certs)
        else:
            # There is no way to restore pycurl.CAINFO to its default value
            # (Using unsetopt makes it reject all certificates).
            # I don't see any way to read the default value from python so it
            # can be restored later.  We'll have to just leave CAINFO untouched
            # if no ca_certs file was specified, and require that if any
            # request uses a custom ca_certs file, they all must.
            pass

        if request.allow_ipv6 is False:
            # Curl behaves reasonably when DNS resolution gives an ipv6 address
            # that we can't reach, so allow ipv6 unless the user asks to disable.
            curl.setopt(pycurl.IPRESOLVE, pycurl.IPRESOLVE_V4)
        else:
            curl.setopt(pycurl.IPRESOLVE, pycurl.IPRESOLVE_WHATEVER)

        # Set the request method through curl's irritating interface which makes
        # up names for almost every single method
        curl_options = {
            "GET": pycurl.HTTPGET,
            "POST": pycurl.POST,
            "PUT": pycurl.UPLOAD,
            "HEAD": pycurl.NOBODY,
        }
        custom_methods = {"DELETE", "OPTIONS", "PATCH"}
        for o in curl_options.values():
            curl.setopt(o, False)
        if request.method in curl_options:
            curl.unsetopt(pycurl.CUSTOMREQUEST)
            curl.setopt(curl_options[request.method], True)
        elif request.allow_nonstandard_methods or request.method in custom_methods:
            curl.setopt(pycurl.CUSTOMREQUEST, request.method)
        else:
            raise KeyError("unknown method " + request.method)

        body_expected = request.method in ("POST", "PATCH", "PUT")
        body_present = request.body is not None
        if not request.allow_nonstandard_methods:
            # Some HTTP methods nearly always have bodies while others
            # almost never do. Fail in this case unless the user has
            # opted out of sanity checks with allow_nonstandard_methods.
            if (body_expected and not body_present) or (
                body_present and not body_expected
            ):
                raise ValueError(
                    "Body must %sbe None for method %s (unless "
                    "allow_nonstandard_methods is true)"
                    % ("not " if body_expected else "", request.method)
                )

        if body_expected or body_present:
            if request.method == "GET":
                # Even with `allow_nonstandard_methods` we disallow
                # GET with a body (because libcurl doesn't allow it
                # unless we use CUSTOMREQUEST). While the spec doesn't
                # forbid clients from sending a body, it arguably
                # disallows the server from doing anything with them.
                raise ValueError("Body must be None for GET request")
            request_buffer = BytesIO(utf8(request.body or ""))

            def seek(offset: int, origin: int) -> int:
                request_buffer.seek(offset, origin)
                return pycurl.SEEKFUNC_OK

            curl.setopt(pycurl.READFUNCTION, request_buffer.read)
            curl.setopt(pycurl.SEEKFUNCTION, seek)
            if request.method == "POST":
                curl.setopt(pycurl.POSTFIELDSIZE, len(request.body or ""))
            else:
                curl.setopt(pycurl.UPLOAD, True)
                curl.setopt(pycurl.INFILESIZE, len(request.body or ""))

        if request.auth_username is not None:
            assert request.auth_password is not None
            if request.auth_mode is None or request.auth_mode == "basic":
                curl.setopt(pycurl.HTTPAUTH, pycurl.HTTPAUTH_BASIC)
            elif request.auth_mode == "digest":
                curl.setopt(pycurl.HTTPAUTH, pycurl.HTTPAUTH_DIGEST)
            else:
                raise ValueError("Unsupported auth_mode %s" % request.auth_mode)

            userpwd = httputil.encode_username_password(
                request.auth_username, request.auth_password
            )
            curl.setopt(pycurl.USERPWD, userpwd)
            curl_log.debug(
                "%s %s (username: %r)",
                request.method,
                request.url,
                request.auth_username,
            )
        else:
            curl.unsetopt(pycurl.USERPWD)
            curl_log.debug("%s %s", request.method, request.url)

        if request.client_cert is not None:
            curl.setopt(pycurl.SSLCERT, request.client_cert)

        if request.client_key is not None:
            curl.setopt(pycurl.SSLKEY, request.client_key)

        if request.ssl_options is not None:
            raise ValueError("ssl_options not supported in curl_httpclient")

        if threading.active_count() > 1:
            # libcurl/pycurl is not thread-safe by default.  When multiple threads
            # are used, signals should be disabled.  This has the side effect
            # of disabling DNS timeouts in some environments (when libcurl is
            # not linked against ares), so we don't do it when there is only one
            # thread.  Applications that use many short-lived threads may need
            # to set NOSIGNAL manually in a prepare_curl_callback since
            # there may not be any other threads running at the time we call
            # threading.activeCount.
            curl.setopt(pycurl.NOSIGNAL, 1)
        if request.prepare_curl_callback is not None:
            request.prepare_curl_callback(curl)

    def _curl_header_callback(
        self,
        headers: httputil.HTTPHeaders,
        header_callback: Callable[[str], None] | None,
        decompress_encodings: frozenset[str],
        info: dict[str, Any],
        header_line_bytes: bytes,
    ) -> int | None:
        # Note that libcurl calls this once per *line*, not once per header
        # block as Tornado's own parsers do, so anything done here on every
        # call that looks at the headers collected so far is quadratic.
        #
        # One transfer can deliver several header blocks: 1xx responses,
        # a CONNECT proxy's response, and every response in a redirect or
        # authentication retry that libcurl follows itself. Each starts
        # with a status line and ends with a blank line. Trailers come after
        # the blank line and the body, with no blank line of their own, so
        # after a blank line the next line is either a trailer or the status
        # line of another response. info["header_state"] is:
        #
        # * "start": nothing yet; the line must be a status line.
        # * "headers": inside a header block.
        # * "after_block": after a blank line; a status line or a trailer.
        header_line = native_str(header_line_bytes.decode("latin1"))
        if header_callback is not None:
            self.io_loop.add_callback(header_callback, header_line)
        # libcurl ends a header block at a line that starts with CR or LF,
        # and starts the body right after it. Older versions of libcurl
        # also pass on a line of only spaces or tabs (an obs-fold
        # continuation) rather than joining it to the line before; that is
        # not the end of a block.
        end_of_block = header_line_bytes[:1] in (b"\r", b"\n")
        # header_line as returned by curl includes the end-of-line characters.
        header_line = "" if end_of_block else header_line.rstrip()
        if not header_line and not end_of_block:
            return None
        state = info["header_state"]
        if state != "headers" and header_line.startswith("HTTP/"):
            # A new response. A line starting with "HTTP/" inside a block
            # (libcurl accepts "HTTP/x: y" as a header line) is parsed as a
            # header below, which rejects it.
            info["header_state"] = "headers"
            headers.clear()
            try:
                _version, _code, reason = httputil.parse_response_start_line(
                    header_line
                )
                header_line = "X-Http-Reason: %s" % reason
            except httputil.HTTPInputError:
                # Some status lines from libcurl don't match (an HTTP/2
                # status line has no reason phrase).
                return None
        elif state == "start":
            info["invalid_header"] = "response did not start with a status line"
            return 0
        if not header_line:
            # The blank line ends a header block, and libcurl delivers it
            # before any of that response's body. Check the encodings here,
            # once per block. Do this in "after_block" too: libcurl can start
            # a block with a line we don't recognize as a status line (an
            # application's CURLOPT_HTTP200ALIASES).
            info["header_state"] = "after_block"
            if not self._check_encodings(headers, decompress_encodings, info):
                # Returning anything but the length of the line (or None)
                # makes libcurl fail the transfer.
                return 0
            return None
        try:
            headers.parse_line(header_line)
        except httputil.HTTPInputError as e:
            # Refuse the response instead of letting the exception escape
            # into pycurl, which prints it and fails with a generic error.
            info["invalid_header"] = str(e)
            return 0
        return None

    @staticmethod
    def _check_encodings(
        headers: httputil.HTTPHeaders,
        decompress_encodings: frozenset[str],
        info: dict[str, Any],
    ) -> bool:
        if decompress_encodings and "Content-Encoding" in headers:
            # Once decoding is enabled at all, libcurl decodes whichever
            # encoding the response names, whether or not we asked for it.
            # Refuse the response before any of its body reaches a decoder
            # we did not choose to expose.
            allowed = decompress_encodings | {"", "identity"}
            for encoding in headers["Content-Encoding"].split(","):
                encoding = encoding.strip().lower()
                if encoding not in allowed:
                    info["unexpected_encoding"] = encoding
                    return False
        return True

    def _curl_debug(self, debug_type: int, debug_msg: bytes) -> None:
        debug_types = ("I", "<", ">", "<", ">")
        if debug_type in (0, 1, 2):
            try:
                message = native_str(debug_msg)
            except UnicodeDecodeError:
                # libcurl's debug messages are not necessarily UTF-8.
                message = repr(debug_msg)
            if debug_type == 0:
                curl_log.debug("%s", message.strip())
            else:
                for line in message.splitlines():
                    curl_log.debug("%s %s", debug_types[debug_type], line)
        elif debug_type == 4:
            curl_log.debug("%s %r", debug_types[debug_type], debug_msg)


class CurlError(HTTPError):
    def __init__(self, errno: int, message: str) -> None:
        HTTPError.__init__(self, 599, message)
        self.errno = errno


if __name__ == "__main__":
    AsyncHTTPClient.configure(CurlAsyncHTTPClient)
    main()
