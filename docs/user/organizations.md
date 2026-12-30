# Managing Your Organization

An organization groups the accounts of one university or company, whose
members sign in through its single sign-on. Its administrators see members'
usage and manage them, which gives no access to the gateway's **Admin**
console. The gateway's operator creates the organization, appoints its
administrators and sets its monthly limit; see
[Organizations](../operator/organizations.md).

## What an organization administrator sees

Administrators get an entry named after their organization under
**Organization** in the console's navigation, which opens the organization
console.

Its pages read routes under `/user/organization`, which scripts can call with
your console session's access token. The organization is always your own, and
any other caller gets a 403.

| Page | Route | Shows |
|---|---|---|
| **Settings** | `GET /user/organization` | The organization: name, SSO connections, administrators, limits and this month's spend |
| **Overview** | `GET /user/organization/overview` | Totals for the period: spend, requests, tokens and the number of members with requests. A daily series. For one day, an hourly series up to the current hour; `granularity=hour` also gives hours over 7 days. Per model: requests, errors, input, output and cached tokens, and spend. The 5 members who spent most |
| **Members** | `GET /user/organization/members` | One row per member: name, email, role, status, last request, and spend for today, the last 7 days, this month (with the monthly limit) and all time. Takes `period`, `search`, `status`, `limit_state`, `spent_today`, `min_cost_today`, `min_cost_month`, `sort_by`, `order`, `limit` and `offset` |
| **Members**, the two cards | `GET /user/organization/members/summary` | Members near or over their monthly limit, and the members who spent most today: the count, and the first 5 |
| **Members**, a member's panel | `GET /user/organization/members/{user_id}` | One member: the same figures, spend for each of the last 30 days and for each model, and recent requests. Whether the account has an API key, a second factor and a verified email. Its projects and API keys by name, with their spend. The models turned off for it |
| **Usage**, the four cards | `GET /user/organization/usage/volume` | Requests in the last hour, day, week and month: how many succeeded, how many failed, and the average latency |
| **Usage → Requests** | `GET /user/organization/usage/requests` | One row per request, newest first: time, member, project, API key name, model, status code, tokens and cost. Takes `search`, `model`, `status`, `limit`, and `before` for the next page |
| **Usage → By model** | `GET /user/organization/usage/models` | Requests, errors, tokens and spend per model |
| **Usage → By member** | `GET /user/organization/usage/members` | Requests, tokens and spend per member |
| **Audit log** | `GET /user/organization/audit-log` | Management actions in this organization with their details, including the old and new value of each change. Takes `category`, `member`, `search`, `limit` and `offset` |

### Periods, filters and money

- `period` is `1d`, `7d` or `30d`: the last 1, 7 or 30 UTC days, including
  today. Without it the audit log shows everything, and the member list leaves
  its per-period requests, tokens and spend `null`.
- A member's four spend columns (today, 7 days, this month, all time) ignore
  `period`. They match **Admin → Users**, and "this month" is the UTC calendar
  month, as for account quotas.
- `limit_state=near` keeps members at 80% or more of their monthly limit, and
  `limit_state=over` those at 100% or more. The **Members** cards count these
  and `spent_today=true` (members who spent anything today).
- `min_cost_today` and `min_cost_month` are in USD, or in the ledger currency
  passed as `currency`. Money fields follow
  [Accounting Currency](../operator/accounting.md): `*_usd` fields, plus native
  amounts with `currency` on a non-USD ledger.

Figures start when an account joined. Earlier requests, and their models,
projects and key names, never appear. Spend is counted per UTC day, so the
joining day counts in full, but this month's spend, the figure compared with
the monthly limit, always covers the whole month.

The organization console never shows request content (prompts, responses,
tools, error text), API key values or prefixes, source addresses, non-members
or other organizations, deployment configuration, or SSO client secrets.

## What an organization administrator can change

Click a member on **Members** to open their panel, with **Set monthly limit**,
**Models**, **Revoke** for an API key, **Remove from organization** and
**Restore member**. **Settings** has the default monthly limit. The routes:

