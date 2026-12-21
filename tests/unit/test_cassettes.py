import contextlib
import copy
import functools
import http.client as httplib
import inspect
import os
from dataclasses import dataclass
from typing import ClassVar
from unittest import mock

import pytest
import yaml

import vcr
import vcr.cassette as cassette_module
from vcr import matchers as vcr_matchers
from vcr.cassette import Cassette
from vcr.errors import (
    CannotOverwriteExistingCassetteException,
    CassetteOverwriteError,
    MissingMetadataError,
    UnhandledHTTPRequestError,
)
from vcr.patch import force_reset
from vcr.persisters.filesystem import CassetteNotFoundError
from vcr.request import Request
from vcr.stubs import VCRHTTPSConnection


def test_cassette_load(tmpdir):
    a_file = tmpdir.join("test_cassette.yml")
    a_file.write(
        yaml.dump(
            {
                "interactions": [
                    {
                        "request": {"body": "", "uri": "foo", "method": "GET", "headers": {}},
                        "response": "bar",
                    },
                ],
            },
        ),
    )
    a_cassette = Cassette.load(path=str(a_file))
    assert len(a_cassette) == 1


def test_cassette_load_nonexistent():
    a_cassette = Cassette.load(path="something/nonexistent.yml")
    assert len(a_cassette) == 0


def test_cassette_load_empty_file(tmpdir):
    a_file = tmpdir.join("empty.yml")
    a_file.write("")
    a_cassette = Cassette.load(path=str(a_file))
    assert len(a_cassette) == 0
    assert not a_cassette.write_protected


def test_cassette_load_invalid_encoding(tmpdir):
    a_file = tmpdir.join("invalid_encoding.yml")
    with open(a_file, "wb") as fd:
        fd.write(b"\xda")
    a_cassette = Cassette.load(path=str(a_file))
    assert len(a_cassette) == 0


def test_cassette_load_invalid_encoding_logs_warning(tmpdir, caplog):
    a_file = tmpdir.join("invalid_encoding.yml")
    with open(a_file, "wb") as fd:
        fd.write(b"\xda")

    with caplog.at_level("WARNING", logger="vcr.cassette"):
        a_cassette = Cassette.load(path=str(a_file))

    assert len(a_cassette) == 0
    assert any("couldn't be loaded" in record.message for record in caplog.records)


def test_cassette_load_nonexistent_does_not_log_warning(caplog):
    with caplog.at_level("WARNING", logger="vcr.cassette"):
        a_cassette = Cassette.load(path="something/nonexistent.yml")

    assert len(a_cassette) == 0
    assert not caplog.records


def test_cassette_not_played():
    a = Cassette("test")
    assert not a.play_count


def test_cassette_append():
    a = Cassette("test")
    a.append("foo", "bar")
    assert a.requests == ["foo"]
    assert a.responses == ["bar"]


def test_cassette_len():
    a = Cassette("test")
    a.append("foo", "bar")
    a.append("foo2", "bar2")
    assert len(a) == 2


def _mock_requests_match(request1, request2, matchers):
    return request1 == request2


@mock.patch("vcr.cassette.requests_match", _mock_requests_match)
def test_cassette_contains():
    a = Cassette("test")
    a.append("foo", "bar")
    assert "foo" in a


@mock.patch("vcr.cassette.requests_match", _mock_requests_match)
def test_cassette_responses_of():
    a = Cassette("test")
    a.append("foo", "bar")
    assert a.responses_of("foo") == ["bar"]


@mock.patch("vcr.cassette.requests_match", _mock_requests_match)
def test_cassette_get_missing_response():
    a = Cassette("test")
    with pytest.raises(UnhandledHTTPRequestError):
        a.responses_of("foo")


@mock.patch("vcr.cassette.requests_match", _mock_requests_match)
def test_cassette_cant_read_same_request_twice():
    a = Cassette("test")
    a.append("foo", "bar")
    a.play_response("foo")
    with pytest.raises(UnhandledHTTPRequestError):
        a.play_response("foo")


def make_get_request():
    conn = httplib.HTTPConnection("www.python.org")
    conn.request("GET", "/index.html")
    return conn.getresponse()


@mock.patch("vcr.cassette.requests_match", return_value=True)
@mock.patch(
    "vcr.cassette.FilesystemPersister.load_cassette",
    classmethod(lambda *args, **kwargs: (("foo",), (mock.MagicMock(),))),
)
@mock.patch("vcr.cassette.Cassette.can_play_response_for", return_value=True)
@mock.patch("vcr.stubs.VCRHTTPResponse")
def test_function_decorated_with_use_cassette_can_be_invoked_multiple_times(*args):
    decorated_function = Cassette.use(path="test")(make_get_request)
    for _ in range(4):
        decorated_function()


def test_arg_getter_functionality():
    arg_getter = mock.Mock(return_value={"path": "test"})
    context_decorator = Cassette.use_arg_getter(arg_getter)

    with context_decorator as cassette:
        assert cassette._path == "test"

    arg_getter.return_value = {"path": "other"}

    with context_decorator as cassette:
        assert cassette._path == "other"

    arg_getter.return_value = {"path": "other", "filter_headers": ("header_name",)}

    @context_decorator
    def function():
        pass

    with mock.patch.object(Cassette, "load", return_value=mock.MagicMock(inject=False)) as cassette_load:
        function()
        cassette_load.assert_called_once_with(**arg_getter.return_value)


def test_cassette_not_all_played():
    a = Cassette("test")
    a.append("foo", "bar")
    assert not a.all_played


@mock.patch("vcr.cassette.requests_match", _mock_requests_match)
def test_cassette_all_played():
    a = Cassette("test")
    a.append("foo", "bar")
    a.play_response("foo")
    assert a.all_played


