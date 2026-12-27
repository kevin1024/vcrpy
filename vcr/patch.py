"""Utilities for patching in cassettes"""

import contextlib
import functools
import http.client as httplib
import itertools
import logging
import queue
import threading
from typing import NamedTuple
from unittest import mock

from .stubs import VCRConnection, VCRHTTPConnection, VCRHTTPSConnection

log = logging.getLogger(__name__)
# Save some of the original types for the purposes of unpatching
_HTTPConnection = httplib.HTTPConnection
_HTTPSConnection = httplib.HTTPSConnection
_pool_connections = {}

# Try to save the original types for boto3
try:
    from botocore import awsrequest
    from botocore.awsrequest import AWSHTTPConnection, AWSHTTPSConnection
except ImportError as e:
    try:
        import botocore.vendored.requests  # noqa: F401
    except ImportError:  # pragma: no cover
        pass
    else:
        raise RuntimeError(
            "vcrpy >=4.2.2 and botocore <1.11.0 are not compatible"
            "; please upgrade botocore (or downgrade vcrpy)",
        ) from e
else:
    if hasattr(awsrequest, "AWSHTTPConnectionPool"):
        _pool_connections[awsrequest.AWSHTTPConnectionPool] = AWSHTTPConnection
        _pool_connections[awsrequest.AWSHTTPSConnectionPool] = AWSHTTPSConnection

cpool = None
conn = None
# Try to save the original types for urllib3
try:
    import urllib3.connection as conn
    import urllib3.connectionpool as cpool
except ImportError:  # pragma: no cover
    pass
else:
    _VerifiedHTTPSConnection = conn.VerifiedHTTPSConnection
    _connHTTPConnection = conn.HTTPConnection
    _connHTTPSConnection = conn.HTTPSConnection
    _pool_connections[cpool.HTTPConnectionPool] = _connHTTPConnection
    _pool_connections[cpool.HTTPSConnectionPool] = _connHTTPSConnection

# Try to save the original types for requests
try:
    import requests
except ImportError:  # pragma: no cover
    pass
else:
    if requests.__build__ < 0x021602:
        raise RuntimeError(
            "vcrpy >=4.2.2 and requests <2.16.2 are not compatible"
            "; please upgrade requests (or downgrade vcrpy)",
        )


# Try to save the original types for httplib2
try:
    import httplib2
except ImportError:  # pragma: no cover
    pass
else:
    _HTTPConnectionWithTimeout = httplib2.HTTPConnectionWithTimeout
    _HTTPSConnectionWithTimeout = httplib2.HTTPSConnectionWithTimeout
    _SCHEME_TO_CONNECTION = httplib2.SCHEME_TO_CONNECTION

# Try to save the original types for Tornado
try:
    import tornado.simple_httpclient
except ImportError:  # pragma: no cover
    pass
else:
    _SimpleAsyncHTTPClient_fetch_impl = tornado.simple_httpclient.SimpleAsyncHTTPClient.fetch_impl

try:
    import tornado.curl_httpclient
except ImportError:  # pragma: no cover
    pass
else:
    _CurlAsyncHTTPClient_fetch_impl = tornado.curl_httpclient.CurlAsyncHTTPClient.fetch_impl

try:
    import aiohttp.client
except ImportError:  # pragma: no cover
    pass
else:
    _AiohttpClientSessionRequest = aiohttp.client.ClientSession._request


try:
    import httpx
except ImportError:  # pragma: no cover
    pass
else:
    _HttpxHttpTransport_handle_request = httpx.HTTPTransport.handle_request
    _HttpxAsyncHttpTransport_handle_async_request = httpx.AsyncHTTPTransport.handle_async_request
    _HttpxWsgiTransport_handle_request = httpx.WSGITransport.handle_request
    _HttpxAsgiTransport_handle_async_request = httpx.ASGITransport.handle_async_request
    _HttpxMockTransport_handle_request = httpx.MockTransport.handle_request
    _HttpxMockTransport_handle_async_request = httpx.MockTransport.handle_async_request

try:
    import httpx_curl_cffi
except ImportError:  # pragma: no cover
    pass
else:
    _HttpxCurlTransport_handle_request = httpx_curl_cffi.CurlTransport.handle_request
    _HttpxAsyncCurlTransport_handle_async_request = httpx_curl_cffi.AsyncCurlTransport.handle_async_request

