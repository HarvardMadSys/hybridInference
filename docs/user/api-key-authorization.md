# Getting API Keys for Your Application's Users

An application that calls a gateway for its users, such as an agent or a chat
client, can get an API key on each user's own account instead of sharing one.
The user approves your application in the gateway's console, signing in or
signing up on the way, and you receive an ordinary key that spends their quota
and that they can revoke. The flow is OAuth 2.0 with PKCE, with the parameters
and response of OpenRouter's PKCE key flow, and `S256` as the only challenge
method.

## Before you start

Send the gateway's operator your callback URL, such as
`https://app.example.org/connections/callback`, so they can enable your
application ([API Key Authorization](../operator/api-key-authorization.md)).
It must use `https` (`http` only on `localhost` and `127.0.0.1`) and have no
query string, fragment or user information.

For reserved models or gateway-made accounts, the operator also gives you a
secret. Keep it on your server.

## What the user sees

The consent page, `<FRONTEND_URL>/authorize/key`, identifies your application
by its callback's host, never by a name you supply, says it will get an API
key on the user's account, and offers **Allow** or **Cancel**.

- Users who aren't signed in go through sign-in, or sign-up, and come back.
- The account must be active with a verified email; the page asks unverified
  users to verify.
- Users signed in to several accounts pick one.

The key goes in the account's Default project, named after the callback's
host, where the user can revoke it on their API keys page.

## Implement the application

### Send the user to the consent page

Store a random code verifier in the user's session: 43 to 128 letters,
digits, `-`, `.`, `_` and `~`. The code challenge is its SHA-256,
base64url-encoded without padding (43 characters). Then redirect to:

```text
<FRONTEND_URL>/authorize/key?callback_url=<callback>&code_challenge=<challenge>&code_challenge_method=S256
```

URL-encode the callback. Your own state, such as a CSRF token, can go in the
callback's query string and comes back unchanged, but the callback must not
have its own `code` or `error` parameter.

### Receive the answer

The browser returns to your callback with `code=<code>` if the user allowed
the request, or `error=access_denied` if they cancelled. A code can be
exchanged once, within three minutes.

### Exchange the code for the key

From your server:

```text
POST /v1/auth/keys
Content-Type: application/json

{"code": "<code>", "code_verifier": "<verifier>", "code_challenge_method": "S256"}
```

A `200` returns `{"key": "<API key>", "user_id": "<account id>"}`. Store the
key: you won't see it again. No application credential is needed, because the
verifier proves you started the flow. The call works on the gateway and
through the console's `/v1` path.

Errors use OAuth's shape, `{"error": "...", "error_description": "..."}`. Each
code gets one exchange attempt, successful or not.

| Status | `error` | Meaning |
|---|---|---|
| 400 | `invalid_request` | The body is malformed: no code, a verifier of the wrong length or characters, or a method other than `S256` |
| 400 | `invalid_grant` | The code is unknown, expired or already used, the verifier does not match, or the callback was taken off the list. Start again from the consent page |
| 403 | `access_denied` | The account may no longer create keys, for example because it or its [organization](../operator/organizations.md) was suspended |
| 404 | `not_configured` | This gateway does not offer API key authorization |
| 409 | `key_limit_reached` | The account already has as many active API keys as it may |
| 429 | `rate_limited` | Too many exchanges from this address have failed, this one included. A valid code still works, so start again from the consent page |

## Use a reserved model

The operator can reserve models for your application. A request reaches one
only with both an API key your application got through this flow and your
secret in the `X-Application-Secret` header; anything else is told the model
doesn't exist. The key alone isn't enough because the user can read it.

List the model's id wherever your application lists this gateway's models, and
send the secret from your server on every request for a reserved model and on
model listings. Never expose it to users, browsers or code they control.

## Get keys for accounts the gateway makes

If your users should never see the console, the operator can let the gateway
make an account for each of them. Your server asks for a key, and the gateway
creates the user's account on the first request:

