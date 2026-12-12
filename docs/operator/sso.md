# Single Sign-On

With single sign-on, the members of a university or a company sign in to the
console with the accounts their organization already manages, instead of a
password the gateway keeps. This page shows you how to connect their identity
provider, what happens when someone signs in, and what to check when a sign-in
fails. The gateway works with OpenID Connect identity providers; it doesn't
support SAML or CAS. To let the organization see and manage its own members as
well, set it up as an [organization](organizations.md) once the provider
works.

## Connect a provider

1. **Register the gateway at the identity provider** as a confidential client
   using the authorization code flow, with the redirect URI
   `<FRONTEND_URL>/auth/sso/<id>/callback`. `<id>` is the short name you give
   the provider in the next step. Note the client id and secret.
2. **Describe the provider** in the `SSO_PROVIDERS` setting, under
   **Admin → Settings → Sign-in & security → Advanced settings**:

   ```json
   {
     "providers": [{
       "id": "example-univ",
       "type": "oidc",
       "display_name": "Example University",
       "issuer": "https://idp.example.edu/realms/main",
       "client_id": "hybridinference",
       "client_secret": "${SSO_EXAMPLE_UNIV_CLIENT_SECRET}",
       "domains": ["example.edu", "*.example.edu"]
     }]
   }
   ```

   `client_secret` names a secret setting; never put the secret itself here.
3. **Store the client secret.** Saving the provider adds the setting it names,
   here `SSO_EXAMPLE_UNIV_CLIENT_SECRET`, under
   **Admin → Settings → Sign-in & security**, in the **Security** section.
   Enter the secret there.
4. **Restart the gateway.** It reads the secret at startup.
5. **Check `FRONTEND_URL`.** It must be the address users open the console at:
   the redirect URI is built from it, and a sign-in completes only through that
   address.
6. **Check which host the console calls the gateway on.** The sign-in's cookies
   must reach both that host and the host of `FRONTEND_URL`. A console built
   with an empty `NEXT_PUBLIC_API_BASE` calls its own host, and nothing more is
   needed. When `NEXT_PUBLIC_API_BASE` names another host, set `COOKIE_DOMAIN`
   to a domain that covers both. Two ports on `localhost` count as one host for
   cookies.

   No other host of the site may be able to set these cookies, because a host
   that could would finish its own sign-in in someone else's browser. Behind
   HTTPS (`COOKIE_SECURE` on) their names take the `__Host-` prefix, which a
   browser accepts only from the host itself. With `COOKIE_DOMAIN` they take
   `__Secure-`, which every host under that domain can set, so name a domain
   whose every host you trust. A callback that carries one of these cookies
   more than once completes nothing and ends as **The sign-in took too long**.
   The same happens, once, to a sign-in still in progress when the gateway is
   upgraded to these names.

Once the provider is saved, the sign-in page shows **Log in with SSO**. Until
you've stored the secret and restarted the gateway, it reports that single
sign-on is unavailable. A user enters their work or school email and is sent to
the provider whose `domains` cover it. The page doesn't list the connected
organizations.

