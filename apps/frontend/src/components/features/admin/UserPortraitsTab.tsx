'use client';

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import Link from 'next/link';

import {
  getUserPortraitDay,
  getUserPortraitSettings,
  listUserPortraitRuns,
  runUserPortraits,
  updateUserPortraitSettings,
  type UserPortrait,
  type UserPortraitDay,
  type UserPortraitRun,
  type UserPortraitSettings,
} from '@/lib/api/admin';
import { useVisiblePolling } from '@/lib/hooks/useVisiblePolling';
import { getErrorMessage } from '@/lib/utils/errors';

import { AdminEmptyState, AdminLoading, AdminNotice } from './AdminPrimitives';
import {
  BUTTON_PRIMARY,
  BUTTON_SECONDARY,
  CHECKBOX,
  CONTROL,
  FIELD_HINT,
  FORM_LABEL,
  NOTICE_ACTION,
  SECTION,
} from './adminStyles';
import { Select } from '@/components/ui/Select';
import { useConfirmAction } from './confirm/useConfirmAction';
import { UserPortraitCard } from './UserPortraitCard';

/** How often a running scan's progress is read again. */
const POLL_MS = 5000;

const USAGE_INSIGHTS_SETTINGS = '/dashboard/admin/settings?tab=analytics';

type RiskFilter = 'all' | 'flagged' | 'high';

const RISK_RANK: Record<string, number> = { high: 3, medium: 2, low: 1, none: 0 };

function tokensOf(p: UserPortrait): number {
  return (p.stats?.prompt_tokens ?? 0) + (p.stats?.completion_tokens ?? 0);
}

/** The orders the list can take. Each key reads a number (or text) from a portrait. */
const SORTS = {
  risk: { label: 'Risk', value: (p: UserPortrait) => (p.risk ? (RISK_RANK[p.risk] ?? 0) : -1) },
  cost: { label: 'Spend', value: (p: UserPortrait) => p.stats?.cost_usd ?? 0 },
  requests: { label: 'Requests', value: (p: UserPortrait) => p.stats?.requests ?? 0 },
  tokens: { label: 'Tokens', value: tokensOf },
  errors: { label: 'Errors', value: (p: UserPortrait) => p.stats?.errors ?? 0 },
  tool_requests: {
    label: 'Requests with tool calls',
    value: (p: UserPortrait) => p.stats?.tool_requests ?? 0,
  },
  sessions: { label: 'Sessions', value: (p: UserPortrait) => p.stats?.sessions ?? 0 },
  active_hours: { label: 'Active hours', value: (p: UserPortrait) => p.stats?.active_hours ?? 0 },
  account: {
    label: 'Account',
    value: (p: UserPortrait) => (p.email || p.user_name || p.user_id).toLowerCase(),
  },
  generated_at: { label: 'Written', value: (p: UserPortrait) => p.generated_at ?? '' },
} satisfies Record<string, { label: string; value: (p: UserPortrait) => number | string }>;

export type PortraitSort = keyof typeof SORTS;

/**
 * The portraits in the chosen order. Text sorts A→Z when ascending, numbers
 * small→large; ties fall back to spend (most first), then the account id, so
 * the order is stable between polls.
 */
export function sortPortraits(
  portraits: UserPortrait[],
  sort: PortraitSort,
  direction: 'asc' | 'desc',
): UserPortrait[] {
  const read = SORTS[sort].value;
  const sign = direction === 'asc' ? 1 : -1;
  const compare = (a: number | string, b: number | string) =>
    typeof a === 'string' || typeof b === 'string' ? String(a).localeCompare(String(b)) : a - b;
  return [...portraits].sort(
    (a, b) =>
      sign * compare(read(a), read(b)) ||
      (b.stats?.cost_usd ?? 0) - (a.stats?.cost_usd ?? 0) ||
      a.user_id.localeCompare(b.user_id),
  );
}

function todayUtc(): string {
  return new Date().toISOString().slice(0, 10);
}

function isRunning(run: UserPortraitRun | null | undefined): boolean {
  return !!run && !!run.started_at && !run.finished_at;
}

function runLine(run: UserPortraitRun | null): string {
  if (!run) return 'No account has crossed the line this day yet.';
  const who = run.triggered_by === 'schedule' ? 'the sweep' : 'an administrator';
  const counts = `${run.users_done} of ${run.users_total} accounts over the line portrayed${
    run.users_failed ? `, ${run.users_failed} failed` : ''
  }`;
  if (isRunning(run)) return `Portraying… ${counts} (started by ${who}).`;
  const when = run.finished_at ? new Date(run.finished_at).toLocaleString('en-US') : '';
  return `Last sweep ${when}: ${counts} (by ${who}).${run.error ? ` ${run.error}` : ''}`;
}

