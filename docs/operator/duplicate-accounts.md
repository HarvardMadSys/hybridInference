# Duplicate accounts

The gateway can supply account links from registrations, sign-ins, browser identifiers and request activity. A distribution decides which links justify grouping accounts, how to weigh shared networks and which results an administrator may inspect.

The scan uses a read-only database snapshot. Hourly activity is fetched only for candidates selected by the installed scanner. A link can reflect a shared device or network. Review the evidence before taking any action.

Without a [report extension](../developer/backend-extensions.md#site-reports) there is no scan panel or duplicate-account handler. Removing the report leaves accounts and quotas unchanged.
