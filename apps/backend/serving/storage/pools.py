"""The gateway's two PostgreSQL connection pools, and the request path's bounded wait.

One asyncpg pool used to serve everything: the auth and spend lookup every API
request makes, the session check every console request makes, and the log
writers, batch work, hourly rollups, admin analytics and exports. Nothing
bounded a wait for one of its ten connections, so when slow work held them all,
a request's auth lookup queued behind it for as long as that work took.

The cheap lookups a request makes before it is served now have a pool of their
own, the *request pool* (:data:`REQUEST_POOL_MAX_SIZE` connections), that
nothing else uses; everything else keeps the *general pool* as it was. A
request-path lookup waits at most :data:`REQUEST_ACQUIRE_TIMEOUT_SEC` for a
connection and then fails with :class:`DatabaseBusyError`, which the app
answers with a 503 and ``Retry-After`` instead of letting the request hang.

Sizes, per gateway process:

- general pool: 2 to 10 connections, unchanged. Log writers, batch, rollups,
  admin views, exports and everything not listed below keep the capacity they
  had.
- request pool: 2 to 4. Its queries are primary-key and index lookups that
  take about a millisecond, one or two per request, so four connections serve
  thousands a second -- far more than a gateway process handles -- and two are
  kept open so the steady state never waits for a new connection. A statement
  on it is stopped after :data:`REQUEST_COMMAND_TIMEOUT_SEC`: with four
  connections, one lookup gone slow must not hold a quarter of the pool for the
  general pool's minute.
- at most 14 connections in all (18 with the alert-history pool's 4), well
  under PostgreSQL's default ``max_connections`` of 100.

A user's reads of their own request history on the general pool
(``/user/recent-requests``, ``/user/usage``, ``/user/usage/activity``) hold at most
:data:`HISTORY_READS_MAX` general-pool connections at once in a process,
however many users ask (:func:`history_read_connection`), so the log writers,
batch work and rollups always keep the rest of the pool. One waits at most
:data:`HISTORY_READ_WAIT_SEC` for its turn and its connection, and then fails
with :class:`DatabaseBusyError` like a request-path lookup. The Responses store's
loads and saves, made while a request is served, wait at most
:data:`GENERAL_ACQUIRE_TIMEOUT_SEC` for a general-pool connection the same way
(:func:`request_connection` with that timeout). The histories of the OpenInfra
page, which anyone may read once it is published, are computed at most
:data:`OPENINFRA_HISTORIES_MAX` at a time (:func:`openinfra_history_turn`). None
of them opens a connection of its own: the budget above is unchanged.
"""

from __future__ import annotations

import asyncio
import contextlib
import weakref
from typing import TYPE_CHECKING, Any

import asyncpg

from serving.storage.erasure_fence import validate_or_init_fingerprint
from serving.utils.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from contextlib import AbstractAsyncContextManager

logger = get_logger(__name__)

#: The general pool's size: unchanged from the single pool it was.
GENERAL_POOL_MIN_SIZE = 2
GENERAL_POOL_MAX_SIZE = 10

#: The request pool's size; see the module docstring for the arithmetic.
REQUEST_POOL_MIN_SIZE = 2
REQUEST_POOL_MAX_SIZE = 4

#: Statement timeout on the general pool, in seconds: unchanged.
COMMAND_TIMEOUT_SEC = 60

#: Statement timeout on the request pool, in seconds. Thousands of times what
#: one of its lookups takes, so it trips only on a stalled lookup, which then
#: gives its connection back rather than keeping it for a minute.
REQUEST_COMMAND_TIMEOUT_SEC = 5

#: How long closing a pool waits for the connections in use, in seconds. Short:
#: shutdown closes both pools within a container's stop grace (30 s), after its
#: log rows and costs are written.
CLOSE_TIMEOUT_SEC = 5.0

