'use client';

import Link from 'next/link';
import { FormEvent, useEffect, useMemo, useRef, useState } from 'react';
import type {
  DiscoveredProviderModel,
  DiscoverProviderModelsResponse,
  RuntimeModelCapabilities,
} from '@/lib/api/admin';
import {
  createProviderDefinition,
  createProviderRouteCandidate,
  createProviderRouteModel,
  discoverProviderModels,
  listProviderRoutes,
} from '@/lib/api/admin';
import { useAccountToast } from '@/lib/hooks/useAccountToast';
import { useMoney } from '@/lib/hooks/useMoney';
import { APIError, conflictMessage, getErrorMessage } from '@/lib/utils/errors';
import {
  ReauthPassword,
  useConfirmsWithoutPassword,
} from '@/components/features/admin/confirm/ReauthPassword';
import { useSpendAdminSso } from '@/components/features/admin/confirm/adminSsoReauth';
import { useConfirmAction } from '@/components/features/admin/confirm/useConfirmAction';
import { withoutSecret } from '@/components/features/admin/confirm/withoutSecret';
import {
  BUTTON_PRIMARY,
  BUTTON_SECONDARY,
  CHECKBOX,
} from '@/components/features/admin/adminStyles';
import { ADMIN_MODELS_PATH, ADMIN_ROUTING_PATH } from '@/components/features/configuration/paths';

/** The largest context window or output a route may declare (`RUNTIME_MODEL_MAX_TOKENS`). */
const MAX_TOKENS = 10_000_000;
/** A new model's output cap unless the administrator sets another. */
const DEFAULT_MAX_OUTPUT = 8192;

const INPUT =
  'mt-1 w-full rounded-lg border border-gray-200 bg-white px-3 py-2 text-[13px] focus:border-gray-400 focus:outline-none disabled:cursor-not-allowed disabled:opacity-60';
const LABEL = 'block text-[12px] font-medium text-gray-500';
const HELP = 'mt-1 text-[11px] leading-5 text-gray-500';

/** A provider slug from a display name, in the form the gateway accepts. */
export function slugify(value: string): string {
  return value
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9_-]+/g, '_')
    .replace(/^_+|_+$/g, '')
    .slice(0, 64);
}

/**
 * The gateway model ID offered for a model a server serves: the last part of
 * the name it serves the model under, in lower case, so `Qwen/Qwen3-8B` is
 * offered as `qwen3-8b` and Ollama's `llama3.1:8b` as `llama3.1-8b`.
 */
export function suggestedModelId(servedId: string): string {
  const name = servedId.split('/').filter(Boolean).pop() ?? servedId;
  const id = name
    .toLowerCase()
    .replace(/[^a-z0-9._-]+/g, '-')
    .replace(/^[-.]+|[-.]+$/g, '')
    .slice(0, 255);
  return id || 'model';
}

function wholeNumber(value: string): number | null {
  const trimmed = value.trim();
  if (!/^\d+$/.test(trimmed)) return null;
  const parsed = Number(trimmed);
  return Number.isSafeInteger(parsed) ? parsed : null;
}

function priceValid(value: string): boolean {
  const trimmed = value.trim();
  if (!trimmed) return false;
  const parsed = Number(trimmed);
  return Number.isFinite(parsed) && parsed >= 0;
}

/** One model the server lists, and how the administrator would serve it. */
interface ModelChoice {
  served: DiscoveredProviderModel;
  selected: boolean;
  /** The gateway model ID: a new model's, or the model it adds a route to. */
  modelId: string;
  contextLength: string;
  maxOutput: string;
  tools: boolean;
  images: boolean;
}

function choiceFor(served: DiscoveredProviderModel, selected: boolean): ModelChoice {
  const context = served.context_length;
  return {
    served,
    selected,
    modelId: suggestedModelId(served.id),
    contextLength: context ? String(context) : '',
    maxOutput: context ? String(Math.min(context, DEFAULT_MAX_OUTPUT)) : '',
    tools: false,
    images: false,
  };
}

