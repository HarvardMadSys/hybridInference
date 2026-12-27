'use client';

import { memo } from 'react';

import { EditBar } from '@/components/features/admin/confirm/EditBar';
import type {
  OffloadRoute,
  OpenRouterProviderOption,
  ProviderRoute,
  ProviderRouteOption,
  RouteWeight,
} from '@/lib/api/admin';

import {
  HELD_FOR_DRAFTS,
  batchTitle,
  canEditConcurrencyLimit,
  formatRouteQuotaValue,
  formatWeight,
  inactiveRouteTitle,
  keyLabel,
  overrideNotApplied,
  parseWeightDraft,
  routeKey,
  routeLimitLabel,
  routeQuotaCurrentLimit,
  routeQuotaResetLabel,
  routeQuotaUsedPercent,
  routeTypeLabel,
  routeWeightKey,
  sourceLabel,
} from './providerRouteHelpers';
import { capabilityDefaultsLabel, describeCapabilities } from './routeCapabilities';
import {
  openRouterProviderLabel,
  providerLabel,
  routeOpenRouterProvider,
  routePrimaryProvider,
  routePrimaryUpstreamProvider,
} from './routeTargetLabel';

export function parseConcurrencyDraft(
  savedLimit: number | null | undefined,
  draft: string | undefined,
): { changed: boolean; parsed: number | null } {
  if (draft === undefined) return { changed: false, parsed: savedLimit ?? null };
  const trimmed = draft.trim();
  if (trimmed === '' && savedLimit == null) return { changed: false, parsed: null };
  const parsed = /^\d+$/.test(trimmed) ? Number.parseInt(trimmed, 10) : null;
  return { changed: parsed === null || parsed !== savedLimit, parsed };
}

function RouteQuotaCell({ route }: { route: ProviderRoute }) {
  const limit = routeQuotaCurrentLimit(route);
  const usedPct = routeQuotaUsedPercent(route);
  const resetLabel = routeQuotaResetLabel(route);
  if (route.quota_remaining == null || limit == null) {
    return (
      <div>
        <div>{routeLimitLabel(route)}</div>
        <div className="mt-1 text-[11px] leading-4 text-gray-500">Snapshot pending</div>
      </div>
    );
  }

  return (
    <div className="space-y-1">
      <div className="tabular-nums text-gray-900">
        {formatRouteQuotaValue(route.quota_remaining)} left
      </div>
      <div className="text-[11px] leading-4 text-gray-500">
        of {formatRouteQuotaValue(limit)} today
      </div>
      {usedPct != null && (
        <div className="h-1 overflow-hidden rounded-full bg-gray-100">
          <div
            className={
              route.quota_remaining === 0
                ? 'h-full bg-red-400'
                : usedPct >= 80
                  ? 'h-full bg-amber-400'
                  : 'h-full bg-emerald-500'
            }
            style={{ width: `${usedPct}%` }}
          />
        </div>
      )}
      {resetLabel && <div className="text-[11px] leading-4 text-gray-500">Resets {resetLabel}</div>}
    </div>
  );
}

export interface ProviderRouteRowProps {
  route: ProviderRoute;
  columns: string;
  showCandidate: boolean;
  metricColumn: 'none' | 'limit' | 'weight';
  providerSelectBaseOptions: ProviderRouteOption[];
  openRouterSelectOptions: OpenRouterProviderOption[];
  routeWeight: RouteWeight | undefined;
  draftWeightRaw: string | undefined;
  weightChanged: boolean;
  draftConcurrencyRaw: string | undefined;
  concurrencyError: string | null;
  isSavingConcurrency: boolean;
  isEditing: boolean;
  isSavingWeight: boolean;
  isToggling: boolean;
  isDeleting: boolean;
  isResetting: boolean;
  isBatchBusy: boolean;
  confirmationBusy: boolean;
  offload: OffloadRoute | null;
  onDraftWeightChange: (weightKey: string, effectiveWeight: number, value: string) => void;
  onResetWeight: (route: ProviderRoute) => void;
  onDraftConcurrencyChange: (
    key: string,
    savedLimit: number | null | undefined,
    value: string,
  ) => void;
  onDiscardConcurrencyLimit: (route: ProviderRoute) => void;
  onSaveConcurrencyLimit: (route: ProviderRoute, draft: string | undefined) => void;
  onEdit: (route: ProviderRoute) => void;
  onEditPrefetch: () => void;
  onToggleState: (route: ProviderRoute, disabled: boolean) => void;
  onToggleBatch: (route: ProviderRoute, allowed: boolean | null) => void;
  onResetYaml: (route: ProviderRoute) => void;
  onDelete: (route: ProviderRoute) => void;
}

