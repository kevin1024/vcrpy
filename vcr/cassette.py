import collections
import collections.abc
import copy
import inspect
import logging
import threading
from inspect import iscoroutinefunction

import wrapt

from . import matchers
from ._handle_coroutine import handle_coroutine
from .errors import CassetteOverwriteError, MissingMetadataError, UnhandledHTTPRequestError
from .filters import sensitive_data_hooks
from .matchers import get_matchers_results, method, requests_match, uri
from .patch import patch_cassette, validate_skip_patchers
from .persisters.filesystem import CassetteDecodeError, CassetteNotFoundError, FilesystemPersister
from .record_mode import RecordMode
from .serializers import yamlserializer
from .util import partition_dict

log = logging.getLogger(__name__)


class _PlaybackMiss(UnhandledHTTPRequestError):
    """No response was available when play_response tried to claim it."""


# Matchers whose comparison is a plain equality test on one request attribute.
# They can be turned into a hashable key, which lets a save compare the file it
# is rewriting against the interactions it holds in linear time. A matcher that
# is not listed here (body, headers, or a user's own matcher) has no key and
# makes the merge fall back to pairwise comparisons.
_MATCHER_KEYS = {
    matchers.method: lambda request: request.method,
    matchers.uri: lambda request: matchers._normalized_uri(request),
    matchers.scheme: lambda request: request.scheme,
    matchers.host: lambda request: request.host,
    matchers.port: lambda request: request.port,
    # ``_normalized_path`` takes the request since #1141, so that it can see
    # semicolon parameters in the URI.
    matchers.path: matchers._normalized_path,
    # ``Request.query`` is a list of pairs, so it has no hash; its repr compares
    # the same way the query matcher does.
    matchers.query: lambda request: repr(request.query),
}


def _interactions_to_dict(interactions):
    return {
        "requests": [request for request, _ in interactions],
        "responses": [response for _, response in interactions],
    }


def _requests_match_stored(request, stored_request, match_on):
    """``requests_match`` that tolerates a request whose URI can't be parsed.

    A request read from a cassette can hold a ``filter_sensitive_data``
    placeholder where its port belongs (``http://localhost:<PORT>/``), and the
    URL parser rejects that port. In that case compare the text instead, which
    is what is on both sides of the merge.
    """
    try:
        return requests_match(request, stored_request, match_on)
    except ValueError:
        return request.method == stored_request.method and request.uri == stored_request.uri


def _stored_request_identity(request):
    """The request as a cassette stores it, independent of the matchers.

    Used to recognize an entry this cassette loaded or wrote when the matchers
    aren't enough: a matcher may be registered that never matches, and a file
    entry we wrote ourselves must still be recognized as ours.
    """
    body = request.body_bytes
    if isinstance(body, str):
        body = body.encode("utf-8")
    headers = tuple(sorted((name.lower(), value) for name, value in request.headers.items()))
    return request.method, request.uri, body, headers


