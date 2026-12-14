"""Concurrent HTTP requests with shared and independent cassettes."""

import asyncio
import http.client
import json
import socket
import ssl
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from urllib.parse import urlsplit

import pytest
import pytest_httpbin

import vcr
from vcr.errors import CannotOverwriteExistingCassetteException
from vcr.patch import force_reset


def concurrent_get(get, urls):
    start = Barrier(len(urls), timeout=10)

    def worker(url):
        start.wait()
        return get(url)

    with ThreadPoolExecutor(max_workers=len(urls)) as workers:
        return list(workers.map(worker, urls, timeout=30))


def stdlib_get(url):
    parts = urlsplit(url)
    if parts.scheme == "https":
        context = ssl.create_default_context(cafile=pytest_httpbin.certs.where())
        conn = http.client.HTTPSConnection(parts.netloc, context=context, timeout=5)
    else:
        conn = http.client.HTTPConnection(parts.netloc, timeout=5)
    try:
        conn.request("GET", parts.path + ("?" + parts.query if parts.query else ""))
        return json.loads(conn.getresponse().read())
    finally:
        conn.close()


@pytest.fixture(params=["urllib3", "requests", "httpx", "http.client"])
def get(request):
    if request.param == "http.client":
        yield stdlib_get
    elif request.param == "requests":
        requests = pytest.importorskip("requests")

        def fetch(url):
            return requests.get(url, timeout=5).json()

        yield fetch
    elif request.param == "httpx":
        httpx = pytest.importorskip("httpx")
        with httpx.Client(timeout=5) as client:

            def fetch(url):
                if url.startswith("https:"):
                    # httpcore sets ALPN protocols on the context at each handshake.
                    # Give simultaneous handshakes separate SSL contexts.
                    context = ssl.create_default_context(cafile=pytest_httpbin.certs.where())
                    return httpx.get(url, verify=context, timeout=5).json()
                return client.get(url).json()

            yield fetch
    else:
        urllib3 = pytest.importorskip("urllib3")
        # More workers than slots. Reuse the same pool across cassette boundaries.
        with urllib3.PoolManager(maxsize=2, block=True, ca_certs=pytest_httpbin.certs.where()) as pool:

            def fetch(url):
                response = pool.request("GET", url, timeout=5, pool_timeout=5, retries=False)
                return json.loads(response.data)

            yield fetch


def block_network(monkeypatch):
    def unexpected_connect(sock, address):
        pytest.fail(f"Playback connected to {address}")

    monkeypatch.setattr(socket.socket, "connect", unexpected_connect)


def test_concurrent_record_and_replay(tmp_path, httpbin_both, get, monkeypatch):
    path = str(tmp_path / "queries.yaml")
    urls = [f"{httpbin_both.url}/get?i={i}" for i in range(6)]
    with vcr.use_cassette(path) as cassette:
        recorded = concurrent_get(get, urls)
        assert [r["args"]["i"] for r in recorded] == list(map(str, range(len(urls))))
        assert sorted(r.uri for r in cassette.requests) == urls

    block_network(monkeypatch)
    with vcr.use_cassette(path, record_mode="none") as cassette:
        assert concurrent_get(get, urls[::-1]) == recorded[::-1]
        assert cassette.play_count == len(urls)
        assert cassette.all_played


def test_concurrent_identical_requests(tmp_path, httpbin, get, monkeypatch):
    path = str(tmp_path / "uuids.yaml")
    urls = [httpbin.url + "/uuid"] * 6
    with vcr.use_cassette(path, record_mode="all"):
        recorded = concurrent_get(get, urls)
    expected = sorted(r["uuid"] for r in recorded)
    assert len(set(expected)) == len(urls)

    block_network(monkeypatch)
    with vcr.use_cassette(path, record_mode="none") as cassette:
        replayed = concurrent_get(get, urls)
        assert sorted(r["uuid"] for r in replayed) == expected
        assert cassette.play_count == len(urls)
        with pytest.raises(CannotOverwriteExistingCassetteException):
            get(urls[0])


