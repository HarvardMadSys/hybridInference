'use client';

import { useMoney } from '@/lib/hooks/useMoney';
import { useEffect, useId, useState, type ReactNode } from 'react';
import { useApiKeys, useRecentRequests } from '@/lib/hooks';
import { DragScrollArea } from '@/components/ui/DragScrollArea';
import { InlineErrorText } from '@/components/ui/InlineErrorText';
import type { RecentRequestItem } from '@/lib/api/user';
import { formatRouteWiseDecision } from '@/lib/utils/routewise';
import { isModelQueuedRequest } from '@/lib/utils/requestOutcome';
import { useT, type Translate } from '@/components/providers/useT';
import { useFormatter, type Formatter } from '@/lib/i18n/useFormatter';
import { fill } from '@/lib/utils/interpolate';
import { Select } from '@/components/ui/Select';
import { adapterLabel } from '@/lib/utils/adapterLabel';

const PAGE_SIZE = 20;

function StatusBadge({
  code,
  queued,
  t,
}: {
  code: number | null | undefined;
  /** A "model queued" answer: a wait for capacity, not a failed request. */
  queued: boolean;
  t: Translate;
}) {
  if (code == null) return <span className="text-gray-500">—</span>;
  const isSuccess = code >= 200 && code < 400;
  return (
    <span
      className={`inline-flex items-center rounded-full px-2 py-0.5 text-xs font-medium ${
        isSuccess
          ? 'bg-emerald-50 text-emerald-700 ring-1 ring-inset ring-emerald-600/20'
          : queued
            ? 'bg-violet-50 text-violet-700 ring-1 ring-inset ring-violet-600/20'
            : 'bg-red-50 text-red-700 ring-1 ring-inset ring-red-600/20'
      }`}
    >
      {code}
      {queued ? ` · ${t('dashboard.requests.badge_queued', 'queued')}` : ''}
    </span>
  );
}

function formatTimestamp(iso: string, t: Translate, fmt: Formatter): string {
  const d = new Date(iso);
  const now = new Date();
  const diffMs = now.getTime() - d.getTime();
  const diffMin = Math.floor(diffMs / 60000);

  if (diffMin < 1) return t('dashboard.requests.just_now', 'just now');
  if (diffMin < 60) {
    return fill(t('dashboard.requests.minutes_ago', '{n}m ago'), { n: String(diffMin) });
  }

  const diffHr = Math.floor(diffMin / 60);
  if (diffHr < 24) {
    return fill(t('dashboard.requests.hours_ago', '{n}h ago'), { n: String(diffHr) });
  }

  const diffDays = Math.floor(diffHr / 24);
  if (diffDays < 7) {
    return fill(t('dashboard.requests.days_ago', '{n}d ago'), { n: String(diffDays) });
  }

  return fmt.date(d, { month: 'short', day: 'numeric' });
}

