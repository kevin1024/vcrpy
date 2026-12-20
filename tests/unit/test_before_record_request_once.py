from vcr.cassette import Cassette
from vcr.request import Request


def _make_cassette(before_record_request):
    cassette = Cassette("test.yaml", before_record_request=before_record_request)
    cassette.data.append(
        (
            Request("GET", "https://example.com/path", None, {}),
            {"status": {"code": 200, "message": "OK"}},
        ),
    )
    cassette.rewound = True
    return cassette


def _trim_suffix(calls):
    def before_record_request(request):
        calls.append(request.uri)
        request.uri = request.uri[:-5]
        return request

    return before_record_request


def test_can_play_response_for_applies_filter_once():
    calls = []
    cassette = _make_cassette(_trim_suffix(calls))
    request = Request("GET", "https://example.com/path12345", None, {})

    assert cassette.can_play_response_for(request) is True
    assert calls == ["https://example.com/path12345"]
    assert request.uri == "https://example.com/path12345"


def test_play_response_after_can_play_response_for():
    calls = []
    cassette = _make_cassette(_trim_suffix(calls))
    request = Request("GET", "https://example.com/path12345", None, {})

    assert cassette.can_play_response_for(request) is True
    response = cassette.play_response(request)

    assert response["status"]["code"] == 200
    assert len(calls) == 2
    assert request.uri == "https://example.com/path12345"


def test_can_play_response_for_returns_false_when_filter_returns_none():
    cassette = _make_cassette(lambda request: None)
    request = Request("GET", "https://example.com/path", None, {})

    assert cassette.can_play_response_for(request) is False