| Route | What it does |
|---|---|
| `PUT /user/organization/members/{user_id}/monthly-limit` | Sets a member's monthly limit. `{"monthly_limit_usd": null}` clears it |
| `PUT /user/organization/default-member-limit` | Sets the default monthly limit for members. `null` clears it |
| `POST /user/organization/members/{user_id}/remove` | Removes a member |
| `POST /user/organization/members/{user_id}/restore` | Restores a member the organization removed |
| `PUT /user/organization/members/{user_id}/models` | Sets the models turned off for a member. `{"disabled_models": []}` turns none off |
| `POST /user/organization/members/{user_id}/keys/{key_id}/revoke` | Revokes one of a member's API keys |

Other organization administrators, accounts with the gateway's `admin` role
and you yourself are protected: routes aimed at them return 409, their rows
have `protected: true`, their panels show no actions, and the default limit
doesn't apply to them.

### Turn a model off, and revoke a key

You can only take away what the operator allows, never add.

- **Models.** Your organization's list of models turned off for a member sits
  beside the operator's list in **Admin → Users**, which you can read but not
  change. A model on either list is refused.
  `GET /user/organization/members/{user_id}/models` returns both lists and the
  models the operator allows, which are the ones you can turn off. For
  protected accounts it returns 409.
- **API keys.** You can revoke a member's key, as its owner can. It stays
  revoked; the member can create another, unless the operator suspended the
  account's keys or their expiry has passed. An application the key was made for
  is disconnected from the account. `key_id` is the key's `id` in the panel, which
  lists keys the account had as a member, not keys revoked before it joined.

### Remove and restore a member

Removing a member suspends the account, as **Admin → Users** does: no more
sign-in, including SSO, sessions end and API keys are revoked. Usage history
stays. Restoring reactivates the account, but the member has to create new
keys. A suspension or expiry the operator set on the account's keys still
applies to them.

You can restore only members your organization removed, and never a platform
administrator. If the operator
suspended the account, only the operator can reactivate it, and a member the
operator reactivates shows as active to you too. An account can't be
suspended twice: to take over the suspension of a member you removed, the
operator writes a suspension message for it in **Admin → Users**, and you can
no longer restore it.

The gateway isn't told when your identity provider disables someone. They
can't sign in, having no password, but open sessions and API keys keep
working until an administrator removes the member.

## Limits

A member's request must fit under the limits of its API key, project and
account, then the organization's monthly limit.

| Limit | Who sets it | Applies to |
|---|---|---|
| The organization's monthly limit | The gateway's operator, with `monthly_limit_usd` | Everything the members are charged in a calendar month in UTC |
| The default monthly limit for members | You, an organization administrator | Each member without a limit of their own. Not organization administrators, and not accounts with the `admin` role |
| A member's monthly limit | You, an organization administrator | That member |
| An account's monthly quota | The gateway's operator, in **Admin → Users** | That account, member or not |

The lowest applicable limit wins. You can see the operator's quota in a
member's row but not raise a member above it, and you can't set a member limit
or the default above the organization's limit. If the operator later lowers
the organization's limit, your limits stay as they are. Daily quotas come
from the account's role or **Admin → Users**, untouched by the organization.

### When a request is refused

A request over the organization's limit gets a 429 with `scope`
`organization`, naming the organization and when the month resets. It shows
no amounts, since any member can receive it:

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

A member over their own limit, or the operator's quota, gets the ordinary
account refusal with `scope` `account`.

### Things to know

- What an account was charged before it joined doesn't count against the
  organization.
- Limit, role and model changes apply within 60 seconds; a revoked key stops
  within 30.
- Concurrent requests can overshoot the limit. Each gateway process sees only
  its own in-flight requests and unwritten costs, so with N worker processes
  the overshoot can reach about N times what the organization has left. With
  many members, this matters more than for one account.
- Members' batches wait while the organization is at its limit, and resume
  when it's raised or the month resets.
- Balance endpoints such as `GET /v1/usage` don't report the organization's
  limit.
- On a non-USD ledger, send limits in the ledger currency as `monthly_limit`
  with `currency`. The operator's offline currency migration converts existing
  organizations' limits.
