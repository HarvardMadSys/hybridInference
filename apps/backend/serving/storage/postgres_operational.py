"""PostgreSQL implementation of OperationalStore.

Consolidates all user, API-key, session, token, and audit SQL that was
previously scattered across auth.py, admin.py, auth_routes.py,
user_routes.py, internal.py, and user_stats.py.
"""

from __future__ import annotations

import asyncio
import json
import re
import secrets
import time
from datetime import UTC
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Literal

from serving import quota
from serving.accounting import AccountingPolicy, get_accounting_policy, money_decimal
from serving.adapters.upstream_limiter import (
    infer_deployment_type,
    resolve_deployment_classification,
)
from serving.audit import AuditActor, AuditTarget, audit_columns
from serving.config.app_config_store import CONFIG_WRITE_LOCK_SQL, AppConfigStore
from serving.config.provider_names import current_provider_name, stored_provider_names
from serving.config.settings import (
    ROLE_RANK,
    VALID_ROLES,
    admin_email_addresses,
    get_settings,
)
from serving.exceptions import (
    AccountKeysExpiredError,
    AccountKeysSuspendedError,
    AmbiguousAPIKeyError,
    APIKeyLimitReachedError,
    ApplicationAccountLimitReachedError,
    HardDeleteStateChanged,
    KeyOwnerDeletedError,
    KeyOwnerSuspendedError,
    LoginNameTakenError,
    ProjectLimitReachedError,
    ProjectNotFoundError,
    SelfDeleteRefused,
)
from serving.storage import user_usage_rollup
from serving.storage.application_bindings import (
    disconnect_application,
    lock_application_accounts,
    retire_made_account,
)
from serving.storage.audit_schema import (
    SELECT_COLUMNS as AUDIT_SELECT_COLUMNS,
    insert_audit_row,
)
from serving.storage.base import (
    ADMIN_EMAILS_PROMOTION,
    USER_PREFERENCES_MAX_BYTES,
    AccountKeyDeleteResult,
    AccountKeysNotFoundError,
    BrowserSignIn,
    CostIncrement,
    CostWriteOutcomeUnknown,
    NoLiveKeyError,
    OperationalStore,
    PasswordChangedError,
    ProviderDefinitionRow,
    ProviderKeyRow,
    ResetRedemption,
    Row,
    SettingsLimitReached,
    SignupConsent,
)
from serving.storage.erasure_fence import fence_account_digest, lock_fence_keys_shared
from serving.storage.join_codes import PostgresJoinCodesMixin, record_redemption, take_use
from serving.storage.organizations import (
    PostgresOrganizationsMixin,
    member_quota_join,
    signs_in_through_sso_only,
    suspended_for,
)
from serving.storage.phone_auth import INSERT_SESSION_SQL, PostgresPhoneAuthMixin
from serving.storage.pools import SingleConnectionPool, request_connection
from serving.storage.sso import PostgresSsoMixin
from serving.storage.two_factor import PostgresTwoFactorMixin
from serving.storage.user_tags import (
    PostgresUserTagsMixin,
    tag_daily_cap_sql,
    tag_daily_caps,
    user_tags_join,
)
from serving.storage.utils import command_tag_count as _parse_command_tag_count, like_escape
from serving.user_tags import tighten_identity
from serving.utils.domain_names import ascii_domain
from serving.utils.logging import get_logger
from serving.utils.upstream_errors import mask_provider_key

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from contextlib import AbstractAsyncContextManager
    from datetime import datetime

    import asyncpg

    from serving.storage.base import PromotionTrigger

logger = get_logger(__name__)

#: What the users summary and the user list call an anomaly: a day's spend of at
#: least this many USD and this many times the average of the last 7 days, of
#: which at least this many had any.
ANOMALY_MIN_TODAY_USD = Decimal("1.00")
ANOMALY_MULTIPLIER = Decimal("5.0")
ANOMALY_MIN_HISTORY_DAYS = 3
#: The share of the daily quota from which an account is near it.
NEAR_QUOTA_SHARE = Decimal("0.80")
#: Accounts each card of the users summary names.
SUMMARY_TOP_N = 5

# Adds a batch of cost increments to the account counters and the key counters
# in one statement, so both are written or neither, and returns the
# transaction id that ``increment_user_costs`` asks about when the COMMIT's
# answer is lost. Each target row is updated once: the batch is summed per
# (user, day) and per (key, day) first, as ON CONFLICT DO UPDATE requires.
# The sums keep each increment's rounding (``spend_ledger.counted_amount``), so
# a coalesced batch adds exactly what the separate increments would have.
# The counter writes of a cost batch, from its ``batch`` rows: shared by both
# statements below.
#
# ``scope_rows`` counts each increment under its project, for the day and the
# month, and, for the account of a member, under its organization
# (``o:<organization id>``) for the month: the one period an organization has
# a limit for. The membership is read here, when the cost is written, so the
# organization's counter holds what its members were charged while they were
# its members.
#
# Each table's rows go in one order, so two batches that share accounts, keys
# or an organization lock their counters alike and never deadlock.
_COST_INCREMENT_WRITES = """
account_rows AS (
    INSERT INTO user_daily_cost AS c (user_id, day, cost_usd, requests, last_request_at)
    SELECT user_id, day, SUM(cost_usd), SUM(requests), NOW()
    FROM batch
    GROUP BY user_id, day
    ORDER BY user_id, day
    ON CONFLICT (user_id, day) DO UPDATE SET
        cost_usd = c.cost_usd + EXCLUDED.cost_usd,
        requests = c.requests + EXCLUDED.requests,
        last_request_at = NOW()
),
key_rows AS (
    INSERT INTO api_key_daily_cost AS k (key_id, day, user_id, cost_usd, requests, last_request_at)
    SELECT key_id, day, MIN(user_id), SUM(cost_usd), SUM(requests), NOW()
    FROM batch
    WHERE key_id IS NOT NULL
    GROUP BY key_id, day
    ORDER BY key_id, day
    ON CONFLICT (key_id, day) DO UPDATE SET
        cost_usd = k.cost_usd + EXCLUDED.cost_usd,
        requests = k.requests + EXCLUDED.requests,
        last_request_at = NOW()
),
scope_rows AS (
    INSERT INTO spend_counters AS c (scope_id, period, cost_usd, requests, last_request_at)
    SELECT scope_id, period, SUM(cost_usd), SUM(requests), NOW()
    FROM batch
    LEFT JOIN org_memberships om ON om.user_id = batch.user_id
    CROSS JOIN LATERAL (VALUES
        (project_id, 'd:' || day),
        (project_id, 'm:' || left(day, 7)),
        ('o:' || om.organization_id, 'm:' || left(day, 7))
    ) scopes(scope_id, period)
    WHERE scope_id IS NOT NULL
    GROUP BY scope_id, period
    ORDER BY scope_id, period
    ON CONFLICT (scope_id, period) DO UPDATE SET
        cost_usd = c.cost_usd + EXCLUDED.cost_usd,
        requests = c.requests + EXCLUDED.requests,
        last_request_at = NOW()
)
SELECT txid_current()
"""
COST_INCREMENTS_SQL = (
    """
WITH batch AS (
    SELECT *
    FROM unnest($1::text[], $2::text[], $3::bigint[], $4::numeric[], $5::integer[], $6::text[])
        AS b(user_id, day, key_id, cost_usd, requests, project_id)
),"""
    + _COST_INCREMENT_WRITES
)

# The same, with each increment's erasure-fence digest ($7, NULL for none): an
# increment whose account was hard-deleted is left out (see
# ``PostgresOperationalStore.increment_user_costs``).
COST_INCREMENTS_FENCED_SQL = (
    """
WITH batch AS (
    SELECT b.user_id, b.day, b.key_id, b.cost_usd, b.requests, b.project_id
    FROM unnest($1::text[], $2::text[], $3::bigint[], $4::numeric[], $5::integer[], $6::text[], $7::text[])
        AS b(user_id, day, key_id, cost_usd, requests, project_id, fence_key)
    WHERE NOT EXISTS (SELECT 1 FROM erasure_fence AS f WHERE f.account_digest = b.fence_key)
),"""
    + _COST_INCREMENT_WRITES
)


def _native_cost_increment_writes(rate: str, currency: str) -> str:
    """:data:`_COST_INCREMENT_WRITES` in the native ledger, from ``batch.cost_amount``.

    *rate* and *currency* name the parameters holding the fixed policy rate and
    the ledger currency. The account's counter keeps both columns, the USD one
    derived from the native running total (its trigger lets a rollup's pair
    differ by rounding); the key's and the project's are written in the native
    amount only and their triggers derive the USD equivalent from the running
    total, so a rounded USD column never disagrees with the ledger. A row that
    predates its native column continues from its USD value at the rate.
    """
    total = f"(COALESCE(c.cost_amount, c.cost_usd * {rate}::numeric) + EXCLUDED.cost_amount)"
    return f"""
account_rows AS (
    INSERT INTO user_daily_cost AS c
        (user_id, day, cost_usd, cost_amount, accounting_currency, requests, last_request_at)
    SELECT user_id, day, SUM(cost_amount) / {rate}::numeric, SUM(cost_amount), {currency}::text,
           SUM(requests), NOW()
    FROM batch
    GROUP BY user_id, day
    ORDER BY user_id, day
    ON CONFLICT (user_id, day) DO UPDATE SET
        cost_amount = {total},
        cost_usd = {total} / {rate}::numeric,
        accounting_currency = EXCLUDED.accounting_currency,
        requests = c.requests + EXCLUDED.requests,
        last_request_at = NOW()
),
key_rows AS (
    INSERT INTO api_key_daily_cost AS c
        (key_id, day, user_id, cost_usd, cost_amount, accounting_currency, requests,
         last_request_at)
    SELECT key_id, day, MIN(user_id), NULL::numeric, SUM(cost_amount), {currency}::text,
           SUM(requests),
           NOW()
    FROM batch
    WHERE key_id IS NOT NULL
    GROUP BY key_id, day
    ORDER BY key_id, day
    ON CONFLICT (key_id, day) DO UPDATE SET
        cost_amount = {total},
        accounting_currency = EXCLUDED.accounting_currency,
        requests = c.requests + EXCLUDED.requests,
        last_request_at = NOW()
),
scope_rows AS (
    INSERT INTO spend_counters AS c
        (scope_id, period, cost_usd, cost_amount, accounting_currency, requests, last_request_at)
    SELECT scope_id, period, NULL::numeric, SUM(cost_amount), {currency}::text, SUM(requests),
           NOW()
    FROM batch
    LEFT JOIN org_memberships om ON om.user_id = batch.user_id
    CROSS JOIN LATERAL (VALUES
        (project_id, 'd:' || day),
        (project_id, 'm:' || left(day, 7)),
        ('o:' || om.organization_id, 'm:' || left(day, 7))
    ) scopes(scope_id, period)
    WHERE scope_id IS NOT NULL
    GROUP BY scope_id, period
    ORDER BY scope_id, period
    ON CONFLICT (scope_id, period) DO UPDATE SET
        cost_amount = {total},
        accounting_currency = EXCLUDED.accounting_currency,
        requests = c.requests + EXCLUDED.requests,
        last_request_at = NOW()
)
SELECT txid_current()
"""


# :data:`COST_INCREMENTS_SQL` and :data:`COST_INCREMENTS_FENCED_SQL` on a
# non-USD ledger: ``$4`` holds each increment's native amount, and the rate and
# currency follow the other parameters.
NATIVE_COST_INCREMENTS_SQL = """
WITH batch AS (
    SELECT *
    FROM unnest($1::text[], $2::text[], $3::bigint[], $4::numeric[], $5::integer[], $6::text[])
        AS b(user_id, day, key_id, cost_amount, requests, project_id)
),""" + _native_cost_increment_writes("$7", "$8")
NATIVE_COST_INCREMENTS_FENCED_SQL = """
WITH batch AS (
    SELECT b.user_id, b.day, b.key_id, b.cost_amount, b.requests, b.project_id
    FROM unnest($1::text[], $2::text[], $3::bigint[], $4::numeric[], $5::integer[], $6::text[], $7::text[])
        AS b(user_id, day, key_id, cost_amount, requests, project_id, fence_key)
    WHERE NOT EXISTS (SELECT 1 FROM erasure_fence AS f WHERE f.account_digest = b.fence_key)
),""" + _native_cost_increment_writes("$8", "$9")


def cost_increment_statements(policy: AccountingPolicy) -> tuple[str, str, tuple[Any, ...]]:
    """The statements adding increments to the counters *policy*'s ledger keeps its record in.

    ``(unfenced, fenced, trailing parameters)``. A USD ledger writes the
    ``cost_usd`` counters exactly as it always has (their triggers keep the
    native columns); a native ledger writes ``cost_amount`` and passes the
    fixed rate and the currency after the other parameters. Each increment's
    value is :meth:`~serving.storage.base.CostIncrement.ledger_amount`.
    """
    if policy.native:
        return (
            NATIVE_COST_INCREMENTS_SQL,
            NATIVE_COST_INCREMENTS_FENCED_SQL,
            (policy.usd_to_currency_rate, policy.currency),
        )
    return COST_INCREMENTS_SQL, COST_INCREMENTS_FENCED_SQL, ()


# How long to keep asking how a cost transaction ended after its COMMIT's
# answer was lost: the delays before each try.
_COMMIT_STATUS_RETRY_DELAYS = (0.0, 0.2, 1.0, 3.0)

# The most accounts' shared fence locks one cost write takes. Every lock is an
# entry in PostgreSQL's shared lock table, which holds about 64 per connection
# (max_locks_per_transaction); a coalesced batch past this checks the fence in
# its statement alone rather than risk filling the table and failing every
# retry.
_COST_FENCE_LOCKS_MAX = 512

# Distinct ``api_logs.provider`` values with a row in the last $1 days; see
# ``PostgresOperationalStore.list_user_activity_providers``.
ACTIVITY_PROVIDERS_SQL = """
WITH RECURSIVE seen(provider) AS (
    (SELECT provider FROM api_logs WHERE provider > ''
     ORDER BY provider LIMIT 1)
    UNION ALL
    SELECT (SELECT l.provider FROM api_logs l WHERE l.provider > seen.provider
            ORDER BY l.provider LIMIT 1)
    FROM seen
    WHERE seen.provider IS NOT NULL
)
SELECT provider FROM seen
WHERE provider IS NOT NULL
  AND EXISTS (
      SELECT 1 FROM api_logs l
      WHERE l.provider = seen.provider
        AND l.timestamp >= NOW() - make_interval(days => $1)
  )
ORDER BY provider
"""


def _with_current_provider(row: asyncpg.Record) -> Row:
    """A stored row as a dict, its ``provider`` under the name it goes by now."""
    return {**row, "provider": current_provider_name(row["provider"])}


def _preferences_subset(column: str, *keys: str) -> str:
    """SQL for the entries *keys* of the preferences *column*, as a JSON object.

    A key the document lacks is left out, as is every key when the column
    holds no object (``->`` yields NULL there, and the nulls are stripped).
    """
    pairs = ", ".join(f"'{key}', {column} -> '{key}'" for key in keys)
    return f"jsonb_strip_nulls(jsonb_build_object({pairs}))"


#: An ``update_user`` audit row that gave its account the admin role or took it
#: away. A row written before ``previous_role`` was recorded and that set the
#: admin role counts as a grant. Never NULL, so ``NOT`` it is safe in a WHERE.
_ADMIN_ROLE_CHANGE_SQL = """
    COALESCE(
        action = 'update_user'
        AND 'admin' IN (details #>> '{values,role}', details ->> 'previous_role')
        AND (details #>> '{values,role}') IS DISTINCT FROM (details ->> 'previous_role'),
        FALSE
    )
"""

#: An audit row of ``ADMIN_EMAILS`` giving its account the admin role, which the
#: system writes (:func:`_audit_promotion`). ``action`` is NOT NULL, so ``NOT``
#: it is safe in a WHERE too.
_ADMIN_EMAILS_PROMOTION_SQL = f"action = '{ADMIN_EMAILS_PROMOTION}'"

# The preferences entries a request acts on: the models an administrator has
# disabled for the account (serving.model_access.DISABLED_MODELS_PREFERENCE_KEY)
# and, for the console, its interface language. The lookups every request makes
# select these and never the whole document. An older version let the account
# holder fill other entries, and decoding them on every request, and copying
# them on every cache hit, would put work in proportion to their size on the
# event loop each time.
_REQUEST_PREFERENCE_KEYS = ("disabled_models", "locale")
_USER_ROW_PREFERENCES = _preferences_subset("preferences", *_REQUEST_PREFERENCE_KEYS)
#: With the list of the member's organization (``om``, the membership that
#: :data:`_ACCOUNT_QUOTA_JOIN` joins) beside it: an organization turns a model
#: off for a member in a list of its own, and never writes the account's. Not
#: for an administrator, of the organization or of the platform: the
#: organization does not set its models (``is_protected``), so a list from
#: before the role does not hold it either, as a limit from before does not
#: (:func:`serving.storage.organizations.member_quota_join`).
_KEY_AUTH_PREFERENCES = (
    f"{_preferences_subset('u.preferences', 'disabled_models')} AS preferences, "
    "CASE WHEN om.role = 'admin' OR u.role = 'admin' THEN NULL ELSE om.disabled_models END "
    "AS organization_disabled_models"
)

# Columns of a single-user lookup (get_user_by_id / _by_email / _by_login_name),
# in select order.
_USER_COLUMNS = (
    "id",
    "email",
    "login_name",
    "phone",
    "phone_verified",
    "user_name",
    "role",
    "status",
    "email_verified",
    "created_at",
    "last_login_at",
    "password_hash",
    "preferences",
    "max_concurrent_requests",
    "signup_reason",
    "admin_note",
    "suspension_message",
    "is_service_account",
    "signup_consent",
    "research_consent_at",
)
_USER_SELECT = ", ".join(
    f"{_USER_ROW_PREFERENCES} AS preferences" if column == "preferences" else column
    for column in _USER_COLUMNS
) + (
    # The models the account's organization turned off for it, through the
    # primary key of its membership; NULL for an account in no organization,
    # and for an administrator (see _KEY_AUTH_PREFERENCES).
    ", (SELECT CASE WHEN m.role = 'admin' OR users.role = 'admin' THEN NULL "
    "ELSE m.disabled_models END FROM org_memberships m WHERE m.user_id = users.id) "
    "AS organization_disabled_models"
)
#: The tags of the ``users`` row a single-user lookup reads.
_USER_TAGS_JOIN = user_tags_join("users.id")

# A stored preferences document this large (its stored size, which reading
# costs nothing) is one an older version wrote; a whole-document read takes the
# request entries alone from it. Far above USER_PREFERENCES_MAX_BYTES, so an
# ordinary document never reaches it.
_PREFERENCES_READ_MAX_BYTES = 4 * USER_PREFERENCES_MAX_BYTES

# The preferences column as a JSON object, whatever an older row holds there
# (SQL NULL, or a JSON scalar), so a key can be set on it.
_PREFERENCES_OBJECT = (
    "(CASE WHEN jsonb_typeof(preferences) = 'object' THEN preferences ELSE '{}'::jsonb END)"
)

# What a stored `chosen_at` must look like before it is cast to timestamptz.
_ISO_TIMESTAMP_PATTERN = r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:\d{2})$"

# The identity columns the API-key and browser-session lookups take from the
# joined users row.
_JOINED_USER_IDENTITY = "u.email, u.login_name, u.phone, u.phone_verified"

# Serializes the inserts that count site_settings rows against a limit, across
# every process sharing the database (insert_setting_within_limits).
_SETTINGS_LIMITS_LOCK_SQL = (
    "SELECT pg_advisory_xact_lock(hashtextextended('hybridinference:settings-limits', 0))"
)

# Serializes first-run setup claims across every process sharing the database.
_FIRST_RUN_SETUP_LOCK_SQL = (
    "SELECT pg_advisory_xact_lock(hashtext('hybridinference:first-run-setup'))"
)

# Finds the reset or verification link whose token hashes to $1, on the
# table's primary key. Links are stored, and looked up, by that hash
# (serving.auth.mail_links), so the token a link carries never reaches the
# database.
_LINK_TOKEN_IS = "token = $1"

# The same, while the table still holds a row written by a release that stored
# the token itself: such a row is found by hashing it here, so a link mailed
# before the upgrade works until it expires. Only a row not in digest form is
# hashed: hashing a digest as well would make the digest, read from the
# table, a working link. Length alone tells the two apart, as a digest has 64
# characters and every token had 43 (secrets.token_urlsafe(32)); a row of 64
# characters is never hashed, so an odd one fails closed. The test costs
# little more than reading the row, where a pattern match on every row the
# lookup scans costs some forty times as much. The hashing keeps the lookup
# off the token's index, so it is used only while such rows remain
# (PostgresOperationalStore._link_match): issuing a link sweeps the rows dead
# for a week, so about eight days after the last process of such a release
# stopped every lookup is on the index again. A later release can drop this
# and _LEGACY_LINK_ROWS.
_LINK_TOKEN_MATCHES = (
    "(token = $1 OR (octet_length(token) <> 64 "
    "AND encode(sha256(convert_to(token, 'UTF8')), 'hex') = $1))"
)

# Whether a link table still holds a row not in digest form, and how long a
# process trusts the answer. Asked at most once per interval and table, so a
# flood of unknown tokens costs index lookups and this one scan, not a scan
# each.
_LEGACY_LINK_ROWS = "SELECT EXISTS (SELECT 1 FROM {table} WHERE octet_length(token) <> 64)"
_LEGACY_LINK_RECHECK_SECONDS = 300.0

# The stored form of a link's token: its SHA-256 in lowercase hex.
_LINK_TOKEN_HASH = re.compile(r"[0-9a-f]{64}")


def _require_link_token_hash(token_hash: str) -> None:
    """Refuse to store a link by anything but the hash of its token.

    A token passed here by mistake would sit in the table as it is mailed, a
    working link for anyone who reads it.
    """
    if not isinstance(token_hash, str) or not _LINK_TOKEN_HASH.fullmatch(token_hash):
        raise ValueError("a link is stored by the SHA-256 of its token, in lowercase hex")


def _parse_admin_emails(raw: str) -> list[str]:
    """Return normalized admin email addresses from a comma-separated env var."""
    return [email.strip().lower() for email in raw.split(",") if email.strip()]


def _promotable(require_authenticator: str) -> str:
    """The rows ``ADMIN_EMAILS`` raises (``serving.auth.admin_emails``), as SQL.

    Still at the default role, the address verified and, while the boolean
    parameter *require_authenticator* holds, with a confirmed authenticator.
    """
    return (
        "role = 'free' AND email_verified "
        f"AND (NOT {require_authenticator}::boolean OR EXISTS ("
        "SELECT 1 FROM user_two_factor t "
        "WHERE t.user_id = users.id AND t.confirmed_at IS NOT NULL))"
    )


async def _audit_promotion(
    conn: asyncpg.Connection, user_id: str, email: str, trigger: PromotionTrigger
) -> None:
    """Record, on *conn*, that ``ADMIN_EMAILS`` raised *user_id*: the system acted."""
    await insert_audit_row(
        conn,
        columns=audit_columns(actor=AuditActor.system(), target=AuditTarget.user(user_id)),
        action=ADMIN_EMAILS_PROMOTION,
        details={"email": email, "trigger": trigger},
        success=True,
    )


def _decode_grant(row: Any) -> Row:
    """Convert a grant row to a dict, decoding its two JSONB scope columns.

    Same reason as ``_coerce_user_row``: without a registered codec asyncpg
    hands back JSONB as a string, and every caller here asks "is this model in
    the list" — a question a string answers wrongly rather than loudly.
    """
    decoded = dict(row)
    for field in ("allowed_models",):
        value = decoded.get(field)
        if isinstance(value, str):
            try:
                parsed = json.loads(value)
            except (json.JSONDecodeError, TypeError):
                parsed = []
            decoded[field] = parsed if isinstance(parsed, list) else []
        elif not isinstance(value, list):
            decoded[field] = []
    return decoded


#: The columns a new key is inserted with.
_KEY_INSERT_COLUMNS = (
    "key_hash, key_prefix, user_id, user_name, quota_daily_cost_usd, "
    "quota_monthly_cost_usd, expires_at, notes, metadata, account_id, "
    "api_key_encrypted, name, project_id"
)
_KEY_INSERT_VALUES = "$1, $2, $3, $4, $5, $6, $7, $8, $9::jsonb, $10, $11, $12, $13"

#: The columns of a project row the store returns, by name. With ``SELECT *`` a
#: revision that drops a column while this release serves would change the
#: result columns of a statement a pooled connection prepared before it, and
#: PostgreSQL refuses that inside a transaction (asyncpg's
#: ``InvalidCachedStatementError``).
PROJECT_COLUMNS = (
    "id, user_id, name, description, is_default, status, budget_daily_usd, "
    "budget_monthly_usd, budget_daily_amount, budget_monthly_amount, accounting_currency, "
    "max_concurrent_requests, allowed_models, settings, created_at, archived_at"
)

#: The native ledger quota a new key is inserted with, after the columns above.
_KEY_INSERT_NATIVE_COLUMNS = (
    "quota_daily_cost_amount, quota_monthly_cost_amount, accounting_currency"
)
_KEY_INSERT_NATIVE_VALUES = "$14, $15, $16"

#: A key's own limits (P2a), on top of its account's quota. NULL means no limit
#: at the key.
_KEY_LIMIT_COLUMNS = "k.budget_daily_usd, k.budget_monthly_usd, k.allowed_models"

#: The application that created the key through API key authorization, by its
#: callback's host; NULL for every other key. The exchange writes both values
#: into the key's metadata (``serving.utils.key_authorization.key_metadata``),
#: and a model reserved for an application is served to its keys only
#: (``serving.reserved_models``).
_KEY_APPLICATION_COLUMN = (
    "CASE WHEN k.metadata->>'created_by' = 'api_key_authorization' "
    "THEN k.metadata->>'callback_host' END AS key_application"
)


def _keep_key_application(column: str, param: int) -> str:
    """Return the SET clause writing metadata parameter *param* into *column*.

    An account-wide update writes one metadata object to every live key of the
    account; each key keeps the fields naming the application that created it
    (``KEY_APPLICATION_METADATA_FIELDS``), if it has them. A key without them
    takes the parameter as it is, NULL included.
    """
    from .base import KEY_APPLICATION_METADATA_FIELDS

    names = ", ".join(f"'{name}'" for name in KEY_APPLICATION_METADATA_FIELDS)
    kept = ", ".join(f"'{name}', {column}->'{name}'" for name in KEY_APPLICATION_METADATA_FIELDS)
    return (
        f"{column} = CASE WHEN {column} ?| ARRAY[{names}] "
        f"THEN COALESCE(${param}::jsonb, '{{}}'::jsonb) "
        f"|| jsonb_strip_nulls(jsonb_build_object({kept})) "
        f"ELSE ${param}::jsonb END"
    )


#: What the auth lookups add about the presented key itself: its limits, how a
#: refusal names it, and the application that created it.
_AUTH_KEY_COLUMNS = (
    f"k.key_prefix, k.name AS key_name, {_KEY_LIMIT_COLUMNS}, {_KEY_APPLICATION_COLUMN}"
)

#: The native ledger amounts of the key's budgets, read with their USD
#: equivalents wherever a gate compares them. The account quota's are the
#: scope's (:data:`_PROJECT_SCOPE_NATIVE_COLUMNS`).
_KEY_NATIVE_COLUMNS = "k.budget_daily_amount, k.budget_monthly_amount, k.accounting_currency"

#: The settings an account's owner may change on one of its keys.
KEY_SETTINGS_COLUMNS = ("name", "budget_daily_usd", "budget_monthly_usd", "allowed_models")

#: The native ledger amounts of the key budgets. A change may set them beside
#: their USD equivalents; on a non-USD ledger they are reported with them.
KEY_SETTINGS_NATIVE_COLUMNS = ("budget_daily_amount", "budget_monthly_amount")

#: What key ``k`` spent on the current UTC day and month, from
#: ``api_key_daily_cost``, read only for a key with a budget: at most a month of
#: counter rows, through the counter's primary key. The day strings are the
#: counter write path's, so a budget and its counter bucket midnight alike.
_KEY_SPEND_JOIN = (
    "LEFT JOIN LATERAL ("
    "  SELECT COALESCE(SUM(c.cost_usd) FILTER ("
    "           WHERE c.day = to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD')), 0) "
    "           AS key_spent_today_usd, "
    "         COALESCE(SUM(c.cost_usd), 0) AS key_spent_month_usd, "
    # The native ledger amounts of the same rows; ``$2`` is the fixed policy
    # rate, for a row written before its native column existed.
    "         COALESCE(SUM(COALESCE(c.cost_amount, c.cost_usd * $2::numeric)) FILTER ("
    "           WHERE c.day = to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD')), 0) "
    "           AS key_spent_today_amount, "
    "         COALESCE(SUM(COALESCE(c.cost_amount, c.cost_usd * $2::numeric)), 0) "
    "           AS key_spent_month_amount "
    "  FROM api_key_daily_cost c "
    "  WHERE c.key_id = k.id "
    "    AND (k.budget_daily_usd IS NOT NULL OR k.budget_monthly_usd IS NOT NULL) "
    "    AND c.day >= to_char(date_trunc('month', NOW() AT TIME ZONE 'UTC'), 'YYYY-MM-DD')"
    ") ks ON TRUE "
)

#: The account's quota as the request path enforces it, for key ``k`` joined to
#: its account's ``account_quotas`` row ``aq`` (:data:`_ACCOUNT_QUOTA_JOIN`).
#: The row is the record; the key's own copy stands in for an account without
#: one, and for a daily quota the row leaves unset.
#:
#: The monthly quota of a member of an organization is the lower of two: this
#: quota of the account, which the platform administrator sets, and what the
#: organization has for the member -- the limit it set on the membership
#: (``om``), else its default (``o``), and nothing for an administrator
#: (``u`` is the joined account row). An organization so brings a quota down
#: and never above the platform administrator's. Its limits are read here,
#: with the lookup, and never copied onto the account, so a change of one
#: reaches its members at once.
_ACCOUNT_DAILY_QUOTA = "COALESCE(aq.quota_daily_cost_usd, k.quota_daily_cost_usd)"
_OWN_MONTHLY_QUOTA = (
    "CASE WHEN aq.user_id IS NOT NULL THEN aq.quota_monthly_cost_usd "
    "ELSE k.quota_monthly_cost_usd END"
)
_OWN_MONTHLY_QUOTA_AMOUNT = (
    "CASE WHEN aq.user_id IS NOT NULL THEN aq.quota_monthly_cost_amount "
    "ELSE k.quota_monthly_cost_amount END"
)
#: The quota the lookups enforce: ``mq``, joined with :data:`_ACCOUNT_QUOTA_JOIN`.
_ACCOUNT_MONTHLY_QUOTA = "mq.usd"
_ACCOUNT_MONTHLY_QUOTA_AMOUNT = "mq.amount"
_ACCOUNT_QUOTA_COLUMNS = (
    f"{_ACCOUNT_DAILY_QUOTA} AS quota_daily_cost_usd, "
    f"{_ACCOUNT_MONTHLY_QUOTA} AS quota_monthly_cost_usd"
)
_ACCOUNT_QUOTA_JOIN = (
    "LEFT JOIN account_quotas aq ON aq.user_id = k.user_id "
    "LEFT JOIN org_memberships om ON om.user_id = k.user_id "
    "LEFT JOIN orgs o ON o.id = om.organization_id "
    + member_quota_join(
        own=(_OWN_MONTHLY_QUOTA, _OWN_MONTHLY_QUOTA_AMOUNT),
        member="om",
        organization="o",
        account_role="u.role",
    )
)

#: The organization of key ``k``'s account (``o``, from
#: :data:`_ACCOUNT_QUOTA_JOIN`), as the request path checks it. NULL throughout
#: for an account in no organization.
#:
#: Its monthly limit is identity, like a budget: every lookup carries it. What
#: its counter holds for this UTC month (``oc``, :data:`_ORGANIZATION_SPEND_JOIN`,
#: read through the counter's primary key) is spend: only the lookups that read
#: spend carry it, never the cached identity lookup, and the gate reads it for
#: an identity that came without (``serving.organizations.check_fields``). An
#: organization's counter is always written with its native amount, so it
#: needs no rate.
#:
#: ``organization_suspended`` is whether its suspension refuses this account
#: (:func:`serving.storage.organizations.suspended_for`). Every lookup carries
#: it, and the place that authenticates the account reads it
#: (``serving.organizations.suspended_in``): a lookup that left it out
#: would let a member of a suspended organization pass. A lookup that reads no
#: limit carries the status alone, with the name a refusal gives
#: (:data:`_ORGANIZATION_STATUS_COLUMNS`).
_ORGANIZATION_STATUS_COLUMNS = (
    "o.id AS organization_id, o.name AS organization_name, "
    f"COALESCE({suspended_for('o', 'u')}, FALSE) AS organization_suspended"
)
_ORGANIZATION_SCOPE_COLUMNS = (
    f"{_ORGANIZATION_STATUS_COLUMNS}, "
    "o.monthly_limit_usd AS organization_limit_usd, "
    "o.monthly_limit_amount AS organization_limit_amount"
)
_ORGANIZATION_COLUMNS = (
    f"{_ORGANIZATION_SCOPE_COLUMNS}, "
    "COALESCE(oc.cost_usd, 0) AS organization_spent_month_usd, "
    "COALESCE(oc.cost_amount, 0) AS organization_spent_month_amount"
)


_ORGANIZATION_SPEND_JOIN = (
    "LEFT JOIN spend_counters oc "
    "  ON oc.scope_id = 'o:' || o.id "
    " AND oc.period = 'm:' || to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM') "
)

#: The tags of key ``k``'s account, with their limits (``ut.tag_policies``),
#: which :func:`serving.user_tags.tighten_identity` folds into the row.
_KEY_USER_TAGS_JOIN = user_tags_join("k.user_id")

#: What the owner of key ``k`` spent this UTC month, from ``user_daily_cost``,
#: read only when the account has a monthly quota, its own or one of its tags'
#: (``ut``, :data:`_KEY_USER_TAGS_JOIN`, joined before it): at most a month of
#: counter rows through the counter's primary key. Same days
#: ``get_user_cost_period`` sums, so the gate and the console agree.
_ACCOUNT_MONTH_SPEND_JOIN = (
    "LEFT JOIN LATERAL ("
    "  SELECT COALESCE(SUM(m.cost_usd), 0) AS account_spent_month_usd, "
    "         COALESCE(SUM(COALESCE(m.cost_amount, m.cost_usd * $2::numeric)), 0) "
    "           AS account_spent_month_amount "
    "  FROM user_daily_cost m "
    "  WHERE m.user_id = k.user_id "
    f"    AND ({_ACCOUNT_MONTHLY_QUOTA} IS NOT NULL OR ut.tag_monthly_quota) "
    "    AND m.day >= to_char(date_trunc('month', NOW() AT TIME ZONE 'UTC'), 'YYYY-MM-DD')"
    ") am ON TRUE "
)


#: The key's project: where the request is attributed, and the budgets between
#: the key and its account; and the account's own quota above them.
_PROJECT_SCOPE_COLUMNS = (
    "k.project_id, p.name AS project_name, "
    "p.budget_daily_usd AS project_budget_daily_usd, "
    "p.budget_monthly_usd AS project_budget_monthly_usd, "
    "p.allowed_models AS project_allowed_models, "
    f"{_ACCOUNT_QUOTA_COLUMNS}, "
    "p.max_concurrent_requests AS project_max_concurrent_requests"
)

