# Docs RAG Assistant

The docs assistant lets your users ask questions about your deployment and get
answers drawn from its public user docs, using retrieval-augmented generation
(RAG). Read on if you run a gateway and want to switch the assistant on, keep
its index current, or offer the docs to MCP clients. It's an early feature with
known [limitations](#limitations).

The assistant needs three things: the docs as Markdown, an index built from
them, and an API key to call the gateway with. Until it has all three it
answers `503`. A checkout without a distribution has none of them.

## How it works

`/v1/rag/chat` searches the index in-process, then calls the gateway's own
public API, as a user, for the model work:

```text
   POST /v1/rag/chat  (JWT-gated)
     1. embed query   ── HTTP ─►  POST {RAG_API_BASE_URL}/embeddings  (RAG_EMBED_MODEL)
     2. cosine top-k over the JSON vector index             (in-process)
     3. build grounded prompt with citations                (in-process)
     4. generate      ── HTTP ─►  POST {RAG_API_BASE_URL}/chat/completions (RAG_CHAT_MODEL)
     → SSE: sources event, then the proxied OpenAI chunks, then [DONE]
```

Both calls present `RAG_API_KEY`, so they go through the normal
`/v1/embeddings` and `/v1/chat/completions` handlers. They're logged and count
toward cost, quota and concurrency like any other request; calling the router
in-process would skip those checks. Log rows carry
`metadata.user_agent = "doc_assistant"`.

### Who pays for a question

Both calls also carry `X-On-Behalf-Of: <user id>`, so the signed-in user is
charged and their daily and monthly quotas apply. An upstream `429` is passed
through, and may mean the user's daily quota is spent. Which daily quota
applies:

- An account with no live API key is held to the quota it records, the one its
  next key would take.
- Only an account with no daily quota recorded and no keys at all, revoked ones
  included, gets its role's default daily quota.

### Why the key alone can't act for anyone

`RAG_API_KEY` on its own acts for no one. Each call also carries
`X-On-Behalf-Of-Assertion`, which the gateway signs for that user, that route
and the model the body names, with a key derived from `API_KEY_SECRET`. The
assertion lasts a minute.

The gateway honors `X-On-Behalf-Of` only on `POST /v1/embeddings` and
`POST /v1/chat/completions`, only from `RAG_API_KEY`, and only with an
assertion that holds. Otherwise:

- Without a valid assertion, or for a user who is no longer active, the
  request is refused with `403`.
- The other routes that serve a request made with an API key, `/v1/rag/mcp`
  among them, refuse the header with `400`.
- Another key's header is ignored.

A request made on a user's behalf runs with the lower of two roles: the
user's, and that of the `RAG_API_KEY` account. It never runs as an
administrator, so it reaches no model that account can't. Its `X-Route-Pin` is
ignored, and its `X-Probe` marker is never honored, so it's always logged. The
key's own model allowlist and budgets don't apply to it; the user's quotas,
tags and organization do.

### Where the docs and the index live

The corpus is the active distribution overlay's
`<overlay>/content/docs/docs/source/*.md`, the Markdown that builds its public
doc site. The index is a JSON file searched with pure-Python cosine
similarity, by default `<overlay>/content/rag/docs_index.json`.
`RAG_CORPUS_DIR` and `RAG_INDEX_PATH` override these paths; without an
overlay, you must set them.

## Setting it up

1. Set `RAG_API_KEY` to the API key of an account kept for the assistant, and
   `RAG_API_BASE_URL` to the gateway's own address. Both are on the admin
   console's **Settings** tab, under **Setup** → **Integrations**.
   - The default `RAG_API_BASE_URL`, `http://localhost:8080/v1`, is the
     Compose backend's port. If your backend listens elsewhere, every RAG
     request fails until you set it.
   - A service account (Admin → Users) suits the key: it can't sign in, and
     its key is shown only once.
   - The account's role must reach `RAG_CHAT_MODEL` and the index's embedding
     model, because a request made for a signed-in user runs with no higher
     role than this account's.
2. Build the index with a real embedding model, through a gateway:

   ```bash
   RAG_CORPUS_DIR=path/to/docs RAG_GATEWAY_API_KEY=hyi-xxx make rag-ingest
   ```

   `RAG_GATEWAY_BASE_URL` chooses the gateway. It defaults to
   `http://localhost:8080/v1`, your own, because embedding is billable work.
   The key must be a user API key on that gateway. If the `DB_*` settings in
   `.env` reach the gateway's database, stored settings win over the command
   line; if not, the tool warns and uses the environment (with
   `DB_ENABLED=false` it doesn't try).
3. Make the JSON file readable at `RAG_INDEX_PATH`. Compose mounts the overlay
   into the backend, so replacing the file under the overlay's `content/rag/`
   is enough: each process reloads the index when the file's modification time
   changes.
4. Check `GET /v1/rag/status`.

Queries are embedded with the embedder recorded in the index. If the query
vector's dimension doesn't match the index, the endpoint fails with `502`, so
rebuild the index whenever you change embedders. For development and CI
without a gateway, `RAG_EMBEDDER=hash make rag-ingest` builds an offline index
with weak retrieval.

To check whether the committed index still matches the corpus, without
embedding anything or calling a gateway, run:

```bash
PYTHONPATH=apps/backend uv run python -m serving.rag.ingest --check
```

It exits `0` when the index is current, `1` when it has drifted and `2` when it
can't tell.

## Endpoints

Both endpoints authenticate with the dashboard JWT (`get_current_user`), so the
Next.js chat page calls them with the session token it already holds.

- `GET /v1/rag/status` returns `index_loaded`, `num_chunks`, `embed_model`,
  `embedder_mode` and `chat_model`.
- `POST /v1/rag/chat` takes `{ messages, top_k?, stream? }` (`top_k` 1–20).
  The model is `RAG_CHAT_MODEL`, fixed on the server, so the endpoint can't
  reach role-gated models. Streaming (the default) sends a
  `{"type":"sources", ...}` event, the OpenAI-format chunks, then `[DONE]`;
  non-streaming returns `{ answer, sources, model }`. If the embedding or
  generation backend is unavailable, it answers `503`.
- A chat body is at most 1 MiB (`413` beyond) and holds at most 50 messages of
  at most 32,000 characters each (`422` beyond). Every message is decoded and
  checked, but only the question (the last user message) and the six messages
  before it reach the prompt; the chat page sends no more.
- As on the inference routes, a caller may have at most four bodies being read
  at once; another is answered `429`.

## MCP server

`POST /v1/rag/mcp` serves the same index to MCP clients such as Claude Code,
Cursor or Codex. It uses the streamable HTTP transport of the MCP Python SDK:
stateless, one JSON response per message, no session. `GET` answers `405`.
Callers authenticate with an API key, so a client adds it with an
`Authorization: Bearer <key>` header:

```bash
claude mcp add --transport http docs https://<gateway>/v1/rag/mcp --header "Authorization: Bearer hyi-xxx"
```

The server offers three read-only tools:

- `list_docs` lists every page in the index, by file name and first heading.
- `search_docs` takes `query` and `limit` (1–20, default `RAG_TOP_K`) and
  returns the closest chunks with their page and section. It's the retrieval
  step of `/v1/rag/chat` without the generation, since the client is a model
  already. The query is embedded on the caller's behalf, so the embedding is
  logged and billed to their account; it still needs `RAG_API_KEY`.
- `read_doc` returns one page as Markdown, read from `RAG_CORPUS_DIR`. Only
  pages the index names can be read.

A failed search (quota spent, embedding service down) comes back as a tool
error the model can read. `features.rag: false` turns the server off along
with the other endpoints.

A message is at most 1 MiB, and counts toward the four bodies a caller may have
being read at once, as a chat body does.

With `USER_AUTH_ENABLED` off there's no caller to name, so searches embed on
the `RAG_API_KEY` account, as `/v1/rag/chat` does. Anyone who can reach such a
gateway can spend that account's embeddings. That includes a browser page aimed
at an internal-only deployment, because the server doesn't check the `Host` or
`Origin` header.

## Turning it off

Set `features.rag: false` in the `SITE_CONFIGURATION` setting to turn the
endpoints off for everyone, admins included: they answer `403` before reading
the index or calling a model. `true`, `null` or no value keeps them on. The
other model APIs aren't affected.

If the site configuration is invalid, the endpoints answer `503`; see
[Distribution customization](distribution-customization.md#activating-a-manifest).

## Configuration

Only `RAG_API_KEY` is required. Each of these is a
[stored setting](configuration.md#settings-stored-in-the-database) under
**Integrations**.

| Setting | Default | Purpose |
|---|---|---|
| `RAG_API_KEY` | _(unset)_ | API key the assistant calls the gateway with, of an account kept for it |
| `RAG_API_BASE_URL` | `http://localhost:8080/v1` | Gateway the assistant calls |
| `RAG_INDEX_PATH` | the overlay's `content/rag/docs_index.json` | Vector index |
| `RAG_CORPUS_DIR` | the overlay's `content/docs/docs/source` | Markdown corpus |
| `RAG_EMBEDDER` | `gateway` | `gateway` (a real model, `RAG_EMBED_MODEL`) or `hash` (offline) |
| `RAG_GATEWAY_BASE_URL` | `http://localhost:8080/v1` | Gateway the ingest tool embeds through |
| `RAG_GATEWAY_API_KEY` | falls back to `LOCAL_API_KEY` | User API key the ingest tool presents to `RAG_GATEWAY_BASE_URL` |
| `RAG_EMBED_MODEL` | `bge-m3` | Embedding model id (`gateway` mode) |
| `RAG_CHAT_MODEL` | `qwen3.6-35b` | Answer model. Set it to a model your gateway serves; this repository ships no such model. |
| `RAG_TOP_K` | `4` | Chunks retrieved per query |
| `RAG_MAX_TOKENS` | `1024` | Answer token budget |
| `RAG_TEMPERATURE` | `0.3` | Generation temperature |
| `RAG_CHUNK_MAX_CHARS` | `1200` | Largest chunk the ingest tool cuts, in characters |
| `RAG_CHUNK_OVERLAP_CHARS` | `150` | Characters shared by neighboring chunks |

## Limitations

- You rebuild the index by hand (`make rag-ingest`), so it can lag behind the
  docs.
- There's no answer caching or reranking, and only the last six messages of
  history are sent with a question.

## Code map

If you need to read or change the assistant, here's where each part lives:

| Path | Role |
|---|---|
| `apps/backend/serving/rag/chunker.py` | Heading-aware Markdown chunking |
| `apps/backend/serving/rag/embedder.py` | `GatewayHTTPEmbedder` and the offline `HashEmbedder` |
| `apps/backend/serving/rag/store.py` | JSON vector store and cosine search |
| `apps/backend/serving/rag/pipeline.py` | Prompt assembly and sources payload |
| `apps/backend/serving/rag/ingest.py` | `python -m serving.rag.ingest` CLI |
| `apps/backend/serving/rag/docs_mcp.py` | MCP tools, served with the MCP Python SDK |
| `apps/backend/serving/servers/routers/rag.py` | `/v1/rag/status`, `/v1/rag/chat` and `/v1/rag/mcp` |
| `apps/backend/serving/auth/on_behalf.py` | The assertion each call made for a user carries, and what such a call may do |
| `apps/frontend/src/app/chat/page.tsx` | Chat UI (`/chat`, behind `ProtectedRoute`) |
| `apps/frontend/src/lib/api/chat.ts` | Streaming SSE client |