try:
    import pyreqwest.compatibility.httpx
except ImportError:  # pragma: no cover
    pass
else:
    _HttpxSyncPyreqwestTransport_handle_request = (
        pyreqwest.compatibility.httpx.SyncHttpxTransport.handle_request
    )
    _HttpxPyreqwestTransport_handle_async_request = (
        pyreqwest.compatibility.httpx.HttpxTransport.handle_async_request
    )


try:
    import httpx2
except ImportError:  # pragma: no cover
    pass
else:
    _Httpx2HttpTransport_handle_request = httpx2.HTTPTransport.handle_request
    _Httpx2AsyncHttpTransport_handle_async_request = httpx2.AsyncHTTPTransport.handle_async_request
    _Httpx2WsgiTransport_handle_request = httpx2.WSGITransport.handle_request
    _Httpx2AsgiTransport_handle_async_request = httpx2.ASGITransport.handle_async_request
    _Httpx2MockTransport_handle_request = httpx2.MockTransport.handle_request
    _Httpx2MockTransport_handle_async_request = httpx2.MockTransport.handle_async_request


# Names of the patcher groups built by CassettePatcherBuilder.build().
# These are the accepted values for the ``skip_patchers`` option, which
# lets users turn off patching for individual HTTP libraries -- for
# example, skipping "httpx" when a layered client (such as httpx-aiohttp)
# would otherwise be recorded twice: once by the httpx patcher and once
# by the patcher for the transport library underneath it.
PATCHER_NAMES = (
    "httplib",
    "requests",
    "boto3",
    "urllib3",
    "httplib2",
    "tornado",
    "aiohttp",
    "httpx",
    "httpx2",
)


def validate_skip_patchers(skip_patchers):
    skip_patchers = tuple(skip_patchers)
    unknown = sorted(set(skip_patchers) - set(PATCHER_NAMES))
    if unknown:
        raise ValueError(
            f"Unknown patcher(s) in skip_patchers: {', '.join(unknown)}. "
            f"Valid patcher names are: {', '.join(PATCHER_NAMES)}",
        )
    return skip_patchers


class _Resets(threading.local):
    """One set of reset windows per thread and patch layer."""

    def __init__(self):
        self.connections = []
        self.transports = []

    def enter(self, stack, transports):
        # An abandoned generator can be finalized by a different thread.
        # Pop from the originating thread's lists in that case.
        self.connections.append(None)
        stack.callback(self.connections.pop)
        if transports:
            self.transports.append(None)
            stack.callback(self.transports.pop)


class _ThreadConnection:
    def __init__(self, stub, original, resets):
        self.stub = stub
        self.original = original
        self.resets = resets

    def __get__(self, instance, owner):
        return self.original if self.resets.connections else self.stub


class _ThreadMethod:
    def __init__(self, stub, resets):
        self.stub = stub
        self.resets = resets

    def __get__(self, instance, owner):
        method = self.stub.__wrapped__ if self.resets.transports else self.stub
        return method.__get__(instance, owner)


class _SchemeConnections(dict):
    """httplib2 looks up SCHEME_TO_CONNECTION directly in its module globals."""

    def __init__(self, stubs, resets):
        super().__init__(stubs)
        self.resets = resets

    def __getitem__(self, scheme):
        if self.resets.connections:
            return _SCHEME_TO_CONNECTION[scheme]
        return super().__getitem__(scheme)


@contextlib.contextmanager
def _patch_connection_module(module, connections):
    # Real constructors use globals like super(HTTPSConnection, self). Keep
    # the originals there, and route external attribute lookups per thread.
    previous = type(module)
    base = getattr(previous, "_vcr_base", previous)

    class ConnectionModule(base):
        _vcr_base = base

        def __getattribute__(self, name):
            value = base.__getattribute__(self, name)
            connection = connections.get(name)
            if connection is not None and value is connection.original:
                return connection.__get__(self, type(self))
            return value

    with contextlib.ExitStack() as stack:
        # Also restore any pre-existing instrumentation or writes during use.
        for name, connection in connections.items():
            stack.enter_context(mock.patch.object(module, name, connection.original))
        module.__class__ = ConnectionModule
        stack.callback(setattr, module, "__class__", previous)
        yield


