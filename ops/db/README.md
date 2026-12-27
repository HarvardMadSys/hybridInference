# Database repair

`backfill_num_user_turns.py` backfills `api_logs.num_user_turns` using
`serving.storage.utils.conversation_shape`. It writes to the database selected
by the `DB_*` environment variables. Check the target and the command's
`--help` before running it.

Deployment repositories own the operational reports, their viewers and the
jobs that run them. Use the distribution's matching release for prompt
sampling, automation scoring and hourly geography exports. The gateway
provides the shared parsers, activity features, country resolver and UTC hour
index. Switching implementations requires no data copy or backfill.
