"""Minimal Streamable HTTP client for an MCP server the playground points at.

Only the three calls a tools picker needs are implemented: ``initialize``,
``tools/list`` and ``tools/call``. There is no registry here: the caller
supplies the server URL and any auth headers, because the deployment's own MCP
registry and proxy moved to the cloud agent with the rest of that feature.

The caller-supplied URL is checked before it is used, and the check decides the
address the socket is opened to: the host is resolved here, the URL is rebuilt
around the chosen address, and the original name travels in ``Host`` and, for
TLS, in ``sni_hostname``. A name that resolves differently between the check and
the connection therefore cannot redirect the request.
"""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import re
import socket
import time
from collections import OrderedDict
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse
from uuid import uuid4

import httpx

from serving.adapters.remote_media import CALLER_HOST_RESOLVER
from serving.config.settings import get_settings
from serving.utils import context as req_ctx
from serving.utils.ip_classification import is_public_unicast
from serving.utils.metadata_addresses import METADATA_HOSTNAMES, is_metadata_address
from serving.utils.secret_urls import posting_to

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

_PROTOCOL_VERSION = "2025-06-18"
_TIMEOUT_S = 20.0
_MAX_BODY_BYTES = 2 * 1024 * 1024
# All the answers to one playground request together: the handshake and a tool call, each at
# its largest, or every page of a tool listing.
_MAX_TOTAL_BYTES = 2 * _MAX_BODY_BYTES
_MAX_TOOL_PAGES = 100
_MAX_TOOLS = 5000
_SESSION_TTL_S = 600.0
# Sessions kept for reuse. A user needs one for each server in each playground session or
# comparison column in use: 32 is eight servers in four of them. The total has room for 32
# users who are all at their limit.
_MAX_SESSIONS_PER_USER = 32
_MAX_SESSIONS = 1024
# The server chooses the session id and the protocol version; a longer pair is used but not
# kept. An id is a UUID or a token of up to a few KiB.
_MAX_SESSION_CHARS = 4096
# What is kept of the message in a server's JSON-RPC error, which goes to the log.
_MAX_ERROR_CHARS = 500
_CALL_TIMEOUT_S = 60.0
_CLOSE_TIMEOUT_S = 2.0
_FORBIDDEN_HEADERS = frozenset(
    {
        "host",
        "content-length",
        "content-type",
        "accept",
        "accept-encoding",
        "mcp-session-id",
        "mcp-protocol-version",
        "connection",
    }
)
# RFC 9110: a token, and a value without line breaks or spaces around it.
_HEADER_NAME = re.compile(r"[-!#$%&'*+.^_`|~0-9A-Za-z]+")
_HEADER_VALUE = re.compile(r"(?:[^\0\s]+(?:[ \t]+[^\0\s]+)*)?", re.ASCII)


