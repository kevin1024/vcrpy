import asyncio
import json
import queue
import re
import socket
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread
from urllib.request import urlopen

import pytest
import pytest_httpbin

import vcr
from vcr.stubs import VCRHTTPResponse


def test_recording_does_not_filter_request_again_when_appending(tmp_path, httpbin):
    client = pytest.importorskip("urllib3")
    calls = []

    def count(request):
        calls.append(request.uri)
        return request

    with (
        client.PoolManager() as pool,
        vcr.use_cassette(str(tmp_path / "filter_calls.yaml"), before_record_request=count) as cassette,
    ):
        assert pool.request("GET", httpbin.url + "/get", timeout=3).status == 200
        assert len(cassette) == 1
    assert len(calls) <= 3


def test_recording_filters_cassette_without_changing_outbound_request(tmp_path, httpbin):
    client = pytest.importorskip("urllib3")
    response_calls = []

    def filter_response(response):
        response_calls.append(response)
        response["headers"]["X-Cassette-Only"] = ["recorded"]
        return response

    with (
        client.PoolManager() as pool,
        vcr.use_cassette(
            str(tmp_path / "filtered_recording.yaml"),
            filter_query_parameters=["token"],
            filter_headers=["X-Secret"],
            filter_post_data_parameters=["token"],
            before_record_response=filter_response,
        ) as cassette,
    ):
        response = pool.request(
            "POST",
            httpbin.url + "/post?token=wire",
            body="token=wire&keep=data",
            headers={"Content-Type": "application/x-www-form-urlencoded", "X-Secret": "wire"},
            timeout=3,
        )
        payload = json.loads(response.data)
        assert payload["args"]["token"] == "wire"
        assert payload["form"]["token"] == "wire"
        assert payload["headers"]["X-Secret"] == "wire"
        assert "X-Cassette-Only" not in response.headers
        assert len(cassette) == 1
        request = cassette.requests[0]
        assert "token=" not in request.uri
        assert "X-Secret" not in request.headers
        assert request.body == b"keep=data"
        assert cassette.responses[0]["headers"]["X-Cassette-Only"] == ["recorded"]
    assert len(response_calls) == 1


@contextmanager
def overridden_dns(overrides):
    """
    Monkeypatch socket.getaddrinfo() to override DNS lookups (name will resolve
    to address)
    """
    real_getaddrinfo = socket.getaddrinfo

    def fake_getaddrinfo(*args, **kwargs):
        if args[0] in overrides:
            address = overrides[args[0]]
            return [(2, 1, 6, "", (address, args[1]))]
        return real_getaddrinfo(*args, **kwargs)

    socket.getaddrinfo = fake_getaddrinfo
    yield
    socket.getaddrinfo = real_getaddrinfo


def test_ignore_localhost(tmpdir, httpbin):
    with overridden_dns({"httpbin.org": "127.0.0.1"}):
        cass_file = str(tmpdir.join("filter_qs.yaml"))
        with vcr.use_cassette(cass_file, ignore_localhost=True) as cass:
            urlopen(f"http://localhost:{httpbin.port}/")
            assert len(cass) == 0
            urlopen(f"http://httpbin.org:{httpbin.port}/")
            assert len(cass) == 1


def test_ignore_httpbin(tmpdir, httpbin):
    with overridden_dns({"httpbin.org": "127.0.0.1"}):
        cass_file = str(tmpdir.join("filter_qs.yaml"))
        with vcr.use_cassette(cass_file, ignore_hosts=["httpbin.org"]) as cass:
            urlopen(f"http://httpbin.org:{httpbin.port}/")
            assert len(cass) == 0
            urlopen(f"http://localhost:{httpbin.port}/")
            assert len(cass) == 1


def test_ignore_httpbin_regex(tmpdir, httpbin):
    with overridden_dns({"httpbin.org": "127.0.0.1"}):
        cass_file = str(tmpdir.join("filter_qs.yaml"))
        with vcr.use_cassette(cass_file, ignore_hosts=[re.compile(r"h\w*bin\.org")]) as cass:
            urlopen(f"http://httpbin.org:{httpbin.port}/")
            assert len(cass) == 0
            urlopen(f"http://localhost:{httpbin.port}/")
            assert len(cass) == 1


def test_ignore_localhost_and_httpbin(tmpdir, httpbin):
    with overridden_dns({"httpbin.org": "127.0.0.1"}):
        cass_file = str(tmpdir.join("filter_qs.yaml"))
        with vcr.use_cassette(cass_file, ignore_hosts=["httpbin.org"], ignore_localhost=True) as cass:
            urlopen(f"http://httpbin.org:{httpbin.port}")
            urlopen(f"http://localhost:{httpbin.port}")
            assert len(cass) == 0