/** The sweep's settings: on/off, the spend line, the daily cap, the model. */
function ScheduleSettings({
  settings,
  onSaved,
}: {
  settings: UserPortraitSettings;
  onSaved: (s: UserPortraitSettings) => void;
}) {
  const writes = useConfirmAction();
  const [enabled, setEnabled] = useState(settings.enabled);
  const [minCost, setMinCost] = useState(String(settings.min_daily_cost));
  const [maxUsers, setMaxUsers] = useState(String(settings.max_users));
  const [model, setModel] = useState(settings.model_override ?? '');
  // An external agent writes the portraits: the gateway model does not apply.
  const viaAgent = settings.engine === 'agent';
  const [error, setError] = useState<string | null>(null);

  const costNumber = Number(minCost);
  const maxNumber = Number(maxUsers);
  const invalid =
    minCost.trim() === '' || !Number.isFinite(costNumber) || costNumber < 0.01 || costNumber > 10000
      ? 'Daily spend must be between $0.01 and $10,000.'
      : !Number.isInteger(maxNumber) || maxNumber < 1 || maxNumber > 1000
        ? 'Accounts must be 1–1000.'
        : null;
  const changed =
    enabled !== settings.enabled ||
    costNumber !== settings.min_daily_cost ||
    maxNumber !== settings.max_users ||
    model.trim() !== (settings.model_override ?? '');

  const save = async () => {
    if (invalid || !changed) return;
    setError(null);
    const failure = await writes.perform({
      run: async () => {
        onSaved(
          await updateUserPortraitSettings({
            enabled,
            min_daily_cost: costNumber,
            max_users: maxNumber,
            model_override: model.trim(),
          }),
        );
      },
    });
    setError(failure);
  };

  return (
    <div className={SECTION}>
      <div className="flex flex-wrap items-end gap-4">
        <label className="flex items-center gap-2 pb-1.5 text-[13px] text-gray-700">
          <input
            type="checkbox"
            className={CHECKBOX}
            checked={enabled}
            onChange={(e) => setEnabled(e.target.checked)}
          />
          Portray accounts
        </label>
        <div>
          <label className={FORM_LABEL} htmlFor="portrait-min-cost">
            Daily spend ($)
          </label>
          <input
            id="portrait-min-cost"
            type="number"
            min={0.01}
            step={0.01}
            className={`${CONTROL} w-24`}
            value={minCost}
            onChange={(e) => setMinCost(e.target.value)}
          />
        </div>
        <div>
          <label className={FORM_LABEL} htmlFor="portrait-max">
            Accounts per day
          </label>
          <input
            id="portrait-max"
            type="number"
            min={1}
            max={1000}
            className={`${CONTROL} w-24`}
            value={maxUsers}
            onChange={(e) => setMaxUsers(e.target.value)}
          />
        </div>
        <div className="min-w-[12rem] flex-1">
          <label className={FORM_LABEL} htmlFor="portrait-model">
            Model
          </label>
          <input
            id="portrait-model"
            className={`${CONTROL} w-full`}
            placeholder={
              viaAgent
                ? 'Not used: an agent writes the portraits'
                : `Usage Insights model (${settings.effective_model})`
            }
            title={
              viaAgent
                ? 'The portraits model applies only when Usage Insights runs through this gateway'
                : undefined
            }
            value={model}
            onChange={(e) => setModel(e.target.value)}
          />
        </div>
        <button
          type="button"
          className={BUTTON_PRIMARY}
          disabled={!changed || !!invalid || writes.busy}
          onClick={() => void save()}
        >
          {writes.busy ? 'Saving…' : 'Save'}
        </button>
      </div>
      <p className={FIELD_HINT}>
        When an account&apos;s spend for the UTC day reaches the line, the next sweep (every 10
        minutes) portrays it once for that day: a random sample of its user turns so far is sent to{' '}
        {viaAgent ? (
          <>
            the agent <span className="font-mono">{settings.effective_model}</span> on this host,
            under the account it is signed in with
          </>
        ) : (
          <>{settings.effective_model} through this gateway, using the Usage Insights API key</>
        )}{' '}
        {'('}
        <Link href={USAGE_INSIGHTS_SETTINGS} className={NOTICE_ACTION}>
          Admin → Settings → Usage Insights
        </Link>{' '}
        chooses which). Accounts cross at different times, so the calls spread out over the day.
        Portraits are shown only to administrators, never to the account. Settings changes and
        manual runs are recorded in the audit log.
      </p>
      {invalid && changed && <p className="mt-2 text-[12px] text-red-600">{invalid}</p>}
      {error && (
        <div className="mt-2">
          <AdminNotice>{error}</AdminNotice>
        </div>
      )}
      {!settings.api_key_configured && (
        <div className="mt-2">
          <AdminNotice tone="warning">
            {settings.engine_problem ? (
              `No portrait can be written: ${settings.engine_problem}`
            ) : (
              <>
                No analysis API key is set, so no portrait can be written. Add one in{' '}
                <Link href={USAGE_INSIGHTS_SETTINGS} className={NOTICE_ACTION}>
                  Admin → Settings → Usage Insights
                </Link>
                .
              </>
            )}
          </AdminNotice>
        </div>
      )}
    </div>
  );
}

