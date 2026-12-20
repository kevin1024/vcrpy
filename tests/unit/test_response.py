import gzip
import io
import zlib

import pytest

from vcr.stubs import VCRHTTPResponse


def _gzip_response(body, headers=None):
    recorded = {
        "status": {"message": "OK", "code": 200},
        "headers": {"Content-Encoding": ["gzip"]},
        "body": {"string": gzip.compress(body)},
    }
    if headers:
        recorded["headers"].update(headers)
    return recorded


def test_replayed_response_read_is_raw_unless_decoding_is_asked_for():
    # http.client callers expect the bytes as sent, and urllib3 1 decodes
    # what it reads from this response itself, so a plain read() must not
    # decode: the gzip header is still there for whoever does (#1116).
    recorded = _gzip_response(b'{"answer": 42}')
    response = VCRHTTPResponse(recorded)
    assert response.read() == recorded["body"]["string"]

    response = VCRHTTPResponse(_gzip_response(b'{"answer": 42}'))
    assert response.read(decode_content=True) == b'{"answer": 42}'
    assert response.data == b'{"answer": 42}'


def test_replayed_response_decodes_by_default_when_the_request_asked():
    # urllib3 2 passes decode_content in request() and hands this response
    # to the caller as its own, so read() honours what the request asked.
    response = VCRHTTPResponse(_gzip_response(b'{"answer": 42}'), decode_content=True)
    assert response.read() == b'{"answer": 42}'

    recorded = _gzip_response(b'{"answer": 42}')
    response = VCRHTTPResponse(recorded, decode_content=False)
    assert response.read() == recorded["body"]["string"]


def test_replayed_response_returns_raw_bytes_with_decode_content_false():
    response = VCRHTTPResponse(_gzip_response(b'{"answer": 42}'))
    raw = response.read(decode_content=False)
    assert gzip.decompress(raw) == b'{"answer": 42}'


def test_replayed_response_partial_reads_decode():
    response = VCRHTTPResponse(_gzip_response(b'{"answer": 42}'), decode_content=True)
    assert response.read(5) + response.read() == b'{"answer": 42}'

    response = VCRHTTPResponse(_gzip_response(b'{"answer": 42}'))
    raw = response.read(5, decode_content=False) + response.read(decode_content=False)
    assert gzip.decompress(raw) == b'{"answer": 42}'


def test_replayed_response_uncompressed_partial_raw_read_continues():
    # With nothing to decode, raw and plain reads consume the same buffer:
    # the first two bytes must not be handed out twice.
    for decode_content in (None, True, False):
        response = VCRHTTPResponse(
            {
                "status": {"message": "OK", "code": 200},
                "headers": {},
                "body": {"string": b"hello"},
            },
            decode_content=decode_content,
        )
        assert response.read(2, decode_content=False) == b"he"
        assert response.read() == b"llo"


def test_replayed_response_tell_follows_the_last_read():
    # tell() reports the position in the bytes last read, raw or decoded.
    data = gzip.compress(b"hello")
    response = VCRHTTPResponse(
        {
            "status": {"message": "OK", "code": 200},
            "headers": {"Content-Encoding": ["gzip"]},
            "body": {"string": data},
        },
    )
    assert response.read(2, decode_content=False) == data[:2]
    assert response.tell() == 2
    assert response.length_remaining == len(data) - 2

    response = VCRHTTPResponse(_gzip_response(b'{"answer": 42}'), decode_content=True)
    assert response.read(5) == b'{"ans'
    assert response.tell() == 5


def test_replayed_response_decodes_deflate():
    response = VCRHTTPResponse(
        {
            "status": {"message": "OK", "code": 200},
            "headers": {"Content-Encoding": ["deflate"]},
            "body": {"string": zlib.compress(b'{"answer": 42}')},
        },
    )
    assert response.read(decode_content=True) == b'{"answer": 42}'