@mock.patch("vcr.cassette.requests_match", _mock_requests_match)
def test_cassette_allow_playback_repeats():
    a = Cassette("test", allow_playback_repeats=True)
    a.append("foo", "bar")
    a.append("other", "resp")
    for _ in range(10):
        assert a.play_response("foo") == "bar"
    assert a.play_count == 10
    assert a.all_played is False
    assert a.play_response("other") == "resp"
    assert a.play_count == 11
    assert a.all_played

    a.allow_playback_repeats = False
    with pytest.raises(UnhandledHTTPRequestError) as e:
        a.play_response("foo")
    assert str(e.value) == "\"The cassette ('test') doesn't contain the request ('foo') asked for\""
    a.rewind()
    assert a.all_played is False
    assert a.play_response("foo") == "bar"
    assert a.all_played is False
    assert a.play_response("other") == "resp"
    assert a.all_played


@mock.patch("vcr.cassette.requests_match", _mock_requests_match)
def test_cassette_rewound():
    a = Cassette("test")
    a.append("foo", "bar")
    a.play_response("foo")
    assert a.all_played

    a.rewind()
    assert not a.all_played


def test_before_record_response():
    before_record_response = mock.Mock(return_value="mutated")
    cassette = Cassette("test", before_record_response=before_record_response)
    cassette.append("req", "res")

    before_record_response.assert_called_once_with("res")
    assert cassette.responses[0] == "mutated"


def test_before_record_response_is_called_when_loading_existing_cassette(tmpdir):
    file = tmpdir.join("test_cassette.yml")
    file.write(
        yaml.dump(
            {
                "interactions": [
                    {
                        "request": {"body": "", "uri": "foo", "method": "GET", "headers": {}},
                        "response": "bar",
                    },
                ],
            },
        ),
    )

    before_record_response = mock.Mock(return_value="baz")
    cassette = Cassette.load(path=str(file), before_record_response=before_record_response)

    before_record_response.assert_called_once_with("bar")
    assert cassette.responses[0] == "baz"


def assert_get_response_body_is(value):
    conn = httplib.HTTPConnection("www.python.org")
    conn.request("GET", "/index.html")
    assert conn.getresponse().read().decode("utf8") == value


@mock.patch("vcr.cassette.requests_match", _mock_requests_match)
@mock.patch("vcr.cassette.Cassette.can_play_response_for", return_value=True)
@mock.patch("vcr.cassette.Cassette._save", return_value=True)
def test_nesting_cassette_context_managers(*args):
    first_response = {
        "body": {"string": b"first_response"},
        "headers": {},
        "status": {"message": "m", "code": 200},
    }

    second_response = copy.deepcopy(first_response)
    second_response["body"]["string"] = b"second_response"

    with contextlib.ExitStack() as exit_stack:
        first_cassette = exit_stack.enter_context(Cassette.use(path="test"))
        exit_stack.enter_context(
            mock.patch.object(first_cassette, "play_response", return_value=first_response),
        )
        assert_get_response_body_is("first_response")

        # Make sure a second cassette can supersede the first
        with (
            Cassette.use(path="test") as second_cassette,
            mock.patch.object(second_cassette, "play_response", return_value=second_response),
        ):
            assert_get_response_body_is("second_response")

        # Now the first cassette should be back in effect
        assert_get_response_body_is("first_response")


def test_nesting_context_managers_by_checking_references_of_http_connection():
    original = httplib.HTTPConnection
    with Cassette.use(path="test"):
        first_cassette_HTTPConnection = httplib.HTTPConnection
        with Cassette.use(path="test"):
            second_cassette_HTTPConnection = httplib.HTTPConnection
            assert second_cassette_HTTPConnection is not first_cassette_HTTPConnection
            with Cassette.use(path="test"):
                assert httplib.HTTPConnection is not second_cassette_HTTPConnection
                with force_reset():
                    assert httplib.HTTPConnection is original
            assert httplib.HTTPConnection is second_cassette_HTTPConnection
        assert httplib.HTTPConnection is first_cassette_HTTPConnection


def test_custom_patchers():
    class Test:
        attribute = None

    with Cassette.use(path="custom_patches", custom_patches=((Test, "attribute", VCRHTTPSConnection),)):
        assert issubclass(Test.attribute, VCRHTTPSConnection)
        assert VCRHTTPSConnection is not Test.attribute
        old_attribute = Test.attribute

        with Cassette.use(path="custom_patches", custom_patches=((Test, "attribute", VCRHTTPSConnection),)):
            assert issubclass(Test.attribute, VCRHTTPSConnection)
            assert VCRHTTPSConnection is not Test.attribute
            assert Test.attribute is not old_attribute

        assert issubclass(Test.attribute, VCRHTTPSConnection)
        assert VCRHTTPSConnection is not Test.attribute
        assert Test.attribute is old_attribute


def test_decorated_functions_are_reentrant():
    info = {"second": False}
    original_conn = httplib.HTTPConnection

    @Cassette.use(path="whatever", inject=True)
    def test_function(cassette):
        if info["second"]:
            assert httplib.HTTPConnection is not info["first_conn"]
        else:
            info["first_conn"] = httplib.HTTPConnection
            info["second"] = True
            test_function()
            assert httplib.HTTPConnection is info["first_conn"]

    test_function()
    assert httplib.HTTPConnection is original_conn


def test_cassette_use_called_without_path_uses_function_to_generate_path():
    @Cassette.use(inject=True)
    def function_name(cassette):
        assert cassette._path == "function_name"

    function_name()


def test_cassette_unpatches_after_persister_save_fails(tmp_path):
    original_connection = httplib.HTTPConnection
    persister = mock.Mock()
    persister.load_cassette.side_effect = CassetteNotFoundError
    persister.save_cassette.side_effect = OSError("save failed")
    context = Cassette.use(path=str(tmp_path / "cassette.yaml"), persister=persister)

    with pytest.raises(OSError, match="save failed") as exc_info, context as cassette:
        assert httplib.HTTPConnection is not original_connection
        cassette.dirty = True

    assert exc_info.traceback
    assert httplib.HTTPConnection is original_connection
    with context:
        assert httplib.HTTPConnection is not original_connection


def test_path_transformer_with_function_path():
    def path_transformer(path):
        return os.path.join("a", path)

    @Cassette.use(inject=True, path_transformer=path_transformer)
    def function_name(cassette):
        assert cassette._path == os.path.join("a", "function_name")

    function_name()