function formatTokens(n: number | null | undefined, fmt: Formatter): string {
  if (n == null) return '—';
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(1)}M`;
  if (n >= 1_000) return `${(n / 1_000).toFixed(1)}k`;
  return fmt.number(n);
}

function formatLatency(latencyMs: number | null | undefined, fmt: Formatter): string {
  if (latencyMs == null) return '—';
  if (latencyMs >= 1000) return `${(latencyMs / 1000).toFixed(1)}s`;
  return `${fmt.number(Math.round(latencyMs))}ms`;
}

function DetailStat({ label, value }: { label: string; value: ReactNode }): JSX.Element {
  return (
    <div className="rounded-xl bg-white/90 px-2.5 py-2 shadow-sm ring-1 ring-inset ring-gray-200 sm:px-3 sm:py-3">
      <div className="text-[11px] font-medium uppercase tracking-[0.14em] text-gray-500">
        {label}
      </div>
      <div className="mt-1 break-words text-sm font-semibold text-gray-900">{value}</div>
    </div>
  );
}

/** A compact Copy button for a value that overflows on a narrow screen. */
function CopyButton({ value, label }: { value: string; label: string }): JSX.Element {
  const t = useT();
  const [copied, setCopied] = useState(false);
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(value);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1500);
    } catch {
      // No clipboard on a plain-http console: the id is still selectable.
    }
  };
  const shownLabel = copied ? t('dashboard.requests.copied', 'Copied') : label;
  return (
    <button
      type="button"
      onClick={() => void copy()}
      title={shownLabel}
      aria-label={shownLabel}
      className="inline-flex h-7 w-7 shrink-0 items-center justify-center rounded-md text-gray-500 transition hover:bg-gray-100 hover:text-gray-700 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-gray-400"
    >
      {copied ? (
        <svg
          aria-hidden="true"
          className="h-3.5 w-3.5 text-green-600"
          fill="none"
          viewBox="0 0 24 24"
          stroke="currentColor"
        >
          <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M5 13l4 4L19 7" />
        </svg>
      ) : (
        <svg
          aria-hidden="true"
          className="h-3.5 w-3.5"
          fill="none"
          viewBox="0 0 24 24"
          stroke="currentColor"
        >
          <path
            strokeLinecap="round"
            strokeLinejoin="round"
            strokeWidth={2}
            d="M8 16H6a2 2 0 01-2-2V6a2 2 0 012-2h8a2 2 0 012 2v2m-6 12h8a2 2 0 002-2v-8a2 2 0 00-2-2h-8a2 2 0 00-2 2v8a2 2 0 002 2z"
          />
        </svg>
      )}
    </button>
  );
}

function RequestRow({
  req,
  keyLabel,
}: {
  req: RecentRequestItem;
  /** How the account names the key the request was made with, if any. */
  keyLabel: string | null;
}) {
  const money = useMoney();
  const t = useT();
  const fmt = useFormatter();
  const [expanded, setExpanded] = useState(false);
  const detailsId = useId();
  const cachedTokens = req.cache_read_tokens ?? null;
  const isEmbedding = req.request_type === 'embedding';
  // The model was waiting for capacity and nothing ran: not a failure.
  const isModelQueued = isModelQueuedRequest(req);
  const routewiseDecision = formatRouteWiseDecision(req);

  const throughputTps =
    req.stream &&
    req.completion_tokens != null &&
    req.completion_tokens > 1 &&
    req.ttft_ms != null &&
    req.latency_ms != null &&
    req.latency_ms > req.ttft_ms
      ? ((req.completion_tokens - 1) * 1000) / (req.latency_ms - req.ttft_ms)
      : null;

  return (
    <>
      <tr
        className="border-b border-gray-100 hover:bg-gray-50/60 cursor-pointer transition-colors last:border-b-0"
        onClick={() => setExpanded(!expanded)}
      >
        <td className="py-3 pl-4 pr-3 text-sm sm:pl-6">
          <div className="flex items-center gap-2">
            {/* The keyboard's way to open the row. The negative margins keep the
                layout of the bare chevron while giving it a larger target. */}
            <button
              type="button"
              onClick={(event) => {
                // The row has its own click handler: toggle once, not twice.
                event.stopPropagation();
                setExpanded(!expanded);
              }}
              aria-expanded={expanded}
              aria-controls={expanded ? detailsId : undefined}
              aria-label={fill(
                expanded
                  ? t('dashboard.requests.hide_details', 'Hide details of {model}, {time}')
                  : t('dashboard.requests.show_details', 'Show details of {model}, {time}'),
                { model: req.model_id, time: fmt.dateTime(req.timestamp) },
              )}
              className="-mx-1.5 -my-0.5 inline-flex h-6 w-6 shrink-0 items-center justify-center rounded-md text-gray-500 transition-colors hover:bg-gray-100 hover:text-gray-900 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-gray-400"
            >
              <svg
                aria-hidden="true"
                className={`h-3 w-3 shrink-0 transition-transform ${expanded ? 'rotate-90' : ''}`}
                fill="none"
                viewBox="0 0 24 24"
                stroke="currentColor"
              >
                <path
                  strokeLinecap="round"
                  strokeLinejoin="round"
                  strokeWidth={2}
                  d="M9 5l7 7-7 7"
                />
              </svg>
            </button>
            <span
              className="block max-w-[180px] truncate font-medium text-gray-900 sm:max-w-[260px]"
              title={req.model_id}
            >
              {req.model_id}
            </span>
            {isEmbedding && (
              <span className="inline-flex items-center rounded-md bg-violet-50 px-1.5 py-0.5 text-[10px] font-medium text-violet-700 ring-1 ring-inset ring-violet-600/20">
                {t('dashboard.requests.badge_embedding', 'embedding')}
              </span>
            )}
            {req.stream && (
              <span className="inline-flex items-center rounded-md bg-blue-50 px-1.5 py-0.5 text-[10px] font-medium text-blue-700 ring-1 ring-inset ring-blue-600/20">
                {t('dashboard.requests.badge_stream', 'stream')}
              </span>
            )}
          </div>
          {req.error && (
            <InlineErrorText message={req.error} tone={isModelQueued ? 'queued' : 'error'} />
          )}
        </td>
        <td className="whitespace-nowrap px-3 py-3 text-sm">
          <StatusBadge code={req.status_code} queued={isModelQueued} t={t} />
        </td>
        <td className="whitespace-nowrap px-3 py-3 text-sm tabular-nums text-gray-600">
          <div className="flex items-center gap-1">
            <span className="text-gray-500">↑</span>
            {formatTokens(req.prompt_tokens, fmt)}
            <span className="mx-0.5 text-gray-300">/</span>
            <span className="text-gray-500">↓</span>
            {formatTokens(req.completion_tokens, fmt)}
            {req.reasoning_tokens != null && req.reasoning_tokens > 0 && (
              <>
                <span className="mx-0.5 text-gray-300">/</span>
                <span
                  className="inline-flex items-center rounded bg-purple-50 px-1 text-[10px] font-medium text-purple-700"
                  title={fill(
                    t('dashboard.requests.reasoning_tokens', '{count} reasoning tokens'),
                    {
                      count: fmt.number(req.reasoning_tokens),
                    },
                  )}
                >
                  R {formatTokens(req.reasoning_tokens, fmt)}
                </span>
              </>
            )}
            {cachedTokens != null && cachedTokens > 0 && (
              <>
                <span className="mx-0.5 text-gray-300">/</span>
                <span
                  className="inline-flex items-center rounded bg-amber-50 px-1 text-[10px] font-medium text-amber-700"
                  title={fill(
                    cachedTokens === 1
                      ? t('dashboard.requests.cached_tokens_one', '{count} cached token')
                      : t('dashboard.requests.cached_tokens_other', '{count} cached tokens'),
                    { count: fmt.number(cachedTokens) },
                  )}
                >
                  C {formatTokens(cachedTokens, fmt)}
                </span>
              </>
            )}
          </div>
        </td>
        <td className="whitespace-nowrap px-3 py-3 text-right text-sm tabular-nums text-gray-600">
          {money.requestCost(req, true)}
        </td>
        <td className="whitespace-nowrap py-3 pl-3 pr-4 text-right text-xs text-gray-500 sm:pr-6">
          <span title={fmt.dateTime(req.timestamp)}>{formatTimestamp(req.timestamp, t, fmt)}</span>
        </td>
      </tr>
      {expanded && (
        <tr id={detailsId} className="border-b border-gray-100 bg-gray-50/40 last:border-b-0">
          <td colSpan={5} className="p-0">
            {/* As wide as the visible part of the table and pinned to its left
                edge: on a phone the table scrolls sideways, and the details
                would otherwise run off past the right edge of the screen. */}
            <div className="sticky left-0 w-[100cqw] px-4 py-3">
              <div className="rounded-2xl bg-gradient-to-br from-slate-50 via-white to-gray-50 p-4 shadow-sm ring-1 ring-inset ring-gray-200">
                <div className="flex flex-col gap-3 border-b border-gray-200/80 pb-4 sm:flex-row sm:items-start sm:justify-between">
                  <div className="min-w-0">
                    <div className="text-[11px] font-medium uppercase tracking-[0.18em] text-gray-500">
                      {t('dashboard.requests.details', 'Request Details')}
                    </div>
                    <div className="mt-2 flex items-center gap-1">
                      <span className="min-w-0 break-all font-mono text-sm text-gray-700">
                        {req.request_id}
                      </span>
                      <CopyButton
                        value={req.request_id}
                        label={t('dashboard.requests.copy_id', 'Copy request ID')}
                      />
                    </div>
                  </div>
                  <div className="inline-flex w-fit items-center rounded-full bg-white px-2.5 py-1 text-[11px] font-medium text-gray-600 shadow-sm ring-1 ring-inset ring-gray-200">
                    {adapterLabel(req.provider)}
                  </div>
                </div>

                <div className="mt-4 grid grid-cols-2 gap-3 sm:grid-cols-2 xl:grid-cols-4">
                  <DetailStat label={t('dashboard.requests.model', 'Model')} value={req.model_id} />
                  <DetailStat
                    label={t('dashboard.requests.latency', 'Latency')}
                    value={formatLatency(req.latency_ms, fmt)}
                  />
                  <DetailStat label="TTFT" value={formatLatency(req.ttft_ms, fmt)} />
                  <DetailStat
                    label={t('dashboard.requests.total_tokens', 'Total Tokens')}
                    value={formatTokens(req.total_tokens, fmt)}
                  />
                  <DetailStat
                    label={t('dashboard.requests.cached_tokens', 'Cached Tokens')}
                    value={formatTokens(cachedTokens, fmt)}
                  />
                  <DetailStat
                    label={t('dashboard.requests.streaming', 'Streaming')}
                    value={
                      req.stream != null
                        ? req.stream
                          ? t('dashboard.requests.enabled', 'Enabled')
                          : t('dashboard.requests.disabled', 'Disabled')
                        : '—'
                    }
                  />
                  <DetailStat
                    label={t('dashboard.requests.prompt_output', 'Prompt / Output')}
                    value={`${formatTokens(req.prompt_tokens, fmt)} / ${formatTokens(req.completion_tokens, fmt)}`}
                  />
                  {throughputTps != null && (
                    <DetailStat
                      label={t('dashboard.requests.throughput', 'Throughput')}
                      value={`${throughputTps.toFixed(1)} tok/s`}
                    />
                  )}
                  {routewiseDecision && <DetailStat label="RouteWise" value={routewiseDecision} />}
                  {keyLabel && (
                    <DetailStat
                      label={t('dashboard.requests.api_key', 'API Key')}
                      value={(() => {
                        const match = keyLabel.match(/^(.*) \((.+)\)$/);
                        if (!match) return keyLabel;
                        return (
                          <>
                            <span className="block break-words">{match[1]}</span>
                            <span
                              className="mt-0.5 block truncate font-mono text-xs font-normal text-gray-500"
                              title={match[2]}
                            >
                              {match[2]}
                            </span>
                          </>
                        );
                      })()}
                    />
                  )}
                </div>

                {req.error && isModelQueued && (
                  <div className="mt-4 rounded-xl bg-violet-50 px-4 py-3 text-sm text-violet-800 ring-1 ring-inset ring-violet-200">
                    <div className="text-[11px] font-medium uppercase tracking-[0.14em] text-violet-600">
                      {t('dashboard.requests.model_queued', 'Model queued')}
                    </div>
                    <div className="mt-1 break-words">{req.error}</div>
                    <div className="mt-1 text-[12px] text-violet-700">
                      {t(
                        'dashboard.requests.model_queued_help',
                        'The model was waiting for a GPU, so nothing ran. Retry shortly; a batch retries it on its own.',
                      )}
                    </div>
                  </div>
                )}
                {req.error && !isModelQueued && (
                  <div className="mt-4 rounded-xl bg-red-50 px-4 py-3 text-sm text-red-700 ring-1 ring-inset ring-red-200">
                    <div className="text-[11px] font-medium uppercase tracking-[0.14em] text-red-500">
                      {t('dashboard.requests.error', 'Request Error')}
                    </div>
                    <div className="mt-1 break-words">{req.error}</div>
                  </div>
                )}
              </div>
            </div>
          </td>
        </tr>
      )}
    </>
  );
}

export function RecentRequests(): JSX.Element {
  const [page, setPage] = useState(0);
  const [jumpTo, setJumpTo] = useState('');
  const jumpInputId = useId();
  // '' is every key; otherwise the prefix of the key whose requests to show.
  const [keyPrefix, setKeyPrefix] = useState('');
  const { data: keyList } = useApiKeys();
  const missingKey = Boolean(
    keyList && keyPrefix && !keyList.keys.some((key) => key.key_prefix === keyPrefix),
  );
  // Drop a removed key before issuing another request with its old prefix.
  const offset = (missingKey ? 0 : page) * PAGE_SIZE;
  useEffect(() => {
    if (missingKey) {
      setKeyPrefix('');
      setPage(0);
    }
  }, [missingKey]);
  const { data, isLoading, error } = useRecentRequests(
    PAGE_SIZE,
    offset,
    undefined,
    missingKey ? undefined : keyPrefix || undefined,
  );
  const t = useT();
  const fmt = useFormatter();
  const keys = keyList?.keys ?? [];
  const labelOf = (prefix: string): string => {
    const key = keys.find((k) => k.key_prefix === prefix);
    return key?.name ? `${key.name} (${key.key_masked})` : (key?.key_masked ?? prefix);
  };

  const totalPages = data ? Math.ceil(data.total / PAGE_SIZE) : 0;

  const applyJumpToPage = (): void => {
    if (totalPages < 2) return;
    const n = Number.parseInt(jumpTo.trim(), 10);
    if (!Number.isFinite(n)) return;
    const target = Math.min(Math.max(1, n), totalPages);
    setPage(target - 1);
    setJumpTo('');
  };

  return (
    <div className="rounded-xl bg-white p-4 shadow-sm ring-1 ring-gray-200 sm:p-6">
      <div className="mb-4 flex flex-wrap items-center justify-between gap-3">
        <h2 className="text-base font-semibold tracking-tight text-gray-900 sm:text-lg">
          {t('dashboard.requests.title', 'Recent Requests')}
        </h2>
        <div className="flex min-w-0 flex-wrap items-center gap-3">
          {keys.length > 1 && (
            <Select<string>
              value={missingKey ? '' : keyPrefix}
              onValueChange={(value) => {
                setKeyPrefix(value);
                setPage(0);
              }}
              options={[
                { value: '', label: t('dashboard.requests.all_keys', 'All keys') },
                ...keys.map((k) => ({ value: k.key_prefix, label: labelOf(k.key_prefix) })),
              ]}
              aria-label={t('dashboard.requests.filter_by_key', 'Filter by API key')}
              className="w-56"
            />
          )}
          {data && (
            <span className="text-xs text-gray-500">
              {fill(
                data.total === 1 && !data.total_capped
                  ? t('dashboard.requests.total_one', '{count} total request')
                  : t('dashboard.requests.total_other', '{count} total requests'),
                // The list reaches back so far; an account with older requests
                // reads "10,000+".
                { count: `${fmt.number(data.total)}${data.total_capped ? '+' : ''}` },
              )}
            </span>
          )}
        </div>
      </div>

      {error && (
        <div className="rounded-md bg-red-50 px-4 py-3 text-red-700 ring-1 ring-inset ring-red-200">
          {t(
            'dashboard.requests.load_failed',
            'Failed to load recent requests. Please try again later.',
          )}
        </div>
      )}

      {isLoading && (
        <div className="flex justify-center py-8">
          <div className="h-8 w-8 animate-spin rounded-full border-4 border-gray-300 border-t-blue-600" />
        </div>
      )}

      {!isLoading && data && data.requests.length === 0 && (
        <div className="flex flex-col items-center justify-center py-12 text-gray-500">
          <svg
            className="mb-3 h-10 w-10 text-gray-300"
            fill="none"
            viewBox="0 0 24 24"
            stroke="currentColor"
          >
            <path
              strokeLinecap="round"
              strokeLinejoin="round"
              strokeWidth={1.5}
              d="M9 12h6m-6 4h6m2 5H7a2 2 0 01-2-2V5a2 2 0 012-2h5.586a1 1 0 01.707.293l5.414 5.414a1 1 0 01.293.707V19a2 2 0 01-2 2z"
            />
          </svg>
          <p className="text-sm">{t('dashboard.requests.empty', 'No requests yet')}</p>
          <p className="mt-1 text-xs">
            {t(
              'dashboard.requests.empty_hint',
              'Requests will appear here once you start using the API.',
            )}
          </p>
        </div>
      )}

      {!isLoading && data && data.requests.length > 0 && (
        <>
          <div className="relative">
            <DragScrollArea
              className="-mx-4 [container-type:inline-size] sm:-mx-6"
              ariaLabel={t('dashboard.requests.table_label', 'Recent requests table')}
            >
              <table className="min-w-full">
                <thead>
                  <tr className="border-b border-gray-200">
                    <th className="py-2.5 pl-4 pr-3 text-left text-xs font-medium uppercase tracking-wider text-gray-500 sm:pl-6">
                      {t('dashboard.requests.model', 'Model')}
                    </th>
                    <th className="px-3 py-2.5 text-left text-xs font-medium uppercase tracking-wider text-gray-500">
                      {t('dashboard.requests.status', 'Status')}
                    </th>
                    <th className="px-3 py-2.5 text-left text-xs font-medium uppercase tracking-wider text-gray-500">
                      {t('dashboard.requests.tokens', 'Tokens')}
                    </th>
                    <th className="px-3 py-2.5 text-right text-xs font-medium uppercase tracking-wider text-gray-500">
                      {t('dashboard.requests.cost', 'Cost')}
                    </th>
                    <th className="py-2.5 pl-3 pr-4 text-right text-xs font-medium uppercase tracking-wider text-gray-500 sm:pr-6">
                      {t('dashboard.requests.time', 'Time')}
                    </th>
                  </tr>
                </thead>
                <tbody>
                  {data.requests.map((req) => (
                    <RequestRow
                      key={req.request_id}
                      req={req}
                      keyLabel={req.key_prefix ? labelOf(req.key_prefix) : null}
                    />
                  ))}
                </tbody>
              </table>
            </DragScrollArea>
            <p aria-hidden="true" className="mt-1 text-center text-[11px] text-gray-500 sm:hidden">
              {t('dashboard.requests.scroll_hint', 'Swipe to see cost and time →')}
            </p>
          </div>

          {/* Pagination */}
          {totalPages > 1 && (
            <div className="mt-4 flex flex-col gap-3 border-t border-gray-100 pt-4 sm:flex-row sm:items-center sm:justify-between">
              <div className="flex items-center justify-center gap-3 sm:justify-start">
                <button
                  onClick={() => setPage(Math.max(0, page - 1))}
                  disabled={page === 0}
                  className="inline-flex items-center rounded-md bg-white px-3 py-1.5 text-sm font-medium text-gray-700 shadow-sm ring-1 ring-inset ring-gray-300 hover:bg-gray-50 disabled:cursor-not-allowed disabled:opacity-40"
                >
                  {t('dashboard.requests.previous', '← Previous')}
                </button>
                <span className="text-xs text-gray-500 tabular-nums">
                  {fill(t('dashboard.requests.page_of', 'Page {page} of {total}'), {
                    page: String(page + 1),
                    total: String(totalPages),
                  })}
                </span>
                <button
                  onClick={() => setPage(Math.min(totalPages - 1, page + 1))}
                  disabled={page >= totalPages - 1}
                  className="inline-flex items-center rounded-md bg-white px-3 py-1.5 text-sm font-medium text-gray-700 shadow-sm ring-1 ring-inset ring-gray-300 hover:bg-gray-50 disabled:cursor-not-allowed disabled:opacity-40"
                >
                  {t('dashboard.requests.next', 'Next →')}
                </button>
              </div>
              <div className="flex items-center justify-center gap-2 sm:justify-end">
                <label htmlFor={jumpInputId} className="text-xs text-gray-500 whitespace-nowrap">
                  {t('dashboard.requests.jump_label', 'Jump to page')}
                </label>
                <input
                  id={jumpInputId}
                  type="number"
                  min={1}
                  max={totalPages}
                  inputMode="numeric"
                  value={jumpTo}
                  onChange={(e) => setJumpTo(e.target.value)}
                  onKeyDown={(e) => {
                    if (e.key === 'Enter') applyJumpToPage();
                  }}
                  className="w-16 rounded-md border border-gray-200 px-2 py-1 text-center text-sm text-gray-900 tabular-nums focus:border-blue-500 focus:outline-none focus:ring-1 focus:ring-blue-500"
                  aria-label={t('dashboard.requests.jump_input', 'Page number to jump to')}
                />
                <button
                  type="button"
                  onClick={applyJumpToPage}
                  className="inline-flex items-center rounded-md bg-white px-3 py-1.5 text-sm font-medium text-gray-700 shadow-sm ring-1 ring-inset ring-gray-300 hover:bg-gray-50"
                >
                  {t('dashboard.requests.go', 'Go')}
                </button>
              </div>
            </div>
          )}
        </>
      )}
    </div>
  );
}
