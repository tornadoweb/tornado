from collections.abc import Callable
from typing import Any

import urllib.parse

import tornado
from tornado.escape import (
    _unquote_to_bytes,
    json_decode,
    json_encode,
    parse_qs_bytes,
    recursive_unicode,
    squeeze,
    to_unicode,
    url_escape,
    url_unescape,
    utf8,
    xhtml_escape,
    xhtml_unescape,
)
from tornado.util import unicode_type

linkify_tests: list[tuple[str | bytes, dict[str, Any], str]] = [
    # (input, linkify_kwargs, expected_output)
    (
        "hello http://world.com/!",
        {},
        'hello <a href="http://world.com/">http://world.com/</a>!',
    ),
    (
        "hello http://world.com/with?param=true&stuff=yes",
        {},
        'hello <a href="http://world.com/with?param=true&amp;stuff=yes">http://world.com/with?param=true&amp;stuff=yes</a>',  # noqa: E501
    ),
    # an opened paren followed by many chars killed Gruber's regex
    (
        "http://url.com/w(aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        {},
        '<a href="http://url.com/w">http://url.com/w</a>(aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',  # noqa: E501
    ),
    # as did too many dots at the end
    (
        "http://url.com/withmany.......................................",
        {},
        '<a href="http://url.com/withmany">http://url.com/withmany</a>.......................................',  # noqa: E501
    ),
    (
        "http://url.com/withmany((((((((((((((((((((((((((((((((((a)",
        {},
        '<a href="http://url.com/withmany">http://url.com/withmany</a>((((((((((((((((((((((((((((((((((a)',  # noqa: E501
    ),
    # some examples from http://daringfireball.net/2009/11/liberal_regex_for_matching_urls
    # plus a fex extras (such as multiple parentheses).
    (
        "http://foo.com/blah_blah",
        {},
        '<a href="http://foo.com/blah_blah">http://foo.com/blah_blah</a>',
    ),
    (
        "http://foo.com/blah_blah/",
        {},
        '<a href="http://foo.com/blah_blah/">http://foo.com/blah_blah/</a>',
    ),
    (
        "(Something like http://foo.com/blah_blah)",
        {},
        '(Something like <a href="http://foo.com/blah_blah">http://foo.com/blah_blah</a>)',
    ),
    (
        "http://foo.com/blah_blah_(wikipedia)",
        {},
        '<a href="http://foo.com/blah_blah_(wikipedia)">http://foo.com/blah_blah_(wikipedia)</a>',
    ),
    (
        "http://foo.com/blah_(blah)_(wikipedia)_blah",
        {},
        '<a href="http://foo.com/blah_(blah)_(wikipedia)_blah">http://foo.com/blah_(blah)_(wikipedia)_blah</a>',  # noqa: E501
    ),
    (
        "(Something like http://foo.com/blah_blah_(wikipedia))",
        {},
        '(Something like <a href="http://foo.com/blah_blah_(wikipedia)">http://foo.com/blah_blah_(wikipedia)</a>)',  # noqa: E501
    ),
    (
        "http://foo.com/blah_blah.",
        {},
        '<a href="http://foo.com/blah_blah">http://foo.com/blah_blah</a>.',
    ),
    (
        "http://foo.com/blah_blah/.",
        {},
        '<a href="http://foo.com/blah_blah/">http://foo.com/blah_blah/</a>.',
    ),
    (
        "<http://foo.com/blah_blah>",
        {},
        '&lt;<a href="http://foo.com/blah_blah">http://foo.com/blah_blah</a>&gt;',
    ),
    (
        "<http://foo.com/blah_blah/>",
        {},
        '&lt;<a href="http://foo.com/blah_blah/">http://foo.com/blah_blah/</a>&gt;',
    ),
    (
        "http://foo.com/blah_blah,",
        {},
        '<a href="http://foo.com/blah_blah">http://foo.com/blah_blah</a>,',
    ),
    (
        "http://www.example.com/wpstyle/?p=364.",
        {},
        '<a href="http://www.example.com/wpstyle/?p=364">http://www.example.com/wpstyle/?p=364</a>.',  # noqa: E501
    ),
    (
        "rdar://1234",
        {"permitted_protocols": ["http", "rdar"]},
        '<a href="rdar://1234">rdar://1234</a>',
    ),
    (
        "rdar:/1234",
        {"permitted_protocols": ["rdar"]},
        '<a href="rdar:/1234">rdar:/1234</a>',
    ),
    (
        "http://userid:password@example.com:8080",
        {},
        '<a href="http://userid:password@example.com:8080">http://userid:password@example.com:8080</a>',  # noqa: E501
    ),
    (
        "http://userid@example.com",
        {},
        '<a href="http://userid@example.com">http://userid@example.com</a>',
    ),
    (
        "http://userid@example.com:8080",
        {},
        '<a href="http://userid@example.com:8080">http://userid@example.com:8080</a>',
    ),
    (
        "http://userid:password@example.com",
        {},
        '<a href="http://userid:password@example.com">http://userid:password@example.com</a>',
    ),
    (
        "message://%3c330e7f8409726r6a4ba78dkf1fd71420c1bf6ff@mail.gmail.com%3e",
        {"permitted_protocols": ["http", "message"]},
        '<a href="message://%3c330e7f8409726r6a4ba78dkf1fd71420c1bf6ff@mail.gmail.com%3e">'
        "message://%3c330e7f8409726r6a4ba78dkf1fd71420c1bf6ff@mail.gmail.com%3e</a>",
    ),
    (
        "http://\u27a1.ws/\u4a39",
        {},
        '<a href="http://\u27a1.ws/\u4a39">http://\u27a1.ws/\u4a39</a>',
    ),
    (
        "<tag>http://example.com</tag>",
        {},
        '&lt;tag&gt;<a href="http://example.com">http://example.com</a>&lt;/tag&gt;',
    ),
    (
        "Just a www.example.com link.",
        {},
        'Just a <a href="http://www.example.com">www.example.com</a> link.',
    ),
    (
        "Just a www.example.com link.",
        {"require_protocol": True},
        "Just a www.example.com link.",
    ),
    (
        "A http://reallylong.com/link/that/exceedsthelenglimit.html",
        {"require_protocol": True, "shorten": True},
        'A <a href="http://reallylong.com/link/that/exceedsthelenglimit.html"'
        ' title="http://reallylong.com/link/that/exceedsthelenglimit.html">http://reallylong.com/link...</a>',  # noqa: E501
    ),
    (
        "A http://reallylongdomainnamethatwillbetoolong.com/hi!",
        {"shorten": True},
        'A <a href="http://reallylongdomainnamethatwillbetoolong.com/hi"'
        ' title="http://reallylongdomainnamethatwillbetoolong.com/hi">http://reallylongdomainnametha...</a>!',  # noqa: E501
    ),
    (
        "A file:///passwords.txt and http://web.com link",
        {},
        'A file:///passwords.txt and <a href="http://web.com">http://web.com</a> link',
    ),
    (
        "A file:///passwords.txt and http://web.com link",
        {"permitted_protocols": ["file"]},
        'A <a href="file:///passwords.txt">file:///passwords.txt</a> and http://web.com link',
    ),
    (
        "www.external-link.com",
        {"extra_params": 'rel="nofollow" class="external"'},
        '<a href="http://www.external-link.com" rel="nofollow" class="external">www.external-link.com</a>',  # noqa: E501
    ),
    (
        "www.external-link.com and www.internal-link.com/blogs extra",
        {
            "extra_params": lambda href: (
                'class="internal"'
                if href.startswith("http://www.internal-link.com")
                else 'rel="nofollow" class="external"'
            )
        },
        '<a href="http://www.external-link.com" rel="nofollow" class="external">www.external-link.com</a>'  # noqa: E501
        ' and <a href="http://www.internal-link.com/blogs" class="internal">www.internal-link.com/blogs</a> extra',  # noqa: E501
    ),
    (
        "www.external-link.com",
        {"extra_params": lambda href: '    rel="nofollow" class="external"  '},
        '<a href="http://www.external-link.com" rel="nofollow" class="external">www.external-link.com</a>',  # noqa: E501
    ),
    # Schemes are case-insensitive and may contain +, -, and . (RFC 3986).
    (
        "HTTP://example.com",
        {},
        '<a href="HTTP://example.com">HTTP://example.com</a>',
    ),
    (
        "WWW.example.com",
        {},
        '<a href="http://WWW.example.com">WWW.example.com</a>',
    ),
    (
        "git+ssh://example.com/repo",
        {"permitted_protocols": ["git+ssh"]},
        '<a href="git+ssh://example.com/repo">git+ssh://example.com/repo</a>',
    ),
    (
        "http://example.com",
        {"permitted_protocols": ["HTTP"]},
        '<a href="http://example.com">http://example.com</a>',
    ),
    (
        "1http://example.com",
        {"permitted_protocols": ["1http"]},
        "1http://example.com",
    ),
    (
        "FILE:///passwords.txt",
        {},
        "FILE:///passwords.txt",
    ),
    # The examples from the linkify docstring.
    (
        "Hello http://tornadoweb.org!",
        {},
        'Hello <a href="http://tornadoweb.org">http://tornadoweb.org</a>!',
    ),
    (
        "see ftp://example.com/x",
        {"permitted_protocols": ["http", "ftp", "mailto"]},
        'see <a href="ftp://example.com/x">ftp://example.com/x</a>',
    ),
    # Hyphenated words next to links (the protocol is limited to 32
    # characters to keep linkify linear on long runs of these).
    (
        "a well-known site: http://example.com/a-b-c and www.x-y.com",
        {},
        'a well-known site: <a href="http://example.com/a-b-c">http://example.com/a-b-c</a>'  # noqa: E501
        ' and <a href="http://www.x-y.com">www.x-y.com</a>',
    ),
    (
        "a-b-c-d-e-f-g-h-i-j-k-l-m-n-o-pq-r-s-t http://example.com",
        {},
        'a-b-c-d-e-f-g-h-i-j-k-l-m-n-o-pq-r-s-t <a href="http://example.com">http://example.com</a>',  # noqa: E501
    ),
    ("a-www.example.com", {}, 'a-<a href="http://www.example.com">www.example.com</a>'),
    (
        "--http://example.com",
        {},
        '--<a href="http://example.com">http://example.com</a>',
    ),
    # A protocol that runs into the word before it is not a known protocol.
    ("x-http://example.com", {}, "x-http://example.com"),
    ("x" + "-" * 27 + "http://example.com", {}, "x" + "-" * 27 + "http://example.com"),
    # When that word is too long to be part of the protocol, the URL after
    # it is linked (before 6.6.2 it was left as text).
    (
        "x" + "-" * 29 + "http://example.com",
        {},
        "x" + "-" * 29 + '<a href="http://example.com">http://example.com</a>',
    ),
    # Protocols up to 32 characters are linked if permitted.
    (
        "a-b-c-d-e-f-g-h-i-j-k-l-m-n-o-pq://example.com",
        {"permitted_protocols": ["a-b-c-d-e-f-g-h-i-j-k-l-m-n-o-pq"]},
        '<a href="a-b-c-d-e-f-g-h-i-j-k-l-m-n-o-pq://example.com">a-b-c-d-e-f-g-h-i-j-k-l-m-n-o-pq://example.com</a>',  # noqa: E501
    ),
    (
        "p" * 32 + "://x",
        {"permitted_protocols": ["p" * 32]},
        '<a href="%s://x">%s://x</a>' % ("p" * 32, "p" * 32),
    ),
    ("p" * 33 + "://x", {"permitted_protocols": ["p" * 33]}, "p" * 33 + "://x"),
    # Text after a word too long to be a protocol is no longer swallowed
    # as part of an unknown protocol's URL (before 6.6.2 this was all text).
    (
        "a" * 33 + "://www.example.com",
        {},
        "a" * 33 + '://<a href="http://www.example.com">www.example.com</a>',
    ),
]


