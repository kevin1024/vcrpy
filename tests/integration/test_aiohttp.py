import io
import json
import logging
import ssl
import urllib.parse

import pytest
import pytest_httpbin.certs
import yarl

import vcr
from vcr.request import Request
from vcr.stubs.aiohttp_stubs import MockStream, build_response

asyncio = pytest.importorskip("asyncio")
aiohttp = pytest.importorskip("aiohttp")


from .aiohttp_utils import LONG_LINE_BODY, aiohttp_app, aiohttp_request  # noqa: E402

HTTPBIN_SSL_CONTEXT = ssl.create_default_context(cafile=pytest_httpbin.certs.where())


def run_in_loop(fn):
    async def wrapper():
        return await fn(asyncio.get_running_loop())

    return asyncio.run(wrapper())


def request(method, url, output="text", **kwargs):
    def run(loop):
        return aiohttp_request(loop, method, url, output=output, **kwargs)

    return run_in_loop(run)


def get(url, output="text", **kwargs):
    return request("GET", url, output=output, **kwargs)


def post(url, output="text", **kwargs):
    return request("POST", url, output="text", **kwargs)


@pytest.mark.online
def test_status(tmpdir, httpbin):
    url = httpbin.url

    with vcr.use_cassette(str(tmpdir.join("status.yaml"))):
        response, _ = get(url)

    with vcr.use_cassette(str(tmpdir.join("status.yaml"))) as cassette:
        cassette_response, _ = get(url)
        assert cassette_response.status == response.status
        assert cassette.play_count == 1


@pytest.mark.online
@pytest.mark.parametrize("auth", [None, aiohttp.BasicAuth("vcrpy", "test")])
def test_headers(tmpdir, auth, httpbin):
    url = httpbin.url
    with vcr.use_cassette(str(tmpdir.join("headers.yaml"))):
        response, _ = get(url, auth=auth)

    with vcr.use_cassette(str(tmpdir.join("headers.yaml"))) as cassette:
        if auth is not None:
            request = cassette.requests[0]
            assert "AUTHORIZATION" in request.headers
        cassette_response, _ = get(url, auth=auth)
        assert cassette_response.headers.items() == response.headers.items()
        assert cassette.play_count == 1
        assert "istr" not in cassette.data[0]
        assert "yarl.URL" not in cassette.data[0]


def test_replayed_response_exposes_raw_headers():
    vcr_request = Request("GET", "https://example.com", None, {})
    vcr_response = {
        "status": {"code": 200, "message": "OK"},
        "headers": {"Content-Type": ["text/plain"], "X-Repeated": ["first", "second"]},
        "body": {"string": b"response"},
    }

    async def build():
        # A replayed response's stream needs a running event loop.
        return build_response(vcr_request, vcr_response, [])

    response = asyncio.run(build())

    assert response.raw_headers == (
        (b"Content-Type", b"text/plain"),
        (b"X-Repeated", b"first"),
        (b"X-Repeated", b"second"),
    )


@pytest.mark.online
def test_case_insensitive_headers(tmpdir, httpbin):
    url = httpbin.url

    with vcr.use_cassette(str(tmpdir.join("whatever.yaml"))):
        _, _ = get(url)

    with vcr.use_cassette(str(tmpdir.join("whatever.yaml"))) as cassette:
        cassette_response, _ = get(url)
        assert "Content-Type" in cassette_response.headers
        assert "content-type" in cassette_response.headers
        assert cassette.play_count == 1


@pytest.mark.online
def test_text(tmpdir, httpbin):
    url = httpbin.url

    with vcr.use_cassette(str(tmpdir.join("text.yaml"))):
        _, response_text = get(url)

    with vcr.use_cassette(str(tmpdir.join("text.yaml"))) as cassette:
        _, cassette_response_text = get(url)
        assert cassette_response_text == response_text
        assert cassette.play_count == 1


