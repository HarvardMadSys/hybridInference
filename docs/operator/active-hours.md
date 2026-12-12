# Active hours

Active hours show when an account sends requests: a grid of its requests by weekday and hour of the day, with its active hours, its active days and its busiest hour. A user sees their own on the dashboard home. An administrator sees any user's in that user's detail in **Admin → Users**.

## What it counts

The figures cover the last 7, 30 or 90 days, today included: whole local dates, from the midnight that starts the first of them up to now. The dashboard offers those three periods, and the admin endpoint accepts `days` from 1 to 90.

- **Active hours**: the clock hours of the window with at least one request, the same measure the [user portraits](user-portraits.md) and the [automatic user tags](user-tags.md) use. They are shown out of the clock hours the window has touched so far.
- **Active days**: the dates of the window with at least one request.
- **Busiest hour**: the weekday and hour with the most requests.
- **The grid**: one row per weekday, Monday first, and one column per hour. A darker cell had more requests.

Hours and dates are those of the viewer's time zone, which the browser names, so an administrator reads a user's hours on the administrator's clock. The page names the zone it used. A zone that is not spelled as an IANA name, or that the database does not know, is counted in UTC, and the page says so. When summer time ends, the repeated hour counts once.

## What it reads

One query of the account's `api_logs` rows in the window, through the account's own index. It reads only each request's time: no model, key, prompt or response. A query still running after 5 seconds is stopped, and the page says the figures could not be read. An answer is kept for a minute for each account, period and time zone.

## Endpoints

| Endpoint | Who | Parameters |
|---|---|---|
| `GET /user/usage/active-hours` | The signed-in user, for their own account | `period`: `7d`, `30d` (default) or `90d`; `tz`: an IANA time zone name such as `Europe/Paris`, UTC by default |
| `GET /admin/users/{user_id}/active-hours` | Administrators | `days`: 1 to 90, 30 by default; `tz`: as above |

Both answer `days`, `timezone` (the zone the hours were counted in), `start` (the local midnight that starts the window), `end`, `window_hours` (the clock hours the window has touched), `requests`, `active_hours`, `active_days` and `cells`: one entry per weekday (`0` for Monday to `6` for Sunday) and hour (`0` to `23`) that had requests, with its `requests` and its `active_hours`. The figures are `null` when the query was stopped.
