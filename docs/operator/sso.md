# Single Sign-On

Single sign-on lets the members of a university or company sign in to the
console with their organization's accounts. Only OpenID Connect is supported,
not SAML or CAS. Once a provider works, you can also set up an
[organization](organizations.md) so it manages its own members.

## Connect a provider

1. **Register the gateway with the identity provider** as a confidential client
   (authorization code flow) with the redirect URI
   `<FRONTEND_URL>/auth/sso/<id>/callback`, where `<id>` is the provider's short
   name in the next step. Note the client id and secret.
2. **Add the provider** to `SSO_PROVIDERS` under
   **Admin → Settings → Sign-in & security → Advanced settings**.
   `client_secret` refers to a secret setting; never put the secret here:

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

3. **Store the secret and restart.** Saving the provider creates the setting it
   refers to, here `SSO_EXAMPLE_UNIV_CLIENT_SECRET`, under **Security** in
   **Admin → Settings → Sign-in & security**. Enter the secret there and restart
   the gateway, which reads it at startup.
4. **Check `FRONTEND_URL`.** It must be the address users open the console at;
   the redirect URI is built from it, and sign-in completes only there.
5. **Check the cookie domain.** The sign-in cookies must reach both the host the
   console calls the gateway on and the `FRONTEND_URL` host. A console built
   with an empty `NEXT_PUBLIC_API_BASE` calls its own host (two ports on
   `localhost` count as one host). Otherwise set `COOKIE_DOMAIN` to a domain
   covering both.

   Any host that can set these cookies could finish its own sign-in in someone
   else's browser. Behind HTTPS (`COOKIE_SECURE` on) they get the `__Host-`
   prefix, which only the host itself can set. With `COOKIE_DOMAIN` they get
   `__Secure-`, which every host in that domain can set, so pick a domain whose
   hosts you all trust. A callback that sends one of these cookies twice fails
   as **The sign-in took too long**, and so does, once, a sign-in in progress
   during the upgrade to these names.

