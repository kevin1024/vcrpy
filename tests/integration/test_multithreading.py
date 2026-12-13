"""One cassette shared by workers. Join all workers before leaving the cassette."""

import http.client
import json
import socket
import ssl
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event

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


@pytest.fixture(params=["urllib3", "requests", "httpx"])
def get(request):
    if request.param == "requests":
        requests = pytest.importorskip("requests")

        def fetch(url):
            return requests.get(url, timeout=5).json()

        yield fetch
    elif request.param == "httpx":
        httpx = pytest.importorskip("httpx")
        context = ssl.create_default_context(cafile=pytest_httpbin.certs.where())
        with httpx.Client(verify=context, timeout=5) as client:

            def fetch(url):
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


def test_two_workers_compete_for_last_response(tmp_path, httpbin, get, monkeypatch):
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
