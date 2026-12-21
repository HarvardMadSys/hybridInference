'use client';

import { useMoney } from '@/lib/hooks/useMoney';
import { Fragment, useCallback, useEffect, useState } from 'react';
import { useAccountToast } from '@/lib/hooks/useAccountToast';
import {
  AdminRecentRequestItem,
  getRecentRequestContent,
  listRecentRequests,
} from '@/lib/api/admin';
import { getErrorMessage } from '@/lib/utils/errors';
import { formatRouteWiseDecision } from '@/lib/utils/routewise';
import { InlineErrorText } from '@/components/ui/InlineErrorText';
import { isModelQueuedRequest } from '@/lib/utils/requestOutcome';
import { FoldedText } from '@/components/features/admin/requestContent';
import { formatLatency } from '@/components/features/console-shared/format';
import { cacheHitRatio, formatHitRatio } from './lib/cacheHit';
import { relTime } from './UserDetailPanel';
import { BUTTON_SECONDARY } from './ui';

const PAGE_SIZE = 25;

/**
 * The request's input tokens a provider read from its prompt cache, with their
 * share of its input. A dash where the provider reported no cache count, which
 * is not the same as a miss (0).
 */
function CacheHitCell({ req }: { req: AdminRecentRequestItem }) {
  const hit = req.cache_read_tokens ?? null;
  const input = req.prompt_tokens ?? null;
  const ratio = cacheHitRatio(hit, input);
  return (
    <td
      className="whitespace-nowrap px-2 py-2 text-right text-[12px] tabular-nums text-gray-600"
      title={
        hit == null
          ? input != null
            ? 'The provider reported no cache count'
            : undefined
          : input != null && input > 0
            ? `${hit.toLocaleString()} of ${input.toLocaleString()} input tokens read from the prompt cache`
            : `${hit.toLocaleString()} input tokens read from the prompt cache`
      }
    >
      {hit == null ? (
        <span className="text-gray-500">—</span>
      ) : (
        <>
          <span className={hit > 0 ? 'text-gray-700' : 'text-gray-500'}>
            {hit.toLocaleString()}
          </span>
          {ratio != null && (
            <span className="ml-1 text-[11px] text-gray-500">{formatHitRatio(ratio)}</span>
          )}
        </>
      )}
    </td>
  );
}

interface RequestContentState {
  prompt: string | null;
  response: string | null;
  reasoning_content: string | null;
  loading: boolean;
  error?: string;
}

/**
 * Recent LLM requests for a single user, shown inside the admin user detail
 * panel. Fetches `/admin/recent-requests?account_id=<id>`: the account's own
 * requests by its exact id, read through that account's rows alone. (The
 * substring search, `user_id`, reads every account's requests of the week
 * until it has a page, and for an account with few recent requests ran into
 * the gateway's minute.) The admin can expand a row to inspect the
 * prompt/response payload on demand.
 */
