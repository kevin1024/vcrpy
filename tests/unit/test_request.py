import copy
from io import BytesIO

import pytest

from vcr.request import HeadersDict, Request
from vcr.util import read_body


@pytest.mark.parametrize(
    "method, uri, expected_str",
    [
        ("GET", "http://www.google.com/", "<Request (GET) http://www.google.com/>"),
        ("OPTIONS", "*", "<Request (OPTIONS) *>"),
        ("CONNECT", "host.some.where:1234", "<Request (CONNECT) host.some.where:1234>"),
    ],
)
def test_str(method, uri, expected_str):
    assert str(Request(method, uri, "", {})) == expected_str


def test_headers():
    headers = {"X-Header1": ["h1"], "X-Header2": "h2"}
    req = Request("GET", "http://go.com/", "", headers)
    assert req.headers == {"X-Header1": "h1", "X-Header2": "h2"}
    req.headers["X-Header1"] = "h11"
    assert req.headers == {"X-Header1": "h11", "X-Header2": "h2"}


def test_add_header_deprecated():
    req = Request("GET", "http://go.com/", "", {})
    with pytest.deprecated_call():
        req.add_header("foo", "bar")
    assert req.headers == {"foo": "bar"}


@pytest.mark.parametrize(
    "uri, expected_port",
    [
        ("http://go.com/", 80),
        ("http://go.com:80/", 80),
        ("http://go.com:3000/", 3000),
        ("https://go.com/", 443),
        ("https://go.com:443/", 443),
        ("https://go.com:3000/", 3000),
        ("*", None),
    ],
)
def test_port(uri, expected_port):
    req = Request("GET", uri, "", {})
    assert req.port == expected_port


@pytest.mark.parametrize(
    "method, uri",
    [
        ("GET", "http://go.com/"),
        ("GET", "http://go.com:80/"),
        ("CONNECT", "localhost:1234"),
        ("OPTIONS", "*"),
    ],
)
def test_uri(method, uri):
    assert Request(method, uri, "", {}).uri == uri


def test_uri_with_a_placeholder_port():
    # e.g. "<PORT>" from filter_sensitive_data, which urlparse() rejects from Python 3.16
    req = Request("GET", "http://go.com:<PORT>/", "", {})
    assert req.uri == "http://go.com:<PORT>/"

    req.uri = "https://go.com:3000/path"
    assert (req.scheme, req.host, req.port, req.path) == ("https", "go.com", 3000, "/path")


def test_parsed_uri_follows_uri_changes():
    req = Request("GET", "http://go.com/?a=1", "", {})
    assert (req.host, req.port, req.query) == ("go.com", 80, [("a", "1")])

    req.uri = "http://example.com:3000/?b=2"
    assert (req.host, req.port, req.query) == ("example.com", 3000, [("b", "2")])


def _sync_body_generator():
    yield b"hello "
    yield b"world"


def test_sync_generator_body_is_buffered_and_repeatable():
    req = Request("POST", "http://go.com/", _sync_body_generator(), {})
    assert read_body(req) == b"hello world"
    # The body was buffered on construction, so it can be read again
    # (e.g. once by a matcher and once by the serializer).
    assert read_body(req) == b"hello world"


def test_sync_generator_body_survives_deepcopy():
    req = Request("POST", "http://go.com/", _sync_body_generator(), {})
    copied = copy.deepcopy(req)
    assert read_body(copied) == b"hello world"
    assert read_body(req) == b"hello world"


def test_HeadersDict():
    # Simple test of CaseInsensitiveDict
    h = HeadersDict()
    assert h == {}
    h["Content-Type"] = "application/json"
    assert h == {"Content-Type": "application/json"}
    assert h["content-type"] == "application/json"
    assert h["CONTENT-TYPE"] == "application/json"

    # Test feature of HeadersDict: devolve list to first element
    h = HeadersDict()
    assert h == {}
    h["x"] = ["foo", "bar"]
    assert h == {"x": "foo"}

    # Test feature of HeadersDict: preserve original key case
    h = HeadersDict()
    assert h == {}
    h["Content-Type"] = "application/json"
    assert h == {"Content-Type": "application/json"}
    h["content-type"] = "text/plain"
    assert h == {"Content-Type": "text/plain"}
    h["CONtent-tyPE"] = "whoa"
    assert h == {"Content-Type": "whoa"}


@pytest.mark.parametrize(
    "make_body",
    [lambda: BytesIO(b"body"), lambda: iter([b"bo", b"dy"])],
    ids=["file", "iterator"],
)
def test_assigning_a_body_to_itself_changes_nothing(make_body):
    request = Request("POST", "http://example.com/", make_body(), {})
    request.body = request.body
    assert request.body_bytes == b"body"
    assert read_body(request) == b"body"
