'use client';

import { Fragment, useCallback, useEffect, useId, useRef, useState } from 'react';
import { usePathname, useRouter, useSearchParams } from 'next/navigation';
import { useAccountToast } from '@/lib/hooks/useAccountToast';
import { Select } from '@/components/ui/Select';
import { PageJump } from '@/components/ui/PageJump';
import {
  AuditChangeSummary,
  AuditEntryDetails,
  DisclosureChevron,
  type AuditMeta,
} from '@/components/features/console-shared/AuditEntryDetails';
import { AuditLogEntry, listAuditActions, listAuditLog } from '@/lib/api/admin';
import { getErrorMessage } from '@/lib/utils/errors';
import {
  AdminEmptyState,
  AdminLoading,
  AdminNotice,
  AdminSection,
  AdminSpinner,
} from './AdminPrimitives';
import {
  BUTTON_GHOST,
  BUTTON_SECONDARY,
  CONTROL,
  NOTICE_ACTION,
  PANEL,
  TABLE_HEAD_CELL,
} from './adminStyles';

const AUDIT_PAGE_SIZE = 50;

// The user and key actions, always offered first. Every other action the log
// has recorded (configuration, settings, routing, alerts, ...) is offered
// after them, as the server lists it; a filter set by a link that neither
// list has is offered as it is (see the select below).
const AUDIT_ACTIONS = [
  'create_user',
  'approve_user',
  'reject_user',
  'update_user',
  'delete_user',
  'resume_user',
  'hard_delete_user',
  'create_key',
  'revoke_key',
  'delete_key',
  'hard_delete_key',
  'regenerate_key',
  'update_key',
];

/**
 * A readable name for an action: `update_user` -> "Update user",
 * `settings.update` -> "Settings update". The stored name stays available in
 * the entry's details.
 */
function actionLabel(action: string): string {
  if (!action) return action;
  const s = action.replace(/[._]/g, ' ');
  return s.charAt(0).toUpperCase() + s.slice(1);
}

type AuditCategory = 'create' | 'approve' | 'reject' | 'update' | 'delete' | 'other';

function actionCategory(stored: string): AuditCategory {
  // `settings.update` has the same verb as `key_update`.
  const action = stored.replace(/\./g, '_');
  if (action === 'regenerate_key' || action === 'rotate_service_account_key') return 'create';
  if (
    action.startsWith('hard_delete') ||
    action.startsWith('revoke_') ||
    action.endsWith('_revoke')
  )
    return 'delete';
  if (action.startsWith('approve_') || action.endsWith('_approve')) return 'approve';
  if (action.startsWith('reject_') || action.endsWith('_reject') || action.endsWith('_cancel'))
    return 'reject';
  if (action.startsWith('create_') || action.endsWith('_create')) return 'create';
  if (action.startsWith('update_') || action.endsWith('_update')) return 'update';
  if (action.startsWith('delete_') || action.endsWith('_delete')) return 'delete';
  return 'other';
}

const AUDIT_CATEGORY_CLASS: Record<AuditCategory, string> = {
  create: 'bg-emerald-50 text-emerald-700',
  approve: 'bg-violet-50 text-violet-700',
  reject: 'bg-amber-50 text-amber-700',
  update: 'bg-sky-50 text-sky-700',
  delete: 'bg-rose-50 text-rose-700',
  other: 'bg-gray-100 text-gray-700',
};

