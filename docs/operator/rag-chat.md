# Docs RAG Assistant

The docs assistant answers users' questions from your deployment's public user
docs with retrieval-augmented generation (RAG), and serves the same docs to MCP
clients. It needs the docs as Markdown, an index built from them and an API
key; until it has all three, it returns `503`. It's an early feature with known
[limitations](#limitations).

## How it works

`/v1/rag/chat` searches the index in-process, then calls the gateway's own
public API, as a user, for the model work:

```text
   POST /v1/rag/chat  (JWT-gated, or open to visitors)
     1. embed query   ── HTTP ─►  POST {RAG_API_BASE_URL}/embeddings  (RAG_EMBED_MODEL)
     2. cosine top-k over the JSON vector index             (in-process)
     3. build grounded prompt with citations                (in-process)
     4. generate      ── HTTP ─►  POST {RAG_API_BASE_URL}/chat/completions (RAG_CHAT_MODEL)
     → SSE: sources event, then the proxied OpenAI chunks, then [DONE]
```

Both calls go through the normal handlers with `RAG_API_KEY`, so they're
logged (`metadata.user_agent = "doc_assistant"`) and count toward cost, quota
and concurrency.

### Who pays for a question

Both calls send `X-On-Behalf-Of: <user id>`, so the signed-in user is charged
under their daily and monthly quotas, and an upstream `429` may mean their
daily quota is spent. An account with no live API key is held to the quota its
next key would get; only an account with no recorded daily quota and no keys at
all, revoked ones included, gets its role's default.

### Why the key alone can't act for anyone

Each call also sends `X-On-Behalf-Of-Assertion`, signed by the gateway for
that user, route and model with a key derived from `API_KEY_SECRET`, and valid
for a minute. The gateway honors `X-On-Behalf-Of` only on `POST /v1/embeddings`
and `POST /v1/chat/completions`, only from `RAG_API_KEY`, and only with a valid
assertion:

- Without one, or for an inactive user, the request gets `403`.
- Other API-key routes, `/v1/rag/mcp` included, refuse the header with `400`.
- Other keys' headers are ignored.

Such a request runs with the lower of the user's role and the `RAG_API_KEY`
account's role, never as an administrator. `X-Route-Pin` is ignored and
`X-Probe` never honored, so it's always logged. The user's quotas, tags and
organization apply; the key's own allowlist and budgets don't.

### Where the docs and the index live

The corpus is the active overlay's public doc site,
`<overlay>/content/docs/docs/source/*.md`. The index is a JSON file searched by
cosine similarity, by default `<overlay>/content/rag/docs_index.json`. Without
an overlay, set `RAG_CORPUS_DIR` and `RAG_INDEX_PATH`.

## Letting visitors ask without an account

By default only signed-in users can ask. To open the assistant to everyone,
turn on **Docs assistant for visitors** in **Admin → Settings → General → Site
& features** (`features.rag_public: true`). The header then links to `/chat`
for signed-out visitors too.

- **Rate:** one question every 4 seconds from an IP address, or from an IPv6
  `/64`. A question asked sooner gets `429` with `Retry-After`. Signed-in users
  aren't held to it. Behind a proxy, the gateway must be
  [set up to see client addresses](trusted-proxies-and-client-ips.md), or all visitors share one
  rate.
- **Cost:** a visitor's question is billed to the `RAG_API_KEY` account and
  takes its concurrency. Its daily quota is the most all visitors can spend
  together in a day, so set one you accept. Once it's spent, visitors get
  `429` and signed-in users aren't affected.
- **Logs:** visitors' questions are logged like any request, under that
  account.

`GET /v1/rag/status` and the MCP server still need an account. A visitor's
calls send no `X-On-Behalf-Of`, and a question that takes longer than 10
seconds to arrive gets `408`.

## Setting it up

1. In the admin console's **Settings** tab, under **Deployment** → **Integrations**,
   set `RAG_API_KEY` to the key of an account reserved for the assistant and
   `RAG_API_BASE_URL` to the gateway's own address.
   - The default, `http://localhost:8080/v1`, is the Compose backend's port;
     if your backend listens elsewhere, every RAG request fails until you set
     it.
   - A service account (Admin → Users) suits the key, since it can't sign in.
   - The account's role must reach `RAG_CHAT_MODEL` and the index's embedding
     model.
2. Build the index with a real embedding model, through a gateway:

   ```bash
   RAG_CORPUS_DIR=path/to/docs RAG_GATEWAY_API_KEY=hyi-xxx make rag-ingest
   ```

   Embedding is billable, so `RAG_GATEWAY_BASE_URL` defaults to your own
   gateway, `http://localhost:8080/v1`; the key must be a user API key there.
   Stored settings override the command line when the `DB_*` settings in
   `.env` reach the database.
3. Make the file readable at `RAG_INDEX_PATH`. Compose mounts the overlay, so
   replacing the file under its `content/rag/` is enough: each process reloads
   the index when its modification time changes.
4. Check `GET /v1/rag/status`.

Rebuild the index whenever you change embedders: queries use the embedder the
index records, and a dimension mismatch fails with `502`.
`RAG_EMBEDDER=hash make rag-ingest` builds a weak offline index for development
and CI.

To check the committed index against the corpus without embedding anything:

```bash
PYTHONPATH=apps/backend uv run python -m serving.rag.ingest --check
```

It exits `0` when current, `1` when drifted and `2` when it can't tell.

## Endpoints

Both authenticate with the dashboard JWT, which the chat page already has. The
chat endpoint also takes requests with no `Authorization` header where
[visitors may ask](#letting-visitors-ask-without-an-account).

- `GET /v1/rag/status` returns `index_loaded`, `num_chunks`, `embed_model`,
  `embedder_mode` and `chat_model`.
- `POST /v1/rag/chat` takes `{ messages, top_k?, stream? }` (`top_k` 1–20)
  and always uses `RAG_CHAT_MODEL`, so it can't reach role-gated models.
  Streaming (the default) sends a `{"type":"sources", ...}` event, the
  OpenAI-format chunks, then `[DONE]`; non-streaming returns
  `{ answer, sources, model }`. An unavailable embedding or generation backend
  gives `503`.
- A chat body is at most 1 MiB (`413`) with at most 50 messages of 32,000
  characters (`422`). Only the last user message and the six before it reach
  the prompt.
- As on the inference routes, a caller may have four bodies being read at
  once; a fifth gets `429`.

## MCP server

`POST /v1/rag/mcp` serves the index to MCP clients such as Claude Code, Cursor
or Codex over the MCP Python SDK's stateless streamable HTTP transport (one
JSON response per message; `GET` returns `405`). Clients authenticate with an
API key:

```bash
claude mcp add --transport http docs https://<gateway>/v1/rag/mcp --header "Authorization: Bearer hyi-xxx"
```

Its read-only tools:

- `list_docs` lists every indexed page by its path in the corpus and first
  heading.
- `search_docs` takes `query` and `limit` (1–20, default `RAG_TOP_K`) and
  returns the closest chunks with page and section. The query is embedded on
  the caller's behalf, so it's billed to them; it still needs `RAG_API_KEY`.
- `read_doc` returns one indexed page as Markdown from `RAG_CORPUS_DIR`.

Failed searches come back as readable tool errors. Messages are limited like
chat bodies (1 MiB, four at once).

With `USER_AUTH_ENABLED` off, searches embed on the `RAG_API_KEY` account.
Anyone who can reach the gateway can then spend its embeddings, including a
browser page aimed at an internal-only deployment, because the server doesn't
check `Host` or `Origin`.

## Turning it off

`features.rag: false` in the `SITE_CONFIGURATION` setting turns every RAG
endpoint, the MCP server included, off for everyone: they return `403` before
reading the index or calling a model. `true`, `null` or no value keeps them
on. An invalid site configuration makes them return `503`; see
[Distribution customization](distribution-customization.md#activating-a-manifest).

## Configuration

Only `RAG_API_KEY` is required. Each of these is a
[stored setting](configuration.md#settings-stored-in-the-database) under
**Integrations**.

| Setting | Default | Purpose |
|---|---|---|
| `RAG_API_KEY` | _(unset)_ | API key the assistant calls the gateway with |
| `RAG_API_BASE_URL` | `http://localhost:8080/v1` | Gateway the assistant calls |
| `RAG_INDEX_PATH` | the overlay's `content/rag/docs_index.json` | Vector index |
| `RAG_CORPUS_DIR` | the overlay's `content/docs/docs/source` | Markdown corpus |
| `RAG_EMBEDDER` | `gateway` | `gateway` (a real model, `RAG_EMBED_MODEL`) or `hash` (offline) |
| `RAG_GATEWAY_BASE_URL` | `http://localhost:8080/v1` | Gateway the ingest tool embeds through |
| `RAG_GATEWAY_API_KEY` | falls back to `LOCAL_API_KEY` | User API key for the ingest tool |
| `RAG_EMBED_MODEL` | `bge-m3` | Embedding model id (`gateway` mode) |
| `RAG_CHAT_MODEL` | `qwen3.6-35b` | Answer model; set it to one your gateway serves (none ships with this repository) |
| `RAG_TOP_K` | `4` | Chunks retrieved per query |
| `RAG_MAX_TOKENS` | `1024` | Answer token budget |
| `RAG_TEMPERATURE` | `0.3` | Generation temperature |
| `RAG_CHUNK_MAX_CHARS` | `1200` | Largest chunk, in characters |
| `RAG_CHUNK_OVERLAP_CHARS` | `150` | Overlap between neighboring chunks |

## Limitations

The index is rebuilt by hand (`make rag-ingest`), so it can lag the docs.
There's no answer caching or reranking, and only the last six messages of
history go with a question.

## Code map

| Path | Role |
|---|---|
| `apps/backend/serving/rag/` | Chunking, embedders, vector store, prompt assembly, the ingest CLI and the MCP tools |
| `apps/backend/serving/servers/routers/rag.py` | `/v1/rag/status`, `/v1/rag/chat` and `/v1/rag/mcp` |
| `apps/backend/serving/auth/on_behalf.py` | The on-behalf assertion and its limits |
| `apps/frontend/src/app/chat/page.tsx` | Chat UI (`/chat`) |