@pytest.mark.online
def test_json(tmpdir, httpbin):
    url = httpbin.url + "/json"
    headers = {"Content-Type": "application/json"}

    with vcr.use_cassette(str(tmpdir.join("json.yaml"))):
        _, response_json = get(url, output="json", headers=headers)

    with vcr.use_cassette(str(tmpdir.join("json.yaml"))) as cassette:
        _, cassette_response_json = get(url, output="json", headers=headers)
        assert cassette_response_json == response_json
        assert cassette.play_count == 1


@pytest.mark.online
def test_binary(tmpdir, httpbin):
    url = httpbin.url + "/image/png"
    with vcr.use_cassette(str(tmpdir.join("binary.yaml"))):
        _, response_binary = get(url, output="raw")

    with vcr.use_cassette(str(tmpdir.join("binary.yaml"))) as cassette:
        _, cassette_response_binary = get(url, output="raw")
        assert cassette_response_binary == response_binary
        assert cassette.play_count == 1


@pytest.mark.online
@pytest.mark.parametrize(
    "output",
    ["stream", "stream_chunked", "stream_any", "stream_chunks", "stream_lines", "stream_until"],
)
@pytest.mark.parametrize(
    "path",
    [
        "",
        # One 100 KiB line (``/range`` has no newlines), past the 64 KiB line
        # limit of ``asyncio.StreamReader``.
        "/range/102400",
    ],
)
def test_stream(tmpdir, httpbin, output, path):
    # Exercises the streaming surface (``content.read``, ``readline``, ``readuntil``
    # and the ``iter_*`` helpers) that ``MockStream`` must keep providing across
    # aiohttp versions, both while recording and on replay.
    url = httpbin.url + path

    with vcr.use_cassette(str(tmpdir.join("stream.yaml"))) as cassette:
        response, body = get(url, output=output)
        assert response.status == 200
        assert body
        assert body == cassette.responses[0]["body"]["string"]
        assert isinstance(response.content, aiohttp.StreamReader)

    with vcr.use_cassette(str(tmpdir.join("stream.yaml"))) as cassette:
        response, cassette_body = get(url, output=output)
        assert cassette_body == body
        assert cassette.play_count == 1
        assert isinstance(response.content, aiohttp.StreamReader)


@pytest.mark.online
@pytest.mark.parametrize("method, path", [("GET", "/status/204"), ("GET", "/status/304"), ("HEAD", "/get")])
def test_bodiless_response_content_after_close(tmpdir, httpbin, method, path):
    # aiohttp gives bodiless responses a stream that stays readable (b"") after
    # the response is closed; recording must not swap it for one that raises.
    url = httpbin.url + path

    def read_content(response):
        async def go(loop):
            return await response.content.read()

        return run_in_loop(go)

    with vcr.use_cassette(str(tmpdir.join("bodiless.yaml"))):
        response, _ = request(method, url, output="raw")
        assert read_content(response) == b""

    with vcr.use_cassette(str(tmpdir.join("bodiless.yaml"))) as cassette:
        response, _ = request(method, url, output="raw")
        assert read_content(response) == b""
        assert cassette.play_count == 1


POST_DATA = {"key1": "value1", "key2": "value2"}


@pytest.mark.online
@pytest.mark.parametrize(
    "kwargs",
    [
        {"data": POST_DATA},
        {"json": POST_DATA},
        {"data": POST_DATA, "json": None},
        {"data": None, "json": POST_DATA},
    ],
)
def test_post(tmpdir, kwargs, caplog, httpbin):
    caplog.set_level(logging.INFO)
    url = httpbin.url + "/post"
    with vcr.use_cassette(str(tmpdir.join("post.yaml"))):
        _, response_json = post(url, **kwargs)

    with vcr.use_cassette(str(tmpdir.join("post.yaml"))) as cassette:
        request = cassette.requests[0]
        assert request.body == POST_DATA
        _, cassette_response_json = post(url, **kwargs)
        assert cassette_response_json == response_json
        assert cassette.play_count == 1

    assert next(
        (
            log
            for log in caplog.records
            if log.getMessage() == f"<Request (POST) {url}> not in cassette, sending to real server"
        ),
        None,
    ), "Log message not found."


