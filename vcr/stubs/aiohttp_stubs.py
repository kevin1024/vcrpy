"""Stubs for aiohttp HTTP clients"""

import asyncio
import functools
import inspect
import json
import logging
from collections.abc import Awaitable, Callable, Mapping
from http.cookies import CookieError, Morsel, SimpleCookie
from types import SimpleNamespace
from urllib.parse import urlsplit, urlunsplit

from aiohttp import (
    ClientConnectionError,
    ClientResponse,
    ClientSession,
    CookieJar,
    RequestInfo,
    hdrs,
    streams,
)
from aiohttp.helpers import strip_auth_from_url
from multidict import CIMultiDict, CIMultiDictProxy, MultiDict
from yarl import URL

from vcr.errors import CannotOverwriteExistingCassetteException, UnhandledHTTPRequestError
from vcr.request import Request
from vcr.util import _is_async_iterator, _join_body_chunks

log = logging.getLogger(__name__)

# aiohttp 3.14 made ``stream_writer`` a required ClientResponse argument and,
# when ``writer`` is None, reads ``stream_writer.output_size``. A replayed
# response has already been "sent", so a zero-sized writer is accurate. Older
# aiohttp doesn't accept the argument at all.
_CLIENT_RESPONSE_PARAMS = inspect.signature(ClientResponse.__init__).parameters
_CLIENT_RESPONSE_ACCEPTS_STREAM_WRITER = "stream_writer" in _CLIENT_RESPONSE_PARAMS


class _NoConnection:
    # Stands in for the protocol that aiohttp's ``StreamReader`` expects. A
    # ``MockStream`` gets its whole body up front, so there is no connection to
    # pause, resume or wait on.
    _reading_paused = False
    connected = False

    def pause_reading(self):
        pass

    def resume_reading(self, resume_parser=True):
        pass


class MockStream(streams.StreamReader):
    # aiohttp's own ``StreamReader``, holding a body known up front, so ``response.content``
    # offers its whole API (``iter_any``, ``iter_chunks``, ``readuntil``, ``is_eof``, ...)
    # with aiohttp's behavior, whatever the aiohttp version.
    def __init__(self, body):
        body = body or b""
        # aiohttp refuses lines longer than twice ``limit``, which a live session sets
        # from its ``read_bufsize``. Size it from the body, so no line in it is refused.
        limit = max(len(body), 2**16)
        super().__init__(_NoConnection(), limit, loop=asyncio.get_running_loop())
        self.feed_data(body)
        self.feed_eof()


class MockClientResponse(ClientResponse):
    def __init__(self, method, url, request_info=None):
        extra = {}
        if _CLIENT_RESPONSE_ACCEPTS_STREAM_WRITER:
            extra["stream_writer"] = SimpleNamespace(output_size=0)
        super().__init__(
            method=method,
            url=url,
            writer=None,
            continue100=None,
            timer=None,
            request_info=request_info,
            traces=None,
            loop=asyncio.get_event_loop(),
            session=None,
            **extra,
        )

    async def json(self, *, encoding=None, loads=json.loads, **kwargs):
        stripped = self._body.strip()
        if not stripped:
            return None

        if encoding is None:
            encoding = self.get_encoding()
        return loads(stripped.decode(encoding))

    async def text(self, encoding=None, errors="strict"):
        # Like aiohttp, decode with the charset of the Content-Type header,
        # and fall back to UTF-8.
        if encoding is None:
            encoding = self.get_encoding()
        return self._body.decode(encoding, errors=errors)

    async def read(self):
        return self._body

    def release(self):
        pass