#: How long a request-path lookup waits for a connection. About a thousand
#: times what one lookup takes, so it trips only when the database or the
#: request pool is stalled, not under a burst; the same bound the alert-history
#: pool uses.
REQUEST_ACQUIRE_TIMEOUT_SEC = 3.0

#: How long a store call made while serving a request waits for a general-pool
#: connection: the Responses store's loads and saves. Its own statements are
#: single-row; a wait this long means slow work holds the pool, and the request
#: is answered (a 503 with ``Retry-After``, or a response left unstored) rather
#: than left hanging behind it.
GENERAL_ACQUIRE_TIMEOUT_SEC = 5.0

#: How many general-pool connections users' reads of their own request history
#: may hold at once, per process: under half the pool, so the log writers keep
#: most of it whatever users ask for.
HISTORY_READS_MAX = 4

#: How long one such read waits for its turn and its connection together, and an
#: OpenInfra history for its turn.
HISTORY_READ_WAIT_SEC = 5.0

#: How many OpenInfra histories are computed at once, per process. One over a
#: day keeps its general-pool connection for seconds; with the reads above, two
#: leave four of the ten to sign-in, the health check and the log writers.
OPENINFRA_HISTORIES_MAX = 2

#: The ``Retry-After`` a refused request is given, in seconds.
DATABASE_BUSY_RETRY_AFTER_SEC = 1

#: The 503's message. Static, so it carries nothing about the database.
DATABASE_BUSY_DETAIL = (
    "The service is busy and could not check this request in time. Retry shortly."
)


class _RequestPoolConnection(asyncpg.Connection):
    """Request-pool connection with zero-RTT clean release.

    Invariant (enforced statically by ``test_request_pool_callers_never_mutate_session_state``
    in ``tests/unit/serving/storage/test_request_pool.py`` and verified against real
    PostgreSQL in ``tests/integration/serving/storage/test_request_pool_postgres.py``):

    - Every caller of ``request_pool`` (audited across ``postgres_operational.py``,
      ``organizations.py``, ``two_factor.py``, and ``shared_spend/ledger.py`` ->
      ``shared_spend/store.py:admit_on`` / ``erasure_fence.py:lock_fence_keys_shared``)
      must perform ONLY single-statement reads or transaction-scoped operations
      (``BEGIN``, ``SET LOCAL``, ``pg_advisory_xact_lock*``, ``COMMIT``/``ROLLBACK``).
    - Session-level state mutations are strictly forbidden on ``request_pool``:
      no ``SET`` without ``LOCAL`` (including ``SET SESSION`` / ``SET TIME ZONE`` /
      ``SET ROLE``), no session-level ``pg_advisory_lock*`` (without ``_xact_``),
      no ``LISTEN``/``UNLISTEN``, no ``PREPARE``/``DEALLOCATE``, no ``CREATE TEMP``
      / ``CREATE TEMPORARY``, and no ``DECLARE ... WITH HOLD`` cursors.

    Returning ``""`` from :meth:`get_reset_query` skips asyncpg's default
    ``SELECT pg_advisory_unlock_all(); CLOSE ALL; UNLISTEN *; RESET ALL;``
    round-trip on clean release while preserving :meth:`Connection._reset`
    (which still rolls back any open or aborted transaction and clears client
    listeners) and :func:`_cleanup_before_release` (which terminates/cleans
    cancelled or broken connections before returning pool capacity).
    """

    def get_reset_query(self) -> str:
        """Return an empty reset query for clean request-pool releases."""
        return ""


