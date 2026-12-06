'use client';

import { CHECKBOX } from '@/components/features/admin/adminStyles';
import { useMoney } from '@/lib/hooks/useMoney';
import { SpendCells } from '@/components/features/console-shared/SpendCells';
import { StatusPill } from '@/components/features/console-shared/StatusPill';
import { moneyAmount } from '@/lib/utils/money';
import { isAnomalous } from './lib/anomaly';
import { bandStyle } from './lib/automation';
import { cacheHitRatio, formatHitRatio } from './lib/cacheHit';
import { ROLE_STYLE, STATUS_STYLE } from './ui';
import { NoteIcon } from './UserDetailPanel';
import { LabelChip } from '@/components/features/admin/LabelChip';
import { TagChip } from './TagChip';
import type {
  UserAskQuestionFraction,
  UserAutomationScore,
  UserTurnAverages,
} from '@/lib/api/admin';
import type { CostHistoryPoint, Density, UserRow as User } from './types';
import type { ColumnId } from './lib/columns';
import { userAccountLabel } from '@/lib/utils/userLabel';

interface UserRowProps {
  user: User;
  history: CostHistoryPoint[] | undefined; // 7d
  turns: UserTurnAverages | undefined;
  askQuestion: UserAskQuestionFraction | undefined;
  automation: UserAutomationScore | undefined;
  /** The model-written labels (Users → Portraits); not tags. */
  labels?: string[];
  scoreState: 'idle' | 'loading' | 'loaded';
  pageMedianToday: number;
  density: Density;
  /** Metric columns to render, and the ones that start a column group. */
  visible: Set<ColumnId>;
  groupStarts: Set<ColumnId>;
  expanded: boolean;
  onToggleExpanded: () => void;
  /** A write is running: Approve, Reject and opening another row wait for it. */
  busy?: boolean;
  onApprove: () => void;
  onReject: () => void;
  /**
   * The table has a selection column (its page lists pending users): a
   * pending row gets a checkbox, any other row an empty slot of the same width
   * so the names stay aligned.
   */
  selectable?: boolean;
  selected?: boolean;
  onSelectedChange?: (selected: boolean) => void;
  /** The table has an Organization column. */
  showOrganization?: boolean;
}

// Token counts run large (millions–billions for heavy users); render them
// compactly so the column stays narrow. Intl handles clean rounding (1000 → 1K,
// not 1.0K) and localization. Request counts are smaller and use a plain
// grouped number instead.
const compactTokenFormatter = new Intl.NumberFormat('en', {
  notation: 'compact',
  minimumFractionDigits: 0,
  maximumFractionDigits: 1,
});

function formatCompact(n: number): string {
  return compactTokenFormatter.format(n);
}

function todayCostBucket(cost: number, median: number): string {
  if (median <= 0 || cost < median) return '';
  const ratio = cost / median;
  if (ratio < 3) return 'bg-yellow-50';
  if (ratio < 10) return 'bg-amber-100';
  return 'bg-red-100';
}

// Numeric cells: right-aligned tabular figures; a zero is dimmed so the eye
// lands on the users that actually have activity.
const NUM = 'whitespace-nowrap px-2.5 text-right text-[13px] tabular-nums';
const numTone = (n: number) => (n > 0 ? 'text-gray-900' : 'text-gray-400');