Later changes to `SSO_PROVIDERS` apply without a restart; a changed client
secret needs one. Saving either asks you to confirm who you are (see
[Confirming sensitive actions](#confirming-sensitive-actions)).

## Provider fields

| Field | Default | Meaning |
|---|---|---|
| `id` | required | Short name: lower-case letters, digits and hyphens. It is part of the redirect URI, so changing it means changing the redirect URI at the provider too. Keep the provider's `domains` when you change its `id`, and its links follow it |
| `type` | required | The protocol. Only `oidc` is accepted |
| `display_name` | required | The name users see when they link or confirm with this provider |
| `enabled` | `true` | Set `false` to stop offering the provider. Existing links are kept |
| `issuer` | required | The provider's issuer URL, exactly as its discovery document states it. It must use `https`; `http` is accepted for `localhost` only |
| `client_id`, `client_secret` | required | `client_secret` is always a `${NAME}` reference to a secret setting, never the secret itself |
| `client_auth_method` | `client_secret_basic` | How the gateway authenticates to the token endpoint. The other value is `client_secret_post` |
| `scopes` | `["openid", "email", "profile"]` | Must include `openid` |
| `required_claims` | `{}` | Claims the ID token must carry, each with exactly the value given. See [Issuers that several organizations share](#issuers-that-several-organizations-share) |
| `domains` | required | The email domains this provider answers for. `example.edu` matches that domain; `*.example.edu` matches its subdomains and not `example.edu` itself. Two providers cannot claim the same domain |
| `assume_email_verified` | `false` | Treat the provider's email as verified although the provider does not say so |
| `auto_create` | `false` | Create an account at a member's first sign-in |
| `require_approval` | `true` | Put an account created that way in the approval queue |
| `auto_link` | `false` | Link an existing account that has the same email without asking its owner |
| `default_role` | `free` | Role of an account created at first sign-in: `free`, `pro` or `internal` |

## Where the gateway connects

The gateway calls the provider itself. It reads the discovery document at the
issuer, exchanges the sign-in code at the token endpoint, fetches the signing
keys from `jwks_uri`, and may ask the UserInfo endpoint for the email. These
requests connect directly, never through `HTTP_PROXY` or `HTTPS_PROXY`, and
follow no redirect. Each one is checked against the address the connection
actually reaches, after the name is resolved:

- A cloud metadata address is always refused.
- The issuer may be on a private or loopback address, such as a provider on the
  organization's own network, while `ADMIN_UPSTREAM_ALLOW_PRIVATE_NETWORKS` is
  on, as it is by default. With it off, the issuer must be on a public address:
  see [Routing tab](configuration.md#routing-tab).
- The token, JWKS and UserInfo endpoints may be on a private or loopback
  address only when the issuer answered from one. A discovery document served
  from a public address cannot send the gateway, and the client secret with it,
  into the gateway's own network.
- Those endpoints must use `https`. `http` on `localhost` is accepted only when
  the issuer itself is `http` on `localhost`.

The authorization endpoint is only where the browser is sent, so it follows
the issuer's rule.

TLS trusts the public certificate authorities of the backend's `certifi`
bundle. If the provider uses a private authority, set `SSL_CERT_FILE` in the
backend's environment to a bundle that includes it and the public authorities.

When a request is refused, the gateway's log names the refused address. A
refused discovery, token or JWKS request makes the provider unavailable; a
refused UserInfo request leaves the sign-in without an email.

## What a sign-in does

The gateway recognizes a member by the provider's identifier for them, not by
email. Once that identifier is linked to an account, the member signs in to it
whatever email the provider reports later.

For an identifier that isn't linked yet, the gateway trusts the email only if
it's in one of the provider's `domains` and the provider reports it verified
(or `assume_email_verified` is on). Otherwise the sign-in is refused. If the
email is trusted, what happens depends on the account that has it:

| Account with that email | Result |
|---|---|
| None, and `auto_create` is off | The sign-in is refused |
| None, and `auto_create` is on | An account is created with `default_role`. With `require_approval` it waits in **Admin → Users** like any registration |
| Exists and is active | The member signs in to it once, the usual way, and accepts the link |
| Exists and is not active | The sign-in is refused. A deleted account's email stays taken, as for signup |

To let every member in at their first sign-in, set `"auto_create": true` and
`"require_approval": false`. Creating accounts this way ignores the public
signup switch and the signup allowlist, but it never creates an account for an
address on `ADMIN_EMAILS`.

The account's display name is the provider's `name` claim. Characters that
[no display name may hold](database.md#settings-and-first-run-setup) are
cleaned out rather than refused, so the member still signs in:

- a tab, a line break or another separator becomes a space;
- other such characters are dropped, as is a lone surrogate (U+D800 to
  U+DFFF), which the database can't store;
- the name is cut to 50 characters.

Only the claim's first 1,000 characters are read, and a name shorter than 2
characters once cleaned isn't kept.

### Link existing accounts without asking

With `auto_link` on, an active account with the same email is linked at once
when all of these hold:

- the deployment requires email verification;
- the account's email is verified;
- the account isn't an administrator.

Leave it off in either of these cases:

- The deployment ran without email verification on an earlier release.
  Sign-up then marked every address verified without proof.
- The organization reassigns email addresses. A new member would get the
  previous holder's account.

An address added to an existing account in **Account Settings** counts as
verified once that account, signed in, confirms the link mailed to it. Earlier
releases added it as soon as anyone opened the link, a mail scanner included,
so an address added then may not belong to the account's owner. If your
deployment ran one of those releases, check the accounts named by the
`request_bind_email` entries of the audit log before you turn `auto_link` on.

### Providers that do not report a verified email

Some providers, Microsoft Entra ID among them, never send `email_verified`. If
the organization manages its own addresses, set `assume_email_verified` to
`true` for that provider; otherwise no member can complete a first sign-in.

### Issuers that several organizations share

Some providers sign in every organization's accounts at one issuer. At Google,
an organization account and a personal account both come from
`https://accounts.google.com`, and a personal account can carry a verified
email in your domain. Require the claim that names the organization; a sign-in
whose ID token lacks it is then refused:

```json
"required_claims": {"hd": "example.edu"}
```

For Google the claim is `hd`, the organization's primary domain. A member signs
in only through the provider they were linked through, so a provider's
`required_claims` and its `enabled` switch hold for all of its members.

## Linking and unlinking

Users connect and disconnect organization accounts under **Settings → Single
sign-on**. Both ask them to confirm, and they can't disconnect the only way to
sign in to an account. The organization account's email may differ from the
account's, but it can't be another account's email: in that case the user
signs in to that other account and connects there.

An account can connect an organization account only when the account's own
email is in the provider's `domains`; links made before this rule stay. A
member of an [organization](organizations.md) can't disconnect the
organization account their membership rests on.

You see a user's links in their detail panel under **Admin → Users**, and you
can unlink one, but you can't create one. Unlinking removes the link only; it
doesn't end sessions or revoke API keys.

If a sign-in is refused because the account is linked to a different identity
from the same organization, the provider either recreated the member or gave
the address to someone else. Find out which, then unlink the old identity.

## Confirming sensitive actions

An account created by single sign-on has no password. When its owner deletes
the account, sets a password or changes the sign-in email, the console sends
them to the provider to sign in again.

In **Admin**, you confirm a security-relevant change with a code from your
authenticator app, or with your password. If you sign in only through a
provider, with no password and no verified phone, you sign in at the provider
again instead; each such sign-in confirms one change in the same session
within five minutes. An account with a verified phone but no password must set
a password under **Settings** first, and adding an authenticator app also
needs a password.

## When a member leaves the organization

The gateway isn't told when a provider disables an account. The member can no
longer sign in through the provider, but their open sessions and API keys keep
working. To end both, suspend the account in **Admin → Users**. An
administrator of the member's [organization](organizations.md) can also remove
the member, which does the same.

## Stop offering a provider

Set `enabled` to `false`. Accounts that sign in only through that provider can
then set a password with **Forgot password**, which needs outgoing email. If
your deployment has none, set their passwords before you disable the provider.

Removing the provider from `SSO_PROVIDERS` keeps its members out too, and their
links stay. A provider with the same issuer takes over a link only when its
`domains` cover the email the link was made with.

Changing a provider's `issuer` breaks every existing link to it, because links
are recorded against the issuer.

## Try it with a local provider

Run the gateway from a
[development checkout](installation.md#development-checkout-no-docker), so that
`localhost` means the same machine to your browser and the gateway, and start
[Keycloak](https://www.keycloak.org/) on another port:

```bash
docker run --rm -p 8081:8080 \
  -e KC_BOOTSTRAP_ADMIN_USERNAME=admin -e KC_BOOTSTRAP_ADMIN_PASSWORD=admin \
  quay.io/keycloak/keycloak:26.0 start-dev
```

In the Keycloak admin console at `http://localhost:8081`, create a realm, a user
with a verified email and a password, and an OpenID Connect client with client
authentication on and the redirect URI `<FRONTEND_URL>/auth/sso/keycloak/callback`.
Then add a provider with `id` `keycloak`, `issuer`
`http://localhost:8081/realms/<realm>` and `domains` covering the user's email,
store the client secret, restart the gateway, and sign in with **Log in with
SSO**.

The gateway reaches Keycloak on `localhost` only while
`ADMIN_UPSTREAM_ALLOW_PRIVATE_NETWORKS` is on, as it is by default.

## When a sign-in is refused

The sign-in page shows the user a short message. For the details, look in the
gateway's log: it names the provider and the reason, and never contains a token
or a secret.

| Message says | Usual cause |
|---|---|
| Single sign-on is unavailable | The provider cannot be reached, its address or an endpoint it names is refused (see [Where the gateway connects](#where-the-gateway-connects)), the client secret setting is empty, the gateway has not restarted since the secret was stored, or `FRONTEND_URL` is not an absolute URL |
| The sign-in took too long | The user took more than ten minutes, opened the callback in another browser, or reached the console through an address other than `FRONTEND_URL`. Every sign-in ends this way when the console calls the gateway on another host and `COOKIE_DOMAIN` does not cover both: see step 6 of [Connect a provider](#connect-a-provider). A link from **Settings** also ends this way when the user signed out before it completed |
| Too many sign-in attempts | More than 120 sign-ins were started from one client address in an hour. Behind a reverse proxy the gateway sees the proxy's address for every browser, and all of them share that allowance, until it is told which proxies to trust: see [Trusted Proxies and Client IPs](trusted-proxies-and-client-ips.md) |
| Single sign-on failed | The provider's answer did not validate, the account lacks a claim that `required_claims` asks for, the member was linked through another provider that has the same issuer, or the account is a member of a different [organization](organizations.md) |
| The email could not be confirmed | The email is outside the provider's `domains`, or the provider does not report it as verified |
| No account here yet | `auto_create` is off, or the address is on `ADMIN_EMAILS` |
| Pending approval | The account was created and waits in **Admin → Users** |
| Already connected to a different identity | See [Linking and unlinking](#linking-and-unlinking) |
