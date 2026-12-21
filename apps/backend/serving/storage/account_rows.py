"""One account's ``api_logs`` rows, newest first, read through its own index range only.

``idx_api_logs_user_cost`` (``user_id``, ``timestamp``, ``cost_usd``), read
backwards within one account, gives that account's rows in the order
:func:`newest_first` names. Read under :data:`NEWEST_FIRST_READ_SETTINGS`, with
sorts and bitmap scans off, nothing else can produce that order, so a read
that stops after N rows reads N of the account's rows, whatever its volume.

Left to its estimates, the planner reads something else for an account its
statistics misjudge. For a heavy account it walks ``idx_api_logs_timestamp``
across every account's rows back to the account's newest one: the whole
lookback, for an account that has gone quiet. For a light one it reads all of
the account's rows to sort them. On a table of millions of rows either read
runs into the general pool's minute.

``SET LOCAL`` holds only inside a transaction: run the settings and the read in
one, a read-only one where the read writes nothing.
"""

from __future__ import annotations

#: Settings for a read in :func:`newest_first` order, set in its transaction.
NEWEST_FIRST_READ_SETTINGS = (
    "SET LOCAL enable_sort = off; "
    "SET LOCAL enable_incremental_sort = off; "
    "SET LOCAL enable_bitmapscan = off"
)


def newest_first(alias: str = "") -> str:
    """The ``ORDER BY`` list of an account's rows newest first, *alias* naming ``api_logs``.

    The order of ``idx_api_logs_user_cost`` read backwards: ties in
    ``timestamp`` are broken by ``cost_usd``, which no other index of
    ``api_logs`` holds, so that under :data:`NEWEST_FIRST_READ_SETTINGS` that
    index is the only way to produce it.
    """
    prefix = f"{alias}." if alias else ""
    return f"{prefix}timestamp DESC, {prefix}cost_usd DESC"