def test_path_transformer_with_context_manager():
    with Cassette.use(path="b", path_transformer=lambda *args: "a") as cassette:
        assert cassette._path == "a"


def test_path_transformer_None():
    with Cassette.use(path="a", path_transformer=None) as cassette:
        assert cassette._path == "a"


def test_func_path_generator():
    def generator(function):
        return os.path.join(os.path.dirname(inspect.getfile(function)), function.__name__)

    @Cassette.use(inject=True, func_path_generator=generator)
    def function_name(cassette):
        assert cassette._path == os.path.join(os.path.dirname(__file__), "function_name")

    function_name()


def test_use_as_decorator_on_coroutine():
    original_http_connection = httplib.HTTPConnection

    @Cassette.use(inject=True)
    def test_function(cassette):
        assert httplib.HTTPConnection.cassette is cassette
        assert httplib.HTTPConnection is not original_http_connection
        value = yield 1
        assert value == 1
        assert httplib.HTTPConnection.cassette is cassette
        assert httplib.HTTPConnection is not original_http_connection
        value = yield 2
        assert value == 2

    coroutine = test_function()
    value = next(coroutine)
    while True:
        try:
            value = coroutine.send(value)
        except StopIteration:
            break


def test_use_as_decorator_on_generator():
    original_http_connection = httplib.HTTPConnection

    @Cassette.use(inject=True)
    def test_function(cassette):
        assert httplib.HTTPConnection.cassette is cassette
        assert httplib.HTTPConnection is not original_http_connection
        yield 1
        assert httplib.HTTPConnection.cassette is cassette
        assert httplib.HTTPConnection is not original_http_connection
        yield 2

    assert list(test_function()) == [1, 2]


@mock.patch("vcr.cassette.get_matchers_results")
def test_find_requests_with_most_matches_one_similar_request(mock_get_matchers_results):
    mock_get_matchers_results.side_effect = [
        (["method"], [("path", "failed : path"), ("query", "failed : query")]),
        (["method", "path"], [("query", "failed : query")]),
        ([], [("method", "failed : method"), ("path", "failed : path"), ("query", "failed : query")]),
    ]

    cassette = Cassette("test")
    for request in range(1, 4):
        cassette.append(request, "response")
    result = cassette.find_requests_with_most_matches("fake request")
    assert result == [(2, ["method", "path"], [("query", "failed : query")])]


@mock.patch("vcr.cassette.get_matchers_results")
def test_find_requests_with_most_matches_no_similar_requests(mock_get_matchers_results):
    mock_get_matchers_results.side_effect = [
        ([], [("path", "failed : path"), ("query", "failed : query")]),
        ([], [("path", "failed : path"), ("query", "failed : query")]),
        ([], [("path", "failed : path"), ("query", "failed : query")]),
    ]

    cassette = Cassette("test")
    for request in range(1, 4):
        cassette.append(request, "response")
    result = cassette.find_requests_with_most_matches("fake request")
    assert result == []


@mock.patch("vcr.cassette.get_matchers_results")
def test_find_requests_with_most_matches_many_similar_requests(mock_get_matchers_results):
    mock_get_matchers_results.side_effect = [
        (["method", "path"], [("query", "failed : query")]),
        (["method"], [("path", "failed : path"), ("query", "failed : query")]),
        (["method", "path"], [("query", "failed : query")]),
    ]

    cassette = Cassette("test")
    for request in range(1, 4):
        cassette.append(request, "response")
    result = cassette.find_requests_with_most_matches("fake request")
    assert result == [
        (1, ["method", "path"], [("query", "failed : query")]),
        (3, ["method", "path"], [("query", "failed : query")]),
    ]


def test_used_interactions(tmpdir):
    interactions = [
        {"request": {"body": "", "uri": "foo1", "method": "GET", "headers": {}}, "response": "bar1"},
        {"request": {"body": "", "uri": "foo2", "method": "GET", "headers": {}}, "response": "bar2"},
        {"request": {"body": "", "uri": "foo3", "method": "GET", "headers": {}}, "response": "bar3"},
    ]
    file = tmpdir.join("test_cassette.yml")
    file.write(yaml.dump({"interactions": [interactions[0], interactions[1]]}))

    cassette = Cassette.load(path=str(file))
    request = Request._from_dict(interactions[1]["request"])
    cassette.play_response(request)
    assert len(cassette._played_interactions) < len(cassette._old_interactions)

    request = Request._from_dict(interactions[2]["request"])
    cassette.append(request, interactions[2]["response"])
    assert len(cassette._new_interactions()) == 1

    used_interactions = cassette._played_interactions + cassette._new_interactions()
    assert len(used_interactions) == 2

    # Also verify that we can account for request modification
    file2 = tmpdir.join("test_cassette2.yml")
    file2.write(yaml.dump({"interactions": [interactions[0]]}))

    def filter_auth_header(request: Request) -> Request:
        request = copy.deepcopy(request)
        if "Authorization" in request.headers:
            del request.headers["Authorization"]
        return request

    # Play response with a raw request that has header to be filtered
    cassette2 = Cassette.load(
        path=str(file2),
        before_record_request=filter_auth_header,
        drop_unused_requests=True,
    )
    cassette2.play_response(
        Request._from_dict(
            {
                "body": "",
                "uri": "foo1",
                "method": "GET",
                "headers": {"Authorization": "Bearer secret-token"},
            },
        ),
    )
    assert len(cassette2._played_interactions) == 1
    played_request, _ = cassette2._played_interactions[0]
    assert "Authorization" not in played_request.headers, "Expected played request's header to be filtered"

    # Save and verify the cassette doesn't contain Authorization
    cassette2._save(force=True)
    with file2.open() as f:
        saved_content = f.read()
    assert "Authorization" not in saved_content
    assert "secret-token" not in saved_content


class _MemoryPersister:
    cassettes: ClassVar[dict] = {}

    @classmethod
    def load_cassette(cls, cassette_path, serializer):
        if cassette_path not in cls.cassettes:
            raise CassetteNotFoundError
        return cls.cassettes[cassette_path]

    @classmethod
    def save_cassette(cls, cassette_path, cassette_dict, serializer):
        cls.cassettes[cassette_path] = (cassette_dict["requests"], cassette_dict["responses"])


