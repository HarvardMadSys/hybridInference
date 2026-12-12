# Managing Your Organization

This page is for organization administrators: members your gateway's operator has given that role. It explains what you see and what you can change. Operators set organizations up as [Organizations](../operator/organizations.md) describes.

## What an organization administrator sees

An organization administrator has an entry in the navigation of the console,
under **Organization**, with the name of the organization. The entry opens
the organization console. No other account sees the entry.

The pages of the organization console read the routes below
`/user/organization`. A script can call the same routes with the access token
of the administrator's console session. The organization is always the one of
the caller's membership: no call names it. Every other caller gets a 403.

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

The routes that show figures take `period`: `1d`, `7d` or `30d`, the last 1, 7
or 30 days in UTC, with today. The audit log takes it too, and shows every row
without it. "This month" is the calendar month in UTC, the month that an
account's monthly quota uses.

The four spend columns of a member do not follow the period. They are the
columns of **Admin → Users**: today, the last 7 days, this month and all time.
`limit_state=near` keeps the members whose spend of this month is 80% or more
of their monthly limit, and `limit_state=over` those at 100% or more.
`spent_today=true` keeps the members that spent anything today. The two cards
count these two lists. `min_cost_today` and `min_cost_month` are amounts in
USD, or in the ledger currency when the call names it with `currency`.
The member list reads the requests, the tokens and the spend of a period only
when the call names one with `period`. Without it these fields are `null`.

The figures of a member start when its account became a member. The pages do
not show the requests that the account made before, nor their models, projects
and API key names. Spend comes from a counter for each UTC day, so the day on
which the account became a member counts as a whole day. One figure counts the
whole calendar month: the spend of this month, which a row shows beside the
monthly limit. The gateway compares the limit with the whole month.

Money fields follow [Accounting Currency](../operator/accounting.md): the `*_usd` fields,
and the native amounts with `currency` on a ledger that is not in USD.

No route shows these:

- the content of a request: the prompt, the response, the tools or the error
  text;
- the value of an API key, or the prefix that begins it. A request row and the
  panel of a member show the name of a key only;
- the address that a request or a management action came from;
- an account that is not a member, or a different organization;
- the configuration of the deployment, or the client secret of an SSO
  connection.

## What an organization administrator can change

On **Members**, a click on a row opens a panel with the details of the member
and the actions on that member: **Set monthly limit**, **Models**, **Revoke**
for an API key, **Remove from organization** and **Restore member**.
**Settings** has the default monthly limit for a member. The actions call
these routes:

| Route | What it does |
|---|---|
| `PUT /user/organization/members/{user_id}/monthly-limit` | Sets the monthly limit of a member. `{"monthly_limit_usd": null}` clears it |
| `PUT /user/organization/default-member-limit` | Sets the default monthly limit for a member. `null` clears it |
| `POST /user/organization/members/{user_id}/remove` | Removes a member |
| `POST /user/organization/members/{user_id}/restore` | Restores a member that the organization removed |
| `PUT /user/organization/members/{user_id}/models` | Sets the models that are off for a member. `{"disabled_models": []}` turns none off |
| `POST /user/organization/members/{user_id}/keys/{key_id}/revoke` | Revokes one API key of a member |

The routes that name a member do not apply to an organization
administrator, to an account with the `admin` role, or to the caller. The
answer is a 409. The row of such a member has `protected: true`, and the
console shows no action in its panel. The default monthly limit does not apply
to these accounts either.

### Turn a model off, and revoke a key

An organization can only take away. It cannot give a member more than you
allow.

- **Models.** An organization administrator turns a model off for one member.
  The organization has a list of its own for this. The list that you set in
  **Admin → Users** is a different list: the organization can read it and
  cannot change it. The gateway refuses a model that is in either list. So an
  organization cannot turn on a model that you turned off.
  `GET /user/organization/members/{user_id}/models` returns the models that
  you let the member use, and the two lists. The organization can turn off
  only those models. Its list does not apply to an organization administrator
  or to an account with the `admin` role, and for these accounts the `GET`
  answers 409 as the change does.