def test_concurrent_repeats(tmp_path, httpbin, get, monkeypatch):
    path = str(tmp_path / "repeat.yaml")
    url = httpbin.url + "/uuid"
    with vcr.use_cassette(path):
        recorded = get(url)
        get(httpbin.url + "/get")

    block_network(monkeypatch)
    with vcr.use_cassette(path, allow_playback_repeats=True, drop_unused_requests=True) as cassette:
        assert concurrent_get(get, [url] * 8) == [recorded] * 8
        assert cassette.play_count == 8

    with vcr.use_cassette(path, record_mode="none") as cassette:
        assert len(cassette) == 1
        assert get(url) == recorded


def test_concurrent_new_episodes(tmp_path, httpbin, get, monkeypatch):
    path = str(tmp_path / "mixed.yaml")
    urls = [f"{httpbin.url}/get?i={i}" for i in range(6)]
    with vcr.use_cassette(path):
        concurrent_get(get, urls[::2])

    with vcr.use_cassette(path, record_mode="new_episodes") as cassette:
        results = concurrent_get(get, urls)
        assert cassette.play_count == 3
        assert len(cassette) == len(urls)

    block_network(monkeypatch)
    with vcr.use_cassette(path, record_mode="none"):
        assert concurrent_get(get, urls) == results


def test_overlapping_resets_restore_classes_after_last_worker(tmp_path):
    original = http.client.HTTPConnection
    entered = Event()
    release = Event()

    def worker():
        with force_reset():
            entered.set()
            assert release.wait(timeout=5)
            assert http.client.HTTPConnection is original

    with vcr.use_cassette(str(tmp_path / "reset.yaml")), ThreadPoolExecutor(1) as workers:
        patched = http.client.HTTPConnection
        with force_reset():
            future = workers.submit(worker)
            assert entered.wait(timeout=5)
        release.set()
        future.result(timeout=5)
        assert http.client.HTTPConnection is patched
    assert http.client.HTTPConnection is original


@pytest.mark.parametrize("client", ["aiohttp", "tornado"])
def test_two_event_loops_compete_for_last_response(tmp_path, httpbin, client, monkeypatch):
    if client == "aiohttp":
        aiohttp = pytest.importorskip("aiohttp")

        async def fetch(url):
            async with aiohttp.ClientSession() as session, session.get(url, timeout=5) as response:
                return await response.json()

    else:
        tornado = pytest.importorskip("tornado.httpclient")

        async def fetch(url):
            session = tornado.AsyncHTTPClient(force_instance=True)
            try:
                return json.loads((await session.fetch(url, request_timeout=5)).body)
            finally:
                session.close()

    check_last_response(tmp_path, httpbin, lambda url: asyncio.run(fetch(url)), monkeypatch)


def test_two_workers_compete_for_last_response(tmp_path, httpbin, get, monkeypatch):
    check_last_response(tmp_path, httpbin, get, monkeypatch)


def check_last_response(tmp_path, httpbin, get, monkeypatch):
    path = str(tmp_path / "last.yaml")
    url = httpbin.url + "/uuid"
    with vcr.use_cassette(path):
        recorded = get(url)

    block_network(monkeypatch)
    with vcr.use_cassette(path, record_mode="none") as cassette:
        # Both callers see an available response before either can claim it.
        can_play = cassette.can_play_response_for
        ready = Barrier(2, timeout=5)

        def check(request):
            available = can_play(request)
            ready.wait()
            return available

        def fetch(url):
            try:
                return get(url)
            except CannotOverwriteExistingCassetteException as exc:
                return exc.reason

        monkeypatch.setattr(cassette, "can_play_response_for", check)
        results = concurrent_get(fetch, [url, url])
        assert recorded in results
        assert "already_played" in results
        assert cassette.play_count == 1