def _secret_interaction(secret):
    request = Request(
        "POST",
        f"http://example.com/?key={secret}",
        f"token={secret}",
        {"Authorization": secret},
    )
    response = {
        "status": {"code": 200, "message": "OK"},
        "headers": {"X-Echo": [secret]},
        "body": {"string": f'{{"token": "{secret}"}}'.encode()},
    }
    return request, response


@pytest.mark.parametrize(
    "filter_sensitive_data",
    [
        {"<TOKEN>": "s3cret"},
        [("<TOKEN>", "s3cret")],
        {"<TOKEN>": lambda request, response: "s3cret"},
    ],
)
def test_filter_sensitive_data_hides_on_save_and_restores_on_load(filter_sensitive_data):
    path = f"sensitive-{id(filter_sensitive_data)}"
    cassette = Cassette(path, persister=_MemoryPersister, filter_sensitive_data=filter_sensitive_data)
    cassette.append(*_secret_interaction("s3cret"))
    cassette._save()

    requests, responses = _MemoryPersister.cassettes[path]
    saved = repr([r._to_dict() for r in requests]) + repr(responses)
    assert "s3cret" not in saved
    assert saved.count("<TOKEN>") == 5

    loaded = Cassette.load(path=path, persister=_MemoryPersister, filter_sensitive_data=filter_sensitive_data)
    request, response = loaded.data[0]
    expected_request, expected_response = _secret_interaction("s3cret")
    assert request._to_dict() == expected_request._to_dict()
    assert response == expected_response


def test_filter_sensitive_data_skips_missing_values():
    # e.g. an environment variable that isn't set in CI
    path = "sensitive-missing"
    cassette = Cassette(
        path,
        persister=_MemoryPersister,
        filter_sensitive_data={"<TOKEN>": None, "": "s3cret"},
    )
    cassette.append(*_secret_interaction("s3cret"))
    cassette._save()

    requests, _ = _MemoryPersister.cassettes[path]
    assert requests[0].uri == "http://example.com/?key=s3cret"


def test_filter_sensitive_data_accepts_non_string_values():
    path = "sensitive-port"
    cassette = Cassette(path, persister=_MemoryPersister, filter_sensitive_data={"<PORT>": 8080})
    cassette.append(Request("GET", "http://example.com:8080/", "", {}), {"body": {"string": b"port 8080"}})
    cassette._save()

    requests, responses = _MemoryPersister.cassettes[path]
    assert requests[0].uri == "http://example.com:<PORT>/"
    assert responses[0]["body"]["string"] == b"port <PORT>"


def test_filter_sensitive_data_saves_and_loads_a_port_placeholder_in_a_file(tmpdir):
    path = str(tmpdir.join("sensitive-port.yml"))
    response = {"status": {"code": 200, "message": "OK"}, "headers": {}, "body": {"string": b"port 8080"}}
    cassette = Cassette(path, filter_sensitive_data={"<PORT>": 8080})
    cassette.append(Request("GET", "http://example.com:8080/", "", {}), response)
    cassette._save()

    with open(path) as f:
        assert "uri: http://example.com:<PORT>/" in f.read()

    loaded = Cassette.load(path=path, filter_sensitive_data={"<PORT>": 8080})
    request, loaded_response = loaded.data[0]
    assert request.uri == "http://example.com:8080/"
    assert request.port == 8080
    assert loaded_response["body"]["string"] == b"port 8080"


def _hooked_cassette(path, **kwargs):
    return Cassette(path, persister=_MemoryPersister, **kwargs)


def _interaction(uri="http://example.com/", body=b"hello"):
    return Request("GET", uri, "", {}), {"status": {"code": 200, "message": "OK"}, "body": {"string": body}}


def test_before_save_interaction_changes_the_saved_cassette_only():
    def shout(request, response):
        response["body"]["string"] = response["body"]["string"].upper()
        return request, response

    cassette = _hooked_cassette("hooks-save", before_save_interaction=shout)
    cassette.append(*_interaction())
    cassette._save()

    _, responses = _MemoryPersister.cassettes["hooks-save"]
    assert responses[0]["body"]["string"] == b"HELLO"
    # The hook got a copy: the interaction in memory is unchanged.
    assert cassette.data[0][1]["body"]["string"] == b"hello"


def test_before_save_interaction_can_drop_interactions():
    def drop_secret_paths(request, response):
        return None if request.path == "/secret" else (request, response)

    cassette = _hooked_cassette("hooks-drop", before_save_interaction=drop_secret_paths)
    cassette.append(*_interaction("http://example.com/secret"))
    cassette.append(*_interaction("http://example.com/public"))
    cassette._save()

    requests, _ = _MemoryPersister.cassettes["hooks-drop"]
    assert [r.path for r in requests] == ["/public"]


def test_after_load_interaction_changes_and_skips_loaded_interactions():
    _MemoryPersister.cassettes["hooks-load"] = (
        [_interaction("http://example.com/a")[0], _interaction("http://example.com/b")[0]],
        [_interaction()[1], _interaction()[1]],
    )

    def hooks(request, response):
        if request.path == "/b":
            return None
        response["body"]["string"] = b"changed"
        return request, response

    cassette = Cassette.load(path="hooks-load", persister=_MemoryPersister, after_load_interaction=hooks)
    assert [(r.path, resp["body"]["string"]) for r, resp in cassette.data] == [("/a", b"changed")]


def test_interaction_hooks_run_in_order():
    calls = []

    def hook(name):
        def run(request, response):
            calls.append(name)
            return request, response

        return run

    cassette = _hooked_cassette("hooks-order", before_save_interaction=[hook("first"), hook("second")])
    cassette.append(*_interaction())
    cassette._save()
    assert calls == ["first", "second"]