```text
POST /v1/auth/application-accounts
X-Application-Secret: <secret>
Content-Type: application/json

{"application": "<callback host>", "handle": "<handle>"}
```

The handle identifies one of your users: random, 32 to 128 URL-safe characters
(`A`–`Z`, `a`–`z`, `0`–`9`, `-` and `_`), used for nothing else and sent
unchanged every time. The gateway binds it to the account it made and stores
only its SHA-256; it never matches a handle to an email.

A `200` returns `{"key": "<API key>"}`, an ordinary key labelled with your
application, so it reaches your reserved models. Each request revokes your
application's earlier keys on that account, leaving only the newest.

These accounts have no email, password or phone, so nobody signs in to them
until their user opens them.
If the operator suspends or deletes one, you get no key for its handle; once
it's permanently deleted, the handle gets a new account.

If your application also signs users in with this gateway, the answer carries
`identity_token` too: the RS256 token that signing in to that account would
return, so you can record which account your user has.

### Let the user open their account

`POST /v1/auth/application-accounts/open`, with the same body and header,
returns `{"url": "..."}`: a one-time address on the console, valid for 30
minutes, where your user accepts the terms and gives the account an email and a
password. Request it when the user clicks, and redirect them at once. You can
request another until an email is confirmed. After that, or for an account the
user linked, the answer is a `409` with `already_open`; send the user to the
console to sign in. A `409` with `no_account` means the handle never asked for a
key.

### Use an account the user already has

Send the user through the gateway's sign-in with `scope=api_key` added to the
`/authorize` query. The page tells them that your application will create an API
key on their account. Then bind your handle with the identity token the
sign-in returned, before it expires:

```text
POST /v1/auth/application-accounts/link
X-Application-Secret: <secret>
Content-Type: application/json

{"application": "<callback host>", "handle": "<handle>", "identity_token": "<token>"}
```

A `200` returns `{"linked": true}`. The next request for a key for this handle
answers one on that account. To move a handle to another account, send the user
through the same steps again; an account stands behind one handle of your
application at a time. When your user unlinks their account, add
`"unlink": true` to the next key request, and the handle goes back to the
account made for it. A user who revokes your application's key in the console
also disconnects their account: your next request gets another account.

A `400` with `invalid_grant` means the token
expired, was issued for another application, or came from a sign-in without
`scope=api_key`.

Until first-run setup has created the gateway's administrator, the call
returns 503, as sign-up does. Other errors, in OAuth's shape:

| Status | `error` | Meaning |
|---|---|---|
| 400 | `invalid_request` | The handle is missing, or is not 32 to 128 URL-safe characters |
| 401 | `invalid_client` | The application is not listed, or the secret is wrong |
| 403 | `access_denied` | The account may not create keys, for example because it was suspended |
| 404 | `not_configured` | No application is listed |
| 409 | `account_changed` | The user disconnected or relinked the account during the request. Ask again |
| 409 | `key_limit_reached` | The account already has as many active API keys as it may |
| 429 | `account_limit_reached` | The application made as many accounts this hour as it may |
| 429 | `rate_limited` | Too many failed requests came from this address. Wait as long as `Retry-After` says |

## Security

- Codes are random and stored only as hashes. PKCE ties a code to the
  application that started the flow, so a code from a log or browser history
  is useless without the verifier.
- Only listed callbacks receive codes or cancellations, and the consent page
  redirects only to an address the gateway built.
- While an administrator has suspended an account's API keys or their expiry
  has passed (`PATCH /admin/api-keys/{user_id}`), neither flow issues a key,
  and new keys never outlive that expiry. Revoking the keys lifts neither;
  only an administrator does.
- Failed exchanges, and requests with a wrong secret, are rate-limited per
  client address, each with its own count. The limit never refuses a valid
  code.
- The gateway can't tell which program your server is calling for: if your
  application relays whatever its users run, they reach your reserved models.
- If your application may have accounts made, its secret can create one for
  any handle. Keep it on your server, and if it leaks, ask the operator to
  replace it.
