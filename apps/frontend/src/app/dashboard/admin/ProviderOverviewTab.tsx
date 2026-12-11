'use client';

import Link from 'next/link';
import { FormEvent, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useAccountToast } from '@/lib/hooks/useAccountToast';
import type {
  ProviderDefinitionItem,
  ProbeProviderDefinitionResponse,
  RoutableProvider,
  UpdateProviderDefinitionPayload,
} from '@/lib/api/admin';
import {
  createProviderDefinition,
  deleteProviderDefinition,
  listProviderDefinitions,
  probeProviderDefinition,
  updateProviderDefinition,
} from '@/lib/api/admin';
import { conflictMessage, getErrorMessage } from '@/lib/utils/errors';
import { diffFields } from '@/components/features/admin/confirm/ChangeList';
import { EditBar } from '@/components/features/admin/confirm/EditBar';
import {
  ReauthPassword,
  useConfirmsWithoutPassword,
} from '@/components/features/admin/confirm/ReauthPassword';
import { useSpendAdminSso } from '@/components/features/admin/confirm/adminSsoReauth';
import { useConfirmAction } from '@/components/features/admin/confirm/useConfirmAction';
import { withoutSecret } from '@/components/features/admin/confirm/withoutSecret';
import { ProviderToggle } from '@/components/features/admin/ProviderToggle';
import { useNarrow } from '@/components/features/admin/useNarrow';
import { BUTTON_PRIMARY, BUTTON_SECONDARY } from '@/components/features/admin/adminStyles';
import { ADMIN_ROUTING_PATH } from '@/components/features/configuration/paths';
import { ConnectGpuServerModal } from './ConnectGpuServerModal';
import { PROVIDER_SLUG_PATTERN, slugify, typedSlug } from './providerFields';

