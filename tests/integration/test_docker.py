from io import BytesIO
from unittest.mock import Mock, patch

import pytest

import vcr

unixconn = pytest.importorskip("docker.transport.unixconn")


def test_unix_socket_pool_records_and_replays(tmp_path):
    path = str(tmp_path / "docker.yaml")
    pool = unixconn.UnixHTTPConnectionPool("http+docker://localhost", "/unused.sock", maxsize=1)

    def connect(connection):
        assert connection.unix_socket == "/unused.sock"
        connection.sock = Mock()
        connection.sock.makefile.return_value = BytesIO(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}")

    def get_version():
        # Fail promptly if VCR discards each fresh connection and asks for another.
        with patch.object(pool, "_new_conn", side_effect=[pool._new_conn(), AssertionError("retry")]):
            return pool.urlopen("GET", "/version", retries=False, timeout=3).data

    with patch.object(unixconn.UnixHTTPConnection, "connect", connect), vcr.use_cassette(path) as cassette:
        assert get_version() == b"{}"
        assert len(cassette) == 1

    with vcr.use_cassette(path, record_mode="none") as cassette:
        assert get_version() == b"{}"
        assert cassette.play_count == 1

    assert type(pool._get_conn()) is unixconn.UnixHTTPConnection