class _Layer(NamedTuple):
    patches: contextlib.ExitStack
    resets: _Resets


class _Binding(NamedTuple):
    cassette: object
    depth: int


class _CassetteBindings:
    """Install patches once for overlapping threads and route each request to its owner."""

    def __init__(self):
        self.lock = threading.RLock()
        self.owners = {}
        self.layers = []
        self.overlap_depth = 0

    def current(self, depth, resets):
        with self.lock:
            stack = self.owners.get(threading.current_thread())
            if depth > len(self.layers) or self.layers[depth - 1].resets is not resets:
                raise RuntimeError("This connection has no active cassette")
            if not stack and not self.overlap_depth:
                # Workers using a single cassette opened by their caller.
                owner, stack = next(iter(self.owners.items()))
                if not owner.is_alive():
                    raise RuntimeError("The thread that opened this cassette has exited")
            # An inner cassette may have skipped the patcher making this request.
            for binding in reversed(stack or ()):
                if binding.depth <= depth:
                    return binding.cassette
            raise RuntimeError("Open a cassette in this thread when using independent cassettes")

    def _close_unused_layers(self):
        depth = max((stack[-1].depth for stack in self.owners.values()), default=0)
        # Another thread may still hold connections created by an overlapping
        # layer. Only unwind newer, private layers until the last owner exits.
        if self.owners:
            depth = max(depth, self.overlap_depth)
        while len(self.layers) > depth:
            self.layers.pop().patches.close()
        if not self.layers:
            self.overlap_depth = 0

    @contextlib.contextmanager
    def use(self, cassette):
        owner = threading.current_thread()
        with self.lock:
            # A thread may exit without closing a manually entered context.
            for thread in list(self.owners):
                if thread is not owner and not thread.is_alive():
                    del self.owners[thread]
                    self._close_unused_layers()
            # Preserve ordinary nesting, including changes to custom patches.
            if not self.owners or (len(self.owners) == 1 and owner in self.owners):
                with contextlib.ExitStack() as stack:
                    builder = CassettePatcherBuilder(cassette, depth=len(self.layers) + 1)
                    for patcher in builder.build():
                        stack.enter_context(patcher)
                    self.layers.append(_Layer(stack.pop_all(), builder.resets))
            else:
                for active in self.owners.values():
                    for other, _ in active:
                        if (
                            set(getattr(other, "skip_patchers", ()))
                            != set(getattr(cassette, "skip_patchers", ()))
                            or other.custom_patches != cassette.custom_patches
                        ):
                            raise ValueError(
                                "Overlapping threads must use the same skip_patchers and custom_patches",
                            )
                # Once owners overlap we cannot safely infer which one an
                # unbound worker belongs to, even after one owner exits.
                self.overlap_depth = len(self.layers)
            # Keep the physical patch layer in place for every thread using it,
            # even when the thread that originally installed it exits first.
            binding = _Binding(cassette, len(self.layers))
            self.owners.setdefault(owner, []).append(binding)
        try:
            yield
        finally:
            with self.lock:
                if owner in self.owners:
                    self.owners[owner].remove(binding)
                    if not self.owners[owner]:
                        del self.owners[owner]
                    self._close_unused_layers()


_bindings = _CassetteBindings()
patch_cassette = _bindings.use


class _CassetteLookup:
    def __init__(self, depth, resets, cassette):
        self.depth = depth
        self.resets = resets
        # A standalone CassettePatcherBuilder isn't managed by _bindings.
        self.standalone = cassette if depth is None else None

    def __call__(self):
        if self.depth is None:
            return self.standalone
        return _bindings.current(self.depth, self.resets)

    def __get__(self, instance, owner):
        return self()


