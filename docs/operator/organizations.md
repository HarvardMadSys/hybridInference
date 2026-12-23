# Organizations

An organization lets the administrators of a university or company that signs
in through [single sign-on](sso.md) manage their own members. What those
administrators see is on [Managing Your Organization](../user/organizations.md).

## What an organization is

An organization owns one or more SSO connections (entries of `SSO_PROVIDERS`)
and the accounts of its members. An account becomes a **member** once its email
is in a connection's `domains` and it has that connection's organization account
linked. That happens at its first sign-in through the connection, when its owner
links the organization account under **Settings → Single sign-on**, or when you
attach the connection. **Organization administrators** are members you promote.
They see members' usage and manage them but get no access to **Admin**, and the
`admin` role gives no organization role.

An account, and an SSO connection, belongs to one organization at most; someone
who also wants a personal account registers again with another email.
Membership lasts until the account is permanently deleted or you delete the
organization, even if you detach the connection or the email changes.

### How a member signs in

Members sign in only through single sign-on, and only through their own
organization's connections, so the organization's identity provider controls
who gets in. When an account joins, the gateway deletes its password and reset
links. If it joined because you attached a connection, its sessions also end,
so nobody the provider has disabled stays signed in; an account that joins by
signing in or linking keeps its session. A connection from another
organization won't sign a member in, even one linked before they joined (the
sign-in page gets `sso_error=organization_connection`). API keys aren't
sign-ins: they work until the member is removed or the key is revoked.

The console warns password users before they link an organization account, and
after a failed password sign-in with any address in the organization's domain.
A member who asks for a reset link gets an explanation instead.

None of this can be undone: detaching the connection leaves members without a
password. Check a connection's `domains` before you attach it, and attach every
connection that serves the organization's domains. If you detach the last one,
members can't sign in to the console until you attach another, though their API
keys keep working.

### What a member can do with their own account