class CassetteContextDecorator:
    """Context manager/decorator that handles installing the cassette and
    removing cassettes.

    This class defers the creation of a new cassette instance until
    the point at which it is installed by context manager or
    decorator. The fact that a new cassette is used with each
    application prevents the state of any cassette from interfering
    with another.

    Instances of this class are NOT reentrant as context managers.
    However, functions that are decorated by
    ``CassetteContextDecorator`` instances ARE reentrant. See the
    implementation of ``__call__`` on this class for more details.
    There is also a guard against attempts to reenter instances of
    this class as a context manager in ``__exit__``.
    """

    _non_cassette_arguments = (
        "path_transformer",
        "func_path_generator",
        "record_on_exception",
    )

    @classmethod
    def from_args(cls, cassette_class, **kwargs):
        return cls(cassette_class, lambda: dict(kwargs))

    def __init__(self, cls, args_getter):
        self.cls = cls
        self._args_getter = args_getter
        self.__finish = None
        self.__cassette = None

    def _patch_generator(self, cassette):
        with patch_cassette(cassette):
            log_format = "{action} context for cassette at {path}."
            log.debug(log_format.format(action="Entering", path=cassette._path))
            yield cassette
            log.debug(log_format.format(action="Exiting", path=cassette._path))

    def __enter__(self):
        # This assertion is here to prevent the dangerous behavior
        # that would result from forgetting about a __finish before
        # completing it.
        # How might this condition be met? Here is an example:
        # context_decorator = Cassette.use('whatever')
        # with context_decorator:
        #     with context_decorator:
        #         pass
        assert self.__finish is None, "Cassette already open."
        other_kwargs, cassette_kwargs = partition_dict(
            lambda key, _: key in self._non_cassette_arguments,
            self._args_getter(),
        )
        if "path" not in cassette_kwargs:
            # Only a decorator can name a cassette after its function (#570).
            raise TypeError(
                "use_cassette() needs a path when it's used as a context manager. "
                "It can be left out only when decorating a function, to name the "
                "cassette after the function.",
            )
        if other_kwargs.get("path_transformer"):
            transformer = other_kwargs["path_transformer"]
            cassette_kwargs["path"] = transformer(cassette_kwargs["path"])
        self.__cassette = self.cls.load(**cassette_kwargs)
        self.__finish = self._patch_generator(self.__cassette)
        return next(self.__finish)

    def __exit__(self, *exc_info):
        exception_was_raised = any(exc_info)
        try:
            record_on_exception = self._args_getter().get("record_on_exception", True)
            if record_on_exception or not exception_was_raised:
                self.__cassette._save()
        finally:
            self.__cassette = None
            # Fellow programmer, don't remove this `next`, if `self.__finish` is
            # not consumed the unpatcher functions accumulated in the `exit_stack`
            # object created in `_patch_generator` will not be called until
            # `exit_stack` is not garbage collected.
            # This works in CPython but not in Pypy, where the unpatchers will not
            # be called until much later.
            next(self.__finish, None)
            self.__finish = None

    @wrapt.decorator
    def __call__(self, function, instance, args, kwargs):
        # This awkward cloning thing is done to ensure that decorated
        # functions are reentrant. This is required for thread
        # safety and the correct operation of recursive functions.
        args_getter = self._build_args_getter_for_decorator(function)
        return type(self)(self.cls, args_getter)._execute_function(function, args, kwargs)

    def _execute_function(self, function, args, kwargs):
        def handle_function(cassette):
            if cassette.inject:
                return function(cassette, *args, **kwargs)
            else:
                return function(*args, **kwargs)

        if iscoroutinefunction(function):
            return handle_coroutine(vcr=self, fn=handle_function)
        if inspect.isgeneratorfunction(function):
            return self._handle_generator(fn=handle_function)

        return self._handle_function(fn=handle_function)

    def _handle_generator(self, fn):
        """Wraps a generator so that we're inside the cassette context for the
        duration of the generator.
        """
        with self as cassette:
            return (yield from fn(cassette))

    def _handle_function(self, fn):
        with self as cassette:
            return fn(cassette)

    @staticmethod
    def get_function_name(function):
        return function.__name__

    def _build_args_getter_for_decorator(self, function):
        def new_args_getter():
            kwargs = self._args_getter()
            if "path" not in kwargs:
                name_generator = kwargs.get("func_path_generator") or self.get_function_name
                path = name_generator(function)
                kwargs["path"] = path
            return kwargs

        return new_args_getter