def test_misses_do_not_exhaust_pool(tmp_path, httpbin, get, monkeypatch):
    path = str(tmp_path / "misses.yaml")
    url = httpbin.url + "/uuid"
    with vcr.use_cassette(path):
        recorded = get(url)

    with monkeypatch.context() as patches:
        block_network(patches)
        with vcr.use_cassette(path, record_mode="none") as cassette:

            def miss(url):
                with pytest.raises(CannotOverwriteExistingCassetteException):
                    get(url)

            concurrent_get(miss, [httpbin.url + "/get"] * 6)
            assert get(url) == recorded
            assert cassette.play_count == 1

    assert get(url) != recorded


@pytest.mark.parametrize("first_out", [0, 1])
def test_independent_cassettes(tmp_path, httpbin, get, monkeypatch, first_out):
    """Both threads request the same URL. Either cassette can close first."""
    paths = [str(tmp_path / f"{i}.yaml") for i in range(2)]
    url = httpbin.url + "/uuid"
    expected = []
    for path in paths:
        with vcr.use_cassette(path):
            expected.append(get(url))
    assert expected[0] != expected[1]

    entered = Event()
    together = Barrier(2, timeout=5)
    finished = Event()

    def replay(i):
        if i:
            assert entered.wait(timeout=5)
        with vcr.use_cassette(paths[i], record_mode="none", allow_playback_repeats=True) as cassette:
            entered.set()
            together.wait()
            result = get(url)
            together.wait()
            if i != first_out:
                assert finished.wait(timeout=5)
                assert get(url) == expected[i]
            count = cassette.play_count
        finished.set()
        return result, count

    with monkeypatch.context() as patches:
        block_network(patches)
        with ThreadPoolExecutor(2) as workers:
            results = list(workers.map(replay, range(2), timeout=20))
        assert results[first_out] == (expected[first_out], 1)
        assert results[1 - first_out] == (expected[1 - first_out], 2)
    assert get(url) not in expected


def test_independent_recordings(tmp_path, httpbin, get, monkeypatch):
    paths = [str(tmp_path / f"thread-{i}.yaml") for i in range(4)]
    urls = [f"{httpbin.url}/get?i={i}" for i in range(len(paths))]
    together = Barrier(len(paths), timeout=10)

    def record(i):
        with vcr.use_cassette(paths[i]) as cassette:
            together.wait()
            result = get(urls[i])
            together.wait()
            assert [r.uri for r in cassette.requests] == [urls[i]]
            return result

    with ThreadPoolExecutor(len(paths)) as workers:
        recorded = list(workers.map(record, range(len(paths)), timeout=30))

    block_network(monkeypatch)
    for path, url, result in zip(paths, urls, recorded, strict=True):
        with vcr.use_cassette(path, record_mode="none"):
            assert get(url) == result


def test_unbound_worker_with_multiple_cassettes(tmp_path, httpbin, get, monkeypatch):
    block_network(monkeypatch)
    entered = Event()
    release = Event()

    def worker():
        with vcr.use_cassette(str(tmp_path / "worker.yaml"), record_mode="none"):
            entered.set()
            assert release.wait(timeout=10)

    with vcr.use_cassette(str(tmp_path / "main.yaml")), ThreadPoolExecutor(2) as workers:
        future = workers.submit(worker)
        try:
            assert entered.wait(timeout=5)
            with pytest.raises(RuntimeError, match="Open a cassette in this thread"):
                workers.submit(get, httpbin.url + "/get").result(timeout=5)
        finally:
            release.set()
        future.result(timeout=5)


def test_incompatible_patchers_leave_first_cassette_active(tmp_path):
    def worker():
        with vcr.use_cassette(str(tmp_path / "worker.yaml"), skip_patchers=["httplib"]):
            pytest.fail("Changed the patches used by the other thread")

    with vcr.use_cassette(str(tmp_path / "main.yaml")) as cassette, ThreadPoolExecutor(1) as workers:
        with pytest.raises(ValueError, match="skip_patchers"):
            workers.submit(worker).result(timeout=5)
        assert http.client.HTTPConnection.cassette is cassette


