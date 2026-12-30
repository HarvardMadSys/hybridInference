# Join codes for a class or workshop

A join code lets a group sign up without waiting for approval. Each account made with one is active once its email address is verified, and gets a [user tag](user-tags.md) whose limits it is held to.

## Make a code

1. Under **Users → User tags**, create a tag for the group and give it a daily or monthly quota. The quota is for each account, not the group together: 30 accounts with 2 USD a day can spend 60 USD a day. Without one, each account may spend up to the default quota.
2. Under **Users → Join codes**, choose **New join code** and fill in a label, the tag, how many accounts it may make, its last day and, if you like, an email domain.
3. Confirm with your password, a code from your authenticator or a fresh single sign-on.
4. Copy the code or its link. The gateway keeps only a hash, so neither is shown again.

Students open the link, or enter the code under **Join code** when they sign up by email. To see the group, filter **Users** by the tag.

A code can't be edited. For more accounts or a later date, make another one with the same tag.

## What a code does and doesn't open

| Check at sign-up | With a live code |
|---|---|
| Approval | Skipped, whatever the address's domain. |
| Sign-ups per client address | Counted against the code instead, so a class behind one address gets in. |
| Email verification | Unchanged: required while `signup_require_email_verification` is on. |
| Disposable email domains, captcha, terms | Unchanged. |
| Role | Unchanged: every sign-up is `free`. |
| Closed public sign-up | Stays closed. |

A code that is mistyped, expired, revoked or used up refuses the sign-up, so a student can fix it instead of landing in the approval queue. Codes don't work with phone or single sign-on sign-up.

An email domain takes `example.edu` alone, or `*.example.edu` for the domains below it. It proves something only while sign-up requires email verification; otherwise anyone can type an address there.

## If a code leaks

Choose **Revoke**: the code stops at once in every process, and the accounts it made stay as they are. **Accounts** on the same row lists them, so you can suspend the ones you don't recognize. Then make a new code for the group.

Until you revoke it, a stranger can make at most the accounts the code has left, each held to the tag's limits. Every sign-up takes a use, even one whose address is never verified, and deleting an account gives none back, so a stranger can also use a code up.

Codes are random, 60 bits long, and a client that sends 30 unknown ones in an hour is refused for the rest of it, counted in each process. A code that ran out or was revoked doesn't count.

## Admin API

Endpoints need admin authentication (a console session or `ADMIN_TOKEN`). Making a code also needs a signed-in administrator who confirms, so `ADMIN_TOKEN` can't.

| Method and path | What it does |
|---|---|
| `GET /admin/join-codes` | All codes with their uses and `status` (`live`, `revoked`, `tag_deleted`, `expired` or `used_up`), live ones first. |
| `POST /admin/join-codes` | Make a code: `label`, `tag`, `max_uses` (1 to 1000), `expires_at` (with a time zone, within a year), optional `email_domain`, and `password`. Only this answer holds the `code`. |
| `POST /admin/join-codes/{id}/revoke` | Stop a code for good. |
| `GET /admin/join-codes/{id}/accounts` | The accounts it made, latest first. |

The audit log records `join_code.create` and `join_code.revoke`, and each account's `create_user` entry names the code and tag it came with.

Deleting a code's tag stops the code, since its accounts would have no limits.

## Disable join codes for a deployment

In **Admin → Settings → General → Site configuration → Features**, turn off **Join codes** and save. This stores `features.join_codes: false` in `SITE_CONFIGURATION`. Other workers pick up the change on their next configuration refresh, normally within 10 seconds. No restart is required. A missing or null switch keeps codes on. Upgrade all gateway workers before saving this field.

Check that `GET /site-config` reports `join_codes_enabled: false` at the top level. The four Admin endpoints above return `404`. An updated console hides the panel and sign-up field and ignores codes in links. Older consoles may still show them, but the gateway refuses a nonblank `join_code` on email or phone sign-up with `400` before creating an account. Sign-up without a code follows the usual approval policy.

Keep the database migrations. Disabling codes does not revoke them or change existing accounts. If you turn codes back on, any still valid can be used again.