The sign-in page then offers **Log in with SSO**, reported as unavailable
until the secret is stored and the gateway restarted. Users enter their work or
school email and go to the provider whose `domains` cover it; the page doesn't
list organizations. Later `SSO_PROVIDERS` changes apply live, but a new secret
needs a restart. Saving either asks you to
[confirm who you are](#confirming-sensitive-actions).

## Provider fields

| Field | Default | Meaning |
|---|---|---|
| `id` | required | Lower-case letters, digits and hyphens. Part of the redirect URI, so a change must be made at the provider too. Keep `domains` unchanged and links follow the new `id` |
| `type` | required | Only `oidc` |
| `display_name` | required | Shown when users link or confirm with this provider |
| `enabled` | `true` | `false` stops offering the provider; links are kept |
| `issuer` | required | Exactly as the discovery document gives it. `https`, or `http` for `localhost` only |
| `client_id`, `client_secret` | required | `client_secret` is always a `${NAME}` reference to a secret setting |
| `client_auth_method` | `client_secret_basic` | Token endpoint authentication, or `client_secret_post` |
| `scopes` | `["openid", "email", "profile"]` | Must include `openid` |
| `required_claims` | `{}` | Claims the ID token must have, with exactly these values; see [Issuers that several organizations share](#issuers-that-several-organizations-share) |
| `domains` | required | Email domains the provider serves. `example.edu` matches only itself; `*.example.edu` matches only its subdomains. No two providers may claim the same domain |
| `assume_email_verified` | `false` | Treat the email as verified even if the provider doesn't say so |
| `auto_create` | `false` | Create an account at a member's first sign-in |
| `require_approval` | `true` | Send accounts created that way to the approval queue |
| `auto_link` | `false` | Link an existing account with the same email without asking its owner |
| `default_role` | `free` | Role of accounts created at first sign-in: `free`, `pro` or `internal` |

## Where the gateway connects

The gateway itself fetches the discovery document, the token, the keys at
`jwks_uri` and possibly the UserInfo email. These requests bypass `HTTP_PROXY`
and `HTTPS_PROXY`, follow no redirects, and are checked against the address
actually reached after name resolution:

- Cloud metadata addresses are always refused.
- The issuer may be on a private or loopback address, such as the
  organization's own network, while `ADMIN_UPSTREAM_ALLOW_PRIVATE_NETWORKS` is
  on, as it is by default. Otherwise it must be public; see
  [Routing tab](configuration.md#routing-tab). The authorization endpoint,
  which only the browser visits, follows the same rule.
- The token, JWKS and UserInfo endpoints may be private or loopback only if the
  issuer was, so a public discovery document can't steer the gateway and its
  client secret into your network. They need `https`, or `http` on `localhost`
  only if the issuer uses it too.

TLS trusts the backend's `certifi` bundle; for a private authority, set
`SSL_CERT_FILE` in the backend's environment to a bundle with it and the public
authorities. Refused addresses are logged. A refused discovery, token or JWKS
request makes the provider unavailable, and a refused UserInfo request leaves
the sign-in without an email.

## What a sign-in does

Members are recognized by the provider's identifier, not their email, so once
linked they reach the same account whatever email the provider reports later.
For an unlinked identifier, the email must be in the provider's `domains` and
reported verified (or `assume_email_verified` on), or the sign-in is refused.
Then:

| Account with that email | Result |
|---|---|
| None, and `auto_create` is off | Refused |
| None, and `auto_create` is on | An account is created with `default_role`. With `require_approval`, it waits in **Admin → Users** like any registration |
| Exists and is active | The member signs in to it once the usual way and accepts the link |
| Exists and isn't active | Refused. A deleted account's email stays taken, as for signup |

To let every member in at first sign-in, set `"auto_create": true` and
`"require_approval": false`. That bypasses the public signup switch and the
signup allowlist, but never creates an account for an address in
`ADMIN_EMAILS`.

The display name is the first 1,000 characters of the `name` claim, cleaned
rather than refused so the member still gets in. Separators such as tabs and
line breaks become spaces, other
[characters no display name may contain](database.md#settings-and-first-run-setup)
and lone surrogates (U+D800 to U+DFFF) are dropped, and the result is cut to 50
characters. A name under 2 characters isn't kept.

### Link existing accounts without asking

`auto_link` links an active account with the same email at once, provided the
deployment requires email verification, that email is verified, and the
account isn't an administrator. Leave it off if the organization reassigns
addresses, or a new member would get the previous holder's account. Leave it
off too if the deployment ran without email verification on an earlier
release, which marked every address verified at sign-up. Earlier releases also
verified an address added in **Account Settings** once anyone, even a mail
scanner, opened the mailed link. If you ran one, check the accounts in the
audit log's `request_bind_email` entries before turning `auto_link` on.

### Providers that do not report a verified email

Some providers, such as Microsoft Entra ID, never send `email_verified`. If the
organization manages its own addresses, set `assume_email_verified` to `true`,
or no member can complete a first sign-in.

### Issuers that several organizations share

At Google, organization and personal accounts share the issuer
`https://accounts.google.com`, and a personal account can have a verified
address in your domain. Require the claim that identifies the organization,
which for Google is `hd`, its primary domain:

```json
"required_claims": {"hd": "example.edu"}
```

Members sign in only through the provider they were linked through, so its
`required_claims` and `enabled` apply to all of them.

## Linking and unlinking

Users link and unlink organization accounts under **Settings → Single
sign-on**, confirming each time, but can't remove an account's only way in.
Linking requires the account's own email to be in the provider's `domains`
(older links stay). The organization account's email may differ, but if it
belongs to another account, the user must link from that one. Members of an [organization](organizations.md) can't unlink the
organization account their membership depends on.

In **Admin → Users**, a user's detail panel shows their links. You can remove
a link, which doesn't end sessions or revoke API keys, but not create one. If a
sign-in is refused because the account is linked to another identity from the
same organization, the provider recreated the member or reassigned the address;
find out which, then unlink the old identity.

## Confirming sensitive actions

An account created by single sign-on has no password, so deleting it, setting
a password or changing its sign-in email sends its owner back to the provider.
In **Admin**, you confirm security changes with an authenticator code or your
password. With neither a password nor a verified phone, you sign in at the
provider again, and each such sign-in confirms one change in that session
within five minutes. With a verified phone but no password, set a password
under **Settings** first; adding an authenticator app needs one too.

## When a member leaves the organization

The gateway isn't told when a provider disables someone. They can't sign in
again, but open sessions and API keys keep working until you suspend the
account in **Admin → Users** or an administrator of their
[organization](organizations.md) removes them.

## Stop offering a provider

Set `enabled` to `false`. Accounts that signed in only through it then need
**Forgot password**, which needs outgoing email; without it, set their
passwords first. Removing the provider from `SSO_PROVIDERS` also locks members
out but keeps their links, which another provider with the same issuer takes
over only if its `domains` cover the email the link was made with. Changing a
provider's `issuer` breaks all its links, which are recorded against the
issuer.

## Try it with a local provider

Run the gateway from a
[development checkout](installation.md#development-checkout-no-docker), so
`localhost` is the same machine for your browser and the gateway, and start
[Keycloak](https://www.keycloak.org/) on another port:

```bash
docker run --rm -p 8081:8080 \
  -e KC_BOOTSTRAP_ADMIN_USERNAME=admin -e KC_BOOTSTRAP_ADMIN_PASSWORD=admin \
  quay.io/keycloak/keycloak:26.0 start-dev
```

At `http://localhost:8081`, create a realm, a user with a verified email and a
password, and an OpenID Connect client with client authentication on and the
redirect URI `<FRONTEND_URL>/auth/sso/keycloak/callback`. Add a provider with
`id` `keycloak`, `issuer` `http://localhost:8081/realms/<realm>` and matching
`domains`, store the secret, restart, and use **Log in with SSO**. This needs
`ADMIN_UPSTREAM_ALLOW_PRIVATE_NETWORKS` on, the default.

## When a sign-in is refused

The user sees a short message; the gateway's log has the provider and reason,
never a token or secret.

| Message says | Usual cause |
|---|---|
| Single sign-on is unavailable | The provider is unreachable, its address or an endpoint is refused (see [Where the gateway connects](#where-the-gateway-connects)), the secret setting is empty, the gateway hasn't restarted since the secret was stored, or `FRONTEND_URL` isn't an absolute URL |
| The sign-in took too long | Over ten minutes passed, the callback opened in another browser, or the user came through an address other than `FRONTEND_URL`. Every sign-in fails this way when the console calls the gateway on another host and `COOKIE_DOMAIN` doesn't cover both (step 5 of [Connect a provider](#connect-a-provider)). A link started in **Settings** fails this way if the user signed out first |
| Too many sign-in attempts | Over 120 sign-ins from one client address in an hour. Behind a reverse proxy every browser has the proxy's address and shares that allowance until you set up [Trusted Proxies and Client IPs](trusted-proxies-and-client-ips.md) |
| Single sign-on failed | The provider's response didn't validate, a claim in `required_claims` is missing, the member was linked through another provider with the same issuer, or the account belongs to a different [organization](organizations.md) |
| The email could not be confirmed | The email is outside the provider's `domains` or not reported verified |
| No account here yet | `auto_create` is off, or the address is in `ADMIN_EMAILS` |
| Pending approval | The account was created and waits in **Admin → Users** |
| Already connected to a different identity | See [Linking and unlinking](#linking-and-unlinking) |