@pytest.mark.online
def test_post_data_plus_json_error(tmpdir, httpbin):
    url = httpbin.url + "/post"
    with (
        vcr.use_cassette(str(tmpdir.join("post.yaml"))) as cassette,
        pytest.raises(ValueError, match="data and json parameters can not be used at the same time"),
    ):
        post(url, data=POST_DATA, json=POST_DATA)
    assert cassette.requests == []


@pytest.mark.online
@pytest.mark.parametrize("as_pairs", [False, True], ids=["dict", "pairs"])
def test_post_file_upload(tmpdir, httpbin, as_pairs):
    # An open file as a form field value used to crash recording, since it
    # can't be copied or written to the cassette (#737).
    url = httpbin.url + "/post"
    upload = tmpdir.join("upload.txt")
    upload.write_binary(b"file contents")

    def upload_file():
        with upload.open("rb") as f:
            data = [("file", f)] if as_pairs else {"file": f}
            return post(url, data=data)

    with vcr.use_cassette(str(tmpdir.join("upload.yaml"))):
        _, response_json = upload_file()
    # The whole file still reaches the server.
    assert json.loads(response_json)["files"] == {"file": "file contents"}

    with vcr.use_cassette(str(tmpdir.join("upload.yaml"))) as cassette:
        assert dict(cassette.requests[0].body) == {"file": b"file contents"}
        _, cassette_response_json = upload_file()
        assert cassette_response_json == response_json
        assert cassette.play_count == 1


@pytest.mark.online
def test_post_form_data(tmpdir, httpbin):
    # A FormData can't be written to a cassette, so saving it used to fail.
    url = httpbin.url + "/post"
    upload = tmpdir.join("upload.txt")
    upload.write_binary(b"file contents")
    cassette_file = str(tmpdir.join("form_data.yaml"))
    options = {"filter_post_data_parameters": ["token"], "match_on": ["method", "uri", "body"]}

    def post_form(name):
        with upload.open("rb") as f:
            form = aiohttp.FormData({"token": "secret", "name": name})
            form.add_field("tag", "a")
            form.add_field("tag", "b")
            form.add_field("file", f)
            return post(url, data=form)

    with vcr.use_cassette(cassette_file, **options):
        _, response_json = post_form("vcr")
    # The whole form still reaches the server.
    response = json.loads(response_json)
    assert response["form"] == {"token": "secret", "name": "vcr", "tag": ["a", "b"]}
    assert response["files"] == {"file": "file contents"}

    with vcr.use_cassette(cassette_file, **options) as cassette:
        assert cassette.requests[0].body == {"name": "vcr", "tag": ["a", "b"], "file": b"file contents"}
        _, cassette_response_json = post_form("vcr")
        assert cassette_response_json == response_json
        assert cassette.play_count == 1
        with pytest.raises(vcr.errors.CannotOverwriteExistingCassetteException):
            post_form("other")


@pytest.mark.online
def test_params(tmpdir, httpbin):
    url = httpbin.url + "/get?d=d"
    headers = {"Content-Type": "application/json"}
    params = {"a": 1, "b": 2, "c": "c"}

    with vcr.use_cassette(str(tmpdir.join("get.yaml"))) as cassette:
        _, response_json = get(url, output="json", params=params, headers=headers)
        assert response_json["args"] == {"a": "1", "b": "2", "c": "c", "d": "d"}

    with vcr.use_cassette(str(tmpdir.join("get.yaml"))) as cassette:
        _, cassette_response_json = get(url, output="json", params=params, headers=headers)
        assert cassette_response_json == response_json
        assert cassette.play_count == 1