function ProviderRouteRowInner({
  route,
  columns,
  showCandidate,
  metricColumn,
  providerSelectBaseOptions,
  openRouterSelectOptions,
  routeWeight,
  draftWeightRaw,
  weightChanged,
  draftConcurrencyRaw,
  concurrencyError,
  isSavingConcurrency,
  isEditing,
  isSavingWeight,
  isToggling,
  isDeleting,
  isResetting,
  isBatchBusy,
  confirmationBusy,
  offload,
  onDraftWeightChange,
  onResetWeight,
  onDraftConcurrencyChange,
  onDiscardConcurrencyLimit,
  onSaveConcurrencyLimit,
  onEdit,
  onEditPrefetch,
  onToggleState,
  onToggleBatch,
  onResetYaml,
  onDelete,
}: ProviderRouteRowProps) {
  const key = routeKey(route);
  const targetProvider = routePrimaryProvider(route);
  const targetUpstreamProvider = routePrimaryUpstreamProvider(route);
  const targetOpenRouterProvider = routeOpenRouterProvider(route);
  const weightKey = routeWeightKey({
    model_id: route.model_id,
    endpoint_id: route.endpoint_id,
  });
  const yamlWeight = routeWeight?.yaml_weight ?? route.yaml_weight;
  const effectiveWeight = routeWeight?.effective_weight ?? route.effective_weight;
  const draftWeight = draftWeightRaw ?? formatWeight(effectiveWeight);
  const draftWeightInvalid = parseWeightDraft(draftWeight) === null;
  const hasWeightOverride = routeWeight?.override_weight != null;
  // Disabled by its flag, or by a weight of 0 (how Disable worked
  // before the flag): either way routing sends it nothing.
  const routeDisabled = route.disabled === true || effectiveWeight <= 0;
  // A weight of 0 from the model catalog is not something Enable can undo.
  const canEnableRoute = route.disabled === true || routeWeight?.override_weight === 0;
  const editableConcurrencyLimit = canEditConcurrencyLimit(route);
  const draftConcurrencyLimit = draftConcurrencyRaw ?? String(route.concurrency_limit ?? '');
  const concurrencyLimitChanged = parseConcurrencyDraft(
    route.concurrency_limit,
    draftConcurrencyRaw,
  ).changed;
  const isOffloadRoute = offload !== null;

  return (
    <div
      className={`grid gap-3 px-4 py-4 md:grid-cols-2 ${columns} ${
        isEditing ? 'bg-gray-50' : 'bg-white'
      }`}
    >
      {showCandidate && (
        <div className="min-w-0">
          <div className="text-[11px] font-semibold uppercase tracking-wide text-gray-500 lg:hidden">
            Candidate
          </div>
          <div className="font-medium text-gray-900">{routeTypeLabel(route.route_type)}</div>
          <div className="mt-1 break-all font-mono text-[11px] leading-5 text-gray-500">
            {route.endpoint_id}
          </div>
        </div>
      )}
      <div className="min-w-0">
        <div className="text-[11px] font-semibold uppercase tracking-wide text-gray-500 lg:hidden">
          Target
        </div>
        <div className="flex flex-wrap items-center gap-x-2 gap-y-1 font-medium text-gray-800">
          <span>{providerLabel(providerSelectBaseOptions, targetProvider)}</span>
          {targetProvider !== targetUpstreamProvider && (
            <>
              <span className="text-gray-300">→</span>
              <span>{providerLabel(providerSelectBaseOptions, targetUpstreamProvider)}</span>
            </>
          )}
        </div>
        {!showCandidate && (
          <div className="mt-0.5 break-all font-mono text-[11px] leading-5 text-gray-500">
            {route.endpoint_id}
          </div>
        )}
        {targetUpstreamProvider === 'openrouter' && targetOpenRouterProvider && (
          <div className="mt-1 text-[11px] leading-5 text-gray-500">
            OpenRouter provider:{' '}
            {openRouterProviderLabel(openRouterSelectOptions, targetOpenRouterProvider)}
          </div>
        )}
        {targetUpstreamProvider === 'openrouter' && !targetOpenRouterProvider && (
          <div className="mt-1 text-[11px] leading-5 text-gray-500">
            OpenRouter routing:{' '}
            {route.openrouter_sort ? `Sort by ${route.openrouter_sort}` : 'Auto'}
          </div>
        )}
        <div className="mt-1 break-all text-[11px] leading-5 text-gray-500">{route.base_url}</div>
        <div className="mt-1 break-all font-mono text-[12px] leading-5 text-gray-600">
          {route.provider_model_id ?? '—'}
        </div>
      </div>
      <div className="min-w-0 text-gray-600">
        <div className="text-[11px] font-semibold uppercase tracking-wide text-gray-500 lg:hidden">
          API key
        </div>
        <div className="break-words leading-5">{keyLabel(route)}</div>
      </div>
      {metricColumn !== 'none' && (
        <div className="text-gray-600">
          <div className="text-[11px] font-semibold uppercase tracking-wide text-gray-500 lg:hidden">
            {metricColumn === 'limit' ? 'Limit' : 'Weight'}
          </div>
          {metricColumn === 'limit' ? (
            editableConcurrencyLimit ? (
              <div>
                <input
                  aria-label={`Concurrency limit for ${route.endpoint_id}`}
                  className={`h-8 w-20 rounded-md border bg-white px-2 text-right text-[13px] tabular-nums text-gray-900 focus:border-gray-400 focus:outline-none ${
                    concurrencyLimitChanged ? 'border-amber-400' : 'border-gray-300'
                  }`}
                  disabled={confirmationBusy}
                  min={1}
                  step={1}
                  type="number"
                  value={draftConcurrencyLimit}
                  onChange={(event) =>
                    onDraftConcurrencyChange(key, route.concurrency_limit, event.target.value)
                  }
                />
                <EditBar
                  target={`${route.endpoint_id} concurrency limit`}
                  changeCount={concurrencyLimitChanged ? 1 : 0}
                  onCancel={() => onDiscardConcurrencyLimit(route)}
                  onSave={() => onSaveConcurrencyLimit(route, draftConcurrencyRaw)}
                  busy={isSavingConcurrency}
                  held={confirmationBusy}
                  error={concurrencyError}
                  inPlace
                />
              </div>
            ) : route.route_type === 'quota' ? (
              <RouteQuotaCell route={route} />
            ) : (
              <div>{routeLimitLabel(route)}</div>
            )
          ) : (
            <div className="space-y-2">
              <div className="text-[11px] leading-4 text-gray-500">
                Catalog {formatWeight(yamlWeight)} · Effective {formatWeight(effectiveWeight)}
              </div>
              <div>
                <div className="flex flex-wrap items-center gap-1.5">
                  <input
                    aria-label={`Runtime weight for ${route.endpoint_id}`}
                    aria-invalid={draftWeightInvalid || undefined}
                    className={`h-8 w-20 rounded-md border bg-white px-2 text-right text-[13px] tabular-nums text-gray-900 focus:border-gray-400 focus:outline-none ${
                      draftWeightInvalid
                        ? 'border-red-400'
                        : weightChanged
                          ? 'border-amber-400'
                          : 'border-gray-300'
                    }`}
                    disabled={confirmationBusy}
                    min={0}
                    step={0.1}
                    type="number"
                    value={draftWeight}
                    onChange={(event) =>
                      onDraftWeightChange(weightKey, effectiveWeight, event.target.value)
                    }
                  />
                  {hasWeightOverride ? (
                    // The reset replaces the weight this row's draft
                    // was typed against, so it waits for the draft.
                    <button
                      aria-label={`Clear ${route.endpoint_id} weight override`}
                      type="button"
                      disabled={confirmationBusy || weightChanged}
                      title={weightChanged ? HELD_FOR_DRAFTS : undefined}
                      onClick={() => onResetWeight(route)}
                      className="h-8 rounded-md border border-gray-300 px-2 text-[12px] font-medium text-gray-600 disabled:opacity-50"
                    >
                      {isSavingWeight ? 'Resetting…' : 'Reset'}
                    </button>
                  ) : null}
                </div>
                {draftWeightInvalid && (
                  <p className="mt-1 text-[11px] text-red-600">Enter a non-negative number.</p>
                )}
              </div>
              {isOffloadRoute && (
                // The weight still decides whether routing may use the
                // route at all (0 turns the offload off), but not how
                // much ordinary traffic it gets: none.
                <div className="text-[11px] leading-4 text-violet-700">
                  Offload route: gets no ordinary traffic
                </div>
              )}
            </div>
          )}
        </div>
      )}
      <div>
        <div className="text-[11px] font-semibold uppercase tracking-wide text-gray-500 lg:hidden">
          Status
        </div>
        <div className="flex flex-wrap gap-1">
          {routeDisabled && (
            <span
              className="inline-flex rounded bg-gray-100 px-1.5 py-0.5 text-[11px] font-medium text-gray-600"
              title={inactiveRouteTitle(route, metricColumn === 'weight')}
            >
              Disabled
            </span>
          )}
          <span
            className={
              overrideNotApplied(route)
                ? 'inline-flex rounded bg-red-50 px-1.5 py-0.5 text-[11px] font-medium text-red-700'
                : route.source === 'override'
                  ? 'inline-flex rounded bg-amber-50 px-1.5 py-0.5 text-[11px] font-medium text-amber-700'
                  : route.source === 'runtime'
                    ? 'inline-flex rounded bg-blue-50 px-1.5 py-0.5 text-[11px] font-medium text-blue-700'
                    : 'inline-flex rounded bg-gray-100 px-1.5 py-0.5 text-[11px] font-medium text-gray-600'
            }
            title={
              overrideNotApplied(route)
                ? 'The saved override failed to apply at startup, so the config default shown here is serving. Edit the route or reset its config.'
                : undefined
            }
          >
            {sourceLabel(route)}
          </span>
          {offload && (
            <span
              className={
                offload.active
                  ? 'inline-flex rounded bg-violet-50 px-1.5 py-0.5 text-[11px] font-medium text-violet-700'
                  : 'inline-flex rounded bg-amber-50 px-1.5 py-0.5 text-[11px] font-medium text-amber-700'
              }
              title={
                offload.active
                  ? `Takes requests that waited ${offload.wait_seconds}s for a slot or a first token, and serves as the last resort`
                  : (offload.inactive_reason ?? undefined)
              }
              data-testid={`offload-badge-${route.route_id}`}
            >
              Offload
            </span>
          )}
          {(route.batch_allowed || route.batch_allowed_choice === false) && (
            <span
              className={
                route.batch_allowed
                  ? 'inline-flex rounded bg-emerald-50 px-1.5 py-0.5 text-[11px] font-medium text-emerald-700'
                  : 'inline-flex rounded bg-gray-100 px-1.5 py-0.5 text-[11px] font-medium text-gray-600'
              }
              title={batchTitle(route)}
              data-testid={`batch-badge-${route.route_id}`}
            >
              {route.batch_allowed ? 'Batch' : 'No batch'}
            </span>
          )}
          {route.capabilities_overridden && route.capabilities_baseline && (
            <span
              className="inline-flex rounded bg-amber-50 px-1.5 py-0.5 text-[11px] font-medium text-amber-700"
              title={`Set in the console. ${capabilityDefaultsLabel(route)}: ${describeCapabilities(route.capabilities_baseline)}`}
            >
              Capabilities edited
            </span>
          )}
        </div>
      </div>
      <div className="flex flex-wrap items-center justify-end gap-x-1 gap-y-1 justify-self-end lg:justify-self-stretch">
        {route.source === 'override' && (
          <button
            type="button"
            onClick={() => onResetYaml(route)}
            disabled={confirmationBusy}
            className="inline-flex min-h-8 items-center rounded-md px-2 text-[12px] font-medium text-amber-700 hover:bg-amber-50 disabled:opacity-50"
          >
            {isResetting ? 'Resetting...' : 'Reset config'}
          </button>
        )}
        <button
          type="button"
          onClick={() => onEdit(route)}
          onPointerEnter={onEditPrefetch}
          onFocus={onEditPrefetch}
          disabled={confirmationBusy}
          className="inline-flex min-h-8 items-center rounded-md px-2 text-[12px] font-medium text-gray-900 hover:bg-gray-100 disabled:opacity-50"
        >
          Edit
        </button>
        <button
          type="button"
          onClick={() => onToggleBatch(route, !route.batch_allowed)}
          disabled={confirmationBusy}
          title={batchTitle(route)}
          aria-label={`${route.batch_allowed ? 'Stop' : 'Allow'} batch work on ${route.route_id}`}
          className="inline-flex min-h-8 items-center rounded-md px-2 text-[12px] font-medium text-gray-900 hover:bg-gray-100 disabled:opacity-50"
        >
          {isBatchBusy ? 'Saving…' : route.batch_allowed ? 'Stop batch' : 'Allow batch'}
        </button>
        {route.batch_allowed_choice != null && (
          <button
            type="button"
            onClick={() => onToggleBatch(route, null)}
            disabled={confirmationBusy}
            title={`Follow the route's locality: ${
              route.batch_allowed_default
                ? "it is one of the gateway's own servers, so batch work may use it"
                : "it is not one of the gateway's own servers, so batch work may not use it"
            }.`}
            aria-label={`Batch default for ${route.route_id}`}
            className="inline-flex min-h-8 items-center rounded-md px-2 text-[12px] font-medium text-gray-500 hover:bg-gray-100 disabled:opacity-50"
          >
            Batch default
          </button>
        )}
        {!routeDisabled && (
          <button
            type="button"
            onClick={() => onToggleState(route, true)}
            disabled={confirmationBusy}
            className="inline-flex min-h-8 items-center rounded-md px-2 text-[12px] font-medium text-red-700 hover:bg-red-50 disabled:opacity-50"
          >
            {isToggling ? 'Disabling...' : 'Disable'}
          </button>
        )}
        {canEnableRoute && (
          <button
            type="button"
            onClick={() => onToggleState(route, false)}
            disabled={confirmationBusy}
            className="inline-flex min-h-8 items-center rounded-md px-2 text-[12px] font-medium text-gray-900 hover:bg-gray-100 disabled:opacity-50"
          >
            {isToggling ? 'Enabling...' : 'Enable'}
          </button>
        )}
        <button
          type="button"
          onClick={() => onDelete(route)}
          disabled={confirmationBusy}
          className="inline-flex min-h-8 items-center rounded-md px-2 text-[12px] font-medium text-red-700 hover:bg-red-50 disabled:opacity-50"
        >
          {isDeleting ? 'Deleting…' : 'Delete'}
        </button>
      </div>
    </div>
  );
}

export const ProviderRouteRow = memo(ProviderRouteRowInner);
ProviderRouteRow.displayName = 'ProviderRouteRow';
