'use client';

import { useState, type FormEvent } from 'react';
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
import type { NimbusInstance, NimbusPolicy, NimbusSlo, NimbusSpec } from '@/lib/api/nimbus';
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
  kvEndpointRequired,
  busy,
  error,
  onSave,
  onCancel,
}: {
  instance?: NimbusInstance;
  kvEndpointRequired: boolean;
  busy: boolean;
  error: string | null;
  onSave: (id: string, spec: NimbusSpec) => void;
  onCancel: () => void;
}) {
  const [enabled, setEnabled] = useState(instance?.enabled ?? false);
  const [policy, setPolicy] = useState<NimbusPolicy>(instance?.policy ?? 'certified_commit');
  const [text, setText] = useState(instance?.base_profile_json ?? '');
  const [dirty, setDirty] = useState(false);
  const [reading, setReading] = useState(false);
  const [problem, setProblem] = useState('');
  useLeaveGuard(dirty ? 1 : 0);
  const profile = profilePreview(text);
  const linked = !!instance?.models.length;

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
    if (busy || reading || !profile) return;
    const form = new FormData(event.currentTarget);
    const field = (key: string) => String(form.get(key) ?? '').trim();
    const slo: Partial<NimbusSlo> = {};
    for (const [key] of SLO_FIELDS) {
      if (field(key)) slo[key] = Number(field(key));
    }
    if (slo.tpot_ms === 0) {
      setProblem('TPOT must be positive.');
      return;
    }
    setProblem('');
    onSave(field('instance_id'), {
      enabled,
      label: field('label'),
      policy,
      engine_url: field('engine_url'),
      kv_events_endpoint: field('kv_events_endpoint') || null,
      base_profile_json: text,
      slo_override: Object.keys(slo).length ? slo : null,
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
        <legend className={PANEL_HEADING}>{instance ? 'Edit instance' : 'New instance'}</legend>
        <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
          <label className={FORM_LABEL}>
            Instance ID
            <input
              className={TEXT_FIELD}
              name="instance_id"
              defaultValue={instance?.instance_id}
              readOnly={!!instance}
              required
              maxLength={32}
              pattern="[a-zA-Z0-9][a-zA-Z0-9_\-]{0,31}"
              placeholder="gpu-1"
            />
          </label>
          <label className={FORM_LABEL}>
            Label
            <input
              className={TEXT_FIELD}
              name="label"
              maxLength={200}
              defaultValue={instance?.label}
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
            <label className={FORM_LABEL} htmlFor="nimbus-engine_url">
              SGLang Engine URL
            </label>
            <input
              id="nimbus-engine_url"
              aria-describedby="nimbus-engine_url-hint"
              className={TEXT_FIELD}
              type="url"
              name="engine_url"
              readOnly={linked}
              defaultValue={instance?.engine_url}
              required
              pattern="https?://.+"
              placeholder="http://gpu-1:30000"
            />
            <span id="nimbus-engine_url-hint" className={FIELD_HINT}>
              {linked
                ? 'Unlink all routes before changing this URL. To switch engines, choose another instance in the model catalog.'
                : 'Use an HTTP or HTTPS address reachable from the gateway and manager.'}
            </span>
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
        </div>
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
              Provide valid Nimbus profile JSON with model, context, KV capacity, workload, step,
              provider and SLO fields.
            </p>
          ) : null}
        </div>
        <div>
          <h4 className={PANEL_HEADING}>SLO overrides</h4>
          <p className={FIELD_HINT}>Leave a field blank to inherit its value from the profile.</p>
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
        {problem || error ? <AdminNotice role="alert">{problem || error}</AdminNotice> : null}
        <div className="flex gap-2">
          <button type="submit" className={BUTTON_PRIMARY} disabled={!profile || !!problem}>
            {instance ? 'Save changes' : 'Create instance'}
          </button>
          <button type="button" className={BUTTON_SECONDARY} onClick={onCancel}>
            Cancel
          </button>
        </div>
      </fieldset>
    </form>
  );
}
