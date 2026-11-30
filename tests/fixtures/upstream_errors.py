"""An upstream error response and its body, as ``_upstream_status_error`` reads them.

They lived in ``tests/unit/serving/test_http.py``, which other test modules imported.
Imported from a test module, the helpers loaded a second copy of it; from here there is
one.
"""

from __future__ import annotations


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
    """An upstream error response as ``_upstream_status_error`` reads it."""

    def __init__(self, status: int, body: str, reason: str = "Internal Server Error"):
        self.status = status
        self.reason = reason
        self.request_info = None
        self.history = ()
        self.headers = {"Content-Type": "application/json"}
        self.charset = None
        self.content_length = len(body.encode())
        self.content = _BodyStream(body.encode())
