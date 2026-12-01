'use client';

import { useId, useState, type ReactNode } from 'react';

import type { OpenInfraStatus } from '@/lib/api/openinfra';
import { fill } from '@/lib/utils/interpolate';
import { NONE, type InfraFormat } from './format';
import type { DeploySummary } from './model';

/**
 * A model's state in words a visitor reads at a glance. An engine is degraded
 * when its queue runs past 2,000 requests or its SMs reach 95%, which is to say
 * very busy, not broken; idle is one its on-demand proxy stopped.
 */
export function modelStatus(
  status: OpenInfraStatus,
  f: InfraFormat,
): { label: string; tone: string } {
  const { t } = f;
  switch (status) {
    case 'online':
      return {
        label: t('openinfra.models.status.online', 'Online'),
        tone: 'border-emerald-200 bg-emerald-50 text-emerald-700',
      };
    case 'degraded':
      return {
        label: t('openinfra.models.status.busy', 'Very busy'),
        tone: 'border-amber-200 bg-amber-50 text-amber-800',
      };
    case 'idle':
      return {
        label: t('openinfra.models.status.idle', 'Idle'),
        tone: 'border-sky-200 bg-sky-50 text-sky-700',
      };
    case 'offline':
      return {
        label: t('openinfra.models.status.offline', 'Offline'),
        tone: 'border-gray-200 bg-gray-100 text-gray-600',
      };
    default:
      return {
        label: t('openinfra.models.status.unknown', 'Unknown'),
        tone: 'border-gray-200 bg-gray-100 text-gray-600',
      };
  }
}

function Figure({ value, label }: { value: string; label: string }) {
  return (
    <span className="flex min-w-0 flex-col">
      <span className="text-lg font-semibold tabular-nums text-gray-950">{value}</span>
      <span className="text-xs text-gray-500">{label}</span>
    </span>
  );
}

/**
 * Every model the deployment serves, one card each, in the gateway's order
 * (the busiest first unless the deployment set its own). A card is also the
 * way to open that model's details below, so the cards stand in for tabs.
 */
export function ModelCards({
  models,
  range,
  live,
  selected,
  onSelect,
  f,
}: {
  models: DeploySummary[];
  /** What an averaged rate covers, such as "2h avg"; `live` names the last reading. */
  range: string;
  live: string;
  selected: string;
  onSelect: (key: string) => void;
  f: InfraFormat;
}) {
  const { t } = f;
  const base = useId();
  if (models.length === 0) {
    return (
      <p className="text-sm text-gray-500">
        {t('openinfra.models.empty', 'No model has reported yet.')}
      </p>
    );
  }
  return (
    <nav
      aria-label={t('openinfra.models.nav', 'Models')}
      className="grid gap-3 sm:grid-cols-2 xl:grid-cols-4"
    >
      {models.map((model, i) => {
        const on = model.key === selected;
        const status = modelStatus(model.status, f);
        const describedBy = `${base}-${i}`;
        const over = { range: model.averaged ? range : live };
        const hardware = model.gpus
          ? fill(t('openinfra.models.hardware', '{count}× {gpu}'), {
              count: String(model.gpus),
              gpu: model.gpuName || 'GPU',
            })
          : '';
        return (
          <button
            key={model.key}
            type="button"
            aria-pressed={on}
            aria-label={model.key}
            aria-describedby={describedBy}
            onClick={() => onSelect(model.key)}
            className={`flex min-w-0 flex-col gap-3 rounded-2xl border bg-white p-4 text-left shadow-sm transition-colors focus:outline-none focus-visible:ring-2 focus-visible:ring-gray-900 ${
              on ? 'border-gray-900 ring-1 ring-gray-900' : 'border-gray-200 hover:border-gray-400'
            }`}
          >
            <span className="flex w-full items-start justify-between gap-2">
              <span className="min-w-0 break-words font-semibold text-gray-950">{model.key}</span>
              <span
                className={`shrink-0 rounded-full border px-2 py-0.5 text-xs font-medium ${status.tone}`}
              >
                {status.label}
              </span>
            </span>
            <span id={describedBy} className="flex w-full flex-col gap-3">
              <span className="break-words text-xs text-gray-500">
                {[model.model, hardware, model.host, model.engine].filter(Boolean).join(' · ')}
              </span>
              <span className="grid grid-cols-3 gap-2">
                <Figure
                  value={f.compact(model.tokensDay)}
                  label={t('openinfra.models.tokens', 'tokens in 24 h')}
                />
                <Figure
                  value={model.reqPerMin === null ? NONE : f.n(model.reqPerMin, 1)}
                  label={fill(t('openinfra.models.rpm', 'requests / min, {range}'), over)}
                />
                <Figure
                  value={model.ttftS === null ? NONE : f.sec(model.ttftS)}
                  label={fill(t('openinfra.models.ttft', 'to first token, {range}'), over)}
                />
              </span>
            </span>
          </button>
        );
      })}
    </nav>
  );
}

