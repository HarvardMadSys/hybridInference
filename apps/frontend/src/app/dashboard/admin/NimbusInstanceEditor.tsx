'use client';

import { useState, type FormEvent } from 'react';
import { useQuery } from '@tanstack/react-query';
import { listProviderKeys } from '@/lib/api/admin';
import { AdminNotice } from '@/components/features/admin/AdminPrimitives';
import {
  BUTTON_PRIMARY,
  BUTTON_SECONDARY,
  FIELD_HINT,
  FORM_LABEL,
  PANEL_HEADING,
  SECTION,
  TEXT_FIELD,
} from '@/components/features/admin/adminStyles';
import { isJsonObject, parseDocument } from '@/components/features/configuration/documentFields';
import { Select } from '@/components/ui/Select';
import { Switch } from '@/components/ui/Switch';
import type {
  NimbusEngine,
  NimbusEngineInput,
  NimbusInstance,
  NimbusPolicy,
  NimbusSlo,
} from '@/lib/api/nimbus';
import { useLeaveGuard } from './useLeaveGuard';

const SLO_FIELDS = [
  ['ttft_fixed_ms', 'TTFT fixed (ms)', 0, 'any'],
  ['ttft_per_token_ms', 'TTFT per token (ms)', 0, 'any'],
  ['ttft_threshold_tokens', 'TTFT threshold (tokens)', 0, 1],
  ['tpot_ms', 'TPOT (ms)', 0, 'any'],
  ['output_allowance_tokens', 'Output allowance (tokens)', 1, 1],
] as const;

// Preview the calibrated dimensions. The gateway validates the complete profile with Nimbus.
function profilePreview(text: string) {
  const profile = parseDocument(text);
  if (!profile) return null;
  const { name, workload, context_tokens, kv_capacity_tokens, step, provider, slo } = profile;
  if (
    typeof name !== 'string' ||
    !name.trim() ||
    typeof workload !== 'string' ||
    typeof context_tokens !== 'number' ||
    !Number.isInteger(context_tokens) ||
    context_tokens <= 0 ||
    typeof kv_capacity_tokens !== 'number' ||
    !Number.isInteger(kv_capacity_tokens) ||
    kv_capacity_tokens <= 0 ||
    !isJsonObject(step) ||
    !isJsonObject(provider) ||
    !isJsonObject(slo)
  )
    return null;
  return { name, context_tokens, kv_capacity_tokens, slo };
}

