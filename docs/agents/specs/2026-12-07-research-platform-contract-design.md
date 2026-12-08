# Research platform contract: openEval proposes, administrators start

Status: accepted 2026-12-07, implemented in the change that adds this record.
For what exists now, see
[Research Platform](../../developer/research-platform.md). It builds on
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

The console's `/authorize` page knows `openeval` by name. It used to apply the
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
| `GET /experiments/{id}/summary`, `/pairs` | Projections; the summary never forces a refresh past the 20-second cache |

The work is in `serving/servers/routers/experiment_control.py`, which the Admin
router now shares: describe, save, stop, delete, summary and pairs. A save
takes an `actor` (name and audit writer), a `confirm` callback for a widening
and a `vet` callback that runs with the stored rows, after every other check.
Admin passes its administrator confirmation; the research API passes one that
refuses every widening (`403`, `research_cannot_start`). One implementation
means the two cannot drift on what a widening is. The research API is not an
operator's surface, so every refusal it passes on carries a message the gateway
wrote: the shared operations' own, or a field check's (`ExperimentFieldError`,
which `scrub_error_for_user` lets through), never another exception's text.

A `PUT` takes only the fields a researcher chooses: name, notes, source model,
target (`model`, `route_id`), rate, sampling unit, stream, source, prompt
length and surfaces, caps (a daily request cap required) and expiry, at most
30 days ahead. The gateway sets the policy's fields and `stopped`, and keeps
the stored row's salt (a new experiment gets a new one) and its role, user,
project and organization filters, which belong to administrators. It refuses, in order: an id that is not `oe-`
(`404`), a deployment that does not collect research consent (`409`), an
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

Never sent: prompt, answer and text flags; `user_id`, `credential_owner_id`,
`primary_request_id`, `shadow_request_id`; roles and the role, user, project
and organization filters; error text and `metadata`; administrators' account
ids (`created_by`, and `updated_by` reduced to `research_platform` or
`administrator`); endpoint ids, `served_model_id` and the `primary_endpoint`
breakdown; the salt; isolation counts and shadow endpoints. There is no
endpoint for one sample's text.

What a researcher's endpoint receives is set by the route's adapter. An
OpenAI-compatible route, the only kind documented for researchers' endpoints,
builds its body from a fixed list of fields (messages, the upstream model name,
sampling parameters, tools, response format) and sends no client header, so a
client's `user` and `metadata` and its credentials never reach the endpoint.
openEval's end-to-end check asserts this against a fake endpoint.

## 7. Threats

| Threat | Bound |
|---|---|
| A stolen research credential | Creates stopped `oe-` experiments (at most 20), stops and deletes research experiments, reads their measurements. Cannot start one, reach other experiments or read content. Expiry, rotation, audit; removal applies within 30 seconds |
| A compromised openEval | The same, plus identity tokens whose audience is `openeval`, which the cloud agent refuses and the gateway does not accept as credentials |
| A hostile researcher endpoint | Receives consenting users' prompts at the experiment's rate, within its caps. Its answers never reach users; a slow or hanging endpoint is bounded by `timeout_s`, the in-flight caps and backoff ([Experiments](2026-12-06-experiments-design.md), section 6) |
| An administrator's mistake | The policy holds on Admin saves; no `oe-` id can be created in Admin; a start asks for confirmation |
| A code replayed across clients | Codes are bound to their client and callbacks; the exchange burns a mismatched code |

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
console labels and authorize page.

The end-to-end check runs from openEval against a local gateway with fake
providers: sign-in, a proposal stored stopped, the refusals above, a start by
an administrator, traffic from a consenting and a non-consenting user streamed
and not (users get production's answers, only consenting traffic reaches the
endpoint and carries no `user` or `metadata`, one `api_logs` row per request,
spend moves by the user's own cost), results without text or ids, and a stop.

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