class CassettePatcherBuilder:
    def _transport_patchers(function):
        @functools.wraps(function)
        def wrapped(self, *args, **kwargs):
            for target, attribute, method in function(self, *args, **kwargs):
                yield mock.patch.object(target, attribute, _ThreadMethod(method, self.resets))

        return wrapped

    def __init__(self, cassette, *, depth=None):
        self._cassette = cassette
        self.resets = _Resets()
        self._lookup = _CassetteLookup(depth, self.resets, cassette)
        self._class_to_cassette_subclass = {}

    def build(self):
        skip = set(getattr(self._cassette, "skip_patchers", ()))
        groups = (
            ("httplib", self._httplib),
            ("requests", self._requests),
            ("boto3", self._boto3),
            ("urllib3", self._urllib3),
            ("httplib2", self._httplib2),
            ("tornado", self._tornado),
            ("aiohttp", self._aiohttp),
            ("httpx", self._httpx),
            ("httpx2", self._httpx2),
        )
        return itertools.chain(
            *(builder() for name, builder in groups if name not in skip),
            self._build_patchers_from_mock_triples(self._cassette.custom_patches),
        )

    def _build_patchers_from_mock_triples(self, mock_triples):
        for args in mock_triples:
            patcher = self._build_patcher(*args)
            if patcher:
                yield patcher

    def _build_patcher(self, obj, patched_attribute, replacement_class):
        if not hasattr(obj, patched_attribute):
            return

        replacement = self._recursively_apply_get_cassette_subclass(replacement_class)
        if patched_attribute == "ConnectionCls" and isinstance(obj, type) and obj in _pool_connections:
            replacement = _ThreadConnection(replacement, _pool_connections[obj], self.resets)
        return mock.patch.object(obj, patched_attribute, replacement)

    def _recursively_apply_get_cassette_subclass(self, replacement_dict_or_obj):
        """One of the subtleties of this class is that it does not directly
        replace HTTPSConnection with `VCRRequestsHTTPSConnection`, but a
        subclass of the aforementioned class that has the `cassette`
        class attribute resolving to the current thread's cassette.
        Nested patches still need distinct classes so a pool can tell
        which connections to remove when the inner cassette closes.

        This function exists to ensure that we use the same class
        object (reference) to patch everything that replaces
        VCRRequestHTTP[S]Connection, but that we can talk about
        patching them with the raw references instead, and without
        worrying about exactly where the subclass with the relevant
        value for `cassette` is first created.

        The function is recursive because it looks in to dictionaries
        and replaces class values at any depth with the subclass
        described in the previous paragraph.
        """
        if isinstance(replacement_dict_or_obj, dict):
            for key, replacement_obj in replacement_dict_or_obj.items():
                replacement_obj = self._recursively_apply_get_cassette_subclass(replacement_obj)
                replacement_dict_or_obj[key] = replacement_obj
            return replacement_dict_or_obj
        if hasattr(replacement_dict_or_obj, "cassette"):
            replacement_dict_or_obj = self._get_cassette_subclass(replacement_dict_or_obj)
        return replacement_dict_or_obj

    def _get_cassette_subclass(self, klass):
        if klass.cassette is not None:
            return klass
        if klass not in self._class_to_cassette_subclass:
            subclass = self._build_cassette_subclass(klass)
            self._class_to_cassette_subclass[klass] = subclass
        return self._class_to_cassette_subclass[klass]

    def _build_cassette_subclass(self, base_class):
        bases = (base_class,)
        if not issubclass(base_class, object):  # Check for old style class
            bases += (object,)
        return type(f"{base_class.__name__}{self._cassette._path}", bases, {"cassette": self._lookup})

    def _connections(self, module, classes):
        connections = {
            name: _ThreadConnection(self._get_cassette_subclass(stub), original, self.resets)
            for name, stub, original in classes
        }
        return _patch_connection_module(module, connections)

    def _httplib(self):
        yield self._connections(
            httplib,
            (
                ("HTTPConnection", VCRHTTPConnection, _HTTPConnection),
                ("HTTPSConnection", VCRHTTPSConnection, _HTTPSConnection),
            ),
        )

    def _requests(self):
        try:
            from .stubs import requests_stubs
        except ImportError:  # pragma: no cover
            return ()
        return self._urllib3_patchers(cpool, conn, requests_stubs)

    def _boto3(self):
        try:
            # botocore using awsrequest
            import botocore.awsrequest as cpool
        except ImportError:  # pragma: no cover
            return ()
        from .stubs import boto3_stubs

        log.debug("Patching boto3 cpool with %s", cpool)
        mock_triples = ()
        connection_removers = []
        for pool_class, stub in (
            (cpool.AWSHTTPConnectionPool, boto3_stubs.VCRRequestsHTTPConnection),
            (cpool.AWSHTTPSConnectionPool, boto3_stubs.VCRRequestsHTTPSConnection),
        ):
            # Take the cassette's connections back out of botocore's pools when it
            # exits, or a client keeps using them afterwards (#1122).
            connection_remover = ConnectionRemover(self._get_cassette_subclass(stub))
            connection_removers.append(connection_remover)
            mock_triples += (
                (pool_class, "ConnectionCls", stub),
                (pool_class, "_new_conn", self._patched_new_conn(pool_class, connection_remover)),
            )
        return itertools.chain(
            self._build_patchers_from_mock_triples(mock_triples),
            connection_removers,
        )

    def _patched_get_conn(self, connection_pool_class, connection_class_getter):
        get_conn = connection_pool_class._get_conn

        @functools.wraps(get_conn)
        def patched_get_conn(pool, timeout=None, **kwargs):
            connection = get_conn(pool, timeout, **kwargs)
            connection_class = (
                pool.ConnectionCls if hasattr(pool, "ConnectionCls") else connection_class_getter()
            )
            # We need to make sure that we are actually providing a
            # patched version of the connection class. This might not
            # always be the case because the pool keeps previously
            # used connections (which might actually be of a different
            # class) around. This while loop will terminate because
            # eventually the pool will run out of connections.
            # A cached stub is also an instance of its real base class.
            # During force_reset() we need a real connection even in that case.
            while not isinstance(connection, connection_class) or (
                isinstance(connection, VCRConnection) and not issubclass(connection_class, VCRConnection)
            ):
                if isinstance(pool.pool, queue.Queue):
                    # Drop it but keep its slot, or a blocking pool runs out of them (#949).
                    connection.close()
                    pool._put_conn(None)
                elif hasattr(pool.pool, "kill_cursor"):
                    # urllib3-future holds the borrowed connection in a per-thread cursor.
                    pool.pool.kill_cursor()
                connection = get_conn(pool, timeout, **kwargs)
            return connection

        return patched_get_conn

    def _patched_new_conn(self, connection_pool_class, connection_remover):
        new_conn = connection_pool_class._new_conn

        @functools.wraps(new_conn)
        def patched_new_conn(pool, **kwargs):
            new_connection = new_conn(pool, **kwargs)
            connection_remover.add_connection_to_pool_entry(pool, new_connection)
            return new_connection

        return patched_new_conn

    def _urllib3(self):
        try:
            import urllib3.connection as conn
            import urllib3.connectionpool as cpool
        except ImportError:  # pragma: no cover
            return ()
        from .stubs import urllib3_stubs

        return self._urllib3_patchers(cpool, conn, urllib3_stubs)

    def _httplib2(self):
        try:
            import httplib2
        except ImportError:  # pragma: no cover
            return
        from .stubs.httplib2_stubs import VCRHTTPConnectionWithTimeout, VCRHTTPSConnectionWithTimeout

        yield self._connections(
            httplib2,
            (
                ("HTTPConnectionWithTimeout", VCRHTTPConnectionWithTimeout, _HTTPConnectionWithTimeout),
                ("HTTPSConnectionWithTimeout", VCRHTTPSConnectionWithTimeout, _HTTPSConnectionWithTimeout),
            ),
        )
        schemes = {
            "http": self._get_cassette_subclass(VCRHTTPConnectionWithTimeout),
            "https": self._get_cassette_subclass(VCRHTTPSConnectionWithTimeout),
        }
        yield mock.patch.object(httplib2, "SCHEME_TO_CONNECTION", _SchemeConnections(schemes, self.resets))

    @_transport_patchers
    def _tornado(self):
        try:
            import tornado.simple_httpclient as simple
        except ImportError:  # pragma: no cover
            pass
        else:
            from .stubs.tornado_stubs import vcr_fetch_impl

            new_fetch_impl = vcr_fetch_impl(self._lookup, _SimpleAsyncHTTPClient_fetch_impl)
            yield simple.SimpleAsyncHTTPClient, "fetch_impl", new_fetch_impl
        try:
            import tornado.curl_httpclient as curl
        except ImportError:  # pragma: no cover
            pass
        else:
            from .stubs.tornado_stubs import vcr_fetch_impl

            new_fetch_impl = vcr_fetch_impl(self._lookup, _CurlAsyncHTTPClient_fetch_impl)
            yield curl.CurlAsyncHTTPClient, "fetch_impl", new_fetch_impl

    @_transport_patchers
    def _aiohttp(self):
        try:
            import aiohttp.client as client
        except ImportError:  # pragma: no cover
            pass
        else:
            from .stubs.aiohttp_stubs import vcr_request

            new_request = vcr_request(self._lookup, _AiohttpClientSessionRequest)
            yield client.ClientSession, "_request", new_request

    @_transport_patchers
    def _httpx(self):
        try:
            import httpx
        except ImportError:  # pragma: no cover
            pass
        else:
            from .stubs.httpx_stubs import vcr_handle_async_request, vcr_handle_request

            new_handle_request = vcr_handle_request(
                self._lookup,
                _HttpxHttpTransport_handle_request,
                httpx,
            )
            yield httpx.HTTPTransport, "handle_request", new_handle_request

            new_handle_async_request = vcr_handle_async_request(
                self._lookup,
                _HttpxAsyncHttpTransport_handle_async_request,
                httpx,
            )
            yield httpx.AsyncHTTPTransport, "handle_async_request", new_handle_async_request

            new_handle_request = vcr_handle_request(
                self._lookup,
                _HttpxWsgiTransport_handle_request,
                httpx,
            )
            yield httpx.WSGITransport, "handle_request", new_handle_request

            new_handle_async_request = vcr_handle_async_request(
                self._lookup,
                _HttpxAsgiTransport_handle_async_request,
                httpx,
            )
            yield httpx.ASGITransport, "handle_async_request", new_handle_async_request

            new_handle_request = vcr_handle_request(
                self._lookup,
                _HttpxMockTransport_handle_request,
                httpx,
            )
            yield httpx.MockTransport, "handle_request", new_handle_request

            new_handle_async_request = vcr_handle_async_request(
                self._lookup,
                _HttpxMockTransport_handle_async_request,
                httpx,
            )
            yield httpx.MockTransport, "handle_async_request", new_handle_async_request

        try:
            import httpx_curl_cffi
        except ImportError:  # pragma: no cover
            pass
        else:
            from .stubs.httpx_stubs import vcr_handle_async_request, vcr_handle_request

            new_handle_request = vcr_handle_request(
                self._lookup,
                _HttpxCurlTransport_handle_request,
                httpx,
            )
            yield httpx_curl_cffi.CurlTransport, "handle_request", new_handle_request

            new_handle_async_request = vcr_handle_async_request(
                self._lookup,
                _HttpxAsyncCurlTransport_handle_async_request,
                httpx,
            )
            yield httpx_curl_cffi.AsyncCurlTransport, "handle_async_request", new_handle_async_request

        try:
            import pyreqwest.compatibility.httpx
        except ImportError:  # pragma: no cover
            pass
        else:
            from .stubs.httpx_stubs import vcr_handle_async_request, vcr_handle_request

            new_handle_request = vcr_handle_request(
                self._lookup,
                _HttpxSyncPyreqwestTransport_handle_request,
                httpx,
            )
            yield pyreqwest.compatibility.httpx.SyncHttpxTransport, "handle_request", new_handle_request

            new_handle_async_request = vcr_handle_async_request(
                self._lookup,
                _HttpxPyreqwestTransport_handle_async_request,
                httpx,
            )
            yield (
                pyreqwest.compatibility.httpx.HttpxTransport,
                "handle_async_request",
                new_handle_async_request,
            )

    @_transport_patchers
    def _httpx2(self):
        try:
            import httpx2
        except ImportError:  # pragma: no cover
            pass
        else:
            from .stubs.httpx_stubs import vcr_handle_async_request, vcr_handle_request

            new_handle_request = vcr_handle_request(
                self._lookup,
                _Httpx2HttpTransport_handle_request,
                httpx2,
            )
            yield httpx2.HTTPTransport, "handle_request", new_handle_request

            new_handle_async_request = vcr_handle_async_request(
                self._lookup,
                _Httpx2AsyncHttpTransport_handle_async_request,
                httpx2,
            )
            yield httpx2.AsyncHTTPTransport, "handle_async_request", new_handle_async_request

            new_handle_request = vcr_handle_request(
                self._lookup,
                _Httpx2WsgiTransport_handle_request,
                httpx2,
            )
            yield httpx2.WSGITransport, "handle_request", new_handle_request

            new_handle_async_request = vcr_handle_async_request(
                self._lookup,
                _Httpx2AsgiTransport_handle_async_request,
                httpx2,
            )
            yield httpx2.ASGITransport, "handle_async_request", new_handle_async_request

            new_handle_request = vcr_handle_request(
                self._lookup,
                _Httpx2MockTransport_handle_request,
                httpx2,
            )
            yield httpx2.MockTransport, "handle_request", new_handle_request

            new_handle_async_request = vcr_handle_async_request(
                self._lookup,
                _Httpx2MockTransport_handle_async_request,
                httpx2,
            )
            yield httpx2.MockTransport, "handle_async_request", new_handle_async_request

    def _urllib3_patchers(self, cpool, conn, stubs):
        http_connection_remover = ConnectionRemover(
            self._get_cassette_subclass(stubs.VCRRequestsHTTPConnection),
        )
        https_connection_remover = ConnectionRemover(
            self._get_cassette_subclass(stubs.VCRRequestsHTTPSConnection),
        )

        real_is_connection_dropped = cpool.is_connection_dropped

        def is_connection_dropped(connection):
            # vcrpy swaps urllib3's connection classes for socketless stubs.
            # During playback a stub has no live socket, so urllib3's normal
            # check would treat it as dropped and discard it -- originally a
            # Windows playback fix (#116). But a stub that is *recording* wraps a
            # real connection, and we must still run urllib3's real check against
            # that underlying connection. Otherwise urllib3 reuses a keep-alive
            # connection the server has already closed and raises a "Connection
            # aborted" ProtocolError (the intermittent BrokenPipe in CI).
            real_connection = getattr(connection, "real_connection", None)
            if real_connection is None:
                return real_is_connection_dropped(connection)
            if getattr(real_connection, "sock", None) is None:
                return False
            return real_is_connection_dropped(real_connection)

        module_patch = self._connections(
            conn,
            (
                ("VerifiedHTTPSConnection", stubs.VCRRequestsHTTPSConnection, _VerifiedHTTPSConnection),
                ("HTTPConnection", stubs.VCRRequestsHTTPConnection, _connHTTPConnection),
                ("HTTPSConnection", stubs.VCRRequestsHTTPSConnection, _connHTTPSConnection),
            ),
        )
        mock_triples = (
            (cpool, "is_connection_dropped", is_connection_dropped),
            (cpool.HTTPConnectionPool, "ConnectionCls", stubs.VCRRequestsHTTPConnection),
            (cpool.HTTPSConnectionPool, "ConnectionCls", stubs.VCRRequestsHTTPSConnection),
        )
        # These handle making sure that sessions only use the
        # connections of the appropriate type.
        mock_triples += (
            (
                cpool.HTTPConnectionPool,
                "_get_conn",
                self._patched_get_conn(cpool.HTTPConnectionPool, lambda: cpool.HTTPConnection),
            ),
            (
                cpool.HTTPSConnectionPool,
                "_get_conn",
                self._patched_get_conn(cpool.HTTPSConnectionPool, lambda: cpool.HTTPSConnection),
            ),
            (
                cpool.HTTPConnectionPool,
                "_new_conn",
                self._patched_new_conn(cpool.HTTPConnectionPool, http_connection_remover),
            ),
            (
                cpool.HTTPSConnectionPool,
                "_new_conn",
                self._patched_new_conn(cpool.HTTPSConnectionPool, https_connection_remover),
            ),
        )

        connection_removers = [http_connection_remover, https_connection_remover]
        if hasattr(stubs, "VCRRequestsSOCKSConnection"):
            # Pools for SOCKS proxies use their own connection classes (#547, #548).
            from urllib3.contrib import socks

            for pool_class, stub in (
                (socks.SOCKSHTTPConnectionPool, stubs.VCRRequestsSOCKSConnection),
                (socks.SOCKSHTTPSConnectionPool, stubs.VCRRequestsSOCKSHTTPSConnection),
            ):
                connection_remover = ConnectionRemover(self._get_cassette_subclass(stub))
                connection_removers.append(connection_remover)
                mock_triples += (
                    (pool_class, "ConnectionCls", stub),
                    (pool_class, "_new_conn", self._patched_new_conn(pool_class, connection_remover)),
                )

        return itertools.chain(
            (module_patch,),
            self._build_patchers_from_mock_triples(mock_triples),
            connection_removers,
            self._docker_unix_patchers(stubs),
        )

    def _docker_unix_patchers(self, stubs):
        try:
            from docker.transport.unixconn import UnixHTTPConnection, UnixHTTPConnectionPool
        except ImportError:
            return ()

        class VCRUnixHTTPConnection(stubs.VCRRequestsHTTPConnection):
            _baseclass = UnixHTTPConnection

        stub = self._get_cassette_subclass(VCRUnixHTTPConnection)
        remover = ConnectionRemover(stub)

        # Docker constructs UnixHTTPConnection directly instead of using
        # ConnectionCls, so _get_conn would discard every new connection (#519).
        def new_conn(pool):
            connection = pool.ConnectionCls(pool.base_url, pool.socket_path, pool.timeout)
            remover.add_connection_to_pool_entry(pool, connection)
            return connection

        connection_cls = _ThreadConnection(stub, UnixHTTPConnection, self.resets)
        return (
            mock.patch.object(UnixHTTPConnectionPool, "ConnectionCls", connection_cls),
            mock.patch.object(UnixHTTPConnectionPool, "_new_conn", new_conn),
            remover,
        )