function formatRelative(iso: string): string {
  const ms = Date.now() - new Date(iso).getTime();
  const s = Math.floor(ms / 1000);
  if (s < 60) return `${Math.max(s, 0)}s ago`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m}m ago`;
  const h = Math.floor(m / 60);
  if (h < 24) return `${h}h ago`;
  const d = Math.floor(h / 24);
  if (d < 7) return `${d}d ago`;
  return new Date(iso).toLocaleDateString('en-US', { month: 'short', day: 'numeric' });
}

function formatShortDate(iso: string): string {
  return new Date(iso).toLocaleString('en-US', {
    month: 'short',
    day: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
  });
}

const ACTOR_LABELS: Partial<Record<string, string>> = {
  admin: 'Administrator',
  user: 'User (self-service)',
  admin_token: 'Shared admin token',
  anonymous: 'Anonymous registration',
  bootstrap: 'Initial setup',
  system: 'System',
  service: 'Service credential',
};

/**
 * Who made the change, as recorded. An entry without a recorded actor says so:
 * it is not guessed from the source, the details or the account viewing it.
 */
function actorLabel(entry: AuditLogEntry): string {
  const type = entry.actor_type;
  if (!type) return 'Not recorded';
  return ACTOR_LABELS[type] ?? actionLabel(type);
}

const TARGET_LABELS: Partial<Record<string, string>> = {
  user: 'User',
  model: 'Model',
  provider: 'Provider',
  provider_key: 'Provider key',
  setting: 'Setting',
  config: 'Configuration',
  alert_type: 'Alert type',
  auth_block: 'Blocked address',
  signup_domain: 'Sign-up domain',
  site_update: 'Site update',
  broadcast: 'Broadcast',
  experiment: 'Experiment',
};

function targetTypeLabel(type: string): string {
  return TARGET_LABELS[type] ?? actionLabel(type);
}

/**
 * The user ID the "affected user" filter can be set to from this entry: only
 * an entry that records its target as a user. An untyped (older) entry's
 * target ID may name something else, and the actor is never the target.
 */
function filterableUserId(entry: AuditLogEntry): string | null {
  return entry.target_type === 'user' && entry.target_user_id ? entry.target_user_id : null;
}

/** The whole record, every field in full, then the stored JSON. */
function EntryDetails({ entry }: { entry: AuditLogEntry }) {
  // The row reads the local time, the action and short forms of who, what and
  // from where. Here each stored field appears once, in full, as recorded.
  const meta: AuditMeta[] = [
    ['Action', entry.action, 'font-mono'],
    [
      'Timestamp',
      <time key="t" dateTime={entry.timestamp}>
        {entry.timestamp}
      </time>,
      'font-mono',
    ],
    [
      'Outcome',
      <span key="o" className={entry.success ? undefined : 'font-medium text-red-700'}>
        {entry.success ? 'Succeeded' : 'Failed'}
      </span>,
    ],
    [
      'Actor',
      <span key="a" className={entry.actor_type ? undefined : 'text-gray-500'}>
        {actorLabel(entry)}
      </span>,
    ],
  ];
  if (entry.actor_id) meta.push(['Actor ID', entry.actor_id, 'font-mono']);
  meta.push([
    'Target',
    entry.target_type ? (
      targetTypeLabel(entry.target_type)
    ) : (
      <span key="t" className="text-gray-500">
        {entry.target_user_id ? 'Type not recorded' : '—'}
      </span>
    ),
  ]);
  if (entry.target_id) meta.push(['Target ID', entry.target_id, 'font-mono']);
  if (entry.target_user_id) {
    meta.push([
      entry.target_type ? 'Affected user' : 'Recorded target ID',
      entry.target_user_id,
      'font-mono',
    ]);
  }
  const source = entry.source_ip || null;
  meta.push([
    'Source address',
    source ?? (
      <span key="s" className="text-gray-500">
        Not recorded
      </span>
    ),
    source ? 'font-mono' : undefined,
  ]);
  // Older entries stored a raw value here, not always an address; it is shown
  // as stored. Newer ones may repeat the address, which is not shown twice.
  if (!entry.actor_type && entry.admin_ip && entry.admin_ip !== source) {
    meta.push(['Legacy source', entry.admin_ip, 'font-mono']);
  }
  return <AuditEntryDetails meta={meta} details={entry.details} />;
}

// A long ID is cut short to fit its column; the whole of it stays in the text,
// on hover, and in the entry's details.
const CELL_ID = 'block truncate font-mono text-[11px] leading-4 text-gray-500';
const CELL_LABEL = 'block truncate text-[12px] leading-5';

function ActorCell({ entry }: { entry: AuditLogEntry }) {
  if (!entry.actor_type) {
    return <span className={`${CELL_LABEL} text-gray-500`}>Not recorded</span>;
  }
  const label = actorLabel(entry);
  return (
    <>
      <span className={`${CELL_LABEL} text-gray-700`} title={label}>
        {label}
      </span>
      {entry.actor_id ? (
        <span className={CELL_ID} title={entry.actor_id}>
          {entry.actor_id}
        </span>
      ) : entry.actor_type === 'admin_token' || entry.actor_type === 'service' ? (
        <span className="block truncate text-[11px] leading-4 text-gray-500">No account</span>
      ) : null}
    </>
  );
}

function TargetCell({
  entry,
  onFilterUser,
}: {
  entry: AuditLogEntry;
  onFilterUser: (userId: string) => void;
}) {
  const type = entry.target_type;
  if (!type) {
    // An older entry's target ID, shown as stored: it is not known to be a
    // user, so it does not set the user filter.
    return entry.target_user_id ? (
      <>
        <span className={`${CELL_LABEL} text-gray-500`}>Type not recorded</span>
        <span className={CELL_ID} title={entry.target_user_id}>
          {entry.target_user_id}
        </span>
      </>
    ) : (
      <span className="text-gray-300">—</span>
    );
  }
  const label = targetTypeLabel(type);
  const userId = filterableUserId(entry);
  const id = entry.target_id ?? (type === 'user' ? entry.target_user_id : null);
  return (
    <>
      <span className={`${CELL_LABEL} text-gray-700`} title={label}>
        {label}
      </span>
      {userId ? (
        <button
          type="button"
          onClick={() => onFilterUser(userId)}
          title={userId}
          aria-label={`Show entries affecting user ${userId}`}
          className="block max-w-full truncate rounded text-left font-mono text-[11px] leading-4 text-gray-600 transition-colors duration-150 hover:text-gray-900 hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-gray-400"
        >
          {userId}
        </button>
      ) : id ? (
        <span className={CELL_ID} title={id}>
          {id}
        </span>
      ) : null}
    </>
  );
}

/**
 * The trusted request address when recorded. Otherwise an older entry's raw
 * source value, marked as such and not read as an address or an account.
 */
function SourceCell({ entry }: { entry: AuditLogEntry }) {
  const source = entry.source_ip;
  if (source) {
    return (
      <span
        className={`block truncate font-mono text-[12px] leading-5 ${
          source === 'unknown' ? 'text-gray-500' : 'text-gray-500'
        }`}
        title={source}
      >
        {source}
      </span>
    );
  }
  if (!entry.actor_type && entry.admin_ip) {
    return (
      <>
        <span
          className="block truncate font-mono text-[12px] leading-5 text-gray-500"
          title={entry.admin_ip}
        >
          {entry.admin_ip}
        </span>
        <span className="block text-[11px] leading-4 text-gray-500">Legacy record</span>
      </>
    );
  }
  return <span className={`${CELL_LABEL} text-gray-500`}>Not recorded</span>;
}

export function AuditTab() {
  const toast = useAccountToast();
  const router = useRouter();
  const pathname = usePathname();
  const searchParams = useSearchParams();
  const baseId = useId();
  const actionFilterId = `${baseId}-action`;
  const userFilterId = `${baseId}-user`;

  // Recorded actions beyond the user and key ones. If they cannot be loaded
  // the filter still offers the user and key actions.
  const [otherActions, setOtherActions] = useState<string[]>([]);
  useEffect(() => {
    let cancelled = false;
    listAuditActions()
      .then((actions) => {
        if (cancelled) return;
        setOtherActions(
          actions
            .filter((a) => a && !AUDIT_ACTIONS.includes(a))
            .sort((a, b) => actionLabel(a).localeCompare(actionLabel(b))),
        );
      })
      .catch(() => {});
    return () => {
      cancelled = true;
    };
  }, []);

  const auditFilter = searchParams.get('action') ?? '';
  const auditUserFilter = searchParams.get('user_id') ?? '';
  const auditOffset = Number.parseInt(searchParams.get('offset') ?? '0', 10) || 0;
  const filtered = auditFilter !== '' || auditUserFilter !== '';

  // The parameters last asked for, and the addresses asked for that the router
  // has not shown yet. A navigation answers late, so the next change builds on
  // the last request, not on the address.
  const address = searchParams.toString();
  const requested = useRef(address);
  const unanswered = useRef<string[]>([]);
  const setQueryParams = useCallback(
    (updates: Record<string, string | null>) => {
      const params = new URLSearchParams(requested.current);
      for (const [key, value] of Object.entries(updates)) {
        if (value === null || value === '') params.delete(key);
        else params.set(key, value);
      }
      const qs = params.toString();
      requested.current = qs;
      unanswered.current.push(qs);
      router.replace(qs ? `${pathname}?${qs}` : pathname, { scroll: false });
    },
    [pathname, router],
  );

  // What is typed stays in the field and goes to the URL once typing stops, or
  // with an action chosen before that. A user chosen elsewhere (a row, Back)
  // replaces it.
  const [userInput, setUserInput] = useState(auditUserFilter);
  useEffect(() => {
    const answered = unanswered.current.indexOf(address);
    if (answered >= 0) {
      unanswered.current.splice(0, answered + 1);
      return;
    }
    if (address === requested.current) return;
    unanswered.current = [];
    requested.current = address;
    setUserInput(new URLSearchParams(address).get('user_id') ?? '');
  }, [address]);
  useEffect(() => {
    const asked = new URLSearchParams(requested.current).get('user_id') ?? '';
    if (userInput === asked) return undefined;
    const timer = setTimeout(() => setQueryParams({ user_id: userInput, offset: null }), 300);
    return () => clearTimeout(timer);
  }, [userInput, setQueryParams]);

  // The page on screen, with the query that produced it. When the filters or
  // offset change, these rows belong to the old query until the new one
  // answers: they are dimmed (without count or range) while it loads and
  // withdrawn if it fails, never shown as the new query's results.
  const queryKey = `${auditFilter}\n${auditUserFilter}\n${auditOffset}`;
  const [shown, setShown] = useState<{
    key: string;
    entries: AuditLogEntry[];
    total: number;
    offset: number;
  } | null>(null);
  const [auditLoading, setAuditLoading] = useState(false);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [expanded, setExpanded] = useState<ReadonlySet<number>>(new Set());
  const auditReqIdRef = useRef(0);

  const loadAudit = useCallback(async () => {
    const reqId = ++auditReqIdRef.current;
    setAuditLoading(true);
    // A failure is its own request's: its alert goes when the next one starts.
    setLoadError(null);
    try {
      const d = await listAuditLog(
        auditFilter || undefined,
        auditUserFilter || undefined,
        AUDIT_PAGE_SIZE,
        auditOffset,
      );
      if (auditReqIdRef.current !== reqId) return;
      setShown({ key: queryKey, entries: d.entries, total: d.total, offset: auditOffset });
    } catch (e) {
      if (auditReqIdRef.current !== reqId) return;
      const message = getErrorMessage(e);
      setLoadError(message);
      toast.error(message);
    } finally {
      if (auditReqIdRef.current === reqId) setAuditLoading(false);
    }
  }, [auditFilter, auditUserFilter, auditOffset, queryKey, toast]);

  useEffect(() => {
    loadAudit();
  }, [loadAudit]);

  const toggle = (id: number) =>
    setExpanded((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });

  const current = shown !== null && shown.key === queryKey;
  // Rows of an earlier query stay (dimmed) only while the new one loads.
  const visible = current || auditLoading ? shown : null;
  const auditEntries = visible?.entries ?? [];
  const auditTotal = current ? shown.total : 0;
  const shownOffset = current ? shown.offset : 0;
  const pending = auditLoading || !current;
  const hasPages = current && auditTotal > AUDIT_PAGE_SIZE;
  const clearFilters = () => {
    setUserInput('');
    setQueryParams({ action: null, user_id: null, offset: null });
  };
  const filterByUser = (userId: string) => {
    setUserInput(userId);
    setQueryParams({ user_id: userId, offset: null });
  };

  return (
    <AdminSection
      title="Audit log"
      description="Recorded changes, newest first, with the actor, affected object and source address. Includes administrator actions, self-service and registration."
    >
      {/* Filters */}
      <div className="mb-3 flex flex-wrap items-center gap-2">
        <label htmlFor={actionFilterId} className="sr-only">
          Filter by action
        </label>
        <Select
          id={actionFilterId}
          value={auditFilter}
          onValueChange={(next) =>
            setQueryParams({ action: next || null, user_id: userInput, offset: null })
          }
          options={[
            { value: '', label: 'All actions' },
            {
              label: 'Users and API keys',
              options: AUDIT_ACTIONS.map((a) => ({ value: a, label: actionLabel(a) })),
            },
            ...(otherActions.length > 0
              ? [
                  {
                    label: 'Other actions',
                    options: otherActions.map((a) => ({ value: a, label: actionLabel(a) })),
                  },
                ]
              : []),
            // A filter from a link that is not in the lists above: show it,
            // rather than claim "All actions" while it applies.
            ...(auditFilter &&
            !AUDIT_ACTIONS.includes(auditFilter) &&
            !otherActions.includes(auditFilter)
              ? [
                  {
                    label: 'Current filter',
                    options: [{ value: auditFilter, label: actionLabel(auditFilter) }],
                  },
                ]
              : []),
          ]}
          className="w-56"
        />
        <label htmlFor={userFilterId} className="sr-only">
          Filter by affected user ID
        </label>
        <input
          id={userFilterId}
          type="text"
          value={userInput}
          onChange={(e) => setUserInput(e.target.value)}
          placeholder="Filter by affected user ID…"
          spellCheck={false}
          className={`${CONTROL} w-full min-w-0 font-mono sm:w-72`}
        />
        {filtered ? (
          <button type="button" onClick={clearFilters} className={BUTTON_GHOST}>
            Clear filters
          </button>
        ) : null}
        <span
          className="ml-auto inline-flex items-center gap-2 text-[12px] tabular-nums text-gray-500"
          aria-live="polite"
        >
          {auditLoading && shown ? <AdminSpinner size="sm" /> : null}
          {auditLoading && shown
            ? 'Loading…'
            : current
              ? `${auditTotal} ${filtered ? 'matching ' : ''}entries`
              : null}
        </span>
      </div>

      {loadError ? (
        <div className="mb-3">
          <AdminNotice
            role="alert"
            action={
              <button type="button" onClick={() => void loadAudit()} className={NOTICE_ACTION}>
                Retry
              </button>
            }
          >
            The audit log could not be loaded: {loadError}
          </AdminNotice>
        </div>
      ) : null}

      {visible || auditLoading ? (
        <div className={PANEL}>
          {!visible ? (
            <AdminLoading label="Loading audit log…" />
          ) : auditEntries.length === 0 ? (
            current ? (
              <AdminEmptyState
                variant="plain"
                title={filtered ? 'No entries match these filters.' : 'No audit log entries yet.'}
              >
                {filtered ? (
                  <button type="button" onClick={clearFilters} className={`${NOTICE_ACTION} mt-1`}>
                    Clear filters
                  </button>
                ) : null}
              </AdminEmptyState>
            ) : null
          ) : (
            // One line per entry on a desktop; on a phone the table scrolls
            // inside its box instead of widening the page. While a new page or
            // filter loads, the current rows stay (dimmed) instead of blanking.
            <div
              className={`relative overflow-x-auto rounded-lg transition-opacity duration-150 [container-type:inline-size] ${
                pending ? 'opacity-60' : ''
              }`}
              aria-busy={pending || undefined}
            >
              <table className="w-full min-w-[66rem] table-fixed text-[13px]">
                <colgroup>
                  <col className="w-9" />
                  <col className="w-[8.5rem]" />
                  <col className="w-[11.5rem]" />
                  <col />
                  <col className="w-[10.5rem]" />
                  <col className="w-[10.5rem]" />
                  <col className="w-[8.5rem]" />
                </colgroup>
                <thead className="bg-gray-50/80">
                  <tr className="border-b border-gray-200">
                    <th className={TABLE_HEAD_CELL}>
                      <span className="sr-only">Details</span>
                    </th>
                    <th className={TABLE_HEAD_CELL}>Time</th>
                    <th className={TABLE_HEAD_CELL}>Action</th>
                    <th className={TABLE_HEAD_CELL}>Change</th>
                    <th className={TABLE_HEAD_CELL}>Actor</th>
                    <th className={TABLE_HEAD_CELL}>Target</th>
                    <th className={`${TABLE_HEAD_CELL} text-right`}>Source</th>
                  </tr>
                </thead>
                <tbody>
                  {auditEntries.map((entry) => {
                    const cat = actionCategory(entry.action);
                    const badgeClass = entry.success
                      ? AUDIT_CATEGORY_CLASS[cat]
                      : 'bg-red-50 text-red-700';
                    const absoluteTs = new Date(entry.timestamp).toLocaleString('en-US');
                    const isOpen = expanded.has(entry.id);
                    const detailsId = `${baseId}-entry-${entry.id}`;
                    return (
                      <Fragment key={entry.id}>
                        <tr
                          className={`border-b border-gray-100 transition-colors duration-150 ${
                            entry.success ? 'hover:bg-gray-50/60' : 'bg-red-50/50'
                          } ${isOpen ? 'border-b-0 bg-gray-50/60' : ''}`}
                        >
                          <td className="py-2 pl-3 pr-1 align-top">
                            <button
                              type="button"
                              onClick={() => toggle(entry.id)}
                              aria-expanded={isOpen}
                              aria-controls={isOpen ? detailsId : undefined}
                              aria-label={`${isOpen ? 'Hide' : 'Show'} details of ${actionLabel(entry.action)}, ${absoluteTs}`}
                              className="inline-flex h-8 w-8 items-center justify-center rounded-md text-gray-500 transition-colors duration-150 hover:bg-gray-100 hover:text-gray-900 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-gray-400"
                            >
                              <DisclosureChevron open={isOpen} />
                            </button>
                          </td>
                          <td className="px-4 py-2.5 align-top">
                            <time
                              dateTime={entry.timestamp}
                              title={absoluteTs}
                              aria-label={absoluteTs}
                              className="block whitespace-nowrap text-[12px] tabular-nums text-gray-700"
                            >
                              {formatRelative(entry.timestamp)}
                            </time>
                            <span
                              aria-hidden="true"
                              className="block whitespace-nowrap text-[11px] tabular-nums text-gray-500"
                            >
                              {formatShortDate(entry.timestamp)}
                            </span>
                          </td>
                          <td className="px-4 py-2.5 align-top">
                            <div className="flex min-w-0 flex-wrap items-center gap-1.5">
                              {!entry.success && (
                                <span className="text-[10px] font-bold uppercase tracking-wide text-red-700">
                                  FAILED
                                </span>
                              )}
                              <span
                                title={entry.action}
                                className={`inline-block max-w-full truncate rounded px-1.5 py-0.5 text-[12px] font-medium ${badgeClass}`}
                              >
                                {actionLabel(entry.action)}
                              </span>
                            </div>
                          </td>
                          <td className="px-4 py-2.5 align-top">
                            <div className="truncate text-[12px] leading-5">
                              <AuditChangeSummary details={entry.details} />
                            </div>
                          </td>
                          <td className="px-4 py-2.5 align-top">
                            <ActorCell entry={entry} />
                          </td>
                          <td className="px-4 py-2.5 align-top">
                            <TargetCell entry={entry} onFilterUser={filterByUser} />
                          </td>
                          <td className="px-4 py-2.5 text-right align-top">
                            <SourceCell entry={entry} />
                          </td>
                        </tr>
                        {isOpen ? (
                          <tr
                            id={detailsId}
                            className={`border-b border-gray-100 ${
                              entry.success ? 'bg-gray-50/60' : 'bg-red-50/50'
                            }`}
                          >
                            <td colSpan={7} className="p-0">
                              <div className="sticky left-0 w-[100cqw] px-4 pb-4 pt-1">
                                <EntryDetails entry={entry} />
                              </div>
                            </td>
                          </tr>
                        ) : null}
                      </Fragment>
                    );
                  })}
                </tbody>
              </table>
            </div>
          )}

          {/* Pagination */}
          {hasPages && (
            <div className="flex flex-wrap items-center justify-between gap-2 border-t border-gray-200 px-4 py-2.5">
              <span className="text-[12px] tabular-nums text-gray-500">
                {shownOffset + 1}&ndash;{Math.min(shownOffset + AUDIT_PAGE_SIZE, auditTotal)} of{' '}
                {auditTotal}
              </span>
              <div className="flex flex-wrap items-center gap-2 text-[12px]">
                <button
                  type="button"
                  onClick={() =>
                    setQueryParams({
                      offset: String(Math.max(0, shownOffset - AUDIT_PAGE_SIZE)),
                    })
                  }
                  disabled={auditLoading || shownOffset === 0}
                  className={BUTTON_SECONDARY}
                >
                  Prev
                </button>
                <button
                  type="button"
                  onClick={() => setQueryParams({ offset: String(shownOffset + AUDIT_PAGE_SIZE) })}
                  disabled={auditLoading || shownOffset + AUDIT_PAGE_SIZE >= auditTotal}
                  className={BUTTON_SECONDARY}
                >
                  Next
                </button>
                <PageJump
                  pageCount={Math.ceil(auditTotal / AUDIT_PAGE_SIZE)}
                  disabled={auditLoading}
                  onPageChange={(page) =>
                    setQueryParams({ offset: String(page * AUDIT_PAGE_SIZE) })
                  }
                />
              </div>
            </div>
          )}
        </div>
      ) : null}
    </AdminSection>
  );
}
