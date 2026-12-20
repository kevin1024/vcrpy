import contextlib
import http.client as httplib
from io import BytesIO
from tempfile import NamedTemporaryFile
from unittest import mock

from pytest import mark, raises

from vcr import mode, use_cassette
from vcr.cassette import Cassette
from vcr.stubs import VCRFakeSocket, VCRHTTPConnection, VCRHTTPSConnection


def test_fake_socket_has_nothing_to_read():
    # urllib3-future (niquests) peeks at idle pooled connections before reusing
    # them: it saves the timeout, then tries a non-blocking read.
    sock = VCRFakeSocket()
    assert sock.gettimeout() is None
    with raises(BlockingIOError):
        sock.recv(65536)


class TestVCRConnection:
    def test_setting_of_attributes_get_propagated_to_real_connection(self):
        vcr_connection = VCRHTTPSConnection("www.examplehost.com")
        vcr_connection.ssl_version = "example_ssl_version"
        assert vcr_connection.real_connection.ssl_version == "example_ssl_version"

    @mark.online
    @mock.patch("vcr.cassette.Cassette.can_play_response_for", return_value=False)
    def testing_connect(*args):
        with contextlib.closing(VCRHTTPSConnection("www.google.com")) as vcr_connection:
            vcr_connection.cassette = Cassette("test", record_mode=mode.ALL)
            vcr_connection.real_connection.connect()
            assert vcr_connection.real_connection.sock is not None

    def test_body_consumed_once_stream(self, tmpdir, httpbin):
        self._test_body_consumed_once(
            tmpdir,
            httpbin,
            BytesIO(b"1234567890"),
            BytesIO(b"9876543210"),
            BytesIO(b"9876543210"),
        )

    def test_body_consumed_once_iterator(self, tmpdir, httpbin):
        self._test_body_consumed_once(
            tmpdir,
            httpbin,
            iter([b"1234567890"]),
            iter([b"9876543210"]),
            iter([b"9876543210"]),
        )

    # data2 and data3 should serve the same data, potentially as iterators
    def _test_body_consumed_once(
        self,
        tmpdir,
        httpbin,
        data1,
        data2,
        data3,
    ):
        with NamedTemporaryFile(dir=tmpdir, suffix=".yml") as f:
            testpath = f.name
            # NOTE: ``use_cassette`` is not okay with the file existing
            #       already.  So we using ``.close()`` to not only
            #       close but also delete the empty file, before we start.
            f.close()
            host, port = httpbin.host, httpbin.port
            match_on = ["method", "uri", "body"]
            with use_cassette(testpath, match_on=match_on):
                conn1 = httplib.HTTPConnection(host, port)
                conn1.request("POST", "/anything", body=data1)
                conn1.getresponse()
                conn2 = httplib.HTTPConnection(host, port)
                conn2.request("POST", "/anything", body=data2)
                conn2.getresponse()
            with use_cassette(testpath, match_on=match_on) as cass:
                conn3 = httplib.HTTPConnection(host, port)
                conn3.request("POST", "/anything", body=data3)
                conn3.getresponse()
            assert cass.play_counts[0] == 0
            assert cass.play_counts[1] == 1


def test_urllib3_stub_headers_use_urllib3_header_dict():
    # urllib3 only exports HTTPHeaderDict at the top level from 2.0 on, so the
    # stub has to fall back to urllib3._collections on older releases (#1092).
    from urllib3._collections import HTTPHeaderDict

    from vcr.stubs import urllib3_stubs

    assert urllib3_stubs.HTTPHeaderDict is HTTPHeaderDict

    headers = urllib3_stubs.HTTPHeaderDict([("Link", "</a>; rel=next"), ("Link", "</b>; rel=prev")])
    assert headers.getlist("Link") == ["</a>; rel=next", "</b>; rel=prev"]


@mark.parametrize("record_mode", ["all", "none", "once", "new_episodes"])
def test_ignored_request_keeps_real_response_unread(record_mode):
    connection = VCRHTTPConnection("ignored.example")
    connection.cassette = Cassette(
        "ignored",
        record_mode=record_mode,
        before_record_request=lambda request: None,
    )
    response = mock.Mock(spec=httplib.HTTPResponse)
    with (
        mock.patch.object(connection.real_connection, "request"),
        mock.patch.object(
            connection.real_connection,
            "getresponse",
            return_value=response,
        ),
    ):
        connection.request("GET", "/stream")
        assert connection.getresponse() is response
    response.read.assert_not_called()
    assert len(connection.cassette) == 0


def _http_response(raw):
    # A real http.client response, read from bytes instead of a socket.
    response = httplib.HTTPResponse(mock.Mock(makefile=lambda *args, **kwargs: BytesIO(raw)))
    response.begin()
    return response


@mark.parametrize(
    ("connection_class", "host", "port", "uri"),
    [
        ("HTTPConnection", "::1", 8080, "http://[::1]:8080/get?a=1"),
        ("HTTPSConnection", "[::1]", None, "https://[::1]/get?a=1"),
    ],
)
def test_ipv6_host_is_recorded_and_played_back(tmp_path, connection_class, host, port, uri):
    # http.client keeps an IPv6 address without the brackets that a URI needs.
    path = str(tmp_path / "ipv6.yaml")
    response = _http_response(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
    with use_cassette(path) as cassette:
        connection = getattr(httplib, connection_class)(host, port)
        with (
            mock.patch.object(connection.real_connection, "request") as real_request,
            mock.patch.object(connection.real_connection, "getresponse", return_value=response),
        ):
            connection.request("GET", "/get?a=1")
            assert connection.getresponse().read() == b"ok"
    assert real_request.call_args.args[:2] == ("GET", "/get?a=1")
    assert cassette.requests[0].uri == uri
    assert cassette.requests[0].host == "::1"

    with use_cassette(path, record_mode="none") as cassette:
        connection = getattr(httplib, connection_class)(host, port)
        connection.request("GET", "/get?a=1")
        assert connection.getresponse().read() == b"ok"
    assert cassette.play_count == 1