/** Why a chosen model cannot be connected as it stands, or null. */
function choiceProblem(choice: ModelChoice, chosenIds: Map<string, number>): string | null {
  const id = choice.modelId.trim();
  if (!id) return 'Enter a gateway model ID.';
  if (/\s/.test(id)) return 'A gateway model ID has no spaces.';
  if ((chosenIds.get(id) ?? 0) > 1) return 'Two models cannot share a gateway model ID.';
  const context = wholeNumber(choice.contextLength);
  if (context == null || context < 1 || context > MAX_TOKENS) {
    return 'Enter the context length in tokens.';
  }
  const output = wholeNumber(choice.maxOutput);
  if (output == null || output < 1 || output > context) {
    return 'Enter the max output in tokens, no more than the context length.';
  }
  return null;
}

function capabilitiesOf(choice: ModelChoice): RuntimeModelCapabilities {
  return {
    context_length: wholeNumber(choice.contextLength) ?? 0,
    max_output_length: wholeNumber(choice.maxOutput) ?? 0,
    input_modalities: choice.images ? ['text', 'image'] : ['text'],
    supports_tools: choice.tools,
  };
}

/** What became of one chosen model. */
interface ConnectResult {
  modelId: string;
  servedId: string;
  /** A new model, or a route added to a model that already existed. */
  kind: 'model' | 'route';
  error: string | null;
}

// The gateway's own reason: the shared mapping puts the sign-in pages' words in
// place of some sentences, which would hide why a save was refused.
function gatewayReason(err: unknown): string {
  return err instanceof APIError && err.message ? err.message : getErrorMessage(err);
}

function asksForConfirmation(err: unknown): boolean {
  return err instanceof APIError && err.code === 'ADMIN_CONFIRMATION_REQUIRED';
}

type Step = 'server' | 'models' | 'done';

interface ConnectGpuServerModalProps {
  open: boolean;
  onClose: () => void;
  /** The server was added: the registry and the routing table are read again. */
  onConnected: () => Promise<void>;
}

/**
 * Connect a GPU server that runs an OpenAI-compatible engine (vLLM, SGLang,
 * Ollama, or a proxy in front of one) and serve the models it lists.
 *
 * The gateway lists the server's models first, saving nothing
 * (`discoverProviderModels`). Connect then adds the server as a custom
 * provider, which the administrator confirms and the gateway probes with the
 * first chosen model, and saves each chosen model as a new admin-only model,
 * or as a route of the model that has its ID, each checked against the server
 * first. Without a key the server is asked, and served, without one.
 */
