# Research platform contract: openEval proposes, administrators start

Status: accepted 2026-12-07, implemented in the change that adds this record;
amended the same day by the change that dates samples to the minute and seals
the samples' cursor, and on 2026-12-08 by the change that makes a sample's id
opaque and runs each minute's samples in the order of those ids (section 6)
and by the change that lets a proposal add text to its shadows' prompts
(issue #2027; sections 1, 4 to 7, 9 and 10). For what exists now, see
[Research Platform](../../operator/research-platform.md). It builds on
[Experiments](2026-12-06-experiments-design.md), whose shadows and isolation
it reuses unchanged. openEval's own design, its roles, data use agreement and
pages, is in the openEval repository
(`docs/design/2026-12-07-openeval-platform-design.md`).

## 1. Purpose

Let outside researchers run shadow experiments on this gateway through a
separate service, openEval, without giving that service the power to start an
experiment, to read users' content or identifiers, or to act on any other
experiment.

Decisions:

- **A separate service, a narrow contract.** openEval has its own database and
  calls one API, `/internal/research`, with a credential of its own. Its users
  sign in with their accounts here, as a second identity client beside the
  cloud agent.
- **openEval proposes; administrators start.** The research credential saves
  only stopped experiments. A gateway administrator starts one in Admin →
  Experiments, through the confirmation every start already asks for.
- **A namespace and a policy.** Research experiments are those whose id starts
  `oe-`. Every save of one, from openEval or from Admin, keeps the research
  policy (section 5), and the research API acts on no other experiment.
- **Measurements leave, content does not.** openEval reads experiments and
  results as allowlist projections (section 6).
- **Researchers' own endpoints**, registered by an administrator as models only
  administrators may use, receive the prompts of consenting users under a data
  use agreement and an ethics approval (decided 2026-12-07; see section 10 for
  the conflict with the current research terms).
- **A change to the shadows' prompt** (decided 2026-12-08, issue #2027). A
  proposal may add text of its own to the system prompt or to the last user
  message that its shadows send, such as "Be concise.", and compare what comes
  back with the users' own requests. The text is the researcher's, and the
  administrator who starts the experiment reads it first (section 7).

```text
researcher ─► openEval (own service and database)
                │ sign-in: /authorize → /v1/identity/code → /v1/identity/token, client "openeval", aud "openeval"
                │ service calls: Bearer research credential ─► /internal/research/*
                ▼
            gateway
                ├─ PUT  oe-* experiments, stopped only (policy fixed by the gateway)
                ├─ administrator starts it in Admin → Experiments (confirmation)
                ├─ shadows of consenting users' sampled requests ─► one named route
                └─ experiment_results ─► allowlist projection ─► openEval
```

No schema change: experiments stay `site_settings` rows and results stay in
`experiment_results`.

## 2. Identity: a second client

**Registration update, 2026-12-23.** The distribution registers the second
client, its display name, verified-email permission and callback setting
through the [backend extension](../../developer/backend-extensions.md#additional-identity-clients).
The console reads the configured label from `/site-config`. The following
protocol applies to a distribution with that registration.

`IDENTITY_CLIENTS` (`serving/utils/identity_tokens.py`) maps each client to the
setting that lists its callbacks: `cloud-agent` to
`IDENTITY_ALLOWED_REDIRECTS`, `openeval` to `IDENTITY_OPENEVAL_REDIRECTS`. A
code request is checked against its own client's callbacks only, and the code
is bound to the client, so the exchange refuses a code issued for another
client and burns it. `mint_identity_token(client_id=)` sets `aud` to the
client, so a token for one is never accepted by the other. A client in
`EMAIL_CLIENTS`, openEval alone, also gets the account's email in its token,
once verified, as an OpenID Connect ID token's `email` claim: its reviewers
need to know who applied, and it learns an address only at that account's own
sign-in. `assert_issuance_configured(client_id)` checks the named client's
callbacks; the cloud agent behaves as before, its tokens without an email.

**Email update, 2026-12-29.** The cloud agent is in `EMAIL_CLIENTS` too, for the
same reason: its administrators approve each account. The `/authorize` page says so
before the user continues.

The console's `/authorize` page uses the registered application name. It used to apply the
Cloud Agent's access policy to every client, which would have refused openEval
sign-ins to accounts without agent access; that policy now applies to the
cloud agent only.

openEval reads an account's state at `GET /internal/research/users/{id}` on
sign-in, before each reviewer action and for the owners of running
experiments: whether it exists and may sign in, read fresh so a suspension
applies at once, and whether it is an active administrator. Nothing else of
any account, so the research credential cannot turn account ids into email
addresses, roles or statuses.

## 3. The research credential

`RESEARCH_PLATFORM_CREDENTIALS` (`serving/servers/routers/research_auth.py`)
copies the alert history credential pattern: a JSON list of
`{id, sha256, expires_at}`, at most 16, validated on save; every entry compared
in constant time; refused when the process's configuration was last confirmed
more than 30 seconds ago. Answers use the internal API's envelope: `404` while
none is configured, `401` for a token not listed or expired, `503` when the
list cannot be read or is stale.

Neither existing credential fits. `ADMIN_TOKEN` is general administrator
automation, which reaches far more than experiments; a user's API key ties a
service contract to one person's account and role. The research credential
reaches `/internal/research` alone, a router-level dependency on every route
(a test pins it).

Changes are audited as `experiments.create`, `.update`, `.stop` and `.delete`
with a new actor type, `service` (`AuditActor.service`), which has no account
id; the details carry `credential_id`, and the experiment's `updated_by` is
`research:<credential id>`.

## 4. The research API

`serving/servers/routers/research.py`, under `/internal/research`, published
through the console like the other internal sub-prefixes (a Next route handler
and `deploy/public-paths.json`).

| Endpoint | Does |
|---|---|
| `GET /status` | Whether the deployment collects research consent, the kill switch, counts and limits |
| `GET /users/{id}` | Section 2 |
| `GET /models`, `GET /targets` | The chat models users reach; the routes that can be a target now, and every route of an administrators-only chat model with its problem, by model and route id: never a route's host or URL |
| `GET /experiments`, `GET /experiments/{id}` | Research experiments only |
| `PUT /experiments/{id}` | Create or replace a stopped research experiment |
| `POST /experiments/{id}/stop`, `DELETE /experiments/{id}` | As Admin's, never asking to confirm |
| `GET /experiments/{id}/summary`, `/pairs` | Projections; the summary never forces a refresh past the 20-second cache; samples dated to the minute, with opaque ids, each minute's in the order of those ids, paged with a sealed cursor (section 6) |

The work is in `serving/servers/routers/experiment_control.py`, which the Admin
router now shares: describe, save, stop, delete, summary and pairs. A save
takes an `actor` (name and audit writer), a `confirm` callback for a widening
and a `vet` callback that runs with the stored rows, after every other check;
a page of samples takes the `Paging` that orders it and writes and reads its
cursor. Admin passes its administrator confirmation and keeps the default
paging; the research API passes a confirmation that refuses every widening
(`403`, `research_cannot_start`) and its own paging. One implementation
means the two cannot drift on what a widening is. The research API is not an
operator's surface, so every refusal it passes on carries a message the gateway
wrote: the shared operations' own, or a field check's (`ExperimentFieldError`,
which `scrub_error_for_user` lets through), never another exception's text.

A `PUT` takes only the fields a researcher chooses: name, notes, source model,
target (`model`, `route_id`), an optional change to the shadows' prompt
(`prompt`), rate, sampling unit, stream, source, prompt length and surfaces,
caps (a daily request cap required) and expiry, at most 30 days ahead.
`prompt` holds `system`, `user` or both, each `{at: "start" | "end", text}`.
With it the gateway stores a `prompt` variant on the target route
([Experiments](2026-12-06-experiments-design.md), section 8.1), and without it
an `engine` variant, so a replacement that leaves `prompt` out sends the users'
own prompts again. A change that adds no text, text that is only whitespace
or longer than 2,000 characters answers `400` with the field's message; an
unknown place or key answers `422`.

The gateway sets the policy's fields and `stopped`, and keeps the stored row's
salt (a new experiment gets a new one) and its role, user, project and
organization filters, which belong to administrators. It refuses, in order: an
id that is not `oe-` (`404`), a deployment that does not collect research consent (`409`), an
expiry out of range (`400`), an unreadable stored row or a stale
`expected_version` (`409`), and a stored experiment that runs (`409`,
`experiment_running`). A new id beyond 20 research experiments is refused
(`422`), and the vet then refuses a running row once more (a start may land
between the read and the write), administrator filters that changed since the
handler read them (`409`), and a policy break (`422`).

## 5. The research policy

`serving/experiments/research_policy.py`, pure: `research_problems(experiment)`
names each broken rule by field.

| Rule | Why |
|---|---|
| `filters.research_consent_only` | Only users who agreed to research use, and only requests at or after consent |
| `store_text` off | No prompt or answer is kept for anyone to read later, openEval included |
| `allow_shared_capacity` off, `priority` `lowest` | A shadow never takes a provider key's slot or an engine's capacity from users |
| Route mode with a `route_id` | One reviewed route: no router target, whose router learns, and no weighted pick that changes with the model's routes |
| `caps.daily_requests` set | A bound per day on what a target receives, besides the budget |

The rules are the same for both kinds of variant. A prompt variant may, outside
research, target the source model's own routes without a `route_id`, sharing
the users' capacity; a research one still names one route and shares nothing.

At most 20 research experiments exist at once, below the deployment's 50, so
openEval can never fill the table. Both limits hold against creates that race
each other: `experiment_control.Limit` checks them on the rows a save reads,
and the operational store's `insert_setting_within_limits` checks them again
as it inserts, counting and inserting under one advisory lock that every
create takes. Admin creates no `oe-` id (`400`): the
research API acts on that namespace, and an administrator's own experiment
there would be openEval's to stop, delete and read. Every Admin save of an
existing `oe-` experiment keeps the policy (`422`), so a start or an edit in
Admin cannot widen it past what consent and the agreement cover; narrowing by
role, user, project or organization stays the administrator's.

## 6. What leaves the gateway

Responses are Pydantic models in `research_schemas.py` that declare each field
openEval may see, filled by `_pick`, which reads only the declared names. A
field added to Admin's models therefore does not reach openEval until someone
adds it to a research model. Tests fill every denied field with a sentinel and
assert none appears in any answer, and pin the allowed field sets.

Never sent: users' prompts and answers, and the text flags; `user_id`,
`credential_owner_id`, `primary_request_id`, `shadow_request_id`; a sample's
row id, whose place a keyed hash takes (below); roles and the role, user,
project and organization filters; error text and `metadata`; administrators'
account ids (`created_by`, and `updated_by` reduced to `research_platform` or
`administrator`); endpoint ids, `served_model_id` and the `primary_endpoint`
breakdown; the salt; isolation counts and shadow endpoints. There is no
endpoint for one sample's text.

An experiment's view carries its `variant_kind`, `engine` or `prompt`, and for
a prompt variant its `prompt`: the text it adds and where, as the researcher
wrote it (`ResearchPromptView`, `ResearchPromptEditView`). That text is the
experiment's own, never a user's, and openEval shows it beside the
measurements so a reader knows what the shadows were asked besides the users'
requests. A test pins both models' fields.

Times leave to the minute. A sample's `created_at`, and a summary's `first_at`
and `last_at` (the first and newest sample of a version in the window), reach
openEval with their seconds cut: beside a request's prompt length, API and
stream mode, an exact time joined with anything else that records when someone
used the gateway could single out who sent it. Admin keeps the exact times.
Cutting the field alone would not have done: the pairs cursor was the base64
of the last sample's exact `created_at` and row id, so a caller paging with
`limit=1` read every exact time from the cursors. `list_pairs` therefore takes
a `Paging`. Admin keeps the default, `ADMIN_PAGING`, which pages by exact time
and row id and writes the position as it is. The research router builds its
own for each page, from the function that names the page's samples, so that the
names and the order agree; it pages by the minute and the samples' opaque ids
(below) and seals the position with AES-GCM:

- the key is the HMAC-SHA256 of `JWT_SECRET_KEY` under a label of its own,
  `hybridinference/research-samples-cursor/v1`, as the export links and the
  device cookies derive theirs, so every process opens every other's cursors
  and no other use of the secret shares the key;
- it seals a fixed-size position (the minute, as minutes since the epoch, and
  the row id) under a random 12-byte nonce, with a format byte and the
  experiment id as associated data: every cursor is 60 characters, two cursors
  of one position differ, and a cursor opens only for the experiment it was
  issued for;
- a cursor that does not open, or is not spelled exactly as it was issued,
  answers `400` (`invalid_request`, "Invalid cursor") as a malformed Admin
  cursor does, and so does every cursor issued before `JWT_SECRET_KEY`
  changed, or in the first format, which sealed the exact time: openEval
  starts again from the first page.

Dated to the minute, a page still told finer times in two ways. A sample's
`id` was its `experiment_results.id`, which one sequence draws for the whole
table when a sample's first arm is written: ids ordered a minute's samples, and
the gap between two counted the results every experiment wrote between them.
And a page ran in the exact order of `(created_at, id)`, so a sample's place
among its minute's others told when in the minute it was taken. A researcher
can send requests of their own at times they know, and two such markers on
either side of a sample would bracket its time. So a research page carries
neither:

- a sample's `id` is a keyed hash: the first 16 bytes of the HMAC-SHA256 of
  its row id (8 bytes, big-endian) and the experiment id, under a key derived
  from `JWT_SECRET_KEY` with the label `hybridinference/research-sample-id/v1`,
  written as 22 characters of unpadded base64url. It names the same sample on
  every page, differs between experiments, and tells neither order nor count.
  Changing `JWT_SECRET_KEY` changes every id;
- the pages run newest minute first and, within a minute, by those ids,
  highest first as strings compare; the row id would order two equal ids.
  Admin keeps the exact order and the row ids.

Dropping `id` would have served as well, since openEval does not read it.
openEval's maintainers chose to keep it, opaque: a reader can still name a
sample, in a report or across two reads of the pages, and learns nothing from
the name.

`ExperimentStore.list_samples_by_minute` pages in that order without a new
column. In one read-only snapshot it reads the cursor's minute whole, then the
newest rows older than it until the page is full, then the rest of the oldest
minute the page needs, all through `idx_experiment_results_experiment_time`,
and sorts what it read by minute, id and row id. Beyond the rows it returns, a
page so reads the rest of its first and last minutes and one row to tell that
more follow. But a minute holds every sample the experiment took in it,
declined ones included, and paging through a minute of N samples, L at a time,
reads and ranks the whole minute some N/L times, in the gateway's process.
Against a local PostgreSQL 15, a page of 200 took 11 to 19 milliseconds within
a minute of 2,000 samples, 24 to 32 within 5,000, 59 to 133 within 10,000 and
134 to 208 within 20,000; hashing 20,000 row ids alone took 77. So a page
orders no minute holding more than 5,000 samples that match its filters
(`MAX_MINUTE_SAMPLES`). A page that needs a fuller one answers `422`
(`minute_sample_limit`), with a message that openEval shows: narrow the page by
`outcome` or `version`. The pages of the newer minutes still come, the last of
them too, though the row that tells more follow falls in the full minute.
Ranking in SQL would not have lifted the limit: PostgreSQL's `sha256` computed
the same HMAC for 20,000 rows in about 40 milliseconds, every page would still
read its minute whole, and a key derived from `JWT_SECRET_KEY` would travel to
the database. The other way, a stored random rank and the minute as columns
under an index on `(experiment_id, minute, rank)`, would page in SQL alone, at
the price of an index entry for every sample written, on the path of users'
requests, for a read that runs when a researcher opens a page, and of a
migration that fills both columns for the rows already stored. That index is
the step that removes the limit, should an experiment come to take more than
5,000 samples in a minute.

A pass through the pages returns every sample recorded before its first page
exactly once. One recorded during the pass comes on a later page when its
minute is older than the cursor's, or is the cursor's and its id falls below
the cursor's; otherwise the pass misses it. Most samples are recorded in the
newest minute, so a pass may miss some of that minute's, as a pass by exact
time misses every sample newer than its cursor. That a sample shows up on a
later page tells a reader no more than polling does.

Minute precision bounds what each answer carries, not what a caller learns by
asking often. One that polls can tell to within its polling interval when a
sample first appears, which is when its first arm finished (the sample carries
that arm's latency), and when a sample leaves a window of `hours` ending now.
See section 10.

What a researcher's endpoint receives is set by the route's adapter. An
OpenAI-compatible route, the only kind documented for researchers' endpoints,
builds its body from a fixed list of fields (messages, the upstream model name,
sampling parameters, tools, response format) and sends no client header, so a
client's `user` and `metadata` and its credentials never reach the endpoint.
With a prompt variant the messages carry the experiment's text as well, added
as [Experiments](2026-12-06-experiments-design.md) section 8.1 describes, while
the user's own request goes to production as they sent it. openEval's
end-to-end check asserts both against a fake endpoint.

## 7. Threats

| Threat | Bound |
|---|---|
| A stolen research credential | Creates stopped `oe-` experiments (at most 20), stops and deletes research experiments, reads their measurements. Cannot start one, reach other experiments or read content. Expiry, rotation, audit; removal applies within 30 seconds |
| A compromised openEval | The same, plus identity tokens whose audience is `openeval`, which the cloud agent refuses and the gateway does not accept as credentials |
| A hostile researcher endpoint | Receives consenting users' prompts at the experiment's rate, within its caps. Its answers never reach users; a slow or hanging endpoint is bounded by `timeout_s`, the in-flight caps and backoff ([Experiments](2026-12-06-experiments-design.md), section 6) |
| An instruction that turns what users ask into measurements | A prompt change can make what the target measures depend on what a user asked: "Answer in one word if this is about health" would let output token counts tell openEval which samples were about health. It matters on a route the operator runs, where a researcher reads only measurements; a researcher's own endpoint receives the prompts anyway. The text is at most 2,000 characters for each place; Admin's table and the start confirmation show it and say a researcher wrote it, so the administrator reads it before anything runs; while the experiment runs, openEval cannot change it (the research API replaces only stopped experiments) and a change in Admin is a widening the administrator confirms; the audit records it. Nothing refuses such an instruction mechanically (section 10) |
| An administrator's mistake | The policy holds on Admin saves; no `oe-` id can be created in Admin; a start asks for confirmation |
| A code replayed across clients | Codes are bound to their client and callbacks; the exchange burns a mismatched code |
| Re-identifying a sample by its time | Every answer dates samples to the minute, and the samples' cursor is sealed; a caller that polls still learns more (section 6) |
| Ordering samples within a minute | A sample's id is a keyed hash in place of its row id, and a minute's samples run in the order of those ids, so neither tells which sample came first or how many results fell between, even beside requests a researcher sent at known times (section 6) |
| Loading the gateway by paging samples | A page reads and ranks only the minutes it needs, and none holding more than 5,000 samples that match; a page that needs a fuller one answers `422` (section 6) |

## 8. Console

The authorize page names openEval and scopes the Cloud Agent's access policy to
the cloud agent (section 2). The audit log labels the `service` actor
**Service credential**. Admin → Experiments marks `oe-` rows **Research
(openEval)**. The two settings have labels on the Settings page.

## 9. Delivery

One change: the shared operations module and a thin Admin router; the policy;
the credential; the research API and schemas; the identity clients; the
`service` audit actor; the console pieces; the public path; and the docs. No
migration.

Tests: the policy rules; the credential (fails closed, expiry, every entry
compared, `404` when unconfigured); the research API (stopped-only saves, start
refused, a running experiment not replaced, `oe-` only, consent required, the
limit of 20, administrator filters kept and a concurrent change refused, stop,
delete, audit); the projections with sentinels; the Admin `oe-` rules; identity
per client (audience, callbacks, no cross-client exchange, an unconfigured
client refused without burning the code); the router-level guard; and the
console labels and authorize page. The follow-up that coarsened times added:
samples and a summary's versions dated to the minute while Admin keeps the
exact times and its cursor; a cursor that pages through every sample, to the
microsecond, and holds no time in any form a test could decode; a new cursor
each time; and a `400` for a changed cursor, one issued for another experiment,
Admin's format, or one from before `JWT_SECRET_KEY` changed. The follow-up that
made ids opaque added: pages of every size return every sample exactly once, in
one order, while Admin keeps its exact order and row ids; within a minute the
samples run by id, highest first, an order that follows neither time nor row id
and changes with the key; ids are 22-character strings that hold no form of the
row id, the same on every page and different for another experiment or key; a
cursor in the first format answers `400`; no sample is read without
`JWT_SECRET_KEY`; a page that needs a minute past the limit answers `422` and
says how to narrow it; one function names a page's samples and orders them;
and, against PostgreSQL, pages through dense minutes, two samples in one
microsecond, the outcome and version filters, and a window that starts within
a minute return each sample once, in that order, a minute of 5,000 samples
pages whole and one sample more is refused, and only the pages that need a
minute past the limit are refused, unless narrowed. The follow-up that lets a
proposal change the shadows' prompt added: a `PUT` with `prompt` stores a
prompt variant under the same policy, and a replacement without it an engine
variant; a change with no text, only whitespace, more than 2,000 characters,
an unknown place or an unknown key is refused and stores nothing; the policy
refuses a prompt variant without a `route_id`; the projection carries
`variant_kind` and `prompt`, whose fields the allowlist pins; and an
administrator starts a research prompt experiment through the confirmation.

The end-to-end check runs from openEval against a local gateway with fake
providers: sign-in, a proposal stored stopped, the refusals above, a start by
an administrator, traffic from a consenting and a non-consenting user streamed
and not (users get production's answers, only consenting traffic reaches the
endpoint and carries no `user` or `metadata`, one `api_logs` row per request,
spend moves by the user's own cost), results without text or ids, and a stop.
Since the prompt change, the proposal adds "Be concise." to the last user
message, and the check asserts that the endpoint receives each consenting
prompt with that text added and that production receives it as the user sent
it.

## 10. Open questions

1. **The research terms.** The default research terms (pull request #2011) say all data
   will be anonymized before it is used for research or released. A
   researcher's endpoint receives consenting users' prompts as written, under
   a data use agreement and an ethics approval, which those words do not
   cover. The decision of 2026-12-07 keeps that design and changes the terms
   separately. Until a deployment's terms allow it, its operators must not
   register researchers' endpoints, and research experiments go only to
   engines the operator runs; the operator page says so at the top. Not
   built: redacting prompts before a shadow, which would change what an
   experiment measures.
2. **The agreement's text.** openEval ships a placeholder data use agreement;
   the text needs counsel before any researcher signs it.
3. **Which route kinds may be a researcher's endpoint.** Only an
   OpenAI-compatible route is documented and checked (section 6). Other
   adapter kinds are not reviewed for what they forward, and the policy does
   not yet refuse them as a research target.
4. **Organization members.** Should research experiments leave out the
   members of organizations, whose terms may differ, by default? Today an
   administrator adds `exclude_organizations` by hand.
5. **Costs.** A research experiment's shadows are paid by the deployment,
   bounded by its caps; there is no per-researcher accounting.
6. **Trace replay.** openEval's next stage replays stored traffic, which needs
   stored text under the agreement. The policy forbids `store_text` today, and
   a different contract would decide where such text lives and who reads it.
7. **Timing by polling.** An answer tells no sample's time finer than the
   minute, not in its times, its ids, its order or its cursor, but a caller
   that polls the pairs, or pages through them while samples are recorded,
   can still time when a sample appears, or leaves a window of `hours`, to
   within its polling interval (section 6). Not built:
   holding a sample back until its minute has passed, cutting the windows'
   edges to the minute, or limiting how often openEval may read.
8. **Instructions that turn what users ask into measurements.** A prompt
   change on a route the operator runs can make a sample's measurements depend
   on what its user asked (section 7). Only the administrator's reading before
   the start bounds that today. Not built: refusing prompt changes on routes
   the operator runs, sending openEval only the summary of a prompt
   experiment and not its samples, or offering only instructions an
   administrator has reviewed.
