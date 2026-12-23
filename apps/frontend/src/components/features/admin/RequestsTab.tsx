'use client';

import { useMoney } from '@/lib/hooks/useMoney';
import {
  Fragment,
  type MouseEvent,
  type PointerEvent,
  type ReactNode,
  useCallback,
  useEffect,
  useId,
  useRef,
  useState,
} from 'react';
import Link from 'next/link';
import { useAccountToast } from '@/lib/hooks/useAccountToast';
import {
  AdminRecentRequestItem,
  type AdminRequestMetricsBucket,
  AdminRequestMetricsWindow,
  type RequestOutcome,
  type RequestSource,
  type RequestWindow,
  clearErrorRequests,
  exportRequests,
  getRecentRequestContent,
  getRequestMetrics,
  listRecentRequests,
} from '@/lib/api/admin';
import { userDetailHref } from '@/app/dashboard/admin/users/lib/userLink';
import { relTime } from '@/lib/utils/formatTime';
import { getErrorMessage } from '@/lib/utils/errors';
import { formatRouteWiseDecision } from '@/lib/utils/routewise';
import { InlineErrorText } from '@/components/ui/InlineErrorText';
import { isModelQueuedRequest } from '@/lib/utils/requestOutcome';
import { Select, type SelectOption } from '@/components/ui/Select';
import { RequestVolumeCard } from '@/components/features/console-shared/RequestVolumeCard';
import { useSiteConfig } from '@/components/providers/SiteConfigProvider';
import { AdminNotice } from './AdminPrimitives';
import { NOTICE_ACTION } from './adminStyles';
import { useConfirmAction } from './confirm/useConfirmAction';
import { FoldedText } from './requestContent';
import {
  BATCHES_PATH,
  BATCH_MODELS_PATH,
  BATCH_REQUESTS_PATH,
  batchDetailsHref,
} from './batchRoutes';
import { OffloadedRequestsPanel } from './OffloadedRequestsPanel';
import { RequestPerformancePanel } from './RequestPerformancePanel';

const REQ_PAGE_SIZE = 50;
// The terminal state `completions_stream._finalize_cancelled` stamps on a stream
// the caller abandoned. The row's 499 alone is not enough to go by: both failure
// handlers log whatever status the upstream exception carried, so a provider
// that answers 499 lands here as an ordinary failure.
const CLIENT_DISCONNECT_TERMINAL_STATE = 'client_disconnect';
const REQUEST_TABLE_DRAG_THRESHOLD_PX = 4;

// The batch worker never streams and is its own client, so no caller hangs up
// on a batch attempt: the client-disconnect outcomes describe nothing there.
// What matters is telling a failure from a model whose GPU job is not up yet.
const BATCH_OUTCOME_OPTIONS: SelectOption<RequestOutcome>[] = [
  { value: 'all', label: 'All' },
  { value: 'errors', label: 'Errors' },
  { value: 'model_queued', label: 'Waiting for a GPU' },
];
/** An outcome the address names, if the batch list offers it; else every outcome. */
function batchOutcomeFrom(value: string): RequestOutcome {
  return BATCH_OUTCOME_OPTIONS.find((option) => option.value === value)?.value ?? 'all';
}
const BATCH_OUTCOME_TITLE =
  '“Errors” lists the attempts that failed. “Waiting for a GPU” lists the tries that found no GPU serving the model yet (an on-demand GPU job not started, or a lab machine’s batch engine not running): nothing ran or was charged, and the request is tried again without spending an attempt, so these are not errors.';
// A batch attempt's own wording for the two statuses that are not failures.
const BATCH_QUEUED_TITLE =
  'Waiting for a GPU: no GPU served the model yet (an on-demand GPU job not started, or a lab machine’s batch engine not running). Nothing ran or was charged, and the request is tried again without spending an attempt.';
const BATCH_DISCONNECT_TITLE =
  'The batch worker stopped this attempt before an answer came, for example while its gateway process shut down.';
// The batch list's columns; Time first, since a log is read by when.
const BATCH_COLUMNS = ['Time', 'Batch', 'Model', 'Status', 'Latency', 'Tokens', 'Cost'];

type RequestTableScrollMetrics = {
  clientWidth: number;
  scrollWidth: number;
};

type RequestTableDragState = {
  active: boolean;
  moved: boolean;
  pointerId: number | null;
  startScrollLeft: number;
  startX: number;
};