def test_interaction_hooks_see_real_values_around_filter_sensitive_data():
    seen = {}

    def on_save(request, response):
        seen["save"] = request.uri
        return request, response

    def on_load(request, response):
        seen["load"] = request.uri
        return request, response

    options = {
        "filter_sensitive_data": {"<KEY>": "s3cret"},
        "before_save_interaction": on_save,
        "after_load_interaction": on_load,
    }
    cassette = _hooked_cassette("hooks-sensitive", **options)
    cassette.append(*_interaction("http://example.com/?key=s3cret"))
    cassette._save()
    Cassette.load(path="hooks-sensitive", persister=_MemoryPersister, **options)

    assert _MemoryPersister.cassettes["hooks-sensitive"][0][0].uri == "http://example.com/?key=<KEY>"
    assert seen == {"save": "http://example.com/?key=s3cret", "load": "http://example.com/?key=s3cret"}


def test_interaction_hooks_can_take_the_cassette():
    seen = []

    def with_cassette(request, response, cassette):
        seen.append(("save", cassette.path))
        return request, response

    def with_args(*args):
        seen.append(("args", len(args)))
        return args[:2]

    class Hook:
        def __call__(self, request, response):
            seen.append(("callable", None))
            return request, response

    def with_prefix(prefix, request, response):
        seen.append((prefix, None))
        return request, response

    hooks = [with_cassette, with_args, Hook(), functools.partial(with_prefix, "partial")]
    cassette = _hooked_cassette("hooks-cassette", before_save_interaction=hooks)
    cassette.append(*_interaction())
    cassette._save()

    assert seen == [("save", "hooks-cassette"), ("args", 3), ("callable", None), ("partial", None)]


def test_cassette_path():
    assert Cassette("path/to/cassette.yaml").path == "path/to/cassette.yaml"


def test_interaction_hook_with_wrong_return_value():
    def returns_only_the_response(request, response):
        return response

    cassette = _hooked_cassette("hooks-wrong-return", before_save_interaction=returns_only_the_response)
    cassette.append(*_interaction())
    with pytest.raises(
        TypeError,
        match=r"returns_only_the_response must return \(request, response\) or None, not dict",
    ):
        cassette._save()


def test_interaction_hooks_accept_a_tuple():
    calls = []

    def hook(request, response):
        calls.append(request.path)
        return request, response

    cassette = _hooked_cassette("hooks-tuple", before_save_interaction=(hook, hook))
    cassette.append(*_interaction())
    cassette._save()
    assert calls == ["/", "/"]


def test_drop_unused_requests_saves_repeated_interactions_once(tmpdir):
    interactions = [
        {"request": {"body": "", "uri": "foo1", "method": "GET", "headers": {}}, "response": "bar1"},
        {"request": {"body": "", "uri": "foo2", "method": "GET", "headers": {}}, "response": "bar2"},
    ]
    file = tmpdir.join("test_cassette.yml")
    file.write(yaml.dump({"interactions": interactions}))

    cassette = Cassette.load(path=str(file), allow_playback_repeats=True, drop_unused_requests=True)
    request = Request._from_dict(interactions[0]["request"])
    cassette.play_response(request)
    cassette.play_response(request)
    cassette._save()

    saved = yaml.safe_load(file.read())["interactions"]
    assert [interaction["request"]["uri"] for interaction in saved] == ["foo1"]


def _shared_cassette(tmpdir, **options):
    """Two cassettes loaded from one file before either of them saves."""
    interactions = [
        {"request": {"body": "", "uri": "foo1", "method": "GET", "headers": {}}, "response": "bar1"},
        {"request": {"body": "", "uri": "foo2", "method": "GET", "headers": {}}, "response": "bar2"},
    ]
    file = tmpdir.join("shared_cassette.yml")
    file.write(yaml.dump({"interactions": interactions}))

    first = Cassette.load(path=str(file), record_mode="new_episodes")
    second = Cassette.load(path=str(file), record_mode="new_episodes", **options)
    first.append(Request("GET", "http://example.com/first", "", {}), "first")
    first._save()
    return file, first, second, Request._from_dict(interactions[0]["request"])


def _saved_uris(file):
    return [interaction["request"]["uri"] for interaction in yaml.safe_load(file.read())["interactions"]]


def test_save_keeps_interactions_another_cassette_added(tmpdir):
    # #1106: the cassette that saves last used to overwrite the other one's work.
    file, _first, second, _request = _shared_cassette(tmpdir)

    second.append(Request("GET", "http://example.com/second", "", {}), "second")
    second._save()

    assert sorted(_saved_uris(file)) == sorted(
        ["foo1", "foo2", "http://example.com/first", "http://example.com/second"],
    )


def test_drop_unused_requests_keeps_interactions_another_cassette_added(tmpdir):
    # The loaded interactions it did not play are dropped; the foreign ones are not.
    file, _first, second, request = _shared_cassette(tmpdir, drop_unused_requests=True)

    second.play_response(request)
    second._save()

    assert _saved_uris(file) == ["foo1", "http://example.com/first"]


def test_saving_again_does_not_duplicate_merged_interactions(tmpdir):
    file, _first, second, request = _shared_cassette(tmpdir, drop_unused_requests=True)

    second.play_response(request)
    second._save()
    second._save(force=True)

    assert _saved_uris(file) == ["foo1", "http://example.com/first"]


def test_merging_keeps_repeated_interactions_written_by_another_cassette(tmpdir):
    # A cassette can hold the same request twice with different responses; the
    # merge must not collapse the other cassette's duplicates into one.
    file, _first_cassette, second, _request = _shared_cassette(tmpdir)
    request = Request("GET", "http://example.com/repeated", "", {})
    other = Cassette.load(path=str(file), record_mode="new_episodes")
    other.append(request, "one")
    other.append(request, "two")
    other._save()

    second.append(Request("GET", "http://example.com/second", "", {}), "second")
    second._save()

    saved = yaml.safe_load(file.read())["interactions"]
    repeated = [i["response"] for i in saved if i["request"]["uri"] == "http://example.com/repeated"]
    assert repeated == ["one", "two"]


def _two_cassettes_on_one_file(tmpdir, interactions, **options):
    """Two cassettes loaded from one file before either of them saves."""
    file = tmpdir.join("shared_cassette.yml")
    file.write(yaml.dump({"interactions": interactions}))
    return (
        file,
        Cassette.load(path=str(file), record_mode="new_episodes"),
        Cassette.load(path=str(file), record_mode="new_episodes", **options),
    )