@pytest.mark.online
def test_params_same_url_distinct_params(tmpdir, httpbin):
    url = httpbin.url + "/json"
    headers = {"Content-Type": "application/json"}
    params = {"a": 1, "b": 2, "c": "c"}

    with vcr.use_cassette(str(tmpdir.join("get.yaml"))) as cassette:
        _, response_json = get(url, output="json", params=params, headers=headers)

    with vcr.use_cassette(str(tmpdir.join("get.yaml"))) as cassette:
        _, cassette_response_json = get(url, output="json", params=params, headers=headers)
        assert cassette_response_json == response_json
        assert cassette.play_count == 1

    other_params = {"other": "params"}
    with (
        vcr.use_cassette(str(tmpdir.join("get.yaml"))) as cassette,
        pytest.raises(vcr.errors.CannotOverwriteExistingCassetteException),
    ):
        get(url, output="text", params=other_params)


@pytest.mark.online
def test_params_on_url(tmpdir, httpbin):
    url = httpbin.url + "/get?a=1&b=foo"
    headers = {"Content-Type": "application/json"}

    with vcr.use_cassette(str(tmpdir.join("get.yaml"))) as cassette:
        _, response_json = get(url, output="json", headers=headers)
        request = cassette.requests[0]
        assert request.url == url

    with vcr.use_cassette(str(tmpdir.join("get.yaml"))) as cassette:
        _, cassette_response_json = get(url, output="json", headers=headers)
        request = cassette.requests[0]
        assert request.url == url
        assert cassette_response_json == response_json
        assert cassette.play_count == 1


def test_aiohttp_test_client(aiohttp_client, tmpdir):
    loop = asyncio.get_event_loop()
    app = aiohttp_app()
    url = "/"
    client = loop.run_until_complete(aiohttp_client(app))

    with vcr.use_cassette(str(tmpdir.join("get.yaml"))):
        response = loop.run_until_complete(client.get(url))

    assert response.status == 200
    response_text = loop.run_until_complete(response.text())
    assert response_text == "hello"
    response_text = loop.run_until_complete(response.text(errors="replace"))
    assert response_text == "hello"

    with vcr.use_cassette(str(tmpdir.join("get.yaml"))) as cassette:
        response = loop.run_until_complete(client.get(url))

    request = cassette.requests[0]
    assert request.url == str(client.make_url(url))
    response_text = loop.run_until_complete(response.text())
    assert response_text == "hello"
    assert cassette.play_count == 1


def test_aiohttp_test_client_json(aiohttp_client, tmpdir):
    loop = asyncio.get_event_loop()
    app = aiohttp_app()
    url = "/json/empty"
    client = loop.run_until_complete(aiohttp_client(app))

    with vcr.use_cassette(str(tmpdir.join("get.yaml"))):
        response = loop.run_until_complete(client.get(url))

    assert response.status == 200
    response_json = loop.run_until_complete(response.json())
    assert response_json is None

    with vcr.use_cassette(str(tmpdir.join("get.yaml"))) as cassette:
        response = loop.run_until_complete(client.get(url))

    request = cassette.requests[0]
    assert request.url == str(client.make_url(url))
    response_json = loop.run_until_complete(response.json())
    assert response_json is None
    assert cassette.play_count == 1


@pytest.mark.parametrize(
    ("url", "method", "expected"),
    [("/latin1", "text", "touch\u00e9"), ("/json/utf16", "json", {"name": "touch\u00e9"})],
)
def test_aiohttp_test_client_charset(aiohttp_client, tmpdir, url, method, expected):
    # text() and json() decode with the charset of the response's Content-Type,
    # both when recording and when playing back.
    loop = asyncio.get_event_loop()
    client = loop.run_until_complete(aiohttp_client(aiohttp_app()))

    response = loop.run_until_complete(client.get(url))
    assert loop.run_until_complete(getattr(response, method)()) == expected

    with vcr.use_cassette(str(tmpdir.join("charset.yaml"))):
        response = loop.run_until_complete(client.get(url))
        assert loop.run_until_complete(getattr(response, method)()) == expected

    with vcr.use_cassette(str(tmpdir.join("charset.yaml"))) as cassette:
        response = loop.run_until_complete(client.get(url))
        assert loop.run_until_complete(getattr(response, method)()) == expected
        assert cassette.play_count == 1


