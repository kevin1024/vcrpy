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
    _Boto3VerifiedHTTPSConnection = AWSHTTPSConnection
    if hasattr(awsrequest, "AWSHTTPConnectionPool"):
        _pool_connections[awsrequest.AWSHTTPConnectionPool] = AWSHTTPConnection
        _pool_connections[awsrequest.AWSHTTPSConnectionPool] = AWSHTTPSConnection
    _cpoolBoto3HTTPSConnection = AWSHTTPSConnection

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


class _ThreadConnection:
    """Select the real connection only for the thread making a real request."""

    def __init__(self, stub, original):
        self.stub = stub
        self.original = original
        self._state = threading.local()

    def __get__(self, instance, owner):
        return self.original if getattr(self._state, "resets", None) else self.stub

    def reset(self, stack):
        # Keep the originating thread's state even if a different thread's
        # garbage collector closes an abandoned force_reset() generator.
        resets = vars(self._state).setdefault("resets", [])
        resets.append(None)
        stack.callback(resets.pop)


class _HTTPClient(type(httplib)):
    """Keep the real classes in http.client's globals for super(HTTPSConnection, self)."""

    def __getattribute__(self, name):
        value = super().__getattribute__(name)
        if name in ("HTTPConnection", "HTTPSConnection"):
            connection = type(self)._connections[name]
            if value is connection.original:
                return connection.__get__(self, type(self))
        return value


class _Binding(NamedTuple):
    cassette: object
    depth: int


class _CassetteBindings:
    """Install patches once for overlapping threads and route each request to its owner."""

    def __init__(self):
        self.lock = threading.RLock()
        self.owners = {}
        self.layers = []

    def current(self, depth):
        with self.lock:
            stack = self.owners.get(threading.current_thread())
            if not stack and len(self.owners) == 1:
                # Workers using a single cassette opened by their caller.
                stack = next(iter(self.owners.values()))
            # An inner cassette may have skipped the patcher making this request.
            for binding in reversed(stack or ()):
                if binding.depth <= depth:
                    return binding.cassette
            raise RuntimeError("Open a cassette in this thread when multiple threads have active cassettes")

    @contextlib.contextmanager
    def use(self, cassette):
        owner = threading.current_thread()
        with self.lock:
            # Preserve ordinary nesting, including changes to custom patches.
            if not self.owners or (len(self.owners) == 1 and owner in self.owners):
                with contextlib.ExitStack() as stack:
                    # An outer reset can finish while these patches are installed.
                    stack.callback(_ModuleReset.connections.close_if_idle)
                    stack.callback(_ModuleReset.transports.close_if_idle)
                    for patcher in CassettePatcherBuilder(cassette).build():
                        stack.enter_context(patcher)
                    # Unwind any abandoned resets before removing their cassette.
                    stack.callback(_ModuleReset.connections.retire)
                    stack.callback(_ModuleReset.transports.retire)
                    self.layers.append(stack.pop_all())
            else:
                for active in self.owners.values():
                    for other, _ in active:
                        if (
                            other.skip_patchers != cassette.skip_patchers
                            or other.custom_patches != cassette.custom_patches
                        ):
                            raise ValueError(
                                "Overlapping threads must use the same skip_patchers and custom_patches",
                            )
            # Keep the physical patch layer in place for every thread using it,
            # even when the thread that originally installed it exits first.
            binding = _Binding(cassette, len(self.layers))
            self.owners.setdefault(owner, []).append(binding)
        try:
            yield
        finally:
            with self.lock:
                self.owners[owner].remove(binding)
                if not self.owners[owner]:
                    del self.owners[owner]
                depth = max((stack[-1].depth for stack in self.owners.values()), default=0)
                while len(self.layers) > depth:
                    self.layers.pop().close()


_bindings = _CassetteBindings()
patch_cassette = _bindings.use


class _CassetteLookup:
    def __init__(self, depth):
        self.depth = depth

    def __call__(self):
        return _bindings.current(self.depth)

    def __get__(self, instance, owner):
        return self()