def _saved_responses(file):
    return [interaction["response"] for interaction in yaml.safe_load(file.read())["interactions"]]


def test_saving_keeps_a_second_response_another_cassette_added(tmpdir):
    # #1121: both cassettes loaded one /x, the first added a second response for
    # it, and the second used to write only its own view of /x back.
    interaction = {
        "request": {"body": "", "uri": "http://example.com/x", "method": "GET", "headers": {}},
        "response": "one",
    }
    file, first, second = _two_cassettes_on_one_file(tmpdir, [interaction])
    request = Request._from_dict(interaction["request"])

    first.append(request, "two")
    first._save()
    assert _saved_responses(file) == ["one", "two"]

    second.append(Request("GET", "http://example.com/y", "", {}), "another")
    second._save()
    assert sorted(_saved_responses(file)) == ["another", "one", "two"]

    second._save(force=True)
    assert sorted(_saved_responses(file)) == ["another", "one", "two"]


def test_drop_unused_requests_keeps_a_second_response_another_cassette_added(tmpdir):
    # The occurrence this cassette loaded and did not play is dropped; the
    # response the other cassette added for the same request is not.
    interaction = {
        "request": {"body": "", "uri": "http://example.com/x", "method": "GET", "headers": {}},
        "response": "one",
    }
    file, first, second = _two_cassettes_on_one_file(tmpdir, [interaction], drop_unused_requests=True)

    first.append(Request._from_dict(interaction["request"]), "two")
    first._save()
    second._save()

    assert _saved_responses(file) == ["two"]


def test_second_response_reaches_the_file_with_pairwise_matching(tmpdir):
    # The same case when a matcher has no key, so requests are compared pairwise.
    interaction = {
        "request": {"body": "one", "uri": "http://example.com/x", "method": "GET", "headers": {}},
        "response": "one",
    }
    file = tmpdir.join("shared_cassette.yml")
    file.write(yaml.dump({"interactions": [interaction]}))
    first = Cassette.load(path=str(file), record_mode="new_episodes", match_on=[vcr_matchers.body])
    second = Cassette.load(path=str(file), record_mode="new_episodes", match_on=[vcr_matchers.body])

    first.append(Request("GET", "http://example.com/x", "one", {}), "two")
    first._save()
    second.append(Request("GET", "http://example.com/y", "another", {}), "another")
    second._save()

    assert sorted(_saved_responses(file)) == ["another", "one", "two"]


def test_a_filtered_port_placeholder_survives_repeated_saves(tmpdir):
    # filter_sensitive_data stores the port as <PORT>, which urlparse can't read
    # as a port. Both sides of the merge are stored forms, so the placeholder
    # must not raise while the cassette is saved (#1121).
    path = str(tmpdir.join("shared_cassette.yml"))
    recorder = vcr.VCR(
        record_mode="new_episodes",
        filter_sensitive_data={"<PORT>": "12345"},
    )
    for name in ("x", "y"):
        with recorder.use_cassette(path) as cassette:
            cassette.append(Request("GET", "http://localhost:12345/" + name, "", {}), name)

    with recorder.use_cassette(path) as cassette:
        assert cassette.responses == ["x", "y"]


def test_drop_unused_requests_with_a_filtered_port_placeholder(tmpdir):
    # drop_unused_requests drops the loaded requests it did not play. With
    # filter_sensitive_data the stored form holds <PORT>, so the comparison has
    # to be made in that form, or the played request looks unused (#1121).
    path = str(tmpdir.join("shared_cassette.yml"))
    record = vcr.VCR(record_mode="new_episodes", filter_sensitive_data={"<PORT>": "12345"})
    drop = vcr.VCR(
        record_mode="new_episodes",
        filter_sensitive_data={"<PORT>": "12345"},
        drop_unused_requests=True,
    )
    with record.use_cassette(path) as cassette:
        cassette.append(Request("GET", "http://localhost:12345/x", "", {}), "x")
        cassette.append(Request("GET", "http://localhost:12345/y", "", {}), "y")

    with drop.use_cassette(path) as cassette:
        assert cassette.play_response(Request("GET", "http://localhost:12345/x", "", {})) == "x"

    saved = yaml.safe_load(tmpdir.join("shared_cassette.yml").read())["interactions"]
    assert [interaction["request"]["uri"] for interaction in saved] == ["http://localhost:<PORT>/x"]


def test_after_load_hook_change_is_not_another_cassettes_interaction(tmpdir):
    # An after_load hook may change a request in place. The merge compares the
    # request as it was stored, so the changed one replaces it instead of the
    # stored one being kept as if another cassette had written it (#1121).
    path = str(tmpdir.join("shared_cassette.yml"))
    with Cassette.use(path=path) as cassette:
        cassette.append(Request("GET", "http://example.com/old", "", {}), "one")

    def rename(request, response):
        request.uri = request.uri.replace("/old", "/new")
        return request, response

    with Cassette.use(path=path, record_mode="new_episodes", after_load_interaction=rename) as cassette:
        cassette.append(Request("GET", "http://example.com/y", "", {}), "two")

    with Cassette.use(path=path) as cassette:
        assert [request.path for request in cassette.requests] == ["/new", "/y"]


def test_before_record_request_change_is_not_another_cassettes_interaction(tmpdir):
    # before_record_request runs on loaded requests too (in append) and may
    # change them in place. The merge compares against the request as stored, so
    # the changed one replaces it instead of the stored one being kept as if
    # another cassette had written it (#1121).
    path = str(tmpdir.join("shared_cassette.yml"))
    with Cassette.use(path=path) as cassette:
        cassette.append(Request("GET", "http://example.com/?k=MARKER", "", {}), "one")

    def scrub(request):
        request.uri = request.uri.replace("MARKER", "X")
        return request

    with Cassette.use(path=path, record_mode="new_episodes", before_record_request=scrub) as cassette:
        cassette.append(Request("GET", "http://example.com/y", "", {}), "two")

    assert "MARKER" not in tmpdir.join("shared_cassette.yml").read()


