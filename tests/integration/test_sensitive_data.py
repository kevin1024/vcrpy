"""Check what a cassette actually stores, before any load hooks restore values."""

import asyncio
import gzip
import json
import socket

import pytest

import vcr
from vcr.request import Request

MARKER = "vcr-test-marker-4831"
PLACEHOLDER = "vcr-test-hidden-4831"


def check_saved(path, serializer):
    assert MARKER.encode() not in path.read_bytes()
    # Searching YAML alone misses bytes stored as base64 or compressed data.
    with vcr.use_cassette(str(path), serializer=serializer, record_mode="none") as saved:
        assert len(saved) == 1
        assert saved.requests[0].headers["X-Demo"] == PLACEHOLDER
        body = saved.responses[0]["body"]["string"]
        assert PLACEHOLDER.encode() in body
        assert MARKER.encode() not in body


@pytest.fixture(params=["urllib3", "requests", "httpx", "aiohttp"])
def fetch(request):
    headers = {"X-Demo": MARKER}
    if request.param == "urllib3":
        urllib3 = pytest.importorskip("urllib3")

        def get(url):
            with urllib3.PoolManager() as pool:
                return json.loads(pool.request("GET", url, headers=headers, retries=False, timeout=5).data)

    elif request.param == "requests":
        requests = pytest.importorskip("requests")

        def get(url):
            return requests.get(url, headers=headers, timeout=5).json()

    elif request.param == "httpx":
        httpx = pytest.importorskip("httpx")

        def get(url):
            return httpx.get(url, headers=headers, timeout=5).json()

    else:
        aiohttp = pytest.importorskip("aiohttp")

        async def download(url):
            async with aiohttp.ClientSession() as client, client.get(url, headers=headers, timeout=5) as r:
                return await r.json()

        def get(url):
            return asyncio.run(download(url))

    return get


@pytest.mark.parametrize("serializer", ["yaml", "json"])
@pytest.mark.parametrize("endpoint", ["get", "gzip", "deflate", "brotli"])
def test_sensitive_response_round_trip(tmp_path, httpbin, fetch, serializer, endpoint, monkeypatch):
    if endpoint == "brotli" and vcr.filters.brotli is None:
        pytest.skip("no brotli decoder")
    path = tmp_path / f"data.{serializer}"
    url = f"{httpbin.url}/{endpoint}"
    recorder = vcr.VCR(
        serializer=serializer,
        filter_sensitive_data={PLACEHOLDER: MARKER},
        decode_compressed_response=True,
    )
    with recorder.use_cassette(str(path)):
        recorded = fetch(url)
        assert recorded["headers"]["X-Demo"] == MARKER
    check_saved(path, serializer)

    def unexpected_connect(sock, address):
        pytest.fail(f"Playback attempted to connect to {address}")

    monkeypatch.setattr(socket.socket, "connect", unexpected_connect)
    with recorder.use_cassette(str(path), record_mode="none") as cassette:
        assert fetch(url) == recorded
        assert cassette.play_count == 1


@pytest.mark.parametrize("client", ["requests", "urllib3"])
def test_response_hook_sees_decoded_gzip_on_urllib3_2(tmp_path, httpbin, client):
    urllib3 = pytest.importorskip("urllib3", minversion="2")
    if client == "requests":
        requests = pytest.importorskip("requests")

    def hide(response):
        body = response["body"]["string"]
        response["body"]["string"] = body.replace(MARKER.encode(), PLACEHOLDER.encode())
        return response

    path = tmp_path / "hook.yaml"
    url = httpbin.url + "/gzip"
    headers = {"X-Demo": MARKER}
    with vcr.use_cassette(str(path), before_record_response=hide, filter_headers=[("X-Demo", PLACEHOLDER)]):
        if client == "requests":
            requests.get(url, headers=headers, timeout=5).raise_for_status()
        else:
            with urllib3.PoolManager() as pool:
                assert pool.request("GET", url, headers=headers, timeout=5, retries=False).status == 200
    check_saved(path, "yaml")


@pytest.mark.parametrize("client", ["requests", "urllib3"])
def test_sensitive_data_sees_decoded_gzip_without_decode_flag(tmp_path, httpbin, client):
    # filter_sensitive_data runs in a save hook; without
    # decode_compressed_response it must still find the value in a
    # compressed body, now that bodies are recorded as received.
    urllib3 = pytest.importorskip("urllib3", minversion="2")
    if client == "requests":
        requests = pytest.importorskip("requests")

    path = tmp_path / "sensitive.yaml"
    url = httpbin.url + "/gzip"
    headers = {"X-Demo": MARKER}
    recorder = vcr.VCR(filter_sensitive_data={PLACEHOLDER: MARKER})
    with recorder.use_cassette(str(path)):
        if client == "requests":
            recorded = requests.get(url, headers=headers, timeout=5).json()
        else:
            with urllib3.PoolManager() as pool:
                recorded = json.loads(pool.request("GET", url, headers=headers, retries=False).data)
    check_saved(path, "yaml")
    with recorder.use_cassette(str(path), record_mode="none"):
        if client == "requests":
            assert requests.get(url, headers=headers, timeout=5).json() == recorded
        else:
            with urllib3.PoolManager() as pool:
                replayed = json.loads(pool.request("GET", url, headers=headers, retries=False).data)
            assert replayed == recorded


