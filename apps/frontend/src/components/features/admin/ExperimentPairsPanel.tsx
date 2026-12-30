'use client';

import { Fragment, useCallback, useEffect, useRef, useState, type ReactNode } from 'react';

import {
  getExperimentPair,
  listExperimentPairs,
  type ExperimentShadowArm,
  type ExperimentOutcomeFilter,
  type ExperimentPrimaryArm,
  type ExperimentSample,
  type ExperimentSummaryHours,
} from '@/lib/api/admin';
import { Select } from '@/components/ui/Select';
import { APIError, getErrorMessage } from '@/lib/utils/errors';

import { AdminEmptyState, AdminLoading, AdminNotice, AdminSpinner } from './AdminPrimitives';
import {
  BUTTON_SECONDARY,
  NOTICE_ACTION,
  PANEL,
  PILL,
  ROW_ACTION,
  TABLE_CELL,
  TABLE_HEAD_CELL,
} from './adminStyles';
import {
  SHADOW_STATUS_LABELS,
  DECLINE_REASON_LABELS,
  OUTCOME_FILTER_OPTIONS,
  formatCount,
  formatMs,
  formatUsd,
  formatWhen,
  labelOf,
  SURFACE_LABELS,
} from './experimentText';

/** Samples per page; the gateway serves at most 200. */
export const PAIRS_PAGE_SIZE = 50;

/** The status a user's request ends with when its client disconnects. */
const CLIENT_CLOSED_STATUS = 499;

type Tone = 'ok' | 'failed' | 'neutral' | 'declined';

const TONE_CLASSES: Record<Tone, string> = {
  ok: 'bg-emerald-50 text-emerald-700',
  failed: 'bg-red-50 text-red-700',
  neutral: 'bg-gray-100 text-gray-600',
  declined: 'bg-amber-50 text-amber-800',
};

function errorText(err: unknown): string {
  return err instanceof APIError && err.message ? err.message : getErrorMessage(err);
}

/**
 * How the user's request ended, as the summary counts it: below 400 with no
 * error succeeded, 499 is the user disconnecting, anything else failed.
 */
export function primaryOutcome(arm: ExperimentPrimaryArm): { label: string; tone: Tone } {
  const code = arm.status_code;
  if (code === null) return { label: 'No result', tone: 'neutral' };
  if (code === CLIENT_CLOSED_STATUS) return { label: 'Disconnected', tone: 'neutral' };
  if (code < 400 && !arm.error) return { label: `OK ${code}`, tone: 'ok' };
  return { label: arm.error && code < 400 ? `Error ${code}` : `Failed ${code}`, tone: 'failed' };
}

/**
 * How the shadow ended: `ok` succeeded, `error` and `timeout` failed, and the
 * rest (cancelled, no capacity, not sent) say nothing about the target. A
 * declined sample was never sent.
 */
export function shadowOutcome(sample: ExperimentSample): { label: string; tone: Tone } {
  if (sample.decline_reason) {
    return {
      label: `Declined: ${labelOf(DECLINE_REASON_LABELS, sample.decline_reason)}`,
      tone: 'declined',
    };
  }
  const status = sample.shadow.status;
  if (!status) return { label: 'No result', tone: 'neutral' };
  const label = labelOf(SHADOW_STATUS_LABELS, status);
  if (status === 'ok') return { label, tone: 'ok' };
  if (status === 'error' || status === 'timeout') return { label, tone: 'failed' };
  return { label, tone: 'neutral' };
}

function OutcomePill({ outcome }: { outcome: { label: string; tone: Tone } }) {
  return <span className={`${PILL} ${TONE_CLASSES[outcome.tone]}`}>{outcome.label}</span>;
}

function Timing({ latency, ttft }: { latency: number | null; ttft: number | null }) {
  if (latency === null && ttft === null) return null;
  return (
    <span className="block text-[11px] tabular-nums text-gray-500">
      {formatMs(latency)}
      {ttft !== null ? ` · first token ${formatMs(ttft)}` : ''}
    </span>
  );
}

function sameAnswerText(value: boolean | null): string {
  if (value === null) return '—';
  return value ? 'Same' : 'Differs';
}