class McpError(Exception):
    """An MCP server could not be reached or answered with an error."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class _Target:
    """The address actually connected to, and the identity the server sees."""

    url: str
    host_header: str
    sni_hostname: str | None
    identity: str = ""


def _allowed_internal_hosts() -> set[str]:
    raw = get_settings().playground_mcp_allowed_hosts
    return {host.strip().rstrip(".").lower() for host in raw.split(",") if host.strip()}


def _validate_url(url: str) -> None:
    try:
        parsed = urlparse(url)
        parsed.port  # noqa: B018 -- raises for a port that is not a number up to 65535
    except ValueError:
        # Its text quotes the URL, which can hold a password.
        raise McpError("The MCP server URL is not valid.") from None
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise McpError("The MCP server URL must be an http or https address.")
    if parsed.username or parsed.password:
        raise McpError("The MCP server URL must not include credentials.")


async def _resolve_target(url: str) -> _Target:
    """Pick an allowed address and rebuild the URL around it."""
    _validate_url(url)
    parsed = urlparse(url)
    host = parsed.hostname.rstrip(".").lower()
    if host in METADATA_HOSTNAMES:
        raise McpError("That MCP server address is not allowed.")
    allow_private = host in _allowed_internal_hosts()

    try:
        addresses = [ipaddress.ip_address(host)]
    except ValueError:
        try:
            resolved = await CALLER_HOST_RESOLVER.resolve(host, 0, socket.AF_UNSPEC)
        except (OSError, UnicodeError) as exc:
            # UnicodeError: a label the name encoding refuses, empty or too long.
            raise McpError("The MCP server host could not be resolved.") from exc
        addresses = []
        for result in resolved:
            try:
                addresses.append(ipaddress.ip_address(result["host"]))
            except ValueError as exc:
                raise McpError("The MCP server resolved to an invalid address.") from exc

    chosen = next(
        (
            address
            for address in addresses
            if not is_metadata_address(address) and (allow_private or is_public_unicast(address))
        ),
        None,
    )
    if chosen is None:
        raise McpError("That MCP server address is not allowed.")

    literal = f"[{chosen}]" if chosen.version == 6 else str(chosen)
    netloc = f"{literal}:{parsed.port}" if parsed.port else literal
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"
    host_header = f"[{host}]" if ":" in host else host
    if parsed.port:
        host_header = f"{host_header}:{parsed.port}"
    return _Target(
        url=f"{parsed.scheme}://{netloc}{path}",
        host_header=host_header,
        sni_hostname=host if parsed.scheme == "https" else None,
        identity=f"{parsed.scheme}://{host_header}{path}",
    )


def _clean_headers(headers: dict[str, str] | None) -> dict[str, str]:
    if not headers:
        return {}
    clean = {
        str(name): str(value)
        for name, value in headers.items()
        if str(name).lower() not in _FORBIDDEN_HEADERS
    }
    if not all(name.isascii() and value.isascii() for name, value in clean.items()):
        raise McpError("The MCP server headers must contain ASCII characters only.")
    # The HTTP client refuses these too, but its error quotes the header, and with
    # it a key, into the log.
    if not all(
        _HEADER_NAME.fullmatch(name) and _HEADER_VALUE.fullmatch(value)
        for name, value in clean.items()
    ):
        raise McpError("The MCP server headers hold a name or a value that HTTP does not allow.")
    return clean


async def _read_body(response: httpx.Response) -> bytes:
    chunks: list[bytes] = []
    total = 0
    async for chunk in response.aiter_bytes():
        total += len(chunk)
        if total > _MAX_BODY_BYTES:
            raise McpError("The MCP server response was too large.")
        chunks.append(chunk)
    return b"".join(chunks)


def _parse_frames(body: str, content_type: str) -> list[dict[str, Any]]:
    if "text/event-stream" in content_type:
        return _parse_sse(body)
    try:
        payload = json.loads(body)
    except (ValueError, RecursionError) as exc:
        raise McpError("The MCP server returned an unreadable response.") from exc
    return [payload] if isinstance(payload, dict) else []


def _parse_sse(text: str) -> list[dict[str, Any]]:
    frames: list[dict[str, Any]] = []
    data: list[str] = []
    # Not splitlines(): it also splits at U+2028, U+2029 and U+0085, which JSON may hold raw.
    for line in re.split(r"\r\n|\r|\n", text):
        if line.startswith(":"):
            continue
        if line.startswith("data:"):
            data.append(line[5:].lstrip())
            continue
        if line.strip() or not data:
            continue
        try:
            frame = json.loads("\n".join(data))
        except (ValueError, RecursionError):
            frame = None
        data = []
        if isinstance(frame, dict):
            frames.append(frame)
    if data:
        try:
            frame = json.loads("\n".join(data))
        except (ValueError, RecursionError):
            frame = None
        if isinstance(frame, dict):
            frames.append(frame)
    return frames


def _result_for(frames: list[dict[str, Any]], request_id: str) -> Any:
    for frame in frames:
        if frame.get("id") != request_id:
            continue
        error = frame.get("error")
        if isinstance(error, dict):
            message = error.get("message") or "The MCP server reported an error."
            raise McpError(str(message)[:_MAX_ERROR_CHARS])
        if "result" in frame:
            return frame["result"]
    raise McpError("The MCP server did not answer the request.")


class _Session:
    def __init__(
        self,
        client: httpx.AsyncClient,
        target: _Target,
        headers: dict[str, str],
        *,
        session_id: str | None = None,
        protocol_version: str = _PROTOCOL_VERSION,
    ) -> None:
        self._client = client
        self._target = target
        self._headers = headers
        self._session_id = session_id
        self._protocol_version = protocol_version
        self._bytes_read = 0

    @property
    def session_id(self) -> str | None:
        return self._session_id

    @property
    def protocol_version(self) -> str:
        return self._protocol_version

    def _request_headers(self) -> dict[str, str]:
        headers = {
            "Accept": "application/json, text/event-stream",
            "Accept-Encoding": "identity",
            "Mcp-Protocol-Version": self._protocol_version,
            "Host": self._target.host_header,
            **self._headers,
        }
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        return headers

    @property
    def _extensions(self) -> dict[str, str]:
        return {"sni_hostname": self._target.sni_hostname} if self._target.sni_hostname else {}

    @asynccontextmanager
    async def _stream(self, method: str, **kwargs: Any) -> AsyncIterator[httpx.Response]:
        """Send one request; the log names only the host, as the address may hold a key."""
        with posting_to(self._target.url):
            async with self._client.stream(
                method, self._target.url, extensions=self._extensions, **kwargs
            ) as response:
                yield response

    async def close(self) -> None:
        """End this session on the server, best effort."""
        if self._session_id is None:
            return
        try:
            async with asyncio.timeout(_CLOSE_TIMEOUT_S):
                async with self._stream("DELETE", headers=self._request_headers()):
                    pass
        except (httpx.HTTPError, UnicodeEncodeError, TimeoutError):
            pass

    async def _post(self, payload: dict[str, Any]) -> list[dict[str, Any]]:
        headers = {"Content-Type": "application/json", **self._request_headers()}
        try:
            async with self._stream("POST", json=payload, headers=headers) as response:
                if response.status_code >= 400:
                    raise McpError(
                        f"The MCP server refused the request ({response.status_code}).",
                        status=response.status_code,
                    )
                session_id = response.headers.get("mcp-session-id")
                if session_id:
                    self._session_id = session_id
                if "id" not in payload:
                    return []
                encoding = response.headers.get("content-encoding", "").strip().lower()
                if encoding not in {"", "identity"}:
                    # httpx would decompress it before its size could be counted.
                    raise McpError(
                        "The MCP server compressed its answer, although it was asked not to."
                    )
                body = await _read_body(response)
                self._bytes_read += len(body)
                if self._bytes_read > _MAX_TOTAL_BYTES:
                    raise McpError("The MCP server's answers were too large in total.")
                text = body.decode("utf-8", errors="replace")
                return _parse_frames(text, response.headers.get("content-type", ""))
        except (httpx.HTTPError, httpx.InvalidURL, UnicodeEncodeError) as exc:
            # UnicodeEncodeError: text no request can carry. The caller's host name or tool
            # arguments hold it, or the session id or protocol version the server chose.
            reason = type(exc).__name__
            if isinstance(exc, httpx.ConnectError):
                # The request was not sent yet. A later error can quote it, and with it a key.
                reason = f"{reason}: {exc}"
            raise McpError(f"Could not reach the MCP server: {reason}") from None

    async def request(self, method: str, params: dict[str, Any] | None = None) -> Any:
        request_id = uuid4().hex
        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            payload["params"] = params
        return _result_for(await self._post(payload), request_id)

    async def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        await self._post(payload)

    async def initialize(self) -> None:
        result = await self.request(
            "initialize",
            {
                "protocolVersion": _PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "hybridinference-playground", "version": "1.0"},
            },
        )
        if isinstance(result, dict):
            negotiated = result.get("protocolVersion")
            if isinstance(negotiated, str) and negotiated:
                self._protocol_version = negotiated
        await self.notify("notifications/initialized")


@dataclass
class _CachedSession:
    session_id: str
    protocol_version: str
    last_used: float


# The user, and a digest of everything else a session belongs to.
_SessionKey = tuple[str, bytes]
# Least recently used first, so the expired entries are at the front.
_session_cache: OrderedDict[_SessionKey, _CachedSession] = OrderedDict()
_init_lock = asyncio.Lock()


def _session_key(user: str, scope: str, target: _Target, headers: dict[str, str]) -> _SessionKey:
    """The cache key: a digest, because the URL and the headers can be long and hold credentials."""
    parts = json.dumps([scope, target.identity or target.url, sorted(headers.items())])
    return (user, hashlib.sha256(parts.encode()).digest())


def _cached_session(key: _SessionKey) -> _CachedSession | None:
    """The live cache entry for *key*, dropping expired ones on the way."""
    now = time.monotonic()
    while _session_cache:
        oldest = next(iter(_session_cache.values()))
        if now - oldest.last_used <= _SESSION_TTL_S:
            break
        _session_cache.popitem(last=False)
    cached = _session_cache.get(key)
    if cached is not None:
        cached.last_used = now
        _session_cache.move_to_end(key)
    return cached


def _remember_session(key: _SessionKey, session_id: str, protocol_version: str) -> None:
    """Cache a new session, in place of the least recently used one if a limit is reached.

    The server is not told about the one dropped, as another request may be using it.
    """
    if len(session_id) + len(protocol_version) > _MAX_SESSION_CHARS:
        return
    of_user = [cached_key for cached_key in _session_cache if cached_key[0] == key[0]]
    if len(of_user) >= _MAX_SESSIONS_PER_USER:
        del _session_cache[of_user[0]]
    elif len(_session_cache) >= _MAX_SESSIONS:
        _session_cache.popitem(last=False)
    _session_cache[key] = _CachedSession(session_id, protocol_version, time.monotonic())


async def _open_session(
    client: httpx.AsyncClient,
    target: _Target,
    headers: dict[str, str],
    *,
    user: str = "",
    scope: str = "",
) -> _Session:
    """Reuse a server's session, or initialize one and remember it."""
    key = _session_key(user, scope, target, headers)
    async with _init_lock:
        cached = _cached_session(key)
    if cached is not None:
        return _Session(
            client,
            target,
            headers,
            session_id=cached.session_id,
            protocol_version=cached.protocol_version,
        )

    session = _Session(client, target, headers)
    await session.initialize()
    async with _init_lock:
        raced = _cached_session(key)
        if raced is None and session.session_id:
            _remember_session(key, session.session_id, session.protocol_version)
    if raced is not None:
        await session.close()
        return _Session(
            client,
            target,
            headers,
            session_id=raced.session_id,
            protocol_version=raced.protocol_version,
        )
    return session