def test_replay_during_urllib3_recording(tmp_path, httpbin, get, monkeypatch):
    urllib3 = pytest.importorskip("urllib3")
    entered = Event()
    release = Event()
    original = urllib3.connection.HTTPConnection.request

    def request(*args, **kwargs):
        entered.set()
        assert release.wait(timeout=10)
        return original(*args, **kwargs)

    path = str(tmp_path / "replay.yaml")
    url = httpbin.url + "/uuid"
    with vcr.use_cassette(path):
        expected = get(url)
    monkeypatch.setattr(urllib3.connection.HTTPConnection, "request", request)

    def record():
        with vcr.use_cassette(str(tmp_path / "urllib3.yaml")), urllib3.PoolManager() as pool:
            return pool.request("GET", url, retries=False, timeout=5).status

    with (
        vcr.use_cassette(path, record_mode="none"),
        ThreadPoolExecutor(1) as workers,
    ):
        future = workers.submit(record)
        try:
            assert entered.wait(timeout=5)
            with monkeypatch.context() as patches:
                block_network(patches)
                assert get(url) == expected
        finally:
            release.set()
        assert future.result(timeout=5) == 200


def test_stdlib_replay_during_reset(tmp_path, httpbin_both, monkeypatch):
    path = str(tmp_path / "stdlib.yaml")
    url = httpbin_both.url + "/uuid"
    with vcr.use_cassette(path):
        recorded = stdlib_get(url)
    block_network(monkeypatch)
    with vcr.use_cassette(path, record_mode="none"), ThreadPoolExecutor(1) as workers, force_reset():
        assert workers.submit(stdlib_get, url).result(timeout=5) == recorded


@pytest.mark.parametrize("method", ["request", "putrequest"])
def test_request_keeps_its_cassette_until_getresponse(tmp_path, httpbin, monkeypatch, method):
    outer = str(tmp_path / "outer.yaml")
    inner = str(tmp_path / "inner.yaml")
    url = httpbin.url + "/uuid"
    with vcr.use_cassette(outer):
        expected = stdlib_get(url)
    with vcr.use_cassette(inner):
        assert stdlib_get(url) != expected

    block_network(monkeypatch)
    with vcr.use_cassette(outer, record_mode="none"), ThreadPoolExecutor(1) as workers:
        conn = http.client.HTTPConnection(urlsplit(url).netloc)
        try:
            workers.submit(getattr(conn, method), "GET", "/uuid").result(timeout=5)
            if method == "putrequest":
                workers.submit(conn.endheaders).result(timeout=5)
            with vcr.use_cassette(inner, record_mode="none") as cassette:
                response = workers.submit(conn.getresponse).result(timeout=5)
                assert json.loads(response.read()) == expected
                assert cassette.play_count == 0
        finally:
            conn.close()


def test_late_reset_exit_after_cassette(tmp_path):
    original = http.client.HTTPConnection
    urllib3 = pytest.importorskip("urllib3")
    original_urllib3 = urllib3.connection.HTTPConnection
    window = force_reset()
    try:
        with vcr.use_cassette(str(tmp_path / "late.yaml")):
            window.__enter__()
    finally:
        window.__exit__(None, None, None)
    assert http.client.HTTPConnection is original
    assert urllib3.connection.HTTPConnection is original_urllib3


def test_nested_skip_patchers_keeps_outer_cassette(tmp_path, httpbin, monkeypatch):
    httpx = pytest.importorskip("httpx")
    block_network(monkeypatch)
    with (
        vcr.use_cassette(str(tmp_path / "outer.yaml"), record_mode="none") as outer,
        vcr.use_cassette(str(tmp_path / "inner.yaml"), skip_patchers=["httplib", "httpx"]),
    ):
        assert http.client.HTTPConnection.cassette is outer
        with pytest.raises(CannotOverwriteExistingCassetteException) as exc:
            httpx.get(httpbin.url)
        assert exc.value.cassette is outer