def test_response_hook_leaving_body_alone_keeps_raw_gzip(tmp_path, httpbin):
    # A hook that does not change the body must not cost the raw
    # recording: the cassette keeps the compressed bytes and header.
    urllib3 = pytest.importorskip("urllib3", minversion="2")
    seen = []

    def peek(response):
        seen.append(response["body"]["string"])
        return response

    path = tmp_path / "raw.yaml"
    url = httpbin.url + "/gzip"
    with vcr.use_cassette(str(path), before_record_response=peek), urllib3.PoolManager() as pool:
        assert pool.request("GET", url, timeout=5, retries=False).status == 200
    assert seen and seen[0].startswith(b"{")
    with vcr.use_cassette(str(path), record_mode="none") as saved:
        body = saved.responses[0]["body"]["string"]
        headers = {name.lower(): values for name, values in saved.responses[0]["headers"].items()}
    assert body[:2] == b"\x1f\x8b"
    assert headers["content-encoding"] == ["gzip"]
    assert gzip.decompress(body) == seen[0]


@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize(
    "content_type",
    [
        "application/json",
        "Application/JSON; charset=UTF-8",
        "application/json; charset=utf-8",
        "Application/JSON",
        b"application/json",
        b"application/json; charset=utf-8",
    ],
)
def test_filter_json_on_disk(tmp_path, nested, content_type):
    path = tmp_path / "post.yaml"
    item = {"token": MARKER, "other": "keep"}
    data = {"items": [item]} if nested else item
    req = Request(
        "POST",
        "https://example.invalid/",
        json.dumps(data).encode(),
        {"Content-Type": content_type},
    )
    with vcr.use_cassette(
        str(path),
        filter_post_data_parameters=["token"],
        filter_nested_post_data_parameters=nested,
    ) as cassette:
        cassette.append(
            req,
            {"body": {"string": b"ok"}, "headers": {}, "status": {"code": 200, "message": "OK"}},
        )
    with vcr.use_cassette(str(path), record_mode="none") as saved:
        body = json.loads(saved.requests[0].body)
        assert body == ({"items": [{"other": "keep"}]} if nested else {"other": "keep"})
    assert MARKER.encode() not in path.read_bytes()


@pytest.mark.parametrize("client", ["requests", "httpx"])
def test_json_post_with_charset_matches_after_filtering(tmp_path, httpbin, client):
    post = pytest.importorskip(client).post
    path = tmp_path / "post.yaml"
    recorder = vcr.VCR(filter_post_data_parameters=["token"], match_on=["method", "uri", "body"])

    def send(token):
        return post(
            httpbin.url + "/status/204",
            json={"token": token, "other": "keep"},
            headers={"Content-Type": "application/json; charset=utf-8"},
            timeout=5,
        )

    with recorder.use_cassette(str(path)):
        assert send(MARKER).status_code == 204
    assert MARKER.encode() not in path.read_bytes()
    with vcr.use_cassette(str(path), record_mode="none") as saved:
        assert json.loads(saved.requests[0].body) == {"other": "keep"}
    with recorder.use_cassette(str(path), record_mode="none") as cassette:
        assert send("different-token").status_code == 204
        assert cassette.play_count == 1


@pytest.mark.parametrize("serializer", ["yaml", "json"])
def test_filter_preserves_response_body_metadata(tmp_path, serializer):
    path = tmp_path / f"metadata.{serializer}"
    recorder = vcr.VCR(serializer=serializer, filter_sensitive_data={PLACEHOLDER: MARKER})
    response = {
        "status": {"code": 200, "message": "OK"},
        "headers": {},
        "body": {"string": MARKER.encode(), "encoding": "utf-8"},
    }
    with recorder.use_cassette(str(path)) as cassette:
        cassette.append(Request("GET", "https://example.invalid/", None, {}), response)
    with vcr.use_cassette(str(path), serializer=serializer, record_mode="none") as saved:
        assert saved.responses[0]["body"] == {"string": PLACEHOLDER.encode(), "encoding": "utf-8"}