async def _with_session(
    client: httpx.AsyncClient,
    target: _Target,
    headers: dict[str, str],
    action: Callable[[_Session], Awaitable[Any]],
    *,
    user: str = "",
    scope: str = "",
) -> Any:
    """Run *action* on a cached session, retrying once if the server forgot it."""
    key = _session_key(user, scope, target, headers)
    session = await _open_session(client, target, headers, user=user, scope=scope)
    try:
        return await action(session)
    except McpError as exc:
        if exc.status != 404 or session.session_id is None:
            raise
        cached = _session_cache.get(key)
        if cached is not None and cached.session_id == session.session_id:
            _session_cache.pop(key, None)
        session = await _open_session(client, target, headers, user=user, scope=scope)
        return await action(session)


async def list_tools(
    url: str, headers: dict[str, str] | None = None, *, user: str = "", scope: str = ""
) -> list[dict[str, Any]]:
    """Return every tool definition a paginated MCP server publishes.

    The server's session is reused only for the same *user*, whose share of the kept
    sessions is limited, and the same *scope*, URL and headers.
    """
    with req_ctx.push(user_id=user):
        target = await _resolve_target(url)
    clean = _clean_headers(headers)
    async with httpx.AsyncClient(
        timeout=_TIMEOUT_S, follow_redirects=False, trust_env=False
    ) as client:
        try:
            async with asyncio.timeout(_CALL_TIMEOUT_S):
                return await _with_session(
                    client, target, clean, _list_all_tools, user=user, scope=scope
                )
        except TimeoutError as exc:
            raise McpError("The MCP server took too long to answer.") from exc