def test_outer_reset_ends_during_inner_cassette(tmp_path):
    httpx = pytest.importorskip("httpx")
    original = httpx.HTTPTransport.handle_request
    with vcr.use_cassette(str(tmp_path / "outer.yaml")):
        patched = httpx.HTTPTransport.handle_request
        window = force_reset()
        window.__enter__()
        assert httpx.HTTPTransport.handle_request is original
        with vcr.use_cassette(str(tmp_path / "inner.yaml")):
            inner = httpx.HTTPTransport.handle_request
            window.__exit__(None, None, None)
            assert httpx.HTTPTransport.handle_request is inner
        assert httpx.HTTPTransport.handle_request is patched
    assert httpx.HTTPTransport.handle_request is original


def test_read_play_count_during_playback(monkeypatch):
    cassette = vcr.cassette.Cassette("counts")
    # Isolate claiming distinct responses from the cost of matching them.
    monkeypatch.setattr(cassette, "_responses", lambda i: iter([(i, "ok")]))
    start = Barrier(2, timeout=5)

    def play():
        start.wait()
        for i in range(2000):
            cassette.play_response(i)

    with ThreadPoolExecutor(1) as workers:
        future = workers.submit(play)
        start.wait()
        previous = 0
        for _ in range(100):
            current = cassette.play_count
            assert previous <= current <= 2000
            previous = current
        future.result(timeout=5)
    assert cassette.play_count == 2000
    cassette.rewind()
    assert cassette.play_count == 0


def test_preexisting_http_wrapper_cannot_bypass_cassette(tmp_path, monkeypatch):
    class Wrapped(http.client.HTTPConnection):
        pass

    monkeypatch.setattr(http.client, "HTTPConnection", Wrapped)
    block_network(monkeypatch)
    with vcr.use_cassette(str(tmp_path / "wrapped.yaml"), record_mode="none"):
        with pytest.raises(CannotOverwriteExistingCassetteException):
            stdlib_get("http://127.0.0.1:1/test")
        http.client.HTTPConnection = http.client.HTTPConnection
    assert http.client.HTTPConnection is Wrapped


def test_reset_patchers_restores_current_thread_only(tmp_path):
    from contextlib import ExitStack

    from vcr.patch import reset_patchers

    urllib3 = pytest.importorskip("urllib3")
    real = http.client.HTTPConnection, urllib3.HTTPConnectionPool.ConnectionCls
    with vcr.use_cassette(str(tmp_path / "reset.yaml")):
        with ExitStack() as stack:
            for patcher in reset_patchers():
                stack.enter_context(patcher)
            assert (http.client.HTTPConnection, urllib3.HTTPConnectionPool.ConnectionCls) == real
        assert http.client.HTTPConnection is not real[0]


def test_no_fallback_after_independent_cassette_exits(tmp_path, monkeypatch):
    entered = Event()
    release = Event()

    remaining = str(tmp_path / "remaining.yaml")

    def worker():
        with vcr.use_cassette(remaining, skip_patchers=["httpx", "aiohttp"]) as cassette:
            entered.set()
            assert release.wait(timeout=10)
            assert len(cassette) == 0

    block_network(monkeypatch)
    with ThreadPoolExecutor(1) as workers:
        try:
            with vcr.use_cassette(str(tmp_path / "first.yaml"), skip_patchers=["aiohttp", "httpx"]):
                future = workers.submit(worker)
                assert entered.wait(timeout=5)
            with pytest.raises(RuntimeError, match="Open a cassette in this thread"):
                stdlib_get("http://127.0.0.1:1/test")
        finally:
            release.set()
            future.result(timeout=5)


