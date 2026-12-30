"""An upstream error response and its body, as ``upstream_status_error`` reads them.

They lived in ``tests/unit/serving/test_http.py``, which other test modules imported.
Imported from a test module, the helpers loaded a second copy of it; from here there is
one.
"""

from __future__ import annotations

from types import SimpleNamespace


class _BodyStream:
    """``ClientResponse.content`` for a body already in hand."""

    def __init__(self, body: bytes):
        self._body = body
        self.read_bytes = 0

    async def iter_chunked(self, n: int):
        for start in range(0, len(self._body), n):
            chunk = self._body[start : start + n]
            self.read_bytes += len(chunk)
            yield chunk


class _ErrorResp:
    """An upstream error response as ``upstream_status_error`` reads it."""

    def __init__(self, status: int, body: str, reason: str = "Internal Server Error"):
        self.status = status
        self.reason = reason
        self.request_info = None
        self.history = ()
        self.headers = {"Content-Type": "application/json"}
        self.charset = None
        self.content_length = len(body.encode())
        self.content = _BodyStream(body.encode())


class _WebPageResp(_ErrorResp):
    """A 200 that is a web page, as a wrong Base URL or a proxy in front answers."""

    def __init__(self) -> None:
        super().__init__(200, "<html>sign in</html>", reason="OK")
        self.headers = {"Content-Type": "text/html"}
        self.request_info = SimpleNamespace(real_url="https://upstream.invalid/v1", headers={})

    async def __aenter__(self) -> _WebPageResp:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        return None


def answer_with_a_web_page(monkeypatch) -> None:
    """Make every POST of the shared HTTP client be answered 200 with a web page."""
    from serving.http import AsyncHTTPClient

    class _Session:
        def post(self, *args, **kwargs) -> _WebPageResp:
            return _WebPageResp()

    async def session(self) -> _Session:
        return _Session()

    monkeypatch.setattr(AsyncHTTPClient, "_ensure_session", session)
