# SPDX-License-Identifier: GPL-3.0-or-later
"""HTTP client with optional memory/disk caching and injectable transport."""
import contextlib
import gzip
import hashlib
import http.client
import os
import socket
import ssl
import threading
import time
import urllib.error
import urllib.request
import zlib
from collections import OrderedDict
from pathlib import Path
from urllib.parse import urlencode, urljoin, urlparse

from . import __version__

DEFAULT_TIMEOUT = 60
MAX_MEMORY_ENTRIES = 128
MAX_REDIRECTS = 5

_THREAD_CONNECTIONS = threading.local()


class NetworkError(RuntimeError):
    """Raised when an HTTP request fails."""


def form_body(params):
    """Encode form parameters as the exact bytes used for POST requests/cache keys."""
    if isinstance(params, (bytes, bytearray)):
        return bytes(params)
    if isinstance(params, str):
        return params.encode('utf-8')
    return urlencode(list(params)).encode('ascii')


def _parse_http_url(url):
    parsed = urlparse(url)
    if parsed.scheme not in ('http', 'https') or not parsed.hostname:
        raise NetworkError(f'Unsupported URL scheme for {url}')
    return parsed


def _decode_body(data, encoding, url):
    encoding = (encoding or '').strip().lower()
    if encoding == 'gzip':
        try:
            data = gzip.decompress(data)
        except (OSError, EOFError, zlib.error) as exc:
            raise NetworkError(f'Could not decompress gzip response from {url}.') from exc
    elif encoding == 'deflate':
        try:
            data = zlib.decompress(data)
        except zlib.error:
            try:
                data = zlib.decompress(data, -zlib.MAX_WBITS)
            except zlib.error as exc:
                raise NetworkError(f'Could not decompress deflate response from {url}.') from exc
    return bytes(data)


def _urllib_fetch(method, url, body, headers, timeout):
    _parse_http_url(url)
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        # Only HTTP(S) URLs pass the scheme check above.
        with urllib.request.urlopen(request, timeout=timeout) as response:  # nosec B310
            data = response.read()
            encoding = response.headers.get('Content-Encoding')
    except urllib.error.HTTPError as exc:
        raise NetworkError(f'HTTP {exc.code} for {url}') from exc
    except (urllib.error.URLError, OSError, ValueError) as exc:
        reason = getattr(exc, 'reason', exc)
        raise NetworkError(f'Network request failed for {url}: {reason}') from exc
    return _decode_body(data, encoding, url)


def _proxy_configured(parsed_url):
    proxies = urllib.request.getproxies()
    if not proxies.get(parsed_url.scheme):
        return False
    return not urllib.request.proxy_bypass(parsed_url.hostname or '')


def _thread_pool():
    pool = getattr(_THREAD_CONNECTIONS, 'pool', None)
    if pool is None:
        pool = {}
        _THREAD_CONNECTIONS.pool = pool
    return pool


def _connection_key(parsed_url):
    port = parsed_url.port or (443 if parsed_url.scheme == 'https' else 80)
    return (parsed_url.scheme, parsed_url.hostname, port)


def _drop_connection(key, conn):
    pool = _thread_pool()
    if pool.get(key) is conn:
        pool.pop(key, None)
    with contextlib.suppress(OSError, http.client.HTTPException):
        conn.close()


def _get_connection(parsed_url, timeout):
    key = _connection_key(parsed_url)
    pool = _thread_pool()
    conn = pool.get(key)
    if conn is not None:
        conn.timeout = timeout
        if conn.sock is not None:
            conn.sock.settimeout(timeout)
        return key, conn, True
    if parsed_url.scheme == 'https':
        conn = http.client.HTTPSConnection(
            parsed_url.hostname, parsed_url.port, timeout=timeout,
            context=ssl.create_default_context())
    else:
        conn = http.client.HTTPConnection(parsed_url.hostname, parsed_url.port, timeout=timeout)
    pool[key] = conn
    return key, conn, False


def _persistent_request(method, url, body, headers, timeout):
    """Send one request on a thread-local keep-alive connection."""
    parsed_url = _parse_http_url(url)
    target = parsed_url.path or '/'
    if parsed_url.query:
        target += '?' + parsed_url.query
    key, conn, reused = _get_connection(parsed_url, timeout)
    attempts = 2 if reused else 1
    for attempt in range(attempts):
        try:
            conn.request(method, target, body=body, headers=headers)
            response = conn.getresponse()
            data = response.read()
            status = response.status
            response_headers = response.headers
            if (response_headers.get('Connection') or '').strip().lower() == 'close':
                _drop_connection(key, conn)
            return status, response_headers, data
        except (http.client.HTTPException, OSError, ssl.SSLError) as exc:
            _drop_connection(key, conn)
            timed_out = isinstance(exc, (socket.timeout, TimeoutError))
            if attempt + 1 < attempts and not timed_out:
                key, conn, _reused = _get_connection(parsed_url, timeout)
                continue
            raise NetworkError(f'Network request failed for {url}: {exc}') from exc
    raise NetworkError(f'Network request failed for {url}.')