from tornado.test.util import (
    TestCase,
    assert_linear_scaling,
    assert_memory_budget,
    skipNotCPython,
)


class EscapeTestCase(TestCase):
    def test_linkify(self):
        for text, kwargs, html in linkify_tests:
            linked = tornado.escape.linkify(text, **kwargs)
            self.assertEqual(linked, html)

    def test_xhtml_escape(self):
        tests: list[tuple[str | bytes, str | bytes]] = [
            ("<foo>", "&lt;foo&gt;"),
            ("<foo>", "&lt;foo&gt;"),
            (b"<foo>", b"&lt;foo&gt;"),
            ("<>&\"'", "&lt;&gt;&amp;&quot;&#x27;"),
            ("&amp;", "&amp;amp;"),
            ("<\u00e9>", "&lt;\u00e9&gt;"),
            (b"<\xc3\xa9>", b"&lt;\xc3\xa9&gt;"),
        ]
        for unescaped, escaped in tests:
            self.assertEqual(utf8(xhtml_escape(unescaped)), utf8(escaped))
            self.assertEqual(utf8(unescaped), utf8(xhtml_unescape(escaped)))

    def test_linkify_scaling(self):
        # Runs of hyphenated words used to take quadratic time.
        cases = ["a-", "0-", "-1", "\u00e9-", "a.", "a+", "A-"]
        for unit in cases:
            for suffix in ["", ":"]:
                with self.subTest(unit=unit, suffix=suffix):
                    assert_linear_scaling(
                        lambda n: tornado.escape.linkify(unit * n + suffix),
                        1_000,
                        10_000,
                        max_ratio=20,
                        msg="linkify is not linear",
                    )

    @skipNotCPython
    def test_memory_budget(self):
        # Worst cases found as of 2026-10 are about 20 bytes per input byte:
        # many short links, many unknown entities, and non-ASCII text in
        # url_escape (each character becomes six). Applications may pass
        # these functions arbitrarily large user input, so the point is a
        # fixed ratio rather than an absolute bound.
        cases: list[tuple[str, Callable[[str], object], str]] = [
            ("xhtml_escape", xhtml_escape, "<" * 60_000),
            ("xhtml_unescape", xhtml_unescape, "&a;" * 20_000),
            ("linkify", tornado.escape.linkify, "www.a " * 10_000),
            ("url_escape", url_escape, "\u00e9<" * 30_000),
        ]
        for name, func, data in cases:
            with self.subTest(name):
                with assert_memory_budget(
                    len(data), max_ratio=30, msg=f"{name} uses too much memory"
                ):
                    func(data)

    def test_xhtml_unescape_numeric(self):
        tests = [
            ("foo&#32;bar", "foo bar"),
            ("foo&#x20;bar", "foo bar"),
            ("foo&#X20;bar", "foo bar"),
            ("foo&#xabc;bar", "foo\u0abcbar"),
            ("foo&#xyz;bar", "foo&#xyz;bar"),  # invalid encoding
            ("foo&#;bar", "foo&#;bar"),  # invalid encoding
            ("foo&#x;bar", "foo&#x;bar"),  # invalid encoding
        ]
        for escaped, unescaped in tests:
            self.assertEqual(unescaped, xhtml_unescape(escaped))

    def test_url_escape_unicode(self):
        tests: list[tuple[str | bytes, str]] = [
            # byte strings are passed through as-is
            ("\u00e9".encode(), "%C3%A9"),
            ("\u00e9".encode("latin1"), "%E9"),
            # unicode strings become utf8
            ("\u00e9", "%C3%A9"),
        ]
        for unescaped, escaped in tests:
            self.assertEqual(url_escape(unescaped), escaped)

    def test_url_unescape_unicode(self):
        tests = [
            ("%C3%A9", "\u00e9", "utf8"),
            ("%C3%A9", "\u00c3\u00a9", "latin1"),
            ("%C3%A9", utf8("\u00e9"), None),
        ]
        for escaped, unescaped, encoding in tests:
            # input strings to url_unescape should only contain ascii
            # characters, but make sure the function accepts both byte
            # and unicode strings.
            self.assertEqual(url_unescape(to_unicode(escaped), encoding), unescaped)
            self.assertEqual(url_unescape(utf8(escaped), encoding), unescaped)

    def test_url_escape_quote_plus(self):
        unescaped = "+ #%"
        plus_escaped = "%2B+%23%25"
        escaped = "%2B%20%23%25"
        self.assertEqual(url_escape(unescaped), plus_escaped)
        self.assertEqual(url_escape(unescaped, plus=False), escaped)
        self.assertEqual(url_unescape(plus_escaped), unescaped)
        self.assertEqual(url_unescape(escaped, plus=False), unescaped)
        self.assertEqual(url_unescape(plus_escaped, encoding=None), utf8(unescaped))
        self.assertEqual(
            url_unescape(escaped, encoding=None, plus=False), utf8(unescaped)
        )

    def test_escape_return_types(self):
        # On python2 the escape methods should generally return the same
        # type as their argument
        self.assertEqual(type(xhtml_escape("foo")), str)
        self.assertEqual(type(xhtml_escape("foo")), unicode_type)

    def test_json_decode(self):
        # json_decode accepts both bytes and unicode, but strings it returns
        # are always unicode.
        self.assertEqual(json_decode(b'"foo"'), "foo")
        self.assertEqual(json_decode('"foo"'), "foo")

        # Non-ascii bytes are interpreted as utf8
        self.assertEqual(json_decode(utf8('"\u00e9"')), "\u00e9")

    def test_json_encode(self):
        # json deals with strings, not bytes.
        self.assertEqual(json_decode(json_encode("\u00e9")), "\u00e9")

    def test_squeeze(self):
        self.assertEqual(
            squeeze("sequences     of    whitespace   chars"),
            "sequences of whitespace chars",
        )

    def test_recursive_unicode(self):
        tests = {
            "dict": {b"foo": b"bar"},
            "list": [b"foo", b"bar"],
            "tuple": (b"foo", b"bar"),
            "bytes": b"foo",
        }
        self.assertEqual(recursive_unicode(tests["dict"]), {"foo": "bar"})
        self.assertEqual(recursive_unicode(tests["list"]), ["foo", "bar"])
        self.assertEqual(recursive_unicode(tests["tuple"]), ("foo", "bar"))
        self.assertEqual(recursive_unicode(tests["bytes"]), "foo")

    def test_unquote_to_bytes(self):
        # Cases where binascii.a2b_qp, which _unquote_to_bytes uses, differs
        # from percent-decoding.
        for data in [
            b"",
            b"a=b",
            b"%41%3d%3D%25",
            b"%%41",
            b"%%%",
            b"%zz%4",
            b"%",
            b"a%",
            b"%\r\nb",
            b"%\rb\nc",
            b"%\n",
            b"=%41=",
            b"a \r\n%20\t",
            bytes(range(256)),
        ]:
            with self.subTest(data):
                self.assertEqual(
                    _unquote_to_bytes(data), urllib.parse.unquote_to_bytes(data)
                )

    def test_parse_qs_bytes(self):
        self.assertEqual(
            parse_qs_bytes(b"a=1&b=%41+%2B&a=2&&c&d=", keep_blank_values=True),
            {"a": [b"1", b"2"], "b": [b"A +"], "c": [b""], "d": [b""]},
        )
        self.assertEqual(parse_qs_bytes("%E9=%E9"), {"\xe9": [b"\xe9"]})
        self.assertEqual(parse_qs_bytes(b"c&d=", keep_blank_values=False), {})
        with self.assertRaises(ValueError):
            parse_qs_bytes(b"a=1&&b=2", strict_parsing=True)
        with self.assertRaises(ValueError):
            parse_qs_bytes(b"a=1&b=2", max_num_fields=1)

    @skipNotCPython
    def test_unquote_memory_budget(self):
        # The standard library's unquote creates an object per %, about 20
        # bytes per input byte (more on Python 3.11). Lone % signs are the
        # worst case here (about 8 as of 2026-10).
        for data in [b"%41" * 100_000, b"%" * 300_000]:
            with self.subTest(data[:3]):
                with assert_memory_budget(
                    len(data), max_ratio=12, msg="unquote uses too much memory"
                ):
                    parse_qs_bytes(b"a=" + data)
