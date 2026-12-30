'use client';

import { FIELD_HINT, FORM_LABEL, TEXT_FIELD } from '@/components/features/admin/adminStyles';
import { Select } from '@/components/ui/Select';
import type { NimbusInstances, NimbusModelInput, RemoteStrategy } from '@/lib/api/nimbus';

export function remoteDraft(version: NimbusInstances) {
  const { remote_strategy, cloud_ttft, cloud_max_input_tokens } = version.model;
  return {
    version,
    remote: remote_strategy,
    fixed: String(cloud_ttft?.fixed_ms ?? ''),
    perToken: String(cloud_ttft?.per_input_token_ms ?? ''),
    limit: String(cloud_max_input_tokens ?? ''),
  };
}

export type RemoteDraft = ReturnType<typeof remoteDraft>;

export function readNimbusPolicy({
  version,
  remote,
  fixed,
  perToken,
  limit,
}: RemoteDraft): NimbusModelInput {
  const valid = (value: string) =>
    value.trim() !== '' && Number.isFinite(Number(value)) && Number(value) >= 0;
  if (!valid(fixed) || !valid(perToken))
    throw new Error('Enter both Cloud TTFT values as non-negative numbers before enabling Nimbus.');
  if (limit && (!Number.isSafeInteger(Number(limit)) || Number(limit) <= 0))
    throw new Error('Cloud max input tokens must be a positive integer or blank.');
  return {
    strategy: 'nimbus',
    engines: version.model.engines,
    remote_strategy: remote,
    cloud_ttft: { fixed_ms: Number(fixed), per_input_token_ms: Number(perToken) },
    cloud_max_input_tokens: limit ? Number(limit) : null,
  };
}

export function NimbusRemoteSettings({
  value,
  onChange,
  disabled,
}: {
  value: RemoteDraft;
  onChange: (draft: RemoteDraft) => void;
  disabled: boolean;
}) {
  return (
    <fieldset className="border-b border-gray-100 px-4 py-3" disabled={disabled}>
      <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
        <div>
          <label className={FORM_LABEL} htmlFor="nimbus-remote">
            Remote router
          </label>
          <Select<RemoteStrategy>
            id="nimbus-remote"
            disabled={disabled}
            value={value.remote}
            onValueChange={(remote) => onChange({ ...value, remote })}
            options={[
              { value: 'fixed', label: 'Fixed' },
              { value: 'routewise', label: 'RouteWise' },
            ]}
            className="w-full"
          />
        </div>
        <label className={FORM_LABEL}>
          Cloud TTFT fixed (ms)
          <input
            className={TEXT_FIELD}
            type="number"
            min={0}
            step="any"
            placeholder="250"
            required
            value={value.fixed}
            onChange={(event) => onChange({ ...value, fixed: event.target.value })}
          />
        </label>
        <label className={FORM_LABEL}>
          Cloud TTFT per input token (ms)
          <input
            className={TEXT_FIELD}
            type="number"
            min={0}
            step="any"
            placeholder="0.04"
            required
            value={value.perToken}
            onChange={(event) => onChange({ ...value, perToken: event.target.value })}
          />
        </label>
        <label className={FORM_LABEL}>
          Cloud max input tokens
          <input
            className={TEXT_FIELD}
            // A number field reads a typo as empty, which is no limit.
            type="text"
            inputMode="numeric"
            placeholder="No limit"
            value={value.limit}
            onChange={(event) => onChange({ ...value, limit: event.target.value })}
          />
        </label>
      </div>
      <p className={FIELD_HINT}>
        Nimbus estimates time to first token using the fixed delay plus the delay per input token.
        Save the routing policy to apply these settings.
      </p>
    </fieldset>
  );
}