def test_stale_connection_after_exit(tmp_path):
    with vcr.use_cassette(str(tmp_path / "stale.yaml")):
        conn = http.client.HTTPConnection("example.invalid")
    with pytest.raises(RuntimeError, match="no active cassette"):
        conn.request("GET", "/")
    with (
        vcr.use_cassette(str(tmp_path / "unrelated.yaml")),
        pytest.raises(RuntimeError, match="no active cassette"),
    ):
        conn.request("GET", "/")


def test_httplib2_stays_patched_across_worker_reset_and_nesting(tmp_path, monkeypatch):
    from vcr.patch import reset_connections

    httplib2 = pytest.importorskip("httplib2")
    entered = Event()
    release = Event()

    def worker():
        with reset_connections():
            entered.set()
            assert release.wait(timeout=10)

    def check(cassette):
        with pytest.raises(CannotOverwriteExistingCassetteException) as exc:
            httplib2.Http(proxy_info=None).request("https://127.0.0.1:1/test")
        assert exc.value.cassette is cassette

    block_network(monkeypatch)
    with (
        vcr.use_cassette(str(tmp_path / "outer.yaml"), record_mode="none") as outer,
        ThreadPoolExecutor(1) as pool,
    ):
        future = pool.submit(worker)
        try:
            assert entered.wait(timeout=5)
            check(outer)
            with vcr.use_cassette(str(tmp_path / "inner.yaml"), record_mode="none") as inner:
                release.set()
                future.result(timeout=5)
                check(inner)
            check(outer)
        finally:
            release.set()


def test_abandoned_owner_does_not_capture_new_requests(tmp_path):
    original = http.client.HTTPConnection
    abandoned = vcr.use_cassette(str(tmp_path / "abandoned.yaml"))
    with ThreadPoolExecutor(1) as pool:
        pool.submit(abandoned.__enter__).result(timeout=5)
    try:
        with pytest.raises(RuntimeError, match="thread that opened this cassette"):
            _ = http.client.HTTPConnection.cassette
        with vcr.use_cassette(str(tmp_path / "new.yaml"), skip_patchers=["httpx"]) as cassette:
            assert http.client.HTTPConnection.cassette is cassette
    finally:
        abandoned.__exit__(None, None, None)
    assert http.client.HTTPConnection is original


def test_force_reset_does_not_unpatch_httpx_in_other_threads(tmp_path, httpbin, monkeypatch):
    httpx = pytest.importorskip("httpx")
    original = httpx.HTTPTransport.handle_request
    block_network(monkeypatch)
    with (
        vcr.use_cassette(str(tmp_path / "httpx.yaml"), record_mode="none"),
        ThreadPoolExecutor(1) as workers,
        force_reset(),
    ):
        assert httpx.HTTPTransport.handle_request is original
        with pytest.raises(CannotOverwriteExistingCassetteException):
            workers.submit(httpx.get, httpbin.url).result(timeout=5)


def test_worker_exit_keeps_connections_in_use_by_outer_cassette(tmp_path, httpbin, monkeypatch):
    entered = Event()
    release = Event()
    url = httpbin.url + "/uuid"
    path = str(tmp_path / "outer.yaml")

    def worker():
        with vcr.use_cassette(str(tmp_path / "worker.yaml")):
            entered.set()
            assert release.wait(timeout=10)

    with vcr.use_cassette(path):
        expected = stdlib_get(url)
    block_network(monkeypatch)
    original = http.client.HTTPConnection
    with vcr.use_cassette(path, record_mode="none") as outer, ThreadPoolExecutor(1) as workers:
        try:
            with vcr.use_cassette(str(tmp_path / "inner.yaml")):
                future = workers.submit(worker)
                assert entered.wait(timeout=5)
            # The worker keeps the inner connection class installed here.
            conn = http.client.HTTPConnection(urlsplit(url).netloc)
        finally:
            release.set()
        future.result(timeout=5)
        try:
            conn.request("GET", "/uuid")
            assert json.loads(conn.getresponse().read()) == expected
            assert outer.play_count == 1
        finally:
            conn.close()
    assert http.client.HTTPConnection is original