def build_response(vcr_request, vcr_response, history):
    request_info = RequestInfo(
        url=URL(vcr_request.url),
        method=vcr_request.method,
        headers=_deserialize_headers(vcr_request.headers),
        real_url=URL(vcr_request.url),
    )
    response = MockClientResponse(vcr_request.method, URL(vcr_request.url), request_info=request_info)
    response.status = vcr_response["status"]["code"]
    response._body = vcr_response["body"].get("string", b"")
    response.reason = vcr_response["status"]["message"]
    response._headers = _deserialize_headers(vcr_response["headers"])
    response._raw_headers = tuple(
        (
            name.encode("utf-8", "surrogateescape"),
            value.encode("utf-8", "surrogateescape"),
        )
        for name, value in response._headers.items()
    )
    response._history = tuple(history)
    # cookies
    for hdr in response.headers.getall(hdrs.SET_COOKIE, ()):
        try:
            cookies = SimpleCookie(hdr)
            for cookie_name, cookie in cookies.items():
                expires = cookie.get("expires", "").strip()
                if expires:
                    log.debug('Ignoring expiration date: %s="%s"', cookie_name, expires)
                cookie["expires"] = ""
                response.cookies.load(cookie.output(header="").strip())
        except CookieError as exc:
            log.warning("Can not load response cookies: %s", exc)

    response.close()
    # Like aiohttp, give the response a single stream, so successive reads (e.g. a
    # ``readline()`` loop) advance through the body. Set it after ``close()``: the first
    # ``close()`` marks the response's stream as closed, and later ones leave it alone.
    response.content = MockStream(response._body)
    return response


def _strip_location_credentials(value: str) -> str:
    """Strip embedded userinfo from a Location header URL value.

    Preserves host, port, path, query, fragment, and percent-encoding
    unchanged, and leaves relative, non-authority, empty, or malformed values
    untouched.
    """
    if not isinstance(value, str) or "@" not in value:
        return value
    try:
        parts = urlsplit(value)
    except ValueError:
        return value
    if "@" not in parts.netloc:
        return value
    _, _, hostinfo = parts.netloc.rpartition("@")
    auth_prefix = f"{parts.scheme}://" if parts.scheme else "//"
    prefix_len = len(auth_prefix)
    if value[:prefix_len].lower() == auth_prefix and value.startswith(parts.netloc, prefix_len):
        userinfo_len = len(parts.netloc) - len(hostinfo)
        return value[:prefix_len] + value[prefix_len + userinfo_len :]
    if not hostinfo:
        rest = urlunsplit(parts._replace(scheme="", netloc=""))
        return f"{auth_prefix}{rest}"
    return urlunsplit(parts._replace(netloc=hostinfo))


def _serialize_headers(headers):
    """Serialize CIMultiDictProxy to a pickle-able dict because proxy
    objects forbid pickling:

    https://github.com/aio-libs/multidict/issues/340
    """
    # Mark strings as keys so 'istr' types don't show up in
    # the cassettes as comments.
    serialized_headers = {}
    for k, v in headers.items():
        serialized_headers.setdefault(str(k), []).append(v)

    return serialized_headers


def _serialize_response_headers(headers):
    """Serialize response headers for the cassette, stripping embedded
    credentials from Location header values.
    """
    serialized_headers = {}
    for k, v in headers.items():
        key = str(k)
        if key.lower() == "location":
            v = _strip_location_credentials(v)
        serialized_headers.setdefault(key, []).append(v)

    return serialized_headers


def _deserialize_headers(headers):
    deserialized_headers = CIMultiDict()
    for k, vs in headers.items():
        if isinstance(vs, list):
            for v in vs:
                deserialized_headers.add(k, v)
        else:
            deserialized_headers.add(k, vs)

    return CIMultiDictProxy(deserialized_headers)


def play_responses(cassette, vcr_request, kwargs):
    history = []
    allow_redirects = kwargs.get("allow_redirects", True)
    vcr_response = cassette._try_play_response(vcr_request)
    if vcr_response is None:
        return None
    response = build_response(vcr_request, vcr_response, history)

    # If we're following redirects, continue playing until we reach
    # our final destination.
    while allow_redirects and 300 <= response.status <= 399:
        if "location" not in response.headers:
            break

        next_url, _ = strip_auth_from_url(URL(response.url).join(URL(response.headers["location"])))
        if next_url.raw_fragment:
            next_url = next_url.with_fragment(None)

        # Make a stub VCR request that we can then use to look up the recorded
        # VCR request saved to the cassette. This feels a little hacky and
        # may have edge cases based on the headers we're providing (e.g. if
        # there's a matcher that is used to filter by headers).
        vcr_request = Request("GET", str(next_url), None, _serialize_headers(response.request_info.headers))
        vcr_requests = cassette.find_requests_with_most_matches(vcr_request)
        for candidate, *_ in vcr_requests:
            vcr_response = cassette._try_play_response(candidate)
            if vcr_response is not None:
                vcr_request = candidate
                break
        else:
            if cassette.write_protected:
                raise CannotOverwriteExistingCassetteException(cassette=cassette, failed_request=vcr_request)
            # The first response has already been consumed. Do not repeat the
            # whole request on the network just because a redirect is missing.
            raise UnhandledHTTPRequestError(f"No recorded response for redirect to {vcr_request!r}")

        # Tack on the response we saw from the redirect into the history
        # list that is added on to the final response.
        history.append(response)
        response = build_response(vcr_request, vcr_response, history)

    return response