export function UserRow({
  user,
  history,
  turns,
  askQuestion,
  automation,
  labels,
  scoreState,
  pageMedianToday,
  density,
  visible,
  groupStarts,
  expanded,
  onToggleExpanded,
  busy = false,
  onApprove,
  onReject,
  selectable = false,
  selected = false,
  onSelectedChange,
  showOrganization = false,
}: UserRowProps) {
  const money = useMoney();
  const status = STATUS_STYLE[user.status] ?? STATUS_STYLE.active;
  const today = money.amount(user, 'usage_today') ?? 0;
  const month = money.amount(user, 'usage_month') ?? 0;
  const alltime = money.amount(user, 'usage_alltime') ?? 0;
  // Exclude today's data point: cost-history is returned ascending and includes
  // today. The anomaly rule compares today vs the *prior* 7-day average, so we
  // must drop the last point (today) before passing to isAnomalous.
  const todayIso = new Date().toISOString().slice(0, 10);
  const prior = (history ?? [])
    .filter((p) => p.day < todayIso)
    .slice(-7)
    .map((p) => Number(p.cost_usd));
  const anomalous = isAnomalous(Number(user.usage_today_usd), prior);
  const compact = density === 'compact';
  const rowHeight = compact ? 'h-10' : 'h-14';
  const edge = (id: ColumnId) => (groupStarts.has(id) ? 'border-l border-gray-100' : '');
  const cellBucket = todayCostBucket(today, pageMedianToday);
  const input = user.usage_alltime_prompt_tokens ?? null;
  const cacheRead = user.usage_alltime_cache_read_tokens ?? null;
  const hitRatio = cacheHitRatio(cacheRead, input);
  const label = userAccountLabel(user);
  // The identity cell is sticky so it stays in view when the table scrolls
  // sideways; it needs an opaque background that follows the row's state.
  const stickyBg = expanded ? 'bg-gray-50' : 'bg-white group-hover:bg-gray-50';

  return (
    <tr
      onClick={onToggleExpanded}
      aria-expanded={expanded}
      className={`${rowHeight} group ${busy ? 'cursor-progress' : 'cursor-pointer'} border-b border-gray-100 transition-colors hover:bg-gray-50 ${expanded ? 'bg-gray-50' : ''}`}
    >
      <td className={`sticky left-0 z-10 max-w-[12.5rem] py-1.5 pl-3 pr-2.5 ${stickyBg}`}>
        <div className="flex items-center gap-2">
          {selectable &&
            (user.status === 'pending_approval' ? (
              <input
                type="checkbox"
                checked={selected}
                disabled={busy}
                // Selecting is not opening: the row's click expands it.
                onClick={(e) => e.stopPropagation()}
                onChange={(e) => onSelectedChange?.(e.target.checked)}
                aria-label={`Select ${label || user.id}`}
                className={`${CHECKBOX} cursor-pointer disabled:cursor-not-allowed`}
              />
            ) : (
              <span className="h-4 w-4 shrink-0" aria-hidden="true" />
            ))}
          <button
            type="button"
            onClick={(event) => {
              event.stopPropagation();
              onToggleExpanded();
            }}
            aria-expanded={expanded}
            aria-label={`${expanded ? 'Hide' : 'Show'} details of ${label || user.id}`}
            className="-m-1 inline-flex h-6 w-6 shrink-0 items-center justify-center rounded-md text-gray-400 transition hover:bg-gray-200/70 hover:text-gray-600 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-gray-400"
          >
            <svg
              className={`h-3.5 w-3.5 transition-transform ${expanded ? 'rotate-90' : ''}`}
              viewBox="0 0 20 20"
              fill="currentColor"
              aria-hidden="true"
            >
              <path
                fillRule="evenodd"
                d="M7.21 14.77a.75.75 0 01.02-1.06L11.168 10 7.23 6.29a.75.75 0 111.04-1.08l4.5 4.25a.75.75 0 010 1.08l-4.5 4.25a.75.75 0 01-1.06-.02z"
                clipRule="evenodd"
              />
            </svg>
          </button>
          <div className="min-w-0">
            <div className="flex items-center gap-1.5">
              {/* The chips beside it do not shrink, so the name keeps a floor
                  of its own: with a role and a Service chip it was truncated
                  to a bare ellipsis. */}
              <span
                className="min-w-[5.5rem] truncate text-[13px] font-medium text-gray-900"
                title={label}
              >
                {label}
              </span>
              {user.role !== 'free' && (
                <span
                  className={`shrink-0 rounded px-1.5 py-px text-[10px] font-semibold uppercase tracking-wide ${ROLE_STYLE[user.role] ?? ROLE_STYLE.free}`}
                >
                  {user.role}
                </span>
              )}
              {user.admin_note && (
                <span
                  className="inline-flex shrink-0 text-amber-500"
                  title={`Admin note: ${user.admin_note}`}
                  aria-label="Has admin note"
                >
                  <NoteIcon className="h-3.5 w-3.5" />
                </span>
              )}
              {user.is_service_account && (
                <span className="shrink-0 rounded bg-violet-100 px-1.5 py-px text-[10px] font-semibold uppercase tracking-wide text-violet-700">
                  Service
                </span>
              )}
            </div>
            {/* A service account's Name is what the admin called it (the row's
                label is its login name), so it shows in the compact view too. */}
            {(!compact || user.is_service_account) && user.user_name && (
              <div className="truncate text-[12px] text-gray-500" title={user.user_name}>
                {user.user_name}
              </div>
            )}
          </div>
        </div>
      </td>
      <td className="whitespace-nowrap px-2.5 py-1.5">
        <div
          className={`${compact ? 'inline-flex' : 'flex xl:inline-flex'} items-center gap-1.5 align-middle`}
        >
          <StatusPill tone={status} />
          {anomalous && (
            <span
              className="inline-flex items-center rounded-full bg-red-100 px-1.5 py-0.5 text-[11px] font-medium text-red-700"
              title="Anomaly: ≥5x 7d avg"
            >
              ⚠
            </span>
          )}
          {(user.tags ?? []).map((tag) => (
            <TagChip key={tag} name={tag} />
          ))}
        </div>
        {/* Model-written labels only in the comfortable view, on a line of
            their own under the status, as the name has its username under it;
            the compact view keeps rows to one line. */}
        {!compact && labels && labels.length > 0 && <RowLabels labels={labels} />}
        {/* Labelled buttons beside the pill on wide screens, under it when the
            column is narrow; compact rows keep one line with icon buttons. */}
        {user.status === 'pending_approval' && (
          <div
            className={
              compact
                ? 'ml-1 inline-flex gap-1 align-middle'
                : 'mt-1 flex gap-1 xl:ml-1.5 xl:mt-0 xl:inline-flex xl:align-middle'
            }
          >
            <button
              onClick={(e) => {
                e.stopPropagation();
                onApprove();
              }}
              disabled={busy}
              aria-label="Approve"
              title="Approve"
              className="rounded-md bg-emerald-600 px-2 py-0.5 text-[11px] font-semibold text-white transition hover:bg-emerald-700 disabled:cursor-not-allowed disabled:opacity-50"
            >
              {compact ? '✓' : 'Approve'}
            </button>
            <button
              onClick={(e) => {
                e.stopPropagation();
                onReject();
              }}
              disabled={busy}
              aria-label="Reject"
              title="Reject"
              className="rounded-md border border-red-200 bg-white px-2 py-0.5 text-[11px] font-semibold text-red-600 transition hover:bg-red-50 disabled:cursor-not-allowed disabled:opacity-50"
            >
              {compact ? '✕' : 'Reject'}
            </button>
          </div>
        )}
      </td>
      {showOrganization && (
        <td className="max-w-[12rem] px-2.5 py-1.5 text-[13px]">
          {user.organization ? (
            <>
              <div className="truncate text-gray-700" title={user.organization.name}>
                {user.organization.name}
              </div>
              {(user.organization.role === 'admin' || user.organization.status === 'suspended') && (
                <div className="text-[11px] text-gray-500">
                  {user.organization.role === 'admin' ? 'Administrator' : null}
                  {user.organization.role === 'admin' && user.organization.status === 'suspended'
                    ? ' · '
                    : null}
                  {/* The account can be active while the gateway refuses it: this says why. */}
                  {user.organization.status === 'suspended' ? (
                    <span
                      className="text-amber-700"
                      title={
                        user.role === 'admin'
                          ? 'The organization is suspended. The admin role keeps this account working.'
                          : 'The organization is suspended: the gateway refuses this account.'
                      }
                    >
                      suspended
                    </span>
                  ) : null}
                </div>
              )}
            </>
          ) : (
            <Dash />
          )}
        </td>
      )}
      <SpendCells
        today={{
          amount: today,
          text: money.value(user, 'usage_today', { maximumFractionDigits: 2 }),
        }}
        trend={(history ?? []).map((point) => moneyAmount(point, 'cost'))}
        trendLabel="7-day cost trend"
        month={{
          amount: month,
          text: money.value(user, 'usage_month', { maximumFractionDigits: 2 }),
        }}
        alltime={{
          amount: alltime,
          text: money.value(user, 'usage_alltime', { maximumFractionDigits: 2 }),
        }}
        shows={(column) => visible.has(column)}
        cellClass={(column) =>
          column === 'today' ? `${cellBucket} ${edge('today')}` : edge(column)
        }
      />
      {visible.has('requests') && (
        <td
          className={`${NUM} ${numTone(user.usage_alltime_requests ?? 0)} ${edge('requests')}`}
          title={
            user.usage_alltime_requests == null
              ? 'All-time requests not available'
              : `${user.usage_alltime_requests.toLocaleString()} requests (all-time)`
          }
        >
          {user.usage_alltime_requests == null ? (
            <Dash />
          ) : (
            user.usage_alltime_requests.toLocaleString()
          )}
        </td>
      )}
      {visible.has('tokens') && (
        <TokenTotalCell value={user.usage_alltime_tokens} noun="tokens" edge={edge('tokens')} />
      )}
      {visible.has('input') && (
        <TokenTotalCell value={input} noun="input tokens" edge={edge('input')} />
      )}
      {visible.has('output') && (
        <TokenTotalCell
          value={user.usage_alltime_completion_tokens ?? null}
          noun="output tokens"
          edge={edge('output')}
        />
      )}
      {visible.has('cacheHit') && (
        <td
          className={`${NUM} text-gray-700 ${edge('cacheHit')}`}
          title={
            hitRatio != null
              ? `≈ ${(cacheRead ?? 0).toLocaleString()} of ${(input ?? 0).toLocaleString()} input tokens read from a prompt cache (all-time)`
              : input === 0
                ? 'No input tokens yet'
                : input != null && cacheRead != null && cacheRead > input
                  ? `${cacheRead.toLocaleString()} cache reads exceed the ${input.toLocaleString()} input tokens recorded, so no ratio is shown`
                  : 'Cache hit ratio not available'
          }
        >
          {hitRatio == null ? (
            <Dash />
          ) : (
            <>
              <span className="text-gray-500">≈</span>
              {formatHitRatio(hitRatio)}
            </>
          )}
        </td>
      )}
      {visible.has('avgTurns') && (
        <td className={`${NUM} text-gray-700 ${edge('avgTurns')}`}>
          {turns?.avg_turns != null ? turns.avg_turns.toFixed(1) : <Dash />}
        </td>
      )}
      {visible.has('avgUserTurns') && (
        <td className={`${NUM} text-gray-700 ${edge('avgUserTurns')}`}>
          {turns?.avg_user_turns != null ? turns.avg_user_turns.toFixed(1) : <Dash />}
        </td>
      )}
      {visible.has('askQuestion') && (
        <td
          className={`${NUM} text-gray-700 ${edge('askQuestion')}`}
          title={
            askQuestion?.ask_question_fraction != null
              ? `${askQuestion.n_ask_requests.toLocaleString()} of ${askQuestion.n_requests.toLocaleString()} opening requests (first 5 turns) offer an ask-question tool`
              : undefined
          }
        >
          {askQuestion?.ask_question_fraction != null ? (
            `${(askQuestion.ask_question_fraction * 100).toFixed(0)}%`
          ) : (
            <Dash />
          )}
        </td>
      )}
      {visible.has('automation') && (
        <td className={`whitespace-nowrap px-2.5 pr-3 text-right text-sm ${edge('automation')}`}>
          {automation ? (
            <span
              className={`inline-flex items-center rounded-full px-1.5 py-0.5 text-[11px] font-medium tabular-nums ring-1 ring-inset ${bandStyle(automation.band).chip}`}
              title={`${bandStyle(automation.band).label} · score ${automation.score.toFixed(2)} · confidence ${automation.confidence.toFixed(2)}${automation.insufficient_data ? ' · insufficient data' : ''}`}
            >
              {automation.score.toFixed(2)}
            </span>
          ) : scoreState === 'loading' ? (
            <span className="inline-block h-3 w-3 animate-spin rounded-full border-2 border-gray-200 border-t-gray-900" />
          ) : scoreState === 'loaded' ? (
            <Dash />
          ) : null}
        </td>
      )}
    </tr>
  );
}