def test_replayed_response_already_decoded_body_is_returned_as_is():
    # Cassettes recorded before raw storage kept an already-decoded body
    # next to its Content-Encoding header (#1116).
    response = VCRHTTPResponse(
        {
            "status": {"message": "OK", "code": 200},
            "headers": {"Content-Encoding": ["gzip"]},
            "body": {"string": b'{"answer": 42}'},
        },
    )
    assert response.read(decode_content=True) == b'{"answer": 42}'

    response = VCRHTTPResponse(
        {
            "status": {"message": "OK", "code": 200},
            "headers": {"Content-Encoding": ["gzip"]},
            "body": {"string": b'{"answer": 42}'},
        },
    )
    assert response.read(decode_content=False) == b'{"answer": 42}'


def test_replayed_response_already_decoded_brotli_body_is_returned_as_is():
    # An already-decoded body can also be valid brotli data (b"3" decodes
    # to b""), so, as in decode_response (#1114), a brotli body whose
    # length differs from its Content-Length is left alone.
    response = VCRHTTPResponse(
        {
            "status": {"message": "OK", "code": 200},
            "headers": {"Content-Encoding": ["br"], "Content-Length": ["5"]},
            "body": {"string": b"3"},
        },
    )
    assert response.read() == b"3"
    assert response.data == b"3"

    response = VCRHTTPResponse(
        {
            "status": {"message": "OK", "code": 200},
            "headers": {"Content-Encoding": ["br"], "Content-Length": ["5"]},
            "body": {"string": b"3"},
        },
        decode_content=True,
    )
    assert response.read() == b"3"


def test_replayed_response_can_release_connection():
    response = VCRHTTPResponse(
        {
            "status": {"message": "OK", "code": 200},
            "headers": {},
            "body": {"string": b"recorded body"},
        },
    )

    assert response.read() == b"recorded body"
    assert response.release_conn() is None


class _FakePool:
    """Stand-in for a urllib3 connection pool, recording returned connections."""

    def __init__(self):
        self.put_back = []

    def _put_conn(self, conn):
        self.put_back.append(conn)


def _response_with_pool(body=b"recorded body"):
    response = VCRHTTPResponse(
        {
            "status": {"message": "OK", "code": 200},
            "headers": {},
            "body": {"string": body},
        },
    )
    pool = _FakePool()
    connection = object()
    response._pool = pool
    response._connection = connection
    return response, pool, connection


def test_close_returns_connection_to_pool_without_reading():
    # A response closed without reading its body must still give its pooled
    # connection back (#949): with a blocking pool, the next request would
    # otherwise wait forever for a free slot.
    response, pool, connection = _response_with_pool()
    assert response.close() is True
    assert response.closed is True
    assert pool.put_back == [connection]
    assert response._connection is None


@pytest.mark.parametrize("method", ["read1", "readall"])
def test_full_read_returns_connection_to_pool(method):
    response, pool, connection = _response_with_pool()
    assert getattr(response, method)() == b"recorded body"
    assert pool.put_back == [connection]
    assert response._connection is None


@pytest.mark.parametrize("method", ["readline", "readlines"])
def test_line_reads_return_connection_when_body_fully_read(method):
    response, pool, connection = _response_with_pool(b"line one\nline two\n")
    if method == "readline":
        # readline() only reads one line, so read until EOF.
        data = b""
        while True:
            chunk = response.readline()
            if not chunk:
                break
            data += chunk
        assert data == b"line one\nline two\n"
    else:
        assert response.readlines() == [b"line one\n", b"line two\n"]
    assert pool.put_back == [connection]
    assert response._connection is None


def test_readinto_returns_connection_when_body_fully_read():
    response, pool, connection = _response_with_pool()
    buf = bytearray(len(b"recorded body"))
    assert response.readinto(buf) == len(b"recorded body")
    assert bytes(buf) == b"recorded body"
    assert pool.put_back == [connection]
    assert response._connection is None


@pytest.mark.parametrize(
    "consume",
    [
        lambda response: response.read(5),
        lambda response: response.read1(5),
        lambda response: response.readline(),
        lambda response: response.readinto(bytearray(5)),
    ],
)
def test_partial_read_does_not_return_connection(consume):
    # Only a fully consumed body gives the connection back; a partial read
    # must keep it leased. The body has a newline so readline() stops early.
    response, pool, _ = _response_with_pool(b"line one\nline two\n")
    consume(response)
    assert pool.put_back == []


