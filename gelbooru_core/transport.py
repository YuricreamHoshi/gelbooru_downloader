"""Resolve proxies and reuse HTTP/1.1 connections for urllib requests."""

import base64
from collections import OrderedDict
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from http.client import HTTPConnection, HTTPResponse
import sys
from threading import Condition, Lock, Thread, current_thread
from time import monotonic
from typing import Literal
from urllib.error import URLError
from urllib.parse import unquote
from urllib import request as urllib_request


_BYPASS_TTL = 300
_BYPASS_LIMIT = 128
RequestStage = Literal["proxy", "queued", "backoff", "connecting", "headers", "receiving"]
StageReporter = Callable[[RequestStage, int], None]


@dataclass(frozen=True)
class _ProxySettings:
    source: str
    proxies: dict[str, str]
    override: str = ""

    def bypasses(self, host: str) -> bool:
        if self.source == "environment":
            return urllib_request.proxy_bypass_environment(host, self.proxies)
        return bool(urllib_request.proxy_bypass(host))


def _proxy_settings() -> _ProxySettings:
    environment = urllib_request.getproxies_environment()
    if environment:
        return _ProxySettings("environment", environment)
    if sys.platform != "win32":
        return _ProxySettings("system", urllib_request.getproxies())

    import winreg

    proxies = urllib_request.getproxies_registry()
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Internet Settings",
        ) as key:
            override = str(winreg.QueryValueEx(key, "ProxyOverride")[0])
    except OSError:
        override = ""
    return _ProxySettings("registry", proxies, override)


class TransportRequest(urllib_request.Request):
    def __init__(
        self, url: str, headers: dict[str, str], on_stage: StageReporter | None = None, attempt: int = 1,
    ):
        super().__init__(url, headers=headers)
        self.origin = self.type, self.host
        self.proxy: tuple[str | None, str | None, str | None, str] | None = None
        self.proxy_generation = 0
        self.bypass_expiry = float("inf")
        self._on_stage = on_stage
        self._attempt = attempt

    def report(self, stage: RequestStage) -> None:
        if self._on_stage is not None:
            self._on_stage(stage, self._attempt)


class ProxyPolicy:
    """Share Windows registry bypass decisions within one client."""

    def __init__(self, gate: Condition, raise_if_stopped: Callable[[], None]):
        self._gate = gate
        self._raise_if_stopped = raise_if_stopped
        self._settings: _ProxySettings | None = None
        self._generation = 0
        self._cache: OrderedDict[str, tuple[float, bool]] = OrderedDict()
        self._checking: set[tuple[int, str]] = set()

    def wake_waiters(self) -> None:
        with self._gate:
            self._gate.notify_all()

    def _refresh(self) -> _ProxySettings:
        settings = _proxy_settings()
        if settings != self._settings:
            self._settings = settings
            self._generation += 1
            self._cache.clear()
            self._gate.notify_all()
        return settings

    def is_current(self, request: TransportRequest) -> bool:
        with self._gate:
            self._raise_if_stopped()
            self._refresh()
            return request.proxy_generation == self._generation and monotonic() < request.bypass_expiry

    def prepare(self, request: TransportRequest) -> None:
        host = request.host
        while True:
            with self._gate:
                self._raise_if_stopped()
                settings = self._refresh()
                generation = self._generation
                request.proxy_generation = generation
                request.proxy = None
                request.bypass_expiry = float("inf")
                proxy = settings.proxies.get(request.type)
                if not proxy:
                    return
                try:
                    parsed = urllib_request._parse_proxy(proxy)
                except ValueError:
                    raise URLError("invalid proxy configuration") from None
                cache = settings.source == "registry"
                if cache:
                    previous = self._cache.pop(host, None)
                    if previous is not None and previous[0] > monotonic():
                        self._cache[host] = previous
                        request.bypass_expiry = previous[0]
                        request.proxy = None if previous[1] else parsed
                        return
                    key = generation, host
                    if key in self._checking:
                        self._gate.wait()
                        continue
                    self._checking.add(key)

            try:
                bypass = settings.bypasses(host)
                with self._gate:
                    self._raise_if_stopped()
                    self._refresh()
                    if self._generation != generation:
                        continue
                    if cache:
                        request.bypass_expiry = monotonic() + _BYPASS_TTL
                        self._cache[host] = (request.bypass_expiry, bypass)
                        if len(self._cache) > _BYPASS_LIMIT:
                            self._cache.popitem(last=False)
                    request.proxy = None if bypass else parsed
                    return
            finally:
                if cache:
                    with self._gate:
                        self._checking.remove(key)
                        self._gate.notify_all()