class CassettePatcherBuilder:
    def _build_patchers_from_mock_triples_decorator(function):
        @functools.wraps(function)
        def wrapped(self, *args, **kwargs):
            return self._build_patchers_from_mock_triples(function(self, *args, **kwargs))

        return wrapped

    def __init__(self, cassette):
        self._cassette = cassette
        self._lookup = _CassetteLookup(len(_bindings.layers) + 1)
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
            (
                mock.patch.object(_ModuleReset, "connections", _ModuleReset(_connection_patchers)),
                mock.patch.object(_ModuleReset, "transports", _ModuleReset(_transport_patchers)),
            ),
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
            replacement = _ThreadConnection(replacement, _pool_connections[obj])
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

    def _httplib(self):
        return (self._patch_http_client(),)

    @contextlib.contextmanager
    def _patch_http_client(self):
        connections = {
            "HTTPConnection": _ThreadConnection(
                self._get_cassette_subclass(VCRHTTPConnection),
                _HTTPConnection,
            ),
            "HTTPSConnection": _ThreadConnection(
                self._get_cassette_subclass(VCRHTTPSConnection),
                _HTTPSConnection,
            ),
        }
        previous = type(httplib)
        httplib.__class__ = type("HTTPClient", (_HTTPClient,), {"_connections": connections})
        try:
            yield
        finally:
            httplib.__class__ = previous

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

    @_build_patchers_from_mock_triples_decorator
    def _httplib2(self):
        try:
            import httplib2 as cpool
        except ImportError:  # pragma: no cover
            pass
        else:
            from .stubs.httplib2_stubs import VCRHTTPConnectionWithTimeout, VCRHTTPSConnectionWithTimeout

            yield cpool, "HTTPConnectionWithTimeout", VCRHTTPConnectionWithTimeout
            yield cpool, "HTTPSConnectionWithTimeout", VCRHTTPSConnectionWithTimeout
            yield (
                cpool,
                "SCHEME_TO_CONNECTION",
                {
                    "http": VCRHTTPConnectionWithTimeout,
                    "https": VCRHTTPSConnectionWithTimeout,
                },
            )

    @_build_patchers_from_mock_triples_decorator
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

    @_build_patchers_from_mock_triples_decorator
    def _aiohttp(self):
        try:
            import aiohttp.client as client
        except ImportError:  # pragma: no cover
            pass
        else:
            from .stubs.aiohttp_stubs import vcr_request

            new_request = vcr_request(self._lookup, _AiohttpClientSessionRequest)
            yield client.ClientSession, "_request", new_request

    @_build_patchers_from_mock_triples_decorator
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

    @_build_patchers_from_mock_triples_decorator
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

        mock_triples = (
            (conn, "VerifiedHTTPSConnection", stubs.VCRRequestsHTTPSConnection),
            (conn, "HTTPConnection", stubs.VCRRequestsHTTPConnection),
            (conn, "HTTPSConnection", stubs.VCRRequestsHTTPSConnection),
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
            self._build_patchers_from_mock_triples(mock_triples),
            connection_removers,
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
                    if not pool.pool.kill(connection):
                        connection.close()
                continue
            readd_connections = []
            while pool.pool and pool.pool.qsize() and connections:
                connection = pool.pool.get()
                if isinstance(connection, self._connection_class):
                    connections.remove(connection)
                    connection.close()
                    if isinstance(pool.pool, queue.Queue):
                        readd_connections.append(None)  # keep its slot
                else:
                    readd_connections.append(connection)
            for connection in readd_connections:
                pool._put_conn(connection)
            for connection in connections:
                # If a response still holds it, releasing it gives back only its slot.
                connection._vcr_cassette_exited = True
                connection.close()


def reset_patchers():
    yield mock.patch.object(httplib, "HTTPConnection", _HTTPConnection)
    yield mock.patch.object(httplib, "HTTPSConnection", _HTTPSConnection)
    yield from _connection_patchers()
    yield from _transport_patchers()


def _connection_patchers():

    try:
        import urllib3.connection as conn
    except ImportError:  # pragma: no cover
        pass
    else:
        yield mock.patch.object(conn, "VerifiedHTTPSConnection", _VerifiedHTTPSConnection)
        yield mock.patch.object(conn, "HTTPConnection", _connHTTPConnection)
        yield mock.patch.object(conn, "HTTPSConnection", _connHTTPSConnection)

    try:
        # unpatch botocore with awsrequest
        import botocore.awsrequest as cpool
    except ImportError:  # pragma: no cover
        pass
    else:
        if hasattr(cpool, "AWSHTTPSConnection"):
            yield mock.patch.object(cpool, "AWSHTTPSConnection", _cpoolBoto3HTTPSConnection)

    try:
        import httplib2 as cpool
    except ImportError:  # pragma: no cover
        pass
    else:
        yield mock.patch.object(cpool, "HTTPConnectionWithTimeout", _HTTPConnectionWithTimeout)
        yield mock.patch.object(cpool, "HTTPSConnectionWithTimeout", _HTTPSConnectionWithTimeout)
        yield mock.patch.object(cpool, "SCHEME_TO_CONNECTION", _SCHEME_TO_CONNECTION)


def _transport_patchers():
    try:
        import tornado.simple_httpclient as simple
    except ImportError:  # pragma: no cover
        pass
    else:
        yield mock.patch.object(simple.SimpleAsyncHTTPClient, "fetch_impl", _SimpleAsyncHTTPClient_fetch_impl)
    try:
        import tornado.curl_httpclient as curl
    except ImportError:  # pragma: no cover
        pass
    else:
        yield mock.patch.object(curl.CurlAsyncHTTPClient, "fetch_impl", _CurlAsyncHTTPClient_fetch_impl)

    try:
        import httpx
    except ImportError:  # pragma: no cover
        pass
    else:
        yield mock.patch.object(
            httpx.HTTPTransport,
            "handle_request",
            _HttpxHttpTransport_handle_request,
        )
        yield mock.patch.object(
            httpx.AsyncHTTPTransport,
            "handle_async_request",
            _HttpxAsyncHttpTransport_handle_async_request,
        )
        yield mock.patch.object(
            httpx.WSGITransport,
            "handle_request",
            _HttpxWsgiTransport_handle_request,
        )
        yield mock.patch.object(
            httpx.ASGITransport,
            "handle_async_request",
            _HttpxAsgiTransport_handle_async_request,
        )
        yield mock.patch.object(
            httpx.MockTransport,
            "handle_request",
            _HttpxMockTransport_handle_request,
        )
        yield mock.patch.object(
            httpx.MockTransport,
            "handle_async_request",
            _HttpxMockTransport_handle_async_request,
        )

    try:
        import httpx_curl_cffi
    except ImportError:  # pragma: no cover
        pass
    else:
        yield mock.patch.object(
            httpx_curl_cffi.CurlTransport,
            "handle_request",
            _HttpxCurlTransport_handle_request,
        )
        yield mock.patch.object(
            httpx_curl_cffi.AsyncCurlTransport,
            "handle_async_request",
            _HttpxAsyncCurlTransport_handle_async_request,
        )

    try:
        import httpx2
    except ImportError:  # pragma: no cover
        pass
    else:
        yield mock.patch.object(
            httpx2.HTTPTransport,
            "handle_request",
            _Httpx2HttpTransport_handle_request,
        )
        yield mock.patch.object(
            httpx2.AsyncHTTPTransport,
            "handle_async_request",
            _Httpx2AsyncHttpTransport_handle_async_request,
        )
        yield mock.patch.object(
            httpx2.WSGITransport,
            "handle_request",
            _Httpx2WsgiTransport_handle_request,
        )
        yield mock.patch.object(
            httpx2.ASGITransport,
            "handle_async_request",
            _Httpx2AsgiTransport_handle_async_request,
        )
        yield mock.patch.object(
            httpx2.MockTransport,
            "handle_request",
            _Httpx2MockTransport_handle_request,
        )
        yield mock.patch.object(
            httpx2.MockTransport,
            "handle_async_request",
            _Httpx2MockTransport_handle_async_request,
        )


def _undo_reset(patcher, target, attribute, reset_to):
    replaced_by = getattr(target, attribute, reset_to)
    patcher.__exit__(None, None, None)
    # A reset window is a suspended generator, so an abandoned one is unwound by
    # the collector -- inside whatever cassette is running by then. Keep that
    # cassette's patches: they are newer than the originals the patcher saved.
    if replaced_by is not reset_to:
        setattr(target, attribute, replaced_by)


class _ModuleReset:
    """Share one reset of module attributes across overlapping calls in a cassette."""

    def __init__(self, patchers):
        self.patchers = patchers
        self.lock = threading.RLock()
        self.users = 0
        self.stack = contextlib.ExitStack()

    def close_if_idle(self):
        with self.lock:
            if not self.users and self in (self.connections, self.transports):
                self.stack.close()

    def retire(self):
        with self.lock:
            self.stack.close()

    def __enter__(self):
        with self.lock:
            if not self.users:
                with contextlib.ExitStack() as stack:
                    for patcher in self.patchers():
                        patcher.__enter__()
                        target, attribute = patcher.target, patcher.attribute
                        stack.callback(_undo_reset, patcher, target, attribute, getattr(target, attribute))
                    self.stack = stack.pop_all()
            self.users += 1

    def __exit__(self, *args):
        with self.lock:
            self.users -= 1
            self.close_if_idle()


# A nested cassette installs its own patches, even inside a reset.
_ModuleReset.connections = _ModuleReset(_connection_patchers)
_ModuleReset.transports = _ModuleReset(_transport_patchers)


@contextlib.contextmanager
def force_reset():
    """Temporarily put back the real classes a cassette replaced.

    http.client, urllib3 pools and botocore pools use real classes only on this thread.
    Other module-level patches are still reset process-wide.
    """
    with reset_connections(), _ModuleReset.transports:
        yield


@contextlib.contextmanager
def reset_connections():
    """Real connections need their base classes, but can leave other transports patched."""
    with contextlib.ExitStack() as exit_stack:
        if isinstance(httplib, _HTTPClient):
            for connection in type(httplib)._connections.values():
                connection.reset(exit_stack)
        for pool in _pool_connections:
            connection = vars(pool).get("ConnectionCls")
            if isinstance(connection, _ThreadConnection):
                connection.reset(exit_stack)
        exit_stack.enter_context(_ModuleReset.connections)
        yield