def test_aiohttp_test_client_long_line(aiohttp_client, tmpdir):
    # Clients such as google-genai raise ``read_bufsize`` to read long lines of
    # server-sent events. Recorded and replayed bodies must not refuse them.
    loop = asyncio.get_event_loop()
    client = loop.run_until_complete(aiohttp_client(aiohttp_app(), read_bufsize=2**20))

    async def read_lines():
        response = await client.get("/long-line")
        return b"".join([line async for line in response.content])

    with vcr.use_cassette(str(tmpdir.join("long_line.yaml"))):
        assert loop.run_until_complete(read_lines()) == LONG_LINE_BODY

    with vcr.use_cassette(str(tmpdir.join("long_line.yaml"))) as cassette:
        assert loop.run_until_complete(read_lines()) == LONG_LINE_BODY
        assert cassette.play_count == 1


@pytest.mark.online
def test_redirect(tmpdir, httpbin):
    url = httpbin.url + "/redirect/2"

    with vcr.use_cassette(str(tmpdir.join("redirect.yaml"))):
        response, _ = get(url)

    with vcr.use_cassette(str(tmpdir.join("redirect.yaml"))) as cassette:
        cassette_response, _ = get(url)

        assert cassette_response.status == response.status
        assert len(cassette_response.history) == len(response.history)
        assert len(cassette) == 3
        assert cassette.play_count == 3

    # Assert that the real response and the cassette response have a similar
    # looking request_info.
    assert cassette_response.request_info.url == response.request_info.url
    assert cassette_response.request_info.method == response.request_info.method
    assert cassette_response.request_info.headers.items() == response.request_info.headers.items()
    assert cassette_response.request_info.real_url == response.request_info.real_url


@pytest.mark.online
def test_not_modified(tmpdir, httpbin):
    """It doesn't try to redirect on 304"""
    url = httpbin.url + "/status/304"

    with vcr.use_cassette(str(tmpdir.join("not_modified.yaml"))):
        response, _ = get(url)

    with vcr.use_cassette(str(tmpdir.join("not_modified.yaml"))) as cassette:
        cassette_response, _ = get(url)

        assert cassette_response.status == 304
        assert response.status == 304
        assert len(cassette_response.history) == len(response.history)
        assert len(cassette) == 1
        assert cassette.play_count == 1


@pytest.mark.online
def test_double_requests(tmpdir, httpbin):
    """We should capture, record, and replay all requests and response chains,
    even if there are duplicate ones.

    We should replay in the order we saw them.
    """
    url = httpbin.url

    with vcr.use_cassette(str(tmpdir.join("text.yaml"))):
        _, response_text1 = get(url, output="text")
        _, response_text2 = get(url, output="text")

    with vcr.use_cassette(str(tmpdir.join("text.yaml"))) as cassette:
        resp, cassette_response_text = get(url, output="text")
        assert resp.status == 200
        assert cassette_response_text == response_text1

        # We made only one request, so we should only play 1 recording.
        assert cassette.play_count == 1

        # Now make the second test to url
        resp, cassette_response_text = get(url, output="text")

        assert resp.status == 200

        assert cassette_response_text == response_text2

        # Now that we made both requests, we should have played both.
        assert cassette.play_count == 2