function formatBaseUrl(value: string): string {
  if (!value) return '—';
  try {
    const url = new URL(value.includes('://') ? value : `https://${value}`);
    return `${url.host}${url.pathname === '/' ? '' : url.pathname}`;
  } catch {
    return value.replace(/^https?:\/\//, '');
  }
}

function formatMs(value: number | null): string {
  if (value == null) return '—';
  if (value < 1000) return `${Math.round(value)} ms`;
  return `${(value / 1000).toFixed(2)} s`;
}

function formatCount(value: number, singular: string): string {
  return `${value.toLocaleString()} ${value === 1 ? singular : `${singular}s`}`;
}

const KEYLESS_TITLE =
  'Connected without a key: requests go without an Authorization header until a key is added.';

function ProviderUsageCell({
  keys,
  models,
  keyless = false,
}: {
  keys: number;
  models: number;
  /** Connected without a key and serving without one: not a provider missing its keys. */
  keyless?: boolean;
}) {
  return (
    <div className="flex justify-end gap-2">
      <div
        className="min-w-[58px] rounded-md border border-gray-100 bg-gray-50 px-2 py-1 text-right"
        title={keyless ? KEYLESS_TITLE : undefined}
      >
        <div className="whitespace-nowrap text-[13px] font-semibold tabular-nums text-gray-900">
          {keyless ? 'No key' : keys}
        </div>
        <div className="text-[10px] font-medium uppercase tracking-wide text-gray-500">Keys</div>
      </div>
      <div className="min-w-[58px] rounded-md border border-gray-100 bg-gray-50 px-2 py-1 text-right">
        <div className="text-[13px] font-semibold tabular-nums text-gray-900">{models}</div>
        <div className="text-[10px] font-medium uppercase tracking-wide text-gray-500">Models</div>
      </div>
    </div>
  );
}

/**
 * A provider's place in the live routing table: whether routing may use it,
 * how many endpoints it serves, and the switch that takes it out of routing.
 */
function RoutingCell({
  entry,
  loaded,
  busy,
  onToggle,
}: {
  entry: RoutableProvider | undefined;
  loaded: boolean;
  busy: boolean;
  onToggle: (provider: RoutableProvider) => void;
}) {
  if (!loaded) return <div className="text-right text-[12px] text-gray-300">—</div>;
  if (!entry) {
    return <div className="text-right text-[11px] text-gray-500">No routes</div>;
  }
  return (
    <div className="flex items-center justify-end gap-2.5">
      <div
        className="text-right"
        title={`${formatCount(entry.model_count, 'model')} and ${formatCount(
          entry.endpoint_count,
          'endpoint',
        )} in the live routing table`}
      >
        <div
          className={`text-[12px] font-medium ${entry.disabled ? 'text-gray-500' : 'text-emerald-700'}`}
        >
          {entry.disabled ? 'Disabled' : 'Active'}
        </div>
        <div className="text-[11px] tabular-nums text-gray-500">
          {formatCount(entry.endpoint_count, 'endpoint')}
        </div>
      </div>
      <ProviderToggle
        disabled={entry.disabled}
        busy={busy}
        onToggle={() => onToggle(entry)}
        label={entry.provider}
      />
    </div>
  );
}

interface AddProviderModalProps {
  open: boolean;
  onClose: () => void;
  onCreated: () => Promise<void>;
}

function AddProviderModal({ open, onClose, onCreated }: AddProviderModalProps) {
  const toast = useAccountToast();
  const writes = useConfirmAction();
  // The new provider's Base URL receives requests and its key: the administrator confirms it.
  const password = useRef('');
  const withoutPassword = useConfirmsWithoutPassword();
  const spendSso = useSpendAdminSso();
  const [displayName, setDisplayName] = useState('');
  const [provider, setProvider] = useState('');
  const [providerTouched, setProviderTouched] = useState(false);
  const [baseUrl, setBaseUrl] = useState('');
  const [apiKey, setApiKey] = useState('');
  const [apiKeyLabel, setApiKeyLabel] = useState('');
  const [probeModelId, setProbeModelId] = useState('');
  const [probing, setProbing] = useState(false);
  const [probeResult, setProbeResult] = useState<ProbeProviderDefinitionResponse | null>(null);
  const [verifiedSignature, setVerifiedSignature] = useState<string | null>(null);
  const [saveError, setSaveError] = useState<string | null>(null);
  const saving = writes.busy;

  const signature = useMemo(
    () => JSON.stringify([baseUrl.trim(), apiKey.trim(), probeModelId.trim()]),
    [baseUrl, apiKey, probeModelId],
  );
  const probeCurrent = probeResult != null && verifiedSignature === signature;
  // The key is optional: a server started without one is asked without one.
  const canProbe = baseUrl.trim() && probeModelId.trim();
  const canSave =
    probeCurrent && displayName.trim() && provider.trim() && canProbe && !probing && !saving;

  const resetProbe = () => {
    setProbeResult(null);
    setVerifiedSignature(null);
  };

  const resetForm = useCallback(() => {
    setDisplayName('');
    setProvider('');
    setProviderTouched(false);
    setBaseUrl('');
    setApiKey('');
    setApiKeyLabel('');
    setProbeModelId('');
    resetProbe();
    setSaveError(null);
    password.current = '';
  }, []);

  useEffect(() => {
    if (!open) resetForm();
  }, [open, resetForm]);

  if (!open) return null;

  const onDisplayNameChange = (value: string) => {
    setDisplayName(value);
    if (!providerTouched) {
      setProvider(slugify(value));
    }
  };

  // A check against the upstream that stores nothing.
  const onProbe = async () => {
    if (!canProbe) return;
    const key = apiKey.trim();
    setProbing(true);
    resetProbe();
    try {
      const result = await probeProviderDefinition({
        default_base_url: baseUrl.trim(),
        api_key: key || null,
        probe_model_id: probeModelId.trim(),
      });
      setProbeResult(result);
      setVerifiedSignature(signature);
      toast.success('Provider probe succeeded');
    } catch (err) {
      toast.error(`Probe failed: ${withoutSecret(getErrorMessage(err), key)}`);
    } finally {
      setProbing(false);
    }
  };

  // The probe has checked the form, so Add provider writes it at once, with the
  // confirmation; a failure stays in the form with the typed key masked out.
  const onSubmit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!canSave) return;
    const given = password.current;
    if (!given && !withoutPassword) {
      setSaveError('Enter your password to add this provider.');
      return;
    }
    const payload = {
      provider: provider.trim(),
      display_name: displayName.trim(),
      adapter_kind: 'openai_compat' as const,
      default_base_url: baseUrl.trim(),
      api_key: apiKey.trim() || null,
      api_key_label: (apiKey.trim() && apiKeyLabel.trim()) || null,
      probe_model_id: probeModelId.trim(),
      // Sent with the provider, so the gateway need not ask: '' when a code or a
      // fresh single sign-on confirms instead of the password.
      password: withoutPassword ? '' : given,
    };
    setSaveError(null);
    const failure = await writes.perform({
      run: async () => {
        await spendSso(() => createProviderDefinition(payload)).catch((err: unknown) => {
          // A refused name says why in the gateway's own words.
          const reason = conflictMessage(err) ?? getErrorMessage(err);
          throw new Error(withoutSecret(reason, payload.api_key ?? ''));
        });
        password.current = '';
        toast.success('Provider added');
        await onCreated();
        onClose();
      },
    });
    setSaveError(failure);
  };

  return (
    <div className="fixed inset-0 !m-0 z-50 flex items-center justify-center bg-black/30 px-4">
      <div className="w-full max-w-2xl rounded-lg bg-white shadow-xl">
        <form onSubmit={(event) => void onSubmit(event)}>
          <div className="border-b border-gray-100 px-5 py-4">
            <h3 className="text-[16px] font-semibold text-gray-900">Add provider</h3>
          </div>
          <div className="space-y-4 px-5 py-4">
            <div className="grid gap-3 sm:grid-cols-2">
              <div>
                <label
                  className="block text-[12px] font-medium text-gray-500"
                  htmlFor="provider-name"
                >
                  Display name
                </label>
                <input
                  id="provider-name"
                  value={displayName}
                  onChange={(event) => onDisplayNameChange(event.target.value)}
                  disabled={saving}
                  className="mt-1 w-full rounded-lg border border-gray-200 bg-white px-3 py-2 text-[13px] focus:border-gray-400 focus:outline-none"
                  required
                />
              </div>
              <div>
                <label
                  className="block text-[12px] font-medium text-gray-500"
                  htmlFor="provider-slug"
                >
                  Slug
                </label>
                <input
                  id="provider-slug"
                  value={provider}
                  onChange={(event) => {
                    setProviderTouched(true);
                    // Kept as typed, so a `_` or `-` the next keystroke continues stays.
                    setProvider(typedSlug(event.target.value));
                  }}
                  disabled={saving}
                  pattern={PROVIDER_SLUG_PATTERN}
                  className="mt-1 w-full rounded-lg border border-gray-200 bg-white px-3 py-2 font-mono text-[13px] focus:border-gray-400 focus:outline-none"
                  required
                />
              </div>
            </div>

            <div>
              <label
                className="block text-[12px] font-medium text-gray-500"
                htmlFor="provider-base-url"
              >
                Base URL
              </label>
              <input
                id="provider-base-url"
                value={baseUrl}
                onChange={(event) => {
                  setBaseUrl(event.target.value);
                  resetProbe();
                }}
                disabled={saving}
                placeholder="https://api.example.com/v1"
                aria-describedby="provider-base-url-help"
                className="mt-1 w-full rounded-lg border border-gray-200 bg-white px-3 py-2 font-mono text-[13px] focus:border-gray-400 focus:outline-none"
                required
              />
              <p id="provider-base-url-help" className="mt-1 text-[11px] leading-5 text-gray-500">
                The provider&apos;s OpenAI-compatible API.
              </p>
            </div>

            <div>
              <label
                className="block text-[12px] font-medium text-gray-500"
                htmlFor="probe-model-id"
              >
                Probe model ID
              </label>
              <input
                id="probe-model-id"
                value={probeModelId}
                onChange={(event) => {
                  setProbeModelId(event.target.value);
                  resetProbe();
                }}
                disabled={saving}
                placeholder="model id the upstream expects"
                className="mt-1 w-full rounded-lg border border-gray-200 bg-white px-3 py-2 font-mono text-[13px] focus:border-gray-400 focus:outline-none"
                required
              />
            </div>

            <div className="grid gap-3 sm:grid-cols-2">
              <div>
                <label
                  className="block text-[12px] font-medium text-gray-500"
                  htmlFor="provider-api-key"
                >
                  API key
                </label>
                <input
                  id="provider-api-key"
                  type="password"
                  value={apiKey}
                  onChange={(event) => {
                    setApiKey(event.target.value);
                    resetProbe();
                  }}
                  disabled={saving}
                  autoComplete="off"
                  spellCheck={false}
                  aria-describedby="provider-api-key-help"
                  className="mt-1 w-full rounded-lg border border-gray-200 bg-white px-3 py-2 font-mono text-[13px] focus:border-gray-400 focus:outline-none"
                />
                <p id="provider-api-key-help" className="mt-1 text-[11px] leading-5 text-gray-500">
                  Optional: leave it blank for a server that takes none. A key added later under
                  Manage keys is used from then on.
                </p>
              </div>
              <div>
                <label
                  className="block text-[12px] font-medium text-gray-500"
                  htmlFor="provider-key-label"
                >
                  Key label
                </label>
                <input
                  id="provider-key-label"
                  value={apiKeyLabel}
                  onChange={(event) => setApiKeyLabel(event.target.value)}
                  disabled={saving || !apiKey.trim()}
                  placeholder="Initial key"
                  className="mt-1 w-full rounded-lg border border-gray-200 bg-white px-3 py-2 text-[13px] focus:border-gray-400 focus:outline-none"
                />
              </div>
            </div>

            {probeCurrent && probeResult && (
              <div className="rounded-lg border border-emerald-200 bg-emerald-50 px-3 py-2 text-[12px] text-emerald-800">
                <div className="font-medium">Probe successful</div>
                <div className="mt-1 grid gap-1 sm:grid-cols-2">
                  <span>First event TTFT: {formatMs(probeResult.first_event_ttft_ms)}</span>
                  <span>First content TTFT: {formatMs(probeResult.first_content_ttft_ms)}</span>
                </div>
                {probeResult.preview && (
                  <div className="mt-1 truncate text-emerald-700">{probeResult.preview}</div>
                )}
              </div>
            )}
            <div className="space-y-1">
              <p className="text-[12px] text-gray-700">
                Requests routed to this provider, and the API key stored for it, go to its Base URL.
                {withoutPassword ? null : ' Confirm adding it with your password.'}
              </p>
              <ReauthPassword valueRef={password} label="Your password" />
            </div>
            {saveError ? (
              <p
                className="rounded-lg bg-red-50 px-3 py-2 text-[12px] text-red-600 [overflow-wrap:anywhere]"
                role="alert"
              >
                {saveError}
              </p>
            ) : null}
          </div>
          <div className="flex justify-end gap-2 border-t border-gray-100 px-5 py-4">
            <button
              type="button"
              onClick={onClose}
              disabled={probing || saving}
              className="rounded-md border border-gray-200 bg-white px-4 py-2 text-[13px] font-medium text-gray-700 hover:bg-gray-50 disabled:cursor-not-allowed disabled:opacity-40"
            >
              Cancel
            </button>
            <button
              type="button"
              onClick={onProbe}
              disabled={probing || saving || !canProbe}
              className="rounded-md border border-gray-200 bg-white px-4 py-2 text-[13px] font-medium text-gray-700 hover:bg-gray-50 disabled:cursor-not-allowed disabled:opacity-40"
            >
              {probing ? 'Probing…' : probeCurrent ? 'Probe again' : 'Probe'}
            </button>
            <button
              type="submit"
              disabled={!canSave}
              aria-busy={saving || undefined}
              className="rounded-md bg-gray-900 px-4 py-2 text-[13px] font-medium text-white hover:bg-gray-700 disabled:cursor-not-allowed disabled:opacity-40"
            >
              {saving ? 'Adding…' : 'Add'}
            </button>
          </div>
        </form>
      </div>
    </div>
  );
}

