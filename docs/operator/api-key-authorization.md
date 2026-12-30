# API Key Authorization

API key authorization lets an application, such as an agent or a chat client,
get an ordinary API key on a user's own account once the user approves it in
the console, signing in or registering on the way. The key spends that
account's quota, and the user can revoke it like any other. The flow is OAuth
2.0 with PKCE, using the parameters and response of OpenRouter's PKCE key flow,
with `S256` as the only challenge method. Application developers should read
[Getting API Keys for Your Application's Users](../user/api-key-authorization.md).

## Turn it on for an application

Add the application's callback URL, the address on its server that the user's
browser returns to (such as `https://app.example.org/connections/callback`), to
`API_KEY_AUTHORIZATION_CALLBACKS` under **Admin → Settings → Integrations**.
It's a comma-separated list with one or more entries per application. Changes
apply without a restart, and saving asks you to confirm who you are. An empty
list turns the feature off: the consent page and every endpoint refuse.

A callback matches an entry with the same scheme, host, port and path; the
query string belongs to the application and isn't compared. Entries must use
`https` (`http` only for `localhost` and `127.0.0.1`), have no query string,
fragment or user information, and use only letters, digits, hyphens and dots
in the host.

## Reserve models for an application

You can offer a model through one application only, such as a coding agent,
and not with keys users create themselves. In
**Admin → Routing → Models → Reserved Models**, tick the applications (one
column per entry in `API_KEY_AUTHORIZATION_CALLBACKS`) a model is reserved for,
or untick them all to open it again, and save. An application whose callback
was removed can be unticked but not ticked.

That writes `API_KEY_AUTHORIZATION_RESERVED_MODELS`, which you can also edit
under **Admin → Settings → Integrations**: a comma-separated list of
`<application>=<model>` pairs.

```text
app.example.org=model-a, app.example.org=model-b
```

The application is its callback's host, as the consent page shows it and its
keys are named: `app.example.org`, or `localhost:3000` when the port isn't the
scheme's default. The model is its canonical id, and aliases follow their
model. To reserve a model for several applications, give it one entry each. An
entry with no application, which only an environment value can contain, keeps
the model from everyone but administrators.

Then give the application a secret in
`API_KEY_AUTHORIZATION_APPLICATION_SECRETS`, a comma-separated list of
`<application>=<secret>` pairs. A secret is at least 32 printable characters,
without spaces or commas; `openssl rand -hex 32` makes one. The application's
operator keeps it on the application's server only. An application with no
secret reaches no reserved model. To replace a secret, list the new one beside
the old, update the application, then remove the old one.

A reserved model serves only requests that have both a key the application
created through API key authorization (the exchange records this on the key,
and an administrator can't set it through key metadata) and the application's
secret in the `X-Application-Secret` header. To every other request the model
doesn't exist: the application's key without the secret, the account's other
keys, the playground and the rest of the console, and anonymous requests. It's
also left out of the public statistics and can't be used in a batch. The key
alone isn't enough because users can read it, on the API keys page or wherever
the application runs their code; copied elsewhere, it reaches only the
account's unreserved models.

Administrators are the exception: they reach every reserved model with any of
their own keys, batches included, and in the console, without the application
or its secret.

Every user of the application reaches a reserved model, whatever their role,
so you can give an internal-only model to one application's users by reserving
it and leaving its `required_role` alone; removing the reservation returns it
to that role. The account's quota, disabled models and allowlists still apply.

Changes apply without a restart. Saving either setting asks you to confirm,
since a reservation opens the model to every user of the application and
removing one opens it to every caller its role allows. Creating a model under a
reserved id in **Admin → Routing** needs the same confirmation, even for an
administrators-only model, so the admin token, which can't confirm, can't
create one.

The application must add the model's id wherever it lists this gateway's
models, and send the secret from its own server on every request for a
reserved model and on the model listings it reads, never to a user, a browser
or code the user controls; see
[Use a reserved model](../user/api-key-authorization.md#use-a-reserved-model).

## Make accounts for an application's users

An application, such as an agent service with one-click model setup, can also
have the gateway create an account for each of its users, who then never see
the console. To allow it:

1. Give the application a secret in `API_KEY_AUTHORIZATION_APPLICATION_SECRETS`,
   under its callback's host.
2. Add that host to `API_KEY_AUTHORIZATION_ACCOUNT_APPLICATIONS` under
   **Admin → Settings → Integrations**.
3. Check `API_KEY_AUTHORIZATION_ACCOUNTS_PER_HOUR`, the number of accounts each
   application may have created per hour (60 unless set). Existing accounts
   still get keys past the limit, and 0 stops new ones.

The application's server then calls `POST /v1/auth/application-accounts` with
its secret and a handle for one of its users (see
[Get keys for accounts the gateway makes](../user/api-key-authorization.md#get-keys-for-accounts-the-gateway-makes)).
The gateway creates an account for a new handle, binds the handle to it, and
returns a key on that account every time. It never matches a handle to an
email or any other account, and stores only the handle's SHA-256.

These accounts are active, with the role and quota new accounts get. They have
no email, password or phone, so nobody can sign in to them, and their login
names start with `app-`. They consented to nothing at sign-up, so none of their
requests is exported for research. Their keys are labelled with the
application, like keys from the consent page, so they reach its reserved
models, and each request revokes the account's earlier keys for that
application. Suspend or delete such an account like any other, and the
application gets no key for its handle; after a permanent delete, the handle
gets a new account next time.

Such an account has no email and no password. An application can offer its
user to open it: the user then accepts the terms on the console's
`/open-account` page and gives the account both. This needs `FRONTEND_URL`, and
a mail service to confirm the email. Public sign-up can stay off.

### Link an account the user already has

If the application also signs its users in with this gateway, a user can link
the account they already have, and the application's keys are then made on that
one. List the application's sign-in callback in `IDENTITY_ALLOWED_REDIRECTS`,
on the same host as the entry above. The application sends the user to
`/authorize` with `scope=api_key`; the page says that the application will
create an API key on the account and use its quota. The secret alone links
nothing: the gateway needs its own signed token from that sign-in. An account
the application had made earlier for the same user stays, with its history and
its keys.
