# Active hours

Active hours show when an account sends requests: a weekday-by-hour grid with active hours, active days and the busiest hour. Users see their own on the dashboard home; administrators see anyone's in **Admin → Users**.

## What it counts

The dashboard offers the last 7, 30 or 90 days, today included, counted from local midnight of the first day; the admin endpoint takes `days` from 1 to 90.

- **Active hours**: clock hours with a request (as in [user portraits](user-portraits.md) and [automatic user tags](user-tags.md)), out of the hours the window has covered so far.
- **Active days**: dates with a request.
- **The grid**: weekdays as rows from Monday, hours as columns; darker means more requests.

Times use the viewer's browser time zone, so administrators see a user's hours on their own clock. An old name for a zone that some browsers still report, such as `Asia/Calcutta`, counts as that zone (`Asia/Kolkata`). An unknown or non-IANA zone falls back to UTC; the page shows the zone used. The repeated hour at the end of summer time counts once.

## What it reads

Only the time of each of the account's `api_logs` rows; no model, key, prompt or response. A query is cancelled after 5 seconds, leaving the figures `null`. Results are cached for a minute per account, period and time zone.

## Endpoints

| Endpoint | Who | Parameters |
|---|---|---|
| `GET /user/usage/active-hours` | The signed-in user, for their own account | `period`: `7d`, `30d` (default) or `90d`; `tz`: an IANA time zone name such as `Europe/Paris`, UTC by default |
| `GET /admin/users/{user_id}/active-hours` | Administrators | `days`: 1 to 90, 30 by default; `tz`: as above |

Both return `days`, `timezone`, `start` (local midnight of the first day), `end`, `window_hours` (clock hours covered), `requests`, `active_hours`, `active_days` and `cells`: one per weekday (`0` Monday to `6` Sunday) and hour (`0` to `23`) with requests, giving its `requests` and `active_hours`.