class ConnectionRemover:
    def __init__(self, connection_class):
        self._connection_class = connection_class
        self._connection_pool_to_connections = {}

    def add_connection_to_pool_entry(self, pool, connection):
        if isinstance(connection, self._connection_class):
            self._connection_pool_to_connections.setdefault(pool, set()).add(connection)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        for pool, connections in self._connection_pool_to_connections.items():
            if hasattr(pool.pool, "kill"):
                # urllib3-future only lets a thread borrow one connection at a
                # time. Remove the cassette's connections directly by identity.
                for connection in connections:
                    connection._vcr_cassette_exited = True
                    if getattr(connection, "_vcr_native_response", False) and not connection.is_idle:
                        continue  # its native response still owns the connection
                    if not pool.pool.kill(connection):
                        connection.close()
                continue
            readd_connections = []
            while pool.pool and connections:
                try:
                    connection = pool.pool.get_nowait()
                except queue.Empty:
                    break
                if isinstance(connection, self._connection_class):
                    connections.remove(connection)
                    connection.close()
                    if isinstance(pool.pool, queue.Queue):
                        readd_connections.append(None)  # keep its slot
                else:
                    readd_connections.append(connection)
            for connection in readd_connections:
                pool._put_conn(connection)
            if connections and isinstance(pool.pool, queue.Queue):
                self._guard_pool_return(pool)
            for connection in connections:
                # A leased native response may still be receiving bytes. Close its
                # connection when it is returned, then give back only its pool slot.
                connection._vcr_cassette_exited = True
                if not getattr(connection, "_vcr_native_response", False):
                    connection.close()

    @staticmethod
    def _guard_pool_return(pool):
        # Real responses can outlive the cassette too. Keep this on the pool
        # after its class patches are restored, but do not stack wrappers.
        if getattr(pool._put_conn, "_vcr_guarded", False):
            return
        put_conn = pool._put_conn

        @functools.wraps(put_conn)
        def put_live_connection(conn):
            if getattr(conn, "_vcr_cassette_exited", False):
                conn.close()
                conn = None
            return put_conn(conn)

        put_live_connection._vcr_guarded = True
        pool._put_conn = put_live_connection


def reset_patchers():
    """Context managers for temporarily bypassing the active patches."""
    yield force_reset()


@contextlib.contextmanager
def force_reset():
    """Use real connections and transports on the calling thread only."""
    with reset_connections(transports=True):
        yield


@contextlib.contextmanager
def reset_connections(*, transports=False):
    """Select real classes without modifying the shared patches during I/O."""
    with contextlib.ExitStack() as stack:
        with _bindings.lock:
            for layer in _bindings.layers:
                layer.resets.enter(stack, transports)
        yield
