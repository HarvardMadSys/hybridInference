# API Key Authorization

API key authorization lets an application, such as an agent or a chat client,
get an API key on a user's own account once the user approves it in the
console. This page shows you how to turn it on for an application, how to
reserve models for one application, and how to let an application have
accounts made for its own users. If you're the developer of such an
application, [Getting API Keys for Your Application's Users](../user/api-key-authorization.md)
explains what your users see and how to implement the flow.

Here's how it works. The application sends the user to the console, where they
approve it, signing in or creating an account on the way. The application then
receives an ordinary API key on that user's account. The key spends the
account's quota, and the user can revoke it like any other key. The flow is
OAuth 2.0 with PKCE, with the parameters and the response of OpenRouter's PKCE
key flow, and `S256` as the only challenge method.

## Turn it on for an application

1. Ask the application for its callback URL: the address on its server that
   the user's browser returns to, such as
   `https://app.example.org/connections/callback`.
2. Add it to the `API_KEY_AUTHORIZATION_CALLBACKS` setting, under
   **Admin → Settings → Integrations**. The setting is a comma-separated list
   of callback URLs, one or more for each application.

Changes apply without a restart. Saving the setting asks you to confirm who you
are, as other security settings do. An empty list turns the feature off: the
consent page and every endpoint refuse.

A callback matches an entry when its scheme, host, port and path are exactly
the same. Its query string belongs to the application and isn't compared. Each
entry must:

- use `https`, or `http` for `localhost` and `127.0.0.1` only;
- have no query string, fragment or user information;
- name its host with letters, digits, hyphens and dots.

## Reserve models for an application

You can offer some models through one application and nowhere else: for
example, models that users reach through a coding agent but not with a key
they create themselves.

To reserve a model, go to **Admin → Routing → Models → Reserved Models**. The
section lists every model, with one column for each application in
`API_KEY_AUTHORIZATION_CALLBACKS`. Tick the applications a model is reserved
for, untick them all to open it again, and save. Saving asks you to confirm,
as for any security setting. If an application's callback was taken off the
list, you can still untick it, but you can't tick it any more.

The section writes the `API_KEY_AUTHORIZATION_RESERVED_MODELS` setting, which
you can also edit directly under **Admin → Settings → Integrations**. It's a
comma-separated list of `<application>=<model>` pairs:

```text
app.example.org=model-a, app.example.org=model-b
```

- The application is its callback's host, as the consent page shows it and as
  its keys are named: `app.example.org`, or `localhost:3000` when the callback
  has a port that isn't its scheme's default.
- The model is its canonical id, not an alias. An alias follows its model.
- To reserve a model for several applications, give it one entry for each.

Then give the application a secret, in the
`API_KEY_AUTHORIZATION_APPLICATION_SECRETS` setting beside it: a
comma-separated list of `<application>=<secret>` pairs. A secret is at least
32 printable characters, without spaces or commas; `openssl rand -hex 32`
makes one. Hand it to the application's operator, who stores it on the
application's server only.

A request reaches a reserved model only when it carries both:

- an API key the application created through API key authorization, which the
  exchange records on the key and an administrator's key metadata can't, and
- the application's secret, in the `X-Application-Secret` header.

Every other request is answered as if the model didn't exist: the
application's key without the secret, another key of the same account, the
playground and the rest of the console, and an anonymous request. The model is
also left out of the public statistics, and it can't be used in a batch.

Why isn't the key enough? Because its user can read it, on the API keys page
and wherever the application runs the user's code beside it. Copied into
another program, the key still reaches every other model its account may use,
but none of the reserved ones.

Every user of the application reaches a reserved model, whatever their role.
So you can offer a model kept for internal accounts to all of the
application's users and to nobody else: reserve it and leave its
`required_role` as it is. Removing the reservation returns the model to that
role. Everything else still applies to the application's requests: the
account's quota, its disabled models and every allowlist.

Changes apply without a restart. Saving either setting asks you to confirm,
because a reservation gives the model to every user of its application, and
removing one gives the model to every caller its role allows. Creating a model
under a reserved id in **Admin → Routing** asks for the same confirmation, even
when the model is for administrators only, and the admin token, which can't
confirm, creates no such model.

Two edge cases:

- An entry that names no application, which only an environment value can
  hold, keeps its model from everyone.
- An application with no secret reaches no reserved model.

To replace a secret, list the new one beside the old, change the application,
then remove the old one.

The application has its part to do, as
[Use a reserved model](../user/api-key-authorization.md#use-a-reserved-model)
tells its developer:

- Offer the model. Add its id wherever the application lists the models of
  this gateway.
- Send the secret from its own server, on every request for a reserved model
  and on the model listings it reads, and never give it to a user, a browser
  or code the user controls.

## Make accounts for an application's users

An application can also have the gateway make an account for each of its own
users, so that they never see the console: for example, an agent service that
sets up models for its users in one click. The application's server asks for a
key, and the gateway answers with one on the account it made for that user,
making the account the first time.

To turn it on for an application:

1. Give it a secret in `API_KEY_AUTHORIZATION_APPLICATION_SECRETS`, as for
   reserved models, named by the host of its callback.
2. Add that host to `API_KEY_AUTHORIZATION_ACCOUNT_APPLICATIONS`, under
   **Admin → Settings → Integrations**.
3. Check `API_KEY_AUTHORIZATION_ACCOUNTS_PER_HOUR`: how many accounts each
   application may have made in an hour, 60 unless set. Accounts it already
   made still get keys past it, and 0 makes no new one.

The application's server then calls `POST /v1/auth/application-accounts` with
its secret and a handle that stands for one of its users;
[Get keys for accounts the gateway makes](../user/api-key-authorization.md#get-keys-for-accounts-the-gateway-makes)
describes the call. The gateway binds each handle to the account it made for
it and comes back to that account on every later request. It never matches a
handle to an email or to any other account, and stores only the handle's
SHA-256.

What you'll see on the accounts it makes:

- The account is active, with the role and quota new accounts get.
- It has no email, password or phone, so nobody signs in to it, and its login
  name starts with `app-`.
- It confirmed nothing at sign-up, so none of its requests is exported for
  research.
- Its keys are labelled with the application, as a key from the consent page
  is, so they reach the models reserved for the application. Each request
  revokes the account's earlier keys for the application: the application
  holds one, the newest.

Suspend or delete such an account like any other, and the application gets no
key for its handle. Once the account is permanently deleted, the handle gets a
new account the next time it's asked for.
