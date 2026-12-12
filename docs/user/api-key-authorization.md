# Getting API Keys for Your Application's Users

If you build an application, such as an agent or a chat client, that calls a
gateway on behalf of its users, you can get an API key on each user's own
gateway account instead of handing out one shared key. This page explains what
your users see, how to implement the flow, how to use models the gateway
reserves for your application, and how to get keys for accounts the gateway
makes for your users.

The usual flow works like this: your application sends the user to the
gateway's console, the user approves it there, signing in or creating an
account on the way, and your application receives an ordinary API key on that
user's account. The key spends the account's quota, and the user can revoke it
like any other key. The flow is OAuth 2.0 with PKCE, with the parameters and
the response of OpenRouter's PKCE key flow, and `S256` as the only challenge
method.

## Before you start

The gateway's operator turns the flow on for your application, as
[API Key Authorization](../operator/api-key-authorization.md) describes. Send
them:

- your callback URL: the address on your server that the user's browser
  returns to, such as `https://app.example.org/connections/callback`. It must
  use `https` (or `http` on `localhost` and `127.0.0.1` only), and have no
  query string, fragment or user information.

If you'll use reserved models or let the gateway make accounts for your users,
the operator also gives you a secret. Keep it on your server only.

## What the user sees

Your application sends the browser to the console's consent page,
`<FRONTEND_URL>/authorize/key`. The page names your application by its
callback's host, never by a name your application supplies, and says that the
application will hold an API key on the user's account. The user chooses
**Allow** or **Cancel**.

- A user who isn't signed in goes through the sign-in page and comes back. A
  new user can create an account on the way.
- The account must be active and its email address verified. A user whose
  address isn't verified is asked to verify it on the page.
- With several accounts signed in on the browser, the user picks one.

The key is created in the account's Default project, named after the
callback's host, with a note that API key authorization created it. It's
listed on the user's API keys page, where the user can revoke it.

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

The browser returns to your callback with one parameter appended to its query
string:

- `code=<code>` when the user allowed the request;
- `error=access_denied` when the user cancelled.

You can exchange the code once, within three minutes.

### Exchange the code for the key

From your application's server:

```text
POST /v1/auth/keys
Content-Type: application/json

{"code": "<code>", "code_verifier": "<verifier>", "code_challenge_method": "S256"}
```

A `200` answers `{"key": "<API key>", "user_id": "<account id>"}`. The key is
returned only this once, so store it. The request carries no credential of
your application's: the verifier proves that you started the flow. It works on
the gateway directly and through the console's `/v1` path.

Errors are JSON in OAuth's shape, `{"error": "...", "error_description": "..."}`:

| Status | `error` | Meaning |
|---|---|---|
| 400 | `invalid_request` | The body is malformed: no code, a verifier of the wrong length or characters, or a method other than `S256` |
| 400 | `invalid_grant` | The code is unknown, expired or already used, the verifier does not match, or the callback was taken off the list. Start again from the consent page |
| 403 | `access_denied` | The account may no longer create keys, for example because it or its [organization](../operator/organizations.md) was suspended |
| 404 | `not_configured` | This gateway does not offer API key authorization |
| 409 | `key_limit_reached` | The account already holds the most active API keys it may |
| 429 | `rate_limited` | Too many failed exchanges came from this address. Wait as long as `Retry-After` says |

Each code gets one exchange attempt, whatever its outcome.

## Use a reserved model

The operator can reserve models for your application: users reach them through
your application and nowhere else. A request reaches a reserved model only
when it carries both:

- an API key your application got through this flow, and
- your application's secret, in the `X-Application-Secret` header.

Anything else gets the answer for a model that doesn't exist. The key alone
isn't enough because its user can read it, on the API keys page and wherever
your application runs the user's code beside it.

For your part:

- Offer the model. Add its id wherever your application lists the models of
  this gateway.
- Send the secret from your own server, on every request for a reserved model
  and on the model listings you read, and never give it to a user, a browser
  or code the user controls.

## Get keys for accounts the gateway makes

If your users should never see the console, the operator can let the gateway
make an account for each of them instead. Your server asks for a key, and the
gateway answers with one on the account it made for that user, making the
account the first time:

```text
POST /v1/auth/application-accounts
X-Application-Secret: <secret>
Content-Type: application/json

{"application": "<callback host>", "handle": "<handle>"}
```

The handle stands for one of your users: 32 to 128 URL-safe characters
(`A`–`Z`, `a`–`z`, `0`–`9`, `-` and `_`), random, made for this alone and sent
unchanged every time. The gateway binds each handle to the account it made for
it and comes back to that account on every later request. It never matches a
handle to an email or to any other account, and stores only the handle's
SHA-256.

A `200` answers `{"key": "<API key>"}`. The key is an ordinary key on that
account, labelled with your application as a key from the consent page is, so
it reaches the models reserved for your application. Each request revokes the
account's earlier keys for your application: you hold one, the newest.

Nobody signs in to these accounts: they have no email, password or phone. If
the operator suspends or deletes one, you get no key for its handle. Once the
account is permanently deleted, the handle gets a new account the next time you
ask for it.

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

Until the gateway's first-run setup has made its administrator, the call
answers 503, as sign-up does: the first account must be the administrator's.

## Security

- A code is random, stored only as a hash, valid for three minutes and spent
  by its first exchange attempt.
- PKCE binds a code to the application that started the flow. A code read from
  a log or a browser history can't be exchanged without the verifier.
- Only a listed callback receives a code or a cancellation. The consent page
  checks the request with the gateway before it shows anything, and sends the
  browser only to an address the gateway built.
- The key belongs to the user's own account and spends its quota. Revoking it
  on the API keys page cuts your application off.
- An administrator who suspends an account's API keys or gives them an expiry
  (`PATCH /admin/api-keys/{user_id}`) does so for the account: while its keys
  are suspended, or once their expiry has passed, neither flow gives it a key,
  and a key it gets expires no later than they do.
- Failed exchanges are limited for each client address.
- A reserved model needs your application's secret as well as its key, so a
  key the user copies out of your application doesn't reach it. The gateway
  can't tell which program your server sends a request for: an application
  that relays whatever its users run reaches the model for them.
- If your application may have accounts made, it can have one made for any
  handle, so your secret is a credential for that too. Keep it on your server,
  and if it leaks, ask the operator to replace it, as for a reserved model's
  secret. A request with a wrong secret counts against the client address, as
  a failed exchange does.