async def record_response(cassette, vcr_request, response):
    """Record a VCR request-response chain to the cassette."""

    try:
        body = {"string": (await response.read())}
    # aiohttp raises a ClientConnectionError on reads when
    # there is no body. We can use this to know to not write one.
    except ClientConnectionError:
        body = {}
    else:
        # Reading the body for the cassette drained the response's stream, so give
        # the caller a fresh one to stream from. An empty body leaves aiohttp's own
        # stream in place: it is already at EOF, and behaves as it would without vcr.
        if body["string"]:
            response.content = MockStream(body["string"])

    vcr_response = {
        "status": {"code": response.status, "message": response.reason},
        "headers": _serialize_response_headers(response.headers),
        "body": body,
    }

    cassette.append(vcr_request, vcr_response)


async def record_responses(cassette, vcr_request, response):
    """Because aiohttp follows redirects by default, we must support
    them by default. This method is used to write individual
    request-response chains that were implicitly followed to get
    to the final destination.
    """

    for i, past_response in enumerate(response.history):
        aiohttp_request = past_response.request_info

        past_request = Request(
            aiohttp_request.method,
            str(aiohttp_request.url),
            # Record body of first request, rest are following a redirect.
            None if i else vcr_request.body,
            _serialize_headers(aiohttp_request.headers),
        )
        await record_response(cassette, past_request, past_response)

    # If we're following redirects, then the last request-response
    # we record is the one attached to the `response`.
    if response.history:
        aiohttp_request = response.request_info
        vcr_request = Request(
            aiohttp_request.method,
            str(aiohttp_request.url),
            None,
            _serialize_headers(aiohttp_request.headers),
        )

    await record_response(cassette, vcr_request, response)


def _build_cookie_header(session, cookies, cookie_header, url):
    url, _ = strip_auth_from_url(url)
    all_cookies = session._cookie_jar.filter_cookies(url)
    if cookies is not None:
        tmp_cookie_jar = CookieJar()
        tmp_cookie_jar.update_cookies(cookies)
        req_cookies = tmp_cookie_jar.filter_cookies(url)
        if req_cookies:
            all_cookies.load(req_cookies)

    if not all_cookies and not cookie_header:
        return None

    c = SimpleCookie()
    if cookie_header:
        c.load(cookie_header)
    for name, value in all_cookies.items():
        if isinstance(value, Morsel):
            mrsl_val = value.get(value.key, Morsel())
            mrsl_val.set(value.key, value.value, value.coded_value)
            c[name] = mrsl_val
        else:
            c[name] = value

    return c.output(header="", sep=";").strip()


def _build_url_with_params(url_str: str | URL, params: Mapping[str, str | int | float]) -> URL:
    # This code is basically a copy&paste of aiohttp.
    # https://github.com/aio-libs/aiohttp/blob/master/aiohttp/client_reqrep.py#L225
    url = URL(url_str)
    q = MultiDict(url.query)
    url2 = url.with_query(params)
    q.extend(url2.query)
    return url.with_query(q)


async def _raise_for_status_stub(response: ClientResponse):
    """Stub for the raise_for_status parameter in aiohttp requests."""


async def _raise_for_status(
    self: ClientSession,
    raise_for_status: Callable[[ClientResponse], Awaitable[None]] | bool | None,
    response: ClientResponse,
):
    """This mirrors the raise_for_status logic in
    https://github.com/aio-libs/aiohttp/blob/7d56ed37752d220ca3bfd2bc753341d3c47762d8/aiohttp/client.py#L832
    """
    if raise_for_status is None:
        raise_for_status = self._raise_for_status
    if raise_for_status is None:
        pass
    elif callable(raise_for_status):
        await raise_for_status(response)
    elif raise_for_status:
        response.raise_for_status()


