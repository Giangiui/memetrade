from __future__ import annotations

import email.message
import io
import os
import threading
import urllib.error
import urllib.request
import uuid

try:
    import requests
    from requests.adapters import HTTPAdapter
except ImportError:  # pragma: no cover - fallback when stdlib-only python is used
    requests = None  # type: ignore[assignment]
    HTTPAdapter = None  # type: ignore[assignment]

_ORIG_URLOPEN = urllib.request.urlopen
_THREAD_LOCAL = threading.local()


def _get_session():
    if requests is None:
        return None
    sess = getattr(_THREAD_LOCAL, "session", None)
    if sess is None:
        sess = requests.Session()
        adapter = HTTPAdapter(pool_connections=16, pool_maxsize=16)
        sess.mount("https://", adapter)
        sess.mount("http://", adapter)
        _THREAD_LOCAL.session = sess
    return sess


def reset_session() -> None:
    sess = getattr(_THREAD_LOCAL, "session", None)
    if sess is not None:
        try:
            sess.close()
        except Exception:
            pass
        _THREAD_LOCAL.session = None


def _to_http_headers(raw_headers) -> email.message.Message:
    msg = email.message.Message()
    for k, v in (raw_headers or {}).items():
        msg[str(k)] = str(v)
    return msg


class _PooledResponse:
    """Minimal urllib-compatible response wrapper backed by requests.Response."""

    def __init__(self, content: bytes, status: int, headers: email.message.Message) -> None:
        self._buf = content
        self._pos = 0
        self.status = status
        self.code = status
        self.headers = headers

    def read(self, amt: int | None = None) -> bytes:
        if amt is None or amt < 0:
            out = self._buf[self._pos :]
            self._pos = len(self._buf)
            return out
        out = self._buf[self._pos : self._pos + amt]
        self._pos += len(out)
        return out

    def close(self) -> None:
        pass

    def __enter__(self) -> "_PooledResponse":
        return self

    def __exit__(self, _exc_type, _exc, _tb) -> None:
        self.close()


def _urlopen_is_patched() -> bool:
    return urllib.request.urlopen is not _ORIG_URLOPEN


def open_url(req_or_url: str | urllib.request.Request, timeout: float = 10.0):
    """Execute an HTTP request using a thread-local pooled requests.Session.

    Falls back to urllib.request.urlopen when requests is unavailable or when
    tests monkeypatch urllib.request.urlopen.
    """
    if _urlopen_is_patched() or requests is None:
        return urllib.request.urlopen(req_or_url, timeout=timeout)

    if isinstance(req_or_url, urllib.request.Request):
        url = req_or_url.full_url
        method = req_or_url.get_method()
        headers = dict(req_or_url.header_items())
        data = req_or_url.data
        if data is not None and not any(k.lower() == "content-type" for k in headers):
            headers["Content-Type"] = "application/x-www-form-urlencoded"
    else:
        url = str(req_or_url)
        method = "GET"
        headers = {}
        data = None

    sess = _get_session()
    resp = sess.request(method=method, url=url, headers=headers, data=data, timeout=timeout)
    hdrs = _to_http_headers(resp.headers)
    content = resp.content
    if resp.status_code >= 400:
        raise urllib.error.HTTPError(
            url,
            resp.status_code,
            resp.reason or f"HTTP {resp.status_code}",
            hdrs,
            io.BytesIO(content),
        )
    return _PooledResponse(content, resp.status_code, hdrs)


def post_multipart_file(
    url: str,
    fields: dict[str, str],
    file_field: str,
    file_path: str,
    content_type: str = "application/octet-stream",
    timeout: float = 90.0,
) -> bytes:
    """POST a file using streaming multipart upload via requests.Session when available."""
    filename = os.path.basename(file_path)
    if not _urlopen_is_patched() and requests is not None:
        sess = _get_session()
        with open(file_path, "rb") as f:
            resp = sess.post(
                url,
                data=fields,
                files={file_field: (filename, f, content_type)},
                timeout=timeout,
            )
        hdrs = _to_http_headers(resp.headers)
        if resp.status_code >= 400:
            raise urllib.error.HTTPError(
                url,
                resp.status_code,
                resp.reason or f"HTTP {resp.status_code}",
                hdrs,
                io.BytesIO(resp.content),
            )
        return resp.content

    boundary = f"----BotBackup{uuid.uuid4().hex}"
    with open(file_path, "rb") as f:
        file_bytes = f.read()
    parts: list[bytes] = []
    for k, v in fields.items():
        parts.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{k}"\r\n\r\n'
                f"{v}\r\n"
            ).encode("utf-8")
        )
    parts.append(
        (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{file_field}"; filename="{filename}"\r\n'
            f"Content-Type: {content_type}\r\n\r\n"
        ).encode("utf-8")
        + file_bytes
        + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    body = b"".join(parts)
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()