function ArmDetails({
  title,
  arm,
  shadow,
}: {
  title: string;
  arm: ExperimentPrimaryArm | ExperimentShadowArm;
  shadow?: ExperimentShadowArm;
}) {
  const rows: Array<[string, ReactNode]> = [];
  if (shadow) {
    rows.push(['Status', labelOf(SHADOW_STATUS_LABELS, shadow.status)]);
    if (shadow.error_class) rows.push(['Error class', shadow.error_class]);
    rows.push(['Started after', formatMs(shadow.started_after_ms)]);
  }
  rows.push(
    ['HTTP status', arm.status_code === null ? '—' : String(arm.status_code)],
    ['Endpoint', arm.endpoint_id ?? '—'],
    ['Served model', arm.served_model_id ?? '—'],
    ['Latency', formatMs(arm.latency_ms)],
    ['Time to first token', formatMs(arm.ttft_ms)],
    [
      'Tokens in / out',
      `${formatCount(arm.prompt_tokens)} / ${formatCount(arm.completion_tokens)}`,
    ],
    [
      'Reasoning / cache read',
      `${formatCount(arm.reasoning_tokens)} / ${formatCount(arm.cache_read_tokens)}`,
    ],
    ['Cost', formatUsd(arm.cost_usd)],
    ['Finish reason', arm.finish_reason ?? '—'],
    [
      'Answer length',
      arm.response_chars === null ? '—' : `${formatCount(arm.response_chars)} chars`,
    ],
  );
  if (arm.error) rows.push(['Error', arm.error]);
  return (
    <div className={`${PANEL} p-3`}>
      <h5 className="mb-2 text-[12px] font-semibold text-gray-900">{title}</h5>
      <dl className="grid grid-cols-[auto,1fr] gap-x-3 gap-y-1 text-[12px]">
        {rows.map(([label, value]) => (
          <Fragment key={label}>
            <dt className="text-gray-500">{label}</dt>
            <dd className="min-w-0 break-words font-mono text-[11px] text-gray-900">{value}</dd>
          </Fragment>
        ))}
      </dl>
    </div>
  );
}

function TextBlock({
  title,
  text,
  note = null,
}: {
  title: string;
  text: string | null;
  note?: string | null;
}) {
  return (
    <div className="min-w-0">
      <h5 className="mb-1 text-[12px] font-semibold text-gray-900">{title}</h5>
      {note ? <p className="mb-1 text-[11px] text-gray-500">{note}</p> : null}
      {text === null ? (
        <p className="text-[12px] text-gray-500">Not kept.</p>
      ) : (
        <pre className="max-h-72 overflow-auto whitespace-pre-wrap break-words rounded-md border border-gray-200 bg-gray-50 p-2 font-mono text-[11px] text-gray-800">
          {text}
        </pre>
      )}
    </div>
  );
}