def _is_seekable_file(value):
    return hasattr(value, "read") and hasattr(value, "seekable") and value.seekable()


def _read_and_rewind(file):
    position = file.tell()
    content = file.read()
    file.seek(position)
    return content


def _recordable_data(data):
    """Replace open files in form data with their contents for recording.

    aiohttp accepts files as form field values (``data={"file": f}``). An
    open file can't be copied or written to a cassette, so record its
    contents instead and rewind it, so aiohttp still sends the whole file.
    Data without seekable files is returned unchanged.
    """
    if isinstance(data, Mapping):
        fields = list(data.items())
    elif isinstance(data, (list, tuple)) and all(isinstance(f, tuple) and len(f) == 2 for f in data):
        fields = list(data)
    else:
        return data
    if not any(_is_seekable_file(value) for _, value in fields):
        return data
    fields = [(name, _read_and_rewind(v) if _is_seekable_file(v) else v) for name, v in fields]
    return dict(fields) if type(data) is dict else fields


def vcr_request(get_cassette, real_request):
    @functools.wraps(real_request)
    async def new_request(self, method, url, **kwargs):
        cassette = get_cassette()
        headers = kwargs.get("headers")
        auth = kwargs.get("auth")
        headers = self._prepare_headers(headers)
        data = kwargs.get("data")
        if data is None:
            data = kwargs.get("json")
        elif kwargs.get("json") is not None:
            raise ValueError("data and json parameters can not be used at the same time")
        params = kwargs.get("params")
        cookies = kwargs.get("cookies")
        raise_for_status = kwargs.pop("raise_for_status", None)

        # An async generator body (e.g. a streaming upload) can only be read
        # once and can't be copied, which recording needs to do. Read it here,
        # record the joined chunks, and give aiohttp a generator that yields
        # the same chunks, so the request goes out exactly as it would have.
        if _is_async_iterator(data):
            chunks = [chunk async for chunk in data]

            async def _replay():
                for chunk in chunks:
                    yield chunk

            kwargs["data"] = _replay()
            try:
                data = _join_body_chunks(chunks)
            except ValueError:
                data = chunks

        request_url = self._build_url(url)
        if params:
            request_url = _build_url_with_params(request_url, params)
        request_url, auth_from_url = strip_auth_from_url(request_url)
        if auth is not None and auth_from_url is not None:
            raise ValueError("Cannot combine AUTH argument with credentials encoded in URL")
        if auth is None:
            auth = auth_from_url
        if auth is not None:
            if hdrs.AUTHORIZATION in headers:
                raise ValueError(
                    "Cannot combine AUTHORIZATION header with AUTH argument or credentials encoded in URL",
                )
            headers["AUTHORIZATION"] = auth.encode()
        c_header = headers.pop(hdrs.COOKIE, None)
        cookie_header = _build_cookie_header(self, cookies, c_header, request_url)
        if cookie_header:
            headers[hdrs.COOKIE] = cookie_header

        vcr_request = Request(method, str(request_url), _recordable_data(data), _serialize_headers(headers))

        response = play_responses(cassette, vcr_request, kwargs)
        if response is not None:
            log.info(f"Playing response for {vcr_request} from cassette")
            for redirect in response.history:
                self._cookie_jar.update_cookies(redirect.cookies, redirect.url)
            self._cookie_jar.update_cookies(response.cookies, response.url)
        else:
            if cassette.write_protected and cassette.filter_request(vcr_request):
                raise CannotOverwriteExistingCassetteException(cassette=cassette, failed_request=vcr_request)

            log.info("%s not in cassette, sending to real server", vcr_request)

            # Override the raise_for_status parameter to avoid raising an exception before we can record the
            # response.
            response = await real_request(
                self,
                method,
                url,
                **kwargs,
                raise_for_status=_raise_for_status_stub,
            )
            if cassette.filter_request(vcr_request):
                await record_responses(cassette, vcr_request, response)

        await _raise_for_status(self, raise_for_status, response)

        return response

    return new_request