class DatabasePools:
    """Own the gateway's general pool and its dedicated request pool.

    Stores borrow the pools. Only this owner opens and closes them and
    checks the erasure-fence secret before the gateway accepts traffic.
    """

    def __init__(
        self,
        db_config: dict[str, str],
        fence_secret: str | None = None,
    ) -> None:
        """Configure the connection pools and startup fingerprint check.

        Args:
            db_config: Mapping with asyncpg pool connection arguments.
            fence_secret: Server secret used to derive non-reversible
                erasure-fence digests. Resolved at startup by
                :func:`serving.storage.erasure_fence.resolve_fence_secret`,
                which fails closed if no stable secret is configured.
        """
        self.db_config = db_config
        self.fence_secret = fence_secret
        # Use Any to avoid mypy issues when asyncpg types are unavailable.
        self.pool: Any | None = None
        self.request_pool: Any | None = None

    async def initialize(self) -> None:
        """Create the connection pools and check the erasure-fence secret.

        The tables come from the schema migrations. With a fence secret, its
        fingerprint is checked against the pinned one (pinned on first use)
        before anything can write a log row.
        """
        self.pool = await asyncpg.create_pool(
            **self.db_config,
            min_size=GENERAL_POOL_MIN_SIZE,
            max_size=GENERAL_POOL_MAX_SIZE,
            command_timeout=COMMAND_TIMEOUT_SEC,
        )
        try:
            self.request_pool = await asyncpg.create_pool(
                **self.db_config,
                min_size=REQUEST_POOL_MIN_SIZE,
                max_size=REQUEST_POOL_MAX_SIZE,
                command_timeout=REQUEST_COMMAND_TIMEOUT_SEC,
                connection_class=_RequestPoolConnection,
            )
            if self.fence_secret:
                async with self.pool.acquire() as conn:
                    await validate_or_init_fingerprint(conn, secret=self.fence_secret)
        except Exception:
            # Release both pools before bootstrap retries a transient failure
            # or aborts startup on a fingerprint mismatch.
            await self.cleanup()
            raise

    async def cleanup(self) -> None:
        """Close the connection pools that were opened."""
        pool, request_pool = self.pool, self.request_pool
        self.pool = self.request_pool = None
        try:
            if request_pool:
                await _close_pool(request_pool)
        finally:
            if pool:
                await _close_pool(pool)


async def _close_pool(pool: Any) -> None:
    """Close *pool*, dropping connections still in use after :data:`CLOSE_TIMEOUT_SEC`.

    ``close()`` waits for every connection to be returned, however long its
    statement runs, and the rest of the shutdown waits behind it.
    """
    try:
        await asyncio.wait_for(pool.close(), CLOSE_TIMEOUT_SEC)
    except TimeoutError:
        logger.warning("Database connections were still in use at close; dropping them")
        pool.terminate()


class DatabaseBusyError(RuntimeError):
    """No connection came free in time for the request being served.

    For a request-path lookup within :data:`REQUEST_ACQUIRE_TIMEOUT_SEC`, for a
    history read within :data:`HISTORY_READ_WAIT_SEC`, for another call made
    while serving a request within :data:`GENERAL_ACQUIRE_TIMEOUT_SEC`. Answered
    with a 503 and ``Retry-After`` by the app's exception handler.
    """


class _RequestConnection(contextlib.AbstractAsyncContextManager[Any]):
    """Slotted async context manager backing :func:`request_connection`.

    Replaces the ``@asynccontextmanager`` generator, ``AsyncExitStack``, and
    outer ``asyncio.timeout`` wrapper on every request-path checkout when *pool*
    supports native ``acquire(timeout=...)`` (``asyncpg.Pool`` and
    :class:`SingleConnectionPool`), while preserving the ``asyncio.timeout``
    fallback for fake/mock pools whose ``acquire()`` does not enforce ``timeout``.
    """

    __slots__ = ("_cm", "_conn", "_pool", "_timeout")

    def __init__(self, pool: Any, timeout: float) -> None:
        self._pool = pool
        self._timeout = timeout
        self._cm: Any = None
        self._conn: Any = None

    async def __aenter__(self) -> Any:
        pool = self._pool
        timeout = self._timeout
        if isinstance(pool, _NATIVE_TIMEOUT_POOLS):
            cm = pool.acquire(timeout=timeout)
            try:
                conn = await cm.__aenter__()
            except TimeoutError as exc:
                raise DatabaseBusyError(
                    f"no request-path database connection within {timeout:g}s"
                ) from exc
        else:
            cm = pool.acquire()
            try:
                async with asyncio.timeout(timeout):
                    conn = await cm.__aenter__()
            except TimeoutError as exc:
                raise DatabaseBusyError(
                    f"no request-path database connection within {timeout:g}s"
                ) from exc
        self._cm = cm
        self._conn = conn
        return conn

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        cm = self._cm
        conn = self._conn
        self._cm = None
        self._conn = None
        if cm is None:
            return False
        cancelled = exc_type is not None and issubclass(exc_type, asyncio.CancelledError)
        try:
            _cleanup_before_release(conn, pool=self._pool, cancelled=cancelled)
        finally:
            result = await cm.__aexit__(exc_type, exc, tb)
        return bool(result)


