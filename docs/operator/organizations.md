# Organizations

If your gateway serves the people of a university or a company through
[single sign-on](sso.md), you can give that organization a place of its own,
where its administrators see and manage their members. This page shows you how
to create an organization, name its administrators and set its limits, and how
to suspend, restore or delete it. What the organization's administrators see
and can change is on [Managing Your Organization](../user/organizations.md),
the page written for them.

A deployment without organizations behaves as it did before, with one
exception: an account can connect an organization account under
**Settings → Single sign-on** only when its own email is in the provider's
`domains`. [Single Sign-On](sso.md) describes this rule.

## What an organization is

An organization is a record of its own in the gateway. It owns one or more SSO
connections and the accounts of its members. An SSO connection is one entry of
`SSO_PROVIDERS`, the provider that [Single Sign-On](sso.md) describes.

- **A member** is an account that has an email in the `domains` of one of the
  organization's SSO connections, and an organization account of that
  connection linked to it. An account becomes a member at its first sign-in
  through the connection, when its owner connects the organization account
  under **Settings → Single sign-on**, or when you attach the connection to
  the organization.
- **An organization administrator** is a member you give that role. They see
  the members' usage and manage them. The role gives no access to **Admin**,
  and the `admin` role gives no role in an organization.
- **An account is in one organization at most, and so is an SSO connection.**
  A person who also wants a personal account registers a second account with
  another email.

A membership ends when the account is deleted permanently, or when you delete
the organization. Members stay members when you detach an SSO connection, and
when an account's email changes later.

### How a member signs in

A member signs in through single sign-on only. The organization owns the
account, so its identity provider decides who gets in.

- When an account becomes a member, the gateway removes its password and its
  password reset links. That includes accounts that become members when you
  attach a connection: from then on they sign in through the connection.
- When you attach a connection, the sessions of the accounts that become
  members end, so a person the identity provider has disabled isn't left
  signed in. An account that becomes a member at a sign-in or a link keeps
  that session.
- A member signs in only through an SSO connection of their organization. An
  organization account of another connection doesn't sign them in, even one
  the account linked before it became a member, and the account can't link
  one. The sign-in page then gets `sso_error=organization_connection`. A
  member also confirms a sensitive action only at a connection of their
  organization.
- A member can't set a password, in **Settings** or with a reset link, and a
  phone code doesn't sign them in.
- An API key isn't a sign-in. A member's keys work until the member is removed
  or a key is revoked.
- `python -m serving.auth.reset_password` refuses a member too.

An account with the `admin` role is the exception. It keeps its password and
every way in, so that it can still sign in when the identity provider is down.
An address in `ADMIN_EMAILS` counts once the account has the role. The account
gets it at the next start of the gateway, or at its next sign-in or token
refresh, while its role is still `free` and its address is verified. With
`ADMIN_TWO_FACTOR_REQUIRED` on, it also needs an authenticator first, which a
member can't add without a password. So give a member the role on the host with
`ops/admin/create_admin.py`; after that, they can set a password and add one.

A person who registered with a password and connects the organization account
later is told what's happening:

- Before the connection, the console says that the account will sign in
  through the organization only, and that its password is removed.
- After a failed password sign-in with an address of the organization, the
  sign-in page says that the organization's accounts must sign in through
  single sign-on, and offers that sign-in. It says this for every address in
  the domain, even one that has no account.
- A member who asks for a reset link gets an email that explains how the
  account signs in, instead of the link.

This can't be undone. A member stays a member when you detach the connection,
and their account stays without a password. Check a connection's `domains`
before you attach it.

Attach every SSO connection that answers for the organization's email
domains. If you detach an organization's last connection, its members can't
sign in to the console until you attach one again. Their API keys keep working.

### What a member can do with their own account

The organization's identity provider decides who signs in to a member's
account, and the organization's administrators decide what happens to it. Here
is how the gateway handles each action members can take on their own account:

| Action | For a member |
|---|---|
| Password sign-in, sign-in with a login name | Refused: the account has no password |
| Phone-code sign-in | Refused |
| Single sign-on | Through a connection of its organization only |
| Link an organization account (`POST /auth/sso/identities/link`, the link that waits) | Only one of a connection of its organization |
| Disconnect an organization account | Refused for the one of its organization (409, `error.type` `organization_identity`). Another one can go, never the last way in (`last_sign_in_method`) |
| Set, change or reset a password, the command-line reset | Refused |
| Change the email (`POST /auth/email/bind`, and confirming a link sent before the account became a member) | Refused (403): the email keeps the account in the organization's domains |
| Delete the account (`POST /auth/delete-account`) | Refused (403). An organization administrator removes the member instead |
| Confirm a sensitive action | At a connection of its organization only. A password or a phone code does not confirm |
| Bind a phone | Allowed. The phone signs nothing in and confirms nothing |
| Two-factor authentication | Not added here: adding an authenticator takes a password, and the identity provider asks for its own second factor. One added before the account joined stays, and removing it takes a recent code. No sign-in asks for a code; see [Requiring two-factor authentication of administrators](deployment.md#requiring-two-factor-authentication-of-administrators) for where one is asked |
| Name and avatar | Allowed |
| API keys, projects | Allowed. The organization sees the keys by name and can revoke one |
| Sign out, switch accounts | Allowed |

None of these rules applies to an account with the `admin` role.

## Set an organization up

You can do each step on the **Organizations** tab of the Admin console, or with
the Admin API. Every API call takes `Authorization: Bearer <token>`, where the
token is `ADMIN_TOKEN` or the access token of an administrator's console
session (`POST /auth/login` returns it as `access_token`).

1. **Connect the identity provider** as [Single Sign-On](sso.md) describes,
   and note the `id` of its entry in `SSO_PROVIDERS`.
2. **Create the organization** from that SSO connection. In the console,
   select **New organization** and give a name, the connection and a monthly
   limit. With the API:

   ```bash
   curl -s https://your-gateway.example/admin/organizations \
     -H "Authorization: Bearer $ADMIN_TOKEN" \
     -H 'Content-Type: application/json' \
     -d '{"name": "Example University", "provider_ids": ["example-univ"], "monthly_limit_usd": "1000"}'
   ```

   The answer holds the organization's `id`, and `members_added`: the number
   of accounts that had already signed in through the connection and are now
   members. Leave `monthly_limit_usd` out for an organization without a limit.
3. **Make the first administrator.** The person signs in through the SSO
   connection once, which makes their account a member. In the console, open
   the organization, go to **Settings**, choose the member under
   **Organization administrators** and select **Add administrator**. With the
   API, find the account in **Admin → Users**, copy its user id, and call:

   ```bash
   curl -s -X PUT \
     "https://your-gateway.example/admin/organizations/$ORGANIZATION_ID/members/$USER_ID/role" \
     -H "Authorization: Bearer $ACCESS_TOKEN" \
     -H 'Content-Type: application/json' \
     -d '{"role": "admin", "password": "<your password>"}'
   ```

   This call asks you to confirm who you are, as raising an account's role in
   **Admin → Users** does, so send it with the access token of your own console
   session: `ADMIN_TOKEN` can't give the role. If your account has a password,
   send it in `password`. If it has an authenticator app, enter a code in that
   session first and leave out `password`. `{"role": "member"}` takes the role
   back and asks for no confirmation.

The other calls:

| Call | What it does |
|---|---|
| `GET /admin/organizations` | Lists the organizations with the usage of a period. See [See each organization and its usage](#see-each-organization-and-its-usage) |
| `GET /admin/organizations/names` | Lists the `id` and the `name` of each organization, in one read. The filter of **Admin → Users** uses it |
| `GET /admin/organizations/{id}` | Shows one organization |
| `PATCH /admin/organizations/{id}` | Changes `name` or `monthly_limit_usd`. `null` clears the limit |
| `PUT /admin/organizations/{id}/connections/{provider_id}` | Attaches an SSO connection. Each account that matches the member rule, is in no organization and is not deleted becomes a member, and its sessions end |
| `DELETE /admin/organizations/{id}/connections/{provider_id}` | Detaches an SSO connection. The members stay. New accounts of the connection do not become members |
| `POST /admin/organizations/{id}/suspend` | Suspends the organization: the gateway refuses its members |
| `POST /admin/organizations/{id}/restore` | Restores a suspended organization |
| `DELETE /admin/organizations/{id}` | Deletes the organization. This cannot be undone |

[Suspend, restore and delete an organization](#suspend-restore-and-delete-an-organization)
covers the last three.

An organization stores the `id` of each of its SSO connections. If you change
an entry's `id` in `SSO_PROVIDERS`, the organization loses that connection and
shows it as not available. The members stay; attach the new `id`.

## The organization of an account in Admin

**Admin → Users** shows each account's organization. In `GET /admin/users`,
every row has `organization`: the organization's id, name and status, and the
account's role there, or `null`. `organization_id=<id>` keeps the members of
one organization, and `organization_id=none` the accounts that have none.
`GET /admin/users/{user_id}/detail` has the same field.

A member of a suspended organization has an account that is itself `active`;
the suspension shows in its organization's `status`. The **Organization**
column says "suspended" under the name of such an organization, and the
account's details say that the gateway refuses the account.

## See each organization and its usage

The **Organizations** tab of the Admin console lists the organizations with
the usage of a period: the totals, a tab for each status, a search by name or
domain, and a sort on each figure. Select a row to open that organization's
pages.

`GET /admin/organizations` gives the same list:

```bash
curl -s "https://your-gateway.example/admin/organizations?period=7d&sort_by=spend&order=desc" \
  -H "Authorization: Bearer $ADMIN_TOKEN"
```

| Parameter | Values |
|---|---|
| `period` | `1d`, `7d` or `30d`. Without it, the rows have no usage |
| `status` | `all` (the default), `active` or `suspended` |
| `search` | A part of the name of an organization, or of an email domain of its SSO connections |
| `sort_by`, `order` | `name` (the default), `members`, `requests`, `spend` or `month_spend`; `asc` or `desc`. `requests` and `spend` need a `period` |
| `limit`, `offset` | One page, of 200 organizations at most. Without `limit`, each organization |

Each row has everything `GET /admin/organizations/{id}` has, plus `domains`:
the email domains of its SSO connections. With `period`, a row also has:

- `requests` and `cost_usd`: the requests and the spend of its members in the
  period. A request that failed or cost nothing is counted too;
- `spend_share`: its part of the spend of all organizations in the period,
  from 0 to 1.

Without `period`, these are `null`, in each row and in `totals`, and the
gateway doesn't read the usage at all.

`totals` and `status_counts` cover all organizations: they don't change when
`status` or `search` narrows the rows. `total` is the number of rows after
both filters. `available_connections` lists the `SSO_PROVIDERS` entries that
belong to no organization.

As on the organization's own pages, the figures start on the day each account
became a member: what an account did before it joined isn't counted. The
joining day counts whole, so on that day a row can show more requests than the
organization's Overview, which starts at the moment of joining.
`spent_month_usd` is the amount the gateway compares with the organization's
limit.

### The pages of one organization

In the console, the pages of one organization are the five pages of the
organization console, below `/dashboard/admin/organizations/{id}`. Its
**Settings** page also has what only you can change: the organization's
status, SSO connections, administrators and monthly limit.

Every route below `/user/organization` also answers you below
`/admin/organizations/{id}`, with the same parameters and the same answer. The
organization administrators' page lists them:

- [What an organization administrator sees](../user/organizations.md#what-an-organization-administrator-sees)
- [What an organization administrator can change](../user/organizations.md#what-an-organization-administrator-can-change)

For example:

```bash
curl -s "https://your-gateway.example/admin/organizations/$ORGANIZATION_ID/members?period=30d" \
  -H "Authorization: Bearer $ADMIN_TOKEN"
```

Things to know:

- **The organization console's rules apply.** A member action can't target an
  organization administrator or a platform administrator.
- **What you do there counts as the organization's action.** The
  organization's audit log records it with "Platform administrator" as the
  actor. The organization can restore a member you remove there, and the
  member is told that a platform administrator removed them.
- **To stop an account in a way the organization can't undo**, suspend it in
  **Admin → Users**. Only you can make that account active again. When you
  reactivate a member the organization removed, the organization sees the
  member as active too. An account can't be suspended twice, so to keep a
  member the organization removed suspended on your own authority, write a
  suspension message for it in **Admin → Users**: the suspension is then
  yours, and the organization can no longer restore the member.
- **The audit log** at `/admin/organizations/{id}/audit-log` shows you the
  account of a platform administrator. The organization doesn't see it.
- **A suspended organization** can still be read and changed through these
  routes.

## Suspend, restore and delete an organization

### Suspend and restore

Suspending an organization stops its members and changes nothing else. In the
console, select **Suspend organization** on its **Settings** page, and
**Restore organization** to undo it. Each asks you once to confirm. With the
API:

```bash
curl -s -X POST \
  "https://your-gateway.example/admin/organizations/$ORGANIZATION_ID/suspend" \
  -H "Authorization: Bearer $ADMIN_TOKEN"
```

While an organization is suspended, the gateway refuses each member:

- a request with an API key, on every route. Listing models, uploading a file
  and fetching a batch result cost nothing, and are refused too;
- a request that a service sends on behalf of a member, and a model call of
  the Cloud Agent for a member;
- every page of the console. A member can still sign out;
- a sign-in through single sign-on, which is the only way a member signs in.
  A person who signs in through one of the organization's SSO connections for
  the first time gets no account;
- an application that asks for an API key on a member's account through
  [API key authorization](api-key-authorization.md). It gets `access_denied`
  and no key.

A request with an API key gets a 403 that names the organization:

```json
{
  "error": "Organization suspended",
  "code": "organization_suspended",
  "organization": "Example University",
  "contact_email": "support@your-gateway.example",
  "message": "Organization 'Example University' is suspended. Contact an administrator of your organization."
}
```

On `/v1/messages` and the routes below `/anthropic`, the answer takes the
Anthropic error form, like every refusal there: its type is
`permission_error` and its message is `Organization suspended`.

The console and the sign-in page tell a member the same as they tell a
suspended account.

A suspension applies to every member, organization administrators included.
It doesn't apply to a member who is a platform administrator, that is, an
account with the `admin` role (an address in `ADMIN_EMAILS` counts once the
account has the role). That account is yours, and it has to be able to sign in
so that you can restore the organization.

Only the organization's status changes. Accounts, API keys and sessions stay
as they are, so `POST /admin/organizations/{id}/restore` brings everything
back: the same API keys work, and a session that was open works again.

Things to know:

- **A request already running** when you suspend the organization finishes.
  The next one is refused.
- **How fast.** The gateway process that handled your call refuses a member
  from the next request. Another process of the same deployment refuses a
  request with an API key from the next request too, but can take 30 seconds
  for `GET /v1/models` and 60 seconds for a session. A restore has the same
  delays.
- **A member's batch** waits while the organization is suspended; it isn't
  failed. It continues within 5 minutes after a restore. A batch whose
  deadline passes while it waits expires, as every paused batch does.
- **The status** of an organization is the `status` field of
  `GET /admin/organizations/{id}`: `active` or `suspended`.

### Delete

A delete can't be undone. To stop an organization for a while, suspend it
instead.

In the console, select **Delete organization** on the organization's
**Settings** page, type its name and confirm who you are. The console always
switches the SSO connections off; to keep them on, call the API with
`"disable_connections": false`. With the API:

```bash
curl -s -X DELETE \
  "https://your-gateway.example/admin/organizations/$ORGANIZATION_ID" \
  -H "Authorization: Bearer $ACCESS_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"confirm_name": "Example University", "password": "<your password>"}'
```

`confirm_name` is the organization's exact name. The call asks you to confirm
who you are, like the call that gives the administrator role, so
`ADMIN_TOKEN` can't delete an organization.

A delete:

- suspends the account of every active member. Their sessions end, their API
  keys are revoked, and the suspension message names the organization. It
  doesn't suspend a platform administrator, or an account waiting for
  approval;
- removes the organization with its memberships, its administrators, its
  limits, and the models it turned off for members;
- switches the `SSO_PROVIDERS` entries of its SSO connections off
  (`"enabled": false`). If such an entry stayed on and had `auto_create`,
  everyone who signed in through it for the first time would get a personal
  account. Send `"disable_connections": false` to keep the entries as they are.

The accounts, their usage and the organization's audit rows stay.

The answer has the number of accounts that were suspended, and the `id` of
each entry that was switched off. A refusal has a `code`:

| Status and code | Why |
|---|---|
| 409 `confirm_name_mismatch` | `confirm_name` is not the name of the organization |
| 409 `settings_invalid` | `SSO_PROVIDERS` is not valid, so its entries cannot be switched off. Correct it in **Admin → Settings**, or send `"disable_connections": false` |
| 409 `last_sign_in` | You sign in only through an SSO connection of this organization. Set a password first, or send `"disable_connections": false` |
| 409 `settings_changed` | The settings were saved while the delete ran. Nothing changed. Send the call again |
| 503 `settings_unavailable` | The gateway cannot read its settings. Nothing changed. Send the call again when the database is connected |
| `settings_refused` | The settings refused the change. The status and the message are those that the settings gave. Nothing changed |
| 409 `organization_changed` | The organization got a different name or one more SSO connection while the delete ran. Nothing was deleted. Read the organization, then send the call again |
| 500 `delete_incomplete` | The delete failed after it started to switch the entries off. The organization is still there. The message says if the entries are off, or if they can be off. Read `SSO_PROVIDERS` in **Admin → Settings**, then send the call again |

Things to know:

- **The entries are switched off before the organization is deleted**,
  because an entry can be switched on again and a delete can't be undone. The
  two steps aren't one transaction. If the second fails, the organization is
  still there and nobody can start a sign-in through its SSO connections. Send
  the call again, or switch the entries back on in **Admin → Settings**.
- **An entry that's off stops every account that signs in through it**,
  including accounts in no organization and accounts with the `admin` role. An
  account that signed in only through it can set a password with **Forgot
  password**, which needs outgoing email.
- **Other gateway processes** apply the change to `SSO_PROVIDERS` within 10
  seconds. Until then, a first sign-in on one of them can still create a
  personal account.
- **To make an account active again**, use **Admin → Users**. The account is
  then in no organization, and its API keys stay revoked. It has no password,
  because members have none; its owner sets one with **Forgot password**,
  which needs outgoing email.
- **To use an SSO connection again**, attach it to an organization first, and
  only then switch its entry on in **Admin → Settings**. In the other order,
  an entry with `auto_create` creates personal accounts until it's attached.

## The audit log

Every action on this page, and every action of an organization administrator,
writes a row to the audit log, tagged with the organization it belongs to. You
read one organization's rows with `GET /admin/audit-log?organization_id=<id>`.
An organization administrator reads the rows of their own organization; there,
a row of yours names its actor `platform_administrator`, with no account id or
email.

| Action | Written when |
|---|---|
| `organization.create`, `organization.update` | You make an organization or change its name |
| `organization.connection.attach`, `organization.connection.detach` | You attach or detach an SSO connection. An attach writes one row with the number of new members |
| `organization.admin.add`, `organization.admin.remove` | You give the administrator role or take it back |
| `organization.limit.set` | You change the monthly limit of the organization |
| `organization.default_member_limit.set`, `organization.member_limit.set` | An organization administrator changes the default limit or the limit of a member |
| `organization.member.join` | An account becomes a member at a sign-in or a link |
| `organization.member.remove`, `organization.member.restore` | An organization administrator removes or restores a member |
| `organization.member_models.set` | An organization administrator changes the models that are off for a member |
| `organization.member_key.revoke` | An organization administrator revokes an API key of a member |
| `organization.suspend`, `organization.restore` | You suspend or restore an organization. A call that changes nothing writes no row |
| `organization.delete` | You delete an organization. The row has the number of members, the number of accounts that were suspended, and the SSO connections |

You can take an organization administrator's actions too, through
[the pages of one organization](#the-pages-of-one-organization). The row is the
same, with you as the actor.

A delete that switches `SSO_PROVIDERS` entries off also writes a
`config.update` row, as a save in **Admin → Settings** does. That row belongs
to no organization. A delete that answered `delete_incomplete` may have
switched the entries off without writing this row; the setting then still
shows who changed it last.

## Stop using an organization

Take the administrator role back from each of its administrators and clear
its monthly limit. The members keep their accounts and sign in through single
sign-on as before. They stay members, because their accounts have no password.
To stop the members too, suspend the organization or delete it.

## Turn organizations off

Organizations are on unless you turn them off. If your deployment doesn't use
them, you can drop them from the console: in
**Admin → Settings → General → Site & features**, switch **Organizations** off
and select **Save**. The switch sets `features.organizations` to `false` in the
`SITE_CONFIGURATION` setting, as
[the distribution manifest](distribution-customization.md#the-distribution-manifest)
describes. As JSON, the document is:

```json
{
  "schema_version": 1,
  "distribution": {"id": "team"},
  "features": {"organizations": false}
}
```

While they're off:

- **Admin** has no **Organizations** tab, and **Admin → Users** has no
  **Organization** column or filter.
- No account is offered the organization console. `GET /user/me` answers
  `organization: null`.
- The routes below `/admin/organizations` and `/user/organization` answer 404
  with `Organizations are turned off on this deployment.`
- `GET /site-config` has `features.organizations: false`. While organizations
  are on, it leaves the key out, so a console that predates the setting keeps
  working.

Admin refuses to turn organizations off while one exists, with a 409 that
names it, and so does restoring a configuration backup. Delete each
organization first, as [Delete](#delete) describes. The reason: turning them
off closes only the pages and routes that manage organizations. It changes no
rule for accounts, so an organization left behind would keep its members
without a password, under its limit and its suspension, with no page to
change them.

To turn organizations on again, switch **Organizations** on, which removes the
key, or set `features.organizations` to `true`. Single sign-on works the same
either way; see [Single Sign-On](sso.md).