class Cassette:
    """A container for recorded requests and responses"""

    @classmethod
    def load(cls, **kwargs):
        """Instantiate and load the cassette stored at the specified path."""
        new_cassette = cls(**kwargs)
        new_cassette._load()
        return new_cassette

    @classmethod
    def use_arg_getter(cls, arg_getter):
        return CassetteContextDecorator(cls, arg_getter)

    @classmethod
    def use(cls, **kwargs):
        return CassetteContextDecorator.from_args(cls, **kwargs)

    def __init__(
        self,
        path,
        serializer=None,
        persister=None,
        record_mode=RecordMode.ONCE,
        match_on=(uri, method),
        before_record_request=None,
        before_record_response=None,
        custom_patches=(),
        inject=False,
        allow_playback_repeats=False,
        drop_unused_requests=False,
        filter_sensitive_data=(),
        before_save_interaction=None,
        after_load_interaction=None,
        skip_patchers=(),
    ):
        self._persister = persister or FilesystemPersister
        self._path = path
        self._serializer = serializer or yamlserializer
        self._match_on = match_on
        # Set when the file couldn't be read at load: _load() then treats it as
        # empty and warns, so a save may record over it. A file that was readable
        # then and isn't now is another matter, see _merge_foreign_interactions().
        self._file_was_unreadable = False
        self._before_record_request = before_record_request or (lambda x: x)
        log.info(self._before_record_request)
        self._before_record_response = before_record_response or (lambda x: x)
        self.inject = inject
        self.record_mode = record_mode
        self.custom_patches = custom_patches
        self.allow_playback_repeats = allow_playback_repeats
        self.drop_unused_requests = drop_unused_requests
        # Hooks run on each interaction as the cassette is saved and loaded.
        # filter_sensitive_data hides values after the user's save hooks and
        # restores them before the user's load hooks, so those see real values.
        self._before_save_interaction = _hooks(before_save_interaction)
        after_load_hooks = _hooks(after_load_interaction)
        # A user hook may change a loaded request in place, and
        # before_record_request runs on loaded requests too (in append), so the
        # stored copy the merge compares against has to be made first.
        # filter_sensitive_data's own hook returns new objects, so it needs none.
        self._copy_loaded_requests = bool(after_load_hooks) or before_record_request is not None
        self._after_load_interaction = after_load_hooks
        if filter_sensitive_data:
            hide, restore = sensitive_data_hooks(filter_sensitive_data)
            self._before_save_interaction.append(hide)
            self._after_load_interaction.insert(0, restore)
        self.skip_patchers = validate_skip_patchers(skip_patchers)

        # self.data is the list of (req, resp) tuples
        self.data = []
        # Values stored with get_metadata, saved in the cassette next to the interactions.
        self._metadata = {}
        self._playback_lock = threading.Lock()
        self.play_counts = collections.Counter()
        self.dirty = False
        self.rewound = False

        # Subsets of self.data to store old and played interactions
        self._old_interactions = []
        self._played_interactions = []
        # Interactions this cassette knows are in the file, in the form they are
        # stored there: the loaded ones as they were on disk, before the
        # after_load hooks ran, then the ones this cassette last wrote.
        self._known_file_interactions = []
        # Number of entries at the start of self.data that came from the file
        self._loaded_count = 0

    @property
    def path(self):
        """The path the cassette is saved to and loaded from."""
        return self._path

    @property
    def play_count(self):
        with self._playback_lock:
            return sum(self.play_counts.values())

    @property
    def all_played(self):
        """Returns True if all responses have been played, False otherwise."""
        with self._playback_lock:
            return len(self.play_counts) == len(self)

    @property
    def requests(self):
        return [request for (request, response) in self.data]

    @property
    def responses(self):
        return [response for (request, response) in self.data]

    @property
    def write_protected(self):
        return (self.rewound and self.record_mode == RecordMode.ONCE) or self.record_mode == RecordMode.NONE

    def append(self, request, response):
        """Add a request, response pair to this cassette"""
        request = self._before_record_request(request)
        if not request:
            return
        self._append_filtered_request(request, response)

    def _append_filtered_request(self, request, response):
        """Add a response for a request that has already passed the request filters."""
        log.info("Appending request %s and response %s", request, response)
        # Deepcopy is here because mutation of `response` will corrupt the
        # real response.
        response = copy.deepcopy(response)
        response = self._before_record_response(response)
        if response is None:
            return
        self.data.append((request, response))
        self.dirty = True

    def filter_request(self, request):
        return self._before_record_request(request)

    def _responses(self, request):
        """
        internal API, returns an iterator with all responses matching
        the request.
        """
        request = self._before_record_request(request)
        for index, (stored_request, response) in enumerate(self.data):
            if requests_match(request, stored_request, self._match_on):
                yield index, response

    def can_play_response_for(self, request):
        request = self._before_record_request(request)
        return (
            request
            and request in self
            and self.record_mode != RecordMode.ALL
            and (self.rewound or self.allow_playback_repeats)
        )

    def _try_play_response(self, request):
        # Another worker can claim the last response between checking and playing.
        if self.can_play_response_for(request):
            try:
                return self.play_response(request)
            except _PlaybackMiss:
                return None
        return None

    def play_response(self, request):
        """
        Get the response corresponding to a request, but only if it
        hasn't been played back before, and mark it as played.
        """
        for index, response in self._responses(request):
            # Matchers can run user code. Only lock while claiming the response.
            with self._playback_lock:
                if self.play_counts[index] and not self.allow_playback_repeats:
                    continue
                # Remember each loaded interaction once, however often it's played,
                # for drop_unused_requests. Interactions recorded now are saved anyway.
                if self.play_counts[index] == 0 and index < self._loaded_count:
                    # Use stored (possibly modified) request, not the raw incoming request
                    self._played_interactions.append((self.data[index][0], response))
                self.play_counts[index] += 1
                return response
        # The cassette doesn't contain the request asked for.
        raise _PlaybackMiss(
            f"The cassette ({self._path!r}) doesn't contain the request ({request!r}) asked for",
        )

    def responses_of(self, request):
        """
        Find the responses corresponding to a request.
        This function isn't actually used by VCR internally, but is
        provided as an external API.
        """
        responses = [response for index, response in self._responses(request)]

        if responses:
            return responses
        # The cassette doesn't contain the request asked for.
        raise UnhandledHTTPRequestError(
            f"The cassette ({self._path!r}) doesn't contain the request ({request!r}) asked for",
        )

    def rewind(self):
        with self._playback_lock:
            self.play_counts = collections.Counter()

    def find_requests_with_most_matches(self, request):
        """
        Get the most similar request(s) stored in the cassette
        of a given request as a list of tuples like this:
        - the request object
        - the successful matchers as string
        - the failed matchers and the related assertion message with the difference details as strings tuple

        This is useful when a request failed to be found,
        we can get the similar request(s) in order to know what have changed in the request parts.
        """
        best_matches = []
        request = self._before_record_request(request)
        for _, (stored_request, _) in enumerate(self.data):
            successes, fails = get_matchers_results(request, stored_request, self._match_on)
            best_matches.append((len(successes), stored_request, successes, fails))
        best_matches.sort(key=lambda t: t[0], reverse=True)
        # Get the first best matches (multiple if equal matches)
        final_best_matches = []

        if not best_matches:
            return final_best_matches

        previous_nb_success = best_matches[0][0]
        for best_match in best_matches:
            nb_success = best_match[0]
            # Do not keep matches that have 0 successes,
            # it means that the request is totally different from
            # the ones stored in the cassette
            if nb_success < 1 or previous_nb_success != nb_success:
                break
            previous_nb_success = nb_success
            final_best_matches.append(best_match[1:])

        return final_best_matches

    def get_metadata(self, key, default):
        """Return the value stored in the cassette under key.

        If the cassette has no such value, store default and return it, or
        raise MissingMetadataError if the record mode doesn't allow changing
        the cassette.
        """
        if key in self._metadata:
            return self._metadata[key]
        if self.write_protected:
            raise MissingMetadataError(cassette=self, key=key)
        self._metadata[key] = default
        self.dirty = True
        return default

    def _new_interactions(self):
        """List of new HTTP interactions (request/response tuples)"""
        new_interactions = []
        for request, response in self.data:
            if all(
                not requests_match(request, old_request, self._match_on)
                for old_request, _ in self._old_interactions
            ):
                new_interactions.append((request, response))
        return new_interactions

    def _rerecorded_interactions(self):
        """Interactions to save in "all" mode.

        Interactions recorded now replace the loaded ones they match, so
        re-recording doesn't duplicate them. Loaded interactions that weren't
        re-recorded are kept, unless drop_unused_requests is set.
        """
        loaded = self.data[: self._loaded_count]
        recorded = self.data[self._loaded_count :]
        if self.drop_unused_requests:
            return recorded
        kept = [
            (old_request, old_response)
            for old_request, old_response in loaded
            if not any(requests_match(request, old_request, self._match_on) for request, _ in recorded)
        ]
        return kept + recorded

    def _save(self, force=False):
        if self.record_mode == RecordMode.ALL:
            if not (force or self.dirty):
                return
            interactions = self._rerecorded_interactions()
        elif self.drop_unused_requests and len(self._played_interactions) < len(self._old_interactions):
            interactions = self._played_interactions + self._new_interactions()
        elif force or self.dirty:
            interactions = list(self.data)
        else:
            return

        # Hooks first: the merge compares the file against the interactions as
        # they will be stored, and what is written is what this cassette then
        # knows it has in the file.
        interactions = self._stored_interactions(interactions)
        merged = self._merge_foreign_interactions(interactions)
        self._persist(merged)
        self._known_file_interactions = interactions
        self.dirty = False

    def _stored_interactions(self, interactions):
        """Interactions as they will be stored, after the ``before_save`` hooks.

        Hooks get copies, so they cannot change the interactions in memory. The
        result is also what the cassette knows it put in the file, so the merge
        compares stored forms on both sides: a hook such as
        ``filter_sensitive_data`` that replaces a port with ``<PORT>`` is applied
        here, not after the merge.
        """
        if not self._before_save_interaction:
            return list(interactions)
        saved = []
        for request, response in interactions:
            interaction = _run_hooks(
                self._before_save_interaction,
                copy.deepcopy(request),
                copy.deepcopy(response),
                self,
            )
            if interaction is not None:
                saved.append(interaction)
        return saved

    def _merge_foreign_interactions(self, interactions):
        """Keep interactions another cassette wrote to the same file.

        Two cassettes can be open on one file at the same time, in one process or
        in two, and the one that saves last would otherwise overwrite the other's
        work with its own view. Re-read the file and keep everything this cassette
        neither loaded nor is writing.

        Interactions this cassette loaded but deliberately dropped (for example
        ``drop_unused_requests``) are still dropped: the known ones are the
        requests as the file stores them, and the interactions being written
        have had the ``before_save`` hooks applied already, so both sides are
        compared in stored form.

        Counts are per occurrence, not per distinct request: another cassette may
        have written a second response for a request this one also holds, and
        that response belongs to the file (#1121).

        Saves are merged, not synchronized: a file that can't be read now is not
        treated as empty, because it may be part-way through being written by
        another writer and overwriting it would lose that writer's interactions.
        Concurrent writes to one cassette file are out of scope here.
        """
        if not self._path:
            return interactions
        try:
            requests, responses, *_ = self._persister.load_cassette(
                self._path,
                serializer=self._serializer,
            )
        except CassetteNotFoundError:
            # Missing, or empty: there is nothing on disk to keep.
            return interactions
        except CassetteDecodeError as err:
            if self._file_was_unreadable:
                # It couldn't be read when this cassette was opened either, and
                # _load() already warned that recording may overwrite it.
                return interactions
            raise CassetteOverwriteError(
                f"Not saving cassette {self._path}: the file couldn't be read as a cassette, "
                f"so writing this cassette over it could lose interactions it holds. It may be "
                f"part-way through being written by another writer, and concurrent writes to "
                f"one cassette file aren't supported (#1121). Look at the file, then save again.",
            ) from err

        keys, known_requests = self._known_interactions(interactions)
        merged = list(interactions)
        for request, response in zip(requests, responses, strict=False):
            if keys is not None:
                key = self._interaction_key(request)
                if key is not None and keys[key] > 0:
                    # One occurrence is accounted for by this cassette; any
                    # further copy in the file was written by another one.
                    keys[key] -= 1
                    continue
            elif self._consume_known_request(known_requests, request):
                continue
            merged.append((request, response))
        return merged

    def _consume_known_request(self, known_requests, request):
        """Drop one known request matching request, and say whether one was found.

        One for one, so a repeated request another cassette wrote is not matched
        against the same known request twice. A request that is stored exactly as
        a known one comes first: the matchers may be registered functions that
        match nothing at all.
        """
        identity = _stored_request_identity(request)
        for index, known in enumerate(known_requests):
            if _stored_request_identity(known) == identity:
                del known_requests[index]
                return True
        for index, known in enumerate(known_requests):
            if _requests_match_stored(request, known, self._match_on):
                del known_requests[index]
                return True
        return False

    def _known_interactions(self, interactions):
        """Requests this cassette accounts for, one entry per occurrence.

        Returns (keys, requests): a Counter of request keys, or None with a list
        of raw requests when a matcher has no key, in which case the caller
        compares requests one by one instead. Occurrences, not distinct
        requests: a second copy of a request in the file is another cassette's
        work, unless this cassette loaded the same request twice itself (#1121).
        """
        written = collections.Counter()
        for request, _ in interactions:
            key = self._interaction_key(request)
            if key is None:
                return None, self._pairwise_known_interactions(interactions)
            written[key] += 1
        known = collections.Counter()
        for request, _ in self._known_file_interactions:
            key = self._interaction_key(request)
            if key is None:
                return None, self._pairwise_known_interactions(interactions)
            known[key] += 1
        # The interactions being written usually include the known ones, so a
        # request held by both is counted once: the larger of the two counts.
        return written | known, None

    def _pairwise_known_interactions(self, interactions):
        """Known requests for matchers that have no key, one entry per occurrence."""
        known = [request for request, _ in interactions]
        unmatched = list(known)
        for request, _ in self._known_file_interactions:
            identity = _stored_request_identity(request)
            for index, other in enumerate(unmatched):
                if _stored_request_identity(other) == identity:
                    del unmatched[index]
                    break
            else:
                for index, other in enumerate(unmatched):
                    if _requests_match_stored(request, other, self._match_on):
                        del unmatched[index]
                        break
                else:
                    known.append(request)
        return known

    def _interaction_key(self, request):
        """A hashable key for the requests this cassette considers equal, or None."""
        parts = []
        for matcher in self._match_on:
            try:
                key_part = _MATCHER_KEYS.get(matcher)
            except TypeError:
                # A matcher can be a callable that isn't hashable, e.g. a dataclass
                # instance; then there is no key to look up and requests are
                # compared one by one instead.
                return None
            if key_part is None:
                return None
            try:
                parts.append(key_part(request))
            except ValueError:
                # A stored request can hold a filter_sensitive_data placeholder
                # where its port belongs (<PORT>), which urlparse rejects. Its
                # text still identifies it: both sides of the merge are stored
                # forms, so the same placeholder appears on both.
                return ("unparsed", request.method, request.uri)
        return tuple(parts)

    def _persist(self, interactions):
        cassette_dict = _interactions_to_dict(interactions)
        if self._metadata:
            cassette_dict = {**cassette_dict, "metadata": self._metadata}
        self._persister.save_cassette(self._path, cassette_dict, serializer=self._serializer)

    def _load(self):
        self._file_was_unreadable = False
        try:
            # Persisters return (requests, responses), and metadata third if the cassette has any.
            requests, responses, *metadata = self._persister.load_cassette(
                self._path,
                serializer=self._serializer,
            )
            # An after_load hook may change a request in place, and the merge
            # still has to recognize the request as it was stored.
            if self._copy_loaded_requests:
                known_file_interactions = [
                    (copy.deepcopy(request), response)
                    for request, response in zip(requests, responses, strict=False)
                ]
            else:
                known_file_interactions = list(zip(requests, responses, strict=False))
            self._known_file_interactions = known_file_interactions
            for request, response in zip(requests, responses, strict=False):
                interaction = _run_hooks(self._after_load_interaction, request, response, self)
                if interaction is None:
                    continue
                request, response = interaction
                self.append(request, response)
                self._old_interactions.append((request, response))
            self._loaded_count = len(self.data)
            self.dirty = False
            self.rewound = True
            self._metadata = metadata[0] if metadata else {}
        except CassetteNotFoundError:
            pass
        except CassetteDecodeError:
            # Unlike a missing cassette, this one exists, so say why it's treated as empty (#501).
            self._file_was_unreadable = True
            log.warning(
                "Cassette %s exists but couldn't be loaded, so it's treated as empty, "
                "and recording may overwrite it.",
                self._path,
                exc_info=True,
            )

    def __str__(self):
        return f"<Cassette containing {len(self)} recorded response(s)>"

    def __len__(self):
        """Return the number of request,response pairs stored in here"""
        return len(self.data)

    def __contains__(self, request):
        """Return whether or not a request has been stored"""
        for index, _ in self._responses(request):
            with self._playback_lock:
                if self.play_counts[index] == 0 or self.allow_playback_repeats:
                    return True
        return False


def _hooks(hooks):
    """A list of interaction hooks from None, one function, or several.

    Like before_record_request and before_record_response, anything that
    isn't iterable is a single hook.
    """
    if hooks is None:
        return []
    if not isinstance(hooks, collections.abc.Iterable):
        return [hooks]
    return list(hooks)


def _accepts_cassette(hook):
    """Whether an interaction hook takes the cassette as a third argument."""
    try:
        inspect.signature(hook).bind(None, None, None)
    except (TypeError, ValueError):
        return False
    return True


def _run_hooks(hooks, request, response, cassette):
    """Run interaction hooks in order. Returns None if one of them drops the interaction.

    Hooks are called with the request and response, and with the cassette
    too if they accept a third argument.
    """
    for hook in hooks:
        if _accepts_cassette(hook):
            interaction = hook(request, response, cassette)
        else:
            interaction = hook(request, response)
        if interaction is None:
            return None
        if not isinstance(interaction, (tuple, list)) or len(interaction) != 2:
            name = getattr(hook, "__qualname__", repr(hook))
            raise TypeError(
                f"Interaction hook {name} must return (request, response) or None, "
                f"not {type(interaction).__name__}",
            )
        request, response = interaction
    return request, response
