# API Key Authorization

This page is for an operator who wants to let an application, such as an agent
or a chat client, create an API key on a user's own account, and for the
developer of that application. After reading it you can turn the feature on
for an application and implement the three steps the application takes.

The user approves the application in the console, signing in or creating an
account on the way, and the application receives an ordinary API key on that
user's account. The key spends the account's quota, and the user can revoke it
like any other key. The flow is OAuth 2.0 with PKCE, with the parameters and the
response of OpenRouter's PKCE key flow and `S256` as the only challenge method.

## Turn it on for an application

1. Ask the application for its callback URL: the address on its server that
   the user's browser returns to, such as
   `https://app.example.org/connections/callback`.
2. Add it to the `API_KEY_AUTHORIZATION_CALLBACKS` setting, under
   **Admin → Settings → Integrations**. The setting is a comma-separated list
   of callback URLs, one or more for each application.

Changes apply without a restart. Saving the setting asks the administrator to
confirm, as other security settings do. An empty list turns the feature off:
the consent page and every endpoint refuse.

A callback is matched on its scheme, host, port and path, which must equal an
entry exactly. Its query string belongs to the application and is not
compared. Each entry must:

- use `https`, or `http` for `localhost` and `127.0.0.1` only;
- have no query string, fragment or user information;
- name its host with letters, digits, hyphens and dots.

## Reserve models for an application

A deployment can offer some models through one application and nowhere else:
for example, models that users reach through a coding agent but not with a key
they create themselves.

Reserve a model under **Admin → Routing → Models → Reserved Models**. The
section lists every model, with one column for each application listed in
`API_KEY_AUTHORIZATION_CALLBACKS`: tick the applications a model is reserved
for, untick them all to open it again, and save. Saving asks you to confirm, as
for any security setting. An application whose callback was taken off the list
can still be unticked, but no longer ticked.

The section writes the `API_KEY_AUTHORIZATION_RESERVED_MODELS` setting, which
you can also edit directly under **Admin → Settings → Integrations**. It is a
comma-separated list of `<application>=<model>` pairs:

```text
app.example.org=model-a, app.example.org=model-b
```

- The application is its callback's host, as the consent page shows it and as
  its keys are named: `app.example.org`, or `localhost:3000` when the callback
  has a port that is not its scheme's default.
- The model is its canonical id, not an alias. An alias follows its model.
- To reserve a model for several applications, give it one entry for each.

Then give the application a secret, in the
`API_KEY_AUTHORIZATION_APPLICATION_SECRETS` setting beside it: a
comma-separated list of `<application>=<secret>` pairs. A secret is at least
32 printable characters, without spaces or commas; `openssl rand -hex 32`
makes one. Hand it to the application's operator, who stores it on the
application's server only.

A request reaches a reserved model when it carries both:

- an API key the application created through API key authorization, which
  the exchange records on the key and an administrator's key metadata cannot, and
- the application's secret, in the `X-Application-Secret` header.

Every other request is answered as for a model that does not exist: the
application's key without the secret, another key of the same account, the
playground and the rest of the console, and an anonymous request. The model is
also left out of the public statistics, and it cannot be used in a batch.

The key alone is not enough because its user can read it, on the API keys page
and wherever the application runs the user's code beside it. Copied into
another program, the key still reaches every other model its account may use,
and none of the reserved ones.

Every user of the application reaches a reserved model, whatever their role.
So a model kept for internal accounts can be offered to all of the
application's users and to nobody else: reserve it and leave its
`required_role` as it is. Removing the reservation returns the model to that
role. Everything else still applies to the application's requests: the
account's quota, its disabled models and every allowlist.

Changes apply without a restart, and saving either setting asks the
administrator to confirm: a reservation gives the model to every user of its
application, and removing one gives the model to every caller its role allows.
Creating a model under a reserved id in **Admin → Routing** asks for the same
confirmation even when the model is for administrators only, and the admin
token, which cannot confirm, creates no such model. An entry that names no
application, which only an environment value can hold, keeps its model from
everyone. An application with no secret reaches no reserved model.

To replace a secret, list the new one beside the old, change the application,
then remove the old one.

The application must do its part:

- Offer the model. Add its id wherever the application lists the models of
  this gateway.
- Send the secret from its own server, on every request for a reserved model
  and on the model listings it reads, and never give it to a user, a browser
  or code the user controls.

## Make accounts for an application's users

An application can also have the gateway make an account for each of its own
users, so that they never see the console: for example, an agent service that
sets up models for its users in one click. The application's server asks for a
key, and the gateway answers one on the account it made for that user, making
it the first time.

To turn it on for an application:

1. Give it a secret in `API_KEY_AUTHORIZATION_APPLICATION_SECRETS`, as for
   reserved models, named by the host of its callback.
2. Add that host to `API_KEY_AUTHORIZATION_ACCOUNT_APPLICATIONS`, under
   **Admin → Settings → Integrations**.
3. Check `API_KEY_AUTHORIZATION_ACCOUNTS_PER_HOUR`: how many accounts each
   application may have made in an hour, 60 unless set. Accounts it already
   made still get keys past it, and 0 makes no new one.

From the application's server:

```text
POST /v1/auth/application-accounts
X-Application-Secret: <secret>
Content-Type: application/json

{"application": "<callback host>", "handle": "<handle>"}
```

The handle stands for one of the application's users: 32 to 128 URL-safe
characters (`A`–`Z`, `a`–`z`, `0`–`9`, `-` and `_`), random, made for this
alone and sent unchanged every time. The gateway binds each handle to the
account it made for it and comes back to that account on every later request.
It never matches a handle to an email or to any other account, and stores only
the handle's SHA-256.

A `200` answers `{"key": "<API key>"}`. The key is an ordinary key on that
account, labelled with the application as a key from the consent page is, so
it reaches the models reserved for the application. Each request revokes the
account's earlier keys for the application: the application holds one, the
newest.

The account is active, with the role and quota new accounts get. It has no
email, password or phone, so nobody signs in to it, and its login name starts
with `app-`. It confirmed nothing at sign-up, so none of its requests is
exported for research. Suspend or delete it like any other account, and the
application gets no key for its handle. Once the account is permanently
deleted, the handle gets a new account the next time it is asked for.

Errors are JSON in OAuth's shape:

| Status | `error` | Meaning |
|---|---|---|
| 400 | `invalid_request` | The handle is missing, or is not 32 to 128 URL-safe characters |
| 401 | `invalid_client` | The application is not listed, or the secret is wrong |
| 403 | `access_denied` | The account may not create keys, for example because it was suspended |
| 404 | `not_configured` | No application is listed |
| 409 | `key_limit_reached` | The account already holds the most active API keys it may |
| 429 | `account_limit_reached` | The application made as many accounts this hour as it may |
| 429 | `rate_limited` | Too many failed requests came from this address. Wait as long as `Retry-After` says |

Until first-run setup has made the administrator, it answers 503, as sign-up
does: the first account must be the administrator's.