/** One sample in full: both arms side by side, and the text if any was kept. */
function SampleDetails({
  experimentId,
  sample,
}: {
  experimentId: string;
  sample: ExperimentSample;
}) {
  const [full, setFull] = useState<ExperimentSample | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const seq = useRef(0);

  const load = useCallback(async () => {
    const current = ++seq.current;
    setLoading(true);
    setError(null);
    try {
      const next = await getExperimentPair(experimentId, sample.shadow_request_id);
      if (current === seq.current) setFull(next);
    } catch (err) {
      if (current === seq.current) setError(errorText(err));
    } finally {
      if (current === seq.current) setLoading(false);
    }
  }, [experimentId, sample.shadow_request_id]);

  useEffect(() => {
    void load();
    return () => {
      // A row closed while its sample loads ignores the answer.
      seq.current += 1;
    };
  }, [load]);

  const shown = full ?? sample;
  const text = full?.text ?? null;
  return (
    <div className="space-y-3">
      <dl className="flex flex-wrap gap-x-6 gap-y-1 text-[12px]">
        <div>
          <dt className="inline text-gray-500">User&apos;s request </dt>
          <dd className="inline font-mono text-[11px] text-gray-900">
            {shown.primary_request_id ?? '—'}
          </dd>
        </div>
        <div>
          <dt className="inline text-gray-500">Shadow </dt>
          <dd className="inline font-mono text-[11px] text-gray-900">{shown.shadow_request_id}</dd>
        </div>
        <div>
          <dt className="inline text-gray-500">Version </dt>
          <dd className="inline tabular-nums text-gray-900">{shown.experiment_version}</dd>
        </div>
        {shown.target_model ? (
          <div>
            <dt className="inline text-gray-500">Target </dt>
            <dd className="inline font-mono text-[11px] text-gray-900">
              {shown.target_model}
              {shown.target_route_id ? ` · ${shown.target_route_id}` : ''}
              {shown.target_mode ? ` (${shown.target_mode})` : ''}
            </dd>
          </div>
        ) : null}
        <div>
          <dt className="inline text-gray-500">Caller </dt>
          <dd className="inline font-mono text-[11px] text-gray-900">
            {shown.user_id ?? '—'}
            {shown.role ? ` (${shown.role})` : ''}
          </dd>
        </div>
        <div>
          <dt className="inline text-gray-500">Prompt length </dt>
          <dd className="inline tabular-nums text-gray-900">
            {shown.prompt_chars === null ? '—' : `${formatCount(shown.prompt_chars)} chars`}
          </dd>
        </div>
      </dl>
      <div className="grid gap-3 md:grid-cols-2">
        <ArmDetails title="User's request" arm={shown.primary} />
        <ArmDetails title="Shadow" arm={shown.shadow} shadow={shown.shadow} />
      </div>
      {loading ? (
        <div className="flex items-center gap-2 text-[12px] text-gray-500" role="status">
          <AdminSpinner size="sm" /> Loading the sample…
        </div>
      ) : error ? (
        <AdminNotice
          role="alert"
          action={
            <button type="button" className={NOTICE_ACTION} onClick={() => void load()}>
              Retry
            </button>
          }
        >
          Could not load the sample: {error}
        </AdminNotice>
      ) : text ? (
        <div className="grid gap-3 lg:grid-cols-3">
          <TextBlock
            title="Prompt"
            text={text.prompt}
            note={
              shown.variant_kind === 'prompt'
                ? `The user's, as sent. The shadow's had version ${shown.experiment_version}'s change added.`
                : null
            }
          />
          <TextBlock title="Answer the user got" text={text.primary_response} />
          <TextBlock title="Shadow's answer" text={text.shadow_response} />
        </div>
      ) : shown.decline_reason ? (
        <p className="text-[12px] text-gray-500">
          A declined sample keeps no text: there is no second answer to compare. If the request was
          logged, the request log has it under the id above.
        </p>
      ) : (
        <p className="text-[12px] text-gray-500">
          No text was kept for this sample: the experiment does not keep text, or this deployment
          does not store full content. Only the answers&apos; lengths and a hash of each were
          recorded.
        </p>
      )}
    </div>
  );
}

/**
 * An experiment's samples, newest first, one row per sampled request with both
 * arms side by side. The outcome filter narrows them, Load more fetches the
 * next page, and a row's Details shows the sample in full, with the prompt and
 * both answers when the experiment kept text. With a `version`, only the
 * samples taken under that version are listed.
 */