@dataclass
class _UnhashableSameURI:
    """A custom matcher that compares URIs, unhashable like most dataclasses."""

    __name__ = "same_uri"

    def __call__(self, request1, request2):
        return request1.uri == request2.uri


def test_unhashable_matcher_falls_back_to_pairwise_matching(tmpdir):
    # Matchers are looked up in a table of keyed matchers; one that isn't
    # hashable (a dataclass instance) must fall back to comparing requests,
    # not raise TypeError (#1121).
    matcher = _UnhashableSameURI()
    path = str(tmpdir.join("shared_cassette.yml"))
    first = Cassette.load(path=path, record_mode="new_episodes", match_on=[matcher])
    first.append(Request("GET", "http://example.com/x", "", {}), "x")
    first._save()

    second = Cassette.load(path=path, record_mode="new_episodes", match_on=[matcher])
    second.append(Request("GET", "http://example.com/y", "", {}), "y")
    second._save()

    saved = Cassette.load(path=path, match_on=[matcher])
    assert saved.responses == ["x", "y"]
    assert saved.play_response(Request("GET", "http://example.com/y", "", {})) == "y"


def test_saving_twice_with_a_matcher_that_never_matches_does_not_duplicate(tmpdir):
    # A save must recognize the entries it wrote itself even when the matcher
    # matches nothing, or saving twice keeps a second copy (#1121).
    def never(request1, request2):
        return False

    path = str(tmpdir.join("shared_cassette.yml"))
    cassette = Cassette.load(path=path, record_mode="new_episodes", match_on=[never])
    cassette.append(Request("GET", "http://example.com/x", "", {}), "one")
    cassette._save()
    cassette._save(force=True)

    assert len(Cassette.load(path=path)) == 1


def test_dropping_an_interaction_twice_keeps_another_cassettes_response(tmpdir):
    # drop_unused_requests saves even when it has nothing to write, and the
    # second save must not drop the occurrence the first one already dropped
    # from the file: that occurrence is gone, and the file may hold another
    # cassette's response for the same request (#1121).
    path = str(tmpdir.join("shared_cassette.yml"))

    def load(**options):
        return Cassette.load(path=path, record_mode="new_episodes", **options)

    def record(cassette, response):
        cassette.append(Request("GET", "http://example.com/x", "", {}), response)
        cassette._save()

    record(load(), "one")
    first, second = load(), load(drop_unused_requests=True)
    record(first, "two")

    second._save()
    assert load().responses == ["two"]
    second._save()
    assert load().responses == ["two"]


def test_merging_a_shared_cassette_does_not_compare_every_pair(tmpdir):
    # Merging must not turn saving a large cassette into a quadratic scan.
    interactions = [
        {"request": {"body": "", "uri": f"foo{i}", "method": "GET", "headers": {}}, "response": f"bar{i}"}
        for i in range(500)
    ]
    file = tmpdir.join("large_cassette.yml")
    file.write(yaml.dump({"interactions": interactions}))
    cassette = Cassette.load(path=str(file), record_mode="new_episodes")
    cassette.append(Request("GET", "http://example.com/new", "", {}), "new")

    calls = []
    real_requests_match = cassette_module.requests_match

    def counting_requests_match(request, other, match_on):
        calls.append(request)
        return real_requests_match(request, other, match_on)

    with mock.patch.object(cassette_module, "requests_match", counting_requests_match):
        cassette._save()

    assert calls == []
    assert len(_saved_uris(file)) == 501


def test_merging_falls_back_to_pairwise_matching_for_custom_matchers(tmpdir):
    interactions = [
        {"request": {"body": "one", "uri": "foo1", "method": "GET", "headers": {}}, "response": "bar1"},
    ]
    file = tmpdir.join("body_cassette.yml")
    file.write(yaml.dump({"interactions": interactions}))
    first = Cassette.load(path=str(file), record_mode="new_episodes", match_on=[vcr_matchers.body])
    second = Cassette.load(path=str(file), record_mode="new_episodes", match_on=[vcr_matchers.body])
    first.append(Request("GET", "http://example.com/other", "two", {}), "second")
    first._save()

    second.append(Request("GET", "http://example.com/third", "three", {}), "third")
    second._save()

    assert sorted(
        interaction["request"]["body"] for interaction in yaml.safe_load(file.read())["interactions"]
    ) == [
        "one",
        "three",
        "two",
    ]


def test_a_partially_written_cassette_is_not_overwritten(tmp_path):
    # kevin1024's test_partial_write: another writer is part-way through
    # replacing the file when this cassette saves. Its interactions can't be
    # merged, so the save is refused rather than writing over them.
    path = tmp_path / "shared.yaml"
    with (
        pytest.raises(CassetteOverwriteError),
        vcr.use_cassette(str(path), record_mode="new_episodes") as cassette,
    ):
        cassette.append(Request("GET", "http://example.com/x", None, {}), "one")
        path.write_text("version: 1\n")

    assert path.read_text() == "version: 1\n"


def test_a_cassette_cut_off_mid_write_is_not_overwritten(tmp_path):
    # The same, but the other writer stopped inside a YAML value, so the file
    # isn't even parseable.
    path = tmp_path / "shared.yaml"
    cut_off = "version: 1\ninteractions:\n- request:\n    uri: 'http://exa"
    with (
        pytest.raises(CassetteOverwriteError),
        vcr.use_cassette(str(path), record_mode="new_episodes") as cassette,
    ):
        cassette.append(Request("GET", "http://example.com/x", None, {}), "one")
        path.write_text(cut_off)

    assert path.read_text() == cut_off


def test_a_cassette_that_could_not_be_loaded_is_recorded_over(tmpdir):
    # #501: a file that couldn't be read when the cassette was opened is treated
    # as empty with a warning, so recording over it is what the warning said.
    file = tmpdir.join("invalid_encoding.yml")
    with open(file, "wb") as fd:
        fd.write(b"\xda")
    cassette = Cassette.load(path=str(file), record_mode="new_episodes")

    cassette.append(Request("GET", "http://example.com/x", "", {}), "one")
    cassette._save()

    assert yaml.safe_load(file.read())["interactions"][0]["response"] == "one"