def _http_fetch(method, url, body, headers, timeout):
    """Fetch via reusable HTTP(S) connections, with urllib fallback for proxies."""
    request_headers = dict(headers or {})
    for _redirect in range(MAX_REDIRECTS + 1):
        parsed_url = _parse_http_url(url)
        if _proxy_configured(parsed_url):
            return _urllib_fetch(method, url, body, request_headers, timeout)
        status, response_headers, data = _persistent_request(
            method, url, body, request_headers, timeout)
        if status in (301, 302, 303, 307, 308):
            location = response_headers.get('Location')
            if not location:
                raise NetworkError(f'HTTP {status} without a redirect location for {url}')
            next_url = urljoin(url, location)
            _parse_http_url(next_url)
            if status == 303 or (status in (301, 302) and method not in ('GET', 'HEAD')):
                method = 'GET'
                body = None
                request_headers = {
                    key: value for key, value in request_headers.items()
                    if key.lower() != 'content-type'
                }
            url = next_url
            continue
        if status >= 400:
            raise NetworkError(f'HTTP {status} for {url}')
        return _decode_body(data, response_headers.get('Content-Encoding'), url)
    raise NetworkError(f'Too many redirects for {url}')


def _cache_key(method, url, body):
    digest = hashlib.sha256()
    digest.update(method.encode('ascii', 'replace'))
    digest.update(b'\n')
    digest.update(url.encode('utf-8', 'replace'))
    digest.update(b'\n')
    digest.update(body or b'')
    return digest.hexdigest()


class HttpClient:
    """Small HTTP cache.

    ``max_age=None`` means a cached response may be reused indefinitely;
    otherwise cached entries older than ``max_age`` seconds are refreshed.
    Requests accept an injectable transport ``fetch(method, url, body, headers,
    timeout) -> bytes`` for offline tests.
    """

    def __init__(self, cache_dir=None, fetch=None, timeout=DEFAULT_TIMEOUT, user_agent=None):
        self.cache_dir = Path(cache_dir) if cache_dir else None
        self.fetch = fetch or _http_fetch
        self.timeout = timeout
        self.user_agent = user_agent or f'HistoricalImageryBrowser/{__version__}'
        self._memory = OrderedDict()
        self._lock = threading.Lock()
        if self.cache_dir is not None:
            try:
                self.cache_dir.mkdir(parents=True, exist_ok=True)
            except OSError:
                self.cache_dir = None

    def _disk_path(self, key):
        return self.cache_dir / (key + '.cache') if self.cache_dir is not None else None

    def _memory_get(self, key, max_age):
        with self._lock:
            entry = self._memory.get(key)
            if entry is None:
                return None
            stored_at, data = entry
            if max_age is not None and time.time() - stored_at > max_age:
                self._memory.pop(key, None)
                return None
            self._memory.move_to_end(key)
            return data

    def _disk_get(self, key, max_age):
        path = self._disk_path(key)
        if path is None:
            return None
        try:
            stat = path.stat()
            if max_age is not None and time.time() - stat.st_mtime > max_age:
                with contextlib.suppress(OSError):
                    path.unlink()
                return None
            data = path.read_bytes()
        except OSError:
            return None
        return data if data else None

    def _remember(self, key, data):
        with self._lock:
            self._memory[key] = (time.time(), data)
            self._memory.move_to_end(key)
            while len(self._memory) > MAX_MEMORY_ENTRIES:
                self._memory.popitem(last=False)
        path = self._disk_path(key)
        if path is not None:
            temp = path.with_name(f'{path.name}.{os.getpid()}.{threading.get_ident()}.tmp')
            try:
                temp.write_bytes(data)
                os.replace(temp, path)
            except OSError:
                with contextlib.suppress(OSError):
                    temp.unlink()

    def _cached(self, method, url, body, max_age):
        key = _cache_key(method, url, body)
        data = self._memory_get(key, max_age)
        if data is not None:
            return data
        data = self._disk_get(key, max_age)
        if data is not None:
            with self._lock:
                self._memory[key] = (time.time(), data)
                self._memory.move_to_end(key)
                while len(self._memory) > MAX_MEMORY_ENTRIES:
                    self._memory.popitem(last=False)
            return data
        return None

    def _request(self, method, url, body, headers, max_age):
        cached = self._cached(method, url, body, max_age)
        if cached is not None:
            return cached
        request_headers = {
            'User-Agent': self.user_agent,
            'Accept-Encoding': 'identity',
        }
        if headers:
            request_headers.update(headers)
        try:
            data = self.fetch(method, url, body, request_headers, self.timeout)
        except NetworkError:
            raise
        except Exception as exc:  # noqa: BLE001 - transport errors become NetworkError
            raise NetworkError(f'Network request failed for {url}: {exc}') from exc
        if not isinstance(data, (bytes, bytearray)):
            raise NetworkError(f'Invalid response for {url}.')
        data = bytes(data)
        self._remember(_cache_key(method, url, body), data)
        return data

    def get(self, url, max_age=None):
        return self._request('GET', url, None, None, max_age)

    def post_form(self, url, params, max_age=None):
        body = form_body(params)
        return self._request('POST', url, body, {
            'Content-Type': 'application/x-www-form-urlencoded; charset=UTF-8',
        }, max_age)

    def close(self):
        """Close keep-alive connections opened by the current thread."""
        pool = getattr(_THREAD_CONNECTIONS, 'pool', None)
        if not pool:
            return
        for key, conn in list(pool.items()):
            _drop_connection(key, conn)

    def delete(self, url, body=None):
        if body is None:
            method, data = 'GET', None
        else:
            method, data = 'POST', form_body(body)
        key = _cache_key(method, url, data)
        with self._lock:
            self._memory.pop(key, None)
        path = self._disk_path(key)
        if path is not None:
            with contextlib.suppress(OSError):
                path.unlink()
