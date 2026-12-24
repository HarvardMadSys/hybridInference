# User portraits

A distribution can offer daily account summaries, labels, risk assessments and monthly reports. It supplies the administrator routes, the console panel and the scheduled job. Review who can read the results and which engine receives sampled requests before enabling it.

Without the [report extension](../developer/backend-extensions.md#site-reports), a stored enable flag cannot start the daily scan. The gateway registers no portrait job or administrator route. [Usage Insights](usage-insights.md) has its own switch.

The existing `user_portraits`, `user_portrait_runs` and `user_portrait_summaries` tables stay in place. Disabling the report preserves history and does not change account deletion. Check the stored schedule before restoring an earlier version or enabling the report again.