async def _list_all_tools(session: _Session) -> list[dict[str, Any]]:
    tools: list[dict[str, Any]] = []
    cursor: str | None = None
    seen: set[str] = set()
    for _ in range(_MAX_TOOL_PAGES):
        result = await session.request("tools/list", {"cursor": cursor} if cursor else None)
        if not isinstance(result, dict):
            break
        batch = result.get("tools")
        if isinstance(batch, list):
            tools.extend(
                tool
                for tool in batch
                if isinstance(tool, dict) and isinstance(tool.get("name"), str)
            )
        if len(tools) >= _MAX_TOOLS:
            break
        next_cursor = result.get("nextCursor")
        if not isinstance(next_cursor, str) or not next_cursor or next_cursor in seen:
            break
        seen.add(next_cursor)
        cursor = next_cursor
    return tools[:_MAX_TOOLS]


async def call_tool(
    url: str,
    name: str,
    arguments: dict[str, Any],
    headers: dict[str, str] | None = None,
    *,
    user: str = "",
    scope: str = "",
) -> dict[str, Any]:
    """Invoke one MCP tool and flatten its result into text for the transcript."""
    with req_ctx.push(user_id=user):
        target = await _resolve_target(url)
    clean = _clean_headers(headers)

    async def _call(session: _Session) -> Any:
        return await session.request("tools/call", {"name": name, "arguments": arguments})

    async with httpx.AsyncClient(
        timeout=_TIMEOUT_S, follow_redirects=False, trust_env=False
    ) as client:
        try:
            async with asyncio.timeout(_CALL_TIMEOUT_S):
                result = await _with_session(client, target, clean, _call, user=user, scope=scope)
        except TimeoutError as exc:
            raise McpError("The MCP server took too long to answer.") from exc
    return {
        "content": _flatten_result(result),
        "isError": bool(result.get("isError")) if isinstance(result, dict) else False,
    }


def _flatten_result(result: Any) -> str:
    if not isinstance(result, dict):
        return ""
    text = _flatten_content(result.get("content"))
    if text:
        return text
    structured = result.get("structuredContent")
    return "" if structured is None else json.dumps(structured)


def _flatten_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for part in content:
        if not isinstance(part, dict):
            continue
        if part.get("type") == "text" and isinstance(part.get("text"), str):
            parts.append(part["text"])
        else:
            parts.append(json.dumps(part))
    return "\n".join(parts)
