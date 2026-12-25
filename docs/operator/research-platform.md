# Research Platform

openEval, the research platform, is a separate service where outside
researchers sign in with their account on this gateway, apply, agree to a data
use agreement and propose [experiments](experiments.md). The gateway runs them
in shadow on the requests of users who consented to research use, and openEval
reads the measurements. Only a gateway administrator starts an experiment or
registers a researcher's endpoint.

```{warning}
An experiment whose target is a researcher's own endpoint sends that endpoint
the prompts of consenting users as they wrote them. The gateway's default
research terms say that all data will be anonymized before it's used for
research or released, which doesn't cover this. Register a researcher's
endpoint only once your terms of service and research consent allow
researchers to receive prompts under a data use agreement. Until then, send
research experiments only to engines your own team runs.
```

## What the research platform may do

openEval acts only on **research experiments**, whose ids start `oe-`. Its
credential lets it create them (always stopped), replace them while stopped,
stop and delete them, and read their measurements, the models and routes they
could use, and the signing-in account. Shadows get the user's prompt as
written, or with the researcher's text added (a
[prompt variant](experiments.md#prompt-variants)). openEval can never start an
experiment or make one run more, and never reads a prompt, an answer, or
anything that identifies a user, a request or an endpoint.

## Turn it on

1. Install a distribution extension with a consent policy
   and an [identity client](../developer/backend-extensions.md#additional-identity-clients)
   for openEval. The contract below uses client id `openeval`, label `openEval`,
   callback setting `IDENTITY_OPENEVAL_REDIRECTS` and `include_email=True`.
   Restart the backend. Turn on research consent, `signup_research_consent`, on the Sign-up tab
   ([Distribution Customization](distribution-customization.md)). Without it,
   the gateway takes no research experiment.
2. Give openEval a credential in `RESEARCH_PLATFORM_CREDENTIALS`
   ([The credential](#the-credential)).
3. For researcher sign-in, set `IDENTITY_JWT_PRIVATE_KEY` (if the cloud agent
   hasn't) and list openEval's callback URL in `IDENTITY_OPENEVAL_REDIRECTS`
   ([Signing in](#signing-in)).

Steps 2 and 3 are in **Admin → Settings → Integrations** and apply without a
restart. openEval calls `/internal/research` on the console's address
([public path table](../developer/public-path-table.md)).

### The credential

`RESEARCH_PLATFORM_CREDENTIALS` stores only each token's SHA-256. Generate a
token, give it to openEval's operator for their secret store, and put its hash
here:

```bash
TOKEN="oer_$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
printf %s "$TOKEN" | sha256sum   # the 64 hex digits go into "sha256"
```

```json
[{"id": "openeval-1",
  "sha256": "<64 hex digits>",
  "expires_at": "2027-06-30T00:00:00Z"}]
```

openEval sends `Authorization: Bearer <token>`. Saving is refused unless tokens
have at least 32 characters, `expires_at` has an explicit offset, ids and
hashes are unique, and there are at most 16 entries. Credentials fail closed:

| Situation | Response |
|---|---|
| The list is empty | `404` (`research_api_not_configured`) |
| The token isn't listed, or has expired | `401` (`unauthorized`) |
| The stored list doesn't parse | `503` (`research_auth_unavailable`): it accepts no token, not even one from a list in the environment |
| Settings were last read more than 30 seconds ago, so the process can't confirm its configuration is current | `503` (`research_auth_unavailable`): it accepts no token |

A removed credential stops working everywhere within about 30 seconds. To
rotate, add the new credential, give openEval the new token, then remove the
old entry.

### Signing in

openEval is the identity client `openeval`, beside the cloud agent's
`cloud-agent`, and signs researchers in with OAuth 2.0 and PKCE:

1. openEval sends the browser to the console's `/authorize` page with
   `client_id=openeval`, a `redirect_uri` listed in
   `IDENTITY_OPENEVAL_REDIRECTS`, an `S256` `code_challenge` and a `state`.
2. The console signs the user in, asks them to approve, and returns a one-time
   code to the callback.
3. openEval exchanges the code and its verifier at `POST /v1/identity/token`
   for an identity token, and checks it against the key at
   `GET /v1/identity/jwks`: the issuer (`IDENTITY_ISSUER`, or else the
   gateway's base URL), the audience `openeval`, and the expiry ten minutes on.

Each client's codes and tokens work only for that client. The Cloud Agent's
access policy doesn't limit who signs in to openEval. openEval's token includes
the account's verified email address (the cloud agent's has only the account
id), and openEval sees a changed or unverified address only at the next
sign-in. `GET /internal/research/users/{user_id}` returns only whether the
account exists and may sign in now, and whether it's an `administrator` (an
active `admin`, who may review applications in openEval).

## The research policy

Every save of a research experiment, by openEval or an administrator, keeps
these values, or returns `422` with the field:

| Field | Value | Effect |
|---|---|---|
| `filters.research_consent_only` | `true` | Only the requests of users who consented to research use are copied, and only those sent at or after their consent |
| `store_text` | `false` | No prompt or answer is stored |
| `allow_shared_capacity` | `false` | Shadows never share a provider key or an engine with users' requests |
| `priority` | `lowest` | Shadows go upstream at the lowest priority |
| `variant.target` | `mode: route`, with a `route_id` | Shadows go to one named route |
| `caps.daily_requests` | set | Each experiment has a daily request cap |

No rule checks the text a prompt variant adds, so read it before you start
the experiment ([Starting a research experiment](#starting-a-research-experiment)).
A deployment can have at most 20 research experiments, even under concurrent
creates. Admin can't create one (a new experiment with an `oe-` id returns
`400`), but can narrow one by role, user, project or organization, and
openEval's later replacements keep those filters.

## Targets

A research experiment sends its shadows to one route, either:

- a route your team runs, at weight `0`, of a model users reach, sharing no
  provider key or engine with a route that serves users; or
- the route of an admin-only model registered for a researcher's own endpoint
  (see the warning above).

`GET /internal/research/targets` lists the qualifying routes, plus every route
of an admin-only chat model with the reason it doesn't qualify. In openEval, a
reviewer links a researcher's endpoint to one of these routes, and the
researcher proposes experiments on it.

### Registering a researcher's endpoint

Only after openEval has accepted the researcher's application, data use
agreement and ethics approval, and only once your terms allow it:

1. In openEval, reveal the endpoint's key. openEval shows it once; the
   researcher's server must accept that key and no other.
2. In **Admin → Routing → Providers**, add the endpoint as an OpenAI-compatible
   provider, with its Base URL and that key.
3. In **Admin → Routing → Create model**, create a model for the endpoint,
   such as `research-<name>`, with required role `admin` and one route on that
   provider, and verify the route.
4. In openEval, link the endpoint to that route.

The endpoint receives what any OpenAI-compatible route gets: the messages,
images included (with a prompt variant's text added), the route's upstream
model name, the sampling parameters, tools and response format, and its key as
a bearer token. It never gets the client's `user` and `metadata` fields, API
key or headers. Its answer is discarded after measurement.

When a researcher's access ends, openEval stops their experiments; you delete
the model and provider.

## Starting a research experiment

openEval saves every proposal stopped. In **Admin → Experiments**, research
experiments are marked **Research (openEval)**. Check the source model,
target, rate and caps, then start it like any other experiment
([Starting and stopping](experiments.md#starting-and-stopping)). Nothing runs
while experiments are switched off.

Read a prompt variant's text (in full in the start confirmation) as you would
a query against your users' data. "Answer in one word if the message is about
health" would let answer length reveal each prompt's topic to openEval, so
start only instructions that ask the same of every prompt, such as "Be
concise.". The text can't change while the experiment runs.

While an experiment runs, openEval can stop or delete it but not replace it
(`409`, `experiment_running`), and a proposal that would start or widen an
experiment returns `403` (`research_cannot_start`). Your own edits keep the
research policy too, and `ADMIN_TOKEN` stops and deletes research experiments
like any other.

openEval's saves, stops and deletions are audited as `experiments.create`,
`.update`, `.stop` and `.delete`, with actor type `service` and the
credential's id in the details, and the experiment records
`research:<credential id>` as its last saver.

## What the research platform reads

openEval gets only allowlisted fields: each experiment's settings, state,
warnings, spend today, `variant_kind` (`engine` or `prompt`) and added text
(`prompt`); the summary without its endpoint breakdown; and both arms'
measurements per sample.

Never included: users' prompts or answers, user and credential owner ids,
request ids, roles, the role, user, project and organization filters, error
text, request metadata, administrators' account ids, endpoint ids and the
breakdown by endpoint, and the sampling salt. No endpoint returns one sample's
text.

### Times and sample ids

Times are cut to the minute (each sample's `created_at`, and a summary's
`first_at` and `last_at` per version), because an exact time plus a request's
size, API and stream mode could identify the sender; Admin shows exact times.
Nothing else reveals a finer time: a sample's `id` is opaque and stable across
pages but reveals neither order nor how many results came between, and pages
run newest minute first, then from the highest id down.

Without `JWT_SECRET_KEY` the gateway reads no samples and returns `503`
(`unavailable`).

### Paging through samples

A page sorts each minute it touches whole, so a minute may hold at most 5,000
matching samples (else `422`, `minute_sample_limit`: narrow with `outcome` or
`version`). One pass returns every sample recorded before it started exactly
once; later ones may or may not appear.

The cursor is sealed under a key derived from `JWT_SECRET_KEY` and reveals
nothing. One that was altered, issued for another experiment, issued before
`JWT_SECRET_KEY` changed, or issued by a gateway that ordered samples
differently returns `400` (`invalid_request`); restart from the first page.
Changing `JWT_SECRET_KEY` also gives every sample a new id.

## Research API

Every endpoint is under `/internal/research` and needs the research
credential. Errors look like `{"error": {"type": ..., "message": ...}}`.

| Endpoint | Purpose |
|---|---|
| `GET /status` | Whether the gateway takes research experiments (`research_consent_collected`), whether experiments are on, how many research experiments it has and runs, and the limits |
| `GET /users/{user_id}` | An account: whether it exists and may sign in now, and whether it is an `administrator` |
| `GET /models` | The chat models users reach, which an experiment may copy |
| `GET /targets` | The routes an experiment may send shadows to, by model and route id, never where they go |
| `GET /experiments` | Every research experiment, whether it runs now and why not |
| `GET` / `PUT /experiments/{experiment_id}` | Read one; create a stopped one, or replace a stopped one |
| `POST /experiments/{experiment_id}/stop` | Stop one |
| `DELETE /experiments/{experiment_id}` | Delete one and its results |
| `GET /experiments/{experiment_id}/summary` | The comparison of its two arms: `hours` (`1`, `6`, `24`, `168` or `720`) and `version` |
| `GET /experiments/{experiment_id}/pairs` | Samples, newest minute first, each dated to the minute and identified by an opaque `id`: `outcome`, `hours`, `version` and `limit` as in the [Admin API](experiments.md#admin-api), and a sealed `cursor` |

A `PUT` body has `expected_version` (`null` to create), `name`, `notes`,
`source_model`, `target` (`model` and `route_id`), `rate`, `sample_by`,
`filters` (`stream`, `source`, `max_prompt_chars` and `surfaces`), `caps`
(`max_in_flight`, `daily_budget_usd`, `daily_requests` and `timeout_s`) and
`expires_at`, at most 30 days ahead; the gateway sets the rest per the
research policy. An optional `prompt` (`system`, `user` or both, each
`{"at": "start" | "end", "text": ...}`, as in
[Prompt variants](experiments.md#prompt-variants)) makes it a prompt variant;
a replacement without `prompt` sends the user's prompt unchanged.

| Error type | Status | Meaning |
|---|---|---|
| `not_found` | `404` | No research experiment has this id; an id without `oe-` is never one |
| `research_consent_not_collected` | `409` | The deployment doesn't ask users for research consent |
| `conflict` | `409` | The experiment changed since `expected_version` was read, or was deleted |
| `experiment_running` | `409` | Stop the experiment before replacing it |
| `research_cannot_start` | `403` | The save would start or widen an experiment |
| `research_policy` | `422` | The save breaks the research policy |
| `research_experiment_limit` | `422` | The deployment already has 20 research experiments |
| `minute_sample_limit` | `422` | A page of samples needs a minute with more than 5,000 matching samples; narrow it with `outcome` or `version` |
