"""VCR stubs for httpx transports.

The httpx module to patch against is passed in (``httpx`` or its interoperable
fork ``httpx2``) rather than imported at module level, so a single stub serves
both. Only the ``Response`` / ``ByteStream`` classes and the ``request_context``
helper differ between the two; everything else operates on the duck-typed
request/response.
"""

import functools
import logging
from collections import defaultdict
from contextlib import suppress

from vcr.errors import CannotOverwriteExistingCassetteException
from vcr.filters import decode_response
from vcr.request import Request as VcrRequest
from vcr.serializers.compat import convert_body_to_bytes

_logger = logging.getLogger(__name__)


def _serialize_headers(real_response):
    """
    Some headers can appear multiple times, like "Set-Cookie".
    Therefore serialize every header key to a list of values.
    """

    headers = defaultdict(list)

    for name, value in real_response.headers.multi_items():
        headers[name].append(value)

    return dict(headers)


def _serialize_response(real_response, real_response_content):
    response = {
        "status": {"code": real_response.status_code, "message": real_response.reason_phrase},
        "headers": _serialize_headers(real_response),
        "body": {"string": real_response_content},
    }
    if "http_version" in real_response.extensions:
        response["http_version"] = real_response.http_version
    return response


def _deserialize_headers(headers):
    """
    httpx accepts headers as list of tuples of header key and value.

    The values are recorded as the strings httpx decoded them to, which aren't
    always ASCII. httpx encodes ``str`` values as ASCII, so pass them as UTF-8
    bytes instead: httpx decodes those as UTF-8, giving back the same strings.
    """

    return [(name, _encode_header_value(value)) for name, values in headers.items() for value in values]


def _encode_header_value(value):
    if isinstance(value, str):
        return value.encode("utf-8", "surrogateescape")
    return value


def _deserialize_response(vcr_response, httpx):
    extensions = {}
    if http_version := vcr_response.get("http_version"):
        extensions["http_version"] = http_version.encode("ascii")

    # Cassette format generated for HTTPX requests by older versions of
    # vcrpy. We restructure the content to resemble what a regular
    # cassette looks like.
    if "status_code" in vcr_response:
        vcr_response = decode_response(
            convert_body_to_bytes(
                {
                    "headers": vcr_response["headers"],
                    "body": {"string": vcr_response["content"]},
                    "status": {"code": vcr_response["status_code"]},
                },
            ),
        )
    else:
        # Cassettes recorded before 8.2.0 have no reason phrase. Leave
        # the phrase unset for those, as the httpcore stub that recorded them
        # did, so httpx derives the phrase from the status code.
        message = vcr_response["status"]["message"]
        if message:
            extensions["reason_phrase"] = message.encode("ascii")

    return httpx.Response(
        vcr_response["status"]["code"],
        headers=_deserialize_headers(vcr_response["headers"]),
        # Don't use content, because that closes the response,
        # which we do not want as the real response is unclosed
        stream=httpx.ByteStream(vcr_response["body"]["string"]),
        extensions=extensions,
    )


def _make_vcr_request(real_request, real_request_body):
    return VcrRequest(real_request.method, str(real_request.url), real_request_body, real_request.headers)


def _vcr_request(cassette, real_request, real_request_body, httpx):
    vcr_request = _make_vcr_request(real_request, real_request_body)

    response = cassette._try_play_response(vcr_request)
    if response is not None:
        return None, _deserialize_response(response, httpx)

    filtered_request = cassette.filter_request(vcr_request)
    if cassette.write_protected and filtered_request:
        raise CannotOverwriteExistingCassetteException(cassette=cassette, failed_request=vcr_request)

    _logger.info("%s not in cassette, sending to real server", vcr_request)

    return filtered_request, None


def _record_responses(cassette, filtered_request, real_response, real_response_content):
    cassette._append_filtered_request(
        filtered_request,
        _serialize_response(real_response, real_response_content),
    )


async def _vcr_handle_async_request(cassette, real_handle_async_request, self, real_request, httpx):
    # Reading the request stream consumes the iterator, so we need to restore it afterwards
    real_request_body = b"".join([part async for part in real_request.stream])
    real_request.stream = httpx.ByteStream(real_request_body)

    filtered_request, vcr_response = _vcr_request(cassette, real_request, real_request_body, httpx)

    if vcr_response:
        return vcr_response

    real_response = await real_handle_async_request(self, real_request)
    if not filtered_request:
        # Nothing to record, so leave the body for the client to stream.
        return real_response

    try:
        real_response_content = b"".join([part async for part in real_response.stream])
    except BaseException:
        # The client has not received this response and cannot close its stream yet.
        with suppress(Exception):
            await real_response.stream.aclose()
        raise

    # Close the original stream so that the connection is released back to the connection pool
    with httpx._exceptions.request_context(request=real_response._request):
        await real_response.stream.aclose()

    # Reading the response stream consumes the iterator, so we need to restore it
    real_response.stream = httpx.ByteStream(real_response_content)

    _record_responses(cassette, filtered_request, real_response, real_response_content)

    return real_response


def vcr_handle_async_request(get_cassette, real_handle_async_request, httpx):
    @functools.wraps(real_handle_async_request)
    def _inner_handle_async_request(self, real_request):
        return _vcr_handle_async_request(get_cassette(), real_handle_async_request, self, real_request, httpx)

    return _inner_handle_async_request


def _vcr_handle_request(cassette, real_handle_request, self, real_request, httpx):
    # Reading the request stream consumes the iterator, so we need to restore it afterwards
    real_request_body = b"".join(real_request.stream)
    real_request.stream = httpx.ByteStream(real_request_body)

    filtered_request, vcr_response = _vcr_request(cassette, real_request, real_request_body, httpx)

    if vcr_response:
        return vcr_response

    real_response = real_handle_request(self, real_request)
    if not filtered_request:
        # Nothing to record, so leave the body for the client to stream.
        return real_response

    try:
        real_response_content = b"".join(real_response.stream)
    except BaseException:
        # The client has not received this response and cannot close its stream yet.
        with suppress(Exception):
            real_response.stream.close()
        raise

    # Close the original stream so that the connection is released back to the connection pool
    with httpx._exceptions.request_context(request=real_response._request):
        real_response.stream.close()

    # Reading the response stream consumes the iterator, so we need to restore it
    real_response.stream = httpx.ByteStream(real_response_content)

    _record_responses(cassette, filtered_request, real_response, real_response_content)

    return real_response


def vcr_handle_request(get_cassette, real_handle_request, httpx):
    @functools.wraps(real_handle_request)
    def _inner_handle_request(self, real_request):
        return _vcr_handle_request(get_cassette(), real_handle_request, self, real_request, httpx)

    return _inner_handle_request
