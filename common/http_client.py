"""Thread-local HTTP session pool for synchronous broker and webhook calls.

Reuses keep-alive TLS connections within each process/thread while transparently
honoring `requests.get`/`requests.post`/`requests.put`/`requests.delete` patches
in unit tests and `--dry-run` harnesses.
"""

from __future__ import annotations

import threading
import requests
from requests.adapters import HTTPAdapter

_ORIG_GET = requests.get
_ORIG_POST = requests.post
_ORIG_PUT = requests.put
_ORIG_DELETE = requests.delete

_thread_local = threading.local()


def get_http_session() -> requests.Session:
    """Return a thread-local persistent `requests.Session` with connection pooling."""
    session = getattr(_thread_local, "session", None)
    if session is None:
        session = requests.Session()
        adapter = HTTPAdapter(pool_connections=10, pool_maxsize=10)
        session.mount("https://", adapter)
        session.mount("http://", adapter)
        _thread_local.session = session
    return session


def http_request(method: str, url: str, **kwargs) -> requests.Response:
    """Execute HTTP request via persistent Session unless `requests.<method>` is patched."""
    m = method.upper()
    if m == "GET" and requests.get is not _ORIG_GET:
        return requests.get(url, **kwargs)
    if m == "POST" and requests.post is not _ORIG_POST:
        return requests.post(url, **kwargs)
    if m == "PUT" and requests.put is not _ORIG_PUT:
        return requests.put(url, **kwargs)
    if m == "DELETE" and requests.delete is not _ORIG_DELETE:
        return requests.delete(url, **kwargs)
    return get_http_session().request(m, url, **kwargs)


def http_get(url: str, **kwargs) -> requests.Response:
    return http_request("GET", url, **kwargs)


def http_post(url: str, **kwargs) -> requests.Response:
    return http_request("POST", url, **kwargs)


def http_put(url: str, **kwargs) -> requests.Response:
    return http_request("PUT", url, **kwargs)


def http_delete(url: str, **kwargs) -> requests.Response:
    return http_request("DELETE", url, **kwargs)
