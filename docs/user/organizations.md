# Managing Your Organization

If you're an administrator of an organization on a gateway, this page shows you
what the organization console lets you see, what you can change for your
members, and how the spending limits fit together.

An organization groups the accounts of one university or company. Its members
sign in to the console through the organization's own single sign-on, and its
administrators, such as you, see their usage and manage them. Being an
organization administrator is a role inside the organization: it doesn't give
you access to the gateway's **Admin** console. The gateway's operator creates
the organization, names its administrators and sets its monthly limit, as
[Organizations](../operator/organizations.md) describes.

## What an organization administrator sees

In the console's navigation you have an entry under **Organization** with your
organization's name. It opens the organization console. No other account sees
the entry.

Each page of the organization console reads a route below
`/user/organization`, and a script can call the same routes with the access
token of your console session. You never name the organization in a call: it's
always the one you're a member of. Every other caller gets a 403.

| Page | Route | Shows |
|---|---|---|
| **Settings** | `GET /user/organization` | The organization: name, SSO connections, administrators, limits and the spend of this month |
| **Overview** | `GET /user/organization/overview` | Totals of the period: spend, requests, tokens and the number of members with requests. A series of each day. For one day, a series of each hour that has begun; `granularity=hour` gives the hours of 7 days too. For each model: requests, errors, input, output and cached tokens, and spend. The 5 members with the highest spend |
| **Members** | `GET /user/organization/members` | One row for each member: name, email, role, status, last request, and the spend of today, of the last 7 days, of this month with the monthly limit, and of all time. Takes `period`, `search`, `status`, `limit_state`, `spent_today`, `min_cost_today`, `min_cost_month`, `sort_by`, `order`, `limit` and `offset` |
| **Members**, the two cards | `GET /user/organization/members/summary` | The members near or over their monthly limit, and the members with the highest spend today: the number, and the first 5 |
| **Members**, in the panel of a member | `GET /user/organization/members/{user_id}` | One member: the same figures, the spend of each of the last 30 days, the spend of each model, and the last requests. Whether the account has an API key, a second factor and a verified email. Its projects and its API keys by name, with their spend. The models that are off for it |
| **Usage**, the four cards | `GET /user/organization/usage/volume` | The requests of the last hour, day, week and month: how many were OK, how many failed, and the average latency |
| **Usage → Requests** | `GET /user/organization/usage/requests` | One row for each request, newest first: time, member, project, name of the API key, model, status code, tokens and cost. Takes `search`, `model`, `status`, `limit`, and `before` for the next page |
| **Usage → By model** | `GET /user/organization/usage/models` | Requests, errors, tokens and spend of each model |
| **Usage → By member** | `GET /user/organization/usage/members` | Requests, tokens and spend of each member |
| **Audit log** | `GET /user/organization/audit-log` | The management actions of this organization, each with its details: for a change, the old value and the new value. Takes `category`, `member`, `search`, `limit` and `offset` |

### Periods, filters and money

The routes that show figures take `period`: `1d`, `7d` or `30d`, meaning the
last 1, 7 or 30 days in UTC, including today. The audit log takes it too, and
shows every row when you leave it out. "This month" is the calendar month in
UTC, the same month an account's monthly quota uses.

A member's four spend columns don't follow the period. They're always today,
the last 7 days, this month and all time, the same columns the operator sees
in **Admin → Users**. The member list fills in a period's requests, tokens and
spend only when the call names one with `period`; without it those fields are
`null`.

To narrow the member list:

- `limit_state=near` keeps the members whose spend this month is 80% or more of
  their monthly limit, and `limit_state=over` those at 100% or more.
- `spent_today=true` keeps the members who spent anything today.
- `min_cost_today` and `min_cost_month` are amounts in USD, or in the ledger
  currency when the call names it with `currency`.

The two cards on **Members** count the `near`-or-`over` list and the
`spent_today` list.

Money fields follow [Accounting Currency](../operator/accounting.md): the
`*_usd` fields, and the native amounts with `currency` on a ledger that isn't
in USD.

### Figures start when an account joins

A member's figures start when the account became a member. The pages don't
show the requests the account made before that, or their models, projects and
API key names.

Spend comes from a counter for each UTC day, so the day an account joined
counts as a whole day. One figure always covers the whole calendar month: the
spend of this month, which a row shows beside the monthly limit. That's the
figure the gateway compares with the limit.

### What the organization console never shows

No route shows:

- the content of a request: the prompt, the response, the tools or the error
  text;
- the value of an API key, or the prefix that begins it. A request row and the
  panel of a member show the name of a key only;
- the address that a request or a management action came from;
- an account that is not a member, or a different organization;
- the configuration of the deployment, or the client secret of an SSO
  connection.

## What an organization administrator can change

On **Members**, click a row to open a panel with the member's details and the
actions you can take: **Set monthly limit**, **Models**, **Revoke** for an API
key, **Remove from organization** and **Restore member**. **Settings** holds
the default monthly limit for a member. Behind them are these routes:

