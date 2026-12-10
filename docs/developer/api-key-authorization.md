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

## What the user sees

The application sends the browser to the console's consent page,
`<FRONTEND_URL>/authorize/key`. The page names the application by its
callback's host, never by a name the application supplies, and says that the
application will hold an API key on the user's account. The user chooses
**Allow** or **Cancel**.

- A user who is not signed in goes through the sign-in page and comes back. A
  new user can create an account on the way.
- The account must be active and its email address verified. A user whose
  address is not verified is asked to verify it on the page.
- With several accounts signed in on the browser, the user picks one.

The key is created in the account's Default project, named after the
callback's host, with a note that API key authorization created it. It is
listed on the user's API keys page, where it can be revoked.

## Implement the application

### Send the user to the consent page

Make a random code verifier and keep it in the user's session: 43 to 128
characters of letters, digits, `-`, `.`, `_` and `~`. The code challenge is the
SHA-256 of the verifier, base64url-encoded without padding, which is 43
characters long. Then send the browser to:

```text
<FRONTEND_URL>/authorize/key?callback_url=<callback>&code_challenge=<challenge>&code_challenge_method=S256
```

URL-encode the callback. Put your own state, such as a CSRF token, in the
callback's query string: it comes back unchanged. The callback must not carry
a `code` or `error` parameter of its own.

### Receive the answer

The browser returns to the callback with one parameter appended to its query
string:

- `code=<code>` when the user allowed the request;
- `error=access_denied` when the user cancelled.

The code can be exchanged once, within three minutes.

### Exchange the code for the key

From the application's server:

```text
POST /v1/auth/keys
Content-Type: application/json

{"code": "<code>", "code_verifier": "<verifier>", "code_challenge_method": "S256"}
```

A `200` answers `{"key": "<API key>", "user_id": "<account id>"}`. The key is
returned this once, so store it. The request carries no credential of the
application's: the verifier proves it started the flow. It works on the gateway
directly and through the console's `/v1` path.

Errors are JSON in OAuth's shape, `{"error": "...", "error_description": "..."}`:

| Status | `error` | Meaning |
|---|---|---|
| 400 | `invalid_request` | The body is malformed: no code, a verifier of the wrong length or characters, or a method other than `S256` |
| 400 | `invalid_grant` | The code is unknown, expired or already used, the verifier does not match, or the callback was taken off the list. Start again from the consent page |
| 403 | `access_denied` | The account may no longer create keys, for example because it or its [organization](organizations.md) was suspended |
| 404 | `not_configured` | This gateway does not offer API key authorization |
| 409 | `key_limit_reached` | The account already holds the most active API keys it may |
| 429 | `rate_limited` | Too many failed exchanges came from this address. Wait as long as `Retry-After` says |

Each code gets one exchange attempt, whatever its outcome.

## Security

- A code is random, stored only as a hash, valid for three minutes and spent
  by its first exchange attempt.
- PKCE binds a code to the application that started the flow. A code read from
  a log or a browser history cannot be exchanged without the verifier.
- Only a listed callback receives a code or a cancellation. The consent page
  checks the request with the gateway before it shows anything, and sends the
  browser only to an address the gateway built.
- The key belongs to the user's own account and spends its quota. Revoking it
  on the API keys page cuts the application off.
- An administrator who suspends an account's API keys or gives them an expiry
  (`PATCH /admin/api-keys/{user_id}`) does so for the account: while its keys
  are suspended, or once their expiry has passed, neither flow gives it a key,
  and a key it gets expires no later than they do.
- Failed exchanges are limited for each client address.
- A reserved model needs the application's secret as well as its key, so a key
  the user copies out of the application does not reach it. The gateway cannot
  tell which program the application's server sends a request for: an
  application that relays whatever its users run reaches the model for them.
- An application that may make accounts can have one made for any handle, so
  its secret is a credential for that too: it stays on the application's
  server, and one that leaks is replaced as a reserved model's secret is. A
  request with a wrong secret counts against the client address, as a failed
  exchange does.