/**
 * A button that shows or hides what follows it. What it hides is not rendered
 * until it is opened, so charts a reader never asks for are never drawn.
 */
export function Disclosure({
  label,
  hideLabel,
  children,
}: {
  label: string;
  hideLabel: string;
  children: ReactNode;
}) {
  const [open, setOpen] = useState(false);
  const id = useId();
  return (
    <div className="space-y-3">
      <button
        type="button"
        aria-expanded={open}
        aria-controls={id}
        onClick={() => setOpen((value) => !value)}
        className="inline-flex items-center gap-1.5 rounded-md border border-gray-200 bg-white px-3 py-1.5 text-sm font-medium text-gray-700 hover:bg-gray-50"
      >
        <span aria-hidden="true" className="font-mono">
          {open ? '−' : '+'}
        </span>
        {open ? hideLabel : label}
      </button>
      <div id={id} hidden={!open} className="space-y-3">
        {open ? children : null}
      </div>
    </div>
  );
}

/** The page's terms in plain words, for a reader who does not run inference servers. */
export function Glossary({ f }: { f: InfraFormat }) {
  const { t } = f;
  const terms: Array<[string, string]> = [
    [
      t('openinfra.glossary.tokens', 'Tokens'),
      t(
        'openinfra.glossary.tokens_def',
        'The pieces of text a model reads and writes. A token is about three quarters of an English word.',
      ),
    ],
    [
      t('openinfra.glossary.prefill', 'Prefill and decode'),
      t(
        'openinfra.glossary.prefill_def',
        'A model first reads the whole request (prefill), then writes its answer one token at a time (decode).',
      ),
    ],
    [
      t('openinfra.glossary.cache', 'Cache hit'),
      t(
        'openinfra.glossary.cache_def',
        'The share of prompt tokens reused from earlier requests instead of being read again. Higher means faster answers.',
      ),
    ],
    [
      t('openinfra.glossary.ttft', 'TTFT'),
      t(
        'openinfra.glossary.ttft_def',
        'Time to first token: how long it takes before an answer starts to appear.',
      ),
    ],
    [
      t('openinfra.glossary.itl', 'ITL'),
      t(
        'openinfra.glossary.itl_def',
        'Inter-token latency: the time between two tokens while an answer streams. Lower is faster.',
      ),
    ],
    [
      t('openinfra.glossary.e2e', 'E2E latency'),
      t(
        'openinfra.glossary.e2e_def',
        'End to end: the whole time from a request arriving to its last token.',
      ),
    ],
    [
      t('openinfra.glossary.queue', 'Queue'),
      t('openinfra.glossary.queue_def', 'Requests waiting for the model to start on them.'),
    ],
    [
      t('openinfra.glossary.kv', 'Context memory (KV cache)'),
      t(
        'openinfra.glossary.kv_def',
        'GPU memory that holds the conversations in progress. When it is full, new requests wait.',
      ),
    ],
    [
      t('openinfra.glossary.sm', 'GPU busy (SM)'),
      t(
        'openinfra.glossary.sm_def',
        'The share of time the GPU’s compute units, its streaming multiprocessors, are working.',
      ),
    ],
    [
      t('openinfra.glossary.vram', 'GPU memory (VRAM)'),
      t(
        'openinfra.glossary.vram_def',
        'Memory on the GPU itself, holding mostly the model’s weights and its context memory.',
      ),
    ],
  ];
  return (
    <dl className="grid gap-x-6 gap-y-3 rounded-2xl border border-gray-200 bg-gray-50 p-4 text-sm sm:grid-cols-2 sm:p-5">
      {terms.map(([term, definition]) => (
        <div key={term} className="min-w-0">
          <dt className="font-semibold text-gray-900">{term}</dt>
          <dd className="text-gray-600">{definition}</dd>
        </div>
      ))}
    </dl>
  );
}