def test_close_after_full_read_returns_connection_once():
    # release_conn() is idempotent: reading the body to the end and then
    # closing must not put the connection back twice.
    response, pool, connection = _response_with_pool()
    assert response.read() == b"recorded body"
    assert pool.put_back == [connection]
    response.close()
    assert pool.put_back == [connection]
    assert response._connection is None


def test_response_should_have_headers_field():
    recorded_response = {
        "status": {"message": "OK", "code": 200},
        "headers": {
            "content-length": ["0"],
            "server": ["gunicorn/18.0"],
            "connection": ["Close"],
            "access-control-allow-credentials": ["true"],
            "date": ["Fri, 24 Oct 2014 18:35:37 GMT"],
            "access-control-allow-origin": ["*"],
            "content-type": ["text/html; charset=utf-8"],
        },
        "body": {"string": b""},
    }
    response = VCRHTTPResponse(recorded_response)

    assert response.headers is not None


def test_response_headers_should_be_equal_to_msg():
    recorded_response = {
        "status": {"message": b"OK", "code": 200},
        "headers": {
            "content-length": ["0"],
            "server": ["gunicorn/18.0"],
            "connection": ["Close"],
            "content-type": ["text/html; charset=utf-8"],
        },
        "body": {"string": b""},
    }
    response = VCRHTTPResponse(recorded_response)

    assert response.headers == response.msg


def test_response_headers_should_have_correct_values():
    recorded_response = {
        "status": {"message": "OK", "code": 200},
        "headers": {
            "content-length": ["10806"],
            "date": ["Fri, 24 Oct 2014 18:35:37 GMT"],
            "content-type": ["text/html; charset=utf-8"],
        },
        "body": {"string": b""},
    }
    response = VCRHTTPResponse(recorded_response)

    assert response.headers.get("content-length") == "10806"
    assert response.headers.get("date") == "Fri, 24 Oct 2014 18:35:37 GMT"


def test_response_parses_correctly_and_fp_attribute_error_is_not_thrown():
    """
    Regression test for https://github.com/kevin1024/vcrpy/issues/440
    :return:
    """
    recorded_response = {
        "status": {"message": "OK", "code": 200},
        "headers": {
            "content-length": ["0"],
            "server": ["gunicorn/18.0"],
            "connection": ["Close"],
            "access-control-allow-credentials": ["true"],
            "date": ["Fri, 24 Oct 2014 18:35:37 GMT"],
            "access-control-allow-origin": ["*"],
            "content-type": ["text/html; charset=utf-8"],
        },
        "body": {
            "string": b"\nPMID- 19416910\nOWN - NLM\nSTAT- MEDLINE\nDA  - 20090513\nDCOM- "
            b"20090622\nLR  - "
            b"20141209\nIS  - 1091-6490 (Electronic)\nIS  - 0027-8424 (Linking)\nVI  - "
            b"106\nIP  - "
            b"19\nDP  - 2009 May 12\nTI  - Genetic dissection of histone deacetylase "
            b"requirement in "
            b"tumor cells.\nPG  - 7751-5\nLID - 10.1073/pnas.0903139106 [doi]\nAB  - "
            b"Histone "
            b"deacetylase inhibitors (HDACi) represent a new group of drugs currently\n "
            b"     being "
            b"tested in a wide variety of clinical applications. They are especially\n  "
            b"    effective "
            b"in preclinical models of cancer where they show antiproliferative\n      "
            b"action in many "
            b"different types of cancer cells. Recently, the first HDACi was\n      "
            b"approved for the "
            b"treatment of cutaneous T cell lymphomas. Most HDACi currently in\n      "
            b"clinical ",
        },
    }
    vcr_response = VCRHTTPResponse(recorded_response)
    handle = io.TextIOWrapper(vcr_response, encoding="utf-8")
    handle = iter(handle)
    articles = list(handle)
    assert len(articles) > 1


def test_replayed_response_decodes_json():
    response = VCRHTTPResponse(
        {
            "status": {"message": "OK", "code": 200},
            "headers": {"Content-Type": ["application/json"]},
            "body": {"string": b'{"answer": 42}'},
        },
    )

    assert response.json() == {"answer": 42}