export function parseClientTool(ua: string | null | undefined): string | null {
  if (!ua) return null;
  const s = ua.trim();
  if (!s) return null;
  const patterns: Array<[RegExp, string]> = [
    [/claude-cli\/|claude-code\//i, 'claude-code'],
    // Kilo Code's LLM requests carry `kilo/<channel>/<version>/<client>`, not
    // the `kilo-code/` its extension marketing uses, so the bare `kilo/` form
    // has to be matched or every Kilo request falls through to the catch-all.
    // Ordered before the `opencode` rule below because Kilo is an OpenCode
    // fork and some of its non-LLM traffic still identifies as `opencode/`.
    [/kilo[-_ ]?code\/|kilo\//i, 'kilo-code'],
    [/opencode\//i, 'opencode'],
    [/roo[-_ ]?code\//i, 'roo-code'],
    [/cline\//i, 'cline'],
    [/cursor[-_ ]?(ide|agent|cli)?\//i, 'cursor'],
    [/aider\//i, 'aider'],
    [/continue\//i, 'continue'],
    [/codex[-_ ]?cli\//i, 'codex'],
    [/openai[-_ ]?python\/|openai\/python/i, 'openai-python'],
    // The official OpenAI Node SDK sends `User-Agent: OpenAI/JS x.y.z` — match
    // that real-world form (`OpenAI/JS`) as well as the explicit `openai-node`/
    // `openai/javascript` shapes. Without the `OpenAI/JS` branch, SDK-based
    // agents that don't override the User-Agent (e.g. the Pi coding agent, which
    // wraps the OpenAI Node SDK) miss every rule and fall through to the generic
    // catch-all below, which mislabels them as the bare `openai`.
    [/openai[-_ ]?node\/|openai\/(?:javascript|js)\b/i, 'openai-node'],
    [/anthropic[-_ ]?python\//i, 'anthropic-python'],
    [/anthropic[-_ ]?(sdk|ts|js)\//i, 'anthropic-sdk'],
    [/postmanruntime\//i, 'postman'],
    [/insomnia\//i, 'insomnia'],
    [/httpie\//i, 'httpie'],
    [/curl\//i, 'curl'],
    [/wget\//i, 'wget'],
    [/python-requests\//i, 'python-requests'],
    [/aiohttp\//i, 'aiohttp'],
    [/httpx\//i, 'httpx'],
    [/node-fetch\//i, 'node-fetch'],
    [/axios\//i, 'axios'],
    [/go-http-client\//i, 'go-http'],
    [/okhttp\//i, 'okhttp'],
  ];
  for (const [re, name] of patterns) {
    if (re.test(s)) return name;
  }
  if (/mozilla\/|chrome\/|safari\/|firefox\/|edg\//i.test(s)) return 'browser';
  const m = s.match(/^([A-Za-z][\w.-]{1,32})\//);
  if (m) return m[1].toLowerCase();
  return null;
}

// A session id is a UUID or similar — too long for a dense row, but its head is
// enough to see at a glance that a run of rows belongs to one conversation,
// which is the whole reason the column exists. The full value is in the title
// and in the expanded row.
function shortSessionId(sessionId: string): string {
  return sessionId.length > 10 ? `${sessionId.slice(0, 8)}…` : sessionId;
}

/** A batch id that fits a table cell, `batch_52b9…fd51`: its start and end, the whole on hover. */
function shortBatchId(batchId: string): string {
  return batchId.length > 20 ? `${batchId.slice(0, 10)}…${batchId.slice(-4)}` : batchId;
}

// A row can name the account behind the key a caller presented without that
// key being usable — an `ip_blocked` rejection is refused ahead of the key
// check, so the caller behind it is typically a monitor or service account
// whose key was rotated or revoked. Such a caller is not in `user_id` (the
// gateway identified them, it did not authenticate them) but in
// `credential_owner_id`, and without the label the row would read as that
// account making an ordinary request — missing the one fact that decides what
// to do about it. `'active'` needs no label: it is a live key, refused for
// where it called from.
const CREDENTIAL_STATE_TITLE =
  'The gateway matched this key to an account, but the key itself is not usable. ' +
  'An IP block is applied before the key is read, so fixing the credential does ' +
  'not lift the block — clear it under Auth blocks.';

function formatCredentialState(state: string): string {
  return state.startsWith('user_')
    ? `${state.slice(5).replace(/_/g, ' ')} account`
    : `${state} key`;
}

function applyOffsetJump(
  rawPage: string,
  total: number,
  pageSize: number,
  setOffset: (offset: number) => void,
  clearInput: () => void,
): void {
  const totalPages = Math.ceil(total / pageSize);
  const n = Number.parseInt(rawPage.trim(), 10);
  if (!Number.isFinite(n)) return;
  const p = Math.min(Math.max(1, n), totalPages);
  setOffset((p - 1) * pageSize);
  clearInput();
}

function formatTokens(n: number): string {
  return Math.round(n).toLocaleString();
}

function isInteractiveTarget(target: EventTarget | null): boolean {
  return (
    target instanceof Element &&
    target.closest('a, button, input, select, textarea, summary, [role="button"]') !== null
  );
}

function RequestTableScrollArea({ children }: { children: ReactNode }) {
  const scrollRef = useRef<HTMLDivElement | null>(null);
  const topScrollRef = useRef<HTMLDivElement | null>(null);
  const clearMovedTimerRef = useRef<number | null>(null);
  const dragRef = useRef<RequestTableDragState>({
    active: false,
    moved: false,
    pointerId: null,
    startScrollLeft: 0,
    startX: 0,
  });
  const [scrollMetrics, setScrollMetrics] = useState<RequestTableScrollMetrics>({
    clientWidth: 0,
    scrollWidth: 0,
  });
  const hasOverflow = scrollMetrics.scrollWidth > scrollMetrics.clientWidth + 1;

  const updateScrollMetrics = useCallback(() => {
    const scrollContainer = scrollRef.current;
    if (!scrollContainer) return;

    const table = scrollContainer.querySelector('table');
    const scrollWidth = Math.max(scrollContainer.scrollWidth, table?.scrollWidth ?? 0);
    const clientWidth = scrollContainer.clientWidth;
    setScrollMetrics((prev) =>
      prev.scrollWidth === scrollWidth && prev.clientWidth === clientWidth
        ? prev
        : { clientWidth, scrollWidth },
    );
  }, []);

  const syncScroll = useCallback((source: HTMLDivElement) => {
    const tableScroll = scrollRef.current;
    const topScroll = topScrollRef.current;
    const target = source === tableScroll ? topScroll : tableScroll;
    if (!target) return;
    if (Math.abs(target.scrollLeft - source.scrollLeft) > 1) {
      target.scrollLeft = source.scrollLeft;
    }
  }, []);

  const handlePointerDown = useCallback((event: PointerEvent<HTMLDivElement>) => {
    // Mouse only. Touch/pen scroll natively now (the explicit touch-action:
    // pan-y class was removed from the container) so they keep inertial/momentum
    // scrolling — driving scrollLeft from pointer events would pin the table 1:1
    // to the finger with no fling, which felt like "each swipe only moves a bit".
    // The click-drag affordance and synced top scrollbar are still useful for
    // mouse users.
    if (event.pointerType !== 'mouse' || event.button !== 0 || isInteractiveTarget(event.target))
      return;

    const scrollContainer = scrollRef.current;
    if (!scrollContainer || scrollContainer.scrollWidth <= scrollContainer.clientWidth) return;

    if (clearMovedTimerRef.current !== null) {
      window.clearTimeout(clearMovedTimerRef.current);
      clearMovedTimerRef.current = null;
    }
    // Record the drag origin but do NOT capture the pointer yet. Capturing on
    // pointerdown retargets the follow-up `click` to this container, so the
    // row's onClick never fires and clicking a request stops expanding its
    // details. Capture is deferred to handlePointerMove, once the gesture
    // passes the slop threshold and is unambiguously a drag.
    dragRef.current = {
      active: true,
      moved: false,
      pointerId: event.pointerId,
      startScrollLeft: scrollContainer.scrollLeft,
      startX: event.clientX,
    };
  }, []);

  const handlePointerMove = useCallback(
    (event: PointerEvent<HTMLDivElement>) => {
      const drag = dragRef.current;
      if (!drag.active || drag.pointerId !== event.pointerId) return;

      const scrollContainer = scrollRef.current;
      if (!scrollContainer) return;

      const deltaX = event.clientX - drag.startX;
      if (Math.abs(deltaX) <= REQUEST_TABLE_DRAG_THRESHOLD_PX) return;

      if (!drag.moved) {
        // First movement past the threshold: now that this is a real drag,
        // capture the pointer so panning keeps tracking even if it leaves the
        // scroll area. Plain clicks never reach here, so their `click` event is
        // left untouched and row expansion keeps working.
        drag.moved = true;
        try {
          scrollContainer.setPointerCapture(event.pointerId);
        } catch {
          // setPointerCapture throws if the pointer is no longer active (e.g.
          // released between this move being queued and handled). Panning still
          // works without capture, so there's nothing to recover from.
        }
      }
      scrollContainer.scrollLeft = drag.startScrollLeft - deltaX;
      syncScroll(scrollContainer);
      event.preventDefault();
    },
    [syncScroll],
  );

  const endDrag = useCallback((event: PointerEvent<HTMLDivElement>) => {
    const drag = dragRef.current;
    if (!drag.active || drag.pointerId !== event.pointerId) return;

    drag.active = false;
    drag.pointerId = null;
    if (event.currentTarget.hasPointerCapture(event.pointerId)) {
      event.currentTarget.releasePointerCapture(event.pointerId);
    }
    if (drag.moved) {
      clearMovedTimerRef.current = window.setTimeout(() => {
        dragRef.current.moved = false;
        clearMovedTimerRef.current = null;
      }, 300);
    }
  }, []);

  const handleClickCapture = useCallback((event: MouseEvent<HTMLDivElement>) => {
    if (!dragRef.current.moved) return;
    if (clearMovedTimerRef.current !== null) {
      window.clearTimeout(clearMovedTimerRef.current);
      clearMovedTimerRef.current = null;
    }
    dragRef.current.moved = false;
    event.preventDefault();
    event.stopPropagation();
  }, []);

  useEffect(() => {
    updateScrollMetrics();

    const scrollContainer = scrollRef.current;
    if (!scrollContainer) return undefined;

    const table = scrollContainer.querySelector('table');
    const resizeObserver =
      typeof ResizeObserver !== 'undefined' ? new ResizeObserver(updateScrollMetrics) : null;
    resizeObserver?.observe(scrollContainer);
    if (table) resizeObserver?.observe(table);

    window.addEventListener('resize', updateScrollMetrics);
    return () => {
      resizeObserver?.disconnect();
      window.removeEventListener('resize', updateScrollMetrics);
      if (clearMovedTimerRef.current !== null) {
        window.clearTimeout(clearMovedTimerRef.current);
        clearMovedTimerRef.current = null;
      }
    };
  }, [updateScrollMetrics]);

  return (
    <>
      {hasOverflow && (
        <div className="sticky top-0 z-20 border-b border-gray-100 bg-white/95 backdrop-blur">
          <div
            ref={topScrollRef}
            className="h-4 overflow-x-auto [scrollbar-width:thin]"
            onScroll={(event) => syncScroll(event.currentTarget)}
            tabIndex={0}
            aria-label="Scroll request columns horizontally"
          >
            <div aria-hidden="true" className="h-px" style={{ width: scrollMetrics.scrollWidth }} />
          </div>
        </div>
      )}
      <div
        ref={scrollRef}
        className={`overflow-x-auto overscroll-x-contain ${hasOverflow ? 'cursor-grab active:cursor-grabbing' : ''}`}
        onScroll={(event) => syncScroll(event.currentTarget)}
        onPointerDown={handlePointerDown}
        onPointerMove={handlePointerMove}
        onPointerUp={endDrag}
        onPointerCancel={endDrag}
        onClickCapture={handleClickCapture}
        aria-label="Recent requests table"
      >
        {children}
      </div>
    </>
  );
}

function SearchInput({
  value,
  onChange,
  onSubmit,
  placeholder,
}: {
  value: string;
  onChange: (value: string) => void;
  onSubmit?: () => void;
  placeholder: string;
}) {
  // Controlled and synchronous: the parent filter state always reflects what the
  // input shows, so actions like Refresh/Export never read a stale value. The
  // per-keystroke fetch is debounced in the parent instead (see loadRequests).
  return (
    <div className="relative min-w-[160px] flex-1 sm:min-w-[200px]">
      <svg
        className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-gray-500"
        fill="none"
        viewBox="0 0 24 24"
        stroke="currentColor"
        strokeWidth={2}
        aria-hidden="true"
      >
        <path
          strokeLinecap="round"
          strokeLinejoin="round"
          d="m21 21-4.35-4.35M17 11a6 6 0 1 1-12 0 6 6 0 0 1 12 0Z"
        />
      </svg>
      <input
        type="text"
        value={value}
        onChange={(e) => onChange(e.target.value)}
        onKeyDown={(e) => {
          if (e.key === 'Enter') onSubmit?.();
        }}
        placeholder={placeholder}
        aria-label={placeholder}
        className="h-8 w-full rounded-lg border border-gray-200 bg-white pl-9 pr-3 text-[13px] placeholder:text-gray-500 transition-shadow focus:border-gray-400 focus:outline-none focus:ring-2 focus:ring-gray-900/5"
      />
    </div>
  );
}

/** How far back "Clear errors" reaches. The backend accepts up to 24 hours. */
const CLEAR_ERROR_SPANS = [
  { hours: 1, label: 'The past hour' },
  { hours: 24, label: 'The past day (24 hours)' },
] as const;

/** The confirmation's body: what is deleted, and from how far back. */
function ClearErrorsSpan({ onChange }: { onChange: (hours: number) => void }) {
  const [hours, setHours] = useState<number>(CLEAR_ERROR_SPANS[0].hours);
  const name = useId();
  return (
    <div className="space-y-3">
      <p>
        Every account&apos;s requests that ended in an error, for every model, are permanently
        removed from the request log and its metrics, client disconnects included.{' '}
        <strong className="font-medium text-gray-900">
          The filters above the list do not narrow this.
        </strong>{' '}
        Batch requests are kept. This cannot be undone.
      </p>
      <fieldset className="space-y-1.5">
        <legend className="mb-1 text-[12px] font-medium text-gray-700">Delete errors from</legend>
        {CLEAR_ERROR_SPANS.map((span) => (
          <label key={span.hours} className="flex items-center gap-2 text-[13px] text-gray-700">
            <input
              type="radio"
              name={name}
              value={span.hours}
              checked={hours === span.hours}
              onChange={() => {
                setHours(span.hours);
                onChange(span.hours);
              }}
            />
            {span.label}
          </label>
        ))}
      </fieldset>
    </div>
  );
}

/** The stretch an address names, or null unless both ends are instants in order. */
function windowFrom(start: string, end: string): RequestWindow | null {
  const startMs = Date.parse(start);
  const endMs = Date.parse(end);
  if (Number.isNaN(startMs) || Number.isNaN(endMs) || endMs <= startMs) return null;
  return { start: new Date(startMs).toISOString(), end: new Date(endMs).toISOString() };
}

/** The stretch a bar covers: from its start, one bar width on. */
function barWindow(bucket: AdminRequestMetricsBucket, bucketMinutes: number): RequestWindow {
  const start = new Date(bucket.start_time);
  return {
    start: start.toISOString(),
    end: new Date(start.getTime() + bucketMinutes * 60_000).toISOString(),
  };
}

/** A stretch in the browser's time zone: "Nov 7, 16:00 – 16:05", or across days in full. */
export function formatRequestWindow(window: RequestWindow): string {
  const start = new Date(window.start);
  const end = new Date(window.end);
  const day = (d: Date) => d.toLocaleDateString('en-US', { month: 'short', day: 'numeric' });
  const time = (d: Date) =>
    d.toLocaleTimeString('en-US', { hour: '2-digit', minute: '2-digit', hourCycle: 'h23' });
  const sameDay = start.toDateString() === end.toDateString();
  return `${day(start)}, ${time(start)} – ${sameDay ? '' : `${day(end)}, `}${time(end)}`;
}

/**
 * One lookback window's volume. The figures count the requests callers made
 * directly; each bar stacks the batch worker's on top, in violet. A bar is a
 * button that lists its requests below.
 */
function RequestMetricsCard({
  metric,
  selected = null,
  onSelect,
}: {
  metric: AdminRequestMetricsWindow;
  // The stretch the list is narrowed to: its bar, if this card has it, is marked.
  // Both ends count: an hour bar and a five-minute bar can start together.
  selected?: RequestWindow | null;
  onSelect: (window: RequestWindow, bucket: AdminRequestMetricsBucket) => void;
}) {
  const stackedCount = (bucket: AdminRequestMetricsBucket) =>
    bucket.request_count + bucket.batch_request_count;
  const maxRequests = Math.max(...metric.buckets.map(stackedCount), 1);
  // Split out of `error_requests` by the backend, so the two are read side by
  // side.
  const disconnects = metric.client_disconnect_requests;
  const batchRequests = metric.batch_requests;

  return (
    <RequestVolumeCard
      label={metric.label}
      total={metric.total_requests}
      ok={metric.success_requests}
      failed={metric.error_requests}
      averageLatencyMs={metric.avg_latency_ms}
      afterFailed={
        disconnects > 0 && (
          <div title="Client disconnects: the caller hung up mid-stream (status 499 with the gateway's own cancellation marker). Counted apart from errors — not a service fault.">
            <span className="text-amber-600">{disconnects.toLocaleString()}</span> disc
          </div>
        )
      }
      afterAverage={
        batchRequests > 0 && (
          <div title="Requests the batch worker ran in this window. Waits while a model was queued for capacity are left out. They are not in the figures above; each bar stacks them on top, in violet.">
            <span className="text-violet-600">{batchRequests.toLocaleString()}</span> batch
          </div>
        )
      }
    >
      <div className="mt-4 flex h-16 items-end gap-px overflow-hidden rounded-md bg-gray-50 px-1 py-1">
        {metric.buckets.map((bucket) => {
          const batch = bucket.batch_request_count;
          const stacked = bucket.request_count + batch;
          const height = stacked === 0 ? 2 : (stacked / maxRequests) * 100;
          const bucketDisconnects = bucket.client_disconnect_count;
          // Disconnects are excluded here on purpose: a bar goes red to flag a
          // window where the gateway is failing, and a run of callers hanging up
          // mid-stream is not that. Batch failures are left out too: the batch
          // worker retries them, and they are not what a caller saw.
          const isErrorHeavy = bucket.error_count > 0 && bucket.error_count >= bucket.success_count;
          const window = barWindow(bucket, metric.bucket_minutes);
          const isSelected = selected?.start === window.start && selected.end === window.end;
          const summary = `${formatRequestWindow(window)}: ${bucket.request_count} requests, ${
            bucket.error_count
          } errors, ${bucketDisconnects} client disconnects${
            batch > 0 ? `, ${batch} batch (${bucket.batch_error_count} failed)` : ''
          }`;
          const segments = (
            <>
              {batch > 0 && (
                <span
                  data-segment="batch"
                  className="block w-full shrink-0 bg-violet-400"
                  style={{ height: `${(batch / stacked) * 100}%` }}
                />
              )}
              <span
                data-segment="interactive"
                // Near-black ink on the gray-50 well. Dark mode turns that well
                // into the canvas, so request-volume-ink is what lightens it.
                className={`block w-full flex-1 ${
                  isErrorHeavy ? 'bg-red-400' : 'bg-gray-900 request-volume-ink'
                }`}
              />
            </>
          );
          const barClass = 'flex min-w-0 flex-1 flex-col justify-end overflow-hidden rounded-t-sm';
          return (
            <button
              key={bucket.start_time}
              type="button"
              onClick={() => onSelect(window, bucket)}
              aria-label={`List the requests of ${formatRequestWindow(window)}`}
              aria-pressed={isSelected}
              title={`${summary}. Click to list them.`}
              className={`${barClass} relative cursor-pointer transition-opacity hover:opacity-75 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-1 focus-visible:outline-blue-500`}
              style={{ height: `${height}%` }}
            >
              {segments}
              {isSelected && (
                // Over the segments: a ring on the bar itself would lie beneath them.
                <span
                  aria-hidden="true"
                  className="pointer-events-none absolute inset-0 rounded-t-sm ring-2 ring-inset ring-blue-500"
                />
              )}
            </button>
          );
        })}
      </div>
    </RequestVolumeCard>
  );
}

/**
 * The request log, newest first, with its filters, export and summaries.
 *
 * `source` says whose requests: `interactive` (the Recent Requests tab) lists
 * every request a caller made directly and leaves the batch worker's out, so a
 * large batch cannot bury them; `batch` (Batches → Request log) lists only the
 * batch worker's, one row per attempt, narrowed to one batch by
 * `initialBatchId` or by clicking a row's batch, and opened on one model
 * (`initialModel`, matched exactly while the filter shows it, where a typed
 * model matches every id containing it) or outcome (`initialOutcome`, one of the batch list's:
 * `errors` or `model_queued`), as a "See the errors" link does; the
 * interactive list ignores these two. The batch list leaves out
 * what describes interactive traffic or never changes for batch work: the
 * volume cards (interactive requests, with the batch worker's stacked on each
 * bar), the per-endpoint streaming summaries, Clear errors, the user, client,
 * decode and turns columns, the client-disconnect outcomes, and the expanded
 * row's IP, user agent, referer, stream and TTFT.
 *
 * Clicking a volume bar narrows the list to that bar's stretch;
 * `initialWindowStart` / `initialWindowEnd` (ISO instants, from the address)
 * open the list narrowed to one.
 */
export function RequestsTab({
  source = 'interactive',
  initialBatchId = '',
  initialModel = '',
  initialOutcome = '',
  initialWindowStart = '',
  initialWindowEnd = '',
}: {
  source?: RequestSource;
  initialBatchId?: string;
  initialModel?: string;
  initialOutcome?: string;
  initialWindowStart?: string;
  initialWindowEnd?: string;
} = {}) {
  const money = useMoney();
  const isBatch = source === 'batch';
  // The model the address names, on the batch list only. While the filter
  // still shows it, it is matched exactly: a link to one model's requests must
  // not take in every model whose id contains it, as a typed filter does.
  const addressModel = isBatch ? initialModel : '';
  const isAddressModel = useCallback(
    (filter: string) => addressModel !== '' && filter === addressModel,
    [addressModel],
  );
  const toast = useAccountToast();
  // Requests state
  const [reqEntries, setReqEntries] = useState<AdminRecentRequestItem[]>([]);
  const [reqTotal, setReqTotal] = useState(0);
  // False when the backend gave up counting every match in time: `reqTotal` is
  // then only the rows through this page, and there is no page count to show.
  const [reqTotalExact, setReqTotalExact] = useState(true);
  const [reqHasMore, setReqHasMore] = useState(false);
  const [reqLoading, setReqLoading] = useState(false);
  // Why the last read failed, and the query the rows on screen answer.
  const [reqError, setReqError] = useState<string | null>(null);
  const shownQueryRef = useRef<string | null>(null);
  const [reqOffset, setReqOffset] = useState(0);
  const [reqUserFilter, setReqUserFilter] = useState('');
  const [reqModelFilter, setReqModelFilter] = useState(addressModel);
  // Set by clicking a session on a row rather than typed, so it needs no
  // debounce: one click, one fetch. Empty means "every session".
  const [reqSessionFilter, setReqSessionFilter] = useState('');
  // One batch, exact, on the batch list: from the address (the Request log
  // link in a batch's details) or a click on a row's batch. Empty: every batch.
  const [reqBatchFilter, setReqBatchFilter] = useState(initialBatchId);
  // Debounced copies of the text filters drive the fetch, so typing doesn't fire
  // a request per keystroke. The raw values above stay synchronous for the
  // inputs and for actions (Refresh/Export) that must read the current filters.
  const [debouncedUserFilter, setDebouncedUserFilter] = useState('');
  const [debouncedModelFilter, setDebouncedModelFilter] = useState(addressModel);
  // Outcome class shown in the table. Client disconnects (status 499 — the
  // caller hung up mid-stream) are logged with an `error` string but are not a
  // service fault, so "Errors" alone can be dominated by them; the other two
  // options read them on their own or keep them out while triaging failures.
  const [reqOutcome, setReqOutcome] = useState<RequestOutcome>(() =>
    isBatch ? batchOutcomeFrom(initialOutcome) : 'all',
  );
  // Request-type and lookback-window filters. The admin view is a global,
  // time-ordered stream dominated by chat traffic, so sparse embedding requests
  // (tagged request_type="embedding") are easily buried below the first page —
  // this is why they appear "missing" here while still visible in a user's own
  // low-volume Recent Requests. The type filter surfaces them; the lookback
  // exposes the backend's existing `days` window (default 7, max 90).
  const [reqType, setReqType] = useState<'all' | 'chat' | 'embedding'>('all');
  const [reqDays, setReqDays] = useState(7);
  // One stretch of time instead of the lookback: a clicked volume bar, or the
  // address. `batchCount` is the bar's batch requests, for the link to them.
  const [reqWindow, setReqWindow] = useState<(RequestWindow & { batchCount?: number }) | null>(() =>
    windowFrom(initialWindowStart, initialWindowEnd),
  );
  const [reqExpandedId, setReqExpandedId] = useState<string | null>(null);
  const [reqContentCache, setReqContentCache] = useState<
    Map<
      string,
      {
        prompt: string | null;
        response: string | null;
        reasoning_content: string | null;
        loading: boolean;
        error?: string;
      }
    >
  >(() => new Map());
  const [reqJumpPage, setReqJumpPage] = useState('');
  const [reqMetrics, setReqMetrics] = useState<AdminRequestMetricsWindow[]>([]);
  const [reqMetricsLoading, setReqMetricsLoading] = useState(false);
  const filtersRef = useRef<HTMLDivElement>(null);
  // Bumped by Refresh / Clear errors so the per-endpoint performance panel
  // reloads alongside the volume cards and the list. Filter changes reload it
  // on their own (it takes the same filters as props).
  const [perfRefreshKey, setPerfRefreshKey] = useState(0);
  const reqJumpInputId = useId();
  const [showExportPanel, setShowExportPanel] = useState(false);
  const [exportStartDate, setExportStartDate] = useState('');
  const [exportEndDate, setExportEndDate] = useState(() => new Date().toISOString().slice(0, 10));
  const [exportIncludeContent, setExportIncludeContent] = useState(false);
  // Offered while the deployment asks for research consent: the export then
  // takes only what accounts sent after consenting.
  const { features } = useSiteConfig();
  const [exportResearchOnly, setExportResearchOnly] = useState(false);
  const [exportLoading, setExportLoading] = useState(false);
  const clearConfirmation = useConfirmAction();
  const requestClearConfirmation = clearConfirmation.request;
  const clearingErrors = clearConfirmation.busy;

  // Follow the address when it names another batch (back/forward, a new link).
  useEffect(() => {
    setReqBatchFilter(initialBatchId);
    setReqOffset(0);
  }, [initialBatchId]);

  // And another stretch.
  useEffect(() => {
    setReqWindow(windowFrom(initialWindowStart, initialWindowEnd));
    setReqOffset(0);
  }, [initialWindowStart, initialWindowEnd]);

  // And, on the batch list, another model or outcome (a "See the errors"
  // link): the model at once, without the typing debounce.
  useEffect(() => {
    setReqModelFilter(addressModel);
    setDebouncedModelFilter(addressModel);
    setReqOffset(0);
  }, [addressModel]);
  useEffect(() => {
    if (!isBatch) return;
    setReqOutcome(batchOutcomeFrom(initialOutcome));
    setReqOffset(0);
  }, [isBatch, initialOutcome]);

  // Monotonic id for list fetches so an out-of-order response (e.g. a slow
  // request issued under an older filter) can't overwrite a newer one.
  const reqSeqRef = useRef(0);

  // Callers pass the filters to fetch with: the debounce effect passes the
  // debounced values, while manual actions (Refresh, Clear errors) pass the
  // raw visible filters so they always reflect what the admin sees. Refresh
  // also asks for a fresh total rather than the one the backend cached.
  const loadRequests = useCallback(
    async (userFilter: string, modelFilter: string, refresh = false) => {
      const seq = ++reqSeqRef.current;
      const query = JSON.stringify([
        reqOffset,
        userFilter,
        modelFilter,
        reqOutcome,
        reqType,
        reqDays,
        reqSessionFilter,
        source,
        reqBatchFilter,
        reqWindow && [reqWindow.start, reqWindow.end],
      ]);
      setReqLoading(true);
      setReqError(null);
      try {
        const d = await listRecentRequests(
          REQ_PAGE_SIZE,
          reqOffset,
          userFilter || undefined,
          modelFilter || undefined,
          reqOutcome,
          reqType === 'all' ? undefined : reqType,
          reqDays,
          reqSessionFilter || undefined,
          refresh,
          {
            source,
            batchId: (isBatch && reqBatchFilter) || undefined,
            modelExact: isAddressModel(modelFilter) || undefined,
          },
          reqWindow && { start: reqWindow.start, end: reqWindow.end },
        );
        if (seq !== reqSeqRef.current) return;
        shownQueryRef.current = query;
        setReqEntries(d.requests);
        setReqTotal(d.total);
        setReqTotalExact(d.total_exact);
        setReqHasMore(d.has_more);
      } catch (e) {
        if (seq !== reqSeqRef.current) return;
        const message = getErrorMessage(e);
        setReqError(message);
        toast.error(message);
        // The rows of another query are not this one's; a failed Refresh keeps its own.
        if (shownQueryRef.current !== query) {
          shownQueryRef.current = null;
          setReqEntries([]);
          setReqTotal(0);
          setReqTotalExact(true);
          setReqHasMore(false);
        }
      } finally {
        if (seq === reqSeqRef.current) setReqLoading(false);
      }
    },
    [
      reqOffset,
      reqOutcome,
      reqType,
      reqDays,
      reqSessionFilter,
      source,
      isBatch,
      reqBatchFilter,
      reqWindow,
      isAddressModel,
      toast,
    ],
  );

  // Debounce text-filter changes into the values that drive the fetch. Offset
  // and "errors only" changes are applied immediately (they don't go through
  // here), so pagination stays snappy.
  useEffect(() => {
    const timer = setTimeout(() => {
      setDebouncedUserFilter(reqUserFilter);
      setDebouncedModelFilter(reqModelFilter);
    }, 300);
    return () => clearTimeout(timer);
  }, [reqUserFilter, reqModelFilter]);

  // Flush the debounce so pressing Enter searches immediately.
  const flushFilterSearch = useCallback(() => {
    setDebouncedUserFilter(reqUserFilter);
    setDebouncedModelFilter(reqModelFilter);
  }, [reqUserFilter, reqModelFilter]);

  const loadRequestMetrics = useCallback(async () => {
    setReqMetricsLoading(true);
    try {
      // The requests callers made, with the batch worker's beside them per bar.
      const d = await getRequestMetrics('interactive');
      setReqMetrics(d.windows);
    } catch (e) {
      toast.error(getErrorMessage(e));
    } finally {
      setReqMetricsLoading(false);
    }
  }, [toast]);

  const handleClearErrors = useCallback(() => {
    // The dialog's choice, read when the admin confirms. A mutable object, not
    // state: the dialog's body is built once, here, so its radios report to it.
    const span: { hours: number } = { hours: CLEAR_ERROR_SPANS[0].hours };
    requestClearConfirmation({
      title: 'Delete error requests?',
      confirmLabel: 'Delete error requests',
      busyLabel: 'Deleting…',
      tone: 'danger',
      body: (
        <ClearErrorsSpan
          onChange={(hours) => {
            span.hours = hours;
          }}
        />
      ),
      run: async () => {
        const result = await clearErrorRequests(span.hours, source);
        toast.success(result.message);
        loadRequests(reqUserFilter, reqModelFilter);
        loadRequestMetrics();
        setPerfRefreshKey((key) => key + 1);
      },
    });
  }, [
    requestClearConfirmation,
    toast,
    loadRequests,
    reqUserFilter,
    reqModelFilter,
    loadRequestMetrics,
    source,
  ]);

  useEffect(() => {
    loadRequests(debouncedUserFilter, debouncedModelFilter);
  }, [loadRequests, debouncedUserFilter, debouncedModelFilter]);

  useEffect(() => {
    // The volume cards count every request; the batch list shows none of them.
    if (!isBatch) loadRequestMetrics();
  }, [isBatch, loadRequestMetrics]);

  // A bar's stretch, or none when the bar already chosen is clicked again. The
  // list is below the cards, so it is brought into view.
  const handleSelectWindow = useCallback(
    (window: RequestWindow, bucket: AdminRequestMetricsBucket) => {
      setReqWindow((current) =>
        current?.start === window.start && current.end === window.end
          ? null
          : { ...window, batchCount: bucket.batch_request_count ?? 0 },
      );
      setReqOffset(0);
      filtersRef.current?.scrollIntoView?.({ behavior: 'smooth', block: 'start' });
    },
    [],
  );

  const handleRefresh = () => {
    if (!isBatch) loadRequestMetrics();
    loadRequests(reqUserFilter, reqModelFilter, true);
    // Flush the debounce first so the performance panel refetches with
    // whatever the filter inputs currently show, like the list.
    flushFilterSearch();
    if (!isBatch) setPerfRefreshKey((key) => key + 1);
  };

  const handleToggleRequestRow = useCallback(
    (requestId: string) => {
      // Compute the next expanded id and decide whether to fetch *outside*
      // the state updater so React strict-mode's double-invoke of updaters
      // can't kick off duplicate fetches or race the cache.
      const next = reqExpandedId === requestId ? null : requestId;
      setReqExpandedId(next);
      if (next === null) return;
      // Opening the row again retries a load that failed, and only that.
      const cached = reqContentCache.get(next);
      if (cached && !cached.error) return;
      setReqContentCache((prev) => {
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
          setReqContentCache((prev) => {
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
          setReqContentCache((prev) => {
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
    [reqExpandedId, reqContentCache],
  );

  const refreshButton = (
    <div className="flex items-center gap-2">
      {(reqMetricsLoading || reqLoading) && (
        <span className="h-4 w-4 animate-spin rounded-full border-2 border-gray-200 border-t-gray-900" />
      )}
      <button
        type="button"
        onClick={handleRefresh}
        disabled={reqMetricsLoading || reqLoading}
        className="rounded-lg border border-gray-200 bg-white px-3 py-2 text-[13px] text-gray-600 hover:bg-gray-50 disabled:opacity-50"
      >
        Refresh
      </button>
    </div>
  );

  return (
    <div className={isBatch ? undefined : 'mt-6'}>
      {isBatch ? (
        <div className="mb-4 flex items-center justify-between gap-3">
          <div>
            <h2 className="text-[15px] font-semibold text-gray-900">Batch request log</h2>
            {/* A row is logged only when an attempt ends, so this page cannot
                say what is running or waiting: it points to the pages that do. */}
            <p className="text-[12px] text-gray-500">
              Every attempt the batch worker sent upstream, newest first. What is running or waiting
              now is on{' '}
              <Link
                href={BATCHES_PATH}
                prefetch={false}
                className="text-gray-600 underline decoration-gray-300 underline-offset-2 hover:text-gray-900"
              >
                Batches
              </Link>{' '}
              and{' '}
              <Link
                href={BATCH_MODELS_PATH}
                prefetch={false}
                className="text-gray-600 underline decoration-gray-300 underline-offset-2 hover:text-gray-900"
              >
                Models
              </Link>
              .
            </p>
          </div>
          {refreshButton}
        </div>
      ) : (
        /* Request metrics */
        <div className="mb-6">
          <div className="mb-3 flex items-center justify-between">
            <div>
              <h2 className="text-[15px] font-semibold text-gray-900">Request volume</h2>
              <p className="text-[12px] text-gray-500">
                Requests callers made directly, over short and long lookback windows. Each bar
                stacks the batch worker&apos;s requests on top, in{' '}
                <span className="text-violet-600">violet</span>; click a bar to list its requests.
              </p>
            </div>
            {refreshButton}
          </div>
          {reqMetrics.length > 0 ? (
            <div className="grid gap-3 sm:grid-cols-2">
              {reqMetrics.map((metric) => (
                <RequestMetricsCard
                  key={metric.key}
                  metric={metric}
                  selected={reqWindow}
                  onSelect={handleSelectWindow}
                />
              ))}
            </div>
          ) : !reqMetricsLoading ? (
            <div className="rounded-xl border border-dashed border-gray-200 py-8 text-center">
              <p className="text-[13px] text-gray-500">No request metrics available.</p>
            </div>
          ) : null}
        </div>
      )}

      {/* Filters */}
      <div
        ref={filtersRef}
        className="flex scroll-mt-4 flex-wrap items-center gap-3 rounded-xl border border-gray-200 bg-white p-3 shadow-sm"
      >
        <SearchInput
          value={reqUserFilter}
          onChange={(value) => {
            setReqUserFilter(value);
            setReqOffset(0);
          }}
          onSubmit={flushFilterSearch}
          placeholder="Search user ID, name, or email…"
        />
        <SearchInput
          value={reqModelFilter}
          onChange={(value) => {
            setReqModelFilter(value);
            setReqOffset(0);
          }}
          onSubmit={flushFilterSearch}
          placeholder="Filter by model…"
        />
        {reqSessionFilter ? (
          <span className="inline-flex items-center gap-1.5 rounded-lg border border-gray-200 bg-gray-50 py-1 pl-2 pr-1 text-[13px] text-gray-600">
            <span className="text-gray-500">Session</span>
            <span className="font-mono text-[12px] text-gray-800" title={reqSessionFilter}>
              {shortSessionId(reqSessionFilter)}
            </span>
            <button
              onClick={() => {
                setReqSessionFilter('');
                setReqOffset(0);
              }}
              aria-label="Clear session filter"
              className="rounded px-1 text-gray-500 transition hover:bg-gray-200 hover:text-gray-700"
            >
              ×
            </button>
          </span>
        ) : null}
        {isBatch && reqBatchFilter ? (
          <span className="inline-flex items-center gap-1.5 rounded-lg border border-gray-200 bg-gray-50 py-1 pl-2 pr-1 text-[13px] text-gray-600">
            <span className="text-gray-500">Batch</span>
            <span className="font-mono text-[12px] text-gray-800" title={reqBatchFilter}>
              {shortBatchId(reqBatchFilter)}
            </span>
            <button
              onClick={() => {
                setReqBatchFilter('');
                setReqOffset(0);
              }}
              aria-label="Clear batch filter"
              className="rounded px-1 text-gray-500 transition hover:bg-gray-200 hover:text-gray-700"
            >
              ×
            </button>
          </span>
        ) : null}
        <label className="flex select-none items-center gap-1.5 text-[13px] text-gray-600">
          Outcome
          <Select<RequestOutcome>
            value={reqOutcome}
            onValueChange={(next) => {
              setReqOutcome(next);
              setReqOffset(0);
            }}
            options={
              isBatch
                ? BATCH_OUTCOME_OPTIONS
                : [
                    { value: 'all', label: 'All' },
                    { value: 'errors', label: 'Errors' },
                    { value: 'errors_excluding_disconnects', label: 'Errors, no disconnects' },
                    { value: 'client_disconnect', label: 'Client disconnects' },
                    { value: 'model_queued', label: 'Model queued' },
                  ]
            }
            aria-label="Filter by outcome"
            title={
              isBatch
                ? BATCH_OUTCOME_TITLE
                : 'A client disconnect is the caller hanging up mid-stream. It is logged with an error string, so “Errors” includes it — the other two options read those rows on their own, or hold them out of the way. An upstream that answers 499 stays an error. “Model queued” is an on-demand model waiting for a GPU: nothing ran and a batch retries it, so it is not an error.'
            }
            className="w-44"
          />
        </label>
        <label className="flex select-none items-center gap-1.5 text-[13px] text-gray-600">
          Type
          <Select<'all' | 'chat' | 'embedding'>
            value={reqType}
            onValueChange={(next) => {
              setReqType(next);
              setReqOffset(0);
            }}
            options={[
              { value: 'all', label: 'All' },
              { value: 'chat', label: 'Chat' },
              { value: 'embedding', label: 'Embedding' },
            ]}
            aria-label="Filter by request type"
            className="w-32"
          />
        </label>
        {reqWindow ? (
          // A stretch replaces the lookback until it is cleared.
          <span className="inline-flex items-center gap-1.5 rounded-lg border border-gray-200 bg-gray-50 py-1 pl-2 pr-1 text-[13px] text-gray-600">
            <span className="text-gray-500">Window</span>
            <span className="tabular-nums text-gray-800">{formatRequestWindow(reqWindow)}</span>
            <button
              onClick={() => {
                setReqWindow(null);
                setReqOffset(0);
              }}
              aria-label="Clear window filter"
              className="rounded px-1 text-gray-500 transition hover:bg-gray-200 hover:text-gray-700"
            >
              ×
            </button>
          </span>
        ) : (
          <label className="flex select-none items-center gap-1.5 text-[13px] text-gray-600">
            Last
            <Select
              value={String(reqDays)}
              onValueChange={(next) => {
                setReqDays(Number(next));
                setReqOffset(0);
              }}
              options={[
                { value: '1', label: '24h' },
                { value: '7', label: '7d' },
                { value: '30', label: '30d' },
                { value: '90', label: '90d' },
              ]}
              aria-label="Lookback window"
              className="w-24"
            />
          </label>
        )}
        {!isBatch && reqWindow?.batchCount ? (
          <Link
            href={`${BATCH_REQUESTS_PATH}?${new URLSearchParams({
              from: reqWindow.start,
              to: reqWindow.end,
            }).toString()}`}
            prefetch={false}
            className="text-[13px] text-violet-700 underline decoration-violet-300 underline-offset-2 hover:text-violet-900"
          >
            {reqWindow.batchCount.toLocaleString()} batch{' '}
            {reqWindow.batchCount === 1 ? 'request' : 'requests'} in this window
          </Link>
        ) : null}
        <span
          className="inline-flex items-center rounded-full bg-gray-100 px-2.5 py-1 text-[12px] font-medium tabular-nums text-gray-600"
          title={
            reqTotalExact
              ? undefined
              : 'Counting every match took too long, so this counts only the rows loaded so far.'
          }
        >
          {reqError && reqEntries.length === 0
            ? 'Not loaded'
            : `${reqTotal.toLocaleString()}${reqTotalExact ? '' : '+'} entries`}
        </span>
        {isBatch ? null : (
          <button
            type="button"
            onClick={handleClearErrors}
            disabled={clearingErrors}
            className="ml-auto h-8 rounded-lg border border-red-200 bg-white px-3 text-[13px] font-medium text-red-600 transition-colors hover:bg-red-50 disabled:opacity-50"
          >
            {clearingErrors ? 'Clearing…' : 'Clear errors…'}
          </button>
        )}
        {clearConfirmation.dialog}
        <button
          type="button"
          onClick={() => setShowExportPanel((v) => !v)}
          className={`${isBatch ? 'ml-auto ' : ''}h-8 rounded-lg border border-gray-200 bg-white px-3 text-[13px] font-medium text-gray-600 transition-colors hover:bg-gray-50`}
        >
          Export JSONL
        </button>
      </div>

      {isBatch ? null : (
        <p className="mt-2 px-1 text-[12px] text-gray-500">
          Requests the batch worker ran are not listed here; see{' '}
          <Link
            href={BATCH_REQUESTS_PATH}
            prefetch={false}
            className="text-gray-600 underline decoration-gray-300 underline-offset-2 hover:text-gray-900"
          >
            Batches → Request log
          </Link>
          .
        </p>
      )}

      {showExportPanel && (
        <div className="mt-3 rounded-lg border border-gray-200 bg-gray-50 p-4">
          <div className="flex flex-wrap items-end gap-3">
            <label className="flex flex-col gap-1">
              <span className="text-[12px] text-gray-500">Start date (UTC)</span>
              <input
                type="date"
                value={exportStartDate}
                onChange={(e) => setExportStartDate(e.target.value)}
                className="rounded-lg border border-gray-200 bg-white px-3 py-2 text-[13px] focus:border-gray-400 focus:outline-none"
              />
            </label>
            <label className="flex flex-col gap-1">
              <span className="text-[12px] text-gray-500">End date (UTC)</span>
              <input
                type="date"
                value={exportEndDate}
                onChange={(e) => setExportEndDate(e.target.value)}
                className="rounded-lg border border-gray-200 bg-white px-3 py-2 text-[13px] focus:border-gray-400 focus:outline-none"
              />
            </label>
            <label className="flex items-center gap-1.5 pb-2 text-[13px] text-gray-600 cursor-pointer select-none">
              <input
                type="checkbox"
                checked={exportIncludeContent}
                onChange={(e) => setExportIncludeContent(e.target.checked)}
                className="rounded border-gray-300"
              />
              Include prompt &amp; response
            </label>
            {features.researchConsent && (
              <label
                className="flex items-center gap-1.5 pb-2 text-[13px] text-gray-600 cursor-pointer select-none"
                title="Only requests sent after their account consented to research use, with accounts named by id alone (no name or email). Accounts that never consented are left out."
              >
                <input
                  type="checkbox"
                  checked={exportResearchOnly}
                  onChange={(e) => setExportResearchOnly(e.target.checked)}
                  className="rounded border-gray-300"
                />
                Research consent only
              </label>
            )}
            <div className="ml-auto flex items-center gap-2 pb-2">
              <button
                type="button"
                onClick={() => {
                  setShowExportPanel(false);
                  setExportStartDate('');
                  setExportEndDate(new Date().toISOString().slice(0, 10));
                  setExportIncludeContent(false);
                  setExportResearchOnly(false);
                }}
                className="rounded-lg border border-gray-200 bg-white px-3 py-2 text-[13px] text-gray-600 hover:bg-gray-50"
              >
                Cancel
              </button>
              <button
                type="button"
                disabled={
                  !exportStartDate ||
                  exportLoading ||
                  (!!exportEndDate && exportEndDate < exportStartDate)
                }
                onClick={async () => {
                  if (!exportStartDate) return;
                  setExportLoading(true);
                  try {
                    await exportRequests({
                      startTime: new Date(`${exportStartDate}T00:00:00Z`).toISOString(),
                      // The end is included, and rows are stamped in microseconds,
                      // which a Date cannot hold.
                      endTime: exportEndDate ? `${exportEndDate}T23:59:59.999999Z` : undefined,
                      userId: reqUserFilter || undefined,
                      sessionId: reqSessionFilter || undefined,
                      modelId: reqModelFilter || undefined,
                      modelExact: isAddressModel(reqModelFilter) || undefined,
                      outcome: reqOutcome === 'all' ? undefined : reqOutcome,
                      requestType: reqType === 'all' ? undefined : reqType,
                      source,
                      batchId: (isBatch && reqBatchFilter) || undefined,
                      includeContent: exportIncludeContent || undefined,
                      researchConsent:
                        (features.researchConsent && exportResearchOnly) || undefined,
                    });
                    setShowExportPanel(false);
                    // The browser takes the download from here, and the console
                    // cannot see how it goes: a link refused at the last moment
                    // shows only as a failed download in the browser's list.
                    toast.success("Download requested. Check your browser's downloads.");
                  } catch (err) {
                    toast.error(
                      `Export failed: ${err instanceof Error ? err.message : 'Unknown error'}`,
                    );
                  } finally {
                    setExportLoading(false);
                  }
                }}
                className="rounded-lg bg-gray-900 px-3 py-2 text-[13px] text-white hover:bg-gray-700 disabled:opacity-50"
              >
                {exportLoading ? 'Starting…' : 'Export'}
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Per-endpoint latency/throughput summary. Takes the filters below it but
          not the lookback: it has its own window selector (1h by default, up
          to 7d), since TTFT and decode throughput average away over a week. */}
      {isBatch ? null : (
        <RequestPerformancePanel
          userFilter={debouncedUserFilter}
          sessionFilter={reqSessionFilter}
          modelFilter={debouncedModelFilter}
          requestType={reqType}
          outcome={reqOutcome}
          refreshKey={perfRefreshKey}
          source={source}
        />
      )}

      {/* Requests sent to a model's offload route, over a fixed 24h and under
          the same filters as the performance summary above. */}
      {isBatch ? null : (
        <OffloadedRequestsPanel
          userFilter={debouncedUserFilter}
          sessionFilter={reqSessionFilter}
          modelFilter={debouncedModelFilter}
          requestType={reqType}
          outcome={reqOutcome}
          refreshKey={perfRefreshKey}
          source={source}
        />
      )}

      {reqError ? (
        <div className="mt-4">
          <AdminNotice
            role="alert"
            action={
              <button
                type="button"
                onClick={() => loadRequests(reqUserFilter, reqModelFilter)}
                className={NOTICE_ACTION}
              >
                Retry
              </button>
            }
          >
            The requests could not be loaded: {reqError}
          </AdminNotice>
        </div>
      ) : null}

      {/* Table */}
      <div className="mt-4 rounded-2xl border border-gray-200 bg-white shadow-sm">
        {reqLoading ? (
          <div className="flex flex-col items-center justify-center gap-3 py-24">
            <span className="h-6 w-6 animate-spin rounded-full border-2 border-gray-200 border-t-gray-900" />
            <p className="text-[12px] text-gray-500">Loading requests…</p>
          </div>
        ) : reqError && reqEntries.length === 0 ? null : reqEntries.length === 0 ? (
          <div className="flex flex-col items-center justify-center gap-2 py-24 text-center">
            <div className="flex h-12 w-12 items-center justify-center rounded-full bg-gray-50 ring-1 ring-inset ring-gray-100">
              <svg
                className="h-6 w-6 text-gray-300"
                fill="none"
                viewBox="0 0 24 24"
                stroke="currentColor"
                strokeWidth={1.5}
                aria-hidden="true"
              >
                <path
                  strokeLinecap="round"
                  strokeLinejoin="round"
                  d="M2.25 13.5h3.86a2.25 2.25 0 0 1 2.012 1.244l.256.512a2.25 2.25 0 0 0 2.013 1.244h3.218a2.25 2.25 0 0 0 2.013-1.244l.256-.512a2.25 2.25 0 0 1 2.013-1.244h3.859m-19.5.338V18a2.25 2.25 0 0 0 2.25 2.25h15A2.25 2.25 0 0 0 21.75 18v-4.162c0-.224-.034-.447-.1-.661L19.24 5.338a2.25 2.25 0 0 0-2.15-1.588H6.911a2.25 2.25 0 0 0-2.15 1.588L2.35 13.177a2.25 2.25 0 0 0-.1.661Z"
                />
              </svg>
            </div>
            <p className="text-[13px] font-medium text-gray-600">
              {isBatch ? 'No batch requests found' : 'No requests found'}
            </p>
            <p className="text-[12px] text-gray-500">
              {isBatch
                ? // The likeliest reasons a batch's own link opens empty: its
                  // requests have not ended an attempt yet, or it is older
                  // than the lookback, which the batch filter does not widen.
                  'An attempt is logged once it ends, so requests still waiting or running are not listed. For an older batch, choose a longer lookback.'
                : 'Try adjusting your filters or the lookback window.'}
            </p>
          </div>
        ) : (
          <RequestTableScrollArea>
            <table className="min-w-full">
              <thead className="bg-gray-50/80">
                {isBatch ? (
                  <tr className="border-b border-gray-200">
                    {BATCH_COLUMNS.map((label, i) => (
                      <th
                        key={label}
                        className={`${i === 0 ? 'py-2 pl-4 pr-3' : i === BATCH_COLUMNS.length - 1 ? 'py-2 pl-3 pr-4' : 'px-3 py-2'} text-left text-[12px] font-medium text-gray-500`}
                      >
                        {label}
                      </th>
                    ))}
                  </tr>
                ) : (
                  <tr className="border-b border-gray-200">
                    <th className="py-2 pl-4 pr-3 text-left text-[11px] font-medium uppercase tracking-wider text-gray-500">
                      Model
                    </th>
                    <th className="px-3 py-2 text-left text-[11px] font-medium uppercase tracking-wider text-gray-500">
                      User
                    </th>
                    <th className="px-3 py-2 text-left text-[11px] font-medium uppercase tracking-wider text-gray-500">
                      Client
                    </th>
                    <th className="px-3 py-2 text-left text-[11px] font-medium uppercase tracking-wider text-gray-500">
                      Status
                    </th>
                    <th className="px-3 py-2 text-left text-[11px] font-medium uppercase tracking-wider text-gray-500">
                      Latency
                    </th>
                    <th className="px-3 py-2 text-left text-[11px] font-medium uppercase tracking-wider text-gray-500">
                      Decode
                    </th>
                    <th className="px-3 py-2 text-left text-[11px] font-medium uppercase tracking-wider text-gray-500">
                      Tokens
                    </th>
                    <th
                      className="px-3 py-2 text-left text-[11px] font-medium uppercase tracking-wider text-gray-500"
                      title="Conversation turns: total messages, user turns, and tool calls"
                    >
                      Turns
                    </th>
                    <th className="px-3 py-2 text-left text-[11px] font-medium uppercase tracking-wider text-gray-500">
                      Cost
                    </th>
                    <th className="px-3 py-2 text-right text-[11px] font-medium uppercase tracking-wider text-gray-500 pr-4">
                      Time
                    </th>
                  </tr>
                )}
              </thead>
              <tbody>
                {reqEntries.map((req) => {
                  const isSuccess =
                    req.status_code != null && req.status_code >= 200 && req.status_code < 400;
                  // A stream the caller abandoned is not a failure the gateway
                  // caused — badge it apart from the red ones so a column of
                  // them doesn't read as an outage. Keyed on the terminal state
                  // so an upstream's own 499 still reads as the error it is.
                  const isClientDisconnect =
                    req.terminal_state === CLIENT_DISCONNECT_TERMINAL_STATE;
                  // Not a failure either: the model was waiting for capacity.
                  const isModelQueued = isModelQueuedRequest(req);
                  const isExpanded = reqExpandedId === req.request_id;
                  const cachedTokens = req.cache_read_tokens ?? null;
                  const routewiseDecision = formatRouteWiseDecision(req);
                  const batchId = req.batch_job_id;
                  const sessionChip = req.session_id ? (
                    <button
                      onClick={(e) => {
                        // The row itself expands on click; this is a
                        // filter, so it must not also toggle the row.
                        e.stopPropagation();
                        setReqSessionFilter(req.session_id!);
                        setReqOffset(0);
                      }}
                      className="mt-0.5 block max-w-[220px] truncate font-mono text-[10px] text-gray-500 transition hover:text-gray-700 hover:underline"
                      title={`session ${req.session_id}${
                        req.session_id_source ? ` (from ${req.session_id_source})` : ''
                      } — click to show only this session`}
                    >
                      {shortSessionId(req.session_id)}
                    </button>
                  ) : null;
                  const timeText = (
                    <span title={new Date(req.timestamp).toLocaleString('en-US')}>
                      {relTime(req.timestamp)}
                    </span>
                  );
                  return (
                    <Fragment key={req.request_id}>
                      <tr
                        className="border-b border-gray-100 hover:bg-gray-50/60 cursor-pointer transition-colors"
                        onClick={() => handleToggleRequestRow(req.request_id)}
                      >
                        {isBatch && (
                          <td className="whitespace-nowrap py-2.5 pl-4 pr-3 text-[12px] text-gray-500">
                            {timeText}
                          </td>
                        )}
                        {isBatch && (
                          <td className="px-3 py-2.5 text-[12px] text-gray-600">
                            {batchId ? (
                              // A filter, not a link: the expanded row links to
                              // the batch itself.
                              <button
                                onClick={(e) => {
                                  e.stopPropagation();
                                  setReqBatchFilter(batchId);
                                  setReqOffset(0);
                                }}
                                className="inline-flex max-w-[220px] truncate rounded bg-indigo-50 px-1.5 py-0.5 font-mono text-[11px] text-indigo-700 ring-1 ring-inset ring-indigo-600/20 transition hover:bg-indigo-100"
                                title={`batch ${batchId} — click to show only this batch`}
                              >
                                {shortBatchId(batchId)}
                              </button>
                            ) : (
                              <span className="text-gray-300">—</span>
                            )}
                            {sessionChip}
                          </td>
                        )}
                        <td
                          className={
                            isBatch ? 'px-3 py-2.5 text-[13px]' : 'py-2.5 pl-4 pr-3 text-[13px]'
                          }
                        >
                          <div className="flex items-center gap-1.5 font-medium text-gray-900">
                            <span className="whitespace-nowrap">{req.model_id}</span>
                            {req.request_type === 'embedding' && (
                              <span className="inline-flex items-center rounded-md bg-violet-50 px-1.5 py-0.5 text-[10px] font-medium text-violet-700 ring-1 ring-inset ring-violet-600/20">
                                embedding
                              </span>
                            )}
                            {req.reasoning_tokens != null && req.reasoning_tokens > 0 && (
                              <span
                                className="inline-flex items-center rounded-md bg-purple-50 px-1.5 py-0.5 text-[10px] font-medium text-purple-700 ring-1 ring-inset ring-purple-600/20"
                                title={`${req.reasoning_tokens.toLocaleString()} reasoning tokens`}
                              >
                                R {formatTokens(req.reasoning_tokens)}
                              </span>
                            )}
                          </div>
                          <div className="text-[11px] text-gray-500">{req.provider}</div>
                          {req.error && (
                            <InlineErrorText
                              message={req.error}
                              size="xs"
                              tone={isModelQueued ? 'queued' : 'error'}
                            />
                          )}
                        </td>
                        {!isBatch && (
                          <td className="whitespace-nowrap px-3 py-2.5 text-[12px] font-mono text-gray-500">
                            {req.user_id ? (
                              // The account, on the Users tab: a link, so it can
                              // also open in a new tab and leave this list as it is.
                              <Link
                                href={userDetailHref(req.user_id)}
                                prefetch={false}
                                // The row itself expands on click; this leaves it.
                                onClick={(e) => e.stopPropagation()}
                                className="block max-w-[220px] text-left transition hover:text-gray-900 hover:underline"
                                title={`${req.user_name || req.user_id}${
                                  req.user_email ? ` <${req.user_email}>` : ''
                                } — click to open in Users`}
                              >
                                <span className="block truncate font-sans text-[13px] font-medium text-gray-800">
                                  {req.user_name || req.user_id}
                                </span>
                                {req.user_email ? (
                                  <span className="block truncate text-[11px] text-gray-500">
                                    {req.user_email}
                                  </span>
                                ) : (
                                  <span className="block truncate text-[11px] text-gray-500">
                                    {req.user_id.slice(0, 12)}…
                                  </span>
                                )}
                              </Link>
                            ) : req.credential_owner_id ? (
                              // Identified, never authenticated: the key names
                              // this account, which is not the same claim as the
                              // account having made the request. Shown plainly
                              // rather than linked as the requester for that
                              // reason — the row is not part of that user's history.
                              <span
                                className="block max-w-[220px] truncate font-sans text-[13px] text-gray-500"
                                title={`${req.credential_owner_id} — ${CREDENTIAL_STATE_TITLE}`}
                              >
                                {req.credential_owner_id}
                              </span>
                            ) : (
                              <span className="text-gray-300">—</span>
                            )}
                            {req.credential_state && req.credential_state !== 'active' ? (
                              <span
                                className="mt-0.5 inline-flex items-center rounded bg-amber-50 px-1 py-px font-sans text-[10px] font-medium text-amber-700 ring-1 ring-inset ring-amber-600/20"
                                title={CREDENTIAL_STATE_TITLE}
                              >
                                {formatCredentialState(req.credential_state)}
                              </span>
                            ) : null}
                          </td>
                        )}
                        {!isBatch && (
                          <td className="px-3 py-2.5 text-[12px] text-gray-600">
                            {(() => {
                              // Prefer the agent's self-declared identity from the
                              // system prompt; fall back to User-Agent parsing.
                              const tool = req.agent || parseClientTool(req.user_agent);
                              if (tool) {
                                return (
                                  <span
                                    className="inline-flex max-w-[220px] truncate rounded bg-gray-100 px-1.5 py-0.5 font-mono text-[11px] text-gray-700"
                                    title={req.user_agent ?? undefined}
                                  >
                                    {tool}
                                  </span>
                                );
                              }
                              if (req.user_agent) {
                                return (
                                  <span
                                    className="block max-w-[220px] truncate text-gray-500"
                                    title={req.user_agent}
                                  >
                                    {req.user_agent}
                                  </span>
                                );
                              }
                              return <span className="text-gray-300">—</span>;
                            })()}
                            {sessionChip}
                          </td>
                        )}
                        <td className="whitespace-nowrap px-3 py-2.5 text-[12px]">
                          {req.status_code != null ? (
                            <span
                              title={
                                isClientDisconnect
                                  ? isBatch
                                    ? BATCH_DISCONNECT_TITLE
                                    : 'Client disconnected before the stream completed'
                                  : isModelQueued
                                    ? isBatch
                                      ? BATCH_QUEUED_TITLE
                                      : 'Model queued for capacity: nothing ran, and a batch retries it without spending an attempt'
                                    : undefined
                              }
                              className={`inline-flex rounded-full px-2 py-0.5 text-[11px] font-medium ${
                                isSuccess
                                  ? 'bg-emerald-50 text-emerald-700 ring-1 ring-inset ring-emerald-600/20'
                                  : isClientDisconnect
                                    ? 'bg-amber-50 text-amber-700 ring-1 ring-inset ring-amber-600/20'
                                    : isModelQueued
                                      ? 'bg-violet-50 text-violet-700 ring-1 ring-inset ring-violet-600/20'
                                      : 'bg-red-50 text-red-700 ring-1 ring-inset ring-red-600/20'
                              }`}
                            >
                              {req.status_code}
                              {isModelQueued
                                ? isBatch
                                  ? ' · waiting for a GPU'
                                  : ' · queued'
                                : ''}
                            </span>
                          ) : (
                            <span className="text-gray-300">—</span>
                          )}
                        </td>
                        <td className="whitespace-nowrap px-3 py-2.5 text-[12px] tabular-nums text-gray-600">
                          {req.latency_ms != null
                            ? req.latency_ms >= 1000
                              ? `${(req.latency_ms / 1000).toFixed(1)}s`
                              : `${req.latency_ms}ms`
                            : '—'}
                        </td>
                        {!isBatch && (
                          <td className="whitespace-nowrap px-3 py-2.5 text-[12px] tabular-nums text-gray-600">
                            {req.decode_throughput_tps != null
                              ? `${req.decode_throughput_tps.toFixed(1)} tok/s`
                              : '—'}
                          </td>
                        )}
                        <td className="whitespace-nowrap px-3 py-2.5 text-[12px] tabular-nums text-gray-600">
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
                        {!isBatch && (
                          <td className="whitespace-nowrap px-3 py-2.5 text-[12px] tabular-nums text-gray-600">
                            {req.num_turns != null ? (
                              <div className="flex items-center gap-1.5">
                                <span
                                  className="font-medium text-gray-700"
                                  title="Total messages in the conversation"
                                >
                                  {req.num_turns.toLocaleString()}
                                </span>
                                <span
                                  className="inline-flex items-center rounded-md bg-sky-50 px-1.5 py-0.5 text-[10px] font-medium text-sky-700 ring-1 ring-inset ring-sky-600/15"
                                  title={`${(req.num_user_turns ?? 0).toLocaleString()} user turns`}
                                >
                                  {(req.num_user_turns ?? 0).toLocaleString()}u
                                </span>
                                {(req.num_tool_calls ?? 0) > 0 && (
                                  <span
                                    className="inline-flex items-center rounded-md bg-amber-50 px-1.5 py-0.5 text-[10px] font-medium text-amber-700 ring-1 ring-inset ring-amber-600/15"
                                    title={`${(req.num_tool_calls ?? 0).toLocaleString()} tool calls`}
                                  >
                                    {(req.num_tool_calls ?? 0).toLocaleString()}t
                                  </span>
                                )}
                              </div>
                            ) : (
                              <span className="text-gray-300">—</span>
                            )}
                          </td>
                        )}
                        <td
                          className={`whitespace-nowrap px-3 py-2.5 text-[12px] tabular-nums text-gray-600${isBatch ? ' pr-4' : ''}`}
                        >
                          {money.requestCost(req)}
                        </td>
                        {!isBatch && (
                          <td className="whitespace-nowrap px-3 py-2.5 text-right text-[12px] text-gray-500 pr-4">
                            {timeText}
                          </td>
                        )}
                      </tr>
                      {isExpanded && (
                        <tr className="border-b border-gray-100 bg-gray-50/40">
                          <td colSpan={isBatch ? BATCH_COLUMNS.length : 10} className="px-4 py-3">
                            <div className="grid grid-cols-2 gap-x-8 gap-y-1 text-[11px] sm:grid-cols-4">
                              <div>
                                <span className="text-gray-500">Request ID:</span>{' '}
                                <span className="font-mono text-gray-700">
                                  {req.request_id.length > 24
                                    ? `${req.request_id.slice(0, 24)}…`
                                    : req.request_id}
                                </span>
                              </div>
                              {/* The batch worker sends every request unstreamed,
                                  from inside the gateway: TTFT, stream, IP, user
                                  agent and referer are the same on every row. */}
                              {!isBatch && (
                                <div>
                                  <span className="text-gray-500">TTFT:</span>{' '}
                                  <span className="text-gray-700">
                                    {req.ttft_ms != null ? `${req.ttft_ms}ms` : '—'}
                                  </span>
                                </div>
                              )}
                              <div>
                                <span className="text-gray-500">Cached:</span>{' '}
                                <span className="text-gray-700">
                                  {cachedTokens != null ? cachedTokens.toLocaleString() : '—'}
                                </span>
                              </div>
                              {!isBatch && (
                                <div>
                                  <span className="text-gray-500">Stream:</span>{' '}
                                  <span className="text-gray-700">
                                    {req.stream != null ? (req.stream ? 'Yes' : 'No') : '—'}
                                  </span>
                                </div>
                              )}
                              <div>
                                <span className="text-gray-500">Turns:</span>{' '}
                                <span className="text-gray-700">
                                  {req.num_turns != null ? req.num_turns.toLocaleString() : '—'}
                                </span>
                              </div>
                              <div>
                                <span className="text-gray-500">User turns:</span>{' '}
                                <span className="text-gray-700">
                                  {req.num_user_turns != null
                                    ? req.num_user_turns.toLocaleString()
                                    : '—'}
                                </span>
                              </div>
                              <div>
                                <span className="text-gray-500">Tool calls:</span>{' '}
                                <span className="text-gray-700">
                                  {req.num_tool_calls != null
                                    ? req.num_tool_calls.toLocaleString()
                                    : '—'}
                                </span>
                              </div>
                              {routewiseDecision && (
                                <div className="col-span-full">
                                  <span className="text-gray-500">RouteWise:</span>{' '}
                                  <span className="text-gray-700 font-mono break-all">
                                    {routewiseDecision}
                                  </span>
                                </div>
                              )}
                              <div>
                                <span className="text-gray-500">User:</span>{' '}
                                {isBatch && req.user_id ? (
                                  // The batch list has no user column, so the
                                  // owner's link to Users is here.
                                  <Link
                                    href={userDetailHref(req.user_id)}
                                    prefetch={false}
                                    className="text-gray-700 underline decoration-gray-300 underline-offset-2 hover:text-gray-900"
                                  >
                                    {req.user_name || req.user_id}
                                  </Link>
                                ) : (
                                  <span className="text-gray-700">
                                    {req.user_name || req.user_id || req.credential_owner_id || '—'}
                                  </span>
                                )}
                                {req.credential_state && req.credential_state !== 'active' ? (
                                  <span className="text-gray-500" title={CREDENTIAL_STATE_TITLE}>
                                    {' '}
                                    ({formatCredentialState(req.credential_state)})
                                  </span>
                                ) : null}
                              </div>
                              <div>
                                <span className="text-gray-500">Email:</span>{' '}
                                <span className="text-gray-700">{req.user_email || '—'}</span>
                              </div>
                              {!isBatch && (
                                <div>
                                  <span className="text-gray-500">User IP:</span>{' '}
                                  <span className="text-gray-700 font-mono">
                                    {req.user_ip ?? '—'}
                                  </span>
                                </div>
                              )}
                              {req.batch_job_id ? (
                                <div className="col-span-full">
                                  <span className="text-gray-500">Batch:</span>{' '}
                                  {isBatch ? (
                                    // The batch's owner, state and progress are on
                                    // the Batches page; the chip above only filters.
                                    <Link
                                      href={batchDetailsHref(req.batch_job_id)}
                                      prefetch={false}
                                      title="Open this batch on the Batches page"
                                      className="font-mono text-gray-700 underline decoration-gray-300 underline-offset-2 break-all hover:text-gray-900"
                                    >
                                      {req.batch_job_id}
                                    </Link>
                                  ) : (
                                    <span className="text-gray-700 font-mono break-all">
                                      {req.batch_job_id}
                                    </span>
                                  )}
                                </div>
                              ) : null}
                              <div className="col-span-full">
                                <span className="text-gray-500">Session:</span>{' '}
                                {req.session_id ? (
                                  <>
                                    <span className="text-gray-700 font-mono break-all">
                                      {req.session_id}
                                    </span>
                                    {req.session_id_source ? (
                                      <span
                                        className="ml-1.5 text-gray-500"
                                        title="Where the gateway read this session from. A value taken out of a client's composite user id is inferred; one sent under X-Session-ID was declared."
                                      >
                                        (from {req.session_id_source})
                                      </span>
                                    ) : null}
                                  </>
                                ) : (
                                  <span className="text-gray-700">—</span>
                                )}
                              </div>
                              {!isBatch && (
                                <div className="col-span-full">
                                  <span className="text-gray-500">User agent:</span>{' '}
                                  <span className="text-gray-700 font-mono break-all">
                                    {req.user_agent || '—'}
                                  </span>
                                </div>
                              )}
                              {!isBatch && (
                                <div className="col-span-full">
                                  <span className="text-gray-500">Referer:</span>{' '}
                                  <span className="text-gray-700 font-mono break-all">
                                    {req.referer || '—'}
                                  </span>
                                </div>
                              )}
                              {(() => {
                                const content = reqContentCache.get(req.request_id);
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
                                      {isBatch
                                        ? 'Waiting for a GPU (not a failure):'
                                        : 'Model queued (waiting for capacity, not a failure):'}{' '}
                                      <span className="text-gray-600">{req.error}</span>
                                    </span>
                                  ) : (
                                    <span className="text-red-600">Error: {req.error}</span>
                                  )}
                                </div>
                              )}
                            </div>
                          </td>
                        </tr>
                      )}
                    </Fragment>
                  );
                })}
              </tbody>
            </table>
          </RequestTableScrollArea>
        )}

        {/* Pagination. Driven by has_more rather than the total, which is
            only a lower bound when the backend could not count in time. */}
        {(reqOffset > 0 || reqHasMore) && (
          <div className="flex flex-col gap-3 border-t border-gray-100 bg-gray-50/40 px-4 py-3 sm:flex-row sm:items-center sm:justify-between">
            <span className="text-[12px] text-gray-500 tabular-nums text-center sm:text-left">
              {reqOffset + 1}&ndash;{reqOffset + reqEntries.length}
              {reqTotalExact && <> of {reqTotal}</>}
              <span className="ml-2 text-gray-300">
                (page {Math.floor(reqOffset / REQ_PAGE_SIZE) + 1}
                {reqTotalExact && <> of {Math.ceil(reqTotal / REQ_PAGE_SIZE)}</>})
              </span>
            </span>
            <div className="flex flex-wrap items-center justify-center gap-3 sm:justify-end">
              <div className="flex items-center gap-2">
                <button
                  onClick={() => setReqOffset(Math.max(0, reqOffset - REQ_PAGE_SIZE))}
                  disabled={reqOffset === 0}
                  className="rounded-md px-3 py-1 text-[12px] font-medium text-gray-500 hover:bg-gray-100 transition disabled:opacity-30"
                >
                  Prev
                </button>
                <button
                  onClick={() => setReqOffset(reqOffset + REQ_PAGE_SIZE)}
                  disabled={!reqHasMore}
                  className="rounded-md px-3 py-1 text-[12px] font-medium text-gray-500 hover:bg-gray-100 transition disabled:opacity-30"
                >
                  Next
                </button>
              </div>
              {/* Jumping needs a page count, which only an exact total gives. */}
              {reqTotalExact && (
                <div className="flex items-center gap-2">
                  <label
                    htmlFor={reqJumpInputId}
                    className="text-[12px] text-gray-500 whitespace-nowrap"
                  >
                    Jump to page
                  </label>
                  <input
                    id={reqJumpInputId}
                    type="number"
                    min={1}
                    max={Math.ceil(reqTotal / REQ_PAGE_SIZE)}
                    inputMode="numeric"
                    value={reqJumpPage}
                    onChange={(e) => setReqJumpPage(e.target.value)}
                    onKeyDown={(e) => {
                      if (e.key === 'Enter') {
                        applyOffsetJump(reqJumpPage, reqTotal, REQ_PAGE_SIZE, setReqOffset, () =>
                          setReqJumpPage(''),
                        );
                      }
                    }}
                    className="w-14 rounded-md border border-gray-200 px-2 py-1 text-center text-[12px] text-gray-900 tabular-nums focus:border-gray-400 focus:outline-none"
                    aria-label="Page number to jump to"
                  />
                  <button
                    type="button"
                    onClick={() =>
                      applyOffsetJump(reqJumpPage, reqTotal, REQ_PAGE_SIZE, setReqOffset, () =>
                        setReqJumpPage(''),
                      )
                    }
                    className="rounded-md px-3 py-1 text-[12px] font-medium text-gray-500 ring-1 ring-inset ring-gray-200 hover:bg-gray-50"
                  >
                    Go
                  </button>
                </div>
              )}
            </div>
          </div>
        )}
      </div>
    </div>
  );
}