export function NimbusInstanceEditor({
  instance,
  engine,
  runtimeDir,
  kvEndpointRequired,
  busy,
  error,
  onSave,
  onCancel,
}: {
  instance?: NimbusInstance;
  engine?: NimbusEngine;
  runtimeDir: string;
  kvEndpointRequired: boolean;
  busy: boolean;
  error: string | null;
  onSave: (engine: NimbusEngineInput) => void;
  onCancel: () => void;
}) {
  const [managed, setManaged] = useState(!engine || !!instance);
  const [engineUrl, setEngineUrl] = useState(instance?.engine_url ?? engine?.base_url ?? '');
  const [providerModel, setProviderModel] = useState(engine?.provider_model_id);
  const [enabled, setEnabled] = useState(instance?.enabled ?? false);
  const [policy, setPolicy] = useState<NimbusPolicy>(instance?.policy ?? 'certified_commit');
  const [text, setText] = useState(instance?.base_profile_json ?? '');
  const [dirty, setDirty] = useState(false);
  const [reading, setReading] = useState(false);
  const [problem, setProblem] = useState('');
  useLeaveGuard(dirty ? 1 : 0);
  const profile = profilePreview(text);
  const editing = !!instance || !!engine;
  const catalog = !!instance && !engine;
  const [apiKeyId, setApiKeyId] = useState(engine?.api_key_id ?? '');
  const keys = useQuery({
    queryKey: ['admin', 'providerKeys', 'sglang'],
    queryFn: () => listProviderKeys('sglang'),
    enabled: !catalog,
    retry: false,
  });
  const keyOptions = (keys.data?.keys ?? []).flatMap((key) =>
    key.id
      ? [{ value: key.id, label: [key.label, key.key_prefix].filter(Boolean).join(' · ') }]
      : [],
  );

  async function upload(file: File) {
    setProblem('');
    setReading(true);
    try {
      if (file.size > 1_000_000) {
        setProblem('Choose a profile of at most 1 MB.');
        return;
      }
      setText(await file.text());
    } catch {
      setProblem('Could not read that file. Try pasting the profile instead.');
    } finally {
      setReading(false);
    }
  }

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy || reading || (managed && !profile)) return;
    const form = new FormData(event.currentTarget);
    const field = (key: string) => String(form.get(key) ?? '').trim();
    const socket = field('lease_socket');
    if (!managed && (!socket.startsWith('/') || socket.startsWith(`${runtimeDir}/`))) {
      setProblem('Use an absolute socket path outside the managed runtime directory.');
      return;
    }
    const origin = field('engine_url').replace(/\/+$/, '').replace(/\/v1$/, '');
    const input: NimbusEngineInput = {
      route_id: engine?.route_id,
      instance_id: engine?.instance_id,
      base_url: engine?.base_url ?? `${origin}/v1`,
      provider_model_id: field('provider_model_id'),
      api_key_id: apiKeyId || null,
      admission_lease_socket: managed ? null : socket,
      weight: 1,
      disabled: engine?.disabled ?? false,
    };
    if (!managed) {
      onSave(input);
      return;
    }
    const slo: Partial<NimbusSlo> = {};
    for (const [key] of SLO_FIELDS) {
      if (field(key)) slo[key] = Number(field(key));
    }
    if (slo.tpot_ms === 0) {
      setProblem('TPOT must be positive.');
      return;
    }
    setProblem('');
    onSave({
      ...input,
      spec: {
        enabled,
        label: field('label'),
        policy,
        engine_url: origin,
        kv_events_endpoint: field('kv_events_endpoint') || null,
        base_profile_json: text,
        slo_override: Object.keys(slo).length ? slo : null,
      },
    });
  }

  return (
    <form
      className={SECTION}
      onSubmit={submit}
      onChange={() => {
        setDirty(true);
        setProblem('');
      }}
      autoComplete="off"
    >
      <fieldset disabled={busy || reading} className="min-w-0 space-y-4">
        <legend className={PANEL_HEADING}>
          {editing ? 'Edit local engine' : 'New local engine'}
        </legend>
        {!editing && (
          <div className="flex flex-wrap gap-x-5 gap-y-1 text-[13px]">
            {(['Managed process', 'External socket'] as const).map((mode) => (
              <label key={mode} className="flex items-center gap-2">
                <input
                  type="radio"
                  name="mode"
                  className="accent-gray-900"
                  checked={managed === (mode === 'Managed process')}
                  onChange={() => setManaged(mode === 'Managed process')}
                />
                {mode}
              </label>
            ))}
          </div>
        )}
        <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
          <div>
            <label className={FORM_LABEL} htmlFor="nimbus-engine_url">
              SGLang Engine URL
            </label>
            <input
              id="nimbus-engine_url"
              aria-describedby="nimbus-engine_url-hint"
              className={TEXT_FIELD}
              type="url"
              name="engine_url"
              readOnly={editing}
              value={engineUrl}
              onChange={(event) => setEngineUrl(event.target.value)}
              required
              pattern="https?://.+"
              placeholder="http://gpu-1:30000"
            />
            <span id="nimbus-engine_url-hint" className={FIELD_HINT}>
              {editing
                ? 'To switch hosts, remove this engine and add a new one.'
                : 'Use an address reachable from the gateway and manager.'}
              {/^https?:\/\/(?:localhost|127(?:\.\d+){3}|\[::1\])(?=[:/]|$)/i.test(
                engineUrl.trim(),
              ) &&
                ' In Docker, this address points to the container itself. For SGLang on the host, use host.docker.internal and a port reachable from Docker.'}
            </span>
          </div>
          {!catalog && (
            <>
              <label className={FORM_LABEL}>
                Provider model ID
                <input
                  className={TEXT_FIELD}
                  name="provider_model_id"
                  maxLength={512}
                  value={providerModel ?? (managed ? profile?.name : '') ?? ''}
                  onChange={(event) => setProviderModel(event.target.value)}
                  required
                  placeholder={managed ? 'From profile' : 'Model served by SGLang'}
                />
              </label>
              <div>
                <label className={FORM_LABEL} htmlFor="nimbus-key">
                  API key
                </label>
                <Select
                  id="nimbus-key"
                  value={apiKeyId}
                  onValueChange={(id) => {
                    setApiKeyId(id);
                    setDirty(true);
                  }}
                  disabled={busy || reading || keys.isPending}
                  options={[
                    { value: '', label: 'No key' },
                    ...keyOptions,
                    ...(apiKeyId && !keyOptions.some((option) => option.value === apiKeyId)
                      ? [{ value: apiKeyId, label: 'Current key' }]
                      : []),
                  ]}
                  className="w-full"
                />
                {keys.isError && (
                  <p className={FIELD_HINT}>
                    Could not load SGLang keys. The current selection is preserved.
                  </p>
                )}
              </div>
            </>
          )}
          {!managed ? (
            <label className={FORM_LABEL}>
              Lease socket
              <input
                className={TEXT_FIELD}
                name="lease_socket"
                readOnly={editing}
                defaultValue={engine?.admission_lease_socket}
                required
                placeholder="/var/run/external.sock"
              />
            </label>
          ) : (
            <>
              <label className={FORM_LABEL}>
                Engine name
                <input
                  className={TEXT_FIELD}
                  name="label"
                  maxLength={200}
                  defaultValue={instance?.label}
                  placeholder="Optional, e.g. Harvard H100"
                />
              </label>
              <div>
                <label className={FORM_LABEL} htmlFor="nimbus-policy">
                  Policy
                </label>
                <Select<NimbusPolicy>
                  id="nimbus-policy"
                  value={policy}
                  disabled={busy || reading}
                  onValueChange={(value) => {
                    setPolicy(value);
                    setDirty(true);
                  }}
                  options={(['certified_commit', 'eager', 'lazy'] as const).map((value) => ({
                    value,
                    label: value,
                  }))}
                  className="w-full"
                />
              </div>
              <div>
                <label className={FORM_LABEL} htmlFor="nimbus-kv_events_endpoint">
                  ZMQ KV Events Endpoint
                </label>
                <input
                  id="nimbus-kv_events_endpoint"
                  aria-describedby="nimbus-kv_events_endpoint-hint"
                  className={TEXT_FIELD}
                  type="url"
                  name="kv_events_endpoint"
                  required={kvEndpointRequired}
                  defaultValue={instance?.kv_events_endpoint ?? ''}
                  pattern="tcp://.+:[0-9]+/?"
                  placeholder="tcp://gpu-1:5557"
                />
                <span id="nimbus-kv_events_endpoint-hint" className={FIELD_HINT}>
                  {kvEndpointRequired
                    ? 'A public TCP endpoint is required because private networks are disabled.'
                    : 'Defaults to the engine host on port 5557. Enter tcp://host:port for a different port or tunnel.'}
                </span>
              </div>
              <label className="flex items-center gap-2 text-[12px] font-medium text-gray-700">
                <Switch
                  checked={enabled}
                  onCheckedChange={(value) => {
                    setEnabled(value);
                    setDirty(true);
                  }}
                />
                Enabled
              </label>
            </>
          )}
        </div>
        {managed && (
          <>
            <div>
              <div className="mb-1 flex flex-wrap items-center justify-between gap-1">
                <label className={FORM_LABEL} htmlFor="nimbus-profile">
                  Calibrated Profile JSON
                </label>
                <input
                  type="file"
                  accept=".json,application/json"
                  className="max-w-full text-[12px] text-gray-600"
                  aria-label="Upload calibrated profile"
                  onChange={(event) => {
                    const file = event.target.files?.[0];
                    if (file) void upload(file);
                    event.target.value = '';
                  }}
                />
              </div>
              <textarea
                id="nimbus-profile"
                required
                spellCheck={false}
                rows={5}
                aria-invalid={!!text && !profile}
                className={`${TEXT_FIELD} font-mono`}
                value={text}
                onChange={(event) => setText(event.target.value)}
              />
              {profile ? (
                <p className={FIELD_HINT}>
                  {profile.name} · Context {profile.context_tokens} tokens · KV capacity{' '}
                  {profile.kv_capacity_tokens} tokens
                </p>
              ) : text ? (
                <p role="alert" className="mt-1 text-[12px] text-red-600">
                  Provide valid Nimbus profile JSON with model, context, KV capacity, workload,
                  step, provider and SLO fields.
                </p>
              ) : null}
            </div>
            <div>
              <h4 className={PANEL_HEADING}>SLO overrides</h4>
              <p className={FIELD_HINT}>
                Leave a field blank to inherit its value from the profile.
              </p>
              <div className="mt-2 grid gap-2 sm:grid-cols-2 lg:grid-cols-5">
                {SLO_FIELDS.map(([key, label, min, step]) => (
                  <label className={FORM_LABEL} key={key}>
                    {label}
                    <input
                      type="number"
                      name={key}
                      step={step}
                      min={min}
                      className={TEXT_FIELD}
                      defaultValue={instance?.slo_override?.[key]}
                      placeholder={String(profile?.slo[key] ?? '')}
                    />
                  </label>
                ))}
              </div>
            </div>
          </>
        )}
        {problem || error ? <AdminNotice role="alert">{problem || error}</AdminNotice> : null}
        <div className="flex gap-2">
          <button
            type="submit"
            className={BUTTON_PRIMARY}
            disabled={(managed && !profile) || !!problem}
          >
            {editing ? 'Save changes' : 'Add engine'}
          </button>
          <button type="button" className={BUTTON_SECONDARY} onClick={onCancel}>
            Cancel
          </button>
        </div>
      </fieldset>
    </form>
  );
}