def request_connection(
    pool: Any, *, timeout: float | None = None
) -> AbstractAsyncContextManager[Any]:
    """A connection from *pool* for a request-path lookup, waited for at most *timeout*.

    *timeout* defaults to :data:`REQUEST_ACQUIRE_TIMEOUT_SEC`. Only the wait for
    the connection is bounded here: a statement that then runs long is the
    pool's ``command_timeout``'s to stop (:data:`REQUEST_COMMAND_TIMEOUT_SEC` on
    the request pool), and its error is not turned into this one.

    Raises:
        DatabaseBusyError: No connection came free in time.
    """
    return _RequestConnection(pool, REQUEST_ACQUIRE_TIMEOUT_SEC if timeout is None else timeout)


def _is_cancelling(conn: Any) -> bool:
    """Return whether an asyncpg connection still has a query cancellation in flight."""
    with contextlib.suppress(Exception):
        protocol = getattr(conn, "_protocol", None)
        check = getattr(protocol, "_is_cancelling", None)
        return callable(check) and check() is True
    return False


def _cleanup_before_release(conn: Any, *, pool: Any, cancelled: bool) -> None:
    """Terminate a pooled connection before release if it is closed or cancelling.

    Closed connections need :func:`free_if_closed` so asyncpg frees their pool
    slot. Cancelled or still-cancelling connections also need synchronous
    termination before ``Pool.release()`` runs: in asyncpg,
    ``PoolConnectionHolder.release()`` awaits ``_wait_for_cancellation()`` and
    then calls ``self._con.reset()`` without re-checking whether the server
    closed the session meanwhile (for example via
    ``idle_in_transaction_session_timeout`` under shared-spend overload). When
    ``ReadyForQuery`` and the server's ``FATAL``/EOF arrive together during
    that wait, ``_release_on_close()`` returns the holder to the pool and sets
    ``self._con = None``, causing ``release()`` to fail with
    ``AttributeError: 'NoneType' object has no attribute 'reset'`` (or hang
    indefinitely with no release timeout if EOF arrives before
    ``ReadyForQuery``). Terminating synchronously aborts the socket, detaches
    the proxy, cancels the background cancel task, and returns the holder to
    the pool immediately so ``Pool.release()`` becomes a no-op and the original
    cancellation or timeout propagates intact.
    """
    if not isinstance(pool, SingleConnectionPool) and (cancelled or _is_cancelling(conn)):
        with contextlib.suppress(Exception):
            conn.terminate()
        return
    free_if_closed(conn)


def free_if_closed(conn: Any) -> None:
    """Give a pooled connection that was closed while it was out its place in the pool back.

    The pool frees a connection's place when the connection is cleaned up,
    and on release takes a closed one to have been. One path in asyncpg
    closes without cleaning up: a statement sent while the protocol is still
    reading an error the server sent unasked -- a session the server ended,
    by an idle-in-transaction timeout or an administrator, a moment before
    the client saw the socket close. That statement fails with
    ``InternalClientError``, the protocol aborts itself, and the place is
    never free again: a pool of four is gone after four of those, and every
    wait for a connection then times out until the process restarts.

    ``terminate()`` on a closed connection only cleans up, and on one already
    cleaned up does nothing. Called before the connection is released.
    """
    with contextlib.suppress(Exception):
        if conn.is_closed() is True:
            conn.terminate()