def test_cookies(httpbin_both, tmpdir):
    async def run(loop):
        cookies_url = httpbin_both.url + (
            "/response-headers?"
            "set-cookie=" + urllib.parse.quote("cookie_1=val_1; Path=/") + "&"
            "Set-Cookie=" + urllib.parse.quote("Cookie_2=Val_2; Path=/")
        )
        home_url = httpbin_both.url + "/"
        tmp = str(tmpdir.join("cookies.yaml"))
        req_cookies = {"Cookie_3": "Val_3"}
        req_headers = {"Cookie": "Cookie_4=Val_4"}

        # ------------------------- Record -------------------------- #
        with vcr.use_cassette(tmp) as cassette:
            async with aiohttp.ClientSession(loop=loop, cookie_jar=aiohttp.CookieJar(unsafe=True)) as session:
                cookies_resp = await session.get(cookies_url, ssl=HTTPBIN_SSL_CONTEXT)
                home_resp = await session.get(
                    home_url,
                    cookies=req_cookies,
                    headers=req_headers,
                    ssl=HTTPBIN_SSL_CONTEXT,
                )
                assert cassette.play_count == 0
        assert_responses(cookies_resp, home_resp)

        # -------------------------- Play --------------------------- #
        with vcr.use_cassette(tmp, record_mode=vcr.mode.NONE) as cassette:
            async with aiohttp.ClientSession(loop=loop, cookie_jar=aiohttp.CookieJar(unsafe=True)) as session:
                cookies_resp = await session.get(cookies_url, ssl=HTTPBIN_SSL_CONTEXT)
                home_resp = await session.get(
                    home_url,
                    cookies=req_cookies,
                    headers=req_headers,
                    ssl=HTTPBIN_SSL_CONTEXT,
                )
                assert cassette.play_count == 2
        assert_responses(cookies_resp, home_resp)

    def assert_responses(cookies_resp, home_resp):
        assert cookies_resp.cookies.get("cookie_1").value == "val_1"
        assert cookies_resp.cookies.get("Cookie_2").value == "Val_2"
        request_cookies = home_resp.request_info.headers["cookie"]
        assert "cookie_1=val_1" in request_cookies
        assert "Cookie_2=Val_2" in request_cookies
        assert "Cookie_3=Val_3" in request_cookies
        assert "Cookie_4=Val_4" in request_cookies

    run_in_loop(run)


def test_cookies_redirect(httpbin_both, tmpdir):
    async def run(loop):
        # Sets cookie as provided by the query string and redirects
        cookies_url = httpbin_both.url + "/cookies/set?Cookie_1=Val_1"
        tmp = str(tmpdir.join("cookies.yaml"))

        # ------------------------- Record -------------------------- #
        with vcr.use_cassette(tmp) as cassette:
            async with aiohttp.ClientSession(loop=loop, cookie_jar=aiohttp.CookieJar(unsafe=True)) as session:
                cookies_resp = await session.get(cookies_url, ssl=HTTPBIN_SSL_CONTEXT)
                assert not cookies_resp.cookies
                cookies = session.cookie_jar.filter_cookies(yarl.URL(cookies_url))
                assert cookies["Cookie_1"].value == "Val_1"
                assert cassette.play_count == 0

            assert cassette.requests[1].headers["Cookie"] == "Cookie_1=Val_1"

        # -------------------------- Play --------------------------- #
        with vcr.use_cassette(tmp, record_mode=vcr.mode.NONE) as cassette:
            async with aiohttp.ClientSession(loop=loop, cookie_jar=aiohttp.CookieJar(unsafe=True)) as session:
                cookies_resp = await session.get(cookies_url, ssl=HTTPBIN_SSL_CONTEXT)
                assert not cookies_resp.cookies
                cookies = session.cookie_jar.filter_cookies(yarl.URL(cookies_url))
                assert cookies["Cookie_1"].value == "Val_1"
                assert cassette.play_count == 2

            assert cassette.requests[1].headers["Cookie"] == "Cookie_1=Val_1"

        # Assert that it's ignoring expiration date
        with vcr.use_cassette(tmp, record_mode=vcr.mode.NONE) as cassette:
            cassette.responses[0]["headers"]["set-cookie"] = [
                "Cookie_1=Val_1; Expires=Wed, 21 Oct 2015 07:28:00 GMT",
            ]
            async with aiohttp.ClientSession(loop=loop, cookie_jar=aiohttp.CookieJar(unsafe=True)) as session:
                cookies_resp = await session.get(cookies_url, ssl=HTTPBIN_SSL_CONTEXT)
                assert not cookies_resp.cookies
                cookies = session.cookie_jar.filter_cookies(yarl.URL(cookies_url))
                assert cookies["Cookie_1"].value == "Val_1"

    run_in_loop(run)