def test_ignore_localhost_twice(tmpdir, httpbin):
    with overridden_dns({"httpbin.org": "127.0.0.1"}):
        cass_file = str(tmpdir.join("filter_qs.yaml"))
        with vcr.use_cassette(cass_file, ignore_localhost=True) as cass:
            urlopen(f"http://localhost:{httpbin.port}")
            assert len(cass) == 0
            urlopen(f"http://httpbin.org:{httpbin.port}")
            assert len(cass) == 1
        with vcr.use_cassette(cass_file, ignore_localhost=True) as cass:
            assert len(cass) == 1
            urlopen(f"http://localhost:{httpbin.port}")
            urlopen(f"http://httpbin.org:{httpbin.port}")
            assert len(cass) == 1


@pytest.mark.parametrize("record_mode", ["all", "none", "once", "new_episodes"])
@pytest.mark.parametrize("ignore", ["localhost", "hosts", "callback"])
def test_ignored_cachecontrol_response(tmpdir, httpbin_both, record_mode, ignore):
    requests = pytest.importorskip("requests")
    cachecontrol = pytest.importorskip("cachecontrol")
    options = {
        "localhost": {"ignore_localhost": True},
        "hosts": {"ignore_hosts": [httpbin_both.host]},
        "callback": {"before_record_request": lambda request: None},
    }[ignore]
    with cachecontrol.CacheControl(requests.Session()) as session:
        session.trust_env = False
        with vcr.use_cassette(
            str(tmpdir.join("ignored_cachecontrol.yaml")),
            record_mode=record_mode,
            **options,
        ) as cassette:
            for _ in range(2):
                with session.get(
                    httpbin_both.url + "/cache/60",
                    verify=pytest_httpbin.certs.where(),
                    timeout=2,
                ) as response:
                    assert response.status_code == 200
                    assert not isinstance(response.raw, VCRHTTPResponse)
                    assert response.json()["url"].endswith("/cache/60")
            assert response.from_cache is True
            assert len(cassette) == 0


@pytest.mark.parametrize("record_mode", ["all", "none"])
@pytest.mark.parametrize("finish", ["read", "stream", "release_conn"])
def test_ignored_response_finished_after_cassette(tmpdir, httpbin, record_mode, finish):
    urllib3 = pytest.importorskip("urllib3")
    with urllib3.PoolManager(maxsize=1, block=True) as manager:
        pool = manager.connection_from_url(httpbin.url)
        if not isinstance(pool.pool, queue.LifoQueue):
            pytest.skip("checks urllib3's pool of idle connections")
        with vcr.use_cassette(
            str(tmpdir.join("ignored_stream.yaml")),
            record_mode=record_mode,
            ignore_localhost=True,
        ) as cassette:
            response = manager.request(
                "GET",
                httpbin.url + "/get",
                preload_content=False,
                timeout=2,
                retries=False,
            )
            assert not isinstance(response, VCRHTTPResponse)
            assert response.tell() == 0
            assert len(cassette) == 0
        if finish == "read":
            response.read()
        elif finish == "stream":
            b"".join(response.stream())
        else:
            response.release_conn()
        assert pool.pool.qsize() == 1
        assert all(connection is None for connection in pool.pool.queue)
        outside = manager.request(
            "GET",
            httpbin.url + "/get",
            pool_timeout=0.1,
            timeout=2,
            retries=False,
        )
        assert outside.status == 200
        assert not isinstance(outside, VCRHTTPResponse)


def test_ignored_streams_across_nested_and_repeated_cassettes(tmpdir, httpbin):
    urllib3 = pytest.importorskip("urllib3")
    with urllib3.PoolManager(maxsize=2, block=True) as manager:
        pool = manager.connection_from_url(httpbin.url)
        if not isinstance(pool.pool, queue.LifoQueue):
            pytest.skip("checks urllib3's pool of idle connections")
        guard = None
        for number in range(2):
            with vcr.use_cassette(
                str(tmpdir.join(f"outer{number}.yaml")),
                ignore_localhost=True,
            ):
                outer = manager.request("GET", httpbin.url + "/get", preload_content=False)
                with vcr.use_cassette(
                    str(tmpdir.join(f"inner{number}.yaml")),
                    ignore_localhost=True,
                ):
                    inner = manager.request("GET", httpbin.url + "/get", preload_content=False)
                inner.release_conn()
                assert pool.pool.qsize() == 1
                assert pool.pool.queue[0] is None
            outer.release_conn()
            assert pool.pool.qsize() == 2
            assert all(connection is None for connection in pool.pool.queue)
            if guard is not None:
                assert pool._put_conn is guard
            guard = pool._put_conn
        assert (
            manager.request(
                "GET",
                httpbin.url + "/get",
                pool_timeout=0.1,
                timeout=2,
                retries=False,
            ).status
            == 200
        )