class PreparedProxyHandler(urllib_request.ProxyHandler):
    """Apply the proxy selected before the request gate without another DNS lookup."""

    def __init__(self):
        super().__init__({})

    def http_open(self, request: TransportRequest):
        if request.proxy is None or request.has_proxy():
            return None
        scheme, user, password, host = request.proxy
        original_scheme = request.type
        scheme = scheme or original_scheme
        if user and password:
            credentials = f"{unquote(user)}:{unquote(password)}".encode()
            token = base64.b64encode(credentials).decode("ascii")
            request.add_header("Proxy-Authorization", f"Basic {token}")
        request.set_proxy(unquote(host), scheme)
        if original_scheme == scheme or original_scheme == "https":
            return None
        return self.parent.open(request, timeout=request.timeout)

    https_open = http_open


class ConnectionPool:
    """Keep one HTTP/1.1 connection per thread for the current request route."""

    def __init__(self):
        self._lock = Lock()
        self._connections: dict[Thread, tuple[tuple, HTTPConnection]] = {}

    def discard(self) -> None:
        with self._lock:
            previous = self._connections.pop(current_thread(), None)
        if previous is not None:
            with suppress(OSError):
                previous[1].close()

    def close(self) -> None:
        with self._lock:
            connections = self._connections
            self._connections = {}
        for _, connection in connections.values():
            with suppress(OSError):
                connection.close()

    @staticmethod
    def body_consumed(response: HTTPResponse) -> bool:
        return not response.will_close and (
            response.length == 0 or (response.chunked and response.isclosed())
        )

    def open(self, connection_class, request: TransportRequest, **options) -> HTTPResponse:
        host = request.host
        if not host:
            raise URLError("no host given")
        headers = {name.title(): value for name, value in request.header_items()}
        tunnel = request._tunnel_host
        key = request.origin, request.proxy_generation, request.proxy, host, tunnel
        thread = current_thread()
        with self._lock:
            previous = self._connections.get(thread)
        if previous is not None and previous[0] == key:
            connection = previous[1]
        else:
            self.discard()
            connection = connection_class(host, timeout=request.timeout, **options)
            if tunnel:
                authorization = headers.get("Proxy-Authorization")
                tunnel_headers = {"Proxy-Authorization": authorization} if authorization else {}
                connection.set_tunnel(tunnel, headers=tunnel_headers)
            with self._lock:
                self._connections[thread] = key, connection
        if tunnel:
            headers.pop("Proxy-Authorization", None)
        try:
            if connection.sock is None:
                request.report("connecting")
                connection.connect()
            request.report("headers")
            connection.request(request.get_method(), request.selector or "/", headers=headers)
            response = connection.getresponse()
        except OSError as error:
            raise URLError(error) from None
        response.url = request.full_url
        response.msg = response.reason
        return response


class _PooledHandler:
    def __init__(self, pool: ConnectionPool):
        super().__init__()
        self._pool = pool

    def do_open(self, connection_class, request, **options):
        return self._pool.open(connection_class, request, **options)


class PooledHTTPHandler(_PooledHandler, urllib_request.HTTPHandler):
    pass


class PooledHTTPSHandler(_PooledHandler, urllib_request.HTTPSHandler):
    pass
