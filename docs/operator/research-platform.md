# Research Platform

If you'd like outside researchers to run [experiments](experiments.md) on your
gateway, openEval, the research platform, is how they do it. This page walks
you through connecting openEval to the gateway, registering a researcher's own
endpoint, and starting the experiments openEval proposes.

openEval is a separate service with its own database. Researchers sign in to it
with their account on this gateway, apply, agree to a data use agreement and
propose experiments. The gateway runs those experiments in shadow, on the
requests of users who consented to research use, and openEval reads their
measurements. openEval proposes an experiment; only you, a gateway
administrator, start it.

```{warning}
An experiment whose target is a researcher's own endpoint sends that endpoint
the prompts of consenting users as they wrote them. The research terms the
gateway shows by default say that all data will be anonymized before it's used
for research or released, and that doesn't cover this. Register a researcher's
endpoint only once your terms of service and research consent allow researchers
to receive prompts under a data use agreement. Until then, send research
experiments only to engines your own team runs.
```

## What the research platform may do

openEval acts only on **research experiments**, whose ids start `oe-`. With
its credential, it can:

- create a research experiment, always stopped, and replace one while it's
  stopped. Its shadows get the user's prompt as written, or with the
  researcher's text added, such as "Be concise." after the user's message (a
  [prompt variant](experiments.md#prompt-variants));
- stop and delete research experiments;
- read whether the gateway takes research experiments, the account that signs
  in to openEval, the models and routes an experiment could use, and the
  measurements of research experiments.

It can never start an experiment or make one run more. It never reads a user's
prompt, an answer, or anything that names a user, a request or an endpoint.
Only an administrator starts a research experiment, in **Admin → Experiments**,
and only an administrator registers a researcher's endpoint.

## Turn it on

1. Turn on research consent: `signup_research_consent`, on the Sign-up tab
   (see [Distribution Customization](distribution-customization.md)). Without
   it, the gateway takes no research experiment.
2. Give openEval a credential for the research API, in
   `RESEARCH_PLATFORM_CREDENTIALS` ([The credential](#the-credential)).
3. Let researchers sign in to openEval with their accounts here: set
   `IDENTITY_JWT_PRIVATE_KEY`, if the cloud agent hasn't already, and list
   openEval's callback URL in `IDENTITY_OPENEVAL_REDIRECTS`
   ([Signing in](#signing-in)).

You'll find the settings for steps 2 and 3 under
**Admin → Settings → Integrations**, and a change to them applies without a
restart. openEval reaches the research API at `/internal/research` on the
console's address, which forwards it to the backend; see the
[public path table](../developer/public-path-table.md).

### The credential

`RESEARCH_PLATFORM_CREDENTIALS` stores only the SHA-256 of each token.
Generate a token, give it to openEval's operator for openEval's own secret
store, and put only its hash here:

```bash
TOKEN="oer_$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
printf %s "$TOKEN" | sha256sum   # the 64 hex digits go into "sha256"
```

```json
[{"id": "openeval-1",
  "sha256": "<64 hex digits>",
  "expires_at": "2027-06-30T00:00:00Z"}]
```

openEval sends the token as `Authorization: Bearer <token>`. The list has a few
rules, and a list the gateway can't read is refused when you save it:

- Tokens shorter than 32 characters are refused.
- `expires_at` needs an explicit offset.
- Ids and hashes are unique.
- The list holds at most 16 credentials.

Credentials fail closed:

| Situation | Answer |
|---|---|
| The list is empty | `404` (`research_api_not_configured`) |
| The token isn't listed, or has expired | `401` (`unauthorized`) |
| The process can't confirm its configuration is current, because settings were last read more than 30 seconds ago | `503` (`research_auth_unavailable`): it accepts no token |

So a credential you remove stops working everywhere within about 30 seconds.

To rotate, add the new credential beside the old one, give openEval the new
token, then remove the old entry.

### Signing in

openEval is an identity client of its own, `openeval`, beside the cloud
agent's `cloud-agent`. A researcher signs in with OAuth 2.0 and PKCE:

1. openEval sends the browser to the console's `/authorize` page with
   `client_id=openeval`, a `redirect_uri` listed in
   `IDENTITY_OPENEVAL_REDIRECTS`, an `S256` `code_challenge` and a `state`.
2. The console signs the user in, asks them to approve, and returns a one-time
   code to the callback.
3. openEval exchanges the code at `POST /v1/identity/token`, with its verifier,
   for an identity token. It checks the token against the key at
   `GET /v1/identity/jwks`: the issuer (`IDENTITY_ISSUER`, or else the
   gateway's base URL), the audience `openeval`, and the expiry ten minutes on.

Each client's codes go only to that client's own callbacks, and its tokens
name it as their audience. So a code issued for the cloud agent can't be
redeemed by openEval, and the other way round. The Cloud Agent's access policy
decides which accounts may use the cloud agent; it doesn't limit who signs in
to openEval.

openEval's token also carries the account's email address, if it's verified,
so openEval learns an address only when its owner signs in. The cloud agent's
tokens carry the account id alone.

openEval then reads the account at `GET /internal/research/users/{user_id}`.
The answer says whether the account exists and may sign in now, and whether
it's an `administrator`: an active account with the `admin` role, which
openEval lets review researchers' applications. For any account id, the answer
carries nothing else of the account: not its email address, role or status.

openEval keeps the address from the account's latest sign-in. It learns of a
changed address, or drops one that's no longer verified, only at the account's
next sign-in.

## The research policy

Every save of a research experiment keeps these values, whether openEval or an
administrator makes it. A save that breaks one answers `422` and names the
field.

| Field | Value | So that |
|---|---|---|
| `filters.research_consent_only` | `true` | Only the requests of users who consented to research use are copied, and only those sent at or after their consent |
| `store_text` | `false` | No prompt or answer is stored |
| `allow_shared_capacity` | `false` | Shadows never share a provider key or an engine with users' requests |
| `priority` | `lowest` | Shadows go upstream at the lowest priority |
| `variant.target` | `mode: route`, with a `route_id` | Shadows go to one named route |
| `caps.daily_requests` | set | Each experiment has a daily request cap |

The policy is the same for both kinds of variant. The text a prompt variant
adds is the researcher's own, and no rule reads it, so you read it before you
start the experiment
([Starting a research experiment](#starting-a-research-experiment)).

A few more rules apply to research experiments:

- A deployment holds at most 20 of them. Creates made at the same moment can't
  pass that limit together.
- Admin creates none: saving a new experiment whose id starts `oe-` answers
  `400`.
- An administrator can narrow a research experiment by role, user, project or
  organization, and a later replacement from openEval keeps those filters.

## Targets

A research experiment sends its shadows to one route, either:

- a route your team runs, at weight `0`, of a model users reach, sharing no
  provider key or engine with a route that serves users; or
- the route of a model only administrators may use, registered for a
  researcher's own endpoint (see the warning at the top of this page).

`GET /internal/research/targets` lists the routes that qualify. It also lists
every route of an administrators-only chat model, with the reason it can't be a
target if it can't. In openEval, a reviewer links a researcher's endpoint to
one of these routes, and the researcher proposes experiments on it.

### Registering a researcher's endpoint

Register an endpoint only after the researcher's application, data use
agreement and ethics approval are accepted in openEval, and only once your
terms allow it.

1. In openEval, reveal the endpoint's key. openEval shows it once; the
   researcher's server must accept that key and no other.
2. In **Admin → Routing → Providers**, add the endpoint as an OpenAI-compatible
   provider, with its Base URL and that key.
3. In **Admin → Routing → Create model**, create a model for the endpoint,
   such as `research-<name>`, with required role `admin` and one route on that
   provider, and verify the route.
4. In openEval, link the endpoint to that route.

For each request an experiment copies, the endpoint receives what the gateway
sends any OpenAI-compatible route:

- the messages, images included (for a prompt variant, with the experiment's
  text where it says);
- the route's upstream model name;
- the sampling parameters, tools and response format;
- the endpoint's key as a bearer token.

The client's `user` and `metadata` fields, its API key and its headers aren't
sent. The endpoint's answer is thrown away after it's measured, and users never
see it.

When a researcher's access ends, openEval stops their experiments. Delete the
model and the provider in Admin.

## Starting a research experiment

openEval saves every proposal stopped. In **Admin → Experiments**, a research
experiment is marked **Research (openEval)**. Check its source model, target,
rate and caps, then start it as you would any other experiment: the start asks
you to confirm ([Starting and stopping](experiments.md#starting-and-stopping)).
As with every experiment, nothing runs while experiments are switched off.

A prompt variant also adds the researcher's text to each shadow's prompt. The
table shows the text, and the start confirmation shows it in full. Read it as
you would a query against your users' data.

Here's the risk: an instruction can make what the target measures depend on
what a prompt says. "Answer in one word if the message is about health" would
make answer length reveal the topic of each prompt, which openEval reads in the
samples. Start only an instruction that asks the same of every prompt, such as
"Be concise.". The text can't change while the experiment runs: openEval can't
replace a running experiment, and your own change asks you to confirm it.

While an experiment runs:

- openEval can stop or delete it, but not replace it (`409`,
  `experiment_running`);
- a proposal that would start or widen an experiment answers `403`
  (`research_cannot_start`);
- your own edits keep the research policy as well;
- `ADMIN_TOKEN` stops and deletes research experiments as it does any other.

Saves, stops and deletions by openEval are audited as `experiments.create`,
`.update`, `.stop` and `.delete`, with the actor type `service` and the
credential's id in the details. The experiment records
`research:<credential id>` as the account that last saved it.

## What the research platform reads

Experiments and their results reach openEval as allowlists of fields:

- each experiment's settings and state, its warnings and its spend today;
- the summary's counts, outcomes, success rates, metrics with their confidence
  intervals, identical answers, cost, declines, shadow statuses, breakdowns by
  API and stream mode, and time series;
- for each sample, both arms' measurements.

Each experiment includes its `variant_kind` (`engine` or `prompt`) and, for a
prompt variant, the text it adds (`prompt`): the experiment's own text, not a
user's.

Never included: users' prompts or answers, user and credential owner ids,
request ids, roles, the role, user, project and organization filters, error
text, request metadata, administrators' account ids, endpoint ids and the
breakdown by endpoint, and the sampling salt. No endpoint returns one sample's
text.

### Times and sample ids

Times are to the minute. Each sample's `created_at` is cut to the minute the
request was sampled in, and so are a summary's `first_at` and `last_at`, the
first and newest sample of each version. Why: together with a request's size,
API and stream mode, an exact time could single out who sent it. Admin shows
the exact times.

Nothing else in a page of samples reveals a finer time:

- A sample's `id` is opaque: a string the gateway derives from the experiment
  and the sample under a key of its own. It names the same sample on every
  page. Unlike the row ids Admin shows, two ids tell neither which sample was
  taken first nor how many results the gateway wrote between them.
- Pages run newest minute first and, within a minute, from the highest id to
  the lowest, not by time.

Without `JWT_SECRET_KEY` the gateway reads no samples and answers `503`
(`unavailable`).

### Paging through samples

A page orders each minute it needs whole, so a minute may hold at most 5,000
samples that match the page's filters. A page that needs a fuller one answers
`422` (`minute_sample_limit`); narrow it with `outcome` or `version`.

One pass through the pages returns every sample recorded before its first page
exactly once. A sample recorded during the pass, as the newest minute's are,
may come on a later page or not at all.

The cursor that pages through samples is sealed: the gateway encrypts and
authenticates it under another key it derives from `JWT_SECRET_KEY`. So it
reveals nothing, a sample's time included, and openEval passes it back
unchanged. These cursors answer `400` (`invalid_request`); start again from the
first page:

- a cursor that was changed, or issued for another experiment;
- one issued before `JWT_SECRET_KEY` changed;
- one issued by a gateway that ordered samples otherwise.

Changing `JWT_SECRET_KEY` also gives every sample a new id.

## Research API

Every endpoint is under `/internal/research` and needs the research
credential. Errors answer as `{"error": {"type": ..., "message": ...}}`.

| Endpoint | Purpose |
|---|---|
| `GET /status` | Whether the gateway takes research experiments (`research_consent_collected`), whether experiments are on, how many research experiments it holds and runs, and the limits |
| `GET /users/{user_id}` | An account: whether it exists and may sign in now, and whether it is an `administrator` |
| `GET /models` | The chat models users reach, which an experiment may copy |
| `GET /targets` | The routes an experiment may send shadows to, by model and route id, never where they go |
| `GET /experiments` | Every research experiment, whether it runs now and why not |
| `GET` / `PUT /experiments/{experiment_id}` | Read one; create a stopped one, or replace a stopped one |
| `POST /experiments/{experiment_id}/stop` | Stop one |
| `DELETE /experiments/{experiment_id}` | Delete one and its results |
| `GET /experiments/{experiment_id}/summary` | The comparison of its two arms: `hours` (`1`, `6`, `24`, `168` or `720`) and `version` |
| `GET /experiments/{experiment_id}/pairs` | Samples, newest minute first, each dated to the minute and named by an opaque `id`: `outcome`, `hours`, `version` and `limit` as in the [Admin API](experiments.md#admin-api), and a sealed `cursor` |

A `PUT` body holds `expected_version` (`null` to create), `name`, `notes`,
`source_model`, `target` (`model` and `route_id`), `rate`, `sample_by`,
`filters` (`stream`, `source`, `max_prompt_chars` and `surfaces`), `caps`
(`max_in_flight`, `daily_budget_usd`, `daily_requests` and `timeout_s`) and
`expires_at`, at most 30 days ahead. The gateway sets the rest as the research
policy requires.

An optional `prompt` makes the experiment a prompt variant: `system`, `user` or
both, each `{"at": "start" | "end", "text": ...}`, as in
[Prompt variants](experiments.md#prompt-variants). A replacement without
`prompt` sends the shadows the user's prompt again.

| Error type | Status | Meaning |
|---|---|---|
| `not_found` | `404` | No research experiment has this id; an id without `oe-` is never one |
| `research_consent_not_collected` | `409` | The deployment does not ask users for research consent |
| `conflict` | `409` | The experiment changed since `expected_version` was read, or was deleted |
| `experiment_running` | `409` | Stop the experiment before replacing it |
| `research_cannot_start` | `403` | The save would start or widen an experiment |
| `research_policy` | `422` | The save breaks the research policy |
| `research_experiment_limit` | `422` | The deployment already holds 20 research experiments |
| `minute_sample_limit` | `422` | A page of samples needs a minute holding more than 5,000 that match; narrow it with `outcome` or `version` |