/**
 * Admin → Users → Portraits: a portrait of each account whose spend for the
 * UTC day reached the line, written by a model this gateway serves from a
 * sample of that day's prompts. Administrators only.
 */
export function UserPortraitsTab() {
  const [settings, setSettings] = useState<UserPortraitSettings | null>(null);
  const [runs, setRuns] = useState<UserPortraitRun[]>([]);
  const [data, setData] = useState<UserPortraitDay | null>(null);
  const [day, setDay] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [runError, setRunError] = useState<string | null>(null);
  const [starting, setStarting] = useState(false);
  const [force, setForce] = useState(false);
  const [risk, setRisk] = useState<RiskFilter>('all');
  const [query, setQuery] = useState('');
  const [sort, setSort] = useState<PortraitSort>('risk');
  const [direction, setDirection] = useState<'asc' | 'desc'>('desc');
  // Only the latest read may land: a poll of the day shown before is dropped.
  const generation = useRef(0);

  const load = useCallback(async (which: string | null, quiet = false) => {
    const mine = ++generation.current;
    if (!quiet) setLoading(true);
    try {
      const [s, r, d] = await Promise.all([
        getUserPortraitSettings(),
        listUserPortraitRuns(),
        getUserPortraitDay(which ?? undefined),
      ]);
      if (mine !== generation.current) return;
      setSettings(s);
      setRuns(r);
      setData(d);
      setDay(d.day);
      setError(null);
    } catch (e) {
      if (mine === generation.current) setError(getErrorMessage(e));
    } finally {
      if (mine === generation.current) setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load(null);
    return () => {
      generation.current += 1;
    };
  }, [load]);

  // A running scan: read its progress (and the portraits it wrote) again.
  const running = isRunning(data?.run);
  const poll = useCallback(() => load(day, true), [load, day]);
  useVisiblePolling(poll, POLL_MS, running && day !== null && !loading);

  const runNow = async () => {
    if (!day) return;
    setStarting(true);
    setRunError(null);
    try {
      await runUserPortraits({ day, force });
      await load(day, true);
    } catch (e) {
      setRunError(getErrorMessage(e));
    } finally {
      setStarting(false);
    }
  };

  const shown = useMemo(() => {
    const q = query.trim().toLowerCase();
    const matching = (data?.portraits ?? []).filter((p) => {
      if (risk === 'flagged' && (!p.risk || p.risk === 'none')) return false;
      if (risk === 'high' && p.risk !== 'high') return false;
      if (!q) return true;
      return [p.email, p.user_name, p.user_id, p.portrait, p.summary, ...p.topics, ...p.labels]
        .filter(Boolean)
        .some((text) => (text as string).toLowerCase().includes(q));
    });
    return sortPortraits(matching, sort, direction);
  }, [data, risk, query, sort, direction]);

  const counts = useMemo(() => {
    const all = data?.portraits ?? [];
    return {
      flagged: all.filter((p) => p.risk && p.risk !== 'none').length,
      high: all.filter((p) => p.risk === 'high').length,
    };
  }, [data]);

  // Days to pick from: every scanned day, plus the selected and yesterday.
  const dayOptions = useMemo(() => {
    const days = new Set(runs.map((r) => r.day));
    if (day) days.add(day);
    days.add(todayUtc());
    return [...days].sort().reverse();
  }, [runs, day]);

  if (loading && !data) return <AdminLoading />;

  return (
    <div className="space-y-4">
      <div>
        <h2 className="text-xl font-semibold tracking-tight text-gray-900">Portraits</h2>
        <p className="mt-1 text-sm text-gray-500">
          A model-written picture of each account that spends over the line in a day: who it appears
          to be, what it did that day, and anything that looks risky. Only administrators see these.
        </p>
      </div>

      {error && <AdminNotice>{error}</AdminNotice>}
      {settings && <ScheduleSettings settings={settings} onSaved={setSettings} />}

      <div className={`${SECTION} space-y-2`}>
        <div className="flex flex-wrap items-end gap-3">
          <div>
            <label className={FORM_LABEL} htmlFor="portrait-day">
              Day (UTC)
            </label>
            <Select
              id="portrait-day"
              aria-label="Day (UTC)"
              className="w-40"
              value={day ?? ''}
              onValueChange={(value) => void load(value)}
              options={dayOptions.map((d) => ({ value: d, label: d }))}
            />
          </div>
          <div className="flex flex-wrap items-center gap-2 pb-1.5">
            <label className="flex items-center gap-2 text-[12px] text-gray-600">
              <input
                type="checkbox"
                className={CHECKBOX}
                checked={force}
                disabled={!settings?.api_key_configured}
                onChange={(e) => setForce(e.target.checked)}
              />
              Rewrite existing portraits
            </label>
            {!settings?.api_key_configured && (
              <span className="text-[12px] text-amber-700">No analysis API key is configured.</span>
            )}
          </div>
          <button
            type="button"
            className={BUTTON_SECONDARY}
            disabled={!day || starting || running || !settings?.api_key_configured}
            onClick={() => void runNow()}
          >
            {starting ? 'Starting…' : running ? 'Portraying…' : 'Portray this day now'}
          </button>
        </div>
        <p className="text-[12px] text-gray-500" suppressHydrationWarning>
          {runLine(data?.run ?? null)}
        </p>
        {runError && <AdminNotice>{runError}</AdminNotice>}
      </div>

      <div className="flex flex-wrap items-center gap-2">
        <div className="flex flex-wrap items-center gap-2">
          {(
            [
              ['all', `All (${data?.portraits.length ?? 0})`],
              ['flagged', `Flagged (${counts.flagged})`],
              ['high', `High risk (${counts.high})`],
            ] as const
          ).map(([value, label]) => (
            <button
              key={value}
              type="button"
              aria-pressed={risk === value}
              onClick={() => setRisk(value)}
              className={`h-8 rounded-md border border-gray-200 px-3 text-[12px] font-medium transition ${
                risk === value
                  ? 'bg-gray-900 text-white'
                  : 'bg-white text-gray-600 hover:bg-gray-50'
              }`}
            >
              {label}
            </button>
          ))}
        </div>
        <div className="flex items-center gap-2 sm:ml-auto">
          <label className="flex items-center gap-1.5 whitespace-nowrap text-[12px] text-gray-600">
            Sort by
            <Select
              aria-label="Sort portraits by"
              className="w-48"
              value={sort}
              onValueChange={(next) => {
                setSort(next);
                // Text reads best A→Z; every number, largest first.
                setDirection(next === 'account' ? 'asc' : 'desc');
              }}
              options={(Object.keys(SORTS) as PortraitSort[]).map((key) => ({
                value: key,
                label: SORTS[key].label,
              }))}
            />
          </label>
          <button
            type="button"
            className={BUTTON_SECONDARY}
            aria-label={
              direction === 'desc'
                ? 'Descending: click for ascending'
                : 'Ascending: click for descending'
            }
            title={direction === 'desc' ? 'Descending' : 'Ascending'}
            onClick={() => setDirection((d) => (d === 'desc' ? 'asc' : 'desc'))}
          >
            {direction === 'desc' ? '↓' : '↑'}
          </button>
        </div>
        <input
          type="search"
          aria-label="Search portraits"
          placeholder="Search account, label, topic or text"
          className={`${CONTROL} w-full sm:w-64`}
          value={query}
          onChange={(e) => setQuery(e.target.value)}
        />
      </div>

      {shown.length === 0 ? (
        <AdminEmptyState title="No portraits">
          {data?.portraits.length
            ? 'Nothing matches the filter.'
            : 'No account has a portrait for this day yet.'}
        </AdminEmptyState>
      ) : (
        <div className="space-y-3">
          {shown.map((p) => (
            <UserPortraitCard key={`${p.user_id}-${p.day}`} portrait={p} />
          ))}
        </div>
      )}
    </div>
  );
}