interface EditProviderModalProps {
  provider: ProviderDefinitionItem | null;
  onClose: () => void;
  onUpdated: () => Promise<void>;
}

function EditProviderModal({ provider, onClose, onUpdated }: EditProviderModalProps) {
  const toast = useAccountToast();
  const writes = useConfirmAction();
  // A new Base URL receives the provider's stored keys: the administrator confirms it.
  const password = useRef('');
  const withoutPassword = useConfirmsWithoutPassword();
  const spendSso = useSpendAdminSso();
  const [displayName, setDisplayName] = useState('');
  const [baseUrl, setBaseUrl] = useState('');
  const [apiKey, setApiKey] = useState('');
  const [probeModelId, setProbeModelId] = useState('');
  const [probing, setProbing] = useState(false);
  const [probeResult, setProbeResult] = useState<ProbeProviderDefinitionResponse | null>(null);
  const [verifiedSignature, setVerifiedSignature] = useState<string | null>(null);
  const [saveError, setSaveError] = useState<string | null>(null);
  const saving = writes.busy;

  useEffect(() => {
    setDisplayName(provider?.display_name ?? '');
    setBaseUrl(provider?.default_base_url ?? '');
    setApiKey('');
    setProbeModelId('');
    setProbeResult(null);
    setVerifiedSignature(null);
    setSaveError(null);
    password.current = '';
  }, [provider]);

  const resetProbe = () => {
    setProbeResult(null);
    setVerifiedSignature(null);
  };

  const signature = useMemo(
    () => JSON.stringify([baseUrl.trim(), apiKey.trim(), probeModelId.trim()]),
    [baseUrl, apiKey, probeModelId],
  );
  // A built-in provider's routes each set their own Base URL, edited in
  // Routing, so only its name is edited here.
  const customProvider = provider?.source === 'custom';
  const baseUrlChanged =
    customProvider && provider != null && baseUrl.trim() !== provider.default_base_url;
  const probeCurrent = probeResult != null && verifiedSignature === signature;
  const canProbe = baseUrlChanged && baseUrl.trim() && probeModelId.trim();

  if (!provider) return null;

  // The saved fields this edit changes; the key and probe model only verify a
  // new Base URL and are not stored, so they are not changes of their own.
  const changes = diffFields(
    { display_name: provider.display_name, default_base_url: provider.default_base_url },
    {
      display_name: displayName.trim(),
      default_base_url: customProvider ? baseUrl.trim() : provider.default_base_url,
    },
    [
      { key: 'display_name', label: 'Display name' },
      { key: 'default_base_url', label: 'Base URL' },
    ],
  );

  // A check against the upstream that stores nothing.
  const onProbe = async () => {
    if (!canProbe) return;
    const key = apiKey.trim();
    setProbing(true);
    resetProbe();
    try {
      const result = await probeProviderDefinition({
        default_base_url: baseUrl.trim(),
        api_key: key || null,
        probe_model_id: probeModelId.trim(),
      });
      setProbeResult(result);
      setVerifiedSignature(signature);
      setSaveError(null);
      toast.success('Provider probe succeeded');
    } catch (err) {
      toast.error(`Probe failed: ${withoutSecret(getErrorMessage(err), key)}`);
    } finally {
      setProbing(false);
    }
  };

  const onSubmit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (changes.length === 0 || probing || saving) return;
    if (!displayName.trim()) {
      setSaveError('Display name is required.');
      return;
    }
    if (customProvider && !baseUrl.trim()) {
      setSaveError('Base URL is required.');
      return;
    }
    if (baseUrlChanged && !probeCurrent) {
      setSaveError('Probe the new Base URL with a probe model before saving.');
      return;
    }
    const given = password.current;
    if (baseUrlChanged && !given && !withoutPassword) {
      setSaveError('Enter your password to change the Base URL.');
      return;
    }
    setSaveError(null);
    const payload: UpdateProviderDefinitionPayload = {
      display_name: displayName.trim(),
    };
    if (baseUrlChanged) {
      payload.default_base_url = baseUrl.trim();
      payload.api_key = apiKey.trim() || null;
      payload.probe_model_id = probeModelId.trim();
      // Sent with the change, so the gateway need not ask: '' when a code or a
      // fresh single sign-on confirms instead of the password.
      payload.password = withoutPassword ? '' : given;
    }
    const failure = await writes.perform({
      run: async () => {
        await spendSso(() => updateProviderDefinition(provider.provider, payload)).catch(
          (err: unknown) => {
            throw new Error(withoutSecret(getErrorMessage(err), payload.api_key ?? ''));
          },
        );
        password.current = '';
        toast.success('Provider updated');
        await onUpdated();
        onClose();
      },
    });
    setSaveError(failure);
  };

  return (
    <div className="fixed inset-0 !m-0 z-50 flex items-center justify-center bg-black/30 px-4">
      <div className="w-full max-w-2xl rounded-lg bg-white shadow-xl">
        <form
          onSubmit={(event) => void onSubmit(event)}
          aria-label={`Edit provider ${provider.display_name}`}
        >
          <div className="border-b border-gray-100 px-5 py-4">
            <h3 className="text-[16px] font-semibold text-gray-900">Edit provider</h3>
          </div>
          <div className="space-y-4 px-5 py-4">
            <div className="grid gap-3 sm:grid-cols-2">
              <div>
                <label
                  className="block text-[12px] font-medium text-gray-500"
                  htmlFor="edit-provider-name"
                >
                  Display name
                </label>
                <input
                  id="edit-provider-name"
                  value={displayName}
                  onChange={(event) => setDisplayName(event.target.value)}
                  disabled={saving}
                  className="mt-1 w-full rounded-lg border border-gray-200 bg-white px-3 py-2 text-[13px] focus:border-gray-400 focus:outline-none"
                  required
                />
              </div>
              <div>
                <label
                  className="block text-[12px] font-medium text-gray-500"
                  htmlFor="edit-provider-slug"
                >
                  Slug
                </label>
                <input
                  id="edit-provider-slug"
                  value={provider.provider}
                  disabled
                  className="mt-1 w-full rounded-lg border border-gray-200 bg-gray-50 px-3 py-2 font-mono text-[13px] text-gray-500"
                />
              </div>
            </div>

            <div>
              <label
                className="block text-[12px] font-medium text-gray-500"
                htmlFor="edit-provider-base-url"
              >
                Base URL
              </label>
              {customProvider ? (
                <input
                  id="edit-provider-base-url"
                  value={baseUrl}
                  onChange={(event) => {
                    setBaseUrl(event.target.value);
                    resetProbe();
                  }}
                  disabled={saving}
                  className="mt-1 w-full rounded-lg border border-gray-200 bg-white px-3 py-2 font-mono text-[13px] focus:border-gray-400 focus:outline-none"
                  required
                />
              ) : (
                <>
                  <input
                    id="edit-provider-base-url"
                    value={provider.default_base_url}
                    placeholder="Set by each route"
                    disabled
                    aria-describedby="edit-provider-base-url-help"
                    className="mt-1 w-full rounded-lg border border-gray-200 bg-gray-50 px-3 py-2 font-mono text-[13px] text-gray-500"
                  />
                  <p
                    id="edit-provider-base-url-help"
                    className="mt-1 text-[11px] leading-5 text-gray-500"
                  >
                    A built-in provider&apos;s routes each set their own Base URL. Change one on its
                    route in{' '}
                    <Link
                      href={ADMIN_ROUTING_PATH}
                      prefetch={false}
                      className="font-medium text-gray-600 underline hover:text-gray-900"
                    >
                      Routing
                    </Link>
                    .
                  </p>
                </>
              )}
            </div>

            {baseUrlChanged && (
              <div className="space-y-2">
                <div className="grid gap-3 sm:grid-cols-2">
                  <div>
                    <label
                      className="block text-[12px] font-medium text-gray-500"
                      htmlFor="edit-provider-api-key"
                    >
                      API key
                    </label>
                    <input
                      id="edit-provider-api-key"
                      type="password"
                      value={apiKey}
                      onChange={(event) => {
                        setApiKey(event.target.value);
                        resetProbe();
                      }}
                      disabled={saving}
                      autoComplete="off"
                      spellCheck={false}
                      className="mt-1 w-full rounded-lg border border-gray-200 bg-white px-3 py-2 font-mono text-[13px] focus:border-gray-400 focus:outline-none"
                    />
                  </div>
                  <div>
                    <label
                      className="block text-[12px] font-medium text-gray-500"
                      htmlFor="edit-probe-model-id"
                    >
                      Probe model ID
                    </label>
                    <input
                      id="edit-probe-model-id"
                      value={probeModelId}
                      onChange={(event) => {
                        setProbeModelId(event.target.value);
                        resetProbe();
                      }}
                      disabled={saving}
                      className="mt-1 w-full rounded-lg border border-gray-200 bg-white px-3 py-2 font-mono text-[13px] focus:border-gray-400 focus:outline-none"
                      required
                    />
                  </div>
                </div>
                <p className="text-[11px] leading-5 text-gray-500">
                  The new Base URL is probed with this model, and with this key if the server takes
                  one; neither is stored.
                </p>
                <div className="space-y-1">
                  <p className="text-[12px] text-gray-700">
                    Requests with the provider&apos;s stored API keys go to the new Base URL.
                    {withoutPassword ? null : ' Confirm the change with your password.'}
                  </p>
                  <ReauthPassword valueRef={password} label="Your password" />
                </div>
                <div className="flex justify-end">
                  <button
                    type="button"
                    onClick={onProbe}
                    disabled={probing || saving || !canProbe}
                    className="rounded-md border border-gray-200 bg-white px-4 py-2 text-[13px] font-medium text-gray-700 hover:bg-gray-50 disabled:cursor-not-allowed disabled:opacity-40"
                  >
                    {probing ? 'Probing…' : probeCurrent ? 'Probe again' : 'Probe'}
                  </button>
                </div>
              </div>
            )}

            {probeCurrent && probeResult && (
              <div className="rounded-lg border border-emerald-200 bg-emerald-50 px-3 py-2 text-[12px] text-emerald-800">
                <div className="font-medium">Probe successful</div>
                <div className="mt-1 grid gap-1 sm:grid-cols-2">
                  <span>First event TTFT: {formatMs(probeResult.first_event_ttft_ms)}</span>
                  <span>First content TTFT: {formatMs(probeResult.first_content_ttft_ms)}</span>
                </div>
                {probeResult.preview && (
                  <div className="mt-1 truncate text-emerald-700">{probeResult.preview}</div>
                )}
              </div>
            )}
          </div>
          <div className="px-5 pb-4">
            <EditBar
              target={provider.display_name}
              changeCount={changes.length}
              onCancel={() => {
                if (!saving && !probing) onClose();
              }}
              busy={saving}
              error={saveError}
              submit
            />
          </div>
        </form>
      </div>
    </div>
  );
}

