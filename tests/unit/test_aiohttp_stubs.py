import pytest

pytest.importorskip("aiohttp")

from multidict import CIMultiDict, CIMultiDictProxy

from vcr.stubs.aiohttp_stubs import (
    _serialize_response_headers,
    _strip_location_credentials,
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        pytest.param(
            "http://user2:secret2@127.0.0.1:8080/api/target",
            "http://127.0.0.1:8080/api/target",
            id="http-user-pass-port",
        ),
        pytest.param(
            "https://user2:secret2@example.com/api/target?a=1&b=2#frag",
            "https://example.com/api/target?a=1&b=2#frag",
            id="https-query-and-fragment",
        ),
        pytest.param(
            "http://user2@example.com/path",
            "http://example.com/path",
            id="user-only",
        ),
        pytest.param(
            "http://:secret2@example.com/path",
            "http://example.com/path",
            id="password-only",
        ),
        pytest.param(
            "http://:@example.com/path",
            "http://example.com/path",
            id="empty-user-and-password",
        ),
        pytest.param(
            "http://@example.com/path",
            "http://example.com/path",
            id="bare-at-userinfo",
        ),
        pytest.param(
            "http://user%40corp:p%3Ass%2Fword@example.com:8443/path%2Fspace?next=http%3A%2F%2Ffoo#f%23g",
            "http://example.com:8443/path%2Fspace?next=http%3A%2F%2Ffoo#f%23g",
            id="percent-encoded-userinfo-and-url",
        ),
        pytest.param(
            "http://user:pass@example.com:80/default-port",
            "http://example.com:80/default-port",
            id="explicit-default-port-preserved",
        ),
        pytest.param(
            "https://user:pass@example.com:443/default-port",
            "https://example.com:443/default-port",
            id="explicit-https-default-port-preserved",
        ),
        pytest.param(
            "http://user2:secret2@[::1]:8080/api/target?x=1#y",
            "http://[::1]:8080/api/target?x=1#y",
            id="ipv6-with-port",
        ),
        pytest.param(
            "https://user2:secret2@[2001:db8::1]/path",
            "https://[2001:db8::1]/path",
            id="ipv6-without-port",
        ),
        pytest.param(
            "http://user2:secret2@[fe80::1%25eth0]:8080/path",
            "http://[fe80::1%25eth0]:8080/path",
            id="ipv6-with-zone-id",
        ),
        pytest.param(
            "//user2:secret2@example.com:8080/proto-rel?x=1#y",
            "//example.com:8080/proto-rel?x=1#y",
            id="protocol-relative",
        ),
        pytest.param(
            "HTTP://user:pass@EXAMPLE.COM:8080/Path;v=1?a=1#f",
            "HTTP://EXAMPLE.COM:8080/Path;v=1?a=1#f",
            id="preserves-scheme-host-case-and-params",
        ),
        pytest.param(
            "http://user:pass@example.com?q=1",
            "http://example.com?q=1",
            id="query-without-path-slash",
        ),
        pytest.param(
            "http://user:pass@example.com/path?",
            "http://example.com/path?",
            id="trailing-empty-query",
        ),
        pytest.param(
            "http://user:pass@example.com/path#",
            "http://example.com/path#",
            id="trailing-empty-fragment",
        ),
        pytest.param(
            "http://u@s:p@example.com/path",
            "http://example.com/path",
            id="multiple-at-signs-in-netloc",
        ),
        pytest.param(
            "ftp://user:pass@ftp.example.com:21/pub/file",
            "ftp://ftp.example.com:21/pub/file",
            id="non-http-authority-scheme",
        ),
        pytest.param(
            "http://user:pass@",
            "http://",
            id="empty-host-after-userinfo",
        ),
        pytest.param(
            "  http://user:pass@example.com/path",
            "http://example.com/path",
            id="leading-whitespace-with-credentials",
        ),
        pytest.param(
            "  http://user:pass@/path",
            "http:///path",
            id="leading-whitespace-empty-host",
        ),
        pytest.param(
            "/next",
            "/next",
            id="relative-root-path",
        ),
        pytest.param(
            "target?email=alice@example.com",
            "target?email=alice@example.com",
            id="relative-path-with-at-in-query",
        ),
        pytest.param(
            "http://example.com/users/alice@example.com?next=u:p@other#sec@1",
            "http://example.com/users/alice@example.com?next=u:p@other#sec@1",
            id="at-outside-netloc-untouched",
        ),
        pytest.param(
            "mailto:user@example.com",
            "mailto:user@example.com",
            id="mailto-non-authority-scheme",
        ),
        pytest.param(
            "urn:foo:bar@baz",
            "urn:foo:bar@baz",
            id="urn-non-authority-scheme",
        ),
        pytest.param(
            "",
            "",
            id="empty-location",
        ),
        pytest.param(
            "http://[::1:bad/path",
            "http://[::1:bad/path",
            id="malformed-ipv6",
        ),
        pytest.param(
            "http://user:pass@[::1:bad/path",
            "http://user:pass@[::1:bad/path",
            id="malformed-ipv6-with-userinfo",
        ),
        pytest.param(
            None,
            None,
            id="non-string-value",
        ),
    ],
)
def test_strip_location_credentials(raw, expected):
    assert _strip_location_credentials(raw) == expected


@pytest.mark.parametrize("header_name", ["Location", "location", "LOCATION", "LoCaTiOn"])
def test_serialize_response_headers_case_insensitive_location(header_name):
    raw_headers = CIMultiDictProxy(
        CIMultiDict(
            [
                (header_name, "http://user2:secret2@example.com:8080/next?a=1#frag"),
                ("X-Other", "http://keep:me@example.com/untouched"),
            ],
        ),
    )

    serialized = _serialize_response_headers(raw_headers)

    assert serialized == {
        header_name: ["http://example.com:8080/next?a=1#frag"],
        "X-Other": ["http://keep:me@example.com/untouched"],
    }
    # Original response headers remain unmutated.
    assert raw_headers[header_name] == "http://user2:secret2@example.com:8080/next?a=1#frag"


def test_serialize_response_headers_multiple_location_values():
    raw_headers = CIMultiDictProxy(
        CIMultiDict(
            [
                ("Location", "http://u1:p1@example.com/first"),
                ("Location", "http://u2:p2@example.com/second"),
                ("location", "https://u3:p3@[::1]:8443/third"),
            ],
        ),
    )

    serialized = _serialize_response_headers(raw_headers)

    assert serialized == {
        "Location": [
            "http://example.com/first",
            "http://example.com/second",
        ],
        "location": [
            "https://[::1]:8443/third",
        ],
    }