class _LoopSemaphore:
    """An :class:`asyncio.Semaphore` per running event loop (tests run many; production one)."""

    def __init__(self, value: int) -> None:
        self._value = value
        self._by_loop: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = (
            weakref.WeakKeyDictionary()
        )

    def get(self) -> asyncio.Semaphore:
        loop = asyncio.get_running_loop()
        semaphore = self._by_loop.get(loop)
        if semaphore is None:
            semaphore = self._by_loop[loop] = asyncio.Semaphore(self._value)
        return semaphore


_HISTORY_READS = _LoopSemaphore(HISTORY_READS_MAX)
_OPENINFRA_HISTORIES = _LoopSemaphore(OPENINFRA_HISTORIES_MAX)


@contextlib.asynccontextmanager
async def history_read_connection(pool: Any, *, timeout: float | None = None) -> AsyncIterator[Any]:
    """A connection from *pool* for a user's read of their own request history.

    At most :data:`HISTORY_READS_MAX` are held at once in this process, whoever
    asks; the rest wait their turn. The turn and the connection together are
    waited for at most *timeout* (default :data:`HISTORY_READ_WAIT_SEC`).

    Raises:
        DatabaseBusyError: No turn and connection came free in time.
    """
    if timeout is None:
        timeout = HISTORY_READ_WAIT_SEC
    semaphore = _HISTORY_READS.get()
    async with contextlib.AsyncExitStack() as stack:
        try:
            async with asyncio.timeout(timeout):
                await semaphore.acquire()
                stack.callback(semaphore.release)
                conn = await stack.enter_async_context(pool.acquire())
        except TimeoutError as exc:
            raise DatabaseBusyError(
                f"no database connection for a history read within {timeout:g}s"
            ) from exc
        cancelled = False
        try:
            yield conn
        except asyncio.CancelledError:
            cancelled = True
            raise
        finally:
            _cleanup_before_release(conn, pool=pool, cancelled=cancelled)


@contextlib.asynccontextmanager
async def openinfra_history_turn() -> AsyncIterator[None]:
    """A turn to compute an OpenInfra history: at most :data:`OPENINFRA_HISTORIES_MAX` at once.

    The caller takes its connection within the turn, so a history that waits
    for one, at most :data:`HISTORY_READ_WAIT_SEC`, holds no connection.

    Raises:
        DatabaseBusyError: No turn came free in time.
    """
    semaphore = _OPENINFRA_HISTORIES.get()
    try:
        async with asyncio.timeout(HISTORY_READ_WAIT_SEC):
            await semaphore.acquire()
    except TimeoutError as exc:
        raise DatabaseBusyError(
            f"no turn for an OpenInfra history within {HISTORY_READ_WAIT_SEC:g}s"
        ) from exc
    try:
        yield
    finally:
        semaphore.release()


class SingleConnectionPool:
    """One connection behind a pool's ``acquire()``, for stores that share a transaction.

    Every ``acquire()`` yields the same connection and releases nothing, so a
    store built on it runs each call on that connection, inside whatever
    transaction its owner holds open; a method's own ``conn.transaction()``
    becomes a savepoint there. The owner opens, commits and closes the
    connection. Calls must not overlap: a connection runs one query at a time.
    """

    def __init__(self, connection: Any) -> None:
        self._connection = connection

    @contextlib.asynccontextmanager
    async def acquire(self, *, timeout: float | None = None) -> AsyncIterator[Any]:
        """Yield the one connection; *timeout* is accepted for the pool's signature."""
        yield self._connection


_NATIVE_TIMEOUT_POOLS = (asyncpg.Pool, SingleConnectionPool)