export function ConnectGpuServerModal({ open, onClose, onConnected }: ConnectGpuServerModalProps) {
  const toast = useAccountToast();
  const money = useMoney();
  const writes = useConfirmAction();
  // The server's Base URL receives requests and its key: the administrator confirms it.
  const password = useRef('');
  const withoutPassword = useConfirmsWithoutPassword();
  const spendSso = useSpendAdminSso();
  const [step, setStep] = useState<Step>('server');
  const [displayName, setDisplayName] = useState('');
  const [provider, setProvider] = useState('');
  const [providerTouched, setProviderTouched] = useState(false);
  const [baseUrl, setBaseUrl] = useState('');
  const [apiKey, setApiKey] = useState('');
  const [finding, setFinding] = useState(false);
  const [found, setFound] = useState<DiscoverProviderModelsResponse | null>(null);
  const [choices, setChoices] = useState<ModelChoice[]>([]);
  const [existing, setExisting] = useState<ReadonlySet<string>>(new Set());
  const [promptPrice, setPromptPrice] = useState('0');
  const [completionPrice, setCompletionPrice] = useState('0');
  const [error, setError] = useState<string | null>(null);
  const [results, setResults] = useState<ConnectResult[]>([]);
  const busy = writes.busy;

  useEffect(() => {
    if (open) return;
    setStep('server');
    setDisplayName('');
    setProvider('');
    setProviderTouched(false);
    setBaseUrl('');
    setApiKey('');
    setFound(null);
    setChoices([]);
    setExisting(new Set());
    setPromptPrice('0');
    setCompletionPrice('0');
    setError(null);
    setResults([]);
    password.current = '';
  }, [open]);

  const chosen = useMemo(() => choices.filter((choice) => choice.selected), [choices]);
  const chosenIds = useMemo(() => {
    const counts = new Map<string, number>();
    for (const choice of chosen) {
      const id = choice.modelId.trim();
      counts.set(id, (counts.get(id) ?? 0) + 1);
    }
    return counts;
  }, [chosen]);

  if (!open) return null;

  const createsModels = chosen.some((choice) => !existing.has(choice.modelId.trim()));
  const pricesValid = priceValid(promptPrice) && priceValid(completionPrice);
  const canFind = Boolean(displayName.trim() && provider.trim() && baseUrl.trim()) && !finding;
  const canConnect =
    found != null &&
    chosen.length > 0 &&
    chosen.every((choice) => choiceProblem(choice, chosenIds) == null) &&
    (!createsModels || pricesValid) &&
    !busy;

  const updateChoice = (servedId: string, change: Partial<ModelChoice>) => {
    setChoices((current) =>
      current.map((choice) => (choice.served.id === servedId ? { ...choice, ...change } : choice)),
    );
  };

  // Lists the server's models, and the gateway's, so a chosen ID that exists
  // adds a route to that model. Saves nothing.
  const onFind = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!canFind) return;
    const key = apiKey.trim();
    setFinding(true);
    setError(null);
    try {
      const [listing, routes] = await Promise.all([
        discoverProviderModels({ default_base_url: baseUrl.trim(), api_key: key || null }),
        // Without it every chosen ID is offered as a new model; the gateway
        // refuses one that exists, and the results say so.
        listProviderRoutes().catch(() => null),
      ]);
      setExisting(new Set((routes?.routes ?? []).map((route) => route.model_id)));
      setFound(listing);
      setChoices(listing.models.map((model) => choiceFor(model, listing.models.length === 1)));
      setStep('models');
    } catch (err) {
      setError(withoutSecret(gatewayReason(err), key));
    } finally {
      setFinding(false);
    }
  };

  const onConnect = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!canConnect || !found) return;
    const given = password.current;
    if (!given && !withoutPassword) {
      setError('Enter your password to connect this server.');
      return;
    }
    const key = apiKey.trim();
    const slug = provider.trim();
    // '' when a code or a fresh single sign-on confirms instead of the password.
    const confirmation = withoutPassword ? '' : given;
    const prices = { prompt: promptPrice.trim(), completion: completionPrice.trim() };
    const serverUrl = found.base_url;
    const plan = chosen.map((choice) => ({
      choice,
      modelId: choice.modelId.trim(),
      kind: existing.has(choice.modelId.trim()) ? ('route' as const) : ('model' as const),
    }));
    setError(null);
    const failure = await writes.perform({
      run: async () => {
        // The provider first: confirmed, and probed with the first chosen model.
        await spendSso(() =>
          createProviderDefinition({
            provider: slug,
            display_name: displayName.trim(),
            adapter_kind: 'openai_compat',
            default_base_url: serverUrl,
            api_key: key || null,
            probe_model_id: plan[0].choice.served.id,
            password: confirmation,
          }),
        ).catch((err: unknown) => {
          // A refused name says why in the gateway's own words.
          throw new Error(withoutSecret(conflictMessage(err) ?? gatewayReason(err), key));
        });
        // Then each model, on its own: one the gateway refuses leaves the others.
        const outcome: ConnectResult[] = [];
        for (const { choice, modelId, kind } of plan) {
          const route = {
            route_type: 'on_demand' as const,
            upstream_provider: slug,
            base_url: serverUrl,
            deployment_type: 'self_hosted' as const,
            provider_model_id: choice.served.id,
            weight: 1,
            capabilities: capabilitiesOf(choice),
          };
          const save = (confirmed: { password?: string }) =>
            kind === 'route'
              ? createProviderRouteCandidate(modelId, { ...route, ...confirmed })
              : createProviderRouteModel({
                  ...route,
                  model_id: modelId,
                  strategy: 'fixed',
                  // Open to users later, under Routing → Models.
                  required_role: 'admin',
                  prices,
                  currency: money.currency,
                  ...confirmed,
                });
          let reason: string | null = null;
          try {
            await save({});
          } catch (err) {
            reason = gatewayReason(err);
            // Asked when an application has the model's ID reserved, say.
            if (asksForConfirmation(err)) {
              try {
                await spendSso(() => save({ password: confirmation }));
                reason = null;
              } catch (retry) {
                reason = gatewayReason(retry);
              }
            }
          }
          outcome.push({
            modelId,
            servedId: choice.served.id,
            kind,
            error: reason == null ? null : withoutSecret(reason, key),
          });
        }
        password.current = '';
        setResults(outcome);
        setStep('done');
        const failed = outcome.filter((result) => result.error != null).length;
        if (failed === 0) toast.success('GPU server connected');
        else toast.error(`GPU server added; ${failed} of ${outcome.length} models were not saved`);
        await onConnected();
      },
    });
    setError(failure);
  };

  const errorAlert = error ? (
    <p
      className="rounded-lg bg-red-50 px-3 py-2 text-[12px] text-red-600 [overflow-wrap:anywhere]"
      role="alert"
    >
      {error}
    </p>
  ) : null;

  return (
    <div className="fixed inset-0 !m-0 z-50 flex items-center justify-center bg-black/30 px-4">
      <div className="flex max-h-[90vh] w-full max-w-3xl flex-col rounded-lg bg-white shadow-xl">
        {step === 'server' && (
          <form
            onSubmit={(event) => void onFind(event)}
            aria-label="Connect GPU server"
            className="flex min-h-0 flex-col"
          >
            <div className="border-b border-gray-100 px-5 py-4">
              <h3 className="text-[16px] font-semibold text-gray-900">Connect GPU server</h3>
              <p className="mt-1 text-[12px] text-gray-500">
                Serve the models of a vLLM, SGLang or Ollama server, or of any OpenAI-compatible
                server the gateway can reach.
              </p>
            </div>
            <div className="space-y-4 overflow-y-auto px-5 py-4">
              <div className="grid gap-3 sm:grid-cols-2">
                <div>
                  <label className={LABEL} htmlFor="gpu-server-name">
                    Server name
                  </label>
                  <input
                    id="gpu-server-name"
                    value={displayName}
                    onChange={(event) => {
                      setDisplayName(event.target.value);
                      if (!providerTouched) setProvider(slugify(event.target.value));
                    }}
                    disabled={finding}
                    placeholder="Lab GPU 1"
                    className={INPUT}
                    required
                  />
                </div>
                <div>
                  <label className={LABEL} htmlFor="gpu-server-slug">
                    Slug
                  </label>
                  <input
                    id="gpu-server-slug"
                    value={provider}
                    onChange={(event) => {
                      setProviderTouched(true);
                      setProvider(slugify(event.target.value));
                    }}
                    disabled={finding}
                    pattern="[a-z0-9][a-z0-9_-]{0,63}"
                    className={`${INPUT} font-mono`}
                    required
                  />
                </div>
              </div>
              <div>
                <label className={LABEL} htmlFor="gpu-server-base-url">
                  Base URL
                </label>
                <input
                  id="gpu-server-base-url"
                  value={baseUrl}
                  onChange={(event) => setBaseUrl(event.target.value)}
                  disabled={finding}
                  placeholder="http://10.0.0.5:8000/v1"
                  aria-describedby="gpu-server-base-url-help"
                  className={`${INPUT} font-mono`}
                  required
                />
                <p id="gpu-server-base-url-help" className={HELP}>
                  The server&apos;s OpenAI-compatible API, ending in /v1. vLLM listens on port 8000,
                  SGLang on 30000 and Ollama on 11434 unless started otherwise.
                </p>
              </div>
              <div>
                <label className={LABEL} htmlFor="gpu-server-api-key">
                  API key
                </label>
                <input
                  id="gpu-server-api-key"
                  type="password"
                  value={apiKey}
                  onChange={(event) => setApiKey(event.target.value)}
                  disabled={finding}
                  autoComplete="off"
                  spellCheck={false}
                  aria-describedby="gpu-server-api-key-help"
                  className={`${INPUT} font-mono`}
                />
                <p id="gpu-server-api-key-help" className={HELP}>
                  Optional: the key the server was started with (--api-key). Leave it blank for a
                  server that takes none.
                </p>
              </div>
              {!apiKey.trim() && (
                <p className="rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-[12px] text-amber-900">
                  Without a key, anyone who can reach this server can use it, not only the gateway.
                  Start the engine with an API key unless only the gateway can reach it.
                </p>
              )}
              {errorAlert}
            </div>
            <div className="flex justify-end gap-2 border-t border-gray-100 px-5 py-4">
              <button
                type="button"
                onClick={onClose}
                disabled={finding}
                className={BUTTON_SECONDARY}
              >
                Cancel
              </button>
              <button
                type="submit"
                disabled={!canFind}
                aria-busy={finding || undefined}
                className={BUTTON_PRIMARY}
              >
                {finding ? 'Finding models…' : 'Find models'}
              </button>
            </div>
          </form>
        )}

        {step === 'models' && found && (
          <form
            onSubmit={(event) => void onConnect(event)}
            aria-label="Choose models to serve"
            className="flex min-h-0 flex-col"
          >
            <div className="border-b border-gray-100 px-5 py-4">
              <h3 className="text-[16px] font-semibold text-gray-900">Choose models to serve</h3>
              <p className="mt-1 text-[12px] text-gray-500 [overflow-wrap:anywhere]">
                {found.models.length === 1
                  ? 'One model'
                  : `${found.models.length.toLocaleString()} models`}{' '}
                at <code className="text-[12px]">{found.base_url}</code>
              </p>
            </div>
            <div className="space-y-4 overflow-y-auto px-5 py-4">
              {found.models.length === 0 ? (
                <p className="text-[13px] text-gray-700">
                  The server lists no models. Check that its engine has loaded one.
                </p>
              ) : (
                <ul className="divide-y divide-gray-100 rounded-lg border border-gray-200">
                  {choices.map((choice, index) => {
                    const served = choice.served.id;
                    const id = choice.modelId.trim();
                    const problem = choice.selected ? choiceProblem(choice, chosenIds) : null;
                    // By position: a served name may hold characters an id list cannot.
                    const field = `gpu-model-${index}`;
                    const problemId = `${field}-problem`;
                    return (
                      <li key={served} className="space-y-3 px-3 py-3">
                        <label className="flex items-start gap-2 text-[13px] text-gray-900">
                          <input
                            type="checkbox"
                            checked={choice.selected}
                            onChange={(event) =>
                              updateChoice(served, { selected: event.target.checked })
                            }
                            disabled={busy}
                            className={`${CHECKBOX} mt-0.5`}
                          />
                          <span className="min-w-0">
                            <span className="font-mono [overflow-wrap:anywhere]">{served}</span>
                            {choice.served.owned_by && (
                              <span className="ml-2 text-[11px] text-gray-500">
                                {choice.served.owned_by}
                              </span>
                            )}
                          </span>
                        </label>
                        {choice.selected && (
                          <div className="space-y-2 pl-6">
                            <div className="grid gap-3 sm:grid-cols-3">
                              <div>
                                <label className={LABEL} htmlFor={`${field}-id`}>
                                  Gateway model ID
                                </label>
                                <input
                                  id={`${field}-id`}
                                  value={choice.modelId}
                                  onChange={(event) =>
                                    updateChoice(served, { modelId: event.target.value })
                                  }
                                  disabled={busy}
                                  aria-label={`Gateway model ID for ${served}`}
                                  aria-describedby={problem ? problemId : undefined}
                                  className={`${INPUT} font-mono`}
                                />
                              </div>
                              <div>
                                <label className={LABEL} htmlFor={`${field}-context`}>
                                  Context length
                                </label>
                                <input
                                  id={`${field}-context`}
                                  inputMode="numeric"
                                  value={choice.contextLength}
                                  onChange={(event) =>
                                    updateChoice(served, { contextLength: event.target.value })
                                  }
                                  disabled={busy}
                                  aria-label={`Context length for ${served}`}
                                  className={INPUT}
                                />
                              </div>
                              <div>
                                <label className={LABEL} htmlFor={`${field}-output`}>
                                  Max output
                                </label>
                                <input
                                  id={`${field}-output`}
                                  inputMode="numeric"
                                  value={choice.maxOutput}
                                  onChange={(event) =>
                                    updateChoice(served, { maxOutput: event.target.value })
                                  }
                                  disabled={busy}
                                  aria-label={`Max output for ${served}`}
                                  className={INPUT}
                                />
                              </div>
                            </div>
                            <div className="flex flex-wrap gap-4 text-[12px] text-gray-700">
                              <label className="flex items-center gap-1.5">
                                <input
                                  type="checkbox"
                                  checked={choice.tools}
                                  onChange={(event) =>
                                    updateChoice(served, { tools: event.target.checked })
                                  }
                                  disabled={busy}
                                  aria-label={`Tool calls for ${served}`}
                                  className={CHECKBOX}
                                />
                                Tool calls
                              </label>
                              <label className="flex items-center gap-1.5">
                                <input
                                  type="checkbox"
                                  checked={choice.images}
                                  onChange={(event) =>
                                    updateChoice(served, { images: event.target.checked })
                                  }
                                  disabled={busy}
                                  aria-label={`Image input for ${served}`}
                                  className={CHECKBOX}
                                />
                                Image input
                              </label>
                            </div>
                            {problem ? (
                              <p id={problemId} className="text-[11px] text-red-600">
                                {problem}
                              </p>
                            ) : (
                              <p className="text-[11px] text-gray-500 [overflow-wrap:anywhere]">
                                {existing.has(id) ? (
                                  <>
                                    Adds a route to the existing model{' '}
                                    <code className="text-[11px]">{id}</code>.
                                  </>
                                ) : (
                                  <>
                                    Creates the model <code className="text-[11px]">{id}</code>, for
                                    administrators only until you open it to users.
                                  </>
                                )}
                              </p>
                            )}
                          </div>
                        )}
                      </li>
                    );
                  })}
                </ul>
              )}
              {found.truncated && (
                <p className="text-[12px] text-gray-500">
                  The server lists more models than are shown here. Add the others under Routing.
                </p>
              )}

              {createsModels && (
                <div className="grid gap-3 sm:grid-cols-2">
                  <div>
                    <label className={LABEL} htmlFor="gpu-price-prompt">
                      Prompt {money.symbol}/M
                    </label>
                    <input
                      id="gpu-price-prompt"
                      type="number"
                      min="0"
                      step="0.000001"
                      value={promptPrice}
                      onChange={(event) => setPromptPrice(event.target.value)}
                      disabled={busy}
                      aria-describedby="gpu-price-help"
                      className={INPUT}
                      required
                    />
                  </div>
                  <div>
                    <label className={LABEL} htmlFor="gpu-price-completion">
                      Completion {money.symbol}/M
                    </label>
                    <input
                      id="gpu-price-completion"
                      type="number"
                      min="0"
                      step="0.000001"
                      value={completionPrice}
                      onChange={(event) => setCompletionPrice(event.target.value)}
                      disabled={busy}
                      aria-describedby="gpu-price-help"
                      className={INPUT}
                      required
                    />
                  </div>
                  <p id="gpu-price-help" className={`${HELP} sm:col-span-2`}>
                    The price of each new model, per million tokens.
                  </p>
                </div>
              )}

              <p className="text-[12px] text-gray-600">
                Connecting checks the server with the first chosen model, then each model with one
                short request, before it is saved.
              </p>
              <div className="space-y-1">
                <p className="text-[12px] text-gray-700">
                  Requests routed to this server, and the API key stored for it, go to its Base URL.
                  {withoutPassword ? null : ' Confirm connecting it with your password.'}
                </p>
                <ReauthPassword valueRef={password} label="Your password" />
              </div>
              {errorAlert}
            </div>
            <div className="flex justify-end gap-2 border-t border-gray-100 px-5 py-4">
              <button
                type="button"
                onClick={() => {
                  setError(null);
                  setStep('server');
                }}
                disabled={busy}
                className={BUTTON_SECONDARY}
              >
                Back
              </button>
              <button
                type="submit"
                disabled={!canConnect}
                aria-busy={busy || undefined}
                className={BUTTON_PRIMARY}
              >
                {busy ? 'Connecting…' : 'Connect'}
              </button>
            </div>
          </form>
        )}

        {step === 'done' && (
          <section aria-label="Connection results" className="flex min-h-0 flex-col">
            <div className="border-b border-gray-100 px-5 py-4">
              <h3 className="text-[16px] font-semibold text-gray-900">
                {results.every((result) => result.error == null)
                  ? 'GPU server connected'
                  : 'GPU server added'}
              </h3>
              <p className="mt-1 text-[12px] text-gray-500">
                <span className="font-mono">{provider}</span> is a provider now: its keys are
                managed under Manage keys, and it can be switched off under Routing.
              </p>
            </div>
            <div className="space-y-3 overflow-y-auto px-5 py-4">
              <ul className="space-y-1.5 text-[13px]">
                {results.map((result) => (
                  <li key={result.servedId} className="[overflow-wrap:anywhere]">
                    {result.error == null ? (
                      <span className="text-emerald-700">
                        {result.kind === 'model' ? 'Created ' : 'Added a route to '}
                        <code className="text-[12px]">{result.modelId}</code>
                      </span>
                    ) : (
                      <span className="text-red-600">
                        <code className="text-[12px]">{result.modelId}</code> was not saved:{' '}
                        {result.error}
                      </span>
                    )}
                  </li>
                ))}
              </ul>
              {results.some((result) => result.error == null && result.kind === 'model') && (
                <p className="text-[12px] text-gray-700">
                  New models are for administrators only. Try them in the playground, then open them
                  to users under{' '}
                  <Link
                    href={ADMIN_MODELS_PATH}
                    prefetch={false}
                    className="font-medium underline hover:text-gray-900"
                  >
                    Routing → Models
                  </Link>
                  .
                </p>
              )}
              {results.some((result) => result.error != null) && (
                <p className="text-[12px] text-gray-700">
                  Add the models that were not saved under{' '}
                  <Link
                    href={ADMIN_ROUTING_PATH}
                    prefetch={false}
                    className="font-medium underline hover:text-gray-900"
                  >
                    Routing → Routes
                  </Link>
                  , with the provider <span className="font-mono">{provider}</span>.
                </p>
              )}
            </div>
            <div className="flex justify-end gap-2 border-t border-gray-100 px-5 py-4">
              <button type="button" onClick={onClose} className={BUTTON_PRIMARY}>
                Close
              </button>
            </div>
          </section>
        )}
      </div>
    </div>
  );
}