#: The native ledger amounts of the budgets above the key, chosen exactly as
#: :data:`_PROJECT_SCOPE_COLUMNS` chooses their USD equivalents: the
#: organization's ceiling when it has one, else the key's copy of the account
#: quota. NULL where the chosen row predates its native column; the gate then
#: reads the USD value at the fixed rate (``serving.quota.native_limit``).
_ACCOUNT_QUOTA_NATIVE_COLUMNS = (
    "CASE WHEN aq.quota_daily_cost_usd IS NOT NULL THEN aq.quota_daily_cost_amount "
    "ELSE k.quota_daily_cost_amount END AS quota_daily_cost_amount, "
    f"{_ACCOUNT_MONTHLY_QUOTA_AMOUNT} AS quota_monthly_cost_amount"
)
_PROJECT_SCOPE_NATIVE_COLUMNS = (
    "p.budget_daily_amount AS project_budget_daily_amount, "
    "p.budget_monthly_amount AS project_budget_monthly_amount, "
    f"{_ACCOUNT_QUOTA_NATIVE_COLUMNS}"
)

_PROJECT_SCOPE_JOIN = (
    f"LEFT JOIN projects p ON p.id = k.project_id AND p.status = 'active' {_ACCOUNT_QUOTA_JOIN}"
)

#: Daily and monthly spend for the key's project, read from ``spend_counters``
#: through its primary key. Project counters are written at settlement; the
#: account's own counters stay in ``user_daily_cost``.
_SCOPE_SPEND_COLUMNS = (
    "COALESCE(ps.cost_usd, 0) AS project_spent_today_usd, "
    "COALESCE(pm.cost_usd, 0) AS project_spent_month_usd"
)

#: The same project spend in the native ledger amount; ``$2`` is the fixed
#: policy rate, for a counter written before its native column existed.
_SCOPE_SPEND_NATIVE_COLUMNS = (
    "COALESCE(ps.cost_amount, ps.cost_usd * $2::numeric, 0) AS project_spent_today_amount, "
    "COALESCE(pm.cost_amount, pm.cost_usd * $2::numeric, 0) AS project_spent_month_amount"
)

_SCOPE_SPEND_JOIN = (
    "LEFT JOIN spend_counters ps "
    "  ON ps.scope_id = k.project_id "
    " AND ps.period = 'd:' || to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD') "
    "LEFT JOIN spend_counters pm "
    "  ON pm.scope_id = k.project_id "
    " AND pm.period = 'm:' || to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM') "
)

_AUTH_CONTEXT_BY_KEY_HASH_SQL = (
    "SELECT k.id, k.user_id, k.user_name, "
    f"{_PROJECT_SCOPE_COLUMNS}, {_PROJECT_SCOPE_NATIVE_COLUMNS}, {_AUTH_KEY_COLUMNS}, "
    f"{_KEY_NATIVE_COLUMNS}, {_ORGANIZATION_SCOPE_COLUMNS}, "
    f"{_JOINED_USER_IDENTITY}, u.role, u.email_verified, {_KEY_AUTH_PREFERENCES}, "
    "u.max_concurrent_requests, u.research_consent_at, "
    "ut.tag_policies "
    "FROM api_keys k "
    "INNER JOIN users u ON u.id = k.user_id AND u.status = 'active' "
    f"{_PROJECT_SCOPE_JOIN}"
    f"{_KEY_USER_TAGS_JOIN}"
    "WHERE k.key_hash = $1 "
    "  AND k.status = 'active' "
    "  AND (k.expires_at IS NULL OR k.expires_at > NOW()) "
    "  AND (k.project_id IS NULL OR p.id IS NOT NULL)"
)

_AUTH_CONTEXT_WITH_SPEND_SQL = (
    "SELECT k.id, k.user_id, k.user_name, "
    f"{_PROJECT_SCOPE_COLUMNS}, am.account_spent_month_usd, "
    f"{_AUTH_KEY_COLUMNS}, ks.key_spent_today_usd, ks.key_spent_month_usd, "
    f"{_SCOPE_SPEND_COLUMNS}, "
    f"{_PROJECT_SCOPE_NATIVE_COLUMNS}, {_SCOPE_SPEND_NATIVE_COLUMNS}, "
    f"{_KEY_NATIVE_COLUMNS}, am.account_spent_month_amount, "
    "ks.key_spent_today_amount, ks.key_spent_month_amount, "
    f"{_ORGANIZATION_COLUMNS}, "
    f"{_JOINED_USER_IDENTITY}, u.role, u.email_verified, {_KEY_AUTH_PREFERENCES}, "
    "u.max_concurrent_requests, u.research_consent_at, "
    "COALESCE(s.cost_usd, 0) AS cost_usd, "
    "COALESCE(s.cost_amount, s.cost_usd * $2::numeric, 0) AS cost_amount, "
    "ut.tag_policies "
    "FROM api_keys k "
    "INNER JOIN users u ON u.id = k.user_id AND u.status = 'active' "
    "LEFT JOIN user_daily_cost s "
    "  ON s.user_id = k.user_id "
    " AND s.day = to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD') "
    f"{_PROJECT_SCOPE_JOIN}"
    f"{_KEY_SPEND_JOIN}"
    f"{_KEY_USER_TAGS_JOIN}"
    f"{_ACCOUNT_MONTH_SPEND_JOIN}"
    f"{_SCOPE_SPEND_JOIN}"
    f"{_ORGANIZATION_SPEND_JOIN}"
    "WHERE k.key_hash = $1 "
    "  AND k.status = 'active' "
    "  AND (k.expires_at IS NULL OR k.expires_at > NOW()) "
    "  AND (k.project_id IS NULL OR p.id IS NOT NULL)"
)

_AUTH_CONTEXT_LIGHTWEIGHT_SQL = (
    f"SELECT k.user_id, {_JOINED_USER_IDENTITY}, u.role, u.email_verified, "
    f"{_KEY_AUTH_PREFERENCES}, u.max_concurrent_requests, k.allowed_models, "
    f"{_KEY_APPLICATION_COLUMN}, "
    "p.allowed_models AS project_allowed_models, ut.tag_policies, "
    f"{_ORGANIZATION_STATUS_COLUMNS} "
    "FROM api_keys k "
    "INNER JOIN users u ON u.id = k.user_id AND u.status = 'active' "
    f"{_PROJECT_SCOPE_JOIN}"
    f"{_KEY_USER_TAGS_JOIN}"
    "WHERE k.key_hash = $1 "
    "  AND k.status = 'active' "
    "  AND (k.expires_at IS NULL OR k.expires_at > NOW()) "
    "  AND (k.project_id IS NULL OR p.id IS NOT NULL)"
)

_QUOTA_CONTEXT_FOR_USER_SQL = (
    "SELECT k.id, k.user_id, p.id AS project_id, "
    "p.name AS project_name, p.allowed_models AS project_allowed_models, "
    "p.budget_daily_usd AS project_budget_daily_usd, "
    "p.budget_monthly_usd AS project_budget_monthly_usd, "
    "p.max_concurrent_requests AS project_max_concurrent_requests, "
    f"{_SCOPE_SPEND_COLUMNS}, "
    f"{_ACCOUNT_QUOTA_COLUMNS}, u.role, "
    f"{_PROJECT_SCOPE_NATIVE_COLUMNS}, {_SCOPE_SPEND_NATIVE_COLUMNS}, "
    f"{_ORGANIZATION_COLUMNS}, "
    "k.accounting_currency, ut.tag_policies "
    "FROM api_keys k "
    "INNER JOIN users u ON u.id = k.user_id AND u.status = 'active' "
    f"{_ACCOUNT_QUOTA_JOIN}"
    "LEFT JOIN projects p "
    "  ON p.user_id = k.user_id AND p.is_default AND p.status = 'active' "
    f"{_SCOPE_SPEND_JOIN.replace('k.project_id', 'p.id')}"
    f"{_ORGANIZATION_SPEND_JOIN}"
    f"{_KEY_USER_TAGS_JOIN}"
    "WHERE k.user_id = $1 "
    "  AND k.status = 'active' "
    "  AND (k.expires_at IS NULL OR k.expires_at > NOW()) "
    "ORDER BY k.created_at, k.id "
    "LIMIT 1"
)

#: Postgres types the project write paths cast their bound
#: values to. A bare ``SET status = $1`` leaves the parameter's type unknown
#: to asyncpg's prepare step, so every assignment names it.
_COLUMN_CASTS = {
    "name": "text",
    "description": "text",
    "status": "text",
    "budget_daily_usd": "numeric",
    "budget_monthly_usd": "numeric",
    "budget_daily_amount": "numeric",
    "budget_monthly_amount": "numeric",
    "accounting_currency": "text",
    "max_concurrent_requests": "integer",
    "allowed_models": "text[]",
}

#: Advisory lock key held by every API-key write: shared by a write to one
#: account's keys, exclusive by a write that spans accounts. The per-account
#: keys are ``'hybridinference:api-keys:' || account_id``.
_ALL_ACCOUNT_KEYS_LOCK = "hashtextextended('hybridinference:api-keys', 0)"


#: The account an application's handle stands for: the one its owner linked, else the one made.
_APPLICATION_ACCOUNT_SQL = (
    "SELECT COALESCE("
    "(SELECT user_id FROM application_account_links WHERE application = $1 AND handle_hash = $2), "
    "(SELECT user_id FROM application_accounts WHERE application = $1 AND handle_hash = $2))"
)


#: Whether the account ``u`` has no way in that is its user's: a password alone is none, as
#: nobody could reset it.
_UNOPENED_SQL = (
    "(u.email IS NULL AND u.phone IS NULL "
    "AND NOT EXISTS (SELECT 1 FROM user_identities i WHERE i.user_id = u.id))"
)


async def _lock_account_keys(conn: asyncpg.Connection, account_id: str) -> None:
    """Hold off other writes to *account_id*'s keys until this transaction ends.

    Taken first, before any row is read or written, by every write that adds
    a key or changes all of an account's keys at once: create, rotate, the
    admin's update and revoke, suspension and deletion.

    Row locks cannot do this. Under READ COMMITTED an ``UPDATE ... WHERE
    user_id = $1`` that waited on a row lock re-checks only the rows its
    snapshot found, so it never sees a key inserted while it waited
    (PostgreSQL documentation, "Read Committed Isolation Level"). That key
    would keep the quota or status it was created with: a lowered quota or a
    suspension would miss it.

    The all-accounts lock is taken in shared mode first, always in that
    order, so this cannot deadlock with :func:`_lock_all_account_keys`.

    ``account_id`` equals ``user_id`` on every key: ``create_key`` defaults
    one to the other, no caller passes a different value, and startup
    backfills older rows.
    """
    await conn.execute(f"SELECT pg_advisory_xact_lock_shared({_ALL_ACCOUNT_KEYS_LOCK})")
    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended('hybridinference:api-keys:' || $1, 0))",
        account_id,
    )


#: What an administrator's writes to an account's keys (``update_key``) leave
#: for the next key the account gets: whether the keys are suspended, whether
#: their expiry has passed, and the earlier of ``$2`` and that expiry
#: (``LEAST`` and ``MIN`` skip NULL, so a row without an expiry lifts nothing).
#: ``account_key_terms`` records both, for the account, so they outlive the keys
#: they were set on. The unrevoked keys are read beside it for an id with no
#: account row, which has no record. ``clock_timestamp()``, not ``NOW()``: the
#: transaction may have started long before it got the account lock.
_ACCOUNT_KEY_TERMS_SQL = (
    "SELECT COALESCE(bool_or(suspended), FALSE) AS suspended, "
    "COALESCE(MIN(expires_at) <= clock_timestamp(), FALSE) AS expired, "
    "LEAST($2::timestamptz, MIN(expires_at)) AS expires_at "
    "FROM (SELECT suspended, expires_at FROM account_key_terms WHERE user_id = $1 "
    "UNION ALL SELECT status = 'suspended', expires_at FROM api_keys "
    "WHERE user_id = $1 AND status <> 'revoked') terms"
)


async def _account_key_expiry(
    conn: asyncpg.Connection, account_id: str, expires_at: datetime | None
) -> datetime | None:
    """The expiry of a key *account_id* gets now, or why it gets none.

    ``update_key`` writes ``status`` and ``expires_at`` to every unrevoked key
    of the account, as the account's, and to the account's own record. A key
    added afterwards, or given a new secret, keeps to them: none while the keys
    are suspended, none that outlives the soonest of their expiries, and none
    at all once that expiry has passed, as it would be expired from the start.
    Only an administrator lifts them, by resuming or extending the keys
    (``update_key``) or by revoking them all (``revoke_key``); no other revoke
    does. A revoked key's own columns say nothing. Read under the account lock
    (:func:`_lock_account_keys`), so an update that held it has committed.

    Args:
        conn: The caller's connection, in the transaction that holds the lock.
        account_id: The account getting the key.
        expires_at: The expiry the key was asked with, if any.

    Returns:
        The earlier of *expires_at* and the account's expiry; None when neither
        has one.

    Raises:
        AccountKeysSuspendedError: The account's keys are suspended.
        AccountKeysExpiredError: The soonest expiry set on the account's keys has
            passed.
    """
    terms = await conn.fetchrow(_ACCOUNT_KEY_TERMS_SQL, account_id, expires_at)
    if terms["suspended"]:
        raise AccountKeysSuspendedError
    if terms["expired"]:
        raise AccountKeysExpiredError
    return terms["expires_at"]


async def _require_admin_key_target(
    conn: asyncpg.Connection, user_id: str, fields: Mapping[str, Any] | None = None
) -> None:
    """Check a PATCH (*fields*) or DELETE while holding the account's key lock.

    An older release can hard-delete every key without lifting the account's
    terms. Those terms alone are still editable, but a cleared record is not
    a target. Check in the write transaction so two releases cannot both
    claim the same remaining restriction.
    """
    target = await conn.fetchval(
        """
        SELECT CASE
          WHEN EXISTS (SELECT 1 FROM api_keys WHERE user_id = $1 AND status <> 'revoked')
            THEN 'live'
          WHEN EXISTS (SELECT 1 FROM account_key_terms WHERE user_id = $1
                       AND (suspended OR expires_at IS NOT NULL))
            THEN 'terms'
          WHEN EXISTS (SELECT 1 FROM api_keys WHERE user_id = $1)
            THEN 'revoked'
        END
        """,
        user_id,
    )
    if target is None:
        raise AccountKeysNotFoundError
    if fields is None or target == "live":
        return
    if target != "terms" or fields.keys() - {"status", "expires_at"}:
        raise NoLiveKeyError


async def _set_account_key_terms(
    conn: asyncpg.Connection, account_id: str, fields: Mapping[str, Any]
) -> None:
    """Record the ``status`` and ``expires_at`` an administrator gives an account's keys.

    The ``record_account_key_terms`` trigger keeps ``account_key_terms`` as the
    key rows are written; this is what the administrator said, and holds when
    the keys differed or there was none to write. A column that *fields* leaves
    out is unchanged. ``revoked`` releases the account (:func:`_release_account_keys`).
    """
    if fields.get("status") == "revoked":
        await _release_account_keys(conn, account_id)
        return
    values: dict[str, Any] = {}
    if "status" in fields:
        values["suspended"] = fields["status"] == "suspended"
    if "expires_at" in fields:
        values["expires_at"] = fields["expires_at"]
    if not values:
        return
    columns = list(values)
    await conn.execute(
        f"INSERT INTO account_key_terms (user_id, {', '.join(columns)}) "
        f"SELECT id, {', '.join(f'${i}' for i in range(2, len(columns) + 2))} "
        "FROM users WHERE id = $1 ON CONFLICT (user_id) DO UPDATE SET "
        f"{', '.join(f'{c} = EXCLUDED.{c}' for c in columns)}, updated_at = NOW()",
        account_id,
        *values.values(),
    )


async def _release_account_keys(conn: asyncpg.Connection, account_id: str) -> None:
    """Forget the suspension and expiry recorded for *account_id*'s keys.

    Only for an administrator's own revoke of the keys, after which the account
    may make new ones. Every other revoke leaves the record as it is.
    """
    await conn.execute("DELETE FROM account_key_terms WHERE user_id = $1", account_id)


async def _lock_all_account_keys(conn: asyncpg.Connection) -> None:
    """Hold off every account's key writes until this transaction ends.

    For a write that spans accounts, such as a role's quota. It waits for the
    per-account writes in flight to commit, so the snapshot of its next
    statement holds every key they added. One lock however many accounts the
    write reaches, where a lock per account could exhaust the shared lock
    table.
    """
    await conn.execute(f"SELECT pg_advisory_xact_lock({_ALL_ACCOUNT_KEYS_LOCK})")


def _suspension_columns(fields: Mapping[str, Any]) -> dict[str, Any]:
    """The ``users`` columns a suspension writes, each with its value.

    *fields* are the caller's (the message the account is shown); the status
    is added to them. An unknown field raises ``ValueError``.
    """
    from .base import USERS_MUTABLE_COLUMNS

    fields = {**fields, "status": "suspended"}
    invalid = set(fields) - USERS_MUTABLE_COLUMNS.keys()
    if invalid:
        raise ValueError(f"Invalid column(s) for users: {invalid}")
    return {USERS_MUTABLE_COLUMNS[key]: value for key, value in fields.items()}


async def _sync_account_quota(
    conn: asyncpg.Connection,
    user_id: str,
    *,
    daily: Any,
    monthly: Any,
    except_id: int | None = None,
    daily_amount: Any = None,
    monthly_amount: Any = None,
) -> None:
    """Give every unrevoked key of *user_id* the account quota ``(daily, monthly)``.

    The daily and monthly quota belong to the account but are stored on each
    of its keys: the auth lookup reads them from the presented key's row, so
    every unrevoked key must carry the same values. A revoked key never
    authenticates again and is left as it was.

    The native ledger amounts travel with them: ``daily_amount`` /
    ``monthly_amount`` when the caller has them exactly, else the USD values
    at the fixed policy rate, so every key also carries the same native quota.
    """
    policy = get_accounting_policy()
    if daily_amount is None and daily is not None:
        daily_amount = policy.from_usd(daily)
    if monthly_amount is None and monthly is not None:
        monthly_amount = policy.from_usd(monthly)
    await conn.execute(
        "UPDATE api_keys SET quota_daily_cost_usd = $2, quota_monthly_cost_usd = $3, "
        "quota_daily_cost_amount = $5, quota_monthly_cost_amount = $6 "
        "WHERE user_id = $1 AND status <> 'revoked' AND ($4::bigint IS NULL OR id <> $4) "
        "AND (quota_daily_cost_usd IS DISTINCT FROM $2::numeric "
        "     OR quota_monthly_cost_usd IS DISTINCT FROM $3::numeric "
        "     OR quota_daily_cost_amount IS DISTINCT FROM $5::numeric "
        "     OR quota_monthly_cost_amount IS DISTINCT FROM $6::numeric)",
        user_id,
        daily,
        monthly,
        except_id,
        daily_amount,
        monthly_amount,
    )


#: The project and organization budgets: USD column, native column.
_BUDGET_PAIRS = (
    ("budget_daily_usd", "budget_daily_amount"),
    ("budget_monthly_usd", "budget_monthly_amount"),
)


def _ledger_budget_changes(changes: dict[str, Any]) -> dict[str, Any]:
    """The budget columns a project or organization write sets, in the ledger's columns.

    A USD ledger writes the USD columns (their triggers keep the native ones).
    A non-USD ledger writes the native columns only, the exact native amount
    when given and else the USD value at the fixed rate, and tags the currency:
    the table's trigger derives the USD equivalent, which a write of both would
    have to match to the trigger's precision. Other columns pass unchanged.
    """
    policy = get_accounting_policy()
    result = {
        name: value
        for name, value in changes.items()
        if name not in {column for pair in _BUDGET_PAIRS for column in pair}
    }
    for usd, native in _BUDGET_PAIRS:
        if usd not in changes and native not in changes:
            continue
        if not policy.native:
            result[usd] = changes[usd] if usd in changes else changes[native]
            continue
        amount = changes.get(native)
        if amount is None and changes.get(usd) is not None:
            amount = policy.from_usd(changes[usd])
        result[native] = amount
        result["accounting_currency"] = policy.currency
    return result


#: The account's quota: what a key added to the account takes (``create_key``
#: with ``inherit_account_quota``) and what a project budget may not exceed.
#: ``account_quotas`` records it, written with every change
#: (:func:`_set_account_quota`). Where the record has no answer its keys do --
#: an unrevoked key's copy, else the most recently revoked key's: for an
#: account the previous release created while this one rolled out, which has
#: no record yet, and for a daily quota the record leaves unset. ``has_key``
#: tells a daily quota of NULL that the keys carry (the store's default
#: applies) from one nothing has set. No row when the account has neither.
ACCOUNT_QUOTA_SOURCE_SQL = (
    "SELECT COALESCE(q.quota_daily_cost_usd, k.quota_daily_cost_usd) AS quota_daily_cost_usd, "
    "CASE WHEN q.user_id IS NOT NULL THEN q.quota_monthly_cost_usd "
    "ELSE k.quota_monthly_cost_usd END AS quota_monthly_cost_usd, "
    "CASE WHEN q.quota_daily_cost_usd IS NOT NULL THEN q.quota_daily_cost_amount "
    "ELSE k.quota_daily_cost_amount END AS quota_daily_cost_amount, "
    "CASE WHEN q.user_id IS NOT NULL THEN q.quota_monthly_cost_amount "
    "ELSE k.quota_monthly_cost_amount END AS quota_monthly_cost_amount, "
    "k.user_id IS NOT NULL AS has_key "
    "FROM (SELECT $1::text AS user_id) a "
    "LEFT JOIN account_quotas q ON q.user_id = a.user_id "
    "LEFT JOIN LATERAL ("
    "  SELECT user_id, quota_daily_cost_usd, quota_monthly_cost_usd, "
    "  quota_daily_cost_amount, quota_monthly_cost_amount FROM api_keys "
    "  WHERE user_id = a.user_id "
    "  ORDER BY status = 'revoked', "
    "  CASE WHEN status = 'revoked' THEN GREATEST(created_at, last_used_at) END "
    "  DESC NULLS LAST, created_at, id "
    "  LIMIT 1"
    ") k ON TRUE "
    "WHERE q.user_id IS NOT NULL OR k.user_id IS NOT NULL"
)


async def _set_account_quota(conn: Any, user_id: str, **changes: Any) -> None:
    """Write the account authority and native quota atomically with its key copies."""
    current = await conn.fetchrow(ACCOUNT_QUOTA_SOURCE_SQL, user_id)
    policy = get_accounting_policy()
    values = []
    for period in ("daily", "monthly"):
        usd_column = f"quota_{period}_cost_usd"
        native_column = f"quota_{period}_cost_amount"
        if not policy.native:
            values.append(changes.get(usd_column, current[usd_column] if current else None))
        elif native_column in changes:
            values.append(changes[native_column])
        elif usd_column in changes:
            value = changes[usd_column]
            values.append(policy.from_usd(value) if value is not None else None)
        else:
            values.append(
                quota.native_limit(current, native_column, usd_column) if current else None
            )
    suffix = "usd" if not policy.native else "amount"
    daily, monthly = (f"quota_{period}_cost_{suffix}" for period in ("daily", "monthly"))
    await conn.execute(
        f"INSERT INTO account_quotas (user_id, {daily}, {monthly}) "
        f"VALUES ($1, $2, $3) ON CONFLICT (user_id) DO UPDATE SET "
        f"{daily} = EXCLUDED.{daily}, {monthly} = EXCLUDED.{monthly}, updated_at = NOW()",
        user_id,
        *values,
    )


async def reconcile_key_quota_copies(conn: asyncpg.Connection) -> int:
    """Give every unrevoked key the quota its account records; return how many changed.

    A key the previous release creates while this one rolls out takes its
    quota from the account's other keys, or its role's default, and not from
    ``account_quotas``. Requests are checked against the record either way;
    this brings the copies the consoles show back in line. Run at startup.
    """
    async with conn.transaction():
        await _lock_all_account_keys(conn)
        if get_accounting_policy().native:
            tag = await conn.execute(
                "UPDATE api_keys k SET "
                "quota_daily_cost_amount = CASE WHEN q.quota_daily_cost_usd IS NOT NULL "
                "THEN q.quota_daily_cost_amount ELSE k.quota_daily_cost_amount END, "
                "quota_monthly_cost_amount = q.quota_monthly_cost_amount "
                "FROM account_quotas q WHERE q.user_id = k.user_id AND k.status <> 'revoked' "
                "AND (k.quota_daily_cost_amount IS DISTINCT FROM "
                "CASE WHEN q.quota_daily_cost_usd IS NOT NULL THEN q.quota_daily_cost_amount "
                "ELSE k.quota_daily_cost_amount END "
                "OR k.quota_monthly_cost_amount IS DISTINCT FROM q.quota_monthly_cost_amount)"
            )
            return _parse_command_tag_count(tag)
        tag = await conn.execute(
            "UPDATE api_keys k SET "
            "quota_daily_cost_usd = COALESCE(q.quota_daily_cost_usd, k.quota_daily_cost_usd), "
            "quota_monthly_cost_usd = q.quota_monthly_cost_usd "
            "FROM account_quotas q WHERE q.user_id = k.user_id AND k.status <> 'revoked' "
            "AND (k.quota_daily_cost_usd IS DISTINCT FROM "
            "COALESCE(q.quota_daily_cost_usd, k.quota_daily_cost_usd) "
            "OR k.quota_monthly_cost_usd IS DISTINCT FROM q.quota_monthly_cost_usd)"
        )
    return _parse_command_tag_count(tag)


#: The unique index on ``lower(users.login_name)``, created by the migrations.
_LOGIN_NAME_INDEX = "idx_users_login_name"


#: Revokes the keys an ``AND`` appended to it selects, with the time of it: an
#: organization is shown a member's revoked key by that time
#: (``serving.organizations``). A key revoked before keeps its own.
_REVOKE_KEYS_SQL = (
    "UPDATE api_keys SET status = 'revoked', revoked_at = COALESCE(revoked_at, NOW()) "
    "WHERE status <> 'revoked'"
)


async def _insert_key(
    conn: asyncpg.Connection,
    *,
    key_hash: str,
    key_prefix: str,
    user_id: str,
    user_name: str | None,
    quota_daily_cost_usd: Decimal | float,
    quota_monthly_cost_usd: Decimal | float | None,
    quota_daily_cost_amount: Decimal | float | None,
    quota_monthly_cost_amount: Decimal | float | None,
    expires_at: datetime | None,
    notes: str | None,
    api_key_encrypted: str | None,
    metadata: str | dict[str, Any] | None,
    account_id: str | None,
    inherit_account_quota: bool,
    name: str | None,
    max_active_keys: int | None,
    project_id: str | None,
) -> Row:
    """Insert a key inside the caller's transaction; the body of :meth:`create_key`.

    Takes the account lock, so the caller holds it until its transaction ends.
    """
    # Default account_id to user_id so self-service AND admin-created keys
    # are visible/manageable in the dashboard (list/info/lookup all key off
    # account_id). Callers that omit account_id (e.g. admin key creation)
    # would otherwise persist NULL and hide the key from the user. This
    # stops the ongoing NULL-producing path at its single source (#630).
    effective_account_id = account_id if account_id is not None else user_id
    policy = get_accounting_policy()
    if quota_daily_cost_amount is None:
        quota_daily_cost_amount = policy.from_usd(quota_daily_cost_usd)
    if quota_monthly_cost_amount is None and quota_monthly_cost_usd is not None:
        quota_monthly_cost_amount = policy.from_usd(quota_monthly_cost_usd)

    # asyncpg has no jsonb codec registered on this pool, so jsonb
    # parameters must be JSON strings; admin routes pass dicts through.
    if isinstance(metadata, dict):
        metadata = json.dumps(metadata)

    await _lock_account_keys(conn, user_id)
    # A suspension or a deletion revokes every active key of the account under this
    # lock. A create that waited for it (a delete of the account's organization
    # holds the lock of all accounts) would insert a live key after that, one
    # that works once the account is resumed. An id with no account row, which
    # an administrator may mint a key for, is not refused.
    owner_status = await conn.fetchval("SELECT status FROM users WHERE id = $1", user_id)
    if owner_status == "suspended":
        raise KeyOwnerSuspendedError
    if owner_status == "deleted":
        raise KeyOwnerDeletedError
    # The status and expiry an administrator set on the account's keys are the
    # account's (``update_key``), whatever became of those keys. Suspended keys
    # are not active ones, so the ceiling below would not stop a key that undoes
    # their suspension, and a key its owner makes asks for no expiry: refused
    # here, or held to theirs, and refused once theirs has passed.
    expires_at = await _account_key_expiry(conn, user_id, expires_at)
    if max_active_keys is not None:
        active = await conn.fetchval(
            "SELECT COUNT(*) FROM api_keys WHERE user_id = $1 AND status = 'active'",
            user_id,
        )
        if active >= max_active_keys:
            raise APIKeyLimitReachedError(max_active_keys)
    daily, monthly = quota_daily_cost_usd, quota_monthly_cost_usd
    daily_amount, monthly_amount = quota_daily_cost_amount, quota_monthly_cost_amount
    if inherit_account_quota:
        current = await conn.fetchrow(ACCOUNT_QUOTA_SOURCE_SQL, user_id)
        if current is not None:
            # A daily quota nothing has set, on an account with no key
            # to carry one, stays the default the caller gave.
            if current["quota_daily_cost_usd"] is not None or current["has_key"]:
                daily = current["quota_daily_cost_usd"]
            monthly = current["quota_monthly_cost_usd"]
            # The account's native quota travels with its USD
            # equivalent; a row predating the native column has none.
            daily_amount = quota.native_limit(
                current, "quota_daily_cost_amount", "quota_daily_cost_usd"
            )
            monthly_amount = quota.native_limit(
                current, "quota_monthly_cost_amount", "quota_monthly_cost_usd"
            )
    from serving.storage.project_backfill import default_project_id, ensure_default_project

    target_project = project_id or default_project_id(user_id)
    project_query = "SELECT 1 FROM projects WHERE id = $1 AND user_id = $2 AND status = 'active'"
    found = await conn.fetchval(project_query, target_project, user_id)
    if found is None and project_id is None:
        await ensure_default_project(conn, user_id=user_id)
        found = await conn.fetchval(project_query, target_project, user_id)
    if found is None:
        raise ProjectNotFoundError("Project not found")
    row = await conn.fetchrow(
        f"INSERT INTO api_keys ({_KEY_INSERT_COLUMNS}, {_KEY_INSERT_NATIVE_COLUMNS}) "
        f"VALUES ({_KEY_INSERT_VALUES}, {_KEY_INSERT_NATIVE_VALUES}) "
        "RETURNING id, created_at, expires_at",
        key_hash,
        key_prefix,
        user_id,
        user_name,
        daily,
        monthly,
        expires_at,
        notes,
        metadata,
        effective_account_id,
        api_key_encrypted,
        name,
        target_project,
        daily_amount,
        monthly_amount,
        policy.currency,
    )
    await _sync_account_quota(
        conn,
        user_id,
        daily=daily,
        monthly=monthly,
        except_id=row["id"],
        daily_amount=daily_amount,
        monthly_amount=monthly_amount,
    )
    await _set_account_quota(
        conn,
        user_id,
        quota_daily_cost_usd=daily,
        quota_monthly_cost_usd=monthly,
        quota_daily_cost_amount=daily_amount,
        quota_monthly_cost_amount=monthly_amount,
    )
    return dict(row)


def _coerce_user_row(row: Any) -> Row | None:
    """Convert an asyncpg Row to a dict, decoding the JSONB preferences field.

    asyncpg returns JSONB columns as raw JSON strings when no type codec is
    registered. Callers that inspect ``preferences`` (e.g. disabled-model
    checks) need a Python dict, not a string.
    """
    if row is None:
        return None
    d = dict(row)
    val = d.get("preferences")
    if val == "{}":
        d["preferences"] = {}
    elif isinstance(val, str):
        try:
            parsed = json.loads(val)
            d["preferences"] = parsed if isinstance(parsed, dict) else {}
        except (json.JSONDecodeError, TypeError):
            d["preferences"] = {}
    elif not isinstance(val, dict):
        d["preferences"] = {}
    for field in ("allowed_models", "project_allowed_models", "organization_disabled_models"):
        models = d.get(field)
        if isinstance(models, str):
            if models == "[]":
                d[field] = []
            else:
                try:
                    parsed = json.loads(models)
                except (json.JSONDecodeError, TypeError):
                    parsed = []
                d[field] = parsed if isinstance(parsed, list) else []
    return d


#: The value of ``list_users(organization_id=...)`` that keeps the accounts in
#: no organization. An organization's id is a ULID, so it is never this word.
NO_ORGANIZATION = "none"

#: The lookups a request makes before it is served -- authentication, spend and
#: quota, session liveness, and the per-model and runtime settings read on the
#: way -- which use the request pool (:mod:`serving.storage.pools`). Each is a
#: cheap primary-key or index lookup; nothing slow may join them.
REQUEST_PATH_READS = (
    "get_user_by_id",
    "get_auth_context_by_key_hash",
    "get_auth_context_with_spend",
    "get_auth_context_lightweight",
    "get_key_spend",
    "session_is_live",
    "get_quota_context_for_user",
    "get_account_quota",
    "get_agent_grant",
    "get_setting",
    "get_model_visibility_override",
    "get_model_concurrency_exemption",
    "get_user_cost_today",
    "get_user_cost_period",
    "get_organization_month_spend",
    "get_organization_spend_scope",
    "get_suspended_organization",
)