export function UserRecentRequests({ userId }: { userId: string }) {
  const money = useMoney();
  const toast = useAccountToast();
  const [entries, setEntries] = useState<AdminRecentRequestItem[]>([]);
  const [total, setTotal] = useState(0);
  // As on the Recent Requests tab: an inexact total is a lower bound, so the
  // pager follows has_more instead.
  const [totalExact, setTotalExact] = useState(true);
  const [hasMore, setHasMore] = useState(false);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [offset, setOffset] = useState(0);
  const [expandedId, setExpandedId] = useState<string | null>(null);
  const [contentCache, setContentCache] = useState<Map<string, RequestContentState>>(
    () => new Map(),
  );

  const load = useCallback(
    async (refresh = false) => {
      setLoading(true);
      setError(null);
      try {
        const d = await listRecentRequests(
          PAGE_SIZE,
          offset,
          undefined,
          undefined,
          'all',
          undefined,
          undefined,
          undefined,
          refresh,
          {},
          null,
          userId,
        );
        setEntries(d.requests);
        setTotal(d.total);
        setTotalExact(d.total_exact ?? true);
        setHasMore(d.has_more ?? offset + d.requests.length < d.total);
      } catch (e) {
        const msg = getErrorMessage(e);
        setError(msg);
        toast.error(msg);
      } finally {
        setLoading(false);
      }
    },
    [offset, userId, toast],
  );

  useEffect(() => {
    load();
  }, [load]);

  const toggleRow = useCallback(
    (requestId: string) => {
      const next = expandedId === requestId ? null : requestId;
      setExpandedId(next);
      if (next === null) return;
      // Retry a previously failed fetch on re-expand; skip only successful ones.
      const cached = contentCache.get(next);
      if (cached && !cached.error) return;
      setContentCache((prev) => {
        if (prev.has(next)) return prev;
        const updated = new Map(prev);
        updated.set(next, {
          prompt: null,
          response: null,
          reasoning_content: null,
          loading: true,
        });
        return updated;
      });
      getRecentRequestContent(next)
        .then((content) => {
          setContentCache((prev) => {
            const updated = new Map(prev);
            updated.set(next, {
              prompt: content.prompt,
              response: content.response,
              reasoning_content: content.reasoning_content,
              loading: false,
            });
            return updated;
          });
        })
        .catch((e) => {
          setContentCache((prev) => {
            const updated = new Map(prev);
            updated.set(next, {
              prompt: null,
              response: null,
              reasoning_content: null,
              loading: false,
              error: getErrorMessage(e),
            });
            return updated;
          });
        });
    },
    [expandedId, contentCache],
  );

  return (
    <div className="space-y-2 rounded-lg border border-gray-200 bg-white p-4">
      <div className="flex items-center justify-between">
        <div className="text-[11px] font-medium uppercase tracking-wide text-gray-500">
          Recent requests
        </div>
        <div className="flex items-center gap-2">
          {loading && (
            <span className="h-3.5 w-3.5 animate-spin rounded-full border-2 border-gray-200 border-t-gray-900" />
          )}
          <span className="inline-flex items-center rounded-full bg-gray-100 px-2 py-0.5 text-[11px] font-medium tabular-nums text-gray-600">
            {total.toLocaleString()}
            {totalExact ? '' : '+'} total
          </span>
          <button
            type="button"
            onClick={() => load(true)}
            disabled={loading}
            className={`${BUTTON_SECONDARY} whitespace-nowrap`}
          >
            Refresh
          </button>
        </div>
      </div>

      <div className="overflow-hidden rounded-lg border border-gray-200 bg-white">
        {loading && entries.length === 0 ? (
          <div className="flex items-center justify-center py-8">
            <span className="h-5 w-5 animate-spin rounded-full border-2 border-gray-200 border-t-gray-900" />
          </div>
        ) : error && entries.length === 0 ? (
          <div className="py-8 text-center text-[12px] text-red-500">
            Failed to load requests: {error}
          </div>
        ) : entries.length === 0 ? (
          <div className="py-8 text-center text-[12px] text-gray-500">No requests yet.</div>
        ) : (
          <div className="overflow-x-auto" style={{ containerType: 'inline-size' }}>
            <table className="min-w-full">
              <thead className="bg-gray-50/80">
                <tr className="border-b border-gray-200">
                  <th className="py-2 pl-3 pr-2 text-left text-[10px] font-medium uppercase tracking-wider text-gray-500">
                    Model
                  </th>
                  <th className="px-2 py-2 text-left text-[10px] font-medium uppercase tracking-wider text-gray-500">
                    Status
                  </th>
                  <th className="px-2 py-2 text-right text-[10px] font-medium uppercase tracking-wider text-gray-500">
                    Latency
                  </th>
                  <th className="px-2 py-2 text-right text-[10px] font-medium uppercase tracking-wider text-gray-500">
                    Tokens
                  </th>
                  <th
                    className="px-2 py-2 text-right text-[10px] font-medium uppercase tracking-wider text-gray-500"
                    title="Input tokens the provider read from its prompt cache, and their share of the request's input"
                  >
                    Cache hit
                  </th>
                  <th className="px-2 py-2 text-right text-[10px] font-medium uppercase tracking-wider text-gray-500">
                    Cost
                  </th>
                  <th className="px-2 py-2 pr-3 text-right text-[10px] font-medium uppercase tracking-wider text-gray-500">
                    Time
                  </th>
                </tr>
              </thead>
              <tbody>
                {entries.map((req) => {
                  const isSuccess =
                    req.status_code != null && req.status_code >= 200 && req.status_code < 400;
                  // An upstream "model queued" 503: the model was waiting for
                  // capacity and nothing ran, so it is not a failure.
                  const isModelQueued = isModelQueuedRequest(req);
                  const isExpanded = expandedId === req.request_id;
                  const routewiseDecision = formatRouteWiseDecision(req);
                  return (
                    <Fragment key={req.request_id}>
                      <tr
                        className="cursor-pointer border-b border-gray-100 transition-colors hover:bg-gray-50/60"
                        onClick={() => toggleRow(req.request_id)}
                      >
                        <td className="py-2 pl-3 pr-2 text-[12px]">
                          <div className="flex items-start gap-1.5">
                            <button
                              type="button"
                              onClick={(event) => {
                                event.stopPropagation();
                                toggleRow(req.request_id);
                              }}
                              aria-expanded={isExpanded}
                              aria-label={`${isExpanded ? 'Hide' : 'Show'} details of request ${req.request_id}`}
                              className="-ml-1 mt-0.5 inline-flex h-6 w-6 shrink-0 items-center justify-center rounded text-gray-500 transition-colors hover:bg-gray-100 hover:text-gray-900 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-gray-400"
                            >
                              <svg
                                viewBox="0 0 20 20"
                                fill="none"
                                stroke="currentColor"
                                strokeWidth="1.8"
                                aria-hidden="true"
                                className={`h-3.5 w-3.5 transition-transform duration-150 ${
                                  isExpanded ? 'rotate-90' : ''
                                }`}
                              >
                                <path
                                  d="m7.5 5 5 5-5 5"
                                  strokeLinecap="round"
                                  strokeLinejoin="round"
                                />
                              </svg>
                            </button>
                            <div className="min-w-0">
                              <div className="flex items-center gap-1.5 font-medium text-gray-900">
                                <span className="whitespace-nowrap">{req.model_id}</span>
                                {req.request_type === 'embedding' && (
                                  <span className="inline-flex items-center rounded-md bg-violet-50 px-1.5 py-0.5 text-[10px] font-medium text-violet-700 ring-1 ring-inset ring-violet-600/20">
                                    embedding
                                  </span>
                                )}
                              </div>
                              <div className="text-[10px] text-gray-500">{req.provider}</div>
                              {req.error && (
                                <InlineErrorText
                                  message={req.error}
                                  size="xs"
                                  tone={isModelQueued ? 'queued' : 'error'}
                                />
                              )}
                            </div>
                          </div>
                        </td>
                        <td className="whitespace-nowrap px-2 py-2 text-[12px]">
                          {req.status_code != null ? (
                            <span
                              title={
                                isModelQueued
                                  ? 'Model queued for capacity: nothing ran, and a batch retries it without spending an attempt'
                                  : undefined
                              }
                              className={`inline-flex rounded-full px-2 py-0.5 text-[11px] font-medium ${
                                isSuccess
                                  ? 'bg-emerald-50 text-emerald-700 ring-1 ring-inset ring-emerald-600/20'
                                  : isModelQueued
                                    ? 'bg-violet-50 text-violet-700 ring-1 ring-inset ring-violet-600/20'
                                    : 'bg-red-50 text-red-700 ring-1 ring-inset ring-red-600/20'
                              }`}
                            >
                              {req.status_code}
                              {isModelQueued ? ' · queued' : ''}
                            </span>
                          ) : (
                            <span className="text-gray-500">—</span>
                          )}
                        </td>
                        <td className="whitespace-nowrap px-2 py-2 text-right text-[12px] tabular-nums text-gray-600">
                          {formatLatency(req.latency_ms)}
                        </td>
                        <td className="whitespace-nowrap px-2 py-2 text-right text-[12px] tabular-nums text-gray-600">
                          {req.prompt_tokens != null || req.completion_tokens != null ? (
                            <>
                              <span className="text-gray-500">↑</span>
                              {(req.prompt_tokens ?? 0).toLocaleString()}
                              <span className="mx-0.5 text-gray-300">/</span>
                              <span className="text-gray-500">↓</span>
                              {(req.completion_tokens ?? 0).toLocaleString()}
                            </>
                          ) : (
                            '—'
                          )}
                        </td>
                        <CacheHitCell req={req} />
                        <td className="whitespace-nowrap px-2 py-2 text-right text-[12px] tabular-nums text-gray-600">
                          {money.requestCost(req)}
                        </td>
                        <td className="whitespace-nowrap px-2 py-2 pr-3 text-right text-[12px] text-gray-500">
                          <span title={new Date(req.timestamp).toLocaleString('en-US')}>
                            {relTime(req.timestamp)}
                          </span>
                        </td>
                      </tr>
                      {isExpanded && (
                        <tr className="border-b border-gray-100 bg-gray-50/40">
                          <td colSpan={7} className="px-3 py-3">
                            <div className="sticky left-0 w-[calc(100cqw-1.5rem)]">
                              <div className="grid grid-cols-2 gap-x-6 gap-y-1 text-[11px] sm:grid-cols-4">
                                <div>
                                  <span className="text-gray-500">Request ID:</span>{' '}
                                  <span className="font-mono text-gray-700" title={req.request_id}>
                                    {req.request_id.length > 24
                                      ? `${req.request_id.slice(0, 24)}…`
                                      : req.request_id}
                                  </span>
                                </div>
                                <div>
                                  <span className="text-gray-500">TTFT:</span>{' '}
                                  <span className="text-gray-700">
                                    {req.ttft_ms != null ? `${req.ttft_ms}ms` : '—'}
                                  </span>
                                </div>
                                <div>
                                  <span className="text-gray-500">Stream:</span>{' '}
                                  <span className="text-gray-700">
                                    {req.stream != null ? (req.stream ? 'Yes' : 'No') : '—'}
                                  </span>
                                </div>
                                <div>
                                  <span className="text-gray-500">Client:</span>{' '}
                                  <span className="font-mono text-gray-700 break-all">
                                    {req.user_agent || '—'}
                                  </span>
                                </div>
                                <div className="col-span-full">
                                  <span className="text-gray-500">Referer:</span>{' '}
                                  <span className="font-mono text-gray-700 break-all">
                                    {req.referer || '—'}
                                  </span>
                                </div>
                                {routewiseDecision && (
                                  <div className="col-span-full">
                                    <span className="text-gray-500">RouteWise:</span>{' '}
                                    <span className="font-mono text-gray-700 break-all">
                                      {routewiseDecision}
                                    </span>
                                  </div>
                                )}
                                {(() => {
                                  const content = contentCache.get(req.request_id);
                                  if (!content || content.loading) {
                                    return (
                                      <div className="col-span-full text-gray-500">
                                        Loading prompt and response…
                                      </div>
                                    );
                                  }
                                  if (content.error) {
                                    return (
                                      <div className="col-span-full text-red-600">
                                        Failed to load content: {content.error}
                                      </div>
                                    );
                                  }
                                  return (
                                    <>
                                      {content.reasoning_content && (
                                        <FoldedText
                                          label="Reasoning"
                                          value={content.reasoning_content}
                                        />
                                      )}
                                      <FoldedText label="Prompt" value={content.prompt} />
                                      <FoldedText label="Response" value={content.response} />
                                    </>
                                  );
                                })()}
                                {req.error && (
                                  <div className="col-span-full mt-1">
                                    {isModelQueued ? (
                                      <span className="text-violet-700">
                                        Model queued (waiting for capacity, not a failure):{' '}
                                        <span className="text-gray-600">{req.error}</span>
                                      </span>
                                    ) : (
                                      <span className="text-red-600">Error: {req.error}</span>
                                    )}
                                  </div>
                                )}
                              </div>
                            </div>
                          </td>
                        </tr>
                      )}
                    </Fragment>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}

        {(offset > 0 || hasMore) && (
          <div className="flex items-center justify-between border-t border-gray-100 bg-gray-50/40 px-3 py-2">
            <span className="text-[11px] tabular-nums text-gray-500">
              {offset + 1}&ndash;{offset + entries.length}
              {totalExact && <> of {total.toLocaleString()}</>}
            </span>
            <div className="flex items-center gap-2">
              <button
                type="button"
                onClick={() => {
                  setOffset(Math.max(0, offset - PAGE_SIZE));
                  setExpandedId(null);
                }}
                disabled={offset === 0 || loading}
                className="rounded-md px-2 py-1 text-[11px] font-medium text-gray-500 transition hover:bg-gray-100 disabled:opacity-30"
              >
                Prev
              </button>
              <button
                type="button"
                onClick={() => {
                  setOffset(offset + PAGE_SIZE);
                  setExpandedId(null);
                }}
                disabled={!hasMore || loading}
                className="rounded-md px-2 py-1 text-[11px] font-medium text-gray-500 transition hover:bg-gray-100 disabled:opacity-30"
              >
                Next
              </button>
            </div>
          </div>
        )}
      </div>
    </div>
  );
}
