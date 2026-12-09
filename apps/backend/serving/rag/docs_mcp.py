"""The docs MCP server: the docs assistant's index as three read-only tools.

``search_docs`` is the assistant's retrieval step without the generation, since
an MCP client is a model already. The protocol and the streamable HTTP
transport are the MCP SDK's, run stateless with JSON responses: every request
gets one JSON response and no session or SSE stream.

The route in ``serving/servers/routers/rag.py`` authenticates the caller, then
puts the index the tools read on ``request.state.docs_index`` before handing
the request to the transport.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Annotated, Protocol

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import Field

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from serving.rag.store import Record

MAX_SEARCH_LIMIT = 20
INSTRUCTIONS = (
    "This deployment's user documentation. Call search_docs with a question, "
    "then read_doc with a page name from the results; list_docs lists every page."
)
_READ_ONLY = ToolAnnotations(read_only_hint=True)


class DocsIndex(Protocol):
    """What the tools read: the pages in the index, a search, and a page's Markdown."""

    default_limit: int

    def pages(self) -> dict[str, str]:
        """Return each page's name mapped to its title."""
        ...

    async def search(self, query: str, limit: int) -> list[tuple[Record, float]]:
        """Return the ``limit`` chunks closest to ``query``; raise ToolError on failure."""
        ...

    async def read(self, name: str) -> str:
        """Return a page's Markdown; raise ToolError when there is none."""
        ...


server = MCPServer(name="hybridinference-docs", instructions=INSTRUCTIONS)


@server.tool(annotations=_READ_ONLY, structured_output=False)
async def list_docs(ctx: Context) -> str:
    """List every documentation page by name and title."""
    return "\n".join(f"{page}: {title}" for page, title in _index(ctx).pages().items())


@server.tool(annotations=_READ_ONLY, structured_output=False)
async def search_docs(
    ctx: Context,
    query: Annotated[str, Field(min_length=1, description="A question or keywords.")],
    limit: Annotated[int | None, Field(ge=1, le=MAX_SEARCH_LIMIT)] = None,
) -> str:
    """Find the documentation passages closest in meaning to a question.

    Returns each passage with its page name and section.
    """
    if not query.strip():
        raise ToolError("query must not be blank.")
    index = _index(ctx)
    results = await index.search(query.strip(), limit or index.default_limit)
    if not results:
        return "The index has no pages."
    return "\n\n---\n\n".join(_passage(record) for record, _score in results)


@server.tool(annotations=_READ_ONLY, structured_output=False)
async def read_doc(
    ctx: Context,
    name: Annotated[str, Field(description="Page name, e.g. quickstart.md.")],
) -> str:
    """Return one documentation page as Markdown."""
    return await _index(ctx).read(name)


@asynccontextmanager
async def transport() -> AsyncIterator[StreamableHTTPSessionManager]:
    """Run a stateless, JSON-only transport for the life of one application.

    The host check is off: the gateway serves this on its public hostnames, and
    every request is authenticated before it reaches the transport.
    """
    # A manager runs only once, so each application lifespan gets its own.
    # The private low-level server is passed so the route, not a mounted SDK
    # app, owns the request and FastAPI's auth runs first.
    manager = StreamableHTTPSessionManager(
        app=server._lowlevel_server,
        json_response=True,
        stateless=True,
        security_settings=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    # manager.run() holds an anyio task group, which only the task that
    # entered it may leave. An application's lifespan may start in one task
    # and end in another (pytest-asyncio runs an async fixture's setup and
    # teardown in separate tasks), so the manager runs in a task of its own
    # and the lifespan only starts and stops that task.
    running = asyncio.Event()
    stop = asyncio.Event()

    async def run() -> None:
        async with manager.run():
            running.set()
            await stop.wait()

    task = asyncio.create_task(run(), name="docs-mcp-transport")
    started = asyncio.ensure_future(running.wait())
    try:
        await asyncio.wait({task, started}, return_when=asyncio.FIRST_COMPLETED)
    except BaseException:
        task.cancel()
        raise
    finally:
        started.cancel()
    if task.done():
        task.result()  # raises what stopped the manager
        raise RuntimeError("the docs MCP transport stopped while starting")
    try:
        yield manager
    finally:
        stop.set()
        await task


def _index(ctx: Context) -> DocsIndex:
    return ctx.request_context.request.state.docs_index


def _passage(record: Record) -> str:
    # The chunker starts each chunk with its section's heading breadcrumb.
    return f"{record.source}\n{record.text}"