| Route | What it does |
|---|---|
| `PUT /user/organization/members/{user_id}/monthly-limit` | Sets the monthly limit of a member. `{"monthly_limit_usd": null}` clears it |
| `PUT /user/organization/default-member-limit` | Sets the default monthly limit for a member. `null` clears it |
| `POST /user/organization/members/{user_id}/remove` | Removes a member |
| `POST /user/organization/members/{user_id}/restore` | Restores a member that the organization removed |
| `PUT /user/organization/members/{user_id}/models` | Sets the models that are off for a member. `{"disabled_models": []}` turns none off |
| `POST /user/organization/members/{user_id}/keys/{key_id}/revoke` | Revokes one API key of a member |

Some members are out of your reach: other organization administrators,
accounts with the gateway's `admin` role, and yourself. A route that names one
of them answers 409. Their row has `protected: true`, and the console shows no
actions in their panel. The default monthly limit doesn't apply to them either.

### Turn a model off, and revoke a key

Your organization can only take away. It can't give a member more than the
gateway's operator allows.

- **Models.** You can turn a model off for one member. Your organization keeps
  its own list of these. The operator keeps a separate list in
  **Admin → Users**, which you can read but not change. The gateway refuses a
  model that's on either list, so you can't turn on a model the operator
  turned off. `GET /user/organization/members/{user_id}/models` returns the
  models the operator lets the member use, and both lists; you can turn off
  only those models. Your list doesn't apply to an organization administrator
  or to an account with the `admin` role, and for these accounts the `GET`
  answers 409, as the change does.
- **API keys.** You can revoke one API key of a member, as the key's owner can
  in the console. The key stays revoked, and the member can make a new one.
  `key_id` is the `id` of the key in the member's panel. The panel shows the
  keys the account had as a member, not a key that was revoked before the
  account joined.

### Remove and restore a member

Removing a member suspends their account, the same way the operator's
**Admin → Users** does:

- the account can no longer sign in, through single sign-on either;
- its sessions end and its API keys are revoked;
- its usage history stays.

Restoring a member makes the account active again. The revoked API keys stay
revoked, and the member makes new ones.

You can restore only a member that your organization removed. If the operator
suspended the account in **Admin → Users**, only the operator can make it
active again. And if the operator reactivates a member you removed, your
organization sees the member as active too.

An account can't be suspended twice. If the operator wants a member you
removed to stay suspended on their own authority, they write a suspension
message for it in **Admin → Users**. The suspension is then theirs, and you
can no longer restore the member.

The gateway isn't told when your identity provider disables an account. The
person can't sign in any more, because a member has no password, but their
open sessions and API keys keep working until an administrator removes the
member.

## Limits

A member's request has to fit under the limits of its API key, its project and
its account, like every request, and then under the monthly limit of the
organization.

| Limit | Who sets it | Applies to |
|---|---|---|
| The monthly limit of the organization | The gateway's operator, with `monthly_limit_usd` | What all members are charged in a calendar month in UTC |
| The default monthly limit for a member | You, an organization administrator | Each member that the organization set no limit for. Not an organization administrator, and not an account with the `admin` role |
| The monthly limit of a member | You, an organization administrator | That member |
| The monthly quota of an account | The gateway's operator, in **Admin → Users** | That account, a member or not |

So a member can have two monthly limits: the one your organization sets, and
the monthly quota the operator sets in **Admin → Users**. The gateway applies
the lower one. You see the operator's quota in the member's row but can't
change it. That means you can bring down what a member may spend, but you
can't raise it above the operator's quota.

You can't set a member's limit, or the default, above the organization's limit.
The daily quota of an account doesn't change: it comes from the account's role
or from **Admin → Users**.

If the operator lowers the organization's limit, your member limits and the
default stay as they are, even when they're now above it. A request must be
under every limit, so the lower one decides.

### When a request is refused

A request that the organization's limit refuses gets a 429 with `scope` set to
`organization`. The answer names the organization and says when the month
starts again. It contains no amount, because any member can get this answer,
and the organization's limit and spend are for its administrators to see.

```json
{
  "error": "Organization monthly limit exceeded",
  "code": "budget_exceeded",
  "scope": "organization",
  "window": "month",
  "organization": "Example University",
  "reset_at": "2026-12-01T00:00:00+00:00",
  "contact_email": "support@your-gateway.example",
  "message": "Organization 'Example University' reached its monthly limit. Contact an administrator of your organization.",
  "retry_after": 1123200
}
```

A member who reaches their own limit, the one your organization set for them,
or the operator's quota gets the ordinary account refusal, with `scope` set to
`account`.

### Things to know

- **Your organization's spend starts at membership.** What an account was
  charged before it joined doesn't count against the organization's limit, and
  the usage pages don't show it.
- **A change to a limit, to a member's role or to their models applies within
  60 seconds.** A revoked key stops within 30 seconds.
- **Requests that run at the same time** can take the organization a little
  past its limit, as they can for an account's quota. Each gateway process
  counts the requests it has in flight and the costs it hasn't written yet, but
  can't see those of the other processes. With N worker processes, the
  requests in flight can go past the limit by up to about N times what the
  organization has left. An organization adds up many members across the
  processes, so this matters more than for one account.
- **A member's batch** waits while the organization is at its limit, as it
  does for the account's monthly quota. It continues when the limit is raised
  or the next month starts.
- **A balance poll**, such as `GET /v1/usage`, reports the limits of the key,
  the project and the account. It doesn't report the organization's limit.
- **On a ledger that isn't in USD**, send a limit in the ledger currency as
  `monthly_limit` with `currency`. The operator's offline currency migration
  converts the limits of existing organizations.
