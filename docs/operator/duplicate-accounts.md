# Duplicate accounts

When each account gets its own quota, some people make several. The duplicate-account scan finds accounts that may belong to one person, such as sign-ups from one address minutes apart, or one browser signed in to several accounts. Run it under **Users → Duplicate accounts** in the admin console, or through the [admin API](#admin-api). It only reports, with the evidence for each group; it changes no account.

## Running a scan

Choose a window (1 to 90 days, 14 by default) and press **Scan**. Groups are listed by score, each with its members (oldest first, with status, role, requests in the window and sign-up date). **Why these accounts** lists each linked pair and its evidence.

A scan reads every request in the window. If it can't finish within 50 seconds, including any wait for another scan, it stops and asks for a shorter window. Each gateway process runs one scan at a time, and reuses a window's result for 30 seconds whatever the `min_score` or `limit`.

## The evidence

| Evidence | Weight | Two accounts that |
|---|---|---|
| `same_browser` | 8 | are signed in together on one browser of the console |
| `email_alias` | 6 | have email addresses that reach one mailbox |
| `signup_burst` | 3 | registered from one address within 60 minutes of each other |
| `signup_ip` | 3 | registered from one address |
| `login_ip` | 3 | both signed in from one address |
| `cross_ip` | 3 | split one address: one sent API requests from it, the other registered or signed in from it |
| `co_active` | 3 | sent requests from one address in the same clock hour, in at least 2 different hours |
| `request_ip` | 2 | both sent at least 2 API requests from one address |
| `activity_profile` | 2 | are active at the same hours of the week (cosine similarity of at least 0.9, with at least 10 active hours each) |
| `same_client` | 2 | used one uncommon client: a User-Agent at most 3 accounts used in the window, with at least 2 requests each |

- An **address** is an IPv4 address or an IPv6 /64, since temporary IPv6 addresses change within the /64.
- A **registration** is a self-service sign-up by email, phone or single sign-on, not an account an administrator created. A **sign-in** is a successful one.
- Two emails reach one mailbox if they match after dropping everything from a `+` in the local part, and at Gmail also the dots (`googlemail.com` counts as `gmail.com`): `jane.doe+test@example.com` matches `jane.doe@example.com`, and `jane.doe` and `janedoe` are one Gmail mailbox.
- `activity_profile` and `same_client` only strengthen pairs that other evidence already links.

## From links to groups

Each kind of evidence counts once per pair, however many addresses it appears on. Two accounts join a group when their evidence reaches 5. No single kind of address evidence does, but any two do, even on one address, so two people behind one router who both sign in and use the API form a group at the lowest score. A group linked only by shared addresses is marked **Shared addresses only** (`address_only` in the API); same-hour use counts as sharing, but a signup burst, identity or behaviour evidence doesn't.

A group's score sums the weights of all its linked pairs, including pairs too weak to merge alone; a chain of weak links can't pull strangers together.

A group of more than 10 accounts is usually a shared network. The scan raises the bar inside it until the parts are plausible; parts that stay that large are listed separately as linked too loosely. Groups held together by same-mailbox or same-browser evidence are reported whole, however large. When more than 10 accounts share a mailbox, each is linked only to the 9 that registered next, not to all the others.

## Shared networks and the operator's own accounts

- An address used by more than 5 accounts in the window links nobody, and a browser holding more than 10 accounts is treated as a shared computer. The result counts what was set aside.
- Administrator, internal and service accounts are never linked, but they count towards an address's 5, so addresses your staff use count as shared.
- Requests sent on an account's behalf (batch work, cloud-agent sandboxes, synthetic probes) are skipped, and so are addresses the gateway couldn't attribute to a client (see [Trusted Proxies and Client IPs](trusted-proxies-and-client-ips.md)). Private addresses count, since the gateway records them only for networks authorized as direct clients.

## The window

Registrations, sign-ins and requests count only inside the window. Browsers and mailboxes link accounts if either one was active in the window, so a dormant account sharing a mailbox with an active one is still reported. `same_browser` reflects the browsers accounts are signed in to now.

## Caveats

- Households, labs and small offices share an address and may sign up the same day, and the console lets one person sign in to several accounts on purpose. Read the evidence before acting.
- The scan reads where and when accounts registered, signed in and sent requests. If you run it, say so in your privacy policy, and use it as input to a person's decision, not as grounds for automated enforcement.

## Admin API

`GET /admin/users/duplicate-accounts` needs admin authentication (a console session or `ADMIN_TOKEN`).

| Parameter | Default | Meaning |
|---|---|---|
| `days` | 14 | The window, 1 to 90 days |
| `min_score` | 5 | Leave out groups scoring below this, 1 to 100 |
| `limit` | 100 | List at most this many groups, 1 to 500 |

The response has `accounts_scanned` (active accounts, excluding the operator's own), `shared_addresses`, `shared_browsers`, `total_groups`, `groups` and `oversized`. Each group has `score`, `user_ids`, `signals` (strongest first), `address_only`, `members` and `links`; each link lists its `evidence` with `kind`, `weight`, `addresses` (empty for identity and behaviour evidence) and a one-sentence `detail`. A scan that runs out of time returns 504.