| Action | For a member |
|---|---|
| Sign in with a password, login name or phone code | Refused |
| Single sign-on, or link an organization account (`POST /auth/sso/identities/link`, including the link that waits) | Only through its organization's connections |
| Disconnect an organization account | Refused for its organization's (409, `error.type` `organization_identity`). Others can go unless it's the last way in (`last_sign_in_method`) |
| Set, change or reset a password, in **Settings**, by reset link or with `python -m serving.auth.reset_password` | Refused |
| Change the email (`POST /auth/email/bind`, or confirm a link sent before joining) | Refused (403): the email keeps the account in the organization's domains |
| Delete the account (`POST /auth/delete-account`) | Refused (403). An organization administrator removes the member instead |
| Confirm a sensitive action | Only by signing in at its organization's connection, never with a password or phone code |
| Add two-factor authentication | Not possible, since it takes a password; the identity provider asks for its own second factor. An authenticator added before joining stays, and removing it takes a recent code. No sign-in asks for a code; see [Requiring two-factor authentication of administrators](deployment.md#requiring-two-factor-authentication-of-administrators) for where one is asked |
| Bind a phone | Allowed, but the phone signs nothing in and confirms nothing |
| Change name and avatar, manage API keys and projects, sign out, switch accounts | Allowed. The organization sees keys by name and can revoke them |

Accounts with the `admin` role are exempt from all of this and keep every way
in, so they can sign in when the identity provider is down. An `ADMIN_EMAILS`
address counts only once the account has the role, which it gets at the next
gateway start, sign-in or token refresh while its role is `free` and its
address is verified. With `ADMIN_TWO_FACTOR_REQUIRED` on, it also needs an
authenticator, which a member can't add without a password. So promote a
member with `ops/admin/create_admin.py` on the host; they can then set a
password and add an authenticator.

## Set an organization up

Use the **Organizations** tab in Admin, or the Admin API with
`Authorization: Bearer <token>`, where the token is `ADMIN_TOKEN` or a console
session's access token (`access_token` from `POST /auth/login`).

1. **Connect the identity provider** as [Single Sign-On](sso.md) describes, and
   note its `id` in `SSO_PROVIDERS`.
2. **Create the organization.** In the console, select **New organization** and
   give a name, the connection and a monthly limit. With the API:

   ```bash
   curl -s https://your-gateway.example/admin/organizations \
     -H "Authorization: Bearer $ADMIN_TOKEN" \
     -H 'Content-Type: application/json' \
     -d '{"name": "Example University", "provider_ids": ["example-univ"], "monthly_limit_usd": "1000"}'
   ```

   The response has the organization's `id` and `members_added`, the number of
   accounts that had already signed in through the connection. Omit
   `monthly_limit_usd` for no limit.
3. **Make the first administrator.** Have the person sign in through the
   connection once so they're a member. Then open the organization's
   **Settings**, pick them under **Organization administrators** and select
   **Add administrator**. With the API, take their user id from
   **Admin → Users**:

   ```bash
   curl -s -X PUT \
     "https://your-gateway.example/admin/organizations/$ORGANIZATION_ID/members/$USER_ID/role" \
     -H "Authorization: Bearer $ACCESS_TOKEN" \
     -H 'Content-Type: application/json' \
     -d '{"role": "admin", "password": "<your password>"}'
   ```

   This asks you to confirm who you are, so use your own session's access
   token; `ADMIN_TOKEN` can't grant the role. Send your `password`, or, if you
   use an authenticator app, enter a code in that session first and leave
   `password` out. `{"role": "member"}` removes the role without confirmation.

| Other calls | What they do |
|---|---|
| `GET /admin/organizations` | List organizations with usage; see [See each organization and its usage](#see-each-organization-and-its-usage) |
| `GET /admin/organizations/names` | Every `id` and `name` in one read, for the **Admin → Users** filter |
| `GET /admin/organizations/{id}`, `PATCH /admin/organizations/{id}` | Show one; change `name` or `monthly_limit_usd` (`null` clears the limit) |
| `PUT /admin/organizations/{id}/connections/{provider_id}` | Attach a connection. Every account that matches the member rule, isn't deleted and has no organization joins, and its sessions end |
| `DELETE /admin/organizations/{id}/connections/{provider_id}` | Detach a connection. Members stay; new accounts no longer join |
| `POST /admin/organizations/{id}/suspend`, `POST /admin/organizations/{id}/restore`, `DELETE /admin/organizations/{id}` | See [Suspend, restore and delete an organization](#suspend-restore-and-delete-an-organization) |

Organizations refer to connections by `id`. If you change an entry's `id` in
`SSO_PROVIDERS`, the organization shows that connection as unavailable; the
members stay, and you attach the new `id`.

## The organization of an account in Admin

**Admin → Users** has an **Organization** column. `GET /admin/users` and
`GET /admin/users/{user_id}/detail` return `organization`: `null`, or the
organization's id, name and status plus the account's role there. Filter with
`organization_id=<id>` or `organization_id=none`. A member of a suspended
organization keeps an `active` account status; the column shows "suspended"
under the organization's name, and the details say the gateway refuses the
account.

## See each organization and its usage

The **Organizations** tab lists organizations with a period's usage, with
totals, a tab per status, search by name or domain, and sorting.
`GET /admin/organizations` returns the same list:

```bash
curl -s "https://your-gateway.example/admin/organizations?period=7d&sort_by=spend&order=desc" \
  -H "Authorization: Bearer $ADMIN_TOKEN"
```

| Parameter | Values |
|---|---|
| `period` | `1d`, `7d` or `30d`. Without it, rows have no usage |
| `status` | `all` (default), `active` or `suspended` |
| `search` | Part of a name, or of an email domain of the organization's connections |
| `sort_by`, `order` | `name` (default), `members`, `requests`, `spend` or `month_spend`; `asc` or `desc`. `requests` and `spend` need a `period` |
| `limit`, `offset` | A page of at most 200. Without `limit`, every organization |

Rows have the fields of `GET /admin/organizations/{id}` plus `domains`. With
`period` they also have `requests` and `cost_usd`, covering all the members'
requests in the period including failed and free ones, and `spend_share`, the
share of all organizations' spend (0 to 1). Without `period` these are `null`,
in `totals` too, and the gateway doesn't read usage at all. `totals` and
`status_counts` ignore `status` and `search`; `total` counts the filtered rows.
`available_connections` lists the `SSO_PROVIDERS` entries no organization owns.

Usage counts from the day each account joined, including the whole of that
day, so on that day a row can show more requests than the organization's
Overview, which starts at the moment of joining. `spent_month_usd` is what the
limit is checked against.

### The pages of one organization

Selecting an organization opens the five pages of the organization console
under `/dashboard/admin/organizations/{id}`. Its **Settings** page adds what
only you can change: status, SSO connections, administrators and monthly
limit. Every route under `/user/organization` also works for you under
`/admin/organizations/{id}`, with the same parameters and response:

- [What an organization administrator sees](../user/organizations.md#what-an-organization-administrator-sees)
- [What an organization administrator can change](../user/organizations.md#what-an-organization-administrator-can-change)

```bash
curl -s "https://your-gateway.example/admin/organizations/$ORGANIZATION_ID/members?period=30d" \
  -H "Authorization: Bearer $ADMIN_TOKEN"
```

There you act as the organization, under its rules:

- A member action can't target an organization administrator or a platform
  administrator. To restore a member whose role is above `free`, reactivate it
  in **Admin → Users** instead, which asks you to confirm.
- The organization's audit log shows "Platform administrator" as the actor.
  Only your view, at `/admin/organizations/{id}/audit-log`, shows which one.
- The organization can restore a member you remove there, and the member is
  told a platform administrator removed them. To remove someone for good,
  suspend the account in **Admin → Users**; only you can reactivate it, and
  reactivating a member the organization removed makes them active for the
  organization too. An account can't be suspended twice, so to make a
  suspension the organization made your own, write a suspension message for it
  in **Admin → Users**. The organization can then no longer restore the member.
- These routes keep working while the organization is suspended.

## Suspend, restore and delete an organization

### Suspend and restore

Suspending blocks the members and changes nothing else. Use
**Suspend organization** and **Restore organization** on the organization's
**Settings** page (one confirmation each), or:

```bash
curl -s -X POST \
  "https://your-gateway.example/admin/organizations/$ORGANIZATION_ID/suspend" \
  -H "Authorization: Bearer $ADMIN_TOKEN"
```

While it's suspended, the gateway refuses every member, organization
administrators included:

- every request with an API key, even free ones such as listing models,
  uploading a file or fetching a batch result;
- requests services send on their behalf, including the Cloud Agent's model
  calls;
- every console page except sign-out, and single sign-on, so a first sign-in
  through the organization's connections creates no account;
- [API key authorization](api-key-authorization.md) for their accounts, which
  returns `access_denied`.

API key requests get a 403:

```json
{
  "error": "Organization suspended",
  "code": "organization_suspended",
  "organization": "Example University",
  "contact_email": "support@your-gateway.example",
  "message": "Organization 'Example University' is suspended. Contact an administrator of your organization."
}
```

On `/v1/messages` and under `/anthropic`, the refusal uses Anthropic's error
form (`permission_error`, `Organization suspended`). The console and sign-in
page treat members as suspended accounts. Platform administrators (accounts
with the `admin` role) aren't suspended, so you can still sign in and restore
the organization.

Accounts, API keys and sessions are untouched, so
`POST /admin/organizations/{id}/restore` brings everything back as it was.
`status` in `GET /admin/organizations/{id}` is `active` or `suspended`.

- Requests already running finish.
- The process that handled your call applies the change from the next request.
  Other processes do too for API key requests, but can take 30 seconds for
  `GET /v1/models` and 60 seconds for sessions. Restores behave the same.
- Members' batches pause instead of failing, and resume within 5 minutes of a
  restore. One whose deadline passes meanwhile expires.

### Delete

Deleting is permanent; suspend instead if you only want to stop an
organization for a while. On its **Settings** page, select
**Delete organization**, type its name and confirm who you are. With the API,
`confirm_name` must match exactly, and you need your own session token because
`ADMIN_TOKEN` can't confirm:

```bash
curl -s -X DELETE \
  "https://your-gateway.example/admin/organizations/$ORGANIZATION_ID" \
  -H "Authorization: Bearer $ACCESS_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"confirm_name": "Example University", "password": "<your password>"}'
```

A delete:

- suspends every active member except platform administrators and accounts
  awaiting approval. Their sessions end, their API keys are revoked, and the
  suspension message names the organization;
- removes the organization with its memberships, administrators, limits and
  the models it turned off for members. Accounts, usage and audit rows stay;
- switches its connections' `SSO_PROVIDERS` entries off (`"enabled": false`),
  because an entry left on with `auto_create` would give every first-time
  sign-in a personal account. The console always does this; send
  `"disable_connections": false` through the API to keep the entries as they
  are.

The response gives the number of suspended accounts and the `id` of each entry
switched off. A refusal has a `code`:

| Status and code | Why |
|---|---|
| 409 `confirm_name_mismatch` | `confirm_name` isn't the organization's name |
| 409 `settings_invalid` | `SSO_PROVIDERS` is invalid, so its entries can't be switched off. Fix it in **Admin → Settings**, or send `"disable_connections": false` |
| 409 `last_sign_in` | You yourself sign in only through this organization's connections. Set a password first, or send `"disable_connections": false` |
| 409 `settings_changed` | Settings were saved while the delete ran. Nothing changed; try again |
| 503 `settings_unavailable` | The gateway can't read its settings. Nothing changed; try again once the database is connected |
| `settings_refused` | The settings refused the change, with their own status and message. Nothing changed |
| 409 `organization_changed` | The organization was renamed or gained a connection meanwhile. Nothing was deleted; read it again and retry |
| 500 `delete_incomplete` | It failed after it started switching entries off, and the organization still exists. The message says whether the entries are off or may be. Check `SSO_PROVIDERS` in **Admin → Settings**, then retry |

The entries are switched off first because that can be reversed and a delete
can't. The two steps aren't one transaction: if the delete then fails, the
organization remains but nobody can start a sign-in through its connections.
Retry, or switch the entries back on in **Admin → Settings**. Other processes
pick up the change within 10 seconds, and until then a first sign-in on one of
them can still create a personal account.

A switched-off entry locks out everyone who signs in through it, including
accounts in no organization and `admin` accounts. Those who signed in only
through it, and former members you reactivate in **Admin → Users**, have no
password and must set one with **Forgot password**, which needs outgoing email.
Reactivated former members belong to no organization, and their API keys stay
revoked. To reuse a connection, attach it to an organization before you switch
its entry back on; in the other order, `auto_create` creates personal accounts
in between.

## The audit log

Every action on this page, and every organization administrator action, writes
an audit row tagged with the organization. Read them with
`GET /admin/audit-log?organization_id=<id>`. Organization administrators see
your rows with the actor `platform_administrator` and no account id or email.

| Action | Written when |
|---|---|
| `organization.create`, `organization.update` | You create or rename the organization |
| `organization.connection.attach`, `organization.connection.detach` | You attach or detach a connection. An attach writes one row with the number of new members |
| `organization.admin.add`, `organization.admin.remove`, `organization.limit.set` | You grant or remove the administrator role, or change the monthly limit |
| `organization.suspend`, `organization.restore` | You suspend or restore it. A call that changes nothing writes no row |
| `organization.delete` | You delete it. The row records the number of members, the accounts suspended and the SSO connections |
| `organization.member.join` | An account joins by signing in or linking |
| `organization.default_member_limit.set`, `organization.member_limit.set`, `organization.member.remove`, `organization.member.restore`, `organization.member_models.set`, `organization.member_key.revoke` | An organization administrator, or you through [the pages of one organization](#the-pages-of-one-organization), changes the default or a member's limit, removes or restores a member, changes the models turned off for a member, or revokes a member's API key |

A delete that switches `SSO_PROVIDERS` entries off also writes a
`config.update` row with no organization, as a save in **Admin → Settings**
does. After a `delete_incomplete` that row may be missing, but the setting still
shows who changed it last.

## Stop using an organization

Remove its administrators' role and clear its limit. Members keep signing in
through single sign-on, and stay members because they have no password. To stop
them too, suspend or delete the organization.

## Turn organizations off

Organizations are on by default. To hide them, switch **Organizations** off
under **Admin → Settings → General → Site & features** and select **Save**. That
sets `features.organizations` to `false` in `SITE_CONFIGURATION`, the
[distribution manifest](distribution-customization.md#the-distribution-manifest):

```json
{
  "schema_version": 1,
  "distribution": {"id": "team"},
  "features": {"organizations": false}
}
```

Admin then loses the **Organizations** tab and the **Organization** column and
filter. No account gets the organization console, `GET /user/me` returns
`organization: null`, and routes under `/admin/organizations` and
`/user/organization` return 404 with
`Organizations are turned off on this deployment.` `GET /site-config` reports
`features.organizations: false`; while organizations are on the key is absent,
so older consoles keep working.

Admin, and restoring a configuration backup, refuse to turn the feature off
while any organization exists (409, naming it). Turning it off only hides the
management pages and routes, so a leftover organization would keep its members
passwordless, limited or suspended, with no page to change that. [Delete](#delete)
each one first. To turn the feature back on, switch it on, which removes the
key, or set it to `true`. Single sign-on works the same either way; see
[Single Sign-On](sso.md).