- **API keys.** An organization administrator revokes one API key of a member,
  as the owner of the key does in the console. The key stays revoked, and the
  member can make a new one. `key_id` is the `id` of the key in the panel of
  the member. The panel shows the keys that the account had as a member. It
  does not show a key that was revoked before the account became one.

### Remove and restore a member

To remove a member is to suspend its account, as **Admin → Users** does:

- the account can no longer sign in, through single sign-on either;
- its sessions end and its API keys are revoked;
- its usage history stays.

To restore a member makes the account active again. The revoked API keys stay
revoked, and the member makes new ones.

An organization administrator restores only a member that the organization
removed. An account that you suspended in **Admin → Users** is yours to make
active again. When you make a removed member active again there, the
organization sees the member as active too.

An account cannot be suspended two times. To keep a removed member suspended
on your own authority, write a suspension message for it in **Admin → Users**.
The suspension is then yours, and the organization can no longer restore the
member.

The gateway is not told when the identity provider disables an account. The
person can then no longer sign in, because a member has no password. Until an
administrator removes the member, its open sessions and its API keys keep
working.

## Limits

A request of a member must fit under the limits of its API key, its project
and its account, as every request must, and then under the monthly limit of
its organization.

| Limit | Who sets it | Applies to |
|---|---|---|
| The monthly limit of the organization | You, with `monthly_limit_usd` | What all members are charged in a calendar month in UTC |
| The default monthly limit for a member | An organization administrator | Each member that the organization set no limit for. Not an organization administrator, and not an account with the `admin` role |
| The monthly limit of a member | An organization administrator | That member |
| The monthly quota of an account | You, in **Admin → Users** | That account, a member or not |

A member can thus have two monthly limits: the limit of its organization, and
the monthly quota that you set in **Admin → Users**. The gateway applies the
lower one. An organization administrator sees your quota in the row of the
member and cannot change it. So an organization can bring down what a member
may spend, and cannot raise it above your quota.

An organization administrator cannot set a limit of a member, or the default,
above the limit of the organization. The daily quota of an account does not
change: it comes from the role of the account or from **Admin → Users**.

When you lower the limit of the organization, the limits of its members and
the default stay as they are, also when they are now above it. A request must
be under each limit, so the lower limit decides.

A request that the limit of the organization refuses gets a 429 with `scope`
set to `organization`. The answer names the organization and says when the
month starts again. It contains no amount: the limit and the spend of an
organization are for its administrators to see, and each member can get this
answer.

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

A member that reaches its own limit, the limit of its organization or your
quota, gets the refusal of an account, with `scope` set to `account`.

Things to know:

- **The spend of an organization starts at membership.** What an account was
  charged before it became a member does not count against the limit of the
  organization, and the usage pages do not show it.
- **A change of a limit, of the role of a member or of its models applies
  within 60 seconds.** A revoked key stops within 30 seconds.
- **Requests that run at the same time** can take an organization a little
  past its limit, as they can for the quota of an account. Each gateway
  process counts the requests it has in flight and the costs it has not
  written yet. It does not see those of the other processes. With N worker
  processes, the requests in flight can go past the limit by up to about N
  times what the organization has left. An organization adds up many members
  across the processes, so this matters more than for one account.
- **A batch** of a member waits while the organization is at its limit, as it
  does for the monthly quota of the account. It continues when the limit is
  raised or the next month starts.
- **A balance poll**, such as `GET /v1/usage`, reports the limits of the key,
  the project and the account. It does not report the limit of the
  organization.
- **On a ledger that is not in USD**, send a limit in the ledger currency as
  `monthly_limit` with `currency`. The offline currency migration converts the
  limits of the organizations that exist.