export function ExperimentPairsPanel({
  experimentId,
  hours,
  version = null,
}: {
  experimentId: string;
  hours: ExperimentSummaryHours;
  version?: number | null;
}) {
  const [outcome, setOutcome] = useState<ExperimentOutcomeFilter>('all');
  const [samples, setSamples] = useState<ExperimentSample[]>([]);
  const [nextCursor, setNextCursor] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [loaded, setLoaded] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [open, setOpen] = useState<string | null>(null);
  // A page fetched for an earlier filter, window, version or experiment never lands in the list.
  const seq = useRef(0);

  const fetchPage = useCallback(
    async (cursor: string | null) => {
      const current = ++seq.current;
      setLoading(true);
      setError(null);
      try {
        const page = await listExperimentPairs(experimentId, {
          outcome,
          limit: PAIRS_PAGE_SIZE,
          cursor,
          hours,
          version,
        });
        if (current !== seq.current) return;
        setSamples((previous) => (cursor ? [...previous, ...page.samples] : page.samples));
        setNextCursor(page.next_cursor);
        setLoaded(true);
      } catch (err) {
        if (current !== seq.current) return;
        setError(errorText(err));
      } finally {
        if (current === seq.current) setLoading(false);
      }
    },
    [experimentId, outcome, hours, version],
  );

  useEffect(() => {
    setSamples([]);
    setNextCursor(null);
    setLoaded(false);
    setOpen(null);
    void fetchPage(null);
  }, [fetchPage]);

  const filterLabel =
    OUTCOME_FILTER_OPTIONS.find((option) => option.value === outcome)?.label ?? outcome;

  return (
    <section aria-label="Samples" className="space-y-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h3 className="text-[13px] font-semibold text-gray-900">Samples</h3>
        <div className="flex items-center gap-2 text-[12px] text-gray-600">
          <span aria-hidden="true">Show</span>
          <Select<ExperimentOutcomeFilter>
            aria-label="Show samples"
            className="w-48"
            value={outcome}
            onValueChange={setOutcome}
            options={OUTCOME_FILTER_OPTIONS}
          />
        </div>
      </div>
      {error ? (
        <AdminNotice
          role="alert"
          action={
            <button
              type="button"
              className={NOTICE_ACTION}
              onClick={() => void fetchPage(samples.length > 0 ? nextCursor : null)}
            >
              Retry
            </button>
          }
        >
          Could not load the samples: {error}
        </AdminNotice>
      ) : null}
      {!loaded ? (
        loading ? (
          <AdminLoading size="sm" label="Loading samples…" />
        ) : null
      ) : samples.length === 0 ? (
        <AdminEmptyState
          title={
            outcome === 'all'
              ? 'No samples in this window yet.'
              : `No samples match “${filterLabel}” in this window.`
          }
        />
      ) : (
        <div className={`${PANEL} overflow-x-auto`}>
          <table className="min-w-full divide-y divide-gray-100" aria-label="Samples">
            <thead>
              <tr>
                <th className={TABLE_HEAD_CELL}>When</th>
                <th className={TABLE_HEAD_CELL}>Request</th>
                <th className={TABLE_HEAD_CELL}>User&apos;s request</th>
                <th className={TABLE_HEAD_CELL}>Shadow</th>
                <th className={TABLE_HEAD_CELL}>Answers</th>
                <th className={TABLE_HEAD_CELL}>
                  <span className="sr-only">Details</span>
                </th>
              </tr>
            </thead>
            <tbody className="divide-y divide-gray-100">
              {samples.map((sample) => {
                const isOpen = open === sample.shadow_request_id;
                const detailsId = `experiment-sample-${sample.id}`;
                return (
                  <Fragment key={sample.id}>
                    <tr className={isOpen ? 'bg-gray-50' : undefined}>
                      <td className={`${TABLE_CELL} whitespace-nowrap text-[12px]`}>
                        {formatWhen(sample.created_at)}
                      </td>
                      <td className={`${TABLE_CELL} max-w-[16rem]`}>
                        <span
                          className="block truncate font-mono text-[11px] text-gray-900"
                          title={`User's request ${sample.primary_request_id ?? 'not recorded'}; shadow ${sample.shadow_request_id}`}
                        >
                          {sample.primary_request_id ?? '—'}
                        </span>
                        <span className="block text-[11px] text-gray-500">
                          {labelOf(SURFACE_LABELS, sample.surface)} ·{' '}
                          {sample.stream ? 'stream' : 'non-stream'}
                          {sample.has_text ? ' · text kept' : ''}
                        </span>
                      </td>
                      <td className={TABLE_CELL}>
                        <OutcomePill outcome={primaryOutcome(sample.primary)} />
                        <Timing latency={sample.primary.latency_ms} ttft={sample.primary.ttft_ms} />
                        {sample.primary.endpoint_id ? (
                          <span className="block truncate font-mono text-[11px] text-gray-500">
                            {sample.primary.endpoint_id}
                          </span>
                        ) : null}
                      </td>
                      <td className={TABLE_CELL}>
                        <OutcomePill outcome={shadowOutcome(sample)} />
                        <Timing latency={sample.shadow.latency_ms} ttft={sample.shadow.ttft_ms} />
                        {sample.shadow.endpoint_id ? (
                          <span className="block truncate font-mono text-[11px] text-gray-500">
                            {sample.shadow.endpoint_id}
                          </span>
                        ) : null}
                      </td>
                      <td className={`${TABLE_CELL} text-[12px]`}>
                        {sameAnswerText(sample.answers_identical)}
                      </td>
                      <td className={`${TABLE_CELL} text-right`}>
                        <button
                          type="button"
                          className={ROW_ACTION}
                          aria-expanded={isOpen}
                          aria-controls={isOpen ? detailsId : undefined}
                          onClick={() => setOpen(isOpen ? null : sample.shadow_request_id)}
                        >
                          {isOpen ? 'Hide' : 'Details'}
                        </button>
                      </td>
                    </tr>
                    {isOpen ? (
                      <tr id={detailsId} className="bg-gray-50">
                        <td colSpan={6} className="px-4 py-3">
                          <SampleDetails experimentId={experimentId} sample={sample} />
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
      {loaded && nextCursor ? (
        <div className="flex justify-center">
          <button
            type="button"
            className={BUTTON_SECONDARY}
            disabled={loading}
            onClick={() => void fetchPage(nextCursor)}
          >
            {loading ? 'Loading…' : 'Load more'}
          </button>
        </div>
      ) : null}
    </section>
  );
}
