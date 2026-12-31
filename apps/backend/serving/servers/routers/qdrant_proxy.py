"""Reverse proxy for shared Qdrant vector database.

Forwards allowed requests under /v1/qdrant/ to the internal Qdrant instance,
injecting the server-side API key. Users authenticate with their
gateway API key and never see the Qdrant credentials.

Security measures:
- Anonymous requests are rejected even when USER_AUTH_ENABLED=0.
- Endpoint allowlist: only collections and points operations are proxied, each
  with the methods it is used with (:data:`_ALLOWED_ENDPOINTS`), and only the
  query parameters the proxy knows reach Qdrant (:func:`_forwarded_query`).
- Tenant isolation: collection names are prefixed with a user-scoped namespace,
  in the path and in the body field that names another collection
  (``lookup_from`` on recommend); a body whose reference cannot be scoped is
  refused.
- One path: the path is normalized once, and that string is what the allowlist
  checks, the scoping rewrites and Qdrant receives; a path the two could read
  differently (a leading slash, an empty or dot segment, a ``%`` that Qdrant
  would decode once more) is refused. Each segment is percent-encoded in the
  URL Qdrant gets (:func:`_quoted`), so the collection Qdrant acts on is the
  one the proxy checked and counted.

Every tenant shares one Qdrant, so what one account may make it do, and keep,
is bounded:
- at most :data:`MAX_INFLIGHT_PER_USER` requests in flight per account, the
  next refused with 429 rather than queued. A write waits until Qdrant has
  applied it (``wait=true``, whatever the client asked), so the same limit
  bounds the writes an account has queued in Qdrant -- those Qdrant applies
  within the :data:`_UPSTREAM_TIMEOUT_S` seconds the proxy waits: a write it
  takes longer over gives its slot back while Qdrant goes on applying it;
- a response is read up to :data:`MAX_RESPONSE_BYTES`, not the 256 MiB an
  inference response may take;
- a collection's shape is bounded (:func:`_check_collection_shape`): vectors of
  at most :data:`MAX_VECTOR_SIZE` dimensions, at most :data:`MAX_NAMED_VECTORS`
  named ones, and no multivectors, sparse vectors or ``init_from`` (a copy of a
  whole collection made by one request);
- a collection is created or changed only with the options that shape its own
  data (:func:`_sanitize_collection_options`): the ones that size the shared
  instance -- shards, replication, the optimizer, the write-ahead log,
  quantization, strict mode -- are dropped, the HNSW graph is always built and
  held to what IDE indexers ask for (a size that is not a whole number is
  refused, and one left unset dropped), and vectors, the graph and payloads
  are kept on disk, whatever the request asks of ``on_disk`` or of
  ``memory`` (which Qdrant reads over it). What the proxy holds to these
  bounds -- a collection's vectors, each vector's options, an HNSW graph's
  -- must be an object (a graph's may be null, and is dropped): Qdrant fills
  options from an array by position, which would pass every bound unread;
- what a collection holds is bounded by Qdrant itself: every collection the
  proxy creates carries :data:`STRICT_MODE` (how many points, how many bytes of
  vectors and of payload, how many points an upsert carries, what a search may
  ask for), which its tenant cannot change. The proxy reads it back and fails
  closed: a new collection Qdrant did not bound is deleted again, and a query
  of, or a write to, a collection it cannot bound is refused. A collection
  created before the proxy set strict mode gets it on its next query, upsert
  or payload update (:func:`_ensure_strict_mode`);
- a payload update names its points by id, sets their payload rather than
  a path inside it (``key``), and writes at most
  :data:`MAX_PAYLOAD_UPDATE_BYTES`; a collection has at most
  :data:`MAX_PAYLOAD_INDEXES` payload indexes, of the types and with the
  options :data:`_INDEX_OPTIONS` lists, kept on disk but a boolean one,
  whatever placement (``memory``) the request asks for. An index's field is
  taken only in the form Qdrant reports it, and in at most
  :data:`MAX_FIELD_NAME_LENGTH` characters (:data:`_FIELD_NAME_RE`): Qdrant
  reads a field as a JSON path, which can be spelled several ways, while the
  proxy counts, reads back and drops an index by the name it was sent. An
  index create for a field with no index is checked as a collection create
  is (:func:`_create_payload_index`): after any answer but a refusal (4xx),
  the collection's indexes are read back, and the new index is dropped again
  when the collection is past its share, when they cannot be read back or
  when it is not there yet;
- a read names at most :data:`MAX_RETRIEVED_POINTS` points by id, or gives at
  most :data:`MAX_RECOMMEND_EXAMPLES` examples to recommend from: strict mode
  counts neither. A point or a vector it names more than once is forwarded
  once, as Qdrant answers with it once (:func:`_bound_read`);
- an account keeps at most :data:`MAX_COLLECTIONS_PER_USER` collections. Its
  creates are serialized in the process, and a collection a create made is
  read back and followed by a count of the account's collections: one past
  the share, as creates racing in another process can make, is deleted
  again. A distributed Qdrant can apply a create it answered with an error,
  or not in time, so the same follows any answer but a refusal (4xx), and a
  collection that is not there yet is deleted: Qdrant applies the delete
  after the create. Nothing is checked after an error for a name the account
  keeps already (:func:`_create_collection`), nor read back after a create of
  an index for a field indexed already.

What the proxy deletes or drops that way can stay. A removal Qdrant refuses or
never gets leaves it, which may take the account past its share; one it
answers with a 5xx, or not in time, leaves it only if Qdrant never applies it.
Each is logged (:func:`_delete_collection`, :func:`_drop_index`). Until Qdrant
confirms a later create of the same name through this process, or a removal
the process sends after one, a read may find what such a removal is about to
remove, and a create of the name may be applied after the removal: the process
remembers each removal Qdrant has not confirmed
(:data:`_unconfirmed_removals`), and counts and checks a create of its name
(for an index, its field, in the one form the proxy takes) as one of a new
name. The memory is the process's own: other gateway processes do not know of
such a removal, nor does the process once restarted, and they take such a
create for one of a name the account keeps. While Qdrant is slow, an account
served by several processes, or by one across a restart, can still go past its
share that way.

An account may thus keep :data:`MAX_COLLECTIONS_PER_USER` times one
collection's limits. Nothing yet bounds its total across its collections -- a
follow-up: it needs the size of every collection the account keeps, which the
proxy does not read on each write -- nor every account's together. That ceiling
is the operator's ("The shared Qdrant" in ``SECURITY.md``).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
import uuid
from contextlib import asynccontextmanager, contextmanager
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

import aiohttp
import anyio
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response

from serving.config.settings import get_settings
from serving.http import AsyncHTTPClient, UpstreamPayloadTooLarge
from serving.protocols.request_limits import body_values_problem
from serving.servers.auth import verify_api_key
from serving.servers.middleware.body_limit import too_large_detail
from serving.utils import context as req_ctx
from serving.utils.logging import get_logger

logger = get_logger(__name__)
router = APIRouter()

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping

#: Provider label for upstream Qdrant failures relayed to the client. This proxy
#: has no ModelConfig, so the label is fixed rather than resolved from routing.
_QDRANT_PROVIDER = "qdrant"

_MIB = 1024 * 1024

#: Most requests one account may have in flight through the proxy. IDE indexers
#: (Roo Code, Kilo Code) upsert about ten batches at a time; past this limit a
#: request is refused with 429 rather than queued, so one account cannot hold
#: the shared Qdrant's connections, or the gateway's memory, with as many
#: requests as it opens.
MAX_INFLIGHT_PER_USER = 16

#: Largest Qdrant response the proxy reads. A search or a page of points with
#: their payloads is well under a MiB; a scroll that returns the vectors of a
#: thousand points is about ten. A larger one is answered with 502, and asking
#: for fewer points (or no vectors) gets it through.
MAX_RESPONSE_BYTES = 16 * _MIB

#: Most collections one account may keep. An IDE indexer makes one per
#: workspace it indexes and never deletes them.
MAX_COLLECTIONS_PER_USER = 100

#: Most dimensions a vector may have. The embedding models code indexers use
#: have 384 to 4096 (the gateway's default, bge-m3, has 1024; 1536 and 3072 are
#: common too). Qdrant itself takes 65536, a point of 256 KiB.
MAX_VECTOR_SIZE = 4096

#: Most named vectors a collection may declare. IDE indexers use one unnamed
#: vector.
MAX_NAMED_VECTORS = 4

#: What one collection may hold, as Qdrant enforces it (:data:`STRICT_MODE`).
#: An IDE indexer stores a point per code chunk of up to about a thousand
#: characters, with about 1.5 KiB of payload: a workspace of several thousand
#: files fits, as do its vectors at 1024 dimensions (400 MiB for 100,000 points).
MAX_POINTS_PER_COLLECTION = 100_000
MAX_VECTOR_BYTES_PER_COLLECTION = 512 * _MIB
MAX_PAYLOAD_BYTES_PER_COLLECTION = 256 * _MIB

#: Most points one upsert may carry. IDE indexers upsert 60 at a time. Qdrant
#: checks a collection's size before it applies a write, so this also bounds
#: how far one write can take a collection past its limits.
MAX_UPSERT_POINTS = 256

#: The strict mode of every collection the proxy creates. Qdrant refuses a write
#: past these limits, and a tenant cannot change them: ``strict_mode_config`` is
#: dropped from what it sends. The search options bound what one query costs:
#: no exact (brute-force) search, and HNSW and result limits well above what IDE
#: indexers ask for (Roo Code searches with ``hnsw_ef`` 128 for 50 results).
STRICT_MODE: dict[str, Any] = {
    "enabled": True,
    "max_points_count": MAX_POINTS_PER_COLLECTION,
    "max_collection_vector_size_bytes": MAX_VECTOR_BYTES_PER_COLLECTION,
    "max_collection_payload_size_bytes": MAX_PAYLOAD_BYTES_PER_COLLECTION,
    "upsert_max_batchsize": MAX_UPSERT_POINTS,
    "search_max_hnsw_ef": 512,
    "search_allow_exact": False,
    "max_query_limit": 1000,
}

#: Most points one retrieve may name by id: as many as a query may return.
MAX_RETRIEVED_POINTS: int = STRICT_MODE["max_query_limit"]

#: Most examples, positive and negative together, one recommendation may give.
#: Qdrant reads the vector of each: 100 of :data:`MAX_VECTOR_SIZE` dimensions
#: are 1.6 MB.
MAX_RECOMMEND_EXAMPLES = 100

#: Most payload bytes one payload update may write: its payload times the
#: points it names. Qdrant writes the payload to every one of them.
MAX_PAYLOAD_UPDATE_BYTES = 4 * _MIB

#: Most payload indexes a collection may have. Roo Code creates six.
MAX_PAYLOAD_INDEXES = 16

#: Most characters in a payload index's field name. IDE indexers use a few
#: (Roo Code indexes ``type`` and ``pathSegments.0`` to ``pathSegments.4``).
#: The proxy drops an index it cannot keep with a request that names the field
#: in its URL, and Qdrant reads a URL only up to a length.
MAX_FIELD_NAME_LENGTH = 256

#: How long the proxy waits for Qdrant, in seconds. A ``timeout`` a client asks
#: Qdrant for is held to it, so Qdrant does not work on after the proxy gave up.
_UPSTREAM_TIMEOUT_S = 30

#: How long, of that, the proxy waits for a connection to Qdrant: for a pooled
#: one to come free, or a new one to be made. A request still waiting when it
#: runs out has not been sent, and fails as one Qdrant never got
#: (``aiohttp.ConnectionTimeoutError``, :data:`_NOT_SENT`, which says when an
#: earlier attempt may have been) rather than as one Qdrant may have taken.
_UPSTREAM_CONNECT_TIMEOUT_S = 10

#: Most removals of one account's collections and payload indexes that this
#: process may have sent without Qdrant confirming them
#: (:data:`_unconfirmed_removals`). Past it, the account creates no collection
#: or index of another name here until Qdrant confirms one. Waiting does not
#: bring that about, nor does a delete the account sends: only a create of
#: such a name through the proxy, or of an index's collection, leads to a
#: request Qdrant can confirm one by. The process forgets them all when it
#: restarts. An IDE indexer retries a create that failed with the same name,
#: so it has a few at most.
MAX_UNCONFIRMED_REMOVALS_PER_USER = 100

#: Requests each account has in flight, for :data:`MAX_INFLIGHT_PER_USER`.
_inflight: dict[str, int] = {}

#: Per account, the URLs (from :func:`_collection_url` and :func:`_index_url`)
#: of the collections and payload indexes this process deleted or dropped again
#: without Qdrant confirming it: answered with a 5xx, or not in time, so Qdrant
#: may still apply the removal, after whatever it took before it. Until Qdrant
#: confirms a later request the process sends for the same name in turn with
#: the account's creates (under :func:`_account_lock`) -- a create answered
#: 2xx, or a removal sent after one answered 2xx or 404, each applied after it;
#: for an index, one for its collection too -- what a read finds under that
#: name may be what Qdrant is about to remove, and a create of it may make it
#: again after the removal. Such a create is therefore taken for a create of a
#: new name (:func:`_create_collection`, :func:`_create_payload_index`).
#: Nothing else forgets a removal: a read that does not find the name proves
#: nothing, as the create that made it may not be applied yet, and a delete the
#: account sends does not wait for that lock, so Qdrant may apply it before a
#: removal still on its way. An index is kept by its field, which the proxy
#: takes only in the form Qdrant reports it (:data:`_FIELD_NAME_RE`), so no
#: other spelling of the field passes for a field not being dropped. Kept in
#: memory: other processes, and this one once restarted, do not know of these
#: removals.
_unconfirmed_removals: dict[str, set[str]] = {}

#: Per account, the lock that serializes what checks and then changes its
#: collections -- creating one, adding a payload index -- with how many
#: requests hold or wait for it, so that the lock goes when they are done.
_account_locks: dict[str, tuple[asyncio.Lock, int]] = {}

#: Collections (their upstream URLs, from :func:`_collection_url`) this process
#: has seen carry :data:`STRICT_MODE`, so a query of, or a write to, one is not
#: preceded by a check each time.
#: Forgotten wholesale past :data:`_MAX_REMEMBERED`; a check is one request.
_bounded_collections: set[str] = set()
_MAX_REMEMBERED = 10_000


@contextmanager
def _inflight_slot(user_id: str) -> Iterator[None]:
    """Hold one of *user_id*'s proxy slots, or refuse with 429 when all are taken.

    No ``await`` separates the check from the count, so this is race-free on
    the one event loop.
    """
    count = _inflight.get(user_id, 0)
    if count >= MAX_INFLIGHT_PER_USER:
        raise HTTPException(
            429,
            f"Too many Qdrant requests in flight: at most {MAX_INFLIGHT_PER_USER} per account",
            headers={"Retry-After": "1"},
        )
    _inflight[user_id] = count + 1
    try:
        yield
    finally:
        left = _inflight[user_id] - 1
        if left:
            _inflight[user_id] = left
        else:
            del _inflight[user_id]


@asynccontextmanager
async def _account_lock(user_id: str) -> AsyncIterator[None]:
    """Hold *user_id*'s lock, so its check-then-change requests run one at a time here.

    Another process has locks of its own; what must hold across processes is
    checked again after the change (:func:`_create_collection`).
    """
    entry = _account_locks.get(user_id)
    lock = entry[0] if entry else asyncio.Lock()
    _account_locks[user_id] = (lock, (entry[1] if entry else 0) + 1)
    try:
        async with lock:
            yield
    finally:
        lock, holders = _account_locks[user_id]
        if holders > 1:
            _account_locks[user_id] = (lock, holders - 1)
        else:
            del _account_locks[user_id]


async def _verify_qdrant_user(request: Request) -> dict:
    """Wrap ``verify_api_key`` to also accept the ``api-key`` header.

    Qdrant clients send credentials via the ``api-key`` header rather than
    the standard ``Authorization`` header, so we map it before delegating.

    Called directly rather than as a dependency, so every parameter is passed:
    one left out keeps its ``Header(...)`` default object, which is truthy.
    ``x_on_behalf_of`` is ``None`` because nobody acts for another user here --
    the collections a caller reaches are scoped by its own user id.
    """
    auth = request.headers.get("authorization")
    x_key = request.headers.get("x-api-key")
    q_key = request.headers.get("api-key")

    if not auth and not x_key and q_key:
        auth = f"Bearer {q_key}"

    services = request.app.state.services
    return await verify_api_key(
        request,
        authorization=auth,
        x_api_key=x_key,
        x_on_behalf_of=None,
        op_store=services.operational_store,
        log_store=services.log_store,
    )


# Allowed endpoints: a regex over the path after /v1/qdrant/, with the methods
# it takes and the kind of request each is, which decides the query parameters
# forwarded (:func:`_forwarded_query`). Everything else returns 403. An endpoint
# that writes (points/batch, points/vectors and the like) needs the bounds the
# writes here have -- :func:`_scope_body` and :func:`_held_to_strict_mode` --
# before it is added: its body otherwise reaches Qdrant unread.
_ALLOWED_ENDPOINTS: tuple[tuple[re.Pattern[str], dict[str, str]], ...] = (
    # Root health check (Roo Code probes GET /v1/qdrant/)
    (re.compile(r"^$"), {"GET": "read"}),
    # The collection list; one collection's info, create, update and delete
    (re.compile(r"^collections$"), {"GET": "read"}),
    (
        re.compile(r"^collections/[^/]+$"),
        {"GET": "read", "PUT": "create", "PATCH": "configure", "DELETE": "configure"},
    ),
    # Points: retrieve by id (POST) and upsert (PUT); queries; delete
    (re.compile(r"^collections/[^/]+/points$"), {"POST": "query", "PUT": "write"}),
    (re.compile(r"^collections/[^/]+/points/(search|scroll|recommend|count)$"), {"POST": "query"}),
    (re.compile(r"^collections/[^/]+/points/delete$"), {"POST": "write"}),
    # Set (POST) or overwrite (PUT) the payload of points
    (re.compile(r"^collections/[^/]+/points/payload$"), {"POST": "write", "PUT": "write"}),
    # Create a payload index
    (re.compile(r"^collections/[^/]+/index$"), {"PUT": "write"}),
)

# Regex to capture the collection name segment from the path.
_COLLECTION_RE = re.compile(r"^collections/([^/]+)(/.*)?$")

_NAMESPACE_PREFIX = "fi"

#: What may not be left in a path once the gateway has decoded it: a ``%``,
#: which Qdrant would read as an escape and decode once more (``%2f`` to a
#: slash, ``%41`` to ``A``), a backslash, and the ``?`` and ``#`` that would end
#: the path in the URL forwarded upstream.
_AMBIGUOUS_PATH_PARTS = ("%", "\\", "?", "#")


def _normalize_path(path: str) -> str | None:
    """Return the one form of *path* the proxy checks, rewrites and forwards.

    *path* is the part after ``/v1/qdrant/``, already percent-decoded once.
    A trailing slash, which clients send, is dropped. ``None`` for a path the
    upstream could read differently from the allowlist: a leading slash (sent
    as ``//`` or ``%2F``, it passed the allowlist once stripped, skipped tenant
    scoping and reached Qdrant as ``//collections/<anyone's>``), an empty,
    ``.`` or ``..`` segment, and anything in :data:`_AMBIGUOUS_PATH_PARTS`. A
    ``%`` left after the gateway's decoding made Qdrant act on a collection
    other than the one checked: sent as ``z%252541``, the proxy counted
    ``z%2541``, a name the account kept already, and Qdrant created ``z%41``,
    one collection past the account's share for each escape nested in the name.
    """
    if path.endswith("/"):
        path = path[:-1]
    if not path:
        return ""
    if path.startswith("/") or any(part in path for part in _AMBIGUOUS_PATH_PARTS):
        return None
    if any(segment in ("", ".", "..") for segment in path.split("/")):
        return None
    return path


def _quoted(path: str) -> str:
    """*path* as the URL forwarded to Qdrant carries it: each segment percent-encoded.

    Qdrant decodes each segment of the URL once, so it reads exactly the
    segment the proxy checked. Left as it is, the URL would be requoted by the
    HTTP client, which decodes some escapes (``%41`` to ``A``) and keeps
    others (``%25``), and decoded again by Qdrant.
    """
    return "/".join(quote(segment, safe="") for segment in path.split("/"))


def _collection_url(base_url: str, scoped_name: str) -> str:
    """The URL of one collection, as the proxy's own requests to Qdrant name it."""
    return f"{base_url}/collections/{quote(scoped_name, safe='')}"


def _index_url(base_url: str, scoped_name: str, field_name: str) -> str:
    """The URL of one payload index of a collection, as the proxy's own requests name it."""
    return f"{_collection_url(base_url, scoped_name)}/index/{quote(field_name, safe='')}"


def _user_namespace(user_id: str) -> str:
    """Deterministic, short namespace derived from user_id."""
    return hashlib.sha256(user_id.encode()).hexdigest()[:12]


def _scope_collection(name: str, user_id: str) -> str:
    """Prefix a collection name with the tenant namespace."""
    ns = _user_namespace(user_id)
    return f"{_NAMESPACE_PREFIX}_{ns}_{name}"


# Body fields that name another collection, by the allowlisted endpoint that
# takes them: recommend's ``lookup_from`` reads the positive and negative
# examples' vectors from that collection. No other allowlisted endpoint takes a
# collection in its body -- search, scroll, count, delete, retrieving or
# upserting points, payload and index changes do not -- and discover and the
# query API, which also take ``lookup_from``, are not allowlisted. Creating a
# collection ``init_from`` another, which copies its points, is refused
# (:func:`_check_collection_shape`).
_BODY_COLLECTION_FIELDS: tuple[tuple[re.Pattern[str], tuple[str, ...]], ...] = (
    (re.compile(r"^collections/[^/]+/points/recommend$"), ("lookup_from",)),
)


#: The collection endpoint: PUT creates a collection, PATCH changes its options.
_COLLECTION_PATH_RE = re.compile(r"^collections/[^/]+$")
#: PUT upserts points (POST retrieves them).
_POINTS_PATH_RE = re.compile(r"^collections/[^/]+/points$")
#: POST reads points: a retrieve by id, a search, a scroll or a recommendation.
_READ_PATH_RE = re.compile(r"^collections/[^/]+/points(?:/(?:search|scroll|recommend))?$")
#: POST sets, PUT overwrites, the payload of points.
_PAYLOAD_PATH_RE = re.compile(r"^collections/[^/]+/points/payload$")
#: PUT creates a payload index.
_INDEX_PATH_RE = re.compile(r"^collections/[^/]+/index$")

#: The collection options a tenant may set, on a create or an update. The rest
#: -- its shards and replicas, its optimizer and write-ahead log, its quantized
#: copies in RAM, strict mode, and any option Qdrant adds later -- size the
#: shared instance rather than the tenant's own data, and are dropped from what
#: a tenant sends. ``on_disk_payload`` is set on every create.
_TENANT_OPTIONS = frozenset({"vectors", "hnsw_config", "on_disk_payload", "sparse_vectors"})

#: The options of one vector a tenant may set. The rest -- its own quantized
#: copy in RAM, where Qdrant holds its data (``memory``, which Qdrant reads
#: over ``on_disk``), and any option Qdrant adds later -- are dropped.
#: ``on_disk`` is set on every create, and an update cannot unset it.
_VECTOR_OPTIONS = frozenset({"size", "distance", "datatype", "on_disk", "hnsw_config"})

#: The HNSW options a tenant may set, each a whole number up to the value IDE
#: indexers ask for (Roo Code builds its index with ``m`` 64 and
#: ``ef_construct`` 512); a larger graph costs the shared instance memory and
#: indexing CPU for every point. A null, which Qdrant reads as not given, is
#: dropped; any other value is refused rather than forwarded past a bound it
#: was never held to. An ``m`` of 0 builds no graph at all, so that every
#: search would read the whole collection, whatever strict mode allows: it is
#: dropped, and the graph keeps the ``m`` it has, or Qdrant's default. The
#: options themselves, a collection's or a vector's, must be an object, or a
#: null (dropped): Qdrant fills them from an array by position, which would
#: pass every bound here unread.
_HNSW_LIMITS = {"m": 64, "payload_m": 64, "ef_construct": 512}
_HNSW_FLAGS = frozenset({"on_disk"})

#: The payload index types a tenant may create (Roo Code creates keyword
#: indexes), each with the options a tenant may set for it; a full-text or geo
#: index is refused. The other options -- where Qdrant holds the index
#: (``memory``, which it reads over ``on_disk``), one entry per element of an
#: array (``nested``), a prefix index (``prefix``), and any option Qdrant adds
#: later -- are dropped. Each index is kept on disk but a boolean one, two
#: bitmaps.
_INDEX_OPTIONS: dict[str, frozenset[str]] = {
    "keyword": frozenset({"type", "is_tenant", "on_disk", "enable_hnsw"}),
    "integer": frozenset({"type", "lookup", "range", "is_principal", "on_disk", "enable_hnsw"}),
    "float": frozenset({"type", "is_principal", "on_disk", "enable_hnsw"}),
    "datetime": frozenset({"type", "is_principal", "on_disk", "enable_hnsw"}),
    "uuid": frozenset({"type", "is_tenant", "on_disk", "enable_hnsw"}),
    "bool": frozenset({"type", "on_disk", "enable_hnsw"}),
}
_PAYLOAD_INDEX_TYPES = frozenset(_INDEX_OPTIONS)
_ON_DISK_INDEX_TYPES = _PAYLOAD_INDEX_TYPES - {"bool"}

#: A payload index's field name, in the one form the proxy takes: the form
#: Qdrant reports the index under. Qdrant reads a field name as a JSON path,
#: so several spellings name one index -- a quoted key is the bare key
#: (``"x"`` is ``x``), a zero-padded array index the plain one (``a[01]`` is
#: ``a[1]``) -- and reports each index, in ``payload_schema``, under one of
#: them. The proxy compares the field a create names with those Qdrant
#: reports, and drops by name what it cannot keep, so it takes only names that
#: are their own form: keys of ASCII letters, digits, ``_`` and ``-``, joined
#: by ``.``, each followed by any number of ``[]`` (every element of an array)
#: and ``[n]`` (one, without a leading zero).
_FIELD_KEY = r"[A-Za-z0-9_-]+(?:\[(?:0|[1-9][0-9]*)?\])*"
_FIELD_NAME_RE = re.compile(rf"{_FIELD_KEY}(?:\.{_FIELD_KEY})*")


class _Refused(Exception):
    """A request the proxy will not forward; the message tells the client why."""


#: Why a body nested deeper than the JSON decoder goes is refused.
_NESTED_TOO_DEEPLY = "The Qdrant request body is nested too deeply"


def _sanitize_hnsw(config: Any) -> dict[str, Any]:
    """The HNSW options a tenant may set, from *config*, each size held to its limit.

    Options not in :data:`_HNSW_LIMITS` or :data:`_HNSW_FLAGS` are dropped, as
    are a size left unset (null, which Qdrant reads as not given) and an
    ``m`` below 1. Raises :class:`_Refused` for options that are not an object
    -- Qdrant fills them from an array by position -- and for a size that is
    not a whole number (a float, a string, a boolean): the proxy could hold
    neither to its limits.
    """
    if not isinstance(config, dict):
        raise _Refused("An HNSW graph's options (hnsw_config) must be an object")
    kept: dict[str, Any] = {}
    for key, value in config.items():
        if key in _HNSW_FLAGS:
            kept[key] = value
        elif key in _HNSW_LIMITS:
            if value is None:
                continue
            if not isinstance(value, int) or isinstance(value, bool):
                raise _Refused(f"An HNSW graph's {key} must be a whole number")
            if key == "m" and value < 1:
                continue
            kept[key] = min(value, _HNSW_LIMITS[key])
    return kept


def _bound_hnsw(options: dict[str, Any]) -> bool:
    """Hold, in place, the HNSW graph that *options* -- a collection's or a vector's -- ask for.

    A graph left unset (null) is dropped: Qdrant reads it as not given.
    Returns whether a graph that was asked for changed.
    """
    if "hnsw_config" not in options:
        return False
    asked = options.pop("hnsw_config")
    if asked is None:
        return False
    options["hnsw_config"] = _sanitize_hnsw(asked)
    return options["hnsw_config"] != asked


def _sanitize_vector_params(params: dict[str, Any]) -> bool:
    """Drop, in place, a vector's options not in :data:`_VECTOR_OPTIONS`, and bound its graph.

    Returns whether either changed what was asked.
    """
    dropped = [key for key in params if key not in _VECTOR_OPTIONS]
    for key in dropped:
        del params[key]
    return _bound_hnsw(params) or bool(dropped)


def _vector_entries(vectors: dict[str, Any], *, creating: bool) -> list[Any]:
    """What a collection body's ``vectors`` give for each vector, as Qdrant reads them.

    A create gives one unnamed vector's options, with its ``size`` and
    ``distance``, or named vectors, each with its own. An update names each
    vector it changes, the unnamed one as ``""``: Qdrant reads its ``vectors``
    by name only, so one named ``distance`` is a vector like any other.
    """
    if creating and ("size" in vectors or "distance" in vectors):
        return [vectors]
    return list(vectors.values())


def _vector_options(vectors: Any, *, creating: bool) -> list[dict[str, Any]]:
    """The options of each vector in a collection body's ``vectors`` (:func:`_vector_entries`)."""
    if not isinstance(vectors, dict):
        return []
    entries = _vector_entries(vectors, creating=creating)
    return [params for params in entries if isinstance(params, dict)]


def _sanitize_collection_options(data: dict[str, Any], *, creating: bool) -> list[str]:
    """Drop or bound, in place, the options of a collection body that size the shared instance.

    Returns what was dropped or bounded, for the log. What shapes the tenant's
    own data -- its vectors' size and distance, where payloads live -- passes
    as sent, within :func:`_check_collection_shape`.
    """
    changed = sorted(key for key in data if key not in _TENANT_OPTIONS)
    for key in changed:
        del data[key]
    if _bound_hnsw(data):
        changed.append("hnsw_config")
    vectors_changed = False
    for params in _vector_options(data.get("vectors"), creating=creating):
        # Every vector is bounded, not only those up to the first that changed.
        vectors_changed = _sanitize_vector_params(params) or vectors_changed
    if vectors_changed:
        changed.append("vectors")
    return changed


def _check_collection_shape(data: dict[str, Any], *, creating: bool) -> None:
    """Refuse a collection body past the proxy's bounds on what one point may hold.

    A create needs a size for each vector, within :data:`MAX_VECTOR_SIZE`; an
    update carries none, and is held to the same bounds for what it does carry.
    A collection's vectors, and each vector's options, must be an object, as
    the proxy reads them. Multivectors and sparse vectors are refused: how much
    one point of either holds has no limit the proxy can set and check.
    ``init_from`` is refused: it copies a whole collection in one request.
    """
    if data.get("init_from") is not None:
        raise _Refused(
            "init_from is not allowed through this proxy: create the collection empty "
            "and upsert its points"
        )
    if data.get("sparse_vectors"):
        raise _Refused("Sparse vectors are not allowed through this proxy")
    if "vectors" not in data:
        return
    vectors = data["vectors"]
    if not isinstance(vectors, dict):
        raise _Refused("A collection's vectors must be an object")
    options = _vector_entries(vectors, creating=creating)
    if len(options) > MAX_NAMED_VECTORS:
        raise _Refused(f"A collection may have at most {MAX_NAMED_VECTORS} named vectors")
    for params in options:
        if not isinstance(params, dict):
            raise _Refused("Each vector's options must be an object")
        if params.get("multivector_config") is not None:
            raise _Refused("Multivectors (multivector_config) are not allowed through this proxy")
        if not (creating or "size" in params):
            continue
        size = params.get("size")
        if not isinstance(size, int) or isinstance(size, bool) or size < 1:
            raise _Refused("A vector's size must be a positive whole number of dimensions")
        if size > MAX_VECTOR_SIZE:
            raise _Refused(
                f"A vector may have at most {MAX_VECTOR_SIZE} dimensions through this proxy"
            )


def _keep_on_disk(data: dict[str, Any], *, creating: bool) -> None:
    """Keep, in place, a collection's vectors, HNSW graph and payloads on disk.

    A create gets them there whatever it asked, so a tenant's data is in the
    shared instance's page cache rather than its memory; an update cannot move
    them back.
    """
    hnsw = data.get("hnsw_config")
    if creating or "on_disk_payload" in data:
        data["on_disk_payload"] = True
    if creating:
        data["hnsw_config"] = {**(hnsw if isinstance(hnsw, dict) else {}), "on_disk": True}
    elif isinstance(hnsw, dict) and "on_disk" in hnsw:
        hnsw["on_disk"] = True
    for params in _vector_options(data.get("vectors"), creating=creating):
        if creating or "on_disk" in params:
            params["on_disk"] = True
        vector_hnsw = params.get("hnsw_config")
        if isinstance(vector_hnsw, dict) and "on_disk" in vector_hnsw:
            vector_hnsw["on_disk"] = True


def _bounded_payload_update(data: dict[str, Any]) -> dict[str, Any]:
    """The payload update to forward, refused unless it names its points and writes little.

    Qdrant writes the payload to every point the update selects, so one small
    request with a filter could write it to a whole collection. It also writes
    it wherever in each point's payload a ``key`` (a JSON path) leads, which
    can be every element of an array (``a[]``): one small request could write
    it thousands of times into one point, so a key is refused. Only the fields
    Qdrant reads are forwarded.
    """
    if data.get("filter") is not None:
        raise _Refused(
            "A payload update names its points by id (points): a filter is not allowed "
            "through this proxy"
        )
    if data.get("key") is not None:
        raise _Refused(
            "A payload update sets the payload of whole points through this proxy: a key "
            "(a path inside the payload) is not allowed"
        )
    payload, points = data.get("payload"), data.get("points")
    if not isinstance(payload, dict) or not isinstance(points, list):
        raise _Refused("A payload update takes a payload object and the ids of its points")
    written = len(json.dumps(payload, separators=(",", ":")).encode()) * len(points)
    if written > MAX_PAYLOAD_UPDATE_BYTES:
        raise _Refused(
            f"A payload update may write at most {MAX_PAYLOAD_UPDATE_BYTES // _MIB} MiB "
            "through this proxy: its payload times the points it names"
        )
    return {"payload": payload, "points": points}


def _point_id(given: Any) -> int | str:
    """A point's id as Qdrant reads it: a whole number, or a UUID in its canonical spelling."""
    if isinstance(given, int) and not isinstance(given, bool):
        return given
    try:
        return str(uuid.UUID(given.lower()))
    except (AttributeError, ValueError):
        raise _Refused("A point's id must be a whole number or a UUID") from None


def _bound_read(data: dict[str, Any], *, by_id: bool) -> None:
    """Hold, in place, a read to a bounded number of ids and examples, or refuse it.

    A point (``ids``, of a retrieve *by_id*) or a vector to return
    (``with_vector``, which Qdrant also takes as ``with_vectors``) named more
    than once is kept once: Qdrant would read it each time and answer with it
    once. Examples or vector names in any other form than a list of them are
    left for Qdrant to refuse.
    """
    if by_id:
        ids = data.get("ids")
        if not isinstance(ids, list) or len(ids) > MAX_RETRIEVED_POINTS:
            raise _Refused(
                f"A retrieve names its points by id (ids), at most {MAX_RETRIEVED_POINTS} of them"
            )
        data["ids"] = list(dict.fromkeys(_point_id(given) for given in ids))
    examples = (data.get("positive"), data.get("negative"))
    if sum(len(given) for given in examples if isinstance(given, list)) > MAX_RECOMMEND_EXAMPLES:
        raise _Refused(
            f"A recommendation takes at most {MAX_RECOMMEND_EXAMPLES} examples "
            "(positive and negative together)"
        )
    for field in ("with_vector", "with_vectors"):
        names = data.get(field)
        if isinstance(names, list) and all(isinstance(name, str) for name in names):
            data[field] = list(dict.fromkeys(names))


def _bounded_index(data: dict[str, Any]) -> dict[str, Any]:
    """The payload index to create, of an allowed type and kept on disk, or refused.

    Only the options :data:`_INDEX_OPTIONS` lists for its type are kept. Its
    field is taken only in the form Qdrant reports it (:data:`_FIELD_NAME_RE`),
    and in at most :data:`MAX_FIELD_NAME_LENGTH` characters.
    """
    field, schema = data.get("field_name"), data.get("field_schema")
    kind = schema.get("type") if isinstance(schema, dict) else schema
    if not (isinstance(field, str) and field and isinstance(kind, str)) or (
        kind not in _PAYLOAD_INDEX_TYPES
    ):
        allowed = ", ".join(sorted(_PAYLOAD_INDEX_TYPES))
        raise _Refused(
            "A payload index takes a field_name and a field_schema of one of these types "
            f"through this proxy: {allowed}"
        )
    if len(field) > MAX_FIELD_NAME_LENGTH or not _FIELD_NAME_RE.fullmatch(field):
        raise _Refused(
            "A payload index's field_name is taken through this proxy only as Qdrant reports "
            f"it, in at most {MAX_FIELD_NAME_LENGTH} characters: keys of ASCII letters, "
            "digits, _ and -, joined by '.', each followed by any number of [] and [n] "
            "(n without a leading zero)"
        )
    if isinstance(schema, dict):
        schema = {key: value for key, value in schema.items() if key in _INDEX_OPTIONS[kind]}
    if kind in _ON_DISK_INDEX_TYPES:
        schema = {**(schema if isinstance(schema, dict) else {"type": kind}), "on_disk": True}
    return {"field_name": field, "field_schema": schema}


def _is_collection_name(name: object) -> bool:
    """Whether *name* is a collection name a body may give, to be scoped like the path's."""
    return (
        isinstance(name, str)
        and name not in ("", ".", "..")
        and not any(char in name for char in "/\\\x00")
    )


def _scope_body(
    body: bytes, path: str, user_id: str, *, method: str = "PUT", changed: list[str] | None = None
) -> bytes:
    """Return *body* as Qdrant may have it: the collections it names scoped, its request bounded.

    For an endpoint whose body the proxy need not read, or an empty one,
    *body* itself. Otherwise the body is parsed and written out again, so
    Qdrant reads exactly what was checked: one value per key, whatever the
    original repeated or escaped. A body that creates or changes a collection
    is held to the proxy's bounds (:func:`_check_collection_shape`), loses the
    options that size the shared instance (what it lost is appended to
    *changed*), is kept on disk, and a create gets :data:`STRICT_MODE`. A read
    of points, a payload update or a payload index is bounded too.

    Raises :class:`_Refused` for a body that is not a JSON object, a reference
    that is not an object with a collection name, or a body past those bounds.

    A body this parses is a collection's options, a query with its vector, a
    payload update or an index, at most some 100 KiB, but it comes under the
    body limit that point uploads need, 32 MiB, and decoding that much takes
    seconds and hundreds of MiB: one of more JSON values than an inference
    request may hold
    (:func:`~serving.protocols.request_limits.body_values_problem`) is refused
    with 413 before it is decoded.
    """
    fields = next((names for pattern, names in _BODY_COLLECTION_FIELDS if pattern.match(path)), ())
    configures = method in ("PUT", "PATCH") and _COLLECTION_PATH_RE.match(path) is not None
    updates_payload = method in ("POST", "PUT") and _PAYLOAD_PATH_RE.match(path) is not None
    indexes = method == "PUT" and _INDEX_PATH_RE.match(path) is not None
    reads = method == "POST" and _READ_PATH_RE.match(path) is not None
    if not (fields or configures or updates_payload or indexes or reads):
        return body
    if not body.strip() and not (updates_payload or indexes):
        return body
    problem = body_values_problem(body)
    if problem is not None:
        logger.warning(
            "qdrant_proxy body_too_many_values",
            extra={"method": method, "path": path, "user_id": user_id, "body_bytes": len(body)},
        )
        raise HTTPException(413, too_large_detail(problem))
    try:
        data = json.loads(body)
    except RecursionError:
        raise _Refused(_NESTED_TOO_DEEPLY) from None
    except ValueError:
        # Not JSON, not UTF-8, or a number of more digits than int converts.
        data = None
    if not isinstance(data, dict):
        raise _Refused("The Qdrant request body must be a JSON object")
    if configures:
        creating = method == "PUT"
        _check_collection_shape(data, creating=creating)
        dropped = _sanitize_collection_options(data, creating=creating)
        if changed is not None:
            changed.extend(dropped)
        _keep_on_disk(data, creating=creating)
        if creating:
            data["strict_mode_config"] = dict(STRICT_MODE)
    elif updates_payload:
        data = _bounded_payload_update(data)
    elif indexes:
        data = _bounded_index(data)
    elif reads:
        _bound_read(data, by_id=_POINTS_PATH_RE.match(path) is not None)
    for field in fields:
        reference = data.get(field)
        if reference is None:
            # Absent or null: the request reads only its own collection.
            continue
        if not isinstance(reference, dict) or not _is_collection_name(reference.get("collection")):
            raise _Refused(
                "Qdrant request names a collection that cannot be scoped to your namespace"
            )
        reference["collection"] = _scope_collection(reference["collection"], user_id)
    return json.dumps(data, separators=(",", ":")).encode()


def _unscope_collection(scoped_name: str, user_id: str) -> str | None:
    """Strip the tenant namespace prefix, returning None if it doesn't belong to this user."""
    prefix = f"{_NAMESPACE_PREFIX}_{_user_namespace(user_id)}_"
    if scoped_name.startswith(prefix):
        return scoped_name[len(prefix) :]
    return None


def _rewrite_path(path: str, user_id: str) -> str:
    """Rewrite collection names in the URL path to scoped names."""
    m = _COLLECTION_RE.match(path)
    if m:
        original_name = m.group(1)
        rest = m.group(2) or ""
        return f"collections/{_scope_collection(original_name, user_id)}{rest}"
    # GET /collections (list) — no rewrite needed at path level;
    # response filtering handles tenant isolation.
    return path


class _UnexpectedAnswer(Exception):
    """A 2xx answer whose shape the proxy does not know; it holds no part of the body."""


def _read_answer(body: bytes) -> dict[str, Any]:
    """Qdrant's answer, a JSON object whose ``result`` is one too."""
    try:
        data = json.loads(body)
    except ValueError:
        raise _UnexpectedAnswer("not JSON") from None
    if not isinstance(data, dict) or not isinstance(data.get("result"), dict):
        raise _UnexpectedAnswer("no result object")
    return data


def _filter_collections_response(body: bytes, user_id: str) -> bytes:
    """For GET /collections, filter to only this user's collections and de-scope names.

    An answer it cannot read may name other tenants' collections: :class:`_UnexpectedAnswer`.
    """
    data = _read_answer(body)
    collections = data["result"].get("collections")
    if not isinstance(collections, list):
        raise _UnexpectedAnswer("no list of collections")

    filtered = []
    for col in collections:
        if not isinstance(col, dict) or not isinstance(col.get("name"), str):
            raise _UnexpectedAnswer("a collection without a name")
        unscoped = _unscope_collection(col["name"], user_id)
        if unscoped is not None:
            col["name"] = unscoped
            filtered.append(col)

    data["result"]["collections"] = filtered
    return json.dumps(data).encode()


def _unscope_collection_info(body: bytes, user_id: str) -> bytes:
    """For GET /collections/{name}, strip the namespace prefix from result.name, if it has one."""
    data = _read_answer(body)
    name = data["result"].get("name")
    if name:
        if not isinstance(name, str):
            raise _UnexpectedAnswer("a name that is not a string")
        unscoped = _unscope_collection(name, user_id)
        if unscoped:
            data["result"]["name"] = unscoped
            return json.dumps(data).encode()
    return body


def _endpoint_kind(normalized: str, method: str) -> str | None:
    """The kind of an allowlisted request, else None.

    One of ``read``, ``query``, ``write``, ``create`` and ``configure``: it
    decides the query parameters forwarded (:func:`_forwarded_query`).
    """
    for pattern, methods in _ALLOWED_ENDPOINTS:
        if pattern.match(normalized):
            return methods.get(method)
    return None


def _is_allowed(path: str, method: str | None = None) -> bool:
    """Check the normalized form of *path*, and *method* if given, against the endpoint allowlist."""
    normalized = _normalize_path(path)
    if normalized is None:
        return False
    if method is None:
        return any(pattern.match(normalized) for pattern, _ in _ALLOWED_ENDPOINTS)
    return _endpoint_kind(normalized, method) is not None


_TIMEOUT_RE = re.compile(r"^[0-9]{1,6}$")


def _forwarded_query(kind: str, params: Mapping[str, str]) -> str:
    """The query string Qdrant gets for a request of *kind*; the rest of the client's is dropped.

    A write always waits until Qdrant has applied it: with ``wait=false``, as
    with no ``wait`` at all, Qdrant acknowledges a write once it is logged, so
    a client could queue writes without holding an in-flight slot. A query or a
    change to a collection keeps its ``timeout``, held to
    :data:`_UPSTREAM_TIMEOUT_S`. A create does not: a distributed Qdrant answers
    a create it stopped waiting for with an error and may still apply it later,
    past the proxy's check of what the create made (:func:`_create_collection`),
    and the client is not to choose how soon Qdrant stops waiting.
    """
    if kind == "write":
        return "wait=true"
    timeout = params.get("timeout")
    if kind in ("query", "configure") and timeout and _TIMEOUT_RE.match(timeout):
        seconds = min(int(timeout), _UPSTREAM_TIMEOUT_S)
        if seconds > 0:
            return f"timeout={seconds}"
    return ""


def _key_only(headers: Mapping[str, str]) -> dict[str, str]:
    """The upstream headers of a request the proxy makes on its own, without a body."""
    return {key: value for key, value in headers.items() if key == "api-key"}


async def _upstream(
    client: Any,
    method: str,
    url: str,
    headers: Mapping[str, str],
    data: bytes | None = None,
) -> tuple[int, bytes, str]:
    """Make one request of the proxy's own to Qdrant."""
    return await client.request(
        method=method,
        url=url,
        data=data,
        headers=dict(headers),
        timeout=aiohttp.ClientTimeout(
            total=_UPSTREAM_TIMEOUT_S, connect=_UPSTREAM_CONNECT_TIMEOUT_S
        ),
        max_body_bytes=MAX_RESPONSE_BYTES,
    )


async def _owned_collections(
    client: Any, base_url: str, headers: Mapping[str, str], user_id: str
) -> set[str]:
    """The collections *user_id* keeps, as Qdrant names them. Fails closed (502) when unreadable."""
    status, body, _ = await _upstream(client, "GET", f"{base_url}/collections", _key_only(headers))
    if not 200 <= status < 300:
        raise HTTPException(502, "Qdrant backend unavailable")
    try:
        collections = json.loads(body)["result"]["collections"]
        names = {entry["name"] for entry in collections}
    except (ValueError, KeyError, TypeError):
        raise HTTPException(502, "Qdrant backend unavailable") from None
    return {
        name
        for name in names
        if isinstance(name, str) and _unscope_collection(name, user_id) is not None
    }


async def _collection_info(
    client: Any, base_url: str, headers: Mapping[str, str], scoped_name: str
) -> dict[str, Any] | None:
    """What Qdrant reports for one collection, or None for one it does not have. 502 when unreadable."""
    status, body, _ = await _upstream(
        client, "GET", _collection_url(base_url, scoped_name), _key_only(headers)
    )
    if status == 404:
        return None
    result = None
    if 200 <= status < 300:
        try:
            result = json.loads(body)["result"]
        except (ValueError, KeyError, TypeError):
            result = None
    if not isinstance(result, dict):
        raise HTTPException(502, "Qdrant backend unavailable")
    return result


def _loosened_limits(info: dict[str, Any]) -> dict[str, Any]:
    """The limits of :data:`STRICT_MODE` a collection does not hold, from what Qdrant reports.

    A limit holds when the collection has it at least as tight: the same
    switch, or a number no larger. An operator's tighter limit is kept.
    """
    config = info.get("config")
    held = config.get("strict_mode_config") if isinstance(config, dict) else None
    if not isinstance(held, dict):
        held = {}
    loosened: dict[str, Any] = {}
    for key, limit in STRICT_MODE.items():
        value = held.get(key)
        if isinstance(limit, bool):
            holds = value is limit
        else:
            holds = isinstance(value, int) and not isinstance(value, bool) and value <= limit
        if not holds:
            loosened[key] = limit
    return loosened


def _strict_mode_not_applied(scoped_name: str, request_id: str, outcome: str) -> HTTPException:
    """Log, and return the refusal for, a collection Qdrant did not bound."""
    logger.error(
        "qdrant_proxy strict_mode_not_applied",
        extra={"request_id": request_id, "collection": scoped_name},
    )
    return HTTPException(
        502,
        "Qdrant did not apply this proxy's storage limits (strict mode), so "
        f"{outcome}; its operator must upgrade Qdrant",
    )


def _remember_bounded(url: str) -> None:
    if len(_bounded_collections) >= _MAX_REMEMBERED:
        _bounded_collections.clear()
    _bounded_collections.add(url)


async def _ensure_strict_mode(
    client: Any, base_url: str, headers: Mapping[str, str], scoped_name: str, request_id: str
) -> None:
    """Make sure a collection holds :data:`STRICT_MODE` before a query or a write reaches it.

    A collection the proxy created holds it already; one created before the
    proxy set strict mode is given it here, on its first query or write
    through this process. Fails closed: when Qdrant does not apply it, the
    request is refused. A collection that does not exist is left for Qdrant
    to answer.
    """
    url = _collection_url(base_url, scoped_name)
    if url in _bounded_collections:
        return
    info = await _collection_info(client, base_url, headers, scoped_name)
    if info is None:
        return
    loosened = _loosened_limits(info)
    if loosened:
        await _upstream(
            client,
            "PATCH",
            url,
            {**_key_only(headers), "content-type": "application/json"},
            json.dumps({"strict_mode_config": loosened}).encode(),
        )
        info = await _collection_info(client, base_url, headers, scoped_name)
        if info is None:
            return
        if _loosened_limits(info):
            raise _strict_mode_not_applied(scoped_name, request_id, "the request was not forwarded")
        logger.info(
            "qdrant_proxy strict_mode_applied",
            extra={
                "request_id": request_id,
                "collection": scoped_name,
                "detail": ",".join(sorted(loosened)),
            },
        )
    _remember_bounded(url)


def _collection_limit_reached() -> HTTPException:
    return HTTPException(
        403,
        f"Collection limit reached: an account may keep at most {MAX_COLLECTIONS_PER_USER} "
        "collections. Delete one before creating another",
    )


#: What the proxy's own request to Qdrant raises when no answer comes back: the
#: connection failed, the answer was cut short or too large, or it did not come
#: within :data:`_UPSTREAM_TIMEOUT_S`.
_NO_ANSWER = (aiohttp.ClientError, TimeoutError)

#: Of :data:`_NO_ANSWER`, what is raised before the request reached Qdrant: no
#: connection was made, or none came free in time
#: (:data:`_UPSTREAM_CONNECT_TIMEOUT_S`), so Qdrant never took it -- but for
#: one case the proxy cannot tell apart. The HTTP client (aiohttp) sends a PUT
#: or a DELETE a second time, on another connection, when the one it sent it
#: on is closed, or fails, before the answer; if that second connection is
#: not made, one of these is raised, although the first attempt may have
#: reached Qdrant. That takes Qdrant dropping a connection in the middle of a
#: request and then taking no new one, as it may while it restarts, which no
#: tenant can bring about.
_NOT_SENT = (aiohttp.ClientConnectorError, aiohttp.ConnectionTimeoutError)


def _removing(user_id: str, url: str) -> bool:
    """Whether the proxy removed *url* for *user_id* and Qdrant has not confirmed it yet."""
    return url in _unconfirmed_removals.get(user_id, ())


def _forget_removals(user_id: str, url: str) -> None:
    """Forget *user_id*'s unconfirmed removals of *url*, and of the payload indexes under it.

    For when Qdrant has confirmed a later request for the same name, which it
    applied after them; a collection takes its indexes with it.
    """
    pending = _unconfirmed_removals.get(user_id)
    if not pending:
        return
    prefix = f"{url}/index/"
    pending.difference_update(
        [entry for entry in pending if entry == url or entry.startswith(prefix)]
    )
    if not pending:
        del _unconfirmed_removals[user_id]


def _note_removal(user_id: str, url: str, removed: bool | None) -> None:
    """Remember a removal of *url* Qdrant may still apply (*removed* None); forget one it confirmed.

    A removal Qdrant refused or never got changes nothing: it will not be
    applied, and an earlier one that may still be is still remembered.
    """
    if removed is None:
        _unconfirmed_removals.setdefault(user_id, set()).add(url)
    elif removed:
        _forget_removals(user_id, url)


def _refuse_past_unconfirmed_removals(user_id: str, request_id: str) -> None:
    """Refuse a create of a new name for an account with too many unconfirmed removals.

    Bounds what :data:`_unconfirmed_removals` keeps for one account. The
    account may still create the names being removed: a create of one that
    Qdrant confirms, or the removal the proxy sends after one it does not, is
    what lets the process forget it (for an index, so is one of its
    collection). Neither waiting nor a delete the account sends does.
    """
    count = len(_unconfirmed_removals.get(user_id, ()))
    if count < MAX_UNCONFIRMED_REMOVALS_PER_USER:
        return
    logger.warning(
        "qdrant_proxy unconfirmed_removal_limit",
        extra={"request_id": request_id, "user_id": user_id, "detail": str(count)},
    )
    raise HTTPException(
        503,
        f"Qdrant has yet to confirm the removal of {count} of this account's collections or "
        "payload indexes. Until it confirms one, this gateway process takes no new name for "
        "the account. Waiting does not lead to that, nor does deleting them; creating one of "
        "them again can",
    )


async def _remove(client: Any, url: str, headers: Mapping[str, str]) -> tuple[bool | None, int]:
    """Send the proxy's own DELETE of *url*: whether Qdrant removed what it names, and the status.

    True for a 2xx, or a 404: nothing is there. False when Qdrant refused the
    delete (another 4xx) or, as far as the proxy can tell, never got it: no
    connection was made, or none came free in time (:data:`_NOT_SENT`, which
    says when an earlier attempt may have reached Qdrant all the same). None
    when it may still be applied: Qdrant took it and did not answer in time,
    or answered with a 5xx -- a distributed Qdrant answers a delete whose
    commit it stopped waiting for with a 500, and applies it all the same. The
    status is 0 for no answer.
    """
    try:
        status, _, _ = await _upstream(client, "DELETE", url, _key_only(headers))
    except _NOT_SENT:
        return False, 0
    except _NO_ANSWER:
        return None, 0
    if 200 <= status < 300 or status == 404:
        return True, status
    return (None if status >= 500 else False), status


async def _delete_collection(
    client: Any,
    base_url: str,
    headers: Mapping[str, str],
    scoped_name: str,
    user_id: str,
    request_id: str,
) -> None:
    """Delete a collection the proxy created and cannot keep; log it unless Qdrant confirms it.

    A delete Qdrant refused, or never got, leaves the collection there:
    ``collection_not_removed``. One it did not answer in time, or answered
    with a 5xx, may still be applied: ``unconfirmed_delete``, and the process
    remembers it (:data:`_unconfirmed_removals`).
    """
    url = _collection_url(base_url, scoped_name)
    removed, status = await _remove(client, url, headers)
    _note_removal(user_id, url, removed)
    if removed:
        return
    extra = {"request_id": request_id, "collection": scoped_name, "upstream_status": status}
    if removed is None:
        logger.warning("qdrant_proxy unconfirmed_delete", extra=extra)
    else:
        logger.error("qdrant_proxy collection_not_removed", extra=extra)


async def _why_not_kept(
    client: Any,
    base_url: str,
    headers: Mapping[str, str],
    scoped_name: str,
    user_id: str,
    request_id: str,
    info: dict[str, Any] | None,
) -> HTTPException | None:
    """Why the collection a create made cannot be kept, or None when it can.

    *info* is what Qdrant reports for the collection: it must hold
    :data:`STRICT_MODE`, and the account must be within its share with the
    collection counted.
    """
    if info is None or _loosened_limits(info):
        return _strict_mode_not_applied(scoped_name, request_id, "the collection was not created")
    owned = await _owned_collections(client, base_url, headers, user_id)
    if len(owned) > MAX_COLLECTIONS_PER_USER:
        logger.warning(
            "qdrant_proxy collection_over_limit",
            extra={"request_id": request_id, "collection": scoped_name},
        )
        return _collection_limit_reached()
    return None


async def _check_unconfirmed_create(
    client: Any,
    base_url: str,
    headers: Mapping[str, str],
    scoped_name: str,
    user_id: str,
    request_id: str,
    *,
    removing: bool,
) -> None:
    """Keep or delete what a create Qdrant neither confirmed nor refused may have made.

    A collection that is there is checked as after a confirmed create
    (:func:`_why_not_kept`), and kept if it can be. Any other is deleted: one
    that cannot be kept or cannot be checked, and one that is not there yet,
    as Qdrant may still be applying its create. Qdrant applies the delete
    after that create -- one node takes a create and a delete of a collection
    in turn, and a cluster commits them in the order they were proposed -- so
    a create it applies late is not left unchecked and uncounted.

    When the proxy was still *removing* the name (:data:`_unconfirmed_removals`),
    what a read finds there may be what Qdrant is about to delete, with this
    create applied after it: the collection is deleted again, unread. What was
    done is logged.
    """
    outcome = "kept"
    try:
        if removing:
            outcome = "deleted: still being deleted"
        else:
            info = await _collection_info(client, base_url, headers, scoped_name)
            if info is None:
                outcome = "deleted: not there yet"
            else:
                refusal = await _why_not_kept(
                    client, base_url, headers, scoped_name, user_id, request_id, info
                )
                if refusal is not None:
                    outcome = "deleted: cannot be kept"
    except (HTTPException, *_NO_ANSWER):
        # Qdrant cannot be read: what it may have made is not kept unchecked.
        outcome = "deleted: cannot be read"
    logger.info(
        "qdrant_proxy unconfirmed_create",
        extra={"request_id": request_id, "collection": scoped_name, "outcome": outcome},
    )
    if outcome == "kept":
        _remember_bounded(_collection_url(base_url, scoped_name))
    else:
        await _delete_collection(client, base_url, headers, scoped_name, user_id, request_id)


async def _create_collection(
    client: Any,
    base_url: str,
    headers: Mapping[str, str],
    scoped_name: str,
    user_id: str,
    request_id: str,
    send: Callable[[], Awaitable[tuple[int, bytes, str]]],
) -> tuple[int, bytes, str]:
    """Create *scoped_name* with *send*, within *user_id*'s share and bounded by strict mode.

    One create at a time per account in this process: the count read before
    it is the count it changes. A name the account keeps already is let past
    a full share, for Qdrant to answer that it exists. A name this process is
    still deleting (:data:`_unconfirmed_removals`) is not one the account
    keeps: Qdrant may apply this create after that delete. It is counted as a
    new one, and refused at a full share; a new name is also refused while the
    account has :data:`MAX_UNCONFIRMED_REMOVALS_PER_USER` such deletes.

    Only a 4xx says Qdrant made nothing, and it is answered as it is. Any other
    answer, or none, may come with the collection made: a distributed Qdrant
    answers a create it stopped waiting for with an error, and may still apply
    it. Whenever this request may have made the collection -- after a 2xx, and
    after an error or no answer for a name the account did not keep -- the
    proxy reads back its strict mode and counts the account's collections
    again, for creates racing in another process and for a delete racing this
    create of a name the account had. A collection that cannot be kept --
    Qdrant did not bound it, or the account went past its share -- is deleted
    again, as is one whose create was cut short before it was checked. After a
    2xx the request is then refused; after an error the client gets that
    error, or a 502 for no answer, whatever the check found. A create that
    never reached Qdrant (no connection was made, or none came free in time)
    made nothing, and is not checked. The proxy cannot tell it from a create
    the HTTP client tried twice: the first attempt reached Qdrant, which
    closed the connection before answering, and the second found no
    connection (:data:`_NOT_SENT`). Such a create, which may have been
    applied, is not checked either.

    After an error, a collection that is not there yet is deleted as well, and
    so is one of a name the process was still deleting, whether there or not
    (:func:`_check_unconfirmed_create`): Qdrant may still be applying the
    create, and applies the delete after it. A 2xx says Qdrant applied the
    create, and so every delete of the name sent before it: the process
    forgets them. A delete Qdrant refuses or never gets leaves such a create to
    be applied unchecked and uncounted, which can take the account past its
    share while Qdrant is slow (``collection_not_removed``); one it does not
    answer in time, or answers with a 5xx, leaves it only if Qdrant never
    applies it (``unconfirmed_delete``). Both are logged
    (:func:`_delete_collection`).

    After an error for a name the account keeps, nothing is checked: a read
    cannot tell the collection the account had, points and all, from one this
    create made after a delete of it, and only the latter may be deleted. A
    delete of that name racing the create (an account's deletes do not take
    its lock) can thus let it make a new collection unchecked; it was sent
    with the proxy's strict mode, and takes the place of one the account had.
    Another gateway process does not know of this process's unconfirmed
    deletes: a create there of a name deleted here is taken for one the
    account keeps, and if Qdrant applies it after the delete, it makes the
    collection again, unchecked and uncounted.
    """
    url = _collection_url(base_url, scoped_name)
    async with _account_lock(user_id):
        owned = await _owned_collections(client, base_url, headers, user_id)
        removing = _removing(user_id, url)
        existed = scoped_name in owned and not removing
        if not existed:
            if len(owned - {scoped_name}) >= MAX_COLLECTIONS_PER_USER:
                raise _collection_limit_reached()
            if not removing:
                _refuse_past_unconfirmed_removals(user_id, request_id)
        # Whether this request may have made the collection: until Qdrant
        # says that it did (2xx) or that it did not (4xx), a create of a name
        # the account did not keep may have.
        made = not existed
        try:
            try:
                status, body, content_type = await send()
            except _NOT_SENT:
                # Never reached Qdrant: nothing was made.
                made = False
                raise
            except _NO_ANSWER:
                # No answer is no refusal: kept or deleted there, not again below.
                if made:
                    await _check_unconfirmed_create(
                        client,
                        base_url,
                        headers,
                        scoped_name,
                        user_id,
                        request_id,
                        removing=removing,
                    )
                    made = False
                raise
            if 400 <= status < 500:
                # Refused: nothing was made.
                return status, body, content_type
            if not 200 <= status < 300:
                # Neither made nor refused, as far as the answer says.
                if made:
                    await _check_unconfirmed_create(
                        client,
                        base_url,
                        headers,
                        scoped_name,
                        user_id,
                        request_id,
                        removing=removing,
                    )
                return status, body, content_type
            made = True
            # Applied, and so is every delete of the name sent before it.
            _forget_removals(user_id, url)
            info = await _collection_info(client, base_url, headers, scoped_name)
            refusal = await _why_not_kept(
                client, base_url, headers, scoped_name, user_id, request_id, info
            )
            if refusal is not None:
                raise refusal
        except BaseException:
            # Cancelled too, even while Qdrant makes it: a collection that was
            # not checked is not kept. The request's deadline (TimeoutMiddleware)
            # cancels every await left in the request, so the delete is shielded
            # from it; its own timeout bounds it. A collection this request did
            # not make is left alone.
            if made:
                with anyio.CancelScope(shield=True):
                    await _delete_collection(
                        client, base_url, headers, scoped_name, user_id, request_id
                    )
            raise
        _remember_bounded(url)
        return status, body, content_type


def _index_limit_reached() -> HTTPException:
    return HTTPException(
        403,
        f"Payload index limit reached: a collection may have at most {MAX_PAYLOAD_INDEXES} "
        "payload indexes",
    )


async def _payload_indexes(
    client: Any, base_url: str, headers: Mapping[str, str], scoped_name: str
) -> set[str] | None:
    """The fields Qdrant reports one collection's payload indexes for, or None for no collection.

    502 when unreadable, as when Qdrant reports them as anything but an object.
    """
    info = await _collection_info(client, base_url, headers, scoped_name)
    if info is None:
        return None
    schema = info.get("payload_schema", {})
    if not isinstance(schema, dict):
        raise HTTPException(502, "Qdrant backend unavailable")
    return set(schema)


def _past_index_limit(
    indexed: set[str], field_name: str, scoped_name: str, request_id: str
) -> bool:
    """Whether *indexed* and *field_name* are past a collection's share of indexes; logged."""
    if len(indexed | {field_name}) <= MAX_PAYLOAD_INDEXES:
        return False
    logger.warning(
        "qdrant_proxy payload_index_over_limit",
        extra={"request_id": request_id, "collection": scoped_name, "detail": field_name},
    )
    return True


async def _drop_index(
    client: Any,
    base_url: str,
    headers: Mapping[str, str],
    scoped_name: str,
    field_name: str,
    user_id: str,
    request_id: str,
) -> None:
    """Drop a payload index the proxy created and cannot keep; log it unless Qdrant confirms it.

    As for a collection (:func:`_delete_collection`): a drop Qdrant refused, or
    never got, leaves the index there (``payload_index_not_removed``); one it
    did not answer in time, or answered with a 5xx, may still be applied
    (``unconfirmed_index_drop``), and the process remembers it
    (:data:`_unconfirmed_removals`).
    """
    url = _index_url(base_url, scoped_name, field_name)
    removed, status = await _remove(client, url, headers)
    _note_removal(user_id, url, removed)
    if removed:
        return
    extra = {
        "request_id": request_id,
        "collection": scoped_name,
        "detail": field_name,
        "upstream_status": status,
    }
    if removed is None:
        logger.warning("qdrant_proxy unconfirmed_index_drop", extra=extra)
    else:
        logger.error("qdrant_proxy payload_index_not_removed", extra=extra)


async def _check_unconfirmed_index(
    client: Any,
    base_url: str,
    headers: Mapping[str, str],
    scoped_name: str,
    field_name: str,
    user_id: str,
    request_id: str,
    *,
    removing: bool,
) -> None:
    """Keep or drop the index a create Qdrant neither confirmed nor refused may have made.

    As for a collection (:func:`_check_unconfirmed_create`): an index that is
    there is kept if the collection is within its share with it. Any other is
    dropped: one past the share or that cannot be checked, one that is not
    there yet, as Qdrant may still be applying its create, and, unread, one
    the proxy was still *removing*. Qdrant applies the drop after that create
    -- a cluster commits index changes in the order they were proposed -- so a
    create it applies late is not left unchecked and uncounted. What was done
    is logged.
    """
    outcome = "kept"
    try:
        if removing:
            outcome = "dropped: still being dropped"
        else:
            indexed = await _payload_indexes(client, base_url, headers, scoped_name)
            if indexed is None or field_name not in indexed:
                outcome = "dropped: not there yet"
            elif _past_index_limit(indexed, field_name, scoped_name, request_id):
                outcome = "dropped: past the limit"
    except (HTTPException, *_NO_ANSWER):
        # Qdrant cannot be read: what it may have made is not kept unchecked.
        outcome = "dropped: cannot be read"
    logger.info(
        "qdrant_proxy unconfirmed_index",
        extra={
            "request_id": request_id,
            "collection": scoped_name,
            "detail": field_name,
            "outcome": outcome,
        },
    )
    if outcome != "kept":
        await _drop_index(client, base_url, headers, scoped_name, field_name, user_id, request_id)


async def _create_payload_index(
    client: Any,
    base_url: str,
    headers: Mapping[str, str],
    scoped_name: str,
    field_name: str,
    user_id: str,
    request_id: str,
    send: Callable[[], Awaitable[tuple[int, bytes, str]]],
) -> tuple[int, bytes, str]:
    """Index *field_name* of *scoped_name* with *send*, within the collection's share of indexes.

    One index create at a time per account in this process: the count read
    before it is the count it changes. A field indexed already is let past a
    full share, for Qdrant to answer, as is a collection that does not exist. A
    field whose index this process is still dropping
    (:data:`_unconfirmed_removals`) is taken for one with no index, as for a
    collection (:func:`_create_collection`).

    As for a collection, only a 4xx says Qdrant made nothing, and it is
    answered as it is. A distributed Qdrant creates an index through
    consensus, and may answer one whose commit it stopped waiting for with an
    error and apply it later; an answer can also come too late. So whenever
    this request may have made the index -- after any other answer, or none,
    for a field that had no index, or one the process was still dropping --
    the index is checked, for creates racing in another process and for those
    Qdrant applies late. After a 2xx, the collection's indexes are read back,
    and an index past the share is dropped again and the request refused.
    After an error, or no answer, the index is kept or dropped
    (:func:`_check_unconfirmed_index`): read back, it is dropped when the
    collection is past its share or when it is not there yet, and one of a
    field the process was still dropping is dropped unread; the client gets
    Qdrant's error, or a 502 for no answer. An index that cannot be read back,
    or whose create was cut short before it was checked, is dropped as well.
    A create that never reached Qdrant made nothing, and is not checked; nor,
    as for a collection, is one whose first attempt reached Qdrant and whose
    second found no connection (:data:`_NOT_SENT`).

    A create for a field indexed already is forwarded and not read back: the
    field is counted already, and a read cannot tell the index it had from
    one this create makes after a drop of it, which takes its place. Another
    gateway process does not know of this process's unconfirmed drops, and
    takes a create there of a field dropped here for one indexed already: if
    Qdrant applies it after the drop, it makes the index again, unchecked and
    uncounted.
    """
    url = _index_url(base_url, scoped_name, field_name)
    async with _account_lock(user_id):
        indexed = await _payload_indexes(client, base_url, headers, scoped_name)
        removing = _removing(user_id, url)
        existed = indexed is not None and field_name in indexed and not removing
        if not existed:
            if indexed is not None and len(indexed - {field_name}) >= MAX_PAYLOAD_INDEXES:
                raise _index_limit_reached()
            if not removing:
                _refuse_past_unconfirmed_removals(user_id, request_id)
        # Whether this request may have made the index: until Qdrant says
        # that it did (2xx) or that it did not (4xx), a create for a field
        # that had no index may have.
        made = not existed
        try:
            try:
                status, body, content_type = await send()
            except _NOT_SENT:
                # Never reached Qdrant: nothing was made.
                made = False
                raise
            except _NO_ANSWER:
                # No answer is no refusal: kept or dropped there, not again below.
                if made:
                    await _check_unconfirmed_index(
                        client,
                        base_url,
                        headers,
                        scoped_name,
                        field_name,
                        user_id,
                        request_id,
                        removing=removing,
                    )
                    made = False
                raise
            if 400 <= status < 500:
                # Refused: nothing was made.
                return status, body, content_type
            if not 200 <= status < 300:
                # Neither made nor refused, as far as the answer says.
                if made:
                    await _check_unconfirmed_index(
                        client,
                        base_url,
                        headers,
                        scoped_name,
                        field_name,
                        user_id,
                        request_id,
                        removing=removing,
                    )
                return status, body, content_type
            if made:
                # Applied, and so is every drop of the index sent before it.
                _forget_removals(user_id, url)
                indexed = await _payload_indexes(client, base_url, headers, scoped_name)
                # A collection gone since takes its indexes with it.
                if indexed is not None and _past_index_limit(
                    indexed, field_name, scoped_name, request_id
                ):
                    raise _index_limit_reached()
        except BaseException:
            # Past the share, unreadable, or cancelled, even while Qdrant
            # makes it: an index that cannot be kept, or was not checked, is
            # not kept. The drop is shielded from the request's deadline, as
            # a collection's delete is (:func:`_create_collection`).
            if made:
                with anyio.CancelScope(shield=True):
                    await _drop_index(
                        client, base_url, headers, scoped_name, field_name, user_id, request_id
                    )
            raise
        return status, body, content_type


def _held_to_strict_mode(normalized: str, method: str) -> bool:
    """Whether strict mode bounds a request: a query of points, an upsert or a payload update.

    Strict mode limits what a query may ask for (how many results, how exact a
    search) and what a write may add. Deleting points or the collection, and
    reading or changing its settings, are not held to it, so a collection
    Qdrant cannot bound can still be emptied.
    """
    if _endpoint_kind(normalized, method) == "query":
        return True
    if method == "PUT" and _POINTS_PATH_RE.match(normalized):
        return True
    return method in ("POST", "PUT") and _PAYLOAD_PATH_RE.match(normalized) is not None


@router.api_route(
    "/v1/qdrant/{path:path}",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
)
async def qdrant_proxy(
    path: str,
    request: Request,
    user_ctx: dict = Depends(_verify_qdrant_user),
) -> Response:
    """Proxy requests to the shared Qdrant instance."""
    request_id = getattr(request.state, "request_id", "")

    # Reject anonymous users even when auth is globally disabled
    if not user_ctx.get("authenticated"):
        logger.warning(
            "qdrant_proxy auth_rejected",
            extra={"request_id": request_id, "method": request.method, "path": path},
        )
        raise HTTPException(401, "Authentication required for Qdrant proxy")

    user_id: str = user_ctx["user_id"]

    # One normalized path is checked, rewritten, forwarded and used to filter
    # the response, so the allowlist and the tenant scoping see the same thing.
    normalized = _normalize_path(path)

    # Endpoint allowlist, by path and method
    if normalized is None or not _is_allowed(normalized, request.method):
        logger.warning(
            "qdrant_proxy endpoint_blocked",
            extra={
                "request_id": request_id,
                "method": request.method,
                "path": path,
                "user_id": user_id,
            },
        )
        raise HTTPException(403, f"Qdrant endpoint not allowed: {request.method} /{path}")

    # Held from before the body is read until the response is built.
    with _inflight_slot(user_id):
        return await _forward(request, path, normalized, user_id, request_id)


async def _forward(
    request: Request, path: str, normalized: str, user_id: str, request_id: str
) -> Response:
    """Forward one allowed request for *user_id* and answer with Qdrant's response."""
    settings = get_settings()
    method = request.method

    # Rewrite collection names for tenant isolation
    rewritten_path = _rewrite_path(normalized, user_id)
    collection = _COLLECTION_RE.match(normalized)
    scoped_name = _scope_collection(collection.group(1), user_id) if collection else ""

    # Build the upstream URL with the query parameters Qdrant may have
    base_url = settings.qdrant_base_url.rstrip("/")
    upstream_url = f"{base_url}/{_quoted(rewritten_path)}"
    query = _forwarded_query(_endpoint_kind(normalized, method) or "", request.query_params)
    if query:
        upstream_url = f"{upstream_url}?{query}"

    body = await request.body()
    body_bytes = len(body)
    changed_options: list[str] = []
    try:
        scoped_body = _scope_body(body, normalized, user_id, method=method, changed=changed_options)
    except _Refused as refusal:
        logger.warning(
            "qdrant_proxy body_blocked",
            extra={
                "request_id": request_id,
                "method": method,
                "path": path,
                "user_id": user_id,
                "detail": str(refusal),
            },
        )
        raise HTTPException(403, str(refusal)) from None
    if changed_options:
        logger.info(
            "qdrant_proxy collection_options_bounded",
            extra={
                "request_id": request_id,
                "method": method,
                "path": path,
                "user_id": user_id,
                "detail": ",".join(changed_options),
            },
        )
    headers: dict[str, str] = {}
    if settings.qdrant_api_key:
        headers["api-key"] = settings.qdrant_api_key
    content_type = request.headers.get("content-type")
    if content_type:
        headers["content-type"] = content_type

    start = time.perf_counter()
    try:
        client = AsyncHTTPClient.shared()

        async def send() -> tuple[int, bytes, str]:
            return await _upstream(client, method, upstream_url, headers, scoped_body or None)

        if method == "PUT" and _COLLECTION_PATH_RE.match(normalized):
            status, resp_body, resp_content_type = await _create_collection(
                client, base_url, headers, scoped_name, user_id, request_id, send
            )
        elif method == "PUT" and _INDEX_PATH_RE.match(normalized):
            field_name = json.loads(scoped_body)["field_name"]
            status, resp_body, resp_content_type = await _create_payload_index(
                client, base_url, headers, scoped_name, field_name, user_id, request_id, send
            )
        else:
            if _held_to_strict_mode(normalized, method):
                await _ensure_strict_mode(client, base_url, headers, scoped_name, request_id)
            status, resp_body, resp_content_type = await send()
        if method == "DELETE" and collection and 200 <= status < 300:
            _bounded_collections.discard(_collection_url(base_url, scoped_name))

        latency_ms = int((time.perf_counter() - start) * 1000)
        log_extra = {
            "request_id": request_id,
            "method": method,
            "path": path,
            "rewritten_path": rewritten_path,
            "body_bytes": body_bytes,
            "upstream_status": status,
            "latency_ms": latency_ms,
            "user_id": user_id,
        }
        if status >= 400:
            # This proxy relays the upstream status verbatim, so an upstream 401
            # (Qdrant refusing the server-side ``QDRANT_API_KEY``) is otherwise
            # indistinguishable to RequestLogMiddleware and the failed-request
            # rule from the 401 this route raises itself for an anonymous caller
            # — the former is a gateway-credential outage, the latter routine
            # churn. Publishing attribution is what separates them.
            req_ctx.publish_upstream_provider(_QDRANT_PROVIDER)
            logger.warning("qdrant_proxy upstream_error", extra=log_extra)
        else:
            logger.info("qdrant_proxy ok", extra=log_extra)

        # Tenant isolation: rewrite collection names in responses
        if 200 <= status < 300:
            if normalized == "collections" and method == "GET":
                resp_body = _filter_collections_response(resp_body, user_id)
            elif _COLLECTION_RE.match(normalized) and method == "GET":
                resp_body = _unscope_collection_info(resp_body, user_id)

        return Response(
            content=resp_body,
            status_code=status,
            media_type=resp_content_type,
        )
    except UpstreamPayloadTooLarge as exc:
        logger.warning(
            "qdrant_proxy response_too_large",
            extra={
                "request_id": request_id,
                "method": method,
                "path": path,
                "user_id": user_id,
                "limit": MAX_RESPONSE_BYTES,
            },
        )
        raise HTTPException(
            502,
            f"Qdrant response exceeds the proxy's {MAX_RESPONSE_BYTES // _MIB} MiB "
            "limit; ask for fewer points, or leave out their vectors",
        ) from exc
    except _UnexpectedAnswer as exc:
        logger.error(
            "qdrant_proxy unexpected_response",
            extra={
                "request_id": request_id,
                "method": method,
                "path": path,
                "user_id": user_id,
                "detail": str(exc),
            },
        )
        raise HTTPException(502, "Qdrant backend unavailable") from None
    except (aiohttp.ClientError, TimeoutError) as exc:
        latency_ms = int((time.perf_counter() - start) * 1000)
        logger.error(
            "qdrant_proxy upstream_unreachable",
            extra={
                "request_id": request_id,
                "method": method,
                "path": path,
                "rewritten_path": rewritten_path,
                "body_bytes": body_bytes,
                "latency_ms": latency_ms,
                "user_id": user_id,
                "error": str(exc),
            },
        )
        raise HTTPException(502, "Qdrant backend unavailable") from exc
