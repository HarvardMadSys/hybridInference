# Security Policy

## Reporting a vulnerability

Report privately through GitHub's
[private vulnerability reporting](https://github.com/HarvardMadSys/hybridInference/security/advisories/new),
not in a public issue; it opens a draft advisory only the maintainers can see.
Include the affected version or commit, how the gateway was configured, the
steps to reproduce, and what an attacker gains. A proof of concept against your
own instance helps; do not test against anyone else's.

Expect an acknowledgement within a few working days. This is a research group's
project, not a vendor with an on-call rotation, so treat that as a good-faith
target, not a guarantee.

## Scope

In scope: the gateway backend and console in this repository, its default
configuration, and the deployment artifacts under `deploy/`.

Out of scope: the upstream model providers (report to the provider) and any
installation's operational setup, including
[FreeInference](https://freeinference.org/), which is one deployment of this
software, not the software itself.

## Deployment configuration

### Secrets and the database

Supply your own provider keys. A gateway with a database generates
`JWT_SECRET_KEY` and `API_KEY_SECRET` into it on first start and stores every
setting there in plaintext, provider keys included. Anyone who can read the
database (a dump, a backup, pgAdmin) can use those keys, decrypt users' stored
API keys and sign administrator tokens, so protect database access and backups.

- The admin API shows whether a secret is set, never its value. The one
  exception is a configuration backup with secrets, which only an administrator
  signed in to the console can download, after confirming who they are. The
  default backup names each secret without its value.
- A backup file is not signed. Restoring one changes a secret, the security,
  network or sign-up settings, or where requests, mail and users are sent only
  after the administrator confirms each change; check what a file changes first.
- The same confirmation guards changing or resetting those settings on the
  Settings tab, raising an account's role, creating an API key for another
  account, changing who may use a model, creating a model that accounts other
  than administrators may use (one whose role is not `admin`, or one reserved
  for an application, whose users reach it whatever its role), changing which
  applications a model is reserved for, deleting a catalog model's last route
  (which takes the model out of the model catalog, with who may use it),
  changing the sign-up allowlist or the tiers a provider key serves, adding a
  custom provider (its base URL receives the requests routed to it and the key
  stored for it), deleting a built-in provider (which takes its routes out of
  the model catalog), and muting the administrator-activity alerts. A model
  created in Admin is open to exactly the role it is created with, and to the
  users of an application that has it reserved: it drops a visibility override
  an earlier model of its id left, and a catalog model that may still own such
  an override refuses it.
  It guards every action that takes administrator access away too: taking
  the admin role from another administrator, and suspending, deleting,
  permanently deleting or rejecting one. Giving an account its role back is
  guarded as giving it the role is: reactivating, resuming or approving an
  account that comes back with a role above `free`, or as an administrator
  because its address is in `ADMIN_EMAILS`. A batch approval leaves such an
  account pending, and where administrators need an authenticator
  (`ADMIN_TWO_FACTOR_REQUIRED`), an administrator without one is not made
  active again. Permanently deleting an account keeps the audit entries that
  gave it the admin role, an administrator's or `ADMIN_EMAILS`'s, or took it
  away, reduced to that change (for `ADMIN_EMAILS`, what raised the account,
  without its address).
  Depending on the account, the administrator confirms with an authenticator
  code, the password, or a new single sign-on login (see
  [Configuration](docs/operator/configuration.md#confirming-a-security-relevant-change)).
  `ADMIN_TOKEN` cannot confirm, so it can do none of these: suspending or
  demoting a compromised administrator takes another administrator who
  confirms, or access to the host. It can still suspend, demote or delete any
  other account at once. An account whose address is in `ADMIN_EMAILS` cannot
  be lowered to `free` at all: `ADMIN_EMAILS` would make it an administrator
  once it qualifies. To contain such an administrator, suspend the account,
  which revokes its sessions. Send the suspension on its own: a request that
  also lowers the role to `free` is refused whole and suspends nothing. To
  take the role away, remove the address from `ADMIN_EMAILS` first and change
  the role once that has applied, in about ten seconds. The
  administrator-activity alerts are muted for at most 24 hours, and what they
  find while muted is reported when the mute ends. Snoozing all alerts does
  not hold them, and no report skips what happened since the last one: past a
  week, a card counts the older actions instead of listing them. On the host,
  `python -m serving.config.manage` can still change any setting. Give it a
  secret on standard input (`set KEY --value-file -`): a value passed as an
  argument is visible in the process list and stays in shell history.
- Verifying a provider route sends its stored keys only where they already go:
  the scheme, host and port of the provider's own base URL or of one its routes
  uses. A custom provider's own base URL counts only for the keys added to it in
  Admin; a key from the environment (`DEEPSEEK_API_KEY` and the like) or the
  model catalog counts only where one of its live routes already sends it.
  Saving a route that would send them anywhere else, plain http or another
  port on the provider's host included, needs the same confirmation first, so
  `ADMIN_TOKEN` cannot do it; so does changing a custom provider's base URL,
  which moves its stored keys. The audit log records every check, Verify's and
  a save's, a failed one too, and every refused confirmation.
- A new custom provider may not take the name of a built-in adapter or of a
  provider whose keys come from the environment. One added under such a name
  before it was reserved, or restored from a backup, still pools the keys
  configured for the name, and the routes saved to it before keep sending them
  to its base URL; the gateway names it in a warning at start. Add it again
  under another name, move its routes and delete it.
- Without a database, secrets come from the environment. While user
  authentication is enabled, an empty or whitespace-only secret stops the
  gateway before it opens stores or starts background tasks; only a gateway
  with both `DB_ENABLED=false` and `USER_AUTH_ENABLED=false` starts without
  them. Disabling inference authentication alone does not disable
  database-backed login or API-key management.
- Keep existing secrets across upgrades;
  [Installation](docs/operator/installation.md) covers setup and what rotation
  affects. A blank `ADMIN_TOKEN` disables only the optional legacy admin-token
  path.
- `RAG_API_KEY`, the docs assistant's key, belongs to an account: use one kept
  for the assistant, such as a service account, whose key no console session
  can show again. By itself it acts only as that account. The gateway takes its
  `X-On-Behalf-Of` only on the assistant's two routes, with the assertion the
  gateway signs for each call from `API_KEY_SECRET`, and never with a role
  above that account's or as an administrator (see
  [Docs RAG Assistant](docs/operator/rag-chat.md#how-it-works)).
- `ADMIN_TOKEN`, `GATEWAY_GRANT_DISPATCH_TOKEN` and `OPENINFRA_INGEST_TOKEN`
  are shared tokens with no account behind them. A set one must be at least 32
  printable characters without spaces: Admin refuses a shorter one, a shorter
  stored one does not apply, and the gateway does not start on one from the
  environment. The OpenInfra fine-history password `OPENINFRA_HISTORY_PASSWORD`
  is shared the same way and may be any length. A wrong guess at any of the
  four counts against its source as a wrong API key does, and a blocked source
  is refused before the value is compared.

### First administrator

A new database-backed deployment refuses sign-ups until someone creates the
first administrator with the one-time setup code, which the backend keeps in
its database and prints in its log; treat both as privileged until setup is
done. Give that administrator a hard-to-guess username: sign-in limits count
attempts before checking the password, so anyone who knows a username can lock
it out of every browser that has not signed in to it before. A browser that has
keeps a device cookie with its own attempt count.

### Exposure

The supplied Compose stack publishes the frontend, backend and database on
loopback by default; `FRONTEND_HOST` and `BACKEND_HOST` expose the application
ports on another interface. The console forwards API routes, so exposing it
exposes them too. Configure TLS and network access, and follow
[Trusted Proxies and Client IPs](docs/operator/trusted-proxies-and-client-ips.md)
before trusting forwarded client addresses for rate limiting and abuse blocking.
Every other host of the site can set cookies the console's browsers then send.
Behind HTTPS without `COOKIE_DOMAIN` the gateway names the session cookie
`__Host-refresh_token`, which no other host can set. With `COOKIE_DOMAIN`, or
over plain HTTP, another host can still sign a browser out, and sign a browser
that holds no session in to an account of its choosing, as
[Cookies another host can set](docs/operator/deployment.md#cookies-another-host-can-set)
describes. Either way, have the proxy send HSTS with `includeSubDomains`, as
[What your proxy still has to do](docs/operator/deployment.md#what-your-proxy-still-has-to-do)
lists. The gateway refuses a sign-in request that can change something when a
page of another origin sent it, as
[Sign-in requests from other pages](docs/operator/deployment.md#sign-in-requests-from-other-pages)
describes. The pages of the apps the console relays on its own origin
(`/agents`, `/pgadmin`) pass that check, and rely on their own protection
against requests from other pages.

The API allows credentials from the browser origins in `CORS_ALLOWED_ORIGINS`:
a page on one of them can read what a signed-in browser is sent, so list only
origins you control. The gateway refuses `*` and `null`, which would admit
every site, whether the list comes from the environment, the database or
Admin; see
[Deployment](docs/operator/deployment.md#putting-it-on-the-public-internet).

The runnable example ships conspicuous local-only credentials for its demo;
replace them in a deployment of your own. Release support and upgrade
expectations are in [Releases and upgrades](docs/operator/releases.md).

### The shared Qdrant

`/v1/qdrant/` forwards to the Qdrant at `QDRANT_BASE_URL`, with
`QDRANT_API_KEY`, for every account that has an API key: IDE indexers such as
Roo Code and Kilo Code keep their code's vectors there. An account sees only
its own collections, and the proxy bounds what one account can make the shared
instance hold (the limits are constants in
`apps/backend/serving/servers/routers/qdrant_proxy.py`):

- at most 100 collections, and 16 requests in flight in each gateway process.
  The proxy reads a new collection back and counts the account's collections
  again, and deletes it when the account is past its share, when Qdrant did
  not bound it (below) or when it cannot be read back. A distributed Qdrant
  can answer a create with an error, or not in time, and still apply it
  later, so the same follows any answer but a refusal (4xx), and a collection
  not there yet is deleted too: Qdrant applies the delete after the create.
  Nothing is checked after an error for a name the account already keeps (a
  read cannot tell its collection from one the create made after a delete of
  it), and a client's `timeout` on a create is not forwarded. A write waits
  until Qdrant has applied it, whatever the client asked, or until the proxy
  stops waiting after 30 seconds: Qdrant may still be applying a write whose
  slot was given back;
- vectors of at most 4096 dimensions, at most 4 named vectors a collection, and
  no multivectors, sparse vectors or copy of another collection (`init_from`).
  Vectors, their HNSW graph and payloads are kept on disk, whatever the
  request asks of `on_disk` or of `memory` (which Qdrant reads over it), and
  the graph is always built (an `m` of 0, which builds none, is dropped),
  with an `m`, `payload_m` and `ef_construct` held to 64, 64 and 512: one
  that is not a whole number is refused, and one left unset (`null`) is
  dropped. A collection's vectors, each vector's options and each HNSW
  graph's options must be an object, or the request is refused: Qdrant reads
  an array as the same options by position, which would pass these bounds
  unread. A graph's options left unset (`null`) are dropped;
- in each collection, Qdrant's own strict mode, which the account cannot
  change: at most 100,000 points, 512 MiB of vectors, 256 MiB of payload and
  256 points an upsert, and no exact search, `hnsw_ef` past 512 or more than
  1000 results a query;
- strict mode counts neither the points a read names by id nor its examples,
  so the proxy does: at most 1000 ids, and at most 100 examples (`positive`
  and `negative` together) to recommend from. A point or a vector
  (`with_vector`) that a read names more than once is forwarded once;
- a payload update names its points by id, sets their payload rather than a
  path inside it (a `key`, which can name every element of an array), and
  writes at most 4 MiB; a collection has at most 16 payload indexes, of the
  types indexers use (keyword, integer, float, datetime, uuid and bool, all but
  bool on disk), each with only the options the proxy knows for its type
  (`is_tenant`, `is_principal`, `lookup`, `range` and `enable_hnsw`, and a
  bool index's `on_disk`): any
  other, such as a placement (`memory`), a prefix index (`prefix`), an entry
  for each element of an array (`nested`) or one a later Qdrant adds, is
  dropped. An index's field is taken only as Qdrant reports it: at most 256
  characters, keys of ASCII letters, digits, `_` and `-` joined by `.`, each
  followed by any number of `[]` and `[n]` (`n` without a leading zero).
  Qdrant reads a field as a JSON path, in which a quoted key is the bare key
  and `[01]` is `[1]`, while the proxy counts, reads back and drops an index
  by the name it was sent, so any other spelling is refused. An index create
  for a field with no index is checked as a collection create is: after any
  answer but a refusal (4xx), the proxy reads the collection's indexes back,
  and drops the new index again when the collection is past its share, when
  the indexes cannot be read back or when the new one is not there yet. A
  create for a field that has an index already is not read back: the field
  is counted already.

A delete or drop the proxy sends to undo a create can fail. One Qdrant
refused, or never got as far as the proxy can tell (no connection was made,
or none came free within 10 seconds), is logged as an error,
`qdrant_proxy collection_not_removed` or
`qdrant_proxy payload_index_not_removed`: the collection or index stays, and
can take the account past its share. One Qdrant answered with a 5xx, or not
in time, is logged as a warning, `qdrant_proxy unconfirmed_delete` or
`qdrant_proxy unconfirmed_index_drop`: Qdrant may still apply it, and what it
was to remove stays if Qdrant never does. Until Qdrant confirms a later
create of that name through the same gateway process (a 2xx), or a removal the
process sends after one (a 2xx or 404), the process counts a create of the
name as one of a new name and refuses it at a full share, and after any answer
but a refusal or a success it removes again, unread, what that create may have
made. For an index, a create or removal of its collection confirms it too. A
delete the account sends does not: the proxy does not hold it until the
account's creates are done, so Qdrant may apply it before a removal still on
its way. An account with 100 such removals unconfirmed in one process gets 503
for a new name there (`qdrant_proxy unconfirmed_removal_limit`) until Qdrant
confirms one, which waiting does not bring about, nor does deleting the names:
only a create of one of them, or of an index's collection, leads to a request
Qdrant can confirm one by. A process keeps these removals in memory and
forgets them when it restarts: other gateway processes, and the process itself
once restarted, do not know of them, and take a create of such a name for one
of a name the account keeps. If Qdrant applies it after the removal, the
collection or index is made again, unchecked and uncounted. The other way
round, a process that still holds such a removal counts a create of the name
as new even after the account has made the name again through another
process and filled it: at a full share it refuses that create, and after an
error or no answer it removes, unread, the collection or index that now holds
the account's data. The shipped Docker
image and systemd unit run one gateway process unless `WEB_CONCURRENCY` asks
for more. Alert on the warnings as well as the errors.

The proxy reads strict mode back from Qdrant. A Qdrant that does not apply every
limit (a version from before them) creates no collection through the proxy and
answers no query, upsert or payload update on an existing one, which can still
be emptied and deleted: the proxy answers 502 until Qdrant is upgraded. A
collection created before these limits gets strict mode on its next query,
upsert or payload update through the proxy; its other settings stay as they
were made, so move an old collection's vectors to disk in Qdrant itself where
that matters.

The rest is the operator's. An account may still fill its 100 collections to
those limits, nothing bounds every account together, and sign-up may be open:
give Qdrant memory and disk limits of its own and alert on its disk use. A limit
on an account's total across its collections is planned; enforcing one needs
the size of every collection the account keeps, which the proxy does not read
on each write.
