'use client';

import Link from 'next/link';
import { useMemo, useState } from 'react';

import { BUTTON_SECONDARY, PANEL_HEADING } from '@/components/features/admin/adminStyles';
import { BatchDiagnosticsPanel } from '@/components/features/admin/BatchDiagnosticsPanel';
import { agoText, exactText, untilText } from '@/components/features/admin/batchHealthText';
import { modelLiveState, type ModelLiveState } from '@/components/features/admin/batchLiveState';
import { BatchRequestsPanel } from '@/components/features/admin/BatchRequestsPanel';
import { batchRequestLogHref } from '@/components/features/admin/batchRoutes';
import { compactNumber, sharePercent } from '@/components/features/admin/batchUsage';
import { inputLabel, targetLabel } from '@/components/features/batches/batchText';
import { FINAL_STATUSES, type BatchHealth, type ConsoleBatch } from '@/lib/api/batches';
import { translate } from '@/lib/i18n/translate';

/** Validation errors shown in full; the rest are counted. */
const SHOWN_VALIDATION_ERRORS = 5;

/**
 * Input and output tokens, shortened, with the part of the input a prompt
 * cache served when it is known: "9.1M in (2.1M cached) · 1.4M out tokens".
 * None while the batch has used no token.
 */
function tokensText(usage: ConsoleBatch['usage']): { text: string; title: string } | null {
  const { input_tokens: input, output_tokens: output, cached_input_tokens: cached } = usage;
  if (input === 0 && output === 0) return null;
  const exact = `${input.toLocaleString('en-US')} input · ${output.toLocaleString('en-US')} output tokens`;
  const inText =
    cached !== null && cached > 0
      ? `${compactNumber(input)} in (${compactNumber(cached)} cached)`
      : `${compactNumber(input)} in`;
  return {
    text: `${inText} · ${compactNumber(output)} out tokens`,
    title:
      cached === null
        ? `${exact}; it ran before cached input was recorded.`
        : `${exact}; ${cached.toLocaleString('en-US')} input tokens (${sharePercent(cached, input)}) served from a prompt cache.`,
  };
}

/** Why a batch failed, in full: its error, or each line of its file that was refused. */
function failureLines(batch: ConsoleBatch): string[] {
  const invalid = (batch.validation_error?.data ?? []).filter((entry) => entry.message);
  const lines = [
    ...(batch.error?.message ? [batch.error.message] : []),
    ...invalid
      .slice(0, SHOWN_VALIDATION_ERRORS)
      .map((entry) =>
        entry.line != null ? `Line ${entry.line}: ${entry.message}` : entry.message!,
      ),
  ];
  if (invalid.length > SHOWN_VALIDATION_ERRORS) {
    lines.push(`and ${(invalid.length - SHOWN_VALIDATION_ERRORS).toLocaleString('en-US')} more`);
  }
  return lines;
}

/** What a batch is and runs on, in one line, the facts set apart by dots. */
function Facts({ batch, now }: { batch: ConsoleBatch; now: number }) {
  const tokens = tokensText(batch.usage);
  const facts: { key: string; text: string; title?: string }[] = [
    { key: 'target', text: targetLabel(batch, translate), title: batch.endpoint ?? undefined },
    { key: 'input', text: inputLabel(batch, translate) },
  ];
  if (!FINAL_STATUSES.has(batch.status) && batch.expires_at) {
    facts.push({
      key: 'window',
      text: `Window closes ${untilText(batch.expires_at, now)}`,
      title: `Requests not started by ${exactText(batch.expires_at)} expire.`,
    });
  } else if (batch.ended_at) {
    facts.push({
      key: 'ended',
      text: `Ended ${agoText(batch.ended_at, now)}`,
      title: exactText(batch.ended_at),
    });
  }
  if (tokens) facts.push({ key: 'tokens', ...tokens });
  const failure = failureLines(batch);
  return (
    <div className="space-y-1 text-[12px] text-gray-700">
      <ul className="flex flex-wrap gap-y-1" aria-label="About this batch">
        {facts.map((fact, index) => (
          <li key={fact.key} title={fact.title}>
            {index > 0 && (
              <span aria-hidden="true" className="px-1.5 text-gray-400">
                ·
              </span>
            )}
            {fact.text}
          </li>
        ))}
      </ul>
      {failure.length > 0 && (
        <div className="text-red-700">
          <span className="font-medium">Why it failed:</span>
          <ul className="ml-4 list-disc">
            {failure.map((line) => (
              <li key={line} className="break-words">
                {line}
              </li>
            ))}
          </ul>
        </div>
      )}
    </div>
  );
}

/**
 * One batch in detail, under its row: what it is, its requests and where each
 * stands, and, on request, their prompts and answers (an audited read). With
 * no `batch` (one the page does not list) it shows the requests alone.
 */
export function BatchDetails({
  batchId,
  batch,
  health,
  now,
}: {
  batchId: string;
  batch?: ConsoleBatch;
  health: BatchHealth | null;
  now: number;
}) {
  const [showPrompts, setShowPrompts] = useState(false);
  // Why each model's queued requests wait, for the requests table.
  const modelStates = useMemo(() => {
    const states: Record<string, ModelLiveState> = {};
    if (!health) return states;
    for (const model of health.models) states[model.model_id] = modelLiveState(model, health);
    return states;
  }, [health]);
  const promptsId = `batch-prompts-${batchId}`;

  return (
    <div className="space-y-4" data-testid={`details-${batchId}`}>
      {batch && <Facts batch={batch} now={now} />}
      {/* The actions come before the requests table, which can run long. */}
      <div className="flex flex-wrap items-center gap-3">
        <button
          type="button"
          className={BUTTON_SECONDARY}
          aria-expanded={showPrompts}
          aria-controls={promptsId}
          title="Opening them is recorded in the audit log"
          onClick={() => setShowPrompts((shown) => !shown)}
        >
          {showPrompts ? 'Hide prompts and answers' : 'Show prompts and answers'}
        </button>
        <Link
          href={batchRequestLogHref(batchId)}
          prefetch={false}
          className="text-[12px] font-medium text-blue-700 underline-offset-2 hover:underline"
          title="Every attempt the batch worker sent for this batch: route, latency, tokens and cost"
        >
          Request log →
        </Link>
      </div>
      {showPrompts && (
        <div id={promptsId}>
          <BatchRequestsPanel batchId={batchId} />
        </div>
      )}
      <div>
        <h3 className={`${PANEL_HEADING} mb-2`}>Requests</h3>
        <BatchDiagnosticsPanel batchId={batchId} modelStates={modelStates} />
      </div>
    </div>
  );
}