/**
 * Which providers routing may use, shown in the registry beside each one. A
 * provider switched off is left out of routing for every model.
 */
export interface ProviderRouting {
  /** The live routing table's providers; null until it has loaded. */
  providers: RoutableProvider[] | null;
  /** A switch is in flight: every switch waits for it. */
  busy: boolean;
  onToggle: (provider: RoutableProvider) => void;
  /** Reads the routing table again. */
  reload: () => void;
}

interface ProviderOverviewTabProps {
  onManageKeys: (provider: string) => void;
  /** Adds the Routing column; without it the registry shows none. */
  routing?: ProviderRouting;
  /** A change reads the registry again: keys added or deleted below it change its counts. */
  refreshKey?: number;
  /**
   * A provider was added, edited or deleted: the keys below list providers and
   * the routing table their routes, so the page reads both again.
   */
  onRegistryChange?: () => void;
}

export function ProviderOverviewTab({
  onManageKeys,
  routing,
  refreshKey = 0,
  onRegistryChange,
}: ProviderOverviewTabProps) {
  const toast = useAccountToast();
  // The table needs ~980px plus the page gutters; narrower windows get cards.
  const narrow = useNarrow(1099);
  const confirmation = useConfirmAction();
  // Deleting a built-in provider rewrites the model catalog: the administrator confirms it.
  const deletePassword = useRef('');
  const withoutPassword = useConfirmsWithoutPassword();
  const spendSso = useSpendAdminSso();
  const [providers, setProviders] = useState<ProviderDefinitionItem[]>([]);
  const [loaded, setLoaded] = useState(false);
  const [loading, setLoading] = useState(false);
  const [addOpen, setAddOpen] = useState(false);
  const [connectOpen, setConnectOpen] = useState(false);
  const [editTarget, setEditTarget] = useState<ProviderDefinitionItem | null>(null);

  const providerSummary = useMemo(
    () =>
      providers.reduce(
        (summary, provider) => ({
          keys: summary.keys + provider.keys_count,
          models: summary.models + provider.models_count,
        }),
        { keys: 0, models: 0 },
      ),
    [providers],
  );

  const loadProviders = useCallback(async () => {
    setLoading(true);
    try {
      const resp = await listProviderDefinitions();
      setProviders(resp.providers);
      setLoaded(true);
    } catch (err) {
      toast.error(`Failed to load providers: ${getErrorMessage(err)}`);
    } finally {
      setLoading(false);
    }
  }, [toast]);

  useEffect(() => {
    void loadProviders();
  }, [loadProviders, refreshKey]);

  const registryChanged = useCallback(async () => {
    await loadProviders();
    onRegistryChange?.();
  }, [loadProviders, onRegistryChange]);

  const routingProviders = routing?.providers ?? null;
  const routable = useMemo(
    () => new Map((routingProviders ?? []).map((entry) => [entry.provider, entry])),
    [routingProviders],
  );
  // In the live routing table but not listed in the registry: still switched
  // here, so one switched off can always be found and switched back on.
  const routingOnly = useMemo(() => {
    if (!loaded || !routingProviders) return [];
    const registered = new Set(providers.map((provider) => provider.provider));
    return routingProviders.filter((entry) => !registered.has(entry.provider));
  }, [loaded, providers, routingProviders]);

  const requestDelete = (provider: ProviderDefinitionItem) => {
    const custom = provider.source === 'custom';
    deletePassword.current = '';
    confirmation.request({
      title: `Delete provider “${provider.display_name}”?`,
      confirmLabel: 'Delete provider',
      busyLabel: 'Deleting…',
      tone: 'danger',
      requireText: provider.provider,
      body: custom ? (
        <p>
          This removes the custom provider definition {provider.provider} and its stored provider
          keys ({formatCount(provider.keys_count, 'key')}). This cannot be undone.
        </p>
      ) : (
        <div className="space-y-2">
          <p>
            This removes the built-in provider {provider.provider} from the model catalog: its
            routes are deleted, models left without a route are removed, and its stored provider
            keys ({formatCount(provider.keys_count, 'key')}) are deleted. It stops serving
            immediately, and its catalog routes are not registered again after the next restart.
            This cannot be undone.
            {withoutPassword ? null : ' Confirm with your password.'}
          </p>
          <ReauthPassword valueRef={deletePassword} label="Your password" />
        </div>
      ),
      run: async () => {
        if (custom) {
          await deleteProviderDefinition(provider.provider);
        } else {
          const given = deletePassword.current;
          if (!given && !withoutPassword) {
            throw new Error('Enter your password to delete this provider.');
          }
          // An empty password: a code or a fresh single sign-on confirms instead.
          await spendSso(() =>
            deleteProviderDefinition(provider.provider, withoutPassword ? '' : given),
          );
          deletePassword.current = '';
        }
        toast.success('Provider deleted');
        await registryChanged();
      },
    });
  };

  return (
    <div className="space-y-4">
      <div className="flex flex-col gap-3 sm:flex-row sm:items-end sm:justify-between">
        <div>
          <h2 className="text-[14px] font-semibold text-gray-900">Provider registry</h2>
          <p className="mt-1 text-[12px] text-gray-500">
            Upstream providers available to keys and routing.
          </p>
          {routing && (
            <p className="mt-1 max-w-2xl text-[12px] text-gray-500">
              Switching a provider off under Routing leaves it out of routing for every model.
              Requests fall back to the model&apos;s remaining providers; a model with no other
              route fails until it is switched back on.
            </p>
          )}
          {providers.length > 0 && (
            <div className="mt-3 flex flex-wrap gap-2">
              <span className="rounded-full border border-gray-200 bg-white px-2.5 py-1 text-[12px] font-medium tabular-nums text-gray-600">
                {formatCount(providers.length, 'provider')}
              </span>
              <span className="rounded-full border border-gray-200 bg-white px-2.5 py-1 text-[12px] font-medium tabular-nums text-gray-600">
                {formatCount(providerSummary.keys, 'key')}
              </span>
              <span className="rounded-full border border-gray-200 bg-white px-2.5 py-1 text-[12px] font-medium tabular-nums text-gray-600">
                {formatCount(providerSummary.models, 'model')}
              </span>
            </div>
          )}
        </div>
        <div className="flex items-center gap-2">
          {loading && providers.length > 0 && (
            <span className="h-4 w-4 animate-spin rounded-full border-2 border-gray-200 border-t-gray-900" />
          )}
          <button
            type="button"
            onClick={() => {
              void loadProviders();
              routing?.reload();
            }}
            disabled={loading}
            className={`${BUTTON_SECONDARY} whitespace-nowrap`}
          >
            Refresh
          </button>
          <button
            type="button"
            onClick={() => setConnectOpen(true)}
            className={`${BUTTON_SECONDARY} whitespace-nowrap`}
          >
            Connect GPU server
          </button>
          <button
            type="button"
            onClick={() => setAddOpen(true)}
            className={`${BUTTON_PRIMARY} whitespace-nowrap`}
          >
            Add provider
          </button>
        </div>
      </div>

      {loading && providers.length === 0 ? (
        <div className="flex justify-center py-24">
          <span className="h-5 w-5 animate-spin rounded-full border-2 border-gray-200 border-t-gray-900" />
        </div>
      ) : providers.length === 0 ? (
        <div className="py-24 text-center">
          <p className="text-[13px] text-gray-500">No provider data.</p>
        </div>
      ) : narrow ? (
        <ul className="divide-y divide-gray-100 overflow-hidden rounded-lg border border-gray-200 bg-white shadow-sm">
          {providers.map((provider) => {
            const custom = provider.source === 'custom';
            const hasLinkedModels = provider.models_count > 0;
            const deleteReasonId = `provider-delete-reason-m-${provider.provider}`;
            const route = routable.get(provider.provider);
            return (
              <li
                key={provider.provider}
                className={`space-y-2 p-4 text-[13px] ${
                  route?.disabled ? 'bg-gray-50' : 'bg-white'
                }`}
              >
                <div className="flex items-start justify-between gap-3">
                  <div className="min-w-0">
                    <p className="font-medium text-gray-900">{provider.display_name}</p>
                    <p className="mt-1 truncate font-mono text-[12px] text-gray-500">
                      {provider.provider}
                    </p>
                  </div>
                  {routing && (
                    <RoutingCell
                      entry={route}
                      loaded={routing.providers !== null}
                      busy={routing.busy}
                      onToggle={routing.onToggle}
                    />
                  )}
                </div>
                <div className="min-w-0">
                  <p
                    className="truncate font-mono text-[12px] text-gray-700"
                    title={provider.default_base_url || undefined}
                  >
                    {formatBaseUrl(provider.default_base_url)}
                  </p>
                  <p className="mt-1 text-[11px] text-gray-500">
                    {provider.adapter_kind === 'openai_compat'
                      ? 'OpenAI-compatible'
                      : provider.adapter_kind}
                  </p>
                </div>
                <ProviderUsageCell
                  keys={provider.keys_count}
                  models={provider.models_count}
                  keyless={provider.serves_without_key}
                />
                <div className="flex flex-wrap justify-end gap-2 border-t border-gray-100 pt-2">
                  <button
                    type="button"
                    onClick={() => onManageKeys(provider.provider)}
                    className="rounded-md px-2.5 py-1.5 text-[12px] font-medium text-gray-700 hover:bg-gray-100"
                  >
                    Manage keys
                  </button>
                  <button
                    type="button"
                    onClick={() => setEditTarget(provider)}
                    aria-label={`Edit ${provider.display_name}`}
                    className="rounded-md px-2.5 py-1.5 text-[12px] font-medium text-gray-700 hover:bg-gray-100"
                  >
                    Edit
                  </button>
                  <button
                    type="button"
                    disabled={custom && hasLinkedModels}
                    aria-describedby={custom && hasLinkedModels ? deleteReasonId : undefined}
                    onClick={() => requestDelete(provider)}
                    aria-label={`Delete ${provider.display_name}`}
                    className="rounded-md px-2.5 py-1.5 text-[12px] font-medium text-red-600 hover:bg-red-50 disabled:cursor-not-allowed disabled:text-gray-500 disabled:hover:bg-transparent"
                  >
                    Delete
                  </button>
                </div>
                {custom && hasLinkedModels && (
                  <p id={deleteReasonId} className="text-[11px] text-gray-500">
                    Remove linked model routes before deleting.
                  </p>
                )}
              </li>
            );
          })}
        </ul>
      ) : (
        <div className="overflow-hidden rounded-lg border border-gray-200 bg-white shadow-sm">
          <div className="overflow-x-auto">
            <table className={`w-full text-[13px] ${routing ? 'min-w-[980px]' : 'min-w-[840px]'}`}>
              <thead className="border-b border-gray-100 bg-gray-50/80 text-left text-[11px] uppercase tracking-wide text-gray-500">
                <tr>
                  <th className="px-4 py-2.5">Provider</th>
                  <th className="px-4 py-2.5">Endpoint</th>
                  <th className="px-4 py-2.5 text-right">Resources</th>
                  {routing && <th className="px-4 py-2.5 text-right">Routing</th>}
                  <th className="px-4 py-2.5 text-right">Actions</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-gray-100">
                {providers.map((provider) => {
                  const custom = provider.source === 'custom';
                  const hasLinkedModels = provider.models_count > 0;
                  const deleteReasonId = `provider-delete-reason-${provider.provider}`;
                  const route = routable.get(provider.provider);
                  return (
                    <tr
                      key={provider.provider}
                      className={`transition-colors hover:bg-gray-50/70 ${
                        route?.disabled ? 'bg-gray-50' : ''
                      }`}
                    >
                      <td className="px-4 py-3.5">
                        <div className="font-medium text-gray-900">{provider.display_name}</div>
                        <div className="mt-1 font-mono text-[12px] text-gray-500">
                          {provider.provider}
                        </div>
                      </td>
                      <td className="px-4 py-3.5">
                        <div
                          className="max-w-[360px] truncate font-mono text-[12px] text-gray-700"
                          title={provider.default_base_url || undefined}
                        >
                          {formatBaseUrl(provider.default_base_url)}
                        </div>
                        <div className="mt-1 text-[11px] text-gray-500">
                          {provider.adapter_kind === 'openai_compat'
                            ? 'OpenAI-compatible'
                            : provider.adapter_kind}
                        </div>
                      </td>
                      <td className="px-4 py-3.5">
                        <ProviderUsageCell
                          keys={provider.keys_count}
                          models={provider.models_count}
                          keyless={provider.serves_without_key}
                        />
                      </td>
                      {routing && (
                        <td className="px-4 py-3.5">
                          <RoutingCell
                            entry={route}
                            loaded={routing.providers !== null}
                            busy={routing.busy}
                            onToggle={routing.onToggle}
                          />
                        </td>
                      )}
                      <td className="px-4 py-3.5 text-right">
                        <div className="flex justify-end gap-2">
                          <button
                            type="button"
                            onClick={() => onManageKeys(provider.provider)}
                            className="rounded-md px-2.5 py-1.5 text-[12px] font-medium text-gray-700 hover:bg-gray-100"
                          >
                            Manage keys
                          </button>
                          <button
                            type="button"
                            onClick={() => setEditTarget(provider)}
                            aria-label={`Edit ${provider.display_name}`}
                            className="rounded-md px-2.5 py-1.5 text-[12px] font-medium text-gray-700 hover:bg-gray-100"
                          >
                            Edit
                          </button>
                          <button
                            type="button"
                            disabled={custom && hasLinkedModels}
                            aria-describedby={
                              custom && hasLinkedModels ? deleteReasonId : undefined
                            }
                            onClick={() => requestDelete(provider)}
                            aria-label={`Delete ${provider.display_name}`}
                            className="rounded-md px-2.5 py-1.5 text-[12px] font-medium text-red-600 hover:bg-red-50 disabled:cursor-not-allowed disabled:text-gray-500 disabled:hover:bg-transparent"
                          >
                            Delete
                          </button>
                        </div>
                        {custom && hasLinkedModels && (
                          <p id={deleteReasonId} className="mt-1 text-[11px] text-gray-500">
                            Remove linked model routes before deleting.
                          </p>
                        )}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </div>
      )}

      {routing && routingOnly.length > 0 && (
        <div className="overflow-hidden rounded-lg border border-gray-200 bg-white shadow-sm">
          <div className="border-b border-gray-100 bg-gray-50/80 px-4 py-2.5">
            <h3 className="text-[13px] font-medium text-gray-900">
              In routing, not in the registry
            </h3>
            <p className="mt-0.5 text-[12px] text-gray-500">
              Providers the live routing table knows that the registry does not list, such as one
              switched off and since removed.
            </p>
          </div>
          <ul className="divide-y divide-gray-100">
            {routingOnly.map((entry) => (
              <li
                key={entry.provider}
                className="flex items-center justify-between gap-3 px-4 py-2.5 text-[13px]"
              >
                <div className="min-w-0">
                  <span className="font-medium text-gray-900">{entry.display_name}</span>
                  {entry.display_name !== entry.provider && (
                    <span className="ml-2 font-mono text-[12px] text-gray-500">
                      {entry.provider}
                    </span>
                  )}
                </div>
                <RoutingCell entry={entry} loaded busy={routing.busy} onToggle={routing.onToggle} />
              </li>
            ))}
          </ul>
        </div>
      )}

      <AddProviderModal
        open={addOpen}
        onClose={() => setAddOpen(false)}
        onCreated={registryChanged}
      />
      <ConnectGpuServerModal
        open={connectOpen}
        // So it can refuse a slug or Base URL that a listed provider already has.
        providers={providers}
        onClose={() => setConnectOpen(false)}
        // The server's provider is in the registry and its models are routes:
        // the page reads routing again with the registry, as for Add provider.
        onConnected={registryChanged}
      />
      <EditProviderModal
        provider={editTarget}
        onClose={() => setEditTarget(null)}
        onUpdated={registryChanged}
      />
      {confirmation.dialog}
    </div>
  );
}