function Dash() {
  return <span className="text-gray-300">—</span>;
}

/** The most labels a row shows; the rest are counted, and named on hover. */
export const ROW_LABEL_LIMIT = 3;

/** An account's labels as the second line of its status cell. */
function RowLabels({ labels }: { labels: string[] }) {
  const shown = labels.slice(0, ROW_LABEL_LIMIT);
  const rest = labels.slice(ROW_LABEL_LIMIT);
  return (
    <div className="mt-0.5 flex items-center gap-1" aria-label="Labels">
      {shown.map((label) => (
        <LabelChip key={`label-${label}`} label={label} />
      ))}
      {rest.length > 0 && (
        <span
          className="inline-flex items-center rounded-full border border-dashed border-violet-300 px-1.5 py-0.5 text-[11px] font-medium text-violet-600"
          title={rest.join(', ')}
        >
          +{rest.length}
        </span>
      )}
    </div>
  );
}

/** An all-time token total, compact, with the exact count on hover. */
function TokenTotalCell({
  value,
  noun,
  edge,
}: {
  value: number | null;
  /** What is counted, e.g. "input tokens". */
  noun: string;
  /** The column group's left rule, if the column starts one. */
  edge: string;
}) {
  return (
    <td
      className={`${NUM} ${numTone(value ?? 0)} ${edge}`}
      title={
        value == null
          ? `All-time ${noun} not available`
          : `${value.toLocaleString()} ${noun} (all-time)`
      }
    >
      {value == null ? <Dash /> : formatCompact(value)}
    </td>
  );
}