def test_saving_twice_with_the_default_matchers_does_not_duplicate(tmp_path):
    # The default match_on includes ``path``, whose key helper takes the request
    # since #1141; the second save has to key the requests it loaded.
    path = tmp_path / "cassette.yaml"
    for uri in ("http://example.com/one", "http://example.com/two"):
        with vcr.use_cassette(str(path), record_mode="new_episodes") as cassette:
            cassette.append(Request("GET", uri, "", {}), uri)

    saved = yaml.safe_load(path.read_text())["interactions"]
    assert [interaction["request"]["uri"] for interaction in saved] == [
        "http://example.com/one",
        "http://example.com/two",
    ]


def test_merging_keeps_a_different_semicolon_parameter(tmp_path):
    # #1141: a semicolon parameter is part of the path when matching, so two
    # requests that differ in it are not each other's copy.
    path = tmp_path / "cassette.yaml"
    path.write_text(yaml.dump({"interactions": [_semicolon_interaction(";version=1", "one")]}))
    cassette = Cassette.load(path=str(path), record_mode="new_episodes", match_on=[vcr_matchers.path])

    # Another cassette replaces the file's interaction with a different one.
    path.write_text(yaml.dump({"interactions": [_semicolon_interaction(";version=2", "two")]}))
    cassette._save(force=True)

    assert [interaction["response"] for interaction in yaml.safe_load(path.read_text())["interactions"]] == [
        "one",
        "two",
    ]


def _semicolon_interaction(parameter, response):
    request = {"body": "", "uri": f"http://example.com/items{parameter}", "method": "GET", "headers": {}}
    return {"request": request, "response": response}


def test_allow_playback_repeats_while_recording():
    cassette = Cassette("test", allow_playback_repeats=True)
    request = Request("GET", "http://example.com/", "", {})
    assert not cassette.can_play_response_for(request)

    cassette.append(request, "response")
    assert cassette.can_play_response_for(request)
    assert cassette.play_response(request) == "response"
    assert len(cassette) == 1


def test_no_playback_while_recording_without_repeats():
    cassette = Cassette("test")
    request = Request("GET", "http://example.com/", "", {})
    cassette.append(request, "response")
    assert not cassette.can_play_response_for(request)


def test_metadata_write(tmpdir):
    file = tmpdir.join("test_cassette.yml")
    cassette = Cassette(path=str(file))

    assert cassette.get_metadata("key", "value") == "value"
    assert cassette.get_metadata("key", "default") == "value"
    assert cassette.get_metadata("otherkey", "othervalue") == "othervalue"

    cassette._save()
    assert yaml.safe_load(file.read())["metadata"] == {"key": "value", "otherkey": "othervalue"}


def test_no_metadata_is_not_saved(tmpdir):
    file = tmpdir.join("test_cassette.yml")
    cassette = Cassette(path=str(file))
    cassette.append(Request("GET", "http://example.com/", "", {}), "response")
    cassette._save()
    assert "metadata" not in yaml.safe_load(file.read())


def _cassette_with_metadata(tmpdir):
    file = tmpdir.join("test_cassette.yml")
    file.write(
        yaml.dump(
            {
                "interactions": [
                    {
                        "request": {"body": "", "uri": "foo1", "method": "GET", "headers": {}},
                        "response": "bar1",
                    },
                ],
                "metadata": {"key": "value"},
            },
        ),
    )
    return file


def test_metadata_load(tmpdir):
    file = _cassette_with_metadata(tmpdir)
    cassette = Cassette.load(path=str(file))
    assert cassette.get_metadata("key", "default") == "value"

    with pytest.raises(MissingMetadataError) as excinfo:
        cassette.get_metadata("otherkey", "default")
    # It's a CannotOverwriteExistingCassetteException, so code that catches those catches it too.
    assert isinstance(excinfo.value, CannotOverwriteExistingCassetteException)
    assert excinfo.value.key == "otherkey"
    assert excinfo.value.reason == "missing_metadata"
    assert "'otherkey'" in str(excinfo.value)


@pytest.mark.parametrize(
    "options",
    [{"record_mode": "new_episodes"}, {"record_mode": "all"}, {"drop_unused_requests": True}],
)
def test_metadata_kept_and_added(tmpdir, options):
    file = _cassette_with_metadata(tmpdir)
    cassette = Cassette.load(path=str(file), **options)
    assert cassette.get_metadata("key", "default") == "value"
    if options.get("record_mode") == "new_episodes":
        assert cassette.get_metadata("otherkey", "othervalue") == "othervalue"
    cassette._save(force=True)

    expected = {"key": "value"}
    if options.get("record_mode") == "new_episodes":
        expected["otherkey"] = "othervalue"
    assert yaml.safe_load(file.read())["metadata"] == expected


def test_metadata_with_persister_without_metadata():
    # Persisters written before metadata return (requests, responses).
    path = "no-metadata"
    _MemoryPersister.cassettes[path] = ([Request("GET", "http://example.com/", "", {})], ["response"])
    cassette = Cassette.load(path=path, persister=_MemoryPersister, record_mode="new_episodes")
    assert len(cassette) == 1
    assert cassette.get_metadata("key", "value") == "value"


def test_play_response_override_takes_only_request():
    class CustomCassette(Cassette):
        def play_response(self, request):
            return super().play_response(request) + " from override"

    cassette = CustomCassette("test")
    request = Request("GET", "https://example.com/", None, {})
    cassette.append(request, "response")
    cassette.rewound = True
    assert cassette._try_play_response(request) == "response from override"
    assert cassette.play_count == 1


def test_play_response_override_error_propagates():
    class CustomCassette(Cassette):
        def play_response(self, request):
            raise UnhandledHTTPRequestError("custom failure")

    cassette = CustomCassette("test")
    request = Request("GET", "https://example.com/", None, {})
    cassette.append(request, "response")
    cassette.rewound = True
    with pytest.raises(UnhandledHTTPRequestError, match="custom failure"):
        cassette._try_play_response(request)