@pytest.mark.parametrize("ignore", ["localhost", "hosts", "callback"])
@pytest.mark.parametrize("read_first", [False, True])
@pytest.mark.parametrize("finish", ["read", "stream"])
def test_ignored_stream_receives_bytes_after_cassette_exit(tmp_path, ignore, read_first, finish):
    urllib3 = pytest.importorskip("urllib3")
    release = Event()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", "6")
            self.end_headers()
            if self.path == "/ready":
                self.wfile.write(b"abcdef")
                return
            self.wfile.write(b"abc")
            release.wait(5)
            self.wfile.write(b"def")

    options = {
        "localhost": {"ignore_localhost": True},
        "hosts": {"ignore_hosts": ["127.0.0.1"]},
        "callback": {"before_record_request": lambda request: None},
    }[ignore]
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            with urllib3.HTTPConnectionPool(
                "127.0.0.1",
                server.server_port,
                timeout=2,
                maxsize=1,
                block=True,
            ) as pool:
                with vcr.use_cassette(str(tmp_path / "ignored.yaml"), **options) as cassette:
                    previous = pool.request("GET", "/ready", preload_content=False, retries=False)
                    assert previous.read() == b"abcdef"
                    response = pool.request("GET", "/", preload_content=False, retries=False)
                    assert not isinstance(response, VCRHTTPResponse)
                    if read_first:
                        assert response.read(3) == b"abc"
                    assert len(cassette) == 0
                # No bytes from the second write can be buffered before the cassette exits.
                release.set()
                previous.release_conn()  # must not close the connection now owned by response
                try:
                    remaining = response.read() if finish == "read" else b"".join(response.stream(2))
                    assert remaining == (b"def" if read_first else b"abcdef")
                finally:
                    response.close()
                    response.release_conn()
                # Its slot is reusable, but the exited cassette connection is not.
                assert pool.request("GET", "/", pool_timeout=0.1, retries=False).data == b"abcdef"
        finally:
            release.set()
            server.shutdown()
            worker.join(5)


@pytest.mark.parametrize("preload_content", [False, True])
@pytest.mark.parametrize("size", [0, 4])
def test_ignored_responses_return_connections_before_exit(tmp_path, httpbin, preload_content, size):
    urllib3 = pytest.importorskip("urllib3")
    with urllib3.PoolManager(maxsize=1, block=True) as pool:
        with vcr.use_cassette(str(tmp_path / "ignored.yaml"), ignore_localhost=True) as cassette:
            for _ in range(2):
                response = pool.request(
                    "GET",
                    f"{httpbin.url}/bytes/{size}",
                    preload_content=preload_content,
                    timeout=2,
                    pool_timeout=0.1,
                    retries=False,
                )
                assert not isinstance(response, VCRHTTPResponse)
                assert len(response.data) == size
                response.release_conn()
            assert len(cassette) == 0
        assert pool.request("GET", httpbin.url + "/bytes/4", pool_timeout=0.1, retries=False).status == 200


@pytest.mark.parametrize("module", ["httpx", "httpx2"])
@pytest.mark.parametrize("record_mode", ["all", "none"])
@pytest.mark.parametrize("ignore", ["hosts", "callback"])
@pytest.mark.parametrize("asynchronous", [False, True])
def test_ignored_httpx_response_is_left_for_the_client_to_stream(
    tmp_path,
    module,
    record_mode,
    ignore,
    asynchronous,
):
    httpx = pytest.importorskip(module)
    events = []

    class Stream(httpx.SyncByteStream, httpx.AsyncByteStream):
        def __iter__(self):
            for chunk in (b"abc", b"def"):
                events.append(chunk)
                yield chunk

        async def __aiter__(self):
            for chunk in self:
                yield chunk

        def close(self):
            events.append("closed")

        async def aclose(self):
            self.close()

    options = {
        "hosts": {"ignore_hosts": ["example.invalid"]},
        "callback": {"before_record_request": lambda request: None},
    }[ignore]
    use_cassette = vcr.use_cassette(str(tmp_path / "ignored.yaml"), record_mode=record_mode, **options)
    transport = httpx.MockTransport(lambda request: httpx.Response(200, stream=Stream()))
    request = httpx.Request("GET", "http://example.invalid/")

    def stream():
        with httpx.Client(transport=transport) as client:
            with use_cassette as cassette:
                response = client.send(request, stream=True)
                assert events == []
                chunks = response.iter_raw()
                assert next(chunks) == b"abc"
                assert events == [b"abc"]
                assert len(cassette) == 0
            assert list(chunks) == [b"def"]

    async def async_stream():
        async with httpx.AsyncClient(transport=transport) as client:
            with use_cassette as cassette:
                response = await client.send(request, stream=True)
                assert events == []
                chunks = response.aiter_raw()
                assert await anext(chunks) == b"abc"
                assert events == [b"abc"]
                assert len(cassette) == 0
            assert [chunk async for chunk in chunks] == [b"def"]

    if asynchronous:
        asyncio.run(async_stream())
    else:
        stream()
    assert events == [b"abc", b"def", "closed"]