@pytest.mark.online
def test_not_allow_redirects(tmpdir, httpbin):
    url = httpbin + "/redirect-to?url=.%2F&status_code=308"
    path = str(tmpdir.join("redirects.yaml"))

    with vcr.use_cassette(path):
        response, _ = get(url, allow_redirects=False)
        assert response.url.path == "/redirect-to"
        assert response.status == 308

    with vcr.use_cassette(path) as cassette:
        response, _ = get(url, allow_redirects=False)
        assert response.url.path == "/redirect-to"
        assert response.status == 308
        assert cassette.play_count == 1


def test_filter_query_parameters(tmpdir, httpbin):
    url = httpbin + "?password=secret"
    path = str(tmpdir.join("query_param_filter.yaml"))

    with vcr.use_cassette(path, filter_query_parameters=["password"]) as cassette:
        get(url)

    assert "password" not in cassette.requests[0].url
    assert "secret" not in cassette.requests[0].url

    with open(path) as f:
        cassette_content = f.read()
        assert "password" not in cassette_content
        assert "secret" not in cassette_content


@pytest.mark.online
def test_use_cassette_with_io(tmpdir, caplog, httpbin):
    url = httpbin.url + "/post"

    # test without cassettes
    data = io.BytesIO(b"hello")
    _, response_json = request("POST", url, output="json", data=data)
    assert response_json["data"] == "hello"

    # test with cassettes
    data = io.BytesIO(b"hello")
    with vcr.use_cassette(str(tmpdir.join("post.yaml"))):
        _, response_json = request("POST", url, output="json", data=data)
        assert response_json["data"] == "hello"


def test_raise_for_status_enabled_client_session(tmpdir, httpbin):
    async def run(loop):
        url = httpbin + "/status/404"
        path = str(tmpdir.join("raise_for_status.yaml"))

        with vcr.use_cassette(path, record_mode=vcr.mode.ALL) as cassette:
            async with aiohttp.ClientSession(loop=loop, raise_for_status=True) as session:
                with pytest.raises(aiohttp.ClientResponseError) as exc_info:
                    await session.get(url)
                assert exc_info.value.status == 404
                assert cassette.play_count == 0

        with vcr.use_cassette(path, record_mode=vcr.mode.NONE) as cassette:
            async with aiohttp.ClientSession(loop=loop, raise_for_status=True) as session:
                with pytest.raises(aiohttp.ClientResponseError) as exc_info:
                    await session.get(url)
                assert exc_info.value.status == 404
                assert cassette.play_count == 1

    run_in_loop(run)


def test_raise_for_status_custom_client_session(tmpdir, httpbin):
    async def run(loop):
        url = httpbin + "/status/404"
        path = str(tmpdir.join("custom_raise_for_status.yaml"))

        async def custom_raise_for_status(response):
            if response.status == 404:
                raise aiohttp.ClientResponseError(
                    response.request_info,
                    response.history,
                    status=response.status,
                    message="Custom error",
                )

        with vcr.use_cassette(path, record_mode=vcr.mode.ALL) as cassette:
            async with aiohttp.ClientSession(loop=loop, raise_for_status=custom_raise_for_status) as session:
                with pytest.raises(aiohttp.ClientResponseError) as exc_info:
                    await session.get(url)
                assert exc_info.value.status == 404
                assert exc_info.value.message == "Custom error"
                assert cassette.play_count == 0

        with vcr.use_cassette(path, record_mode=vcr.mode.NONE) as cassette:
            async with aiohttp.ClientSession(loop=loop, raise_for_status=custom_raise_for_status) as session:
                with pytest.raises(aiohttp.ClientResponseError) as exc_info:
                    await session.get(url)
                assert exc_info.value.status == 404
                assert exc_info.value.message == "Custom error"
                assert cassette.play_count == 1

    run_in_loop(run)