class PostgresOperationalStore(
    PostgresPhoneAuthMixin,
    PostgresSsoMixin,
    PostgresOrganizationsMixin,
    PostgresTwoFactorMixin,
    PostgresUserTagsMixin,
    PostgresJoinCodesMixin,
    OperationalStore,
):
    """OperationalStore backed by an asyncpg connection pool."""

    def __init__(
        self,
        pool: asyncpg.Pool,
        *,
        request_pool: asyncpg.Pool | None = None,
        fence_secret: str | None = None,
    ) -> None:
        """Initialize with a shared asyncpg pool.

        The LogStore owns the erasure-fence schema and tombstone checks; this
        store owns the operational hard-delete claim.

        Args:
            pool: Shared asyncpg pool.
            request_pool: The pool reserved for the lookups a request makes
                before it is served (:data:`REQUEST_PATH_READS`); *pool* when
                not given. Those lookups wait at most
                :data:`~serving.storage.pools.REQUEST_ACQUIRE_TIMEOUT_SEC` for a
                connection, from whichever pool, and then raise
                :class:`~serving.storage.pools.DatabaseBusyError`.
            fence_secret: The erasure fence's secret, given where this store
                shares the log store's database (as bootstrap builds them):
                cost increments then skip hard-deleted accounts
                (:meth:`increment_user_costs`).
        """
        self._pool = pool
        self._request_pool = request_pool if request_pool is not None else pool
        self._fence_secret = fence_secret
        # Per link table: when this process last asked whether it holds a row
        # not in digest form, and the answer (_link_match).
        self._legacy_link_rows: dict[str, tuple[float, bool]] = {}

    def _request_connection(self) -> AbstractAsyncContextManager[Any]:
        """A connection for a request-path lookup: the request pool, a bounded wait."""
        return request_connection(self._request_pool)

    def shared_spend_root(self) -> PostgresOperationalStore:
        """The store the shared spend accounting is kept for: this one."""
        return self

    def shared_spend_backend(self) -> Any:
        """The shared spend accounting's statements on this store's pools (:mod:`serving.shared_spend`)."""
        from serving.shared_spend.store import SharedSpendStore

        return SharedSpendStore(
            self._pool, request_pool=self._request_pool, fence_secret=self._fence_secret
        )

    def on_connection(self, connection: Any) -> PostgresOperationalStore:
        """This store on one connection: every call runs on *connection*, in its transaction.

        For writes that must commit or roll back with the caller's own, such as
        a configuration restore, which writes these tables inside the
        ``app_config`` transaction. The caller owns the connection and its
        transaction; request-path lookups use it as well.
        """
        pool = SingleConnectionPool(connection)
        return PostgresOperationalStore(pool, request_pool=pool, fence_secret=self._fence_secret)

    # -- lifecycle -----------------------------------------------------------

    async def initialize(self) -> None:
        """Give the accounts named in ``ADMIN_EMAILS`` the admin role.

        The tables come from the schema migrations. This is configuration, so
        it runs at every start: an address added to the setting promotes its
        account the next time the gateway starts, as long as the account still
        has the default role and its address is verified. An account without
        an email never matches. While ``ADMIN_TWO_FACTOR_REQUIRED`` is on, only
        an account with a confirmed authenticator is promoted: the rule sign-in
        and every token apply (``serving.auth.admin_emails``), here in one
        statement. Each account it raises gets an ``ADMIN_EMAILS_PROMOTION``
        audit row in the same transaction.
        """
        settings = get_settings()
        admin_emails = _parse_admin_emails(settings.admin_emails or "")
        if not admin_emails:
            return
        async with self._pool.acquire() as conn, conn.transaction():
            raised = await conn.fetch(
                "UPDATE users SET role = 'admin' "
                f"WHERE lower(trim(email)) = ANY($1::text[]) AND {_promotable('$2')} "
                "RETURNING id, email",
                admin_emails,
                bool(settings.admin_two_factor_required),
            )
            for row in raised:
                await _audit_promotion(conn, row["id"], row["email"], "startup")
        if raised:
            logger.info("Seeded %d admin role assignments from ADMIN_EMAILS.", len(raised))

    async def cleanup(self) -> None:
        """No-op — pool lifecycle is managed externally."""

    async def health_check(self) -> bool:
        """Return True if the pool can execute a trivial query."""
        try:
            async with self._pool.acquire() as conn:
                await conn.fetchval("SELECT 1")
            return True
        except Exception:
            return False

    # -- users ---------------------------------------------------------------

    async def get_user_by_id(self, user_id: str) -> Row | None:
        """Fetch a single user row by primary key.

        With the account's tags (``user_tags``) and the concurrency cap and
        model allowlist they set (:func:`serving.user_tags.tighten_identity`),
        which the console and grant contexts built from this row carry.
        """
        async with self._request_connection() as conn:
            row = await conn.fetchrow(
                f"SELECT {_USER_SELECT}, ut.tag_policies FROM users "
                f"{_USER_TAGS_JOIN} WHERE id = $1",
                user_id,
            )
        return tighten_identity(_coerce_user_row(row))

    async def get_user_by_email(self, email: str) -> Row | None:
        """Fetch a single user row by lowercased email."""
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                f"SELECT {_USER_SELECT} FROM users WHERE email = $1",
                email.lower(),
            )
        return _coerce_user_row(row)

    async def get_user_by_login_name(self, login_name: str) -> Row | None:
        """Fetch a single user row by login name, compared case-insensitively."""
        async with self._pool.acquire() as conn:
            # Matches the expression and predicate of idx_users_login_name.
            row = await conn.fetchrow(
                f"SELECT {_USER_SELECT} FROM users "
                "WHERE lower(login_name) = $1 AND login_name IS NOT NULL",
                login_name.strip().lower(),
            )
        return _coerce_user_row(row)

    async def create_user(
        self,
        *,
        user_id: str,
        email: str | None,
        password_hash: str,
        user_name: str | None = None,
        email_verified: bool = False,
        status: str = "active",
        signup_reason: str | None = None,
        login_name: str | None = None,
        is_service_account: bool = False,
        signup_consent: SignupConsent | None = None,
        join_code_id: str | None = None,
    ) -> None:
        """Insert a new user row and its Default project.

        Research consent given at sign-up is recorded at the row's own
        ``created_at``: both are the transaction's ``NOW()``. A sign-up with a
        join code takes one of its uses and gives the account its tag in the
        same transaction, so an account exists only with both.
        """
        from serving.storage.project_backfill import ensure_default_project

        async with self._pool.acquire() as conn, conn.transaction():
            if join_code_id is not None:
                await take_use(conn, join_code_id)
            await conn.execute(
                "INSERT INTO users (id, email, password_hash, user_name, "
                "email_verified, status, signup_reason, login_name, is_service_account, "
                "signup_consent, research_consent_at) "
                "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10::text, "
                "CASE WHEN $10::text = 'research' THEN NOW() END)",
                user_id,
                email.lower() if email is not None else None,
                password_hash,
                user_name,
                email_verified,
                status,
                signup_reason,
                login_name.lower() if login_name is not None else None,
                is_service_account,
                signup_consent,
            )
            await ensure_default_project(conn, user_id=user_id)
            if join_code_id is not None:
                await record_redemption(conn, join_code_id, user_id)

    async def get_or_create_setup_code(
        self,
        *,
        marker_key: str,
        code_key: str,
        completed_at: str,
        candidate_code: str,
    ) -> str | None:
        """Return the shared first-run setup code, or None once setup is complete.

        Everything after the marker check runs under the first-run setup lock,
        so it cannot interleave with :meth:`create_first_admin`: a code is
        never stored after the claim committed, and a code stored before it is
        deleted by it.
        """
        async with self._pool.acquire() as conn:
            # A settled deployment reads one row and takes no lock.
            if await conn.fetchval("SELECT 1 FROM site_settings WHERE key = $1", marker_key):
                return None
            async with conn.transaction():
                await conn.execute(_FIRST_RUN_SETUP_LOCK_SQL)
                if await conn.fetchval("SELECT 1 FROM site_settings WHERE key = $1", marker_key):
                    return None
                if await conn.fetchval("SELECT EXISTS (SELECT 1 FROM users)"):
                    # Accounts but no marker: a deployment from before
                    # first-run setup, or an account an operator script
                    # inserted. Either way it is set up.
                    await conn.execute(
                        "INSERT INTO site_settings (key, value, value_type, updated_at, updated_by) "
                        "VALUES ($1, $2, 'str', NOW(), 'existing-users') "
                        "ON CONFLICT (key) DO NOTHING",
                        marker_key,
                        completed_at,
                    )
                    await conn.execute("DELETE FROM site_settings WHERE key = $1", code_key)
                    logger.info(
                        "First-run setup marked complete: the database already has user accounts."
                    )
                    return None
                await conn.execute(
                    "INSERT INTO site_settings (key, value, value_type, updated_at, updated_by) "
                    "VALUES ($1, $2, 'str', NOW(), 'first-run-setup') "
                    "ON CONFLICT (key) DO NOTHING",
                    code_key,
                    candidate_code,
                )
                return await conn.fetchval(
                    "SELECT value FROM site_settings WHERE key = $1", code_key
                )

    async def create_first_admin(
        self,
        *,
        user_id: str,
        login_name: str,
        password_hash: str,
        user_name: str,
        marker_key: str,
        marker_value: str,
        code_key: str,
        actor: AuditActor | None = None,
    ) -> bool:
        """Create the first administrator unless setup has already completed.

        The transaction-scoped advisory lock serializes concurrent claims, in
        this process or another, and :meth:`get_or_create_setup_code`. Under
        READ COMMITTED (asyncpg's default) every statement after the lock takes
        a fresh snapshot, so a claim that waited on the lock sees the winner's
        committed user and marker and backs out.
        """
        from serving.storage.project_backfill import ensure_default_project

        audit = audit_columns(actor=actor, target=AuditTarget.user(user_id))
        async with self._pool.acquire() as conn, conn.transaction():
            await conn.execute(_FIRST_RUN_SETUP_LOCK_SQL)
            if await conn.fetchval("SELECT 1 FROM site_settings WHERE key = $1", marker_key):
                return False
            if await conn.fetchval("SELECT EXISTS (SELECT 1 FROM users)"):
                return False
            await conn.execute(
                "INSERT INTO users (id, email, login_name, password_hash, user_name, "
                "role, status, email_verified, signup_consent) "
                "VALUES ($1, NULL, $2, $3, $4, 'admin', 'active', TRUE, 'none')",
                user_id,
                login_name.lower(),
                password_hash,
                user_name,
            )
            await conn.execute(
                "INSERT INTO site_settings (key, value, value_type, updated_at, updated_by) "
                "VALUES ($1, $2, 'str', NOW(), $3)",
                marker_key,
                marker_value,
                login_name.lower(),
            )
            await ensure_default_project(conn, user_id=user_id)
            # The code has done its job; it must not outlive the setup it guards.
            await conn.execute("DELETE FROM site_settings WHERE key = $1", code_key)
            await insert_audit_row(
                conn,
                columns=audit,
                action="setup.admin_created",
                details={"login_name": login_name.lower(), "user_name": user_name},
                success=True,
            )
        return True

    async def create_service_account(
        self,
        *,
        user_id: str,
        login_name: str,
        password_hash: str,
        user_name: str,
        role: str,
        key_hash: str,
        key_prefix: str,
        quota_daily_cost_usd: Decimal | float = 1000.0,
        quota_monthly_cost_usd: Decimal | float | None = None,
        quota_daily_cost_amount: Decimal | float | None = None,
        quota_monthly_cost_amount: Decimal | float | None = None,
        expires_at: datetime | None = None,
        notes: str | None = None,
    ) -> Row:
        """Create a service account with its role, Default project and first key, atomically.

        One transaction: a failure part way leaves nothing behind, so a retry
        with the same login name is not refused by a keyless half-account.
        The unique index on ``lower(login_name)`` decides between two
        concurrent creates of one name.

        Raises:
            LoginNameTakenError: Another account holds *login_name*.
        """
        import asyncpg

        from serving.storage.project_backfill import ensure_default_project

        if role not in VALID_ROLES:
            raise ValueError(f"Invalid role: {role}")
        try:
            async with self._pool.acquire() as conn, conn.transaction():
                await conn.execute(
                    "INSERT INTO users (id, email, password_hash, user_name, role, status, "
                    "login_name, is_service_account, signup_consent) "
                    "VALUES ($1, NULL, $2, $3, $4, 'active', $5, TRUE, 'none')",
                    user_id,
                    password_hash,
                    user_name,
                    role,
                    login_name.lower(),
                )
                await ensure_default_project(conn, user_id=user_id)
                return await _insert_key(
                    conn,
                    key_hash=key_hash,
                    key_prefix=key_prefix,
                    user_id=user_id,
                    user_name=user_name,
                    quota_daily_cost_usd=quota_daily_cost_usd,
                    quota_monthly_cost_usd=quota_monthly_cost_usd,
                    quota_daily_cost_amount=quota_daily_cost_amount,
                    quota_monthly_cost_amount=quota_monthly_cost_amount,
                    expires_at=expires_at,
                    notes=notes,
                    api_key_encrypted=None,
                    metadata=None,
                    account_id=None,
                    inherit_account_quota=False,
                    name=None,
                    max_active_keys=None,
                    project_id=None,
                )
        except asyncpg.UniqueViolationError as exc:
            if exc.constraint_name == _LOGIN_NAME_INDEX:
                raise LoginNameTakenError(login_name.lower()) from exc
            raise

    async def update_user_fields(
        self, user_id: str, *, from_status: str | None = None, **fields: Any
    ) -> bool:
        """Update columns of *user_id*'s row, only while its status is *from_status* if given."""
        if not fields:
            return False
        from .base import USERS_MUTABLE_COLUMNS

        invalid = set(fields) - USERS_MUTABLE_COLUMNS.keys()
        if invalid:
            raise ValueError(f"Invalid column(s) for users: {invalid}")
        set_parts = []
        params: list[Any] = [user_id]
        for idx, (key, val) in enumerate(fields.items(), start=2):
            col = USERS_MUTABLE_COLUMNS[key]
            set_parts.append(f"{col} = ${idx}")
            params.append(val)
        sql = f"UPDATE users SET {', '.join(set_parts)} WHERE id = $1"
        if from_status is not None:
            params.append(from_status)
            sql += f" AND status = ${len(params)}"
        async with self._pool.acquire() as conn:
            return await conn.execute(sql, *params) == "UPDATE 1"

    async def promote_listed_account(
        self,
        user_id: str,
        *,
        email: str,
        require_authenticator: bool,
        trigger: PromotionTrigger,
        password_hash: str | None = None,
    ) -> bool:
        """Raise *user_id* for ``ADMIN_EMAILS`` in one conditional write, audited with it."""
        async with self._pool.acquire() as conn, conn.transaction():
            row = await conn.fetchrow(
                "UPDATE users SET role = 'admin' "
                "WHERE id = $1 AND lower(trim(email)) = lower(trim($2)) "
                f"AND {_promotable('$3')} "
                "AND ($4::text IS NULL OR password_hash = $4::text) RETURNING id, email",
                user_id,
                email,
                require_authenticator,
                password_hash,
            )
            if row is None:
                return False
            await _audit_promotion(conn, row["id"], row["email"], trigger)
        return True

    async def suspend_user(
        self, user_id: str, *, from_status: str | None = None, **fields: Any
    ) -> bool:
        """Suspend *user_id* and revoke its active keys and sessions atomically.

        A suspension made here is the platform's. If an organization removed
        this member earlier, the mark of that removal goes, so the
        organization cannot undo this suspension as its own. What
        :meth:`update_key` set on the account's keys stays with the account,
        and still binds the keys it makes once it is active again.
        """
        async with self._pool.acquire() as conn, conn.transaction():
            if from_status is not None:
                # In the order a deletion takes its locks: the keys, then the row.
                await _lock_account_keys(conn, user_id)
                status = await conn.fetchval(
                    "SELECT status FROM users WHERE id = $1 FOR UPDATE", user_id
                )
                if status != from_status:
                    return False
            await self._suspend_user_on(conn, user_id, **fields)
            await conn.execute(
                "UPDATE org_memberships SET removed_at = NULL, removed_by = NULL "
                "WHERE user_id = $1 AND removed_at IS NOT NULL",
                user_id,
            )
        return True

    async def _lock_account_on(self, conn: asyncpg.Connection, user_id: str) -> None:
        """Take the lock every write to *user_id*'s keys takes first."""
        await _lock_account_keys(conn, user_id)

    async def _lock_all_accounts_on(self, conn: asyncpg.Connection) -> None:
        """Take the lock a write to the keys of many accounts takes first."""
        await _lock_all_account_keys(conn)

    async def _suspend_user_on(self, conn: asyncpg.Connection, user_id: str, **fields: Any) -> None:
        """Suspend *user_id* and revoke its active keys and sessions, in the caller's transaction."""
        _suspension_columns(fields)  # an unknown column is refused before the lock is taken
        await _lock_account_keys(conn, user_id)
        await self._suspend_accounts_on(conn, [user_id], **fields)

    async def _suspend_accounts_on(
        self, conn: asyncpg.Connection, user_ids: Sequence[str], **fields: Any
    ) -> None:
        """Suspend accounts and revoke their active keys and sessions, in the caller's transaction.

        Three statements however many accounts. The caller holds the key lock:
        of each account (:func:`_lock_account_keys`), or of all
        (:func:`_lock_all_account_keys`) for a write that spans accounts.
        """
        columns = _suspension_columns(fields)
        ids = list(user_ids)
        set_parts = [f"{column} = ${idx}" for idx, column in enumerate(columns, start=2)]
        await conn.execute(
            f"UPDATE users SET {', '.join(set_parts)} WHERE id = ANY($1::text[])",
            ids,
            *columns.values(),
        )
        # Not a key an administrator suspended: that one serves nothing as it is, and
        # is what still holds the account's keys suspended once the account is back
        # (``update_key``). An organization, which can remove a member and restore it,
        # must not lift that.
        await conn.execute(
            f"{_REVOKE_KEYS_SQL} AND user_id = ANY($1::text[]) AND status = 'active'", ids
        )
        await conn.execute(
            "UPDATE auth_sessions SET revoked = TRUE "
            "WHERE user_id = ANY($1::text[]) AND revoked IS NOT TRUE",
            ids,
        )

    async def update_user_last_login(self, user_id: str) -> None:
        """Set ``last_login_at`` to the current timestamp."""
        async with self._pool.acquire() as conn:
            await conn.execute("UPDATE users SET last_login_at = NOW() WHERE id = $1", user_id)

    async def record_research_consent(self, user_id: str) -> datetime | None:
        """Record research consent as of now, unless the account already gave it."""
        async with self._pool.acquire() as conn:
            return await conn.fetchval(
                "UPDATE users SET research_consent_at = COALESCE(research_consent_at, NOW()) "
                "WHERE id = $1 RETURNING research_consent_at",
                user_id,
            )

    async def get_research_consent_at(self, user_id: str) -> datetime | None:
        """Read the account's research consent from its row, past every cache."""
        async with self._pool.acquire() as conn:
            return await conn.fetchval(
                "SELECT research_consent_at FROM users WHERE id = $1", user_id
            )

    async def delete_user(
        self,
        user_id: str,
        *,
        admin_id: str | None = None,
        reason: str | None = None,
        email: str | None = None,
        self_service: bool = False,
        actor: AuditActor | None = None,
    ) -> None:
        """Soft-delete: set status='deleted', revoke keys, purge sessions/tokens.

        All mutations and the audit-log insert are atomic (single transaction).
        *self_service* marks the audit entry as the owner's own deletion, and
        requires the account to still be active and not an administrator
        under the row lock; otherwise ``SelfDeleteRefused`` rolls it all back.
        The audit row records the role the account had (``role``), so the
        deletion of an administrator can be told from another.
        """
        audit = audit_columns(actor=actor, target=AuditTarget.user(user_id))
        details: dict[str, Any] = {"email": email, "reason": reason}
        if admin_id is not None:
            details["admin_id"] = admin_id
        if self_service:
            details["self_service"] = True
        async with self._pool.acquire() as conn, conn.transaction():
            await _lock_account_keys(conn, user_id)
            if self_service:
                # The route checked these before proving ownership; a promotion
                # or suspension committed since must win over the deletion.
                owner = await conn.fetchrow(
                    "SELECT status, role FROM users WHERE id = $1 FOR UPDATE", user_id
                )
                if owner is None or owner["status"] != "active" or owner["role"] == "admin":
                    raise SelfDeleteRefused(user_id)
            role = await conn.fetchval(
                "UPDATE users SET status = 'deleted' WHERE id = $1 RETURNING role", user_id
            )
            if role is not None:
                details["role"] = role
            await conn.execute(
                f"{_REVOKE_KEYS_SQL} AND (account_id = $1 OR user_id = $1) AND status = 'active'",
                user_id,
            )
            await self._forget_phone_challenges(conn, user_id, erase_attempts=False)
            await conn.execute("DELETE FROM auth_sessions WHERE user_id = $1", user_id)
            await self._forget_browser_session_account(conn, user_id)
            await conn.execute("DELETE FROM email_verification_tokens WHERE user_id = $1", user_id)
            await conn.execute("DELETE FROM password_reset_tokens WHERE user_id = $1", user_id)
            await insert_audit_row(
                conn, columns=audit, action="delete_user", details=details, success=True
            )

    @staticmethod
    async def _forget_browser_session_account(conn: asyncpg.Connection, user_id: str) -> None:
        """Take a deleted account off every browser that listed it.

        Its sessions are gone already; this removes the account from browsers'
        account lists, which name it, and from any browser that had it active.
        """
        await conn.execute("DELETE FROM browser_session_accounts WHERE user_id = $1", user_id)
        await conn.execute(
            "UPDATE browser_sessions SET active_user_id = NULL WHERE active_user_id = $1",
            user_id,
        )

    @staticmethod
    async def _forget_phone_challenges(
        conn: asyncpg.Connection, user_id: str, *, erase_attempts: bool
    ) -> None:
        """Delete a deleted account's phone codes and, on erasure, its number's attempts."""
        await conn.execute(
            "DELETE FROM phone_auth_codes WHERE user_id = $1 OR "
            "phone = (SELECT phone FROM users WHERE id = $1)",
            user_id,
        )
        if erase_attempts:
            await conn.execute(
                "DELETE FROM phone_auth_attempts WHERE "
                "phone = (SELECT phone FROM users WHERE id = $1)",
                user_id,
            )

    async def begin_hard_delete_user(self, user_id: str) -> str:
        """Claim a soft-deleted user before purging rows in another store."""
        claim_token = secrets.token_urlsafe(32)
        async with self._pool.acquire() as conn, conn.transaction():
            row = await conn.fetchrow(
                "SELECT status FROM users WHERE id = $1 FOR UPDATE",
                user_id,
            )
            if row is None or row["status"] != "deleted":
                raise HardDeleteStateChanged(
                    f"Account {user_id} is no longer eligible for hard-delete."
                )
            # A retry takes ownership with a fresh token. This prevents an
            # older in-flight attempt from releasing or completing the claim
            # after a newer attempt has taken over.
            await conn.execute(
                "UPDATE users SET hard_delete_pending = TRUE, "
                "hard_delete_claim_token = $2 WHERE id = $1",
                user_id,
                claim_token,
            )
        return claim_token

    async def release_hard_delete_user_claim(self, user_id: str, claim_token: str) -> None:
        """Release a still-unfenced hard-delete claim for a deleted user."""
        async with self._pool.acquire() as conn, conn.transaction():
            # The status and claim predicates make this a guarded cleanup:
            # never clear a claim after another operation has changed the
            # account state, and never turn an active account into a pending
            # hard-delete candidate.
            await conn.execute(
                """
                UPDATE users
                SET hard_delete_pending = FALSE, hard_delete_claim_token = NULL
                WHERE id = $1
                  AND status = 'deleted'
                  AND hard_delete_pending = TRUE
                  AND hard_delete_claim_token = $2
                """,
                user_id,
                claim_token,
            )

    async def resume_user(
        self,
        user_id: str,
        *,
        admin_id: str | None = None,
        reason: str | None = None,
        email: str | None = None,
        actor: AuditActor | None = None,
    ) -> None:
        """Resume a soft-deleted user: set status='active' and audit it as *actor*.

        API keys remain ``revoked`` — the user re-creates one through the
        normal flow.  All mutations and the audit-log insert are atomic.

        Hard-delete coordination (issue #1421): the admin route checks the
        LogStore fence, while this transaction refuses a durable pending
        hard-delete claim. The row lock makes resume and the operational
        hard-delete claim mutually exclusive.

        The audit row records the role the account comes back with (``role``),
        so the return of an administrator can be told from another.
        """
        audit = audit_columns(actor=actor, target=AuditTarget.user(user_id))
        details: dict[str, Any] = {"admin_id": admin_id, "email": email, "reason": reason}
        async with self._pool.acquire() as conn, conn.transaction():
            row = await conn.fetchrow(
                "SELECT status, hard_delete_pending, role FROM users WHERE id = $1 FOR UPDATE",
                user_id,
            )
            if row is not None and row["hard_delete_pending"]:
                raise HardDeleteStateChanged(f"Account {user_id} has a hard-delete in progress.")
            if row is not None and row.get("role") is not None:
                details["role"] = row["role"]
            await conn.execute("UPDATE users SET status = 'active' WHERE id = $1", user_id)
            await insert_audit_row(
                conn,
                columns=audit,
                action="resume_user",
                details=details,
                success=True,
            )

    async def hard_delete_user(
        self,
        user_id: str,
        *,
        claim_token: str,
        admin_id: str | None = None,
        reason: str | None = None,
        email: str | None = None,
        actor: AuditActor | None = None,
    ) -> dict[str, int]:
        """Permanently delete a user row and all operationally-linked rows.

        ``api_logs`` and ``email_broadcast_recipients`` live in the LogStore —
        the caller must purge them separately via
        ``LogStore.hard_delete_user_data``.  Returns ``{table_name: row_count}``
        for audit details.

        The erased audit rows are those whose user target is this account;
        rows it wrote as an actor about something else keep its id. So do the
        rows that gave it the admin role or took it away, reduced to that
        change: they record what administrators did, and what ``ADMIN_EMAILS``
        did (an :data:`ADMIN_EMAILS_PROMOTION` row keeps its trigger, not the
        address).
        """
        audit = audit_columns(actor=actor, target=AuditTarget.user(user_id))

        async with self._pool.acquire() as conn, conn.transaction():
            await _lock_account_keys(conn, user_id)
            user_row = await conn.fetchrow(
                "SELECT status, hard_delete_pending, hard_delete_claim_token "
                "FROM users WHERE id = $1 FOR UPDATE",
                user_id,
            )
            if (
                user_row is None
                or user_row["status"] != "deleted"
                or not user_row["hard_delete_pending"]
                or user_row["hard_delete_claim_token"] != claim_token
            ):
                raise HardDeleteStateChanged(f"Account {user_id} was not claimed for hard-delete.")

            await conn.execute(
                "DELETE FROM spend_counters "
                "WHERE scope_id IN (SELECT id FROM projects WHERE user_id = $1)",
                user_id,
            )
            await conn.execute("DELETE FROM projects WHERE user_id = $1", user_id)
            await conn.execute("DELETE FROM account_quotas WHERE user_id = $1", user_id)

            keys_status = await conn.execute(
                "DELETE FROM api_keys WHERE account_id = $1 OR user_id = $1",
                user_id,
            )
            sessions_status = await conn.execute(
                "DELETE FROM auth_sessions WHERE user_id = $1", user_id
            )
            await self._forget_browser_session_account(conn, user_id)
            await self._forget_phone_challenges(conn, user_id, erase_attempts=True)
            # A refused sign-in may be recorded under the name typed alone (a
            # rate limit refuses before the account is looked up). Such a row
            # goes when that name is this account's email, login name or phone,
            # compared as sign-in compares them; a row naming another account
            # stays.
            login_events_status = await conn.execute(
                "DELETE FROM login_events e USING users u WHERE u.id = $1 AND ("
                "e.user_id = u.id OR (e.user_id IS NULL AND ("
                "lower(e.email) IN (u.email, u.login_name) OR e.phone = u.phone)))",
                user_id,
            )
            # Whole rows, whose usage reports go too: the api_logs rows they
            # sum are erased, so a report would say the job cost nothing. An
            # unknown grant is refused as an expired one, and answers 404.
            grants_status = await conn.execute(
                "DELETE FROM agent_grants WHERE user_id = $1", user_id
            )
            identity_codes_status = await conn.execute(
                "DELETE FROM identity_auth_codes WHERE user_id = $1", user_id
            )
            verif_status = await conn.execute(
                "DELETE FROM email_verification_tokens WHERE user_id = $1", user_id
            )
            reset_status = await conn.execute(
                "DELETE FROM password_reset_tokens WHERE user_id = $1", user_id
            )
            cost_status = await conn.execute(
                "DELETE FROM user_daily_cost WHERE user_id = $1", user_id
            )
            key_cost_status = await conn.execute(
                "DELETE FROM api_key_daily_cost WHERE user_id = $1", user_id
            )
            # Shared spend reservations name the account; admission checks the
            # erasure fence under its lock, so none is written after this.
            reservations_status = await conn.execute(
                "DELETE FROM spend_reservations WHERE user_id = $1", user_id
            )
            # Who gave this account the admin role, or took it away, is a
            # record of what administrators did, and of what ADMIN_EMAILS did
            # when the list gave it: erasing the account must not take it
            # along (an account made an administrator, used and erased within
            # the hour would otherwise leave the administrator-activity alerts
            # no grant to report, and nothing would say how it got the role).
            # Each such row is kept with the change alone, so nothing else it
            # said about the account (a note, a message, its address) stays:
            # an administrator's with the role it set and the one before,
            # ADMIN_EMAILS's with what raised the account (its trigger).
            await conn.execute(
                "UPDATE admin_audit_log SET details = jsonb_build_object("
                "'updated_fields', jsonb_build_array('role'), "
                "'values', jsonb_build_object('role', details #> '{values,role}'), "
                "'previous_role', details -> 'previous_role') "
                f"WHERE target_user_id = $1 AND {_ADMIN_ROLE_CHANGE_SQL}",
                user_id,
            )
            await conn.execute(
                "UPDATE admin_audit_log "
                "SET details = jsonb_build_object('trigger', details -> 'trigger') "
                f"WHERE target_user_id = $1 AND {_ADMIN_EMAILS_PROMOTION_SQL}",
                user_id,
            )
            audit_status = await conn.execute(
                "DELETE FROM admin_audit_log WHERE target_user_id = $1 "
                f"AND NOT {_ADMIN_ROLE_CHANGE_SQL} AND NOT {_ADMIN_EMAILS_PROMOTION_SQL}",
                user_id,
            )
            user_status = await conn.execute("DELETE FROM users WHERE id = $1", user_id)

            counts = {
                "api_keys": _parse_command_tag_count(keys_status),
                "auth_sessions": _parse_command_tag_count(sessions_status),
                "login_events": _parse_command_tag_count(login_events_status),
                "agent_grants": _parse_command_tag_count(grants_status),
                "identity_auth_codes": _parse_command_tag_count(identity_codes_status),
                "email_verification_tokens": _parse_command_tag_count(verif_status),
                "password_reset_tokens": _parse_command_tag_count(reset_status),
                "user_daily_cost": _parse_command_tag_count(cost_status),
                "api_key_daily_cost": _parse_command_tag_count(key_cost_status),
                "spend_reservations": _parse_command_tag_count(reservations_status),
                "admin_audit_log": _parse_command_tag_count(audit_status),
                "users": _parse_command_tag_count(user_status),
            }

            # Insert NEW audit row for the hard-delete itself.  The prior
            # entries for this user were wiped above — the caller accepted
            # that compliance loss.  No FK on target_user_id, so an orphan
            # reference here is fine.
            await insert_audit_row(
                conn,
                columns=audit,
                action="hard_delete_user",
                details={
                    "admin_id": admin_id,
                    "email": email,
                    "reason": reason,
                    "rows_wiped": counts,
                },
                success=True,
            )

        return counts

    async def list_user_activity_providers(self, *, days: int = 30) -> list[str]:
        """Distinct ``api_logs.provider`` values seen in the last *days* days.

        Same table and window as the ``provider`` filter in ``list_users``.

        A skip scan of ``idx_api_logs_provider`` ``(provider, timestamp DESC)``:
        the recursive part walks the index from one distinct provider to the
        next, and each is kept if its newest row falls in the window -- one
        index probe each. A ``SELECT DISTINCT`` over the window read every row
        of the last *days* days instead, ~15 s on staging for a dozen providers.
        """
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(ACTIVITY_PROVIDERS_SQL, days)
        return [str(row["provider"]) for row in rows]

    async def get_bulk_user_usage_totals(self, user_ids: list[str]) -> dict[str, Row]:
        """Return lifetime totals separately so user management can load first."""
        if not user_ids:
            return {}
        async with self._pool.acquire() as conn:
            return await user_usage_rollup.fetch_totals(conn, user_ids)

    async def list_users(
        self,
        *,
        status: str | None = None,
        search: str | None = None,
        sort_by: Literal[
            "created",
            "cost_today",
            "cost_month",
            "cost_alltime",
            "last_login",
            "requests",
            "tokens",
        ] = "created",
        limit: int = 100,
        offset: int = 0,
        # NEW filters (Phase 1 admin Users redesign)
        min_cost_today: Decimal | None = None,
        min_cost_month: Decimal | None = None,
        quota_state: Literal["near", "over", "custom", "default"] | None = None,
        provider: str | None = None,
        active_within_hours: int | None = None,
        anomaly: bool | None = None,
        include_usage_totals: bool = True,
        organization_id: str | None = None,
        tag: str | None = None,
        role: str | None = None,
        service_account: bool | None = None,
    ) -> tuple[int, list[Row], Row]:
        """Return ``(total_count, user_rows, status_counts_row)``.

        All filters are applied in SQL so ``total``, the returned rows, and
        pagination are consistent. Spend today and this month (``usage_today``,
        ``usage_month``), the cost sorts and ``min_cost_month`` sum the users'
        ``api_logs`` costs, read through the daily rollup in
        :mod:`serving.storage.user_usage_rollup`
        (:func:`~serving.storage.user_usage_rollup.cost_windows_sql`); the
        filters on today's spend sum the rows themselves, in correlated
        subqueries.
        ``usage_alltime`` comes from ``user_daily_cost``, except when sorting
        by ``cost_alltime``, which reads ``api_logs`` through the rollup too.

        ``sort_by`` also supports ``requests`` (all-time request count) and
        ``tokens`` (all-time ``total_tokens`` total). Both count every logged
        ``api_logs`` row, read through the daily rollup in
        :mod:`serving.storage.user_usage_rollup` -- not
        ``user_daily_cost.requests``, which only tracks billable (cost > 0)
        requests and would miss free/zero-cost calls. Both metrics
        are returned by default, with the all-time input, output and
        cache-read token sums (``usage_alltime_prompt_tokens``,
        ``usage_alltime_completion_tokens``,
        ``usage_alltime_cache_read_tokens``). With
        ``include_usage_totals=False``, metrics not needed for sorting are
        ``None`` and can be fetched separately.

        Filters (all keyword-only):
        - ``min_cost_today`` / ``min_cost_month``: filter to users whose
          today/month spend in api_logs meets the threshold (USD).
        - ``quota_state``: ``"default"`` / ``"custom"`` filter via EXISTS on
          api_keys; ``"near"`` (>=80% of daily quota) / ``"over"`` (>=100%)
          compare today's api_logs spend against the active key's quota, or
          a lower one of the account's tags.
        - ``provider``: keep only users who hit ``provider`` in api_logs in
          the last 30 days. Uses the ``provider`` column on api_logs.
        - ``active_within_hours``: ``users.last_login_at`` must be within the
          window.
        - ``tag``: keep only users the tag applies to (a manual or automatic
          member; not a dismissed one).
        - ``role``: keep only accounts in that tier (``users.role``).
        - ``service_account``: keep only service accounts (``True``) or only
          the other accounts (``False``), by ``users.is_service_account``.
        - ``anomaly``: when ``True``, keep only *active* users whose today's
          spend is anomalously high vs. their prior 7-day average (today >=
          $1, history >= 3 days, today >= 5x avg). Uses ``user_daily_cost``
          (same rule as ``get_users_summary``).

        ``total`` reflects the count after every filter is applied.
        ``status_counts`` is intentionally computed from the unfiltered users
        table (no filters applied) — it serves as a global navigation aid
        showing how many users exist per status across the whole dataset,
        independent of the table view's filters. ``status_counts["roles"]``
        is the same kind of aid for tiers (``free``, ``pro``, ``internal``,
        ``admin``), and ``status_counts["service_accounts"]`` for service
        accounts.
        """
        # ──────────────────────────────────────────────────────────────────
        # Shared SQL fragments used by both the count query and the row
        # query so total/rows are guaranteed consistent.
        # ──────────────────────────────────────────────────────────────────
        from datetime import datetime, timedelta

        policy = get_accounting_policy()
        today_str = datetime.now(UTC).date().isoformat()
        prior_7d_start = (datetime.now(UTC).date() - timedelta(days=7)).isoformat()
        prior_7d_end = (datetime.now(UTC).date() - timedelta(days=1)).isoformat()

        where_clauses: list[str] = []
        filter_params: list[Any] = []

        if status:
            where_clauses.append(f"u.status = ${len(filter_params) + 1}")
            filter_params.append(status)
        if role:
            where_clauses.append(f"u.role = ${len(filter_params) + 1}")
            filter_params.append(role)
        if service_account is not None:
            where_clauses.append(f"u.is_service_account = ${len(filter_params) + 1}")
            filter_params.append(service_account)
        search = search.strip() if search else None
        if search:
            # Search matches email, login name, phone and display name as
            # substrings, plus a user.id prefix and an active key_prefix
            # prefix. The text is matched literally: ``_`` and ``%`` are
            # ordinary characters of an address.
            escaped = like_escape(search)
            substr_idx = len(filter_params) + 1  # %search%
            id_idx = len(filter_params) + 2  # search% (id prefix)
            kp_idx = len(filter_params) + 3  # search% (key prefix)
            where_clauses.append(
                f"(u.email ILIKE ${substr_idx} ESCAPE '\\' "
                f"OR u.login_name ILIKE ${substr_idx} ESCAPE '\\' "
                f"OR u.phone ILIKE ${substr_idx} ESCAPE '\\' "
                f"OR u.user_name ILIKE ${substr_idx} ESCAPE '\\' "
                f"OR u.id::text LIKE ${id_idx} ESCAPE '\\' "
                f"OR EXISTS (SELECT 1 FROM api_keys k2 "
                f"           WHERE k2.account_id = u.id "
                f"             AND k2.status = 'active' "
                f"             AND k2.key_prefix LIKE ${kp_idx} ESCAPE '\\'))"
            )
            filter_params.append(f"%{escaped}%")
            filter_params.append(f"{escaped}%")
            filter_params.append(f"{escaped}%")
        if active_within_hours is not None:
            where_clauses.append(
                f"u.last_login_at >= NOW() - ${len(filter_params) + 1}::int * INTERVAL '1 hour'"
            )
            filter_params.append(active_within_hours)
        if quota_state == "default":
            where_clauses.append(
                "EXISTS (SELECT 1 FROM api_keys k3 WHERE k3.account_id = u.id "
                "AND k3.status = 'active' AND k3.quota_daily_cost_usd IS NULL)"
            )
        elif quota_state == "custom":
            where_clauses.append(
                "EXISTS (SELECT 1 FROM api_keys k3 WHERE k3.account_id = u.id "
                "AND k3.status = 'active' AND k3.quota_daily_cost_usd IS NOT NULL)"
            )
        if organization_id == NO_ORGANIZATION:
            where_clauses.append(
                "NOT EXISTS (SELECT 1 FROM org_memberships mo WHERE mo.user_id = u.id)"
            )
        elif organization_id:
            where_clauses.append(
                "EXISTS (SELECT 1 FROM org_memberships mo WHERE mo.user_id = u.id "
                f"AND mo.organization_id = ${len(filter_params) + 1})"
            )
            filter_params.append(organization_id)
        if provider:
            # Keep users who hit `provider` in the last 30 days.
            where_clauses.append(
                f"EXISTS (SELECT 1 FROM api_logs l WHERE l.user_id = u.id "
                f"  AND l.provider = ${len(filter_params) + 1} "
                f"  AND l.timestamp >= NOW() - INTERVAL '30 days')"
            )
            filter_params.append(provider)
        if tag:
            where_clauses.append(
                f"EXISTS (SELECT 1 FROM user_tag_members tm WHERE tm.user_id = u.id "
                f"  AND tm.tag = ${len(filter_params) + 1} AND tm.source IN ('manual', 'auto'))"
            )
            filter_params.append(tag)

        # The spend window the rows are sorted by, if any. Spend is the sum of
        # the users' api_logs costs, read through the daily rollup in
        # user_usage_rollup: summing the rows themselves read each one from
        # the table (``cost_amount`` is in no index), every row of the month
        # for each page and the whole log to sort by all-time spend.
        cost_sort_window = {
            "cost_today": "today",
            "cost_month": "month",
            "cost_alltime": "alltime",
        }.get(sort_by)
        # All-time request count and all-time token total — both count every
        # logged api_logs row, through the daily rollup in user_usage_rollup.
        # The request count must not come from user_daily_cost: it is only
        # incremented for billable (cost > 0) requests, so zero-priced / free /
        # local-model calls would be missed. Both are joined into the row query
        # as one CTE when either is the active sort key; otherwise both are
        # enriched per-page after the main query (like cost_alltime).
        needs_usage_sort = sort_by in ("requests", "tokens")

        # Cost-based scalar correlated subqueries — placed in WHERE so
        # filters apply before LIMIT/OFFSET.
        if min_cost_today is not None:
            where_clauses.append(
                f"COALESCE((SELECT SUM(COALESCE(cost_amount, cost_usd)) FROM api_logs l "
                f"  WHERE l.user_id = u.id "
                f"    AND l.timestamp >= (date_trunc('day', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC')), 0) "
                f">= ${len(filter_params) + 1}"
            )
            filter_params.append(policy.from_usd(min_cost_today))
        if quota_state in ("near", "over"):
            # The quota is the one the gate holds the account to: a tag's when
            # it is lower than the account's, or than the default that an unset
            # one stands for.
            threshold = NEAR_QUOTA_SHARE if quota_state == "near" else 1
            async with self._pool.acquire() as conn:
                tag_names, tag_caps = await tag_daily_caps(conn)
            tags_idx = len(filter_params) + 1
            where_clauses.append(
                f"EXISTS ("
                f"  SELECT 1 FROM ("
                f"    SELECT CASE WHEN kt.tag_cap < COALESCE(kt.key_quota, ${tags_idx + 2}::numeric) "
                f"                THEN kt.tag_cap ELSE kt.key_quota END AS daily "
                f"    FROM (SELECT COALESCE(kq.quota_daily_cost_amount, kq.quota_daily_cost_usd) "
                f"                   AS key_quota, "
                f"                 {tag_daily_cap_sql('u.id', tags_idx, tags_idx + 1)} AS tag_cap "
                f"          FROM api_keys kq "
                f"          WHERE kq.account_id = u.id AND kq.status = 'active') kt"
                f"  ) held "
                f"  WHERE held.daily > 0 "
                f"    AND COALESCE((SELECT SUM(COALESCE(cost_amount, cost_usd)) FROM api_logs l "
                f"                  WHERE l.user_id = u.id "
                f"                    AND l.timestamp >= (date_trunc('day', "
                f"                        NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC')"
                f"                 ), 0) >= {threshold} * held.daily"
                f")"
            )
            filter_params.extend(
                [tag_names, tag_caps, policy.from_usd(quota.DEFAULT_DAILY_QUOTA_USD)]
            )
        if anomaly:
            # Anomaly applies only to active users (status='active').
            # Today's user_daily_cost row must exist with cost >= $1 AND
            # prior 7-day window must have >=3 days of history AND today
            # must be >= 5x the prior-7d average.
            today_idx = len(filter_params) + 1
            prior_start_idx = len(filter_params) + 2
            prior_end_idx = len(filter_params) + 3
            min_today_idx = len(filter_params) + 4
            min_history_idx = len(filter_params) + 5
            multiplier_idx = len(filter_params) + 6
            where_clauses.append(
                f"u.status = 'active' AND EXISTS ("
                f"  WITH t AS ("
                f"    SELECT COALESCE(SUM(COALESCE(cost_amount, cost_usd)), 0) AS today_cost "
                f"    FROM user_daily_cost "
                f"    WHERE user_id = u.id AND day = ${today_idx} "
                f"  ), p AS ("
                f"    SELECT COALESCE(SUM(COALESCE(cost_amount, cost_usd)), 0) AS total_prior, "
                f"           COUNT(DISTINCT day) AS days_history "
                f"    FROM user_daily_cost "
                f"    WHERE user_id = u.id "
                f"      AND day BETWEEN ${prior_start_idx} AND ${prior_end_idx}"
                f"  ) "
                f"  SELECT 1 FROM t, p "
                f"  WHERE t.today_cost >= ${min_today_idx} "
                f"    AND p.days_history >= ${min_history_idx} "
                f"    AND p.total_prior > 0 "
                f"    AND t.today_cost >= ${multiplier_idx} * (p.total_prior / p.days_history)"
                f")"
            )
            filter_params.extend(
                [
                    today_str,
                    prior_7d_start,
                    prior_7d_end,
                    policy.from_usd(ANOMALY_MIN_TODAY_USD),
                    ANOMALY_MIN_HISTORY_DAYS,
                    ANOMALY_MULTIPLIER,
                ]
            )

        where_sql = "WHERE " + " AND ".join(where_clauses) if where_clauses else ""

        # Sort clause map (uses fu.* aliases defined in the CTE below).
        _sort_clauses = {
            "created": "fu.created_at DESC, fu.id",
            "cost_today": "COALESCE(uc.today_cost_amount, 0) DESC, fu.created_at DESC, fu.id",
            "cost_month": "COALESCE(uc.month_cost_amount, 0) DESC, fu.created_at DESC, fu.id",
            "cost_alltime": "COALESCE(uc.alltime_cost_amount, 0) DESC, fu.created_at DESC, fu.id",
            "last_login": "fu.last_login_at DESC NULLS LAST, fu.created_at DESC, fu.id",
            "requests": "COALESCE(ux.request_count, 0) DESC, fu.created_at DESC, fu.id",
            "tokens": "COALESCE(ux.total_tokens, 0) DESC, fu.created_at DESC, fu.id",
        }
        order_clause = _sort_clauses[sort_by]

        # The month's spend of the users every other filter keeps, read as for
        # the cost sorts. A user without a row spent 0. Its placeholder follows
        # the other filters' in both queries.
        month_filter_sql = ""
        if min_cost_month is not None:
            filter_params.append(policy.from_usd(min_cost_month))
            month_filter_sql = f"WHERE COALESCE(uc.month_cost_amount, 0) >= ${len(filter_params)}"
        reads_costs = cost_sort_window is not None or min_cost_month is not None

        limit_idx = len(filter_params) + 1
        offset_idx = len(filter_params) + 2
        query_params = [*filter_params, limit, offset]

        async with self._pool.acquire() as conn:
            # Total count — uses the SAME filters as the row query,
            # so total reflects every applied filter.
            if month_filter_sql:
                month_costs = user_usage_rollup.cost_windows_sql(
                    "IN (SELECT id FROM filtered_users)", ("month",)
                )
                async with conn.transaction():
                    await conn.execute(user_usage_rollup.NO_JIT_SQL)
                    count_row = await conn.fetchrow(
                        f"WITH filtered_users AS (SELECT u.id FROM users u {where_sql}), "
                        f"usage_costs AS ({month_costs}) "
                        f"SELECT COUNT(*) AS total FROM filtered_users fu "
                        f"LEFT JOIN usage_costs uc ON uc.user_id = fu.id {month_filter_sql}",
                        *filter_params,
                    )
            else:
                count_row = await conn.fetchrow(
                    f"SELECT COUNT(*) as total FROM users u {where_sql}",
                    *filter_params,
                )
            total = count_row["total"] if count_row else 0

            # Status and tier counts, unfiltered, in one pass. The list filters
            # do not apply: both are navigation counts for the whole table.
            # Each row is one (status, role) pair, so both totals sum. Rows from
            # unit doubles may carry only status; a missing key is skipped.
            count_rows = await conn.fetch(
                "SELECT status, role, is_service_account, COUNT(*) AS cnt "
                "FROM users GROUP BY status, role, is_service_account"
            )
            sc: dict[str, int] = {}
            by_role: dict[str, int] = {}
            service_accounts = 0
            for row in count_rows:
                count = row["cnt"]
                status_name = row.get("status")
                if status_name:
                    sc[status_name] = sc.get(status_name, 0) + count
                tier = row.get("role")
                if tier:
                    by_role[tier] = by_role.get(tier, 0) + count
                if row.get("is_service_account"):
                    service_accounts += count
            status_counts: Row = {
                "all": sum(sc.values()),
                "pending_approval": sc.get("pending_approval", 0),
                "active": sc.get("active", 0),
                "suspended": sc.get("suspended", 0),
                "rejected": sc.get("rejected", 0),
                "deleted": sc.get("deleted", 0),
                "roles": {tier: by_role.get(tier, 0) for tier in VALID_ROLES},
                "service_accounts": service_accounts,
            }

            # Main query — always uses CTE form (filtered_users) so we can
            # share the WHERE clause and join optional cost CTEs uniformly.
            identity = "u.id, u.email, u.login_name, u.phone, u.phone_verified, u.user_name"
            cte_parts = [
                f"filtered_users AS ("
                f"  SELECT {identity}, u.role, u.status, "
                f"  u.email_verified, u.approval_note, u.reviewed_at, u.reviewed_by, "
                f"  u.signup_reason, u.admin_note, u.is_service_account, "
                f"  u.created_at, u.last_login_at, "
                f"  k.key_prefix, k.status AS key_status, "
                # The organization the account is a member of, if it is one.
                f"  om.organization_id, o.name AS organization_name, "
                f"  o.status AS organization_status, om.role AS organization_role "
                f"  FROM users u "
                f"  LEFT JOIN org_memberships om ON om.user_id = u.id "
                f"  LEFT JOIN orgs o ON o.id = om.organization_id "
                # One row per user: an account can hold several active keys,
                # and the list shows its newest.
                f"  LEFT JOIN LATERAL ("
                f"    SELECT key_prefix, status FROM api_keys "
                f"    WHERE account_id = u.id AND status = 'active' "
                f"    ORDER BY created_at DESC, id DESC LIMIT 1"
                f"  ) k ON TRUE "
                f"  {where_sql}"
                f")"
            ]
            join_parts: list[str] = []
            select_extras: list[str] = []

            if reads_costs:
                # Every filtered user's spend in the window, so the sort and
                # ``min_cost_month`` apply before LIMIT/OFFSET, and today's
                # and this month's beside it, which the page shows: one
                # statement reads the rows still counted live once.
                cost_windows = tuple(dict.fromkeys(("today", "month", cost_sort_window or "month")))
                usage_costs = user_usage_rollup.cost_windows_sql(
                    "IN (SELECT id FROM filtered_users)", cost_windows
                )
                cte_parts.append(f"usage_costs AS ({usage_costs})")
                join_parts.append("LEFT JOIN usage_costs uc ON uc.user_id = fu.id")
                for window in cost_windows:
                    select_extras.append(f"COALESCE(uc.{window}_cost, 0) AS usage_{window}")
                    select_extras.append(
                        f"COALESCE(uc.{window}_cost_amount, 0) AS usage_{window}_amount"
                    )

            if needs_usage_sort:
                usage_totals = user_usage_rollup.metrics_sql(
                    "IN (SELECT id FROM filtered_users)", user_usage_rollup.TOTALS_METRICS
                )
                cte_parts.append(f"usage_totals AS ({usage_totals})")
                join_parts.append("LEFT JOIN usage_totals ux ON ux.user_id = fu.id")
                select_extras.append("COALESCE(ux.request_count, 0) AS usage_alltime_requests")
                select_extras.append("COALESCE(ux.total_tokens, 0) AS usage_alltime_tokens")

            extra_cols = ", " + ", ".join(select_extras) if select_extras else ""
            joins = " ".join(join_parts)
            ctes = ", ".join(cte_parts)

            async with conn.transaction():
                if needs_usage_sort or reads_costs:
                    await conn.execute(user_usage_rollup.NO_JIT_SQL)
                rows = await conn.fetch(
                    f"WITH {ctes} "
                    f"SELECT fu.*{extra_cols} FROM filtered_users fu {joins} "
                    f"{month_filter_sql} "
                    f"ORDER BY {order_clause} "
                    f"LIMIT ${limit_idx} OFFSET ${offset_idx}",
                    *query_params,
                )

            if not rows:
                return total, [], status_counts

            # Post-fetch: batch-query usage dimensions not in CTEs so the
            # response always carries usage costs for the page.
            user_ids = [row["id"] for row in rows]

            # Today's and this month's spend, in one statement through the
            # rollup, unless the query above returned them.
            if not reads_costs:
                page_costs = await user_usage_rollup.fetch_costs(conn, user_ids, ("today", "month"))
            else:
                page_costs = {}

            if user_ids and cost_sort_window != "alltime":
                alltime_rows = await conn.fetch(
                    "SELECT user_id, COALESCE(SUM(cost_usd), 0) AS cost, "
                    "COALESCE(SUM(COALESCE(cost_amount, cost_usd)), 0) AS cost_amount "
                    "FROM user_daily_cost "
                    "WHERE user_id = ANY($1::text[]) "
                    "GROUP BY user_id",
                    user_ids,
                )
                alltime_map = {r["user_id"]: r["cost"] for r in alltime_rows}
                alltime_amount_map = {r["user_id"]: r.get("cost_amount") for r in alltime_rows}
            else:
                alltime_map = {}
                alltime_amount_map = {}

            # Callers that load lifetime statistics separately skip them here.
            # Sorting by requests or tokens already returned both above, so
            # only the input, output and cache-read sums are left, per page.
            if not include_usage_totals:
                totals = {}
            elif needs_usage_sort:
                totals = await user_usage_rollup.fetch_token_sums(conn, user_ids)
            else:
                totals = await user_usage_rollup.fetch_totals(conn, user_ids)

        # Assemble result rows with usage columns.
        result_rows: list[Row] = []
        for row in rows:
            r = dict(row)
            costs = page_costs.get(r["id"], {})
            for window in ("today", "month"):
                r.setdefault(f"usage_{window}", costs.get(f"{window}_cost", 0))
                r.setdefault(f"usage_{window}_amount", costs.get(f"{window}_cost_amount", 0))
            r.setdefault("usage_alltime", alltime_map.get(r["id"], 0))
            r.setdefault("usage_alltime_amount", alltime_amount_map.get(r["id"], 0))
            for field, metric in (
                ("usage_alltime_requests", "requests"),
                ("usage_alltime_tokens", "tokens"),
                ("usage_alltime_prompt_tokens", "prompt_tokens"),
                ("usage_alltime_completion_tokens", "completion_tokens"),
                ("usage_alltime_cache_read_tokens", "cache_read_tokens"),
            ):
                if field not in r:
                    r[field] = totals.get(r["id"], {}).get(metric)
            result_rows.append(r)

        return total, result_rows, status_counts

    async def approve_user(
        self,
        user_id: str,
        *,
        admin_id: str,
        note: str | None = None,
    ) -> bool:
        """Set status='active', record reviewer and note; False when no longer pending."""
        async with self._pool.acquire() as conn:
            status = await conn.execute(
                "UPDATE users SET status = 'active', approval_note = $1, "
                "reviewed_at = NOW(), reviewed_by = $2 "
                "WHERE id = $3 AND status = 'pending_approval'",
                note,
                admin_id,
                user_id,
            )
        return status == "UPDATE 1"

    async def approve_users(
        self,
        user_ids: list[str],
        *,
        admin_id: str,
        note: str | None = None,
    ) -> list[Row]:
        """Approve the listed users still pending and approved as ``free``, in one guarded UPDATE."""
        if not user_ids:
            return []
        # Approving an account with a role above free gives it that role, and
        # an address in ADMIN_EMAILS (compared as at the promotion in
        # ``initialize``) becomes an administrator at its next sign-in: each
        # asks the administrator to confirm, one account at a time.
        confirmed_roles = [role for role, rank in ROLE_RANK.items() if rank > ROLE_RANK["free"]]
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "UPDATE users SET status = 'active', approval_note = $1, "
                "reviewed_at = NOW(), reviewed_by = $2 "
                "WHERE id = ANY($3::text[]) AND status = 'pending_approval' "
                "AND NOT (role = ANY($4::text[])) "
                "AND NOT COALESCE(lower(trim(email)) = ANY($5::text[]), FALSE) "
                "RETURNING id, email, phone, login_name, role",
                note,
                admin_id,
                list(user_ids),
                confirmed_roles,
                admin_email_addresses(),
            )
        return [dict(r) for r in rows]

    async def reject_user(
        self,
        user_id: str,
        *,
        admin_id: str,
        reason: str,
    ) -> bool:
        """Set status='rejected', record reviewer and reason; False when no longer pending."""
        async with self._pool.acquire() as conn:
            status = await conn.execute(
                "UPDATE users SET status = 'rejected', approval_note = $1, "
                "reviewed_at = NOW(), reviewed_by = $2 "
                "WHERE id = $3 AND status = 'pending_approval'",
                reason,
                admin_id,
                user_id,
            )
        return status == "UPDATE 1"

    # -- api keys ------------------------------------------------------------

    async def get_auth_context_by_key_hash(self, key_hash: str) -> Row | None:
        """Materialized auth lookup for ``verify_api_key``.

        Returns full projection in a single round-trip.
        """
        async with self._request_connection() as conn:
            row = await conn.fetchrow(_AUTH_CONTEXT_BY_KEY_HASH_SQL, key_hash)
        return tighten_identity(_coerce_user_row(row))

    async def get_auth_context_with_spend(self, key_hash: str) -> Row | None:
        """Auth context and today's spend in one round-trip (issue #185).

        The identity projection and filters are :meth:`get_auth_context_by_key_hash`'s
        exactly; the LEFT JOIN adds the owner's ``user_daily_cost`` counter for
        the UTC-midnight day, ``COALESCE``d to ``0.0`` so a caller with no
        counter row yet reads the same as the separate query's default. The
        day expression is the counter write path's, so both sides of the quota
        gate bucket midnight identically.

        The key's own limits come with it, and, for a key with a budget, what
        the key spent today and this month (``key_spent_today_usd``,
        ``key_spent_month_usd``; see ``_KEY_SPEND_JOIN``), and, for an
        account with a monthly quota, what it spent this month
        (``account_spent_month_usd``; see ``_ACCOUNT_MONTH_SPEND_JOIN``). Still
        one round-trip.
        """
        rate = get_accounting_policy().usd_to_currency_rate
        async with self._request_connection() as conn:
            row = await conn.fetchrow(_AUTH_CONTEXT_WITH_SPEND_SQL, key_hash, rate)
        return tighten_identity(_coerce_user_row(row))

    async def get_auth_context_lightweight(self, key_hash: str) -> Row | None:
        """Lightweight identity lookup (no quota check, no last_used write).

        Carries the key's model allowlist and the application that created the
        key, both of which the model listings apply, and whether the account's
        organization is suspended for it: the join for the project's scope
        reads the organization already.
        """
        async with self._request_connection() as conn:
            row = await conn.fetchrow(_AUTH_CONTEXT_LIGHTWEIGHT_SQL, key_hash)
        return tighten_identity(_coerce_user_row(row))

    async def get_key_owner_for_audit(self, key_hash: str) -> Row | None:
        """Identity behind a presented key, with no status or expiry filter.

        Diagnostic only -- see :meth:`OperationalStore.get_key_owner_for_audit`.
        The join is LEFT so a key whose user row was deleted still names the
        account it was issued to; ``key_expired`` is computed here rather than
        derived from ``expires_at``, so the deadline is compared against the
        database clock exactly as the auth lookups compare it.

        ``expires_in_sec`` comes back alongside it for one reason: expiry is
        the only state change here that fires no write, so a caching layer has
        nothing to invalidate on and needs the remaining time to keep from
        serving ``key_expired: False`` past the deadline. It is measured here
        rather than by subtracting ``expires_at`` from the reader's clock --
        the same clock that decides ``key_expired`` should decide how long that
        answer holds, or a gateway running behind the database would extend the
        window by exactly its own skew. NULL when the key has no deadline.
        """
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT k.user_id, u.role, "
                "k.status AS key_status, "
                "(k.expires_at IS NOT NULL AND k.expires_at <= NOW()) AS key_expired, "
                "EXTRACT(EPOCH FROM (k.expires_at - NOW()))::float8 AS expires_in_sec, "
                "u.status AS user_status, "
                f"COALESCE({suspended_for('o', 'u')}, FALSE) AS organization_suspended "
                "FROM api_keys k "
                "LEFT JOIN users u ON u.id = k.user_id "
                "LEFT JOIN org_memberships om ON om.user_id = k.user_id "
                "LEFT JOIN orgs o ON o.id = om.organization_id "
                "WHERE k.key_hash = $1",
                key_hash,
            )
        return dict(row) if row is not None else None

    async def update_key_last_used(self, key_id: int) -> None:
        """Set ``last_used_at = NOW()`` for the given key id, at most once a minute.

        The guard leaves a row written in the last minute alone: no new row
        version and no row lock held to the end of a write, so the processes
        serving a busy key do not queue on its row for a column the console
        reads at minute resolution.
        """
        async with self._pool.acquire() as conn:
            await conn.execute(
                "UPDATE api_keys SET last_used_at = NOW() WHERE id = $1 "
                "AND (last_used_at IS NULL OR last_used_at < NOW() - INTERVAL '60 seconds')",
                key_id,
            )

    async def get_key_spend(self, key_id: int) -> tuple[float, float]:
        """What key *key_id* spent on the current UTC day and month, from its counter."""
        async with self._request_connection() as conn:
            row = await conn.fetchrow(
                "SELECT COALESCE(SUM(cost_usd) FILTER ("
                "         WHERE day = to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD')), 0) "
                "         AS today, "
                "       COALESCE(SUM(cost_usd), 0) AS month "
                "FROM api_key_daily_cost "
                "WHERE key_id = $1 "
                "  AND day >= to_char(date_trunc('month', NOW() AT TIME ZONE 'UTC'), 'YYYY-MM-DD')",
                key_id,
            )
        return float(row["today"]), float(row["month"])

    async def get_key_spend_amount(self, key_id: int) -> tuple[Decimal, Decimal]:
        """:meth:`get_key_spend` in the native ledger amount, exact."""
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT COALESCE(SUM(COALESCE(cost_amount, cost_usd * $2::numeric)) FILTER ("
                "         WHERE day = to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD')), 0) "
                "         AS today, "
                "       COALESCE(SUM(COALESCE(cost_amount, cost_usd * $2::numeric)), 0) AS month "
                "FROM api_key_daily_cost "
                "WHERE key_id = $1 "
                "  AND day >= to_char(date_trunc('month', NOW() AT TIME ZONE 'UTC'), 'YYYY-MM-DD')",
                key_id,
                get_accounting_policy().usd_to_currency_rate,
            )
        return money_decimal(row["today"]), money_decimal(row["month"])

    async def create_key(
        self,
        *,
        key_hash: str,
        key_prefix: str,
        user_id: str,
        user_name: str | None = None,
        quota_daily_cost_usd: Decimal | float = 1000.0,
        quota_monthly_cost_usd: Decimal | float | None = None,
        quota_daily_cost_amount: Decimal | float | None = None,
        quota_monthly_cost_amount: Decimal | float | None = None,
        expires_at: datetime | None = None,
        notes: str | None = None,
        api_key_encrypted: str | None = None,
        metadata: str | dict[str, Any] | None = None,
        account_id: str | None = None,
        inherit_account_quota: bool = False,
        name: str | None = None,
        max_active_keys: int | None = None,
        project_id: str | None = None,
    ) -> Row:
        """Insert a new API key. Returns the inserted row.

        The quota is the account's (see :meth:`OperationalStore.create_key`).
        With ``inherit_account_quota`` a key added to an account that has held
        a key takes the account's quota (:data:`ACCOUNT_QUOTA_SOURCE_SQL`),
        and the given values only seed an account's first key. Without it the
        given values become the account's, and every other unrevoked key of
        the user is set to them in the same transaction.

        ``max_active_keys`` caps the account's active keys. The status and
        expiry ``update_key`` set for the account's keys bind the new one too
        (:func:`_account_key_expiry`), revoked as those keys may be since: none
        is made while they are suspended or once the soonest of their expiries
        has passed, and the new key expires no later than that, whatever
        ``expires_at`` asked.
        Everything runs under the account lock (:func:`_lock_account_keys`), so
        two concurrent creates cannot both pass a cap of one remaining slot,
        and a quota, status or expiry written to the account meanwhile reaches
        the new key.

        Returns the row's ``id``, ``created_at`` and the ``expires_at`` it was
        given.

        Raises:
            APIKeyLimitReachedError: The account already holds ``max_active_keys``.
            KeyOwnerSuspendedError: The account is suspended. A suspension
                revokes every key, so none is made after it.
            KeyOwnerDeletedError: The account is deleted, likewise (a
                :class:`KeyOwnerSuspendedError`).
            AccountKeysSuspendedError: The account's keys are suspended (a
                :class:`KeyOwnerSuspendedError`).
            AccountKeysExpiredError: The soonest expiry set on the account's
                keys has passed.
        """
        async with self._pool.acquire() as conn, conn.transaction():
            return await _insert_key(
                conn,
                key_hash=key_hash,
                key_prefix=key_prefix,
                user_id=user_id,
                user_name=user_name,
                quota_daily_cost_usd=quota_daily_cost_usd,
                quota_monthly_cost_usd=quota_monthly_cost_usd,
                quota_daily_cost_amount=quota_daily_cost_amount,
                quota_monthly_cost_amount=quota_monthly_cost_amount,
                expires_at=expires_at,
                notes=notes,
                api_key_encrypted=api_key_encrypted,
                metadata=metadata,
                account_id=account_id,
                inherit_account_quota=inherit_account_quota,
                name=name,
                max_active_keys=max_active_keys,
                project_id=project_id,
            )

    async def count_active_keys(self, user_id: str) -> int:
        """Return how many active keys *user_id* holds."""
        async with self._pool.acquire() as conn:
            count = await conn.fetchval(
                "SELECT COUNT(*) FROM api_keys WHERE user_id = $1 AND status = 'active'",
                user_id,
            )
        return int(count or 0)

    async def has_suspended_key(self, user_id: str) -> bool:
        """Whether *user_id*'s keys are suspended, so the account gets no new key.

        An early answer, read without the account lock, from what a key that is
        made is held to under it (:func:`_account_key_expiry`).
        """
        async with self._pool.acquire() as conn:
            terms = await conn.fetchrow(_ACCOUNT_KEY_TERMS_SQL, user_id, None)
        return bool(terms["suspended"])

    async def has_expired_key(self, user_id: str) -> bool:
        """Whether the expiry of *user_id*'s keys has passed, so the account gets no new key.

        An early answer, as :meth:`has_suspended_key` gives one.
        """
        async with self._pool.acquire() as conn:
            terms = await conn.fetchrow(_ACCOUNT_KEY_TERMS_SQL, user_id, None)
        return bool(terms["expired"])

    async def list_account_keys(self, account_id: str) -> list[Row]:
        """Every key the account owns, live first then newest, for its own console.

        Includes the ciphertext the console decrypts to show a saved key; the
        hash never leaves the store.

        ``spent_today_usd`` and ``spent_month_usd`` are what the key spent on
        the current UTC day and month, from ``api_key_daily_cost``, the days
        that bucket the account's quota. At most a month of counter rows per
        key is read, through its primary key.
        """
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT k.id, k.key_prefix, k.name, k.created_at, k.last_used_at, k.status, "
                "k.revoked_at, "
                "k.project_id, p.name AS project_name, "
                f"k.api_key_encrypted, {_KEY_LIMIT_COLUMNS}, "
                "COALESCE(s.today, 0) AS spent_today_usd, "
                "COALESCE(s.month, 0) AS spent_month_usd, "
                # The native ledger amounts beside them (``$2``: the fixed
                # policy rate, for a row older than its native column).
                "k.budget_daily_amount, k.budget_monthly_amount, k.accounting_currency, "
                "COALESCE(s.today_amount, 0) AS spent_today_amount, "
                "COALESCE(s.month_amount, 0) AS spent_month_amount "
                "FROM api_keys k "
                "LEFT JOIN projects p ON p.id = k.project_id "
                "LEFT JOIN LATERAL ("
                "  SELECT SUM(c.cost_usd) FILTER (WHERE c.day = d.today) AS today, "
                "         SUM(c.cost_usd) AS month, "
                "         SUM(COALESCE(c.cost_amount, c.cost_usd * $2::numeric)) "
                "           FILTER (WHERE c.day = d.today) AS today_amount, "
                "         SUM(COALESCE(c.cost_amount, c.cost_usd * $2::numeric)) AS month_amount "
                "  FROM api_key_daily_cost c, "
                "       (SELECT to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD') AS today, "
                "               to_char(date_trunc('month', NOW() AT TIME ZONE 'UTC'), "
                "                       'YYYY-MM-DD') AS month_start) d "
                "  WHERE c.key_id = k.id AND c.day >= d.month_start"
                ") s ON TRUE "
                "WHERE k.account_id = $1 "
                "ORDER BY (k.status = 'active') DESC, k.created_at DESC, k.id DESC",
                account_id,
                get_accounting_policy().usd_to_currency_rate,
            )
        return [dict(row) for row in rows]

    # -- projects ------------------------------------------------------------

    async def create_project(
        self,
        *,
        project_id: str,
        user_id: str,
        name: str,
        description: str | None = None,
        budget_daily_usd: Decimal | float | None = None,
        budget_monthly_usd: Decimal | float | None = None,
        allowed_models: list[str] | None = None,
        max_concurrent_requests: int | None = None,
        budget_daily_amount: Decimal | None = None,
        budget_monthly_amount: Decimal | None = None,
        max_active_projects: int | None = None,
    ) -> Row:
        """Create a project owned by the account.

        The budgets are written in the ledger's columns
        (:func:`_ledger_budget_changes`): the native ``budget_*_amount``, when
        given, on a non-USD ledger.

        Raises:
            ProjectLimitReachedError: The account already holds ``max_active_projects``.
        """
        budgets = _ledger_budget_changes(
            {
                "budget_daily_usd": budget_daily_usd,
                "budget_monthly_usd": budget_monthly_usd,
                "budget_daily_amount": budget_daily_amount,
                "budget_monthly_amount": budget_monthly_amount,
            }
        )
        columns = list(budgets)
        placeholders = ", ".join(
            f"${index}::{_COLUMN_CASTS[column]}" for index, column in enumerate(columns, start=7)
        )
        async with self._pool.acquire() as conn, conn.transaction():
            # Counted under the account lock, so that creates arriving together
            # each see the projects of the ones before them.
            await _lock_account_keys(conn, user_id)
            if max_active_projects is not None:
                active = await conn.fetchval(
                    "SELECT COUNT(*) FROM projects WHERE user_id = $1 AND status = 'active'",
                    user_id,
                )
                if active >= max_active_projects:
                    raise ProjectLimitReachedError(max_active_projects)
            row = await conn.fetchrow(
                "INSERT INTO projects "
                f"(id, user_id, name, allowed_models, max_concurrent_requests, description, "
                f"{', '.join(columns)}) "
                f"VALUES ($1, $2, $3, $4, $5, $6, {placeholders}) RETURNING {PROJECT_COLUMNS}",
                project_id,
                user_id,
                name,
                allowed_models,
                max_concurrent_requests,
                description,
                *budgets.values(),
            )
        return self._project_row(row)

    async def list_projects(self, user_id: str) -> list[Row]:
        """List active projects owned by the account."""
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT {PROJECT_COLUMNS} FROM projects WHERE user_id = $1 AND status = 'active' "
                "ORDER BY is_default DESC, created_at DESC",
                user_id,
            )
        return [self._project_row(row) for row in rows]

    async def get_default_project(self, user_id: str) -> Row | None:
        """Return Default, provisioning it if startup backfill has not reached this account."""
        from serving.storage.project_backfill import ensure_default_project

        query = (
            f"SELECT {PROJECT_COLUMNS} FROM projects "
            "WHERE user_id = $1 AND is_default AND status = 'active'"
        )
        async with self._pool.acquire() as conn, conn.transaction():
            await _lock_account_keys(conn, user_id)
            row = await conn.fetchrow(query, user_id)
            if row is None:
                if not await conn.fetchval("SELECT 1 FROM users WHERE id = $1", user_id):
                    return None
                await ensure_default_project(conn, user_id=user_id)
                row = await conn.fetchrow(query, user_id)
        return self._project_row(row) if row else None

    async def get_project(self, user_id: str, project_id: str) -> Row | None:
        """Return an active project owned by the account."""
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                f"SELECT {PROJECT_COLUMNS} FROM projects "
                "WHERE id = $1 AND user_id = $2 AND status = 'active'",
                project_id,
                user_id,
            )
        return self._project_row(row) if row else None

    async def update_project(
        self, user_id: str, project_id: str, changes: dict[str, Any]
    ) -> Row | None:
        """Update an active project owned by the account."""
        allowed = {
            "name",
            "description",
            "budget_daily_usd",
            "budget_monthly_usd",
            "budget_daily_amount",
            "budget_monthly_amount",
            "accounting_currency",
            "allowed_models",
            "max_concurrent_requests",
        }
        assignments: list[str] = []
        values: list[Any] = []
        for name, value in _ledger_budget_changes(changes).items():
            if name not in allowed:
                continue
            values.append(value)
            assignments.append(f"{name} = ${len(values) + 2}::{_COLUMN_CASTS[name]}")
        if not assignments:
            return await self.get_project(user_id, project_id)
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                f"UPDATE projects SET {', '.join(assignments)} "
                "WHERE id = $1::text AND user_id = $2::text AND status = 'active' "
                f"RETURNING {PROJECT_COLUMNS}",
                project_id,
                user_id,
                *values,
            )
        return self._project_row(row) if row else None

    async def archive_project(self, user_id: str, project_id: str) -> int:
        """Archive a non-default project and revoke its keys atomically.

        Not while the project holds a suspended key. Its suspension is the
        account's (``update_key``) and keeps the account from new keys
        (:func:`_account_key_expiry`), so its keys are not its owner's to
        revoke: ``DELETE /user/api-keys`` does not revoke a suspended key, and
        archiving its project does not either.

        Raises:
            ValueError: The project is the account's Default project.
            AccountKeysSuspendedError: The project holds a suspended key.
        """
        async with self._pool.acquire() as conn, conn.transaction():
            await _lock_account_keys(conn, user_id)
            project = await conn.fetchrow(
                "SELECT is_default FROM projects WHERE id = $1 AND user_id = $2 "
                "AND status = 'active'",
                project_id,
                user_id,
            )
            if project is None:
                return 0
            if project["is_default"]:
                raise ValueError("The Default project cannot be archived.")
            if await conn.fetchval(
                "SELECT EXISTS (SELECT 1 FROM api_keys "
                "WHERE project_id = $1 AND status = 'suspended')",
                project_id,
            ):
                raise AccountKeysSuspendedError
            revoked = await conn.execute(
                "UPDATE api_keys SET status = 'revoked', revoked_at = NOW() "
                "WHERE project_id = $1 AND status <> 'revoked'",
                project_id,
            )
            await conn.execute(
                "UPDATE projects SET status = 'archived', archived_at = NOW() WHERE id = $1",
                project_id,
            )
        return _parse_command_tag_count(revoked)

    async def get_account_budgets(self, user_id: str) -> tuple[float, float | None]:
        """Return the account's quota, the one its next key would inherit."""
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(ACCOUNT_QUOTA_SOURCE_SQL, user_id)
        if row is None:
            return quota.DEFAULT_DAILY_QUOTA_USD, None
        monthly = row["quota_monthly_cost_usd"]
        return (
            quota.resolve_quota(row["quota_daily_cost_usd"]),
            None if monthly is None else float(monthly),
        )

    async def get_account_budget_amounts(self, user_id: str) -> tuple[Decimal, Decimal | None]:
        """The account quota in native ledger amounts, preserving exact precision."""
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(ACCOUNT_QUOTA_SOURCE_SQL, user_id)
        policy = get_accounting_policy()
        if row is None:
            return policy.from_usd(quota.DEFAULT_DAILY_QUOTA_USD), None
        daily = quota.native_limit(row, "quota_daily_cost_amount", "quota_daily_cost_usd")
        monthly = quota.native_limit(row, "quota_monthly_cost_amount", "quota_monthly_cost_usd")
        return (
            daily if daily is not None else policy.from_usd(quota.DEFAULT_DAILY_QUOTA_USD)
        ), monthly

    async def get_account_quota(self, user_id: str) -> Row | None:
        """The account's recorded quota, the one its next key takes; None when it has none.

        :data:`ACCOUNT_QUOTA_SOURCE_SQL`'s row, with ``has_key``: the
        ``account_quotas`` record, else the copy on the account's keys,
        revoked ones included. A request-path read (:data:`REQUEST_PATH_READS`).
        """
        async with self._request_connection() as conn:
            row = await conn.fetchrow(ACCOUNT_QUOTA_SOURCE_SQL, user_id)
        return dict(row) if row is not None else None

    async def get_project_spend(self, project_id: str) -> tuple[float, float]:
        """Read the project's current UTC daily and monthly spend."""
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT period, cost_usd FROM spend_counters "
                "WHERE scope_id = $1 AND period IN ("
                "  'd:' || to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD'), "
                "  'm:' || to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM'))",
                project_id,
            )
        today = month = 0.0
        for row in rows:
            if row["period"].startswith("d:"):
                today = float(row["cost_usd"])
            else:
                month = float(row["cost_usd"])
        return today, month

    async def get_project_spend_amount(self, project_id: str) -> tuple[Decimal, Decimal]:
        """:meth:`get_project_spend` in the native ledger amount, exact."""
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT period, COALESCE(cost_amount, cost_usd * $2::numeric) AS amount "
                "FROM spend_counters "
                "WHERE scope_id = $1 AND period IN ("
                "  'd:' || to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD'), "
                "  'm:' || to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM'))",
                project_id,
                get_accounting_policy().usd_to_currency_rate,
            )
        today = month = Decimal(0)
        for row in rows:
            if row["period"].startswith("d:"):
                today = money_decimal(row["amount"])
            else:
                month = money_decimal(row["amount"])
        return today, month

    @staticmethod
    def _project_row(row: Any) -> Row:
        record = dict(row)
        models = record.get("allowed_models")
        if isinstance(models, str):
            try:
                parsed = json.loads(models)
                record["allowed_models"] = parsed if isinstance(parsed, list) else []
            except (json.JSONDecodeError, TypeError):
                record["allowed_models"] = []
        return record

    async def update_key_settings(
        self, account_id: str, key_prefix: str, changes: dict[str, Any]
    ) -> tuple[Row, Row] | None:
        """Change the owner's settings on the account's unrevoked key *key_prefix*.

        *changes* maps columns of :data:`KEY_SETTINGS_COLUMNS` to their new
        values; a column it leaves out is unchanged, and None clears one.
        Returns the key's settings ``(before, after)``, or None when the account
        has no such key. The row lock keeps two concurrent changes from both
        reporting the same ``before``.

        Raises:
            ValueError: *changes* is empty or names another column.
        """
        allowed = KEY_SETTINGS_COLUMNS + KEY_SETTINGS_NATIVE_COLUMNS
        if not changes or set(changes) - set(allowed):
            raise ValueError(f"key settings must be a non-empty subset of {allowed}")
        columns = [c for c in allowed if c in changes]
        assignments = ", ".join(f"{c} = ${i}" for i, c in enumerate(columns, start=3))
        # A non-USD ledger reports the native budgets it keeps; a USD one keeps
        # the settings exactly as before.
        reported = (
            KEY_SETTINGS_COLUMNS
            if not get_accounting_policy().native
            else KEY_SETTINGS_COLUMNS + KEY_SETTINGS_NATIVE_COLUMNS
        )
        returned = ", ".join(reported)
        async with self._pool.acquire() as conn, conn.transaction():
            before = await conn.fetchrow(
                f"SELECT id, {returned} FROM api_keys "
                "WHERE account_id = $1 AND key_prefix = $2 AND status <> 'revoked' "
                "FOR UPDATE",
                account_id,
                key_prefix,
            )
            if before is None:
                return None
            after = await conn.fetchrow(
                f"UPDATE api_keys SET {assignments} WHERE account_id = $1 AND key_prefix = $2 "
                f"AND id = ${len(columns) + 3} RETURNING {returned}",
                account_id,
                key_prefix,
                *(changes[c] for c in columns),
                before["id"],
            )
        old = dict(before)
        del old["id"]
        return old, dict(after)

    async def delete_account_key(
        self, account_id: str, key_prefix: str, *, new_key_daily_quota_usd: Decimal
    ) -> AccountKeyDeleteResult:
        """Serialize self-service key removal with rotation and account quota changes."""
        async with self._pool.acquire() as conn, conn.transaction():
            await _lock_account_keys(conn, account_id)
            revoked = await conn.fetchrow(
                f"{_REVOKE_KEYS_SQL} AND account_id = $1 AND key_prefix = $2 AND status = 'active' "
                "RETURNING user_id",
                account_id,
                key_prefix,
            )
            if revoked is not None:
                # The application this key was for would ask for another one.
                disconnected = await disconnect_application(
                    conn, user_id=account_id, key_prefix=key_prefix
                )
                return AccountKeyDeleteResult(
                    "revoked", revoked["user_id"] or account_id, disconnected
                )

            status = await conn.fetchval(
                "SELECT status FROM api_keys WHERE account_id = $1 AND key_prefix = $2",
                account_id,
                key_prefix,
            )
            if status is None:
                return AccountKeyDeleteResult("not_found")
            if status != "revoked":
                return AccountKeyDeleteResult("invalid_status")

            # Without another live key, a revoked key can still be the only place
            # that has an administrator's limits: what ``account_quotas`` does
            # not record, the next key takes from it (ACCOUNT_QUOTA_SOURCE_SQL).
            # Separately, keep one row visible in the admin key view while a
            # restriction stands. Another revoked row suffices for that, but
            # does not replace the quota check.
            deleted = await conn.fetchrow(
                """
                DELETE FROM api_keys AS k
                WHERE k.account_id = $1 AND k.key_prefix = $2 AND k.status = 'revoked'
                  AND (
                    EXISTS (
                      SELECT 1 FROM api_keys AS other
                      WHERE other.user_id = k.user_id AND other.id <> k.id
                    )
                    OR NOT EXISTS (
                      SELECT 1 FROM account_key_terms AS t
                      WHERE t.user_id = k.user_id AND (t.suspended OR t.expires_at IS NOT NULL)
                    )
                  )
                  AND (
                    EXISTS (
                      SELECT 1 FROM api_keys AS live
                      WHERE live.user_id = k.user_id AND live.status <> 'revoked'
                    )
                    OR EXISTS (
                      SELECT 1 FROM account_quotas AS q
                      WHERE q.user_id = k.user_id AND q.quota_daily_cost_usd IS NOT NULL
                    )
                    OR (
                      (
                        k.quota_monthly_cost_usd IS NULL
                        OR EXISTS (SELECT 1 FROM account_quotas AS q WHERE q.user_id = k.user_id)
                      )
                      AND COALESCE(k.quota_daily_cost_usd, $4::numeric) >= $3::numeric
                    )
                  )
                RETURNING k.user_id
                """,
                account_id,
                key_prefix,
                new_key_daily_quota_usd,
                Decimal(str(quota.DEFAULT_DAILY_QUOTA_USD)),
            )
            if deleted is None:
                return AccountKeyDeleteResult("holds_account_limits")
            return AccountKeyDeleteResult("deleted", deleted["user_id"] or account_id)

    async def rotate_key(
        self,
        account_id: str,
        key_prefix: str | None,
        *,
        new_key_hash: str,
        new_key_prefix: str,
        api_key_encrypted: str | None,
    ) -> Row | None:
        """Give the account's active key *key_prefix* a new credential.

        The key stays the same key: its row, and so its id, name, limits,
        quota, expiry, notes, metadata and creation time, are kept, and only
        its secret changes (hash, prefix and ciphertext). Everything keyed by
        the id carries on: what the key spent counts against its budgets after
        the rotation as before, and its request history stays its own. The old
        secret stops authenticating with the commit.

        A new secret is a new credential, so the status and expiry
        ``update_key`` set for the account's keys bind it as they bind a new
        key (:func:`_account_key_expiry`): no key is rotated while the keys are
        suspended or once the soonest of their expiries has
        passed, and the rotated key keeps its expiry unless one of theirs comes
        sooner, which it then takes. A key made beside them before new keys
        kept to them does not keep a new secret past them.

        One transaction under the account lock. A *key_prefix* of None means the
        account's only active key, for clients written when an account held
        one. Which key that is gets decided under the lock, so a key created
        meanwhile is never rotated in its place. The key is found before the
        account's keys are read, so a prefix the account holds no active key
        under is answered as such, whatever its other keys are.

        Returns ``{"id", "created_at", "old_key_prefix"}``, or None when the
        account has no such active key.

        Raises:
            AmbiguousAPIKeyError: *key_prefix* is None and the account holds
                several active keys.
            AccountKeysSuspendedError: The account's keys are suspended.
            AccountKeysExpiredError: The soonest expiry set on the account's
                keys has passed.
        """
        async with self._pool.acquire() as conn, conn.transaction():
            await _lock_account_keys(conn, account_id)
            if key_prefix is None:
                live = await conn.fetch(
                    "SELECT key_prefix FROM api_keys "
                    "WHERE account_id = $1 AND status = 'active' LIMIT 2",
                    account_id,
                )
                if len(live) > 1:
                    raise AmbiguousAPIKeyError()
                if not live:
                    return None
                key_prefix = live[0]["key_prefix"]
            elif not await conn.fetchval(
                "SELECT EXISTS (SELECT 1 FROM api_keys "
                "WHERE account_id = $1 AND key_prefix = $2 AND status = 'active')",
                account_id,
                key_prefix,
            ):
                return None
            account_expiry = await _account_key_expiry(conn, account_id, None)
            row = await conn.fetchrow(
                "UPDATE api_keys SET key_hash = $3, key_prefix = $4, api_key_encrypted = $5, "
                "expires_at = LEAST(expires_at, $6::timestamptz) "
                "WHERE account_id = $1 AND key_prefix = $2 AND status = 'active' "
                "RETURNING id, created_at",
                account_id,
                key_prefix,
                new_key_hash,
                new_key_prefix,
                api_key_encrypted,
                account_expiry,
            )
        if row is None:
            return None
        return {"id": row["id"], "created_at": row["created_at"], "old_key_prefix": key_prefix}

    async def check_active_key_exists(self, user_id: str) -> bool:
        """Return True if *user_id* already has an active key."""
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT id FROM api_keys WHERE user_id = $1 AND status = 'active'",
                user_id,
            )
        return row is not None

    async def list_keys(
        self,
        *,
        status: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[int, list[Row]]:
        """Return ``(total_count, key_rows)`` with optional filters."""
        where_clauses: list[str] = []
        params: list[Any] = []

        if status:
            where_clauses.append(f"k.status = ${len(params) + 1}")
            params.append(status)

        where_sql = "WHERE " + " AND ".join(where_clauses) if where_clauses else ""
        params.append(limit)
        params.append(offset)

        async with self._pool.acquire() as conn:
            count_row = await conn.fetchrow(
                f"SELECT COUNT(*) as total FROM api_keys k {where_sql}",
                *params[: len(params) - 2],
            )
            total = count_row["total"] if count_row else 0

            rows = await conn.fetch(
                f"SELECT k.user_id, k.user_name, k.key_prefix, k.status, "
                f"k.quota_daily_cost_usd, k.quota_monthly_cost_usd, "
                "k.quota_daily_cost_amount, k.quota_monthly_cost_amount, k.accounting_currency, "
                f"k.created_at, k.last_used_at, k.expires_at, k.notes, "
                f"k.project_id, p.name AS project_name "
                f"FROM api_keys k LEFT JOIN projects p ON p.id = k.project_id {where_sql} "
                f"ORDER BY k.created_at DESC "
                f"LIMIT ${len(params) - 1} OFFSET ${len(params)}",
                *params,
            )

        return total, [dict(r) for r in rows]

    async def get_key_detail(self, user_id: str) -> Row | None:
        """Fetch the current key row for a given *user_id*.

        A user accumulates rows over time (revoke + re-create leaves the
        revoked row behind), so prefer the live key: active first, then
        suspended, then revoked, newest first within each status.

        ``account_keys_suspended`` and ``account_keys_expire_at`` are what the
        account's next key is held to (``account_key_terms``), also when every
        key is revoked.
        """
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT k.user_id, k.user_name, k.key_prefix, k.status, "
                "k.quota_daily_cost_usd, k.quota_monthly_cost_usd, "
                "k.quota_daily_cost_amount, k.quota_monthly_cost_amount, k.accounting_currency, "
                "k.created_at, k.last_used_at, k.expires_at, k.notes, k.metadata, "
                "COALESCE(t.suspended, FALSE) AS account_keys_suspended, "
                "t.expires_at AS account_keys_expire_at "
                "FROM api_keys k LEFT JOIN account_key_terms t ON t.user_id = k.user_id "
                "WHERE k.user_id = $1 "
                "ORDER BY CASE k.status WHEN 'active' THEN 0 WHEN 'suspended' THEN 1 ELSE 2 END, "
                "k.created_at DESC "
                "LIMIT 1",
                user_id,
            )
        if row is None:
            return None
        d = dict(row)
        # asyncpg returns jsonb as a raw string without a codec; callers
        # (e.g. APIKeyDetailResponse) expect a dict.
        val = d.get("metadata")
        if isinstance(val, str):
            try:
                parsed = json.loads(val)
                d["metadata"] = parsed if isinstance(parsed, dict) else None
            except (json.JSONDecodeError, TypeError):
                d["metadata"] = None
        return d

    async def update_key(
        self, user_id: str, *, require_existing: bool = False, **fields: Any
    ) -> None:
        """Dynamically update the columns of every unrevoked key *user_id* holds.

        An account-level write: an account may hold several keys, and the
        fields here (quota, status, expiry, notes) describe the account, so
        all of its live keys change together -- which is also what keeps the
        account quota identical on each of them (see :func:`_sync_account_quota`).
        The status and expiry also bind the keys the account gets later
        (:func:`_account_key_expiry`): none while its keys are suspended or
        once their expiry has passed, and none that outlives that expiry. They
        are recorded for the account (``account_key_terms``) in the same
        transaction, so revoking the keys does not lift them; written here
        again, they are lifted or changed for an account whose keys are all
        revoked too.

        Revoked rows are never touched: a user keeps old revoked rows after
        regenerating a key, and updating them would silently resurrect dead
        keys.

        ``metadata`` replaces each key's metadata except the application that
        created the key (:data:`~serving.storage.base.KEY_APPLICATION_METADATA_FIELDS`),
        which every key keeps as it was and no write here sets.
        """
        if not fields:
            return
        from .base import API_KEYS_MUTABLE_COLUMNS, KEY_APPLICATION_METADATA_FIELDS

        invalid = set(fields) - API_KEYS_MUTABLE_COLUMNS.keys()
        if invalid:
            raise ValueError(f"Invalid column(s) for api_keys: {invalid}")
        policy = get_accounting_policy()
        for legacy, native in (
            ("quota_daily_cost_usd", "quota_daily_cost_amount"),
            ("quota_monthly_cost_usd", "quota_monthly_cost_amount"),
        ):
            if legacy in fields and native not in fields:
                fields[native] = (
                    policy.from_usd(fields[legacy]) if fields[legacy] is not None else None
                )
        set_parts = []
        params: list[Any] = [user_id]
        for idx, (key, val) in enumerate(fields.items(), start=2):
            col = API_KEYS_MUTABLE_COLUMNS[key]
            if key == "metadata":
                set_parts.append(_keep_key_application(col, idx))
                if isinstance(val, dict):
                    # jsonb params must be JSON strings (no codec on this pool).
                    val = json.dumps(
                        {k: v for k, v in val.items() if k not in KEY_APPLICATION_METADATA_FIELDS}
                    )
                params.append(val)
                continue
            set_parts.append(f"{col} = ${idx}")
            params.append(val)
        if fields.get("status") == "revoked":
            set_parts.append("revoked_at = NOW()")
        sql = (
            f"UPDATE api_keys SET {', '.join(set_parts)} WHERE user_id = $1 AND status <> 'revoked'"
        )
        async with self._pool.acquire() as conn, conn.transaction():
            await _lock_account_keys(conn, user_id)
            if require_existing:
                await _require_admin_key_target(conn, user_id, fields)
            await conn.execute(sql, *params)
            await _set_account_key_terms(conn, user_id, fields)
            quota = {
                name: fields[name]
                for name in (
                    "quota_daily_cost_usd",
                    "quota_monthly_cost_usd",
                    "quota_daily_cost_amount",
                    "quota_monthly_cost_amount",
                )
                if name in fields
            }
            if quota:
                await _set_account_quota(conn, user_id, **quota)

    async def revoke_key(
        self, user_id: str, *, hard_delete: bool = False, require_existing: bool = False
    ) -> None:
        """Soft-revoke (status='revoked') or hard-delete every key of *user_id*.

        An administrator's act, and the one revoke that also lifts the
        suspension and expiry recorded for the account's keys.
        """
        async with self._pool.acquire() as conn, conn.transaction():
            await _lock_account_keys(conn, user_id)
            if require_existing:
                await _require_admin_key_target(conn, user_id)
            await _release_account_keys(conn, user_id)
            if hard_delete:
                await conn.execute("DELETE FROM api_keys WHERE user_id = $1", user_id)
                await conn.execute("DELETE FROM api_key_daily_cost WHERE user_id = $1", user_id)
            else:
                await conn.execute(
                    f"{_REVOKE_KEYS_SQL} AND user_id = $1",
                    user_id,
                )

    async def get_active_key_by_account(self, account_id: str) -> Row | None:
        """Fetch the newest active key of a self-registered user by account_id.

        The quota on it is the account's: every unrevoked key carries the same.
        """
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT k.id, k.key_prefix, k.created_at, k.last_used_at, k.status, "
                "k.quota_daily_cost_usd, k.quota_daily_cost_amount, k.accounting_currency, "
                "k.project_id, p.name AS project_name "
                "FROM api_keys k LEFT JOIN projects p ON p.id = k.project_id "
                "WHERE k.account_id = $1 AND k.status = 'active' "
                "ORDER BY k.created_at DESC, k.id DESC LIMIT 1",
                account_id,
            )
        return dict(row) if row else None

    # -- auth sessions -------------------------------------------------------

    async def create_session(
        self,
        *,
        session_id: str,
        user_id: str,
        sid: str,
        expires_at: datetime,
        password_hash: str | None = None,
    ) -> bool:
        """Insert a new auth session; see the base class.

        For a password sign-in the account's row is locked first, as a reset
        link, a password change and the operator's reset command lock it to
        write a password, and read again under the lock, never from a cache:
        of a sign-in and such a write, either the session is stored first and
        the write's revocation ends it, or the write commits first and the
        sign-in finds a hash other than the one it checked. Only the password,
        the status and single sign-on are compared, so another write to the
        account in between (its name, its last sign-in) refuses nothing.
        """
        async with self._pool.acquire() as conn, conn.transaction():
            if password_hash is not None:
                owner = await conn.fetchrow(
                    "SELECT status, password_hash FROM users WHERE id = $1 FOR UPDATE", user_id
                )
                if (
                    owner is None
                    or owner["status"] != "active"
                    or owner["password_hash"] != password_hash
                    or await signs_in_through_sso_only(conn, user_id)
                ):
                    return False
            await conn.execute(INSERT_SESSION_SQL, session_id, user_id, sid, expires_at)
        return True

    async def session_is_live(self, user_id: str, sid: str) -> bool:
        """Whether *user_id*'s session *sid* exists, unrevoked and unexpired.

        One probe of ``idx_auth_sessions_user_sid`` (user_id, sid), however
        many sessions the account holds.
        """
        async with self._request_connection() as conn:
            return bool(
                await conn.fetchval(
                    "SELECT EXISTS (SELECT 1 FROM auth_sessions "
                    "WHERE user_id = $1 AND expires_at > NOW() AND sid = $2 "
                    "AND revoked IS NOT TRUE)",
                    user_id,
                    sid,
                )
            )

    async def touch_session(self, session_id: str) -> None:
        """Set ``last_used_at = NOW()`` on the session."""
        async with self._pool.acquire() as conn:
            await conn.execute(
                "UPDATE auth_sessions SET last_used_at = NOW() WHERE id = $1", session_id
            )

    async def revoke_session(self, session_id: str) -> str | None:
        """Set ``revoked = TRUE`` on the session; return its account, or None if none."""
        async with self._pool.acquire() as conn:
            return await conn.fetchval(
                "UPDATE auth_sessions SET revoked = TRUE WHERE id = $1 RETURNING user_id",
                session_id,
            )

    async def delete_user_sessions(self, user_id: str) -> None:
        """Delete all sessions for a user."""
        async with self._pool.acquire() as conn:
            await conn.execute("DELETE FROM auth_sessions WHERE user_id = $1", user_id)

    async def revoke_user_sessions(self, user_id: str, *, except_sid: str | None = None) -> int:
        """Revoke every live session of *user_id* but the one whose sid is *except_sid*.

        The rows stay, so a browser that listed the account shows it signed
        out rather than forgetting it.
        """
        async with self._pool.acquire() as conn:
            result = await conn.execute(
                "UPDATE auth_sessions SET revoked = TRUE "
                "WHERE user_id = $1 AND revoked IS NOT TRUE AND sid IS DISTINCT FROM $2::text",
                user_id,
                except_sid,
            )
        return _parse_command_tag_count(result)

    async def revoke_session_by_sid(self, user_id: str, sid: str) -> bool:
        """Revoke *user_id*'s session *sid*, found through the account's sessions."""
        async with self._pool.acquire() as conn:
            result = await conn.execute(
                "UPDATE auth_sessions SET revoked = TRUE "
                "WHERE user_id = $1 AND sid = $2 AND revoked IS NOT TRUE",
                user_id,
                sid,
            )
        return _parse_command_tag_count(result) > 0

    # -- browser sessions ----------------------------------------------------

    async def create_browser_session(
        self, *, browser_session_id: str, secret_hash: str, expires_at: datetime
    ) -> None:
        """Insert a browser session with no accounts yet."""
        async with self._pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO browser_sessions (id, secret_hash, expires_at) VALUES ($1, $2, $3)",
                browser_session_id,
                secret_hash,
                expires_at,
            )

    async def get_browser_session(self, secret_hash: str) -> Row | None:
        """Fetch a browser session by the hash of its cookie."""
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT id, active_user_id, expires_at, revoked "
                "FROM browser_sessions WHERE secret_hash = $1",
                secret_hash,
            )
        return dict(row) if row else None

    async def rotate_browser_session(
        self,
        browser_session_id: str,
        *,
        current_secret_hash: str,
        new_secret_hash: str,
        expires_at: datetime | None = None,
    ) -> bool:
        """Replace the cookie hash if it is still *current_secret_hash*."""
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "UPDATE browser_sessions SET secret_hash = $1, last_used_at = NOW(), "
                "expires_at = GREATEST(expires_at, COALESCE($2, expires_at)) "
                "WHERE id = $3 AND secret_hash = $4 AND NOT revoked RETURNING id",
                new_secret_hash,
                expires_at,
                browser_session_id,
                current_secret_hash,
            )
        return row is not None

    async def list_browser_session_accounts(self, browser_session_id: str) -> list[Row]:
        """Return the accounts signed in to a browser, oldest first."""
        identity = _JOINED_USER_IDENTITY
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT a.user_id, a.auth_session_id, a.added_at, "
                "s.sid, s.expires_at AS session_expires_at, s.revoked AS session_revoked, "
                f"{identity}, u.user_name, u.role, "
                "u.status, u.email_verified, u.password_hash IS NOT NULL AS has_password, "
                "u.created_at, u.last_login_at "
                "FROM browser_session_accounts a "
                "LEFT JOIN auth_sessions s ON s.id = a.auth_session_id "
                "LEFT JOIN users u ON u.id = a.user_id "
                "WHERE a.browser_session_id = $1 ORDER BY a.added_at, a.user_id",
                browser_session_id,
            )
        return [dict(row) for row in rows]

    async def attach_browser_session_account(
        self, browser_session_id: str, *, user_id: str, auth_session_id: str
    ) -> bool:
        """Make *auth_session_id* the browser's session for *user_id*, and its active account.

        A session the browser already held for the same account is revoked:
        signing in again replaces it, and nothing can reach the old one.
        Returns False, changing nothing, when the browser session has been
        retired; the browser row lock orders this against a sign-out that
        retires it.
        """
        async with self._pool.acquire() as conn, conn.transaction():
            revoked = await conn.fetchval(
                "SELECT revoked FROM browser_sessions WHERE id = $1 FOR UPDATE",
                browser_session_id,
            )
            if revoked is None or revoked:
                return False
            await self._attach_locked(
                conn, browser_session_id, user_id=user_id, auth_session_id=auth_session_id
            )
        return True

    async def sign_in_to_browser_session(
        self,
        browser_session_id: str,
        *,
        user_id: str,
        auth_session_id: str,
        current_secret_hash: str,
        new_secret_hash: str,
        expires_at: datetime,
    ) -> BrowserSignIn:
        """Attach a sign-in and replace the cookie hash, only while it is *current_secret_hash*.

        One transaction under the browser row lock, which a refresh's rotation,
        a sign-out and another sign-in take too: whichever comes first, the
        others see what it did. So a refresh that rotated the cookie first
        leaves this sign-in nothing to attach to, and one that comes after
        finds the hash this sign-in set, not the value it presented.
        """
        async with self._pool.acquire() as conn, conn.transaction():
            row = await conn.fetchrow(
                "SELECT revoked, secret_hash FROM browser_sessions WHERE id = $1 FOR UPDATE",
                browser_session_id,
            )
            if row is None or row["revoked"]:
                return "retired"
            if row["secret_hash"] != current_secret_hash:
                return "changed"
            await self._attach_locked(
                conn, browser_session_id, user_id=user_id, auth_session_id=auth_session_id
            )
            await conn.execute(
                "UPDATE browser_sessions SET secret_hash = $1, "
                "expires_at = GREATEST(expires_at, $2) WHERE id = $3",
                new_secret_hash,
                expires_at,
                browser_session_id,
            )
        return "signed_in"

    @staticmethod
    async def _attach_locked(
        conn: Any, browser_session_id: str, *, user_id: str, auth_session_id: str
    ) -> None:
        """Attach the session and make its account active; the caller holds the browser row."""
        previous = await conn.fetchval(
            "SELECT auth_session_id FROM browser_session_accounts "
            "WHERE browser_session_id = $1 AND user_id = $2 FOR UPDATE",
            browser_session_id,
            user_id,
        )
        await conn.execute(
            "INSERT INTO browser_session_accounts (browser_session_id, user_id, auth_session_id) "
            "VALUES ($1, $2, $3) ON CONFLICT (browser_session_id, user_id) "
            "DO UPDATE SET auth_session_id = EXCLUDED.auth_session_id",
            browser_session_id,
            user_id,
            auth_session_id,
        )
        if previous is not None and previous != auth_session_id:
            await conn.execute("UPDATE auth_sessions SET revoked = TRUE WHERE id = $1", previous)
        await conn.execute(
            "UPDATE browser_sessions SET active_user_id = $1, last_used_at = NOW() WHERE id = $2",
            user_id,
            browser_session_id,
        )

    async def set_browser_session_active(
        self, browser_session_id: str, user_id: str | None
    ) -> None:
        """Choose the browser's active account, or none."""
        async with self._pool.acquire() as conn:
            await conn.execute(
                "UPDATE browser_sessions SET active_user_id = $1, last_used_at = NOW() "
                "WHERE id = $2",
                user_id,
                browser_session_id,
            )

    async def detach_browser_session_account(self, browser_session_id: str, user_id: str) -> int:
        """Sign *user_id* out of one browser; return how many accounts remain there.

        A browser left with no account is retired in the same transaction,
        under the browser row lock a sign-in also takes, so a sign-in racing
        it either lands before (and the browser is kept) or finds it retired.
        """
        async with self._pool.acquire() as conn, conn.transaction():
            await conn.execute(
                "SELECT 1 FROM browser_sessions WHERE id = $1 FOR UPDATE", browser_session_id
            )
            auth_session_id = await conn.fetchval(
                "DELETE FROM browser_session_accounts "
                "WHERE browser_session_id = $1 AND user_id = $2 RETURNING auth_session_id",
                browser_session_id,
                user_id,
            )
            if auth_session_id is not None:
                await conn.execute(
                    "UPDATE auth_sessions SET revoked = TRUE WHERE id = $1", auth_session_id
                )
            await conn.execute(
                "UPDATE browser_sessions SET active_user_id = NULL "
                "WHERE id = $1 AND active_user_id = $2",
                browser_session_id,
                user_id,
            )
            remaining = int(
                await conn.fetchval(
                    "SELECT COUNT(*) FROM browser_session_accounts WHERE browser_session_id = $1",
                    browser_session_id,
                )
                or 0
            )
            if remaining == 0:
                await conn.execute(
                    "UPDATE browser_sessions SET revoked = TRUE, active_user_id = NULL "
                    "WHERE id = $1",
                    browser_session_id,
                )
        return remaining

    async def revoke_browser_session(self, browser_session_id: str) -> list[str]:
        """Sign every account out of one browser and retire its cookie.

        Returns the accounts whose sessions were revoked.
        """
        async with self._pool.acquire() as conn, conn.transaction():
            # Same lock as attach: a racing sign-in starts a fresh browser.
            await conn.execute(
                "SELECT 1 FROM browser_sessions WHERE id = $1 FOR UPDATE", browser_session_id
            )
            revoked = await conn.fetch(
                "UPDATE auth_sessions SET revoked = TRUE WHERE id IN ("
                "SELECT auth_session_id FROM browser_session_accounts "
                "WHERE browser_session_id = $1) RETURNING user_id",
                browser_session_id,
            )
            await conn.execute(
                "DELETE FROM browser_session_accounts WHERE browser_session_id = $1",
                browser_session_id,
            )
            await conn.execute(
                "UPDATE browser_sessions SET revoked = TRUE, active_user_id = NULL WHERE id = $1",
                browser_session_id,
            )
        return sorted({row["user_id"] for row in revoked})

    # -- login events --------------------------------------------------------

    async def record_login_event(
        self,
        *,
        email: str,
        outcome: str,
        failure_reason: str | None,
        user_id: str | None,
        ip: str | None,
        user_agent: str | None,
    ) -> None:
        """Insert one ``login_events`` row."""
        async with self._pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO login_events
                    (user_id, email, outcome, failure_reason, ip, user_agent)
                VALUES ($1, $2, $3, $4, $5, $6)
                """,
                user_id,
                email,
                outcome,
                failure_reason,
                ip,
                user_agent,
            )

    async def purge_login_events_older_than(self, days: int) -> int:
        """Delete rows older than ``days`` days. Returns the deleted count."""
        async with self._pool.acquire() as conn:
            status = await conn.execute(
                "DELETE FROM login_events "
                "WHERE created_at < NOW() - ($1::int || ' days')::interval",
                days,
            )
        return _parse_command_tag_count(status)

    async def purge_login_events_for_user(self, user_id: str) -> int:
        """Delete all rows for ``user_id``. Returns the deleted count."""
        async with self._pool.acquire() as conn:
            status = await conn.execute("DELETE FROM login_events WHERE user_id = $1", user_id)
        return _parse_command_tag_count(status)

    async def _link_match(self, conn: Any, table: str) -> str:
        """The condition that finds a link in *table* by the hash of its token ($1).

        :data:`_LINK_TOKEN_MATCHES` while the table may still hold a row an
        earlier release stored by its token, :data:`_LINK_TOKEN_IS` once it
        holds none. The answer is asked again after
        :data:`_LEGACY_LINK_RECHECK_SECONDS`, so a row a process of that
        release writes during a rolling deploy is found within that time.
        """
        now = time.monotonic()
        checked = self._legacy_link_rows.get(table)
        if checked is None or now - checked[0] >= _LEGACY_LINK_RECHECK_SECONDS:
            legacy = bool(await conn.fetchval(_LEGACY_LINK_ROWS.format(table=table)))
            self._legacy_link_rows[table] = (now, legacy)
        else:
            legacy = checked[1]
        return _LINK_TOKEN_MATCHES if legacy else _LINK_TOKEN_IS

    # -- email verification tokens -------------------------------------------

    async def create_verification_token(
        self,
        *,
        token_hash: str,
        user_id: str,
        expires_at: datetime,
        pending_email: str | None = None,
    ) -> None:
        """Insert a new email verification link, by the hash of its token."""
        _require_link_token_hash(token_hash)
        async with self._pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO email_verification_tokens "
                "(token, user_id, expires_at, pending_email) VALUES ($1, $2, $3, $4)",
                token_hash,
                user_id,
                expires_at,
                pending_email,
            )
            # Every request the mail limiter lets through mints a link, so dead
            # ones are swept here, as identity codes are, rather than by a
            # scheduled job. For a week they still answer "expired" or
            # "already verified" rather than "invalid".
            await conn.execute(
                "DELETE FROM email_verification_tokens WHERE expires_at < NOW() - INTERVAL '7 days'"
            )

    async def get_verification_token(self, token_hash: str) -> Row | None:
        """Fetch the verification link whose token hashes to *token_hash*."""
        async with self._pool.acquire() as conn:
            match = await self._link_match(conn, "email_verification_tokens")
            row = await conn.fetchrow(
                "SELECT user_id, created_at, expires_at, used_at, pending_email "
                f"FROM email_verification_tokens WHERE {match}",
                token_hash,
            )
        return dict(row) if row else None

    async def mark_verification_used(self, token_hash: str) -> None:
        """Set ``used_at = NOW()`` on the link whose token hashes to *token_hash*."""
        async with self._pool.acquire() as conn:
            match = await self._link_match(conn, "email_verification_tokens")
            await conn.execute(
                f"UPDATE email_verification_tokens SET used_at = NOW() WHERE {match}",
                token_hash,
            )

    async def mark_user_email_verified(self, user_id: str) -> None:
        """Set ``email_verified = TRUE`` on the user."""
        async with self._pool.acquire() as conn:
            await conn.execute("UPDATE users SET email_verified = TRUE WHERE id = $1", user_id)

    async def delete_user_verification_tokens(self, user_id: str) -> None:
        """Delete all verification tokens for a user."""
        async with self._pool.acquire() as conn:
            await conn.execute("DELETE FROM email_verification_tokens WHERE user_id = $1", user_id)

    # -- password reset tokens -----------------------------------------------

    async def create_reset_token(
        self,
        *,
        token_hash: str,
        user_id: str,
        expires_at: datetime,
    ) -> None:
        """Insert a new password reset link, by the hash of its token."""
        _require_link_token_hash(token_hash)
        async with self._pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO password_reset_tokens (token, user_id, expires_at) "
                "VALUES ($1, $2, $3)",
                token_hash,
                user_id,
                expires_at,
            )
            # Swept as verification links are (create_verification_token).
            await conn.execute(
                "DELETE FROM password_reset_tokens WHERE expires_at < NOW() - INTERVAL '7 days'"
            )

    async def get_reset_token(self, token_hash: str) -> Row | None:
        """Fetch the reset link whose token hashes to *token_hash*."""
        async with self._pool.acquire() as conn:
            match = await self._link_match(conn, "password_reset_tokens")
            row = await conn.fetchrow(
                "SELECT user_id, created_at, expires_at, used_at "
                f"FROM password_reset_tokens WHERE {match}",
                token_hash,
            )
        return dict(row) if row else None

    async def delete_user_reset_tokens(self, user_id: str) -> None:
        """Delete all reset tokens for a user."""
        async with self._pool.acquire() as conn:
            await conn.execute("DELETE FROM password_reset_tokens WHERE user_id = $1", user_id)

    async def redeem_reset_token(
        self, token_hash: str, *, password_hash: str, unopened: bool = False
    ) -> ResetRedemption:
        """Spend the reset link whose token hashes to *token_hash*; see the base class.

        The account row is locked before any link is read under a lock, as the
        account deletions lock it before deleting its links and sessions, so
        one account's redemptions take turns in that order and cannot deadlock
        with each other or with a deletion. The link is then read again under
        the lock: a redemption that waited finds it gone, spent with every
        sibling by the one that went first.
        """
        async with self._pool.acquire() as conn, conn.transaction():
            match = await self._link_match(conn, "password_reset_tokens")
            owner = await conn.fetchval(
                f"SELECT user_id FROM password_reset_tokens WHERE {match}",
                token_hash,
            )
            if owner is None:
                return ResetRedemption("invalid")
            if await conn.fetchval("SELECT id FROM users WHERE id = $1 FOR UPDATE", owner) is None:
                return ResetRedemption("invalid")
            if unopened and not await conn.fetchval(
                f"SELECT {_UNOPENED_SQL} FROM users u WHERE u.id = $1", owner
            ):
                return ResetRedemption("invalid")
            link = await conn.fetchrow(
                "SELECT used_at, expires_at < NOW() AS expired FROM password_reset_tokens "
                f"WHERE {match} AND user_id = $2 FOR UPDATE",
                token_hash,
                owner,
            )
            if link is None:
                return ResetRedemption("invalid")
            if link["used_at"] is not None:
                return ResetRedemption("used")
            if link["expired"]:
                return ResetRedemption("expired")
            if await signs_in_through_sso_only(conn, owner):
                # Decided here, under the lock on the account that the link
                # that makes a member takes too.
                return ResetRedemption("sso_only")
            await conn.execute(
                "UPDATE users SET password_hash = $2 WHERE id = $1", owner, password_hash
            )
            await conn.execute("DELETE FROM password_reset_tokens WHERE user_id = $1", owner)
            await conn.execute("DELETE FROM auth_sessions WHERE user_id = $1", owner)
        return ResetRedemption("reset", owner)

    async def set_user_password(
        self, user_id: str, password_hash: str, *, replacing: str | None = None
    ) -> bool:
        """Give an account a password, unless it signs in through single sign-on only.

        Decided under the lock on the account's row, which the event that makes
        a member waits for: of a join and this write at the same time, the join
        ends with no password on the account whichever comes first. False, with
        nothing written, for a member of an organization that is not a platform
        administrator, and for an account that does not exist.

        *replacing* is compared under the same lock, which a reset link takes
        to write its password: of a change that checked the old password and a
        reset at the same time, the one that comes second finds the password
        replaced (see the base class).
        """
        async with self._pool.acquire() as conn, conn.transaction():
            account = await conn.fetchrow(
                "SELECT password_hash FROM users WHERE id = $1 FOR UPDATE", user_id
            )
            if account is None:
                return False
            if await signs_in_through_sso_only(conn, user_id):
                return False
            if replacing is not None and account["password_hash"] != replacing:
                raise PasswordChangedError
            await conn.execute(
                "UPDATE users SET password_hash = $2 WHERE id = $1", user_id, password_hash
            )
        return True

    # -- identity authorization codes ----------------------------------------

    async def create_identity_auth_code(
        self,
        *,
        code_hash: str,
        user_id: str,
        client_id: str,
        redirect_uri: str,
        code_challenge: str,
        expires_at: datetime,
        scope: str | None = None,
    ) -> None:
        """Insert a one-time cross-service authorization code."""
        async with self._pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO identity_auth_codes "
                "(code_hash, user_id, client_id, redirect_uri, code_challenge, expires_at, scope) "
                "VALUES ($1, $2, $3, $4, $5, $6, $7)",
                code_hash,
                user_id,
                client_id,
                redirect_uri,
                code_challenge,
                expires_at,
                scope,
            )
            # Codes live 60 seconds and are written once per sign-in, so the
            # table would grow forever for no reason. Sweeping here keeps it
            # bounded without a scheduled job to own and monitor.
            await conn.execute(
                "DELETE FROM identity_auth_codes WHERE expires_at < NOW() - INTERVAL '1 hour'"
            )

    async def consume_identity_auth_code(self, code_hash: str) -> Row | None:
        """Atomically claim an unused, unexpired authorization code."""
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "UPDATE identity_auth_codes SET used_at = NOW() "
                "WHERE code_hash = $1 AND used_at IS NULL AND expires_at > NOW() "
                "RETURNING user_id, client_id, redirect_uri, code_challenge, scope",
                code_hash,
            )
        return dict(row) if row else None

    # -- API key authorization codes -----------------------------------------

    async def create_api_key_authorization_code(
        self,
        *,
        code_hash: str,
        user_id: str,
        callback_url: str,
        code_challenge: str,
        expires_at: datetime,
    ) -> None:
        """Insert a one-time code a user approved for an application."""
        async with self._pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO api_key_authorization_codes "
                "(code_hash, user_id, callback_url, code_challenge, expires_at) "
                "VALUES ($1, $2, $3, $4, $5)",
                code_hash,
                user_id,
                callback_url,
                code_challenge,
                expires_at,
            )
            # Codes live minutes and are written once per approval, so the
            # sweep rides on issuance, as for identity codes, rather than on a
            # scheduled job.
            await conn.execute(
                "DELETE FROM api_key_authorization_codes "
                "WHERE expires_at < NOW() - INTERVAL '1 hour'"
            )

    async def consume_api_key_authorization_code(self, code_hash: str) -> Row | None:
        """Atomically claim an unused, unexpired API key authorization code."""
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "UPDATE api_key_authorization_codes SET consumed_at = NOW() "
                "WHERE code_hash = $1 AND consumed_at IS NULL AND expires_at > NOW() "
                "RETURNING user_id, callback_url, code_challenge",
                code_hash,
            )
        return dict(row) if row else None

    # -- application accounts ------------------------------------------------

    async def application_account_user(self, *, application: str, handle_hash: str) -> str | None:
        """Return the account bound to *application*'s handle, or ``None`` before one is made."""
        async with self._pool.acquire() as conn:
            return await conn.fetchval(
                _APPLICATION_ACCOUNT_SQL,
                application,
                handle_hash,
            )

    async def create_application_account(
        self,
        *,
        application: str,
        handle_hash: str,
        user_id: str,
        login_name: str,
        user_name: str,
        per_hour: int,
    ) -> tuple[str, bool]:
        """Make the account *application*'s handle stands for, unless one is bound already."""
        from serving.storage.project_backfill import ensure_default_project

        async with self._pool.acquire() as conn, conn.transaction():
            await lock_application_accounts(conn, application)
            bound = await conn.fetchval(
                _APPLICATION_ACCOUNT_SQL,
                application,
                handle_hash,
            )
            if bound is not None:
                return bound, False
            made = await conn.fetchval(
                "SELECT COUNT(*) FROM application_accounts "
                "WHERE application = $1 AND created_at > NOW() - INTERVAL '1 hour'",
                application,
            )
            if made >= per_hour:
                raise ApplicationAccountLimitReachedError(per_hour)
            await conn.execute(
                "INSERT INTO users (id, email, password_hash, user_name, email_verified, "
                "status, login_name, is_service_account, signup_consent) "
                "VALUES ($1, NULL, NULL, $2, FALSE, 'active', $3, FALSE, 'none')",
                user_id,
                user_name,
                login_name.lower(),
            )
            await ensure_default_project(conn, user_id=user_id)
            await conn.execute(
                "INSERT INTO application_accounts (application, handle_hash, user_id) "
                "VALUES ($1, $2, $3)",
                application,
                handle_hash,
                user_id,
            )
        return user_id, True

    async def unopened_application_account(
        self, *, application: str, handle_hash: str
    ) -> str | None:
        """The account made for *application*'s handle, while nobody signs in to it."""
        async with self._pool.acquire() as conn:
            return await conn.fetchval(
                "SELECT u.id FROM application_accounts a JOIN users u ON u.id = a.user_id "
                "WHERE a.application = $1 AND a.handle_hash = $2 "
                f"AND {_UNOPENED_SQL} "
                "AND NOT EXISTS (SELECT 1 FROM application_account_links l "
                "WHERE l.application = a.application AND l.handle_hash = a.handle_hash)",
                application,
                handle_hash,
            )

    async def link_application_account(
        self, *, application: str, handle_hash: str, user_id: str
    ) -> str | None:
        """Bind *application*'s handle to an account its owner linked."""
        async with self._pool.acquire() as conn, conn.transaction():
            await lock_application_accounts(conn, application)
            before = await conn.fetchval(_APPLICATION_ACCOUNT_SQL, application, handle_hash)
            # One handle an account: also when it was made for another one.
            await retire_made_account(
                conn, application=application, user_id=user_id, keep_handle=handle_hash
            )
            await conn.execute(
                "DELETE FROM application_account_links "
                "WHERE application = $1 AND (handle_hash = $2 OR user_id = $3)",
                application,
                handle_hash,
                user_id,
            )
            await conn.execute(
                "INSERT INTO application_account_links (application, handle_hash, user_id) "
                "VALUES ($1, $2, $3)",
                application,
                handle_hash,
                user_id,
            )
        return before

    async def unlink_application_account(self, *, application: str, handle_hash: str) -> None:
        """Forget the account an owner linked to *application*'s handle, if any."""
        async with self._pool.acquire() as conn:
            await conn.execute(
                "DELETE FROM application_account_links WHERE application = $1 AND handle_hash = $2",
                application,
                handle_hash,
            )

    async def revoke_older_application_keys(
        self, *, user_id: str, application: str, newer_than: int, oldest: int = 0
    ) -> int:
        """Revoke the account's active keys for *application* older than key *newer_than*, back to key *oldest*."""
        async with self._pool.acquire() as conn, conn.transaction():
            await _lock_account_keys(conn, user_id)
            revoked = await conn.execute(
                "UPDATE api_keys SET status = 'revoked', revoked_at = NOW() "
                "WHERE user_id = $1 AND status = 'active' AND id < $3 AND id >= $4 "
                "AND metadata->>'created_by' = 'api_key_authorization' "
                "AND metadata->>'callback_host' = $2",
                user_id,
                application,
                newer_than,
                oldest,
            )
        return _parse_command_tag_count(revoked)

    # -- inference grants ----------------------------------------------------

    async def get_quota_context_for_user(self, user_id: str) -> list[Row]:
        """Return the account's quota row: one row when it holds a live key, else none.

        An account may hold several active keys, all carrying the account's
        quota (see :func:`_sync_account_quota`), so any one of them answers;
        the oldest is taken so repeated lookups read the same row.
        """
        rate = get_accounting_policy().usd_to_currency_rate
        async with self._request_connection() as conn:
            rows = await conn.fetch(_QUOTA_CONTEXT_FOR_USER_SQL, user_id, rate)
        return [tighten_identity(_coerce_user_row(row)) for row in rows]

    async def upsert_agent_grant(
        self,
        *,
        grant_id: str,
        user_id: str,
        external_job_id: str,
        external_attempt_id: str,
        allowed_models: list[str],
        expires_at: datetime,
    ) -> Row:
        """Create a grant, or return the existing one for this attempt."""
        async with self._pool.acquire() as conn:
            # DO NOTHING rather than DO UPDATE: a retry must not be able to
            # extend or re-scope a grant that already exists. The first mint
            # for an attempt is the one that counts; renewal is its own,
            # separately authorized call.
            row = await conn.fetchrow(
                "INSERT INTO agent_grants "
                "(grant_id, user_id, external_job_id, external_attempt_id, "
                " allowed_models, expires_at) "
                "VALUES ($1, $2, $3, $4, $5::jsonb, $6) "
                "ON CONFLICT (external_job_id, external_attempt_id) DO NOTHING "
                "RETURNING grant_id, user_id, external_job_id, external_attempt_id, "
                "          allowed_models, created_at, expires_at, revoked_at",
                grant_id,
                user_id,
                external_job_id,
                external_attempt_id,
                json.dumps(list(allowed_models)),
                expires_at,
            )
            if row is None:
                row = await conn.fetchrow(
                    "SELECT grant_id, user_id, external_job_id, external_attempt_id, "
                    "       allowed_models, created_at, expires_at, revoked_at "
                    "FROM agent_grants WHERE external_job_id = $1 AND external_attempt_id = $2",
                    external_job_id,
                    external_attempt_id,
                )
        if row is None:
            # The insert conflicted, so a row for this attempt exists — unless
            # the table lost its unique index, in which case DO NOTHING fired
            # for some other reason. Say that, rather than failing later on a
            # None nobody expected.
            raise RuntimeError(
                "agent_grants upsert matched no row for "
                f"({external_job_id}, {external_attempt_id}); is the unique index present?"
            )
        return _decode_grant(row)

    async def get_agent_grant(self, grant_id: str) -> Row | None:
        """Fetch a grant row by id, live or not."""
        async with self._request_connection() as conn:
            row = await conn.fetchrow(
                "SELECT grant_id, user_id, external_job_id, external_attempt_id, "
                "       allowed_models, created_at, expires_at, revoked_at "
                "FROM agent_grants WHERE grant_id = $1",
                grant_id,
            )
        return _decode_grant(row) if row else None

    async def renew_agent_grant(self, grant_id: str, *, expires_at: datetime) -> Row | None:
        """Extend a live grant's expiry, never shortening it, and return the row."""
        async with self._pool.acquire() as conn:
            # Liveness is in the WHERE clause, not a prior read: a grant that
            # is revoked or lapsed between check and write must not be renewed.
            row = await conn.fetchrow(
                "UPDATE agent_grants SET expires_at = GREATEST(expires_at, $2) "
                "WHERE grant_id = $1 AND revoked_at IS NULL AND expires_at > NOW() "
                "RETURNING grant_id, user_id, external_job_id, external_attempt_id, "
                "          allowed_models, created_at, expires_at, revoked_at",
                grant_id,
                expires_at,
            )
        return _decode_grant(row) if row else None

    async def revoke_agent_grant(self, grant_id: str) -> bool:
        """Mark a grant revoked. Returns whether this call did the revoking."""
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "UPDATE agent_grants SET revoked_at = NOW() "
                "WHERE grant_id = $1 AND revoked_at IS NULL "
                "RETURNING grant_id",
                grant_id,
            )
        return row is not None

    # -- admin audit log -----------------------------------------------------

    async def log_admin_action(
        self,
        *,
        action: str,
        details: dict[str, Any] | None = None,
        success: bool = True,
        actor: AuditActor | None = None,
        target: AuditTarget | None = None,
        organization_id: str | None = None,
    ) -> None:
        """Insert a row into admin_audit_log, attributed to *actor* and *target*."""
        columns = audit_columns(actor=actor, target=target, organization_id=organization_id)
        async with self._pool.acquire() as conn:
            await insert_audit_row(
                conn, columns=columns, action=action, details=details, success=success
            )

    async def list_audit_log(
        self,
        *,
        action: str | None = None,
        target_user_id: str | None = None,
        organization_id: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[int, list[Row]]:
        """Return ``(total_count, audit_rows)`` with optional filters."""
        where_clauses: list[str] = []
        params: list[Any] = []

        if action:
            where_clauses.append(f"action = ${len(params) + 1}")
            params.append(action)
        if target_user_id:
            where_clauses.append(f"target_user_id = ${len(params) + 1}")
            params.append(target_user_id)
        if organization_id:
            where_clauses.append(f"organization_id = ${len(params) + 1}")
            params.append(organization_id)

        where_sql = "WHERE " + " AND ".join(where_clauses) if where_clauses else ""
        params.append(limit)
        params.append(offset)

        async with self._pool.acquire() as conn:
            count_row = await conn.fetchrow(
                f"SELECT COUNT(*) as total FROM admin_audit_log {where_sql}",
                *params[: len(params) - 2],
            )
            total = count_row["total"] if count_row else 0

            rows = await conn.fetch(
                f"SELECT {AUDIT_SELECT_COLUMNS} FROM admin_audit_log "
                f"{where_sql} ORDER BY timestamp DESC "
                f"LIMIT ${len(params) - 1} OFFSET ${len(params)}",
                *params,
            )

        return total, [dict(r) for r in rows]

    async def list_audit_actions(self) -> list[str]:
        """Return every distinct recorded ``action``, sorted (uses idx_admin_audit_action)."""
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT DISTINCT action FROM admin_audit_log WHERE action IS NOT NULL ORDER BY action"
            )
        return [r["action"] for r in rows]

    # -- user preferences ----------------------------------------------------

    async def get_user_preferences(self, user_id: str) -> dict[str, Any]:
        """Return the preferences JSONB column for *user_id*, parsed as dict.

        An oversized document (see ``_PREFERENCES_READ_MAX_BYTES``) reads as its
        request entries. The CASE tries the stored size first, which costs no
        read of the value, and measures the JSON text only of a document that
        passes it.
        """
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT CASE "
                f"WHEN pg_column_size(preferences) > $2 THEN {_USER_ROW_PREFERENCES} "
                f"WHEN octet_length(preferences::text) > $2 THEN {_USER_ROW_PREFERENCES} "
                "ELSE preferences END AS preferences FROM users WHERE id = $1",
                user_id,
                _PREFERENCES_READ_MAX_BYTES,
            )
        coerced = _coerce_user_row(row)
        return coerced["preferences"] if coerced else {}

    async def set_user_preference(self, user_id: str, key: str, value: Any) -> bool:
        """Set one preference key in place, leaving every other key as it is."""
        async with self._pool.acquire() as conn:
            status = await conn.execute(
                f"UPDATE users SET preferences = "
                f"jsonb_set({_PREFERENCES_OBJECT}, ARRAY[$2::text], $3::jsonb, true) "
                "WHERE id = $1",
                user_id,
                key,
                json.dumps(value),
            )
        return status == "UPDATE 1"

    async def set_user_preference_if_newer(
        self,
        user_id: str,
        key: str,
        value: dict[str, Any],
        chosen_at: datetime,
    ) -> dict[str, Any] | None:
        """Set a timestamped preference unless the stored one is at least as recent.

        The comparison is in the UPDATE's WHERE, so it is re-checked against
        the latest row version when a concurrent update holds the row: an
        older choice cannot overwrite a newer one by landing second. A stored
        ``chosen_at`` that is not an ISO 8601 timestamp counts as no choice
        (the CASE keeps the cast from running on it).
        """
        async with self._pool.acquire() as conn:
            updated = await conn.fetchval(
                f"UPDATE users SET preferences = jsonb_set({_PREFERENCES_OBJECT}, "
                "ARRAY[$2::text], $3::jsonb, true) "
                "WHERE id = $1 AND NOT COALESCE(CASE "
                "  WHEN preferences -> $2::text ->> 'chosen_at' ~ $5 "
                "  THEN (preferences -> $2::text ->> 'chosen_at')::timestamptz >= $4 "
                "END, false) "
                "RETURNING preferences -> $2::text",
                user_id,
                key,
                json.dumps(value),
                chosen_at,
                _ISO_TIMESTAMP_PATTERN,
            )
            if updated is None:
                # Not written: either there is no such user, or a newer choice
                # is stored. Read it in a new statement, which sees it committed.
                updated = await conn.fetchval(
                    "SELECT preferences -> $2::text FROM users WHERE id = $1", user_id, key
                )
        if updated is None:
            return None
        stored = json.loads(updated) if isinstance(updated, str) else updated
        return stored if isinstance(stored, dict) else None

    async def get_user_avatar(self, user_id: str) -> str | None:
        """Return the user's portrait data URL, or None."""
        async with self._pool.acquire() as conn:
            return await conn.fetchval("SELECT avatar_data_url FROM users WHERE id = $1", user_id)

    async def set_user_avatar(self, user_id: str, avatar_data_url: str | None) -> None:
        """Replace the user's portrait; None removes it."""
        async with self._pool.acquire() as conn:
            await conn.execute(
                "UPDATE users SET avatar_data_url = $1 WHERE id = $2", avatar_data_url, user_id
            )

    # -- signup domain allowlist --------------------------------------------

    async def list_signup_allowed_domains(self) -> list[Row]:
        """Return all allowlist rows joined with the creator's email."""
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT d.domain, d.is_wildcard, d.created_at, d.created_by, "
                "u.email AS created_by_email "
                "FROM signup_allowed_domains d "
                "LEFT JOIN users u ON u.id = d.created_by "
                "ORDER BY d.created_at DESC, d.domain ASC"
            )
        return [dict(r) for r in rows]

    async def add_signup_allowed_domain(
        self,
        *,
        domain: str,
        is_wildcard: bool,
        created_by: str | None,
    ) -> Row:
        """Insert a new allowlist entry. Raises on duplicate composite key."""
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "INSERT INTO signup_allowed_domains (domain, is_wildcard, created_by) "
                "VALUES ($1, $2, $3) "
                "RETURNING domain, is_wildcard, created_at, created_by",
                domain,
                is_wildcard,
                created_by,
            )
        # Backfill creator email so the response shape matches list_*.
        result = dict(row) if row else {}
        if result.get("created_by"):
            async with self._pool.acquire() as conn:
                creator = await conn.fetchrow(
                    "SELECT email FROM users WHERE id = $1", result["created_by"]
                )
            result["created_by_email"] = creator["email"] if creator else None
        else:
            result["created_by_email"] = None
        return result

    async def remove_signup_allowed_domain(
        self,
        *,
        domain: str,
        is_wildcard: bool,
    ) -> bool:
        """Delete an allowlist entry; returns True when a row was removed."""
        async with self._pool.acquire() as conn:
            tag = await conn.execute(
                "DELETE FROM signup_allowed_domains WHERE domain = $1 AND is_wildcard = $2",
                domain,
                is_wildcard,
            )
        return _parse_command_tag_count(tag) > 0

    async def signup_allowlist_is_empty(self) -> bool:
        """Return True if the allowlist table has no rows."""
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow("SELECT 1 FROM signup_allowed_domains LIMIT 1")
        return row is None

    async def is_signup_domain_allowed(self, email: str) -> bool:
        """Match *email*'s domain against the allowlist (exact or wildcard).

        Uses a single round-trip: builds the set of candidate strings
        (the email domain itself, plus each parent suffix that could be
        a wildcard match) and checks whether any allowlist row matches
        with the appropriate ``is_wildcard`` flag. The bare top-level
        domain is excluded from wildcard candidates so ``*.acme.com``
        does not match ``alice@acme.com``. Entries are stored in the ``xn--``
        form, so an internationalized domain is matched in it.
        """
        if "@" not in email:
            return False
        domain = ascii_domain(email.rsplit("@", 1)[1].strip().lower())
        if not domain:
            return False

        parts = domain.split(".")
        # Wildcard candidates: parent suffixes that *.suffix would match.
        # For a.b.example.com (parts=4): b.example.com, example.com.
        # Stops at len(parts)-1 to exclude the bare TLD.
        wildcard_candidates = [".".join(parts[i:]) for i in range(1, len(parts) - 1)]
        # Single query covers both exact and wildcard checks: for each
        # returned row, decide acceptance based on its is_wildcard flag.
        candidates = list({domain, *wildcard_candidates})
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT domain, is_wildcard FROM signup_allowed_domains "
                "WHERE domain = ANY($1::text[])",
                candidates,
            )
        wildcard_set = set(wildcard_candidates)
        for row in rows:
            row_domain = row["domain"]
            row_is_wildcard = bool(row["is_wildcard"])
            if not row_is_wildcard and row_domain == domain:
                return True
            if row_is_wildcard and row_domain in wildcard_set:
                return True
        return False

    # -- site settings --------------------------------------------------------

    async def get_setting(self, key: str) -> Row | None:
        """Fetch a single site_settings row by key."""
        async with self._request_connection() as conn:
            row = await conn.fetchrow(
                "SELECT key, value, value_type, updated_at, updated_by "
                "FROM site_settings WHERE key = $1",
                key,
            )
        return dict(row) if row else None

    async def set_setting(
        self, key: str, value: str, value_type: str, updated_by: str | None
    ) -> None:
        """Upsert a site_settings row."""
        async with self._pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO site_settings (key, value, value_type, updated_at, updated_by) "
                "VALUES ($1, $2, $3, NOW(), $4) "
                "ON CONFLICT (key) DO UPDATE SET "
                "value = $2, value_type = $3, updated_at = NOW(), updated_by = $4",
                key,
                value,
                value_type,
                updated_by,
            )

    async def set_settings(
        self, rows: Sequence[tuple[str, str, str]], updated_by: str | None
    ) -> None:
        """Upsert several ``(key, value, value_type)`` site_settings rows in one transaction."""
        async with self._pool.acquire() as conn, conn.transaction():
            await conn.executemany(
                "INSERT INTO site_settings (key, value, value_type, updated_at, updated_by) "
                "VALUES ($1, $2, $3, NOW(), $4) "
                "ON CONFLICT (key) DO UPDATE SET "
                "value = $2, value_type = $3, updated_at = NOW(), updated_by = $4",
                [(key, value, value_type, updated_by) for key, value, value_type in rows],
            )

    async def delete_setting(self, key: str) -> bool:
        """Delete a site_settings row by key. Returns True when removed."""
        async with self._pool.acquire() as conn:
            tag = await conn.execute(
                "DELETE FROM site_settings WHERE key = $1",
                key,
            )
        return _parse_command_tag_count(tag) > 0

    async def compare_and_set_setting(
        self,
        key: str,
        expected: str | None,
        value: str,
        value_type: str,
        updated_by: str | None,
    ) -> bool:
        """Keep a delayed external fetch from overwriting a newer published value."""
        async with self._pool.acquire() as conn:
            if expected is None:
                result = await conn.fetchval(
                    "INSERT INTO site_settings (key, value, value_type, updated_at, updated_by) "
                    "VALUES ($1, $2, $3, NOW(), $4) ON CONFLICT (key) DO NOTHING RETURNING key",
                    key,
                    value,
                    value_type,
                    updated_by,
                )
            else:
                result = await conn.fetchval(
                    "UPDATE site_settings SET value = $3, value_type = $4, "
                    "updated_at = NOW(), updated_by = $5 WHERE key = $1 AND value = $2 "
                    "RETURNING key",
                    key,
                    expected,
                    value,
                    value_type,
                    updated_by,
                )
        return result is not None

    async def insert_setting_within_limits(
        self,
        key: str,
        value: str,
        value_type: str,
        updated_by: str | None,
        limits: Sequence[tuple[str, int]],
    ) -> bool:
        """Insert a new row unless *key* exists or the row would pass one of *limits*.

        Every call takes one transaction-scoped advisory lock before it counts,
        so each count sees the rows of every call that held the lock before it.
        """
        async with self._pool.acquire() as conn, conn.transaction():
            await conn.execute(_SETTINGS_LIMITS_LOCK_SQL)
            for prefix, most in limits:
                if not key.startswith(prefix):
                    continue
                held = await conn.fetchval(
                    "SELECT count(*) FROM site_settings WHERE starts_with(key, $1)", prefix
                )
                if held >= most:
                    raise SettingsLimitReached(prefix, most)
            inserted = await conn.fetchval(
                "INSERT INTO site_settings (key, value, value_type, updated_at, updated_by) "
                "VALUES ($1, $2, $3, NOW(), $4) ON CONFLICT (key) DO NOTHING RETURNING key",
                key,
                value,
                value_type,
                updated_by,
            )
        return inserted is not None

    async def list_settings(self) -> list[Row]:
        """Return all site_settings rows ordered by key."""
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT key, value, value_type, updated_at, updated_by "
                "FROM site_settings ORDER BY key"
            )
        return [dict(r) for r in rows]

    async def get_model_visibility_override(self, model_id: str) -> Row | None:
        """Fetch a single model_visibility_overrides row by model_id."""
        async with self._request_connection() as conn:
            row = await conn.fetchrow(
                "SELECT model_id, required_role, updated_at, updated_by "
                "FROM model_visibility_overrides WHERE model_id = $1",
                model_id,
            )
        return dict(row) if row else None

    async def set_model_visibility_override(
        self,
        model_id: str,
        required_role: str,
        updated_by: str | None,
    ) -> None:
        """Upsert a model visibility override row."""
        if required_role not in VALID_ROLES:
            raise ValueError(f"Invalid required_role: {required_role}")
        async with self._pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO model_visibility_overrides "
                "(model_id, required_role, updated_at, updated_by) "
                "VALUES ($1, $2, NOW(), $3) "
                "ON CONFLICT (model_id) DO UPDATE SET "
                "required_role = EXCLUDED.required_role, "
                "updated_at = NOW(), "
                "updated_by = EXCLUDED.updated_by",
                model_id,
                required_role,
                updated_by,
            )

    async def delete_model_visibility_override(self, model_id: str) -> bool:
        """Delete a model visibility override row. Returns True when removed."""
        async with self._pool.acquire() as conn:
            tag = await conn.execute(
                "DELETE FROM model_visibility_overrides WHERE model_id = $1",
                model_id,
            )
        return _parse_command_tag_count(tag) > 0

    async def list_model_visibility_overrides(self) -> list[Row]:
        """Return all model visibility override rows ordered by model_id."""
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT model_id, required_role, updated_at, updated_by "
                "FROM model_visibility_overrides ORDER BY model_id"
            )
        return [dict(r) for r in rows]

    async def list_disabled_providers(self) -> list[Row]:
        """Return all disabled-provider rows ordered by provider.

        One row per provider, under its current name: a provider switched off
        under a name it no longer goes by stays off.
        """
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT provider, updated_at, updated_by FROM disabled_providers ORDER BY provider"
            )
        by_provider: dict[str, Row] = {}
        for stored in rows:
            row = _with_current_provider(stored)
            # Of two rows, the one under the current name says who switched it off last.
            if row["provider"] == stored["provider"] or row["provider"] not in by_provider:
                by_provider[row["provider"]] = row
        return [by_provider[provider] for provider in sorted(by_provider)]

    async def set_provider_disabled(self, provider: str, updated_by: str | None) -> None:
        """Mark an upstream provider disabled (upsert)."""
        async with self._pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO disabled_providers (provider, updated_at, updated_by) "
                "VALUES ($1, NOW(), $2) "
                "ON CONFLICT (provider) DO UPDATE SET "
                "updated_at = NOW(), updated_by = EXCLUDED.updated_by",
                current_provider_name(provider),
                updated_by,
            )

    async def clear_provider_disabled(self, provider: str) -> bool:
        """Re-enable a provider by deleting its row. Returns True if removed.

        A row stored under a former name of the provider goes too, or the
        provider would stay off.
        """
        async with self._pool.acquire() as conn:
            tag = await conn.execute(
                "DELETE FROM disabled_providers WHERE provider = ANY($1::text[])",
                stored_provider_names(provider),
            )
        return _parse_command_tag_count(tag) > 0

    async def get_model_concurrency_exemption(self, model_id: str) -> Row | None:
        """Fetch a single model_concurrency_exemptions row by model_id."""
        async with self._request_connection() as conn:
            row = await conn.fetchrow(
                "SELECT model_id, updated_at, updated_by "
                "FROM model_concurrency_exemptions WHERE model_id = $1",
                model_id,
            )
        return dict(row) if row else None

    async def set_model_concurrency_exemption(
        self,
        model_id: str,
        updated_by: str | None,
    ) -> None:
        """Upsert a model concurrency exemption row (presence of row = exempt)."""
        async with self._pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO model_concurrency_exemptions "
                "(model_id, updated_at, updated_by) "
                "VALUES ($1, NOW(), $2) "
                "ON CONFLICT (model_id) DO UPDATE SET "
                "updated_at = NOW(), "
                "updated_by = EXCLUDED.updated_by",
                model_id,
                updated_by,
            )

    async def delete_model_concurrency_exemption(self, model_id: str) -> bool:
        """Delete a model concurrency exemption row. Returns True when removed."""
        async with self._pool.acquire() as conn:
            tag = await conn.execute(
                "DELETE FROM model_concurrency_exemptions WHERE model_id = $1",
                model_id,
            )
        return _parse_command_tag_count(tag) > 0

    async def list_model_concurrency_exemptions(self) -> list[Row]:
        """Return all model concurrency exemption rows ordered by model_id."""
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT model_id, updated_at, updated_by "
                "FROM model_concurrency_exemptions ORDER BY model_id"
            )
        return [dict(r) for r in rows]

    async def list_weight_overrides_for_model(self, model_id: str) -> list[Row]:
        """Return provider weight override rows for a model ordered by endpoint_id."""
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT model_id, endpoint_id, weight, updated_at, updated_by "
                "FROM provider_weight_overrides WHERE model_id = $1 ORDER BY endpoint_id",
                model_id,
            )
        return [dict(r) for r in rows]

    async def list_all_weight_overrides(self) -> list[Row]:
        """Return all provider weight override rows ordered by model_id and endpoint_id."""
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT model_id, endpoint_id, weight, updated_at, updated_by "
                "FROM provider_weight_overrides ORDER BY model_id, endpoint_id"
            )
        return [dict(r) for r in rows]

    async def upsert_weight_override(
        self,
        model_id: str,
        endpoint_id: str,
        weight: float,
        updated_by: str | None,
    ) -> None:
        """Upsert a provider weight override row."""
        if weight < 0:
            raise ValueError("weight must be >= 0")
        async with self._pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO provider_weight_overrides "
                "(model_id, endpoint_id, weight, updated_at, updated_by) "
                "VALUES ($1, $2, $3, NOW(), $4) "
                "ON CONFLICT (model_id, endpoint_id) DO UPDATE SET "
                "weight = EXCLUDED.weight, "
                "updated_at = NOW(), "
                "updated_by = EXCLUDED.updated_by",
                model_id,
                endpoint_id,
                weight,
                updated_by,
            )

    async def delete_weight_override(self, model_id: str, endpoint_id: str) -> bool:
        """Delete a provider weight override row. Returns True when removed."""
        async with self._pool.acquire() as conn:
            tag = await conn.execute(
                "DELETE FROM provider_weight_overrides WHERE model_id = $1 AND endpoint_id = $2",
                model_id,
                endpoint_id,
            )
        return _parse_command_tag_count(tag) > 0

    async def list_route_capability_overrides_for_model(self, model_id: str) -> list[Row]:
        """Return admin capability overrides for one model's routes, ordered by route_id."""
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT model_id, route_id, capabilities, updated_at, updated_by "
                "FROM provider_route_capabilities WHERE model_id = $1 ORDER BY route_id",
                model_id,
            )
        return [dict(r) for r in rows]

    async def list_all_route_capability_overrides(self) -> list[Row]:
        """Return all admin capability override rows ordered by model_id and route_id."""
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT model_id, route_id, capabilities, updated_at, updated_by "
                "FROM provider_route_capabilities ORDER BY model_id, route_id"
            )
        return [dict(r) for r in rows]

    async def upsert_route_capability_override(
        self,
        model_id: str,
        route_id: str,
        capabilities: dict[str, Any],
        updated_by: str | None,
    ) -> None:
        """Upsert the capabilities an admin set for one route."""
        async with self._pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO provider_route_capabilities "
                "(model_id, route_id, capabilities, updated_at, updated_by) "
                "VALUES ($1, $2, $3::jsonb, NOW(), $4) "
                "ON CONFLICT (model_id, route_id) DO UPDATE SET "
                "capabilities = EXCLUDED.capabilities, "
                "updated_at = NOW(), "
                "updated_by = EXCLUDED.updated_by",
                model_id,
                route_id,
                json.dumps(capabilities),
                updated_by,
            )

    async def delete_route_capability_override(self, model_id: str, route_id: str) -> bool:
        """Delete one route's capability override. Returns True when removed."""
        async with self._pool.acquire() as conn:
            tag = await conn.execute(
                "DELETE FROM provider_route_capabilities WHERE model_id = $1 AND route_id = $2",
                model_id,
                route_id,
            )
        return _parse_command_tag_count(tag) > 0

    async def list_provider_route_configs_for_model(self, model_id: str) -> list[Row]:
        """Return provider route override rows for one model ordered by route_id."""
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT model_id, route_id, provider, openrouter_sort, base_url, api_key_id, "
                "provider_model_id, quota_limit, concurrency_limit, created_at, updated_at, "
                "updated_by, deployment_type, deployment_type_inferred "
                "FROM provider_route_configs WHERE model_id = $1 ORDER BY route_id",
                model_id,
            )
        return [_with_current_provider(r) for r in rows]

    async def list_all_provider_route_configs(self) -> list[Row]:
        """Return all provider route override rows ordered by model_id and route_id."""
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT model_id, route_id, provider, openrouter_sort, base_url, api_key_id, "
                "provider_model_id, quota_limit, concurrency_limit, created_at, updated_at, "
                "updated_by, deployment_type, deployment_type_inferred "
                "FROM provider_route_configs ORDER BY model_id, route_id"
            )
        return [_with_current_provider(r) for r in rows]

    async def _guard_nimbus_target(
        self,
        conn: asyncpg.Connection,
        model_id: str,
        route_id: str,
        base_url: str,
        *,
        override: bool = False,
    ) -> None:
        """Serialize ordinary route writes with Nimbus binding, including first use.

        A concurrent admin can add the binding after a worker checked its local
        routes. Read the settings only after acquiring the configuration lock,
        on the same transaction that will write the candidate or override.
        """
        from serving.config import nimbus_instances, nimbus_routes

        await conn.execute(CONFIG_WRITE_LOCK_SQL)
        store = self.on_connection(conn)
        models = await nimbus_routes.load(store)
        instances = (await nimbus_instances.load_document(store))["instances"]
        if not models and not instances:
            return
        address = nimbus_routes.address(base_url)
        if address in nimbus_routes.engine_addresses(models) or any(
            engine["route_id"] == route_id
            for model in models.values()
            for engine in model["engines"]
        ):
            raise nimbus_routes.NimbusRouteConflict("Cannot bypass a runtime Nimbus lease")
        for instance_id, spec in instances.items():
            if address != nimbus_routes.address(spec["engine_url"]):
                continue
            # A legacy catalog override inherits its existing admission gate.
            # A candidate always creates an independent route with no gate.
            from serving.config.nimbus_catalog import matches_managed_override

            if override and await matches_managed_override(
                AppConfigStore(conn), model_id, route_id, base_url, instance_id
            ):
                return
            raise nimbus_routes.NimbusRouteConflict("Cannot bypass a managed Nimbus lease")

    async def upsert_provider_route_config(
        self,
        model_id: str,
        route_id: str,
        provider: str,
        openrouter_sort: str | None,
        base_url: str,
        api_key_id: str | None,
        provider_model_id: str,
        quota_limit: int | None,
        concurrency_limit: int | None,
        updated_by: str | None,
        deployment_type: str | None = None,
        deployment_type_inferred: bool = False,
    ) -> None:
        """Upsert a runtime provider route override row."""
        if deployment_type == "auto":
            normalized_deployment_type: str | None = infer_deployment_type(base_url)
            normalized_inferred = True
        elif deployment_type is None:
            normalized_deployment_type = None
            normalized_inferred = False
        else:
            normalized_deployment_type = deployment_type
            normalized_inferred = bool(deployment_type_inferred)
        async with self._pool.acquire() as conn, conn.transaction():
            await self._guard_nimbus_target(conn, model_id, route_id, base_url, override=True)
            await conn.execute(
                "INSERT INTO provider_route_configs "
                "(model_id, route_id, provider, openrouter_sort, base_url, api_key_id, "
                "provider_model_id, quota_limit, concurrency_limit, created_at, updated_at, "
                "updated_by, deployment_type, deployment_type_inferred) "
                "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, NOW(), NOW(), $10, $11, $12) "
                "ON CONFLICT (model_id, route_id) DO UPDATE SET "
                "provider = EXCLUDED.provider, "
                "openrouter_sort = EXCLUDED.openrouter_sort, "
                "base_url = EXCLUDED.base_url, "
                "api_key_id = EXCLUDED.api_key_id, "
                "provider_model_id = EXCLUDED.provider_model_id, "
                "quota_limit = EXCLUDED.quota_limit, "
                "concurrency_limit = EXCLUDED.concurrency_limit, "
                "updated_at = NOW(), "
                "updated_by = EXCLUDED.updated_by, "
                "deployment_type = EXCLUDED.deployment_type, "
                "deployment_type_inferred = EXCLUDED.deployment_type_inferred",
                model_id,
                route_id,
                provider,
                openrouter_sort,
                base_url,
                api_key_id,
                provider_model_id,
                quota_limit,
                concurrency_limit,
                updated_by,
                normalized_deployment_type,
                normalized_inferred,
            )

    async def delete_provider_route_config(self, model_id: str, route_id: str) -> bool:
        """Delete a runtime provider route override row. Returns True when removed."""
        async with self._pool.acquire() as conn:
            tag = await conn.execute(
                "DELETE FROM provider_route_configs WHERE model_id = $1 AND route_id = $2",
                model_id,
                route_id,
            )
        return _parse_command_tag_count(tag) > 0

    async def list_provider_route_candidates_for_model(self, model_id: str) -> list[Row]:
        """Return runtime provider route candidate rows for one model."""
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT model_id, route_id, route_type, provider, openrouter_sort, base_url, api_key_id, "
                "provider_model_id, quota_limit, concurrency_limit, weight, pricing, capabilities, "
                "created_at, updated_at, updated_by, deployment_type, deployment_type_inferred, endpoint_id "
                "FROM provider_route_candidates WHERE model_id = $1 ORDER BY route_id",
                model_id,
            )
        return [_with_current_provider(r) for r in rows]

    async def list_all_provider_route_candidates(self) -> list[Row]:
        """Return all runtime provider route candidate rows ordered by model and route."""
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT model_id, route_id, route_type, provider, openrouter_sort, base_url, api_key_id, "
                "provider_model_id, quota_limit, concurrency_limit, weight, pricing, capabilities, "
                "created_at, updated_at, updated_by, deployment_type, deployment_type_inferred, endpoint_id "
                "FROM provider_route_candidates ORDER BY model_id, route_id"
            )
        return [_with_current_provider(r) for r in rows]

    async def upsert_provider_route_candidate(
        self,
        model_id: str,
        route_id: str,
        route_type: str,
        provider: str,
        openrouter_sort: str | None,
        base_url: str,
        api_key_id: str | None,
        provider_model_id: str,
        quota_limit: int | None,
        concurrency_limit: int | None,
        weight: float,
        pricing: dict[str, str] | None,
        capabilities: dict[str, Any] | None,
        updated_by: str | None,
        deployment_type: str | None = None,
        endpoint_id: str | None = None,
        deployment_type_inferred: bool = False,
    ) -> None:
        """Upsert a DB-backed runtime provider route candidate row."""
        normalized_deployment_type, normalized_inferred = resolve_deployment_classification(
            deployment_type, base_url, inferred=deployment_type_inferred
        )
        async with self._pool.acquire() as conn, conn.transaction():
            await self._guard_nimbus_target(conn, model_id, route_id, base_url)
            await conn.execute(
                "INSERT INTO provider_route_candidates "
                "(model_id, route_id, route_type, provider, openrouter_sort, base_url, api_key_id, "
                "provider_model_id, quota_limit, concurrency_limit, weight, pricing, capabilities, "
                "created_at, updated_at, updated_by, deployment_type, deployment_type_inferred, endpoint_id) "
                "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12::jsonb, $13::jsonb, "
                "NOW(), NOW(), $14, $15, $16, $17) "
                "ON CONFLICT (model_id, route_id) DO UPDATE SET "
                "route_type = EXCLUDED.route_type, "
                "provider = EXCLUDED.provider, "
                "openrouter_sort = EXCLUDED.openrouter_sort, "
                "base_url = EXCLUDED.base_url, "
                "api_key_id = EXCLUDED.api_key_id, "
                "provider_model_id = EXCLUDED.provider_model_id, "
                "quota_limit = EXCLUDED.quota_limit, "
                "concurrency_limit = EXCLUDED.concurrency_limit, "
                "weight = EXCLUDED.weight, "
                "pricing = EXCLUDED.pricing, "
                # A write without a declaration (a route that restored without
                # one, or a concurrency edit on it) keeps whatever is stored, so
                # a declaration is never replaced by NULL and then by defaults.
                "capabilities = COALESCE(EXCLUDED.capabilities, "
                "provider_route_candidates.capabilities), "
                "updated_at = NOW(), "
                "updated_by = EXCLUDED.updated_by, "
                "deployment_type = EXCLUDED.deployment_type, "
                "deployment_type_inferred = EXCLUDED.deployment_type_inferred, "
                "endpoint_id = EXCLUDED.endpoint_id",
                model_id,
                route_id,
                route_type,
                provider,
                openrouter_sort,
                base_url,
                api_key_id,
                provider_model_id,
                quota_limit,
                concurrency_limit,
                weight,
                json.dumps(pricing) if pricing is not None else None,
                json.dumps(capabilities) if capabilities is not None else None,
                updated_by,
                normalized_deployment_type,
                normalized_inferred,
                endpoint_id,
            )

    async def update_provider_route_candidate(
        self,
        model_id: str,
        route_id: str,
        *,
        expected_updated_at: datetime,
        provider: str,
        openrouter_sort: str | None,
        base_url: str,
        api_key_id: str | None,
        provider_model_id: str,
        quota_limit: int | None,
        concurrency_limit: int | None,
        pricing: dict[str, str] | None,
        deployment_type: str,
        endpoint_id: str | None,
        previous_endpoint_id: str,
        updated_by: str | None,
        deployment_type_inferred: bool = False,
    ) -> datetime | None:
        """Edit one runtime provider route candidate in place, moving its weight override."""
        new_endpoint_id = endpoint_id or route_id
        normalized_deployment_type, normalized_inferred = resolve_deployment_classification(
            deployment_type, base_url, inferred=deployment_type_inferred
        )
        async with self._pool.acquire() as conn, conn.transaction():
            await self._guard_nimbus_target(conn, model_id, route_id, base_url)
            updated_at = await conn.fetchval(
                "UPDATE provider_route_candidates SET "
                "provider = $4, openrouter_sort = $5, base_url = $6, api_key_id = $7, "
                "provider_model_id = $8, quota_limit = $9, concurrency_limit = $10, "
                "pricing = $11::jsonb, deployment_type = $12, deployment_type_inferred = $13, "
                "endpoint_id = $14, updated_at = clock_timestamp(), updated_by = $15 "
                "WHERE model_id = $1 AND route_id = $2 AND updated_at = $3 "
                "RETURNING updated_at",
                model_id,
                route_id,
                expected_updated_at,
                provider,
                openrouter_sort,
                base_url,
                api_key_id,
                provider_model_id,
                quota_limit,
                concurrency_limit,
                json.dumps(pricing) if pricing is not None else None,
                normalized_deployment_type,
                normalized_inferred,
                endpoint_id,
                updated_by,
            )
            if updated_at is None:
                return None
            if new_endpoint_id != previous_endpoint_id:
                # A row already at the new id belongs to no live route (the
                # caller refuses a move onto one), so it must not start
                # weighting this route.
                await conn.execute(
                    "DELETE FROM provider_weight_overrides "
                    "WHERE model_id = $1 AND endpoint_id = $2",
                    model_id,
                    new_endpoint_id,
                )
                await conn.execute(
                    "UPDATE provider_weight_overrides SET endpoint_id = $3 "
                    "WHERE model_id = $1 AND endpoint_id = $2",
                    model_id,
                    previous_endpoint_id,
                    new_endpoint_id,
                )
        return updated_at

    async def list_all_provider_route_states(self) -> list[Row]:
        """Return every stored route state ordered by model and route."""
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT model_id, route_id, disabled, removed, updated_at, updated_by "
                "FROM provider_route_states ORDER BY model_id, route_id"
            )
        return [dict(r) for r in rows]

    async def list_provider_route_states_for_model(self, model_id: str) -> list[Row]:
        """Return stored route states for one model ordered by route."""
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT model_id, route_id, disabled, removed, updated_at, updated_by "
                "FROM provider_route_states WHERE model_id = $1 ORDER BY route_id",
                model_id,
            )
        return [dict(r) for r in rows]

    async def set_provider_route_state(
        self,
        model_id: str,
        route_id: str,
        *,
        disabled: bool,
        removed: bool,
        updated_by: str | None,
        expected_disabled: bool | None = None,
        expected_removed: bool | None = None,
    ) -> bool:
        """Upsert one route's state, or delete its row when neither flag is set.

        With an expectation, each case is one statement, so a concurrent write
        either lands first and makes this one match nothing, or lands after it.
        """
        if (expected_disabled is None) != (expected_removed is None):
            raise ValueError("expected_disabled and expected_removed go together")
        expecting = expected_disabled is not None
        # A route with neither flag set has no row.
        expected_row = bool(expected_disabled or expected_removed)
        async with self._pool.acquire() as conn:
            if expecting and not expected_row:
                if not disabled and not removed:
                    # Nothing to write; the route must still have no state.
                    current = await conn.fetchrow(
                        "SELECT disabled, removed FROM provider_route_states "
                        "WHERE model_id = $1 AND route_id = $2",
                        model_id,
                        route_id,
                    )
                    return current is None or not (current["disabled"] or current["removed"])
                # Insert, or take over a row that sets neither flag; a row any
                # other process stored in between keeps its flags.
                written = await conn.fetchval(
                    "INSERT INTO provider_route_states "
                    "(model_id, route_id, disabled, removed, updated_at, updated_by) "
                    "VALUES ($1, $2, $3, $4, NOW(), $5) "
                    "ON CONFLICT (model_id, route_id) DO UPDATE SET "
                    "disabled = EXCLUDED.disabled, removed = EXCLUDED.removed, "
                    "updated_at = NOW(), updated_by = EXCLUDED.updated_by "
                    "WHERE provider_route_states.disabled = FALSE "
                    "AND provider_route_states.removed = FALSE "
                    "RETURNING TRUE",
                    model_id,
                    route_id,
                    disabled,
                    removed,
                    updated_by,
                )
                return bool(written)
            if expected_row:
                if not disabled and not removed:
                    tag = await conn.execute(
                        "DELETE FROM provider_route_states "
                        "WHERE model_id = $1 AND route_id = $2 AND disabled = $3 AND removed = $4",
                        model_id,
                        route_id,
                        expected_disabled,
                        expected_removed,
                    )
                else:
                    tag = await conn.execute(
                        "UPDATE provider_route_states SET disabled = $5, removed = $6, "
                        "updated_at = NOW(), updated_by = $7 "
                        "WHERE model_id = $1 AND route_id = $2 AND disabled = $3 AND removed = $4",
                        model_id,
                        route_id,
                        expected_disabled,
                        expected_removed,
                        disabled,
                        removed,
                        updated_by,
                    )
                return _parse_command_tag_count(tag) > 0
            if not disabled and not removed:
                await conn.execute(
                    "DELETE FROM provider_route_states WHERE model_id = $1 AND route_id = $2",
                    model_id,
                    route_id,
                )
                return True
            await conn.execute(
                "INSERT INTO provider_route_states "
                "(model_id, route_id, disabled, removed, updated_at, updated_by) "
                "VALUES ($1, $2, $3, $4, NOW(), $5) "
                "ON CONFLICT (model_id, route_id) DO UPDATE SET "
                "disabled = EXCLUDED.disabled, removed = EXCLUDED.removed, "
                "updated_at = NOW(), updated_by = EXCLUDED.updated_by",
                model_id,
                route_id,
                disabled,
                removed,
                updated_by,
            )
            return True

    async def delete_provider_route_candidate(self, model_id: str, route_id: str) -> bool:
        """Delete a runtime provider route candidate row. Returns True when removed."""
        async with self._pool.acquire() as conn:
            tag = await conn.execute(
                "DELETE FROM provider_route_candidates WHERE model_id = $1 AND route_id = $2",
                model_id,
                route_id,
            )
        return _parse_command_tag_count(tag) > 0

    async def list_all_provider_route_batch_policies(self) -> list[Row]:
        """Return every stored batch choice ordered by model and route."""
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT model_id, route_id, batch_allowed, updated_at, updated_by "
                "FROM provider_route_batch_policies ORDER BY model_id, route_id"
            )
        return [dict(r) for r in rows]

    async def set_provider_route_batch_policy(
        self,
        model_id: str,
        route_id: str,
        *,
        batch_allowed: bool | None,
        updated_by: str | None,
    ) -> None:
        """Store one route's batch choice; ``None`` deletes it (the route follows its locality)."""
        async with self._pool.acquire() as conn:
            if batch_allowed is None:
                await conn.execute(
                    "DELETE FROM provider_route_batch_policies "
                    "WHERE model_id = $1 AND route_id = $2",
                    model_id,
                    route_id,
                )
                return
            await conn.execute(
                """
                INSERT INTO provider_route_batch_policies
                    (model_id, route_id, batch_allowed, updated_at, updated_by)
                VALUES ($1, $2, $3, NOW(), $4)
                ON CONFLICT (model_id, route_id) DO UPDATE SET
                    batch_allowed = EXCLUDED.batch_allowed,
                    updated_at = EXCLUDED.updated_at,
                    updated_by = EXCLUDED.updated_by
                """,
                model_id,
                route_id,
                batch_allowed,
                updated_by,
            )

    async def delete_provider_route_candidate_with_config(
        self,
        model_id: str,
        route_id: str,
    ) -> bool:
        """Atomically delete a route candidate, its override row, route state and batch choice."""
        async with self._pool.acquire() as conn, conn.transaction():
            await conn.execute(
                "DELETE FROM provider_route_configs WHERE model_id = $1 AND route_id = $2",
                model_id,
                route_id,
            )
            await conn.execute(
                "DELETE FROM provider_route_states WHERE model_id = $1 AND route_id = $2",
                model_id,
                route_id,
            )
            await conn.execute(
                "DELETE FROM provider_route_batch_policies WHERE model_id = $1 AND route_id = $2",
                model_id,
                route_id,
            )
            tag = await conn.execute(
                "DELETE FROM provider_route_candidates WHERE model_id = $1 AND route_id = $2",
                model_id,
                route_id,
            )
        return _parse_command_tag_count(tag) > 0

    async def delete_runtime_model_state(
        self,
        model_id: str,
        setting_keys: Sequence[str],
    ) -> bool:
        """Atomically delete all persisted state owned by a runtime model."""
        from serving.config import nimbus_routes

        async with self._pool.acquire() as conn, conn.transaction():
            await conn.execute(CONFIG_WRITE_LOCK_SQL)
            if model_id in await nimbus_routes.load(self.on_connection(conn)):
                raise nimbus_routes.NimbusRouteConflict("Remove the model's Nimbus routes first")
            candidate_tag = await conn.execute(
                "DELETE FROM provider_route_candidates WHERE model_id = $1",
                model_id,
            )
            await conn.execute(
                "DELETE FROM provider_route_configs WHERE model_id = $1",
                model_id,
            )
            await conn.execute(
                "DELETE FROM provider_route_states WHERE model_id = $1",
                model_id,
            )
            await conn.execute(
                "DELETE FROM provider_route_batch_policies WHERE model_id = $1",
                model_id,
            )
            await conn.execute(
                "DELETE FROM model_visibility_overrides WHERE model_id = $1",
                model_id,
            )
            await conn.execute(
                "DELETE FROM model_concurrency_exemptions WHERE model_id = $1",
                model_id,
            )
            await conn.execute(
                "DELETE FROM provider_weight_overrides WHERE model_id = $1",
                model_id,
            )
            await conn.execute(
                "DELETE FROM provider_route_capabilities WHERE model_id = $1",
                model_id,
            )
            await conn.execute(
                "DELETE FROM site_settings WHERE key = ANY($1::text[])",
                list(setting_keys),
            )
        return _parse_command_tag_count(candidate_tag) > 0

    async def insert_routewise_probe_sample(
        self,
        *,
        model_id: str,
        endpoint_id: str,
        ttft_ms: float | None,
        ok: bool,
        error: str | None,
        cost_usd: float | None,
        checked_at: datetime | None = None,
    ) -> int | None:
        """Persist one active RouteWise latency probe outcome."""
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "INSERT INTO routewise_probe_samples "
                "(model_id, endpoint_id, ttft_ms, ok, error, cost_usd, checked_at) "
                "VALUES ($1, $2, $3, $4, $5, $6, COALESCE($7::timestamptz, NOW())) "
                "RETURNING id",
                model_id,
                endpoint_id,
                ttft_ms,
                ok,
                error,
                cost_usd,
                checked_at,
            )
        return int(row["id"]) if row is not None and row["id"] is not None else None

    async def list_routewise_probe_samples(
        self,
        *,
        model_id: str | None = None,
        endpoint_id: str | None = None,
        since: datetime | None = None,
        after_id: int | None = None,
        newest_first: bool = False,
        limit: int = 1000,
    ) -> list[Row]:
        """Return RouteWise probe samples, oldest-first by id unless newest_first is set."""
        limit = max(int(limit), 1)
        order = "checked_at DESC, id DESC" if newest_first else "id ASC"
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT id, model_id, endpoint_id, ttft_ms, ok, error, cost_usd, checked_at "
                "FROM routewise_probe_samples "
                "WHERE ($1::text IS NULL OR model_id = $1) "
                "AND ($2::text IS NULL OR endpoint_id = $2) "
                "AND ($3::timestamptz IS NULL OR checked_at >= $3) "
                "AND ($4::bigint IS NULL OR id > $4) "
                f"ORDER BY {order} "
                "LIMIT $5",
                model_id,
                endpoint_id,
                since,
                after_id,
                limit,
            )
        return [dict(r) for r in rows]

    async def try_acquire_routewise_probe_lease(
        self,
        *,
        lease_key: str,
        holder_id: str,
        ttl_sec: float,
    ) -> bool:
        """Acquire or renew a scoped RouteWise probe lease."""
        ttl = max(float(ttl_sec), 1.0)
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                INSERT INTO routewise_probe_leases
                    (lease_key, holder_id, expires_at, updated_at)
                VALUES (
                    $1,
                    $2,
                    NOW() + ($3::double precision * INTERVAL '1 second'),
                    NOW()
                )
                ON CONFLICT (lease_key) DO UPDATE
                SET holder_id = EXCLUDED.holder_id,
                    expires_at = EXCLUDED.expires_at,
                    updated_at = NOW()
                WHERE routewise_probe_leases.expires_at <= NOW()
                   OR routewise_probe_leases.holder_id = EXCLUDED.holder_id
                RETURNING holder_id
                """,
                lease_key,
                holder_id,
                ttl,
            )
        return bool(row is not None and row["holder_id"] == holder_id)

    # -- cost counters -------------------------------------------------------

    async def increment_user_cost_amount(
        self,
        user_id: str,
        cost: Decimal | float,
        *,
        day: str | None = None,
        api_key_id: int | None = None,
        requests: int = 1,
        project_id: str | None = None,
    ) -> None:
        """Atomically add native money to the counters, with its legacy USD equivalent.

        :meth:`increment_user_cost` in the ledger currency: the account's, the
        key's and the project's counters, in one statement
        (:meth:`increment_user_costs`).
        """
        from datetime import datetime

        amount = money_decimal(cost)
        if day is None:
            day = datetime.now(UTC).strftime("%Y-%m-%d")
        await self.increment_user_costs(
            [
                CostIncrement(
                    user_id,
                    day,
                    api_key_id,
                    get_accounting_policy().to_usd(amount),
                    requests,
                    project_id,
                    cost_amount=amount,
                )
            ]
        )

    async def get_user_cost_today_amount(self, user_id: str) -> Decimal:
        """Read today's primary native counter, retaining pre-migration USD fallback."""
        return await self._get_user_cost_period_amount(user_id, "today")

    async def get_user_cost_month_amount(self, user_id: str) -> Decimal:
        """Read this UTC month's primary native counters."""
        return await self._get_user_cost_period_amount(user_id, "month")

    async def _get_user_cost_period_amount(
        self, user_id: str, period: Literal["today", "month"]
    ) -> Decimal:
        predicate = (
            "day = to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD')"
            if period == "today"
            else "day >= to_char(date_trunc('month', NOW() AT TIME ZONE 'UTC'), 'YYYY-MM-DD')"
        )
        async with self._pool.acquire() as conn:
            value = await conn.fetchval(
                "SELECT COALESCE(SUM(COALESCE(cost_amount, cost_usd * $2)), 0) "
                f"FROM user_daily_cost WHERE user_id = $1 AND {predicate}",
                user_id,
                get_accounting_policy().usd_to_currency_rate,
            )
        return money_decimal(value)

    async def increment_user_cost(
        self,
        user_id: str,
        cost_usd: float,
        *,
        day: str | None = None,
        api_key_id: int | None = None,
        requests: int = 1,
        project_id: str | None = None,
    ) -> None:
        """Atomically increment the daily cost counters via upsert.

        With ``api_key_id`` the key's own counter (``api_key_daily_cost``) is
        bumped in the same statement: the key's budgets read it, so a write
        that left it behind would let the key spend past them.
        """
        from datetime import datetime

        if day is None:
            day = datetime.now(UTC).strftime("%Y-%m-%d")
        await self.increment_user_costs(
            [CostIncrement(user_id, day, api_key_id, cost_usd, requests, project_id)]
        )

    atomic_cost_increments = True

    async def increment_user_costs(self, increments: Sequence[CostIncrement]) -> None:
        """Add a batch of increments to the counters in one transaction, exactly once.

        A failure before the COMMIT was sent applied nothing and is raised as
        it is, so the caller may write the batch again. When the COMMIT was
        sent and its answer lost (the connection dropped), the database is
        asked how the transaction ended (``txid_status``): committed returns
        normally, aborted raises the original error, and an answer that cannot
        be had raises :class:`CostWriteOutcomeUnknown` -- retrying then could
        count the batch twice.

        With a fence secret, an increment for a hard-deleted account is left
        out. A stream still running when its account was erased records its
        cost when it ends, after the hard delete purged these counters: the
        write takes each account's shared fence lock and checks the tombstones,
        as an ``api_logs`` write does (:mod:`serving.storage.erasure_fence`), so
        it either commits before the hard delete establishes the tombstone --
        and the hard delete purges the counters after that -- or skips the
        account. Past :data:`_COST_FENCE_LOCKS_MAX` accounts, only the
        statement's own check is made.
        """
        if not increments:
            return
        policy = get_accounting_policy()
        args = (
            [increment.user_id for increment in increments],
            [increment.day for increment in increments],
            [increment.api_key_id for increment in increments],
            [increment.ledger_amount(policy) for increment in increments],
            [increment.requests for increment in increments],
            [increment.project_id for increment in increments],
        )
        unfenced_sql, fenced_sql, ledger = cost_increment_statements(policy)
        fence_keys = (
            [
                fence_account_digest(increment.user_id, self._fence_secret)
                for increment in increments
            ]
            if self._fence_secret
            else None
        )
        xid: int | None = None
        try:
            async with self._pool.acquire() as conn, conn.transaction():
                if fence_keys is None:
                    xid = await conn.fetchval(unfenced_sql, *args, *ledger)
                else:
                    accounts = sorted(set(fence_keys))
                    if len(accounts) <= _COST_FENCE_LOCKS_MAX:
                        await lock_fence_keys_shared(conn, accounts)
                    xid = await conn.fetchval(fenced_sql, *args, fence_keys, *ledger)
            return
        except Exception as exc:
            if xid is None:
                raise
            failure = exc
        status = await self._transaction_status(xid)
        if status == "committed":
            return
        if status == "aborted":
            raise failure
        raise CostWriteOutcomeUnknown(xid) from failure

    async def _transaction_status(self, xid: int) -> str | None:
        """How transaction *xid* ended: ``committed``, ``aborted``, or None when untold."""
        for delay in _COMMIT_STATUS_RETRY_DELAYS:
            if delay:
                await asyncio.sleep(delay)
            try:
                async with self._pool.acquire() as conn:
                    status = await conn.fetchval("SELECT txid_status($1)", xid)
            except Exception:
                continue
            if status in ("committed", "aborted"):
                return status
        return None

    async def get_user_cost_today(self, user_id: str) -> float:
        """Return today's cost from the counter table."""
        async with self._request_connection() as conn:
            row = await conn.fetchrow(
                "SELECT cost_usd FROM user_daily_cost "
                "WHERE user_id = $1 AND day = to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD')",
                user_id,
            )
        return float(row["cost_usd"]) if row else 0.0

    async def query_users_at_daily_quota(
        self,
        *,
        limit: int = 500,
    ) -> list[tuple[str, str, float, float]]:
        """Return users whose today's spend has consumed the quota they are held to.

        Asks the question the gate asks, with the gate's own numbers: would
        this account's next request be refused? See
        :meth:`serving.storage.base.OperationalStore.query_users_at_daily_quota`
        for why the per-role predicate this replaced could never fire.

        Three details are load-bearing:

        **The join is the canonical one.** Same shape as
        :meth:`get_quota_context_for_user`, which is what the enforcer resolves
        a user's limit through — ``k.user_id = u.id``, key ``active`` and
        unexpired, user ``active``. A different join here would alert on a
        limit no request is ever measured against. An account may hold several
        such keys, each carrying the account's quota, so the join is a LATERAL
        taking one of them: a user is never fanned out into several rows. A
        tag's daily quota applies when it is the lower one, as
        :func:`serving.user_tags.tighten_identity` applies it at the gate.

        **The predicate is the enforcer's** — ``spend +
        ESTIMATED_REQUEST_COST_USD > quota``, on the constants of
        :mod:`serving.quota`, which both doors, a grant and an API key, use.

        Note also that a user can appear here *just under* their cap (19.991
        against 20.00): that is not an off-by-one, it is the optimistic
        pre-charge, and the gate has already started refusing them. Exactly
        19.99 does not appear: 19.99 + 0.01 equals the cap, and both the gate
        and this query refuse only when the sum exceeds it. The
        USD compatibility comparison is done in float8 rather than ``numeric`` for a related
        reason — both doors compare Python floats, and matching that arithmetic
        exactly is worth more here than numeric's extra precision. CNY compares
        and orders the primary native amounts with decimal arithmetic; the
        returned tuple keeps its historical USD meaning.

        **The scan drives off today's counter rows.** ``user_daily_cost`` is
        keyed ``(user_id, day)`` with an index on ``day``, so today's slice is
        a few hundred rows; each one probes the unique active-key index and the
        users primary key. Driving from ``users`` instead (as the per-role
        query did) would scan every account that ever existed. It also means a
        user with no spend today cannot appear — which is what "consumed their
        quota" should mean, and incidentally keeps a hypothetical zero-dollar
        key from alerting every day on no traffic at all.

        Args:
            limit: Most rows to return, largest overage first.

        Returns:
            ``(user_id, role, spend_usd, quota_usd)``, largest overage first.
        """
        # Two notes on the query below.
        #
        # ``user_daily_cost.day`` is TEXT (YYYY-MM-DD); compare on the same
        # representation rather than casting the column, which would cost the
        # index scan.
        #
        # It orders by overage, not by raw spend. With per-key caps the biggest
        # spender is usually just the user with the biggest allowance: a $200
        # key one dollar past its cap would outrank a $20 free account five
        # dollars past its own, and on a truncated list the free account — the
        # one whose behaviour actually changed — would be the row that fell
        # off. Overage is what a truncated list must keep.
        policy = get_accounting_policy()
        # LEAST passes over the NULL cap of an account whose tags set none.
        quota_usd = "LEAST(COALESCE(k.quota_daily_cost_usd, $2::float8), k.tag_cap)"
        comparison = f"udc.cost_usd + $3::float8 > {quota_usd}"
        overage = f"udc.cost_usd - {quota_usd}"
        capped = max(1, limit)
        params: list[Any] = [
            capped + 1,
            quota.DEFAULT_DAILY_QUOTA_USD,
            quota.ESTIMATED_REQUEST_COST_USD,
        ]
        if policy.native:
            spend = "COALESCE(udc.cost_amount, udc.cost_usd * $4::numeric)"
            cap = (
                "LEAST(COALESCE(k.quota_daily_cost_amount, k.quota_daily_cost_usd * $4::numeric, "
                "$2::numeric * $4::numeric), k.tag_cap)"
            )
            quota_usd = (
                "LEAST(COALESCE(k.quota_daily_cost_usd, $2::float8), k.tag_cap / $4::numeric)"
            )
            comparison = f"{spend} + $3::numeric * $4::numeric > {cap}"
            overage = f"{spend} - {cap}"
            params[2] = money_decimal(quota.ESTIMATED_REQUEST_COST_USD)
            params.append(policy.usd_to_currency_rate)
        tag_cap = tag_daily_cap_sql("u.id", len(params) + 1, len(params) + 2)
        sql = f"""
            SELECT u.id AS user_id,
                   u.role AS role,
                   udc.cost_usd::float8 AS spend_usd,
                   ({quota_usd})::float8 AS quota_usd
            FROM user_daily_cost udc
            JOIN users u
              ON u.id = udc.user_id
             AND u.status = 'active'
            -- One row per account: its keys all carry the account's quota,
            -- and an account may hold several.
            JOIN LATERAL (
                SELECT k.quota_daily_cost_usd, k.quota_daily_cost_amount,
                       {tag_cap} AS tag_cap
                FROM api_keys k
                WHERE k.user_id = u.id
                  AND k.status = 'active'
                  AND (k.expires_at IS NULL OR k.expires_at > NOW())
                ORDER BY k.created_at, k.id
                LIMIT 1
            ) k ON TRUE
            WHERE udc.day = to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD')
              AND {comparison}
            ORDER BY ({overage}) DESC
            LIMIT $1
        """
        # Fetch one more row than asked for, so truncation is a fact rather
        # than an inference from "len == limit".
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(sql, *params, *await tag_daily_caps(conn))
        if len(rows) > capped:
            logger.warning(
                "query_users_at_daily_quota truncated at %d rows; more users are at "
                "their daily quota than this sweep will report. Raise the limit or "
                "check for a cap misconfiguration.",
                capped,
            )
            rows = rows[:capped]
        return [
            (r["user_id"], r["role"], float(r["spend_usd"]), float(r["quota_usd"])) for r in rows
        ]

    async def get_user_cost_period(
        self,
        user_id: str,
        period: Literal["today", "month"],
    ) -> float:
        """Return cost for a period from the counter table."""
        if period == "today":
            return await self.get_user_cost_today(user_id)
        # month: sum all days in current UTC month
        async with self._request_connection() as conn:
            row = await conn.fetchrow(
                "SELECT COALESCE(SUM(cost_usd), 0) as total FROM user_daily_cost "
                "WHERE user_id = $1 "
                "AND day >= to_char(date_trunc('month', NOW() AT TIME ZONE 'UTC'), 'YYYY-MM-DD')",
                user_id,
            )
        return float(row["total"]) if row else 0.0

    async def get_user_cost_history(
        self,
        user_id: str,
        days: int = 7,
    ) -> list[Row]:
        """Return up to ``days`` of daily cost rows for ``user_id``.

        Output: list of {"day": str (ISO date YYYY-MM-DD), "cost_usd": Decimal,
        "requests": int}, ordered by day ascending. Days with zero activity
        are NOT included — caller fills gaps if needed.
        """
        if days <= 0:
            return []
        # ``day`` is stored as TEXT (YYYY-MM-DD) — compute cutoff in Python.
        from datetime import datetime, timedelta

        cutoff = (datetime.now(UTC).date() - timedelta(days=days - 1)).isoformat()
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT day, cost_usd, COALESCE(cost_amount, cost_usd) AS cost_amount, requests "
                "FROM user_daily_cost "
                "WHERE user_id = $1 "
                "  AND day >= $2 "
                "ORDER BY day ASC",
                user_id,
                cutoff,
            )
        return [
            {
                "day": r["day"].isoformat() if hasattr(r["day"], "isoformat") else r["day"],
                "cost_usd": r["cost_usd"],
                "cost_amount": r.get("cost_amount"),
                "requests": r["requests"],
            }
            for r in rows
        ]

    async def get_bulk_user_cost_history(
        self,
        user_ids: list[str],
        days: int = 7,
    ) -> dict[str, list[Row]]:
        """Bulk variant of get_user_cost_history — one query, grouped by user."""
        if not user_ids or days <= 0:
            return {}
        from datetime import datetime, timedelta

        cutoff = (datetime.now(UTC).date() - timedelta(days=days - 1)).isoformat()
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT user_id, day, cost_usd, COALESCE(cost_amount, cost_usd) AS cost_amount, requests "
                "FROM user_daily_cost "
                "WHERE user_id = ANY($1::text[]) "
                "  AND day >= $2 "
                "ORDER BY user_id, day ASC",
                user_ids,
                cutoff,
            )
        out: dict[str, list[Row]] = {uid: [] for uid in user_ids}
        for r in rows:
            out[r["user_id"]].append(
                {
                    "day": r["day"].isoformat() if hasattr(r["day"], "isoformat") else r["day"],
                    "cost_usd": r["cost_usd"],
                    "cost_amount": r.get("cost_amount"),
                    "requests": r["requests"],
                }
            )
        return out

    async def get_users_summary(self) -> Row:
        """Aggregate stats for the 4 dashboard summary cards.

        Returns a dict with keys: pending, top_spenders_today, anomalies,
        near_quota. Each value is {"count": int, "top": [SummaryUserItem-like]}.

        Anomaly rule: status='active' AND days_with_history >=
        :data:`ANOMALY_MIN_HISTORY_DAYS` AND today_cost >=
        :data:`ANOMALY_MIN_TODAY_USD` AND today_cost >=
        :data:`ANOMALY_MULTIPLIER` * avg_prior_7d.

        Near quota: any active user whose today_cost >= :data:`NEAR_QUOTA_SHARE`
        of the daily quota they are held to: their key's, or a lower one of
        their tags. Users without quota set are excluded.
        """
        from datetime import datetime, timedelta

        policy = get_accounting_policy()
        anomaly_min_amount = policy.from_usd(ANOMALY_MIN_TODAY_USD)

        today_str = datetime.now(UTC).date().isoformat()
        prior_7d_start = (datetime.now(UTC).date() - timedelta(days=7)).isoformat()
        prior_7d_end = (datetime.now(UTC).date() - timedelta(days=1)).isoformat()
        identity = "id, email, login_name, phone, user_name, role"
        joined_identity = "u.id, u.email, u.login_name, u.phone, u.user_name, u.role"

        async with self._pool.acquire() as conn:
            # 1. Pending count + top
            pending_rows = await conn.fetch(
                f"SELECT {identity}, created_at "
                "FROM users WHERE status = 'pending_approval' "
                "ORDER BY created_at DESC LIMIT $1",
                SUMMARY_TOP_N,
            )
            pending_count_row = await conn.fetchrow(
                "SELECT COUNT(*) AS c FROM users WHERE status = 'pending_approval'"
            )

            # 2. Today / 7d-avg per user (active users only).
            #    ``user_daily_cost.day`` is TEXT (YYYY-MM-DD) in this schema.
            usage_rows = await conn.fetch(
                f"""
                WITH today_costs AS (
                    SELECT user_id, COALESCE(SUM(cost_usd), 0) AS today_cost,
                           COALESCE(SUM(COALESCE(cost_amount, cost_usd)), 0) AS today_cost_amount
                    FROM user_daily_cost
                    WHERE day = $1
                    GROUP BY user_id
                ),
                prior_7d AS (
                    SELECT user_id,
                           COALESCE(SUM(cost_usd), 0) AS total,
                           COALESCE(SUM(COALESCE(cost_amount, cost_usd)), 0) AS total_amount,
                           COUNT(DISTINCT day) AS days_with_history
                    FROM user_daily_cost
                    WHERE day BETWEEN $2 AND $3
                    GROUP BY user_id
                )
                SELECT {joined_identity},
                       COALESCE(t.today_cost, 0) AS today_cost,
                       COALESCE(t.today_cost_amount, 0) AS today_cost_amount,
                       COALESCE(p.total_amount, 0) AS prior_7d_total_amount,
                       COALESCE(p.total, 0) AS prior_7d_total,
                       COALESCE(p.days_with_history, 0) AS days_with_history,
                       k.quota_daily_cost_usd, k.quota_daily_cost_amount, k.tag_policies
                FROM users u
                LEFT JOIN today_costs t ON t.user_id = u.id
                LEFT JOIN prior_7d p ON p.user_id = u.id
                -- One row per user, however many active keys it holds; each
                -- carries the account's quota. Its tags come with the key: an
                -- account without one has nothing to spend on.
                LEFT JOIN LATERAL (
                    SELECT quota_daily_cost_usd, quota_daily_cost_amount, ut.tag_policies
                    FROM api_keys {user_tags_join("u.id")}
                    WHERE account_id = u.id AND status = 'active'
                    ORDER BY created_at, id LIMIT 1
                ) k ON TRUE
                WHERE u.status = 'active'
                """,
                today_str,
                prior_7d_start,
                prior_7d_end,
            )

            top_spenders: list[Row] = []
            anomalies: list[Row] = []
            near_quota: list[Row] = []

            for usage_row in usage_rows:
                r = dict(usage_row)
                tighten_identity(r)
                today = Decimal(str(r["today_cost"] or 0))
                prior = Decimal(str(r["prior_7d_total"] or 0))
                days = int(r["days_with_history"] or 0)
                avg_7d = (prior / days) if days > 0 else Decimal("0")
                quota = r["quota_daily_cost_usd"]
                today_amount = r.get("today_cost_amount")
                if today_amount is None:
                    today_amount = policy.from_usd(today)
                prior_amount = r.get("prior_7d_total_amount")
                if prior_amount is None:
                    prior_amount = policy.from_usd(prior)
                avg_amount = prior_amount / days if days > 0 else Decimal("0")
                quota_amount = r.get("quota_daily_cost_amount")
                if quota_amount is None and quota is not None:
                    quota_amount = policy.from_usd(quota)

                base_item = {
                    "id": r["id"],
                    "email": r["email"],
                    "login_name": r.get("login_name"),
                    "phone": r.get("phone"),
                    "user_name": r["user_name"],
                    "role": r["role"] or "free",
                    "today_cost_usd": today,
                    "today_cost_amount": today_amount,
                    "avg_prior_7d_amount": avg_amount,
                    "quota_daily_amount": quota_amount,
                    "avg_prior_7d_usd": avg_7d,
                    "quota_daily_usd": float(quota) if quota else None,
                    "multiplier": None,
                }

                # Top spenders today
                if today_amount > 0:
                    top_spenders.append(dict(base_item))

                # Anomaly
                if (
                    days >= ANOMALY_MIN_HISTORY_DAYS
                    and today_amount >= anomaly_min_amount
                    and avg_amount > 0
                    and today_amount >= ANOMALY_MULTIPLIER * avg_amount
                ):
                    multiplier = float(today_amount / avg_amount) if avg_amount > 0 else None
                    anomaly_item = dict(base_item)
                    anomaly_item["multiplier"] = multiplier
                    anomalies.append(anomaly_item)

                # Near / over quota
                if quota_amount is not None and quota_amount > 0:
                    pct = today_amount / quota_amount
                    if pct >= NEAR_QUOTA_SHARE:
                        near_quota.append(dict(base_item))

            top_spenders.sort(key=lambda x: x["today_cost_amount"], reverse=True)
            anomalies.sort(key=lambda x: x["multiplier"] or 0, reverse=True)
            near_quota.sort(
                key=lambda x: (
                    x["today_cost_amount"] / x["quota_daily_amount"]
                    if x["quota_daily_amount"]
                    else 0
                ),
                reverse=True,
            )

        return {
            "pending": {
                "count": pending_count_row["c"] if pending_count_row else 0,
                "top": [
                    {
                        "id": r["id"],
                        "email": r["email"],
                        "login_name": r.get("login_name"),
                        "phone": r.get("phone"),
                        "user_name": r["user_name"],
                        "role": r["role"] or "free",
                        "today_cost_usd": Decimal("0"),
                        "avg_prior_7d_usd": Decimal("0"),
                        "quota_daily_usd": None,
                        "multiplier": None,
                    }
                    for r in pending_rows
                ],
            },
            "top_spenders_today": {
                "count": len(top_spenders),
                "top": top_spenders[:SUMMARY_TOP_N],
            },
            "anomalies": {
                "count": len(anomalies),
                "top": anomalies[:SUMMARY_TOP_N],
            },
            "near_quota": {
                "count": len(near_quota),
                "top": near_quota[:SUMMARY_TOP_N],
            },
        }

    async def get_batch_usage(
        self,
        user_ids: list[str],
        period: Literal["today", "month"],
    ) -> dict[str, float]:
        """Return {user_id: cost_usd} for a batch of users."""
        if not user_ids:
            return {}
        if period == "today":
            date_filter = "day = to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD')"
        else:
            date_filter = (
                "day >= to_char(date_trunc('month', NOW() AT TIME ZONE 'UTC'), 'YYYY-MM-DD')"
            )
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT user_id, COALESCE(SUM(cost_usd), 0) as cost "
                f"FROM user_daily_cost "
                f"WHERE {date_filter} AND user_id = ANY($1::text[]) "
                f"GROUP BY user_id",
                user_ids,
            )
        return {r["user_id"]: float(r["cost"]) for r in rows}

    async def get_batch_usage_amount(
        self, user_ids: list[str], period: Literal["today", "month"]
    ) -> dict[str, Decimal]:
        """Return exact native counters without converting rounded USD totals."""
        if not user_ids:
            return {}
        if period == "today":
            date_filter = "day = to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD')"
        else:
            date_filter = "day >= to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM') || '-01'"
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT user_id, COALESCE(SUM(COALESCE(cost_amount, cost_usd)), 0) AS cost "
                f"FROM user_daily_cost WHERE {date_filter} "
                "AND user_id = ANY($1::text[]) GROUP BY user_id",
                user_ids,
            )
        return {row["user_id"]: row["cost"] for row in rows}

    # -- role quota ----------------------------------------------------------

    async def count_active_keys_for_role(self, role: str) -> tuple[int, int]:
        """Return ``(key_count, user_count)`` of unrevoked api_keys whose owner has this role.

        Counts exactly the rows :meth:`apply_role_quota` would write.
        """
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT COUNT(*)::int AS keys,
                       COUNT(DISTINCT k.user_id)::int AS users
                FROM api_keys k
                JOIN users u ON u.id = k.user_id
                WHERE k.status <> 'revoked' AND u.role = $1
                """,
                role,
            )
        if row is None:
            return 0, 0
        return int(row["keys"]), int(row["users"])

    async def apply_role_quota(self, role: str, quota: Decimal) -> int:
        """Bulk-update ``quota_daily_cost_usd`` on every unrevoked key whose owner has *role*.

        Unrevoked rather than only active: the quota is the account's and is
        carried by each of its live keys, so a suspended key left behind would
        come back with an older quota than its siblings when it is resumed.
        Under the all-accounts lock, so a key being created or rotated for
        one of these accounts is written before this reads, never after.

        Returns the number of rows updated.
        """
        async with self._pool.acquire() as conn, conn.transaction():
            await _lock_all_account_keys(conn)
            tag = await conn.execute(
                """
                    UPDATE api_keys
                    SET quota_daily_cost_usd = $1, quota_daily_cost_amount = $3
                    WHERE status <> 'revoked'
                      AND user_id IN (SELECT id FROM users WHERE role = $2)
                    """,
                quota,
                role,
                get_accounting_policy().from_usd(quota),
            )
            # The account quota too, for accounts with keys and without: an
            # account without a row keeps the monthly quota its keys carry.
            native = get_accounting_policy().native
            daily_column = "quota_daily_cost_amount" if native else "quota_daily_cost_usd"
            monthly_column = "quota_monthly_cost_amount" if native else "quota_monthly_cost_usd"
            await conn.execute(
                f"""
                    INSERT INTO account_quotas
                        (user_id, {daily_column}, {monthly_column})
                    SELECT u.id, $1, k.{monthly_column}
                    FROM users u
                    LEFT JOIN LATERAL (
                        SELECT {monthly_column} FROM api_keys
                        WHERE user_id = u.id
                        ORDER BY status = 'revoked', created_at DESC
                        LIMIT 1
                    ) k ON TRUE
                    WHERE u.role = $2
                    ON CONFLICT (user_id) DO UPDATE SET
                        {daily_column} = EXCLUDED.{daily_column},
                        updated_at = NOW()
                    """,
                get_accounting_policy().from_usd(quota) if native else quota,
                role,
            )
        return _parse_command_tag_count(tag)

    # -- provider api keys ---------------------------------------------------

    async def add_provider_key(
        self,
        *,
        provider: str,
        api_key: str,
        label: str | None,
        created_by: str | None,
        key_id: str | None = None,
        min_role: str = "free",
    ) -> str:
        """Insert a new provider API key row. Returns the row uuid.

        The ``provider_key_added`` trigger clears the provider definition's
        ``serves_without_key`` in the same transaction.
        """
        import uuid

        if key_id is None:
            key_id = str(uuid.uuid4())
        prefix = mask_provider_key(api_key)
        async with self._pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO provider_api_keys "
                "(id, provider, api_key, key_prefix, label, created_by, min_role) "
                "VALUES ($1, $2, $3, $4, $5, $6, $7)",
                key_id,
                provider,
                api_key,
                prefix,
                label,
                created_by,
                _validated_min_role(min_role),
            )
        return key_id

    async def list_provider_definitions(self) -> list[ProviderDefinitionRow]:
        """Return provider definitions, overrides, and disabled markers."""
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT {_PROVIDER_DEFINITION_COLUMNS} "
                "FROM provider_definitions "
                "ORDER BY display_name ASC, provider ASC"
            )
        return [_provider_definition_row(r) for r in rows]

    async def get_provider_definition(self, provider: str) -> ProviderDefinitionRow | None:
        """Return one provider definition or override."""
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                f"SELECT {_PROVIDER_DEFINITION_COLUMNS} "
                "FROM provider_definitions "
                "WHERE provider = $1",
                provider,
            )
        if row is None:
            return None
        return _provider_definition_row(row)

    async def upsert_provider_definition(
        self,
        *,
        provider: str,
        display_name: str,
        adapter_kind: str,
        default_base_url: str,
        created_by: str | None,
        status: str = "active",
        serves_without_key: bool | None = None,
    ) -> ProviderDefinitionRow:
        """Create or update a provider definition or override.

        ``serves_without_key`` True is recorded only while the provider has no
        key row, judged in the same statement, so a provider that was given a
        key is never marked as one that takes none. False clears the mark; None
        keeps an existing row's (a new row gets False).
        """
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "INSERT INTO provider_definitions "
                "(provider, display_name, adapter_kind, default_base_url, status, "
                "created_by, updated_by, serves_without_key) "
                "VALUES ($1, $2, $3, $4, $6, $5, $5, "
                "COALESCE($7::boolean, FALSE) AND NOT EXISTS "
                "(SELECT 1 FROM provider_api_keys WHERE provider = $1)) "
                "ON CONFLICT (provider) DO UPDATE SET "
                "display_name = EXCLUDED.display_name, "
                "adapter_kind = EXCLUDED.adapter_kind, "
                "default_base_url = EXCLUDED.default_base_url, "
                "status = $6, "
                "updated_by = EXCLUDED.updated_by, "
                "updated_at = NOW(), "
                "serves_without_key = CASE WHEN $7::boolean IS NULL "
                "THEN provider_definitions.serves_without_key "
                "ELSE EXCLUDED.serves_without_key END "
                f"RETURNING {_PROVIDER_DEFINITION_COLUMNS}",
                provider,
                display_name,
                adapter_kind,
                default_base_url,
                created_by,
                status,
                serves_without_key,
            )
        return _provider_definition_row(row)

    async def update_provider_definition(
        self,
        current: ProviderDefinitionRow,
        *,
        display_name: str,
        default_base_url: str,
        updated_by: str | None,
    ) -> ProviderDefinitionRow | None:
        """Update a definition only while it is still *current*; None when it is not."""
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "UPDATE provider_definitions SET display_name = $3, default_base_url = $4, "
                "status = 'active', updated_by = $5, updated_at = NOW() "
                "WHERE provider = $1 AND updated_at = $2 "
                f"RETURNING {_PROVIDER_DEFINITION_COLUMNS}",
                current.provider,
                current.updated_at,
                display_name,
                default_base_url,
                updated_by,
            )
        return None if row is None else _provider_definition_row(row)

    async def delete_provider_definition(self, provider: str) -> bool:
        """Delete a custom provider definition."""
        async with self._pool.acquire() as conn:
            tag = await conn.execute(
                "DELETE FROM provider_definitions WHERE provider = $1",
                provider,
            )
        return _parse_command_tag_count(tag) > 0

    async def delete_provider_keys_for_provider(self, provider: str) -> int:
        """Delete DB keys, env-key tombstones and env tier reservations.

        Used when a custom provider is removed. The reservation rows are dropped
        with the rest so re-adding the provider later starts clean rather than
        silently re-reserving keys nobody remembers reserving.
        """
        from serving.config import nimbus_routes

        async with self._pool.acquire() as conn, conn.transaction():
            await conn.execute(CONFIG_WRITE_LOCK_SQL)
            pinned = nimbus_routes.pinned_keys(await nimbus_routes.load(self.on_connection(conn)))
            if pinned and await conn.fetchval(
                "SELECT EXISTS (SELECT 1 FROM provider_api_keys "
                "WHERE provider = $1 AND id = ANY($2::text[]))",
                provider,
                list(pinned),
            ):
                raise nimbus_routes.NimbusRouteConflict(
                    "Unbind the provider's API keys from their Nimbus engines first"
                )
            key_tag = await conn.execute(
                "DELETE FROM provider_api_keys WHERE provider = $1",
                provider,
            )
            tombstone_tag = await conn.execute(
                "DELETE FROM disabled_provider_env_keys WHERE provider = $1",
                provider,
            )
            await conn.execute(
                "DELETE FROM provider_env_key_min_roles WHERE provider = $1",
                provider,
            )
        return _parse_command_tag_count(key_tag) + _parse_command_tag_count(tombstone_tag)

    async def list_provider_keys(self, provider: str | None = None) -> list[ProviderKeyRow]:
        """Return masked provider key rows (active and disabled), newest first.

        Disabled rows are included so the admin UI can show them with an enable
        toggle; ``status`` distinguishes the two. ``key_prefix`` is masked here,
        by :func:`mask_provider_key`, not read from the stored column: a row
        written under an older, laxer mask shows no more than a new one.
        """
        async with self._pool.acquire() as conn:
            if provider is None:
                rows = await conn.fetch(
                    "SELECT id, provider, api_key, label, status, created_at, min_role "
                    "FROM provider_api_keys "
                    "ORDER BY created_at DESC"
                )
            else:
                rows = await conn.fetch(
                    "SELECT id, provider, api_key, label, status, created_at, min_role "
                    "FROM provider_api_keys WHERE provider = $1 "
                    "ORDER BY created_at DESC",
                    provider,
                )
        return [
            ProviderKeyRow(
                id=r["id"],
                provider=r["provider"],
                key_prefix=mask_provider_key(r["api_key"]),
                label=r["label"],
                status=r["status"],
                created_at=r["created_at"],
                min_role=r["min_role"] or "free",
            )
            for r in rows
        ]

    async def list_provider_keys_full(
        self,
        provider: str,
        *,
        exclude_ids: set[str] | None = None,
    ) -> list[str]:
        """Return raw active API keys for *provider* (boot-time use only)."""
        excluded = sorted(exclude_ids or set())
        async with self._pool.acquire() as conn:
            if excluded:
                rows = await conn.fetch(
                    "SELECT api_key FROM provider_api_keys "
                    "WHERE provider = $1 AND status = 'active' "
                    "AND NOT (id = ANY($2::text[])) "
                    "ORDER BY created_at ASC",
                    provider,
                    excluded,
                )
            else:
                rows = await conn.fetch(
                    "SELECT api_key FROM provider_api_keys "
                    "WHERE provider = $1 AND status = 'active' "
                    "ORDER BY created_at ASC",
                    provider,
                )
        return [r["api_key"] for r in rows]

    async def list_provider_key_values(self, provider: str) -> dict[str, str]:
        """Return ``{row_id: raw_key}`` for every provider key row of *provider*."""
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT id, api_key FROM provider_api_keys WHERE provider = $1",
                provider,
            )
        return {r["id"]: r["api_key"] for r in rows}

    async def list_provider_key_min_roles(
        self,
        provider: str,
        *,
        exclude_ids: set[str] | None = None,
    ) -> dict[str, str]:
        """Return ``{raw_key: min_role}`` for active keys of *provider*.

        Keyed by raw value because that is what a live pool entry is keyed on, and
        two rows may hold the same credential. When they disagree the most
        restrictive tier is returned: the pool can only enforce one, and a
        reservation is a constraint to honor rather than one to average away.
        """
        excluded = sorted(exclude_ids or set())
        async with self._pool.acquire() as conn:
            if excluded:
                rows = await conn.fetch(
                    "SELECT api_key, min_role FROM provider_api_keys "
                    "WHERE provider = $1 AND status = 'active' "
                    "AND NOT (id = ANY($2::text[])) "
                    "ORDER BY created_at ASC",
                    provider,
                    excluded,
                )
            else:
                rows = await conn.fetch(
                    "SELECT api_key, min_role FROM provider_api_keys "
                    "WHERE provider = $1 AND status = 'active' "
                    "ORDER BY created_at ASC",
                    provider,
                )
        strictest: dict[str, str] = {}
        for row in rows:
            raw = row["api_key"]
            role = row["min_role"] or "free"
            current = strictest.get(raw)
            if current is None or ROLE_RANK.get(role, 0) > ROLE_RANK.get(current, 0):
                strictest[raw] = role
        return strictest

    async def get_provider_key_full(self, key_id: str) -> tuple[str, str] | None:
        """Return ``(provider, raw_key)`` for *key_id*, or None if absent."""
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT provider, api_key FROM provider_api_keys WHERE id = $1",
                key_id,
            )
        if row is None:
            return None
        return (row["provider"], row["api_key"])

    async def get_provider_key_min_role(self, key_id: str) -> str | None:
        """Return the row's ``min_role``, or None when the row is absent."""
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT min_role FROM provider_api_keys WHERE id = $1",
                key_id,
            )
        if row is None:
            return None
        return row["min_role"] or "free"

    async def set_provider_key_min_role(self, key_id: str, min_role: str) -> bool:
        """Re-tier a provider key row. Returns True when a row was updated."""
        async with self._pool.acquire() as conn:
            tag = await conn.execute(
                "UPDATE provider_api_keys SET min_role = $2 WHERE id = $1",
                key_id,
                _validated_min_role(min_role),
            )
        return _parse_command_tag_count(tag) > 0

    async def set_provider_key_status(self, key_id: str, status: str) -> bool:
        """Set a provider key row's status. Returns True when a row was updated."""
        if status not in ("active", "disabled"):
            raise ValueError(f"invalid provider key status: {status!r}")
        async with self._pool.acquire() as conn:
            tag = await conn.execute(
                "UPDATE provider_api_keys SET status = $2 WHERE id = $1",
                key_id,
                status,
            )
        return _parse_command_tag_count(tag) > 0

    async def delete_provider_key(self, key_id: str) -> bool:
        """Hard-delete the provider key row. Returns True when a row was removed."""
        from serving.config import nimbus_routes

        async with self._pool.acquire() as conn, conn.transaction():
            await conn.execute(CONFIG_WRITE_LOCK_SQL)
            await nimbus_routes.refuse_pinned_key(self.on_connection(conn), key_id)
            tag = await conn.execute(
                "DELETE FROM provider_api_keys WHERE id = $1",
                key_id,
            )
        return _parse_command_tag_count(tag) > 0

    async def disable_provider_env_key(
        self,
        *,
        provider: str,
        key_hash: str,
        key_prefix: str,
        disabled_by: str | None,
        removed: bool = False,
    ) -> None:
        """Persist a tombstone for an env-sourced provider key.

        The conflict update writes ``removed`` from this call, so a later
        disable clears a key that had been removed.
        """
        async with self._pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO disabled_provider_env_keys "
                "(provider, key_hash, key_prefix, disabled_by, removed) "
                "VALUES ($1, $2, $3, $4, $5) "
                "ON CONFLICT (provider, key_hash) DO UPDATE SET "
                "key_prefix = EXCLUDED.key_prefix, "
                "disabled_by = EXCLUDED.disabled_by, "
                "disabled_at = NOW(), "
                "removed = EXCLUDED.removed",
                provider,
                key_hash,
                key_prefix,
                disabled_by,
                removed,
            )

    async def list_disabled_provider_env_key_hashes(self, provider: str) -> set[str]:
        """Return disabled env-sourced provider key hashes for *provider*."""
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT key_hash FROM disabled_provider_env_keys WHERE provider = $1",
                provider,
            )
        return {r["key_hash"] for r in rows}

    async def list_removed_provider_env_key_hashes(self, provider: str) -> set[str]:
        """Return env-key hashes an administrator removed for *provider*."""
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT key_hash FROM disabled_provider_env_keys WHERE provider = $1 AND removed",
                provider,
            )
        return {r["key_hash"] for r in rows}

    async def list_disabled_provider_env_keys(self, provider: str) -> list[tuple[str, str]]:
        """Return ``(key_hash, key_prefix)`` for disabled env keys of *provider*."""
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT key_hash, key_prefix FROM disabled_provider_env_keys "
                "WHERE provider = $1 ORDER BY disabled_at DESC",
                provider,
            )
        return [(r["key_hash"], r["key_prefix"]) for r in rows]

    async def enable_provider_env_key(self, provider: str, key_hash: str) -> bool:
        """Delete an env-key tombstone. Returns True when a row was removed."""
        async with self._pool.acquire() as conn:
            tag = await conn.execute(
                "DELETE FROM disabled_provider_env_keys WHERE provider = $1 AND key_hash = $2",
                provider,
                key_hash,
            )
        return _parse_command_tag_count(tag) > 0

    async def set_provider_env_key_min_role(
        self,
        *,
        provider: str,
        key_hash: str,
        key_prefix: str,
        min_role: str,
        updated_by: str | None,
    ) -> None:
        """Persist (or clear) the tier reservation for an env-sourced key.

        ``min_role="free"`` deletes the row: unreserved is the absence of a
        reservation, so the table stays a list of the keys that are held back.
        """
        validated = _validated_min_role(min_role)
        async with self._pool.acquire() as conn:
            if validated == "free":
                await conn.execute(
                    "DELETE FROM provider_env_key_min_roles WHERE provider = $1 AND key_hash = $2",
                    provider,
                    key_hash,
                )
                return
            await conn.execute(
                "INSERT INTO provider_env_key_min_roles "
                "(provider, key_hash, key_prefix, min_role, updated_by) "
                "VALUES ($1, $2, $3, $4, $5) "
                "ON CONFLICT (provider, key_hash) DO UPDATE SET "
                "key_prefix = EXCLUDED.key_prefix, "
                "min_role = EXCLUDED.min_role, "
                "updated_by = EXCLUDED.updated_by, "
                "updated_at = NOW()",
                provider,
                key_hash,
                key_prefix,
                validated,
                updated_by,
            )

    async def list_provider_env_key_reservations(
        self,
        provider: str,
    ) -> list[tuple[str, str, str]]:
        """Return ``(key_hash, key_prefix, min_role)`` for reserved env keys."""
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT key_hash, key_prefix, min_role FROM provider_env_key_min_roles "
                "WHERE provider = $1 ORDER BY updated_at DESC",
                provider,
            )
        return [(r["key_hash"], r["key_prefix"], r["min_role"]) for r in rows]

    async def list_provider_env_key_min_roles(self, provider: str) -> dict[str, str]:
        """Return ``{key_hash: min_role}`` for reserved env keys of *provider*."""
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT key_hash, min_role FROM provider_env_key_min_roles WHERE provider = $1",
                provider,
            )
        return {r["key_hash"]: r["min_role"] for r in rows}

    async def list_all_disabled_provider_env_keys(self) -> list[tuple[str, str, str]]:
        """Return ``(provider, key_hash, key_prefix)`` for all disabled env keys."""
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT provider, key_hash, key_prefix FROM disabled_provider_env_keys "
                "ORDER BY provider ASC, key_hash ASC"
            )
        return [(r["provider"], r["key_hash"], r["key_prefix"]) for r in rows]

    async def list_all_provider_env_key_reservations(self) -> list[tuple[str, str, str, str]]:
        """Return ``(provider, key_hash, key_prefix, min_role)`` for all reserved env keys."""
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT provider, key_hash, key_prefix, min_role "
                "FROM provider_env_key_min_roles "
                "ORDER BY provider ASC, key_hash ASC"
            )
        return [(r["provider"], r["key_hash"], r["key_prefix"], r["min_role"]) for r in rows]


#: The ``provider_definitions`` columns :func:`_provider_definition_row` reads.
_PROVIDER_DEFINITION_COLUMNS = (
    "provider, display_name, adapter_kind, default_base_url, status, "
    "created_at, updated_at, serves_without_key"
)


def _provider_definition_row(row: Any) -> ProviderDefinitionRow:
    """A ``provider_definitions`` row read with :data:`_PROVIDER_DEFINITION_COLUMNS`."""
    return ProviderDefinitionRow(
        provider=row["provider"],
        display_name=row["display_name"],
        adapter_kind=row["adapter_kind"],
        default_base_url=row["default_base_url"],
        status=row["status"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        serves_without_key=bool(row["serves_without_key"]),
    )


def _validated_min_role(min_role: str | None) -> str:
    """Return a valid provider-key ``min_role``, rejecting unknown roles.

    Fail-closed on writes: persisting a role the gateway cannot interpret would
    silently reserve a key for nobody (``has_role`` never passes an unknown
    requirement), taking upstream capacity offline.
    """
    if min_role is None:
        return "free"
    if min_role not in VALID_ROLES:
        raise ValueError(f"invalid provider key min_role: {min_role!r}")
    return min_role