def test_raise_for_status_enabled_request(tmpdir, httpbin):
    url = httpbin + "/status/404"
    path = str(tmpdir.join("raise_for_status.yaml"))

    with vcr.use_cassette(path, record_mode=vcr.mode.ALL) as cassette:
        with pytest.raises(aiohttp.ClientResponseError) as exc_info:
            get(url, raise_for_status=True)
        assert exc_info.value.status == 404
        assert cassette.play_count == 0

    with vcr.use_cassette(path, record_mode=vcr.mode.NONE) as cassette:
        with pytest.raises(aiohttp.ClientResponseError) as exc_info:
            get(url, raise_for_status=True)
        assert exc_info.value.status == 404
        assert cassette.play_count == 1


def test_raise_for_status_custom_request(tmpdir, httpbin):
    url = httpbin + "/status/404"
    path = str(tmpdir.join("custom_raise_for_status.yaml"))

    async def custom_raise_for_status(response):
        if response.status == 404:
            raise aiohttp.ClientResponseError(
                response.request_info,
                response.history,
                status=response.status,
                message="Custom error",
            )

    with vcr.use_cassette(path, record_mode=vcr.mode.ALL) as cassette:
        with pytest.raises(aiohttp.ClientResponseError) as exc_info:
            get(url, raise_for_status=custom_raise_for_status)
        assert exc_info.value.status == 404
        assert exc_info.value.message == "Custom error"
        assert cassette.play_count == 0

    with vcr.use_cassette(path, record_mode=vcr.mode.NONE) as cassette:
        with pytest.raises(aiohttp.ClientResponseError) as exc_info:
            get(url, raise_for_status=custom_raise_for_status)
        assert exc_info.value.status == 404
        assert exc_info.value.message == "Custom error"
        assert cassette.play_count == 1


async def _post_generator_body(cassette_path, data_factory):
    """POST a generator body to a local echo server, record it, then replay it."""
    from aiohttp.test_utils import TestClient, TestServer

    from vcr.util import read_body

    async def echo(request):
        encoding = request.headers.get("Transfer-Encoding", "").encode()
        return aiohttp.web.Response(body=encoding + b" " + await request.read())

    app = aiohttp.web.Application()
    app.router.add_post("/echo", echo)
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        with vcr.use_cassette(cassette_path) as cassette:
            response = await client.post("/echo", data=data_factory())
            # The server gets the whole body, sent chunked as without vcrpy.
            assert await response.read() == b"chunked hello world"
            assert read_body(cassette.requests[0]) == b"hello world"

        with vcr.use_cassette(cassette_path) as cassette:
            response = await client.post("/echo", data=data_factory())
            assert await response.read() == b"chunked hello world"
            assert cassette.play_count == 1
    finally:
        await client.close()


def test_aiohttp_async_generator_body(tmpdir):
    # Regression test for #974: recording a request whose body is an
    # async generator (e.g. a streaming file upload) used to crash when
    # cassette recording deepcopied the request.
    async def body_gen():
        yield b"hello "
        yield b"world"

    asyncio.run(_post_generator_body(str(tmpdir.join("async_gen.yaml")), body_gen))


def test_aiohttp_sync_generator_body_is_rejected_as_without_vcr(tmpdir):
    # aiohttp itself doesn't accept sync generator bodies, and vcrpy
    # shouldn't make them work only under a cassette.
    def body_gen():
        yield b"hello "
        yield b"world"

    with pytest.raises(TypeError, match=r"Only io\.IOBase"):
        asyncio.run(_post_generator_body(str(tmpdir.join("sync_gen.yaml")), body_gen))


def test_ignore_localhost_does_not_read_response_body(tmpdir, httpbin):
    # A request that isn't recorded shouldn't have its body read by vcrpy, so the
    # caller streams it from the connection as it would without a cassette (#978).
    async def run():
        async with aiohttp.ClientSession() as session:
            response = await session.get(httpbin.url + "/get")
            stream = response.content
            assert not isinstance(stream, MockStream)
            body = await response.read()
            response.release()
            return body

    with vcr.use_cassette(str(tmpdir.join("ignore.yaml")), ignore_localhost=True) as cass:
        body = asyncio.run(run())
        assert json.loads(body)["url"].endswith("/get")
        assert len(cass) == 0
