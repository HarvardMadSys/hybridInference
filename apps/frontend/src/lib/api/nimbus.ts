import { config } from '@/config/env';
import type { DecisionsRange } from './admin';
import { fetchWithAuth, jsonOrThrow } from './client';

export type NimbusPolicy = 'certified_commit' | 'eager' | 'lazy';
export type NimbusAction = 'start' | 'stop' | 'restart';

export interface NimbusSlo {
  ttft_fixed_ms: number;
  ttft_per_token_ms: number;
  ttft_threshold_tokens: number;
  tpot_ms: number;
  output_allowance_tokens: number;
}

export interface NimbusSpec {
  enabled: boolean;
  label: string;
  engine_url: string;
  kv_events_endpoint: string | null;
  policy: NimbusPolicy;
  base_profile_json: string;
  slo_override: Partial<NimbusSlo> | null;
}

export interface NimbusInstance extends NimbusSpec {
  instance_id: string;
  lease_socket: string;
  models: string[];
  state: 'running' | 'stopped' | 'draining' | 'starting' | 'backoff' | 'unknown';
  pid: number | null;
  uptime_sec: number | null;
  restart_count: number;
  draining_requests: number | null;
  error_code: string | null;
  error_summary: string | null;
  router_state: {
    policy?: NimbusPolicy;
    leases?: number | null;
    in_flight?: number | null;
    residents?: number | null;
    waiting?: number | null;
    kv_in_use?: number;
    kv_capacity?: number;
    cache_mirror?: { kind?: string; subscribed?: boolean };
    engine_sync?: { enabled?: boolean; last_poll_ok?: boolean | null; load_apart?: number };
  } | null;
}

export interface NimbusVersion {
  epoch: string;
  revision: number;
}

export type RemoteStrategy = 'fixed' | 'routewise';
export interface NimbusEngine {
  route_id: string;
  instance_id: string | null;
  base_url: string;
  admission_lease_socket: string;
  provider_model_id: string;
  api_key_id: string | null;
  weight: number;
  disabled: boolean;
}

export interface NimbusEngineInput extends Omit<
  NimbusEngine,
  'route_id' | 'instance_id' | 'admission_lease_socket'
> {
  route_id?: string;
  instance_id?: string | null;
  admission_lease_socket: string | null;
  spec?: NimbusSpec;
}

export interface NimbusModel {
  active: boolean;
  remote_strategy: RemoteStrategy;
  cloud_ttft: { fixed_ms: number; per_input_token_ms: number } | null;
  cloud_max_input_tokens: number | null;
  engines: NimbusEngine[];
}

export interface NimbusModelInput extends Omit<NimbusModel, 'engines' | 'active'> {
  strategy: RemoteStrategy | 'nimbus';
  expected_strategy?: RemoteStrategy | 'nimbus';
  engines: NimbusEngineInput[];
}

export interface NimbusInstances extends NimbusVersion {
  strategy?: RemoteStrategy | 'nimbus';
  model: NimbusModel;
  manager_reachable: boolean;
  manager_applied: boolean;
  runtime_dir: string;
  kv_endpoint_required: boolean;
  instances: NimbusInstance[];
  external_sockets: { path: string; models: string[] }[];
}

export interface NimbusDecisions {
  model_id: string;
  range: DecisionsRange;
  bucket_seconds: number;
  local: number;
  remote: number;
  buckets: { bucket_start: string; local: number; remote: number }[];
}

export async function getNimbusDecisions(modelId: string, range: DecisionsRange) {
  const params = new URLSearchParams({ model_id: modelId, range });
  return jsonOrThrow<NimbusDecisions>(
    await fetchWithAuth(config.apiBase, `/admin/nimbus/decisions?${params}`),
  );
}

const INSTANCES = '/admin/nimbus/instances';

export async function getNimbusModel(modelId: string) {
  const result = await jsonOrThrow<NimbusInstances>(
    await fetchWithAuth(config.apiBase, `${INSTANCES}?model_id=${encodeURIComponent(modelId)}`),
  );
  // Older workers ignore model_id and return all instances during a rolling upgrade.
  if (!result.model)
    throw new Error(
      'This gateway does not yet support model-level Nimbus settings. Retry after the upgrade.',
    );
  return result;
}

// Guard each write with the snapshot the administrator actually edited.
async function putNimbus(
  path: string,
  version: NimbusVersion,
  body: NimbusModelInput | NimbusSpec,
  password?: string,
) {
  const response = await fetchWithAuth(config.apiBase, path, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      ...body,
      expected_epoch: version.epoch,
      expected_revision: version.revision,
      password,
    }),
  });
  if (!response.ok) await jsonOrThrow(response);
}

export function saveNimbusModel(
  version: NimbusVersion & {
    strategy?: RemoteStrategy | 'nimbus';
    model?: Pick<NimbusModel, 'active'>;
  },
  modelId: string,
  model: NimbusModelInput,
  password?: string,
) {
  const expected_strategy =
    model.expected_strategy ?? version.strategy ?? (version.model?.active ? 'nimbus' : 'fixed');
  return putNimbus(
    `/admin/nimbus/model?model_id=${encodeURIComponent(modelId)}`,
    version,
    { ...model, expected_strategy },
    password,
  );
}

export function saveNimbusInstance(
  version: NimbusVersion,
  id: string,
  spec: NimbusSpec,
  password?: string,
) {
  return putNimbus(`${INSTANCES}/${encodeURIComponent(id)}`, version, spec, password);
}

export async function changeNimbusInstance(
  version: NimbusVersion,
  id: string,
  action: NimbusAction,
  forcePid?: number,
) {
  const params = new URLSearchParams({
    expected_epoch: version.epoch,
    expected_revision: String(version.revision),
  });
  if (forcePid != null) {
    params.set('force', 'true');
    params.set('force_pid', String(forcePid));
  }
  const endpoint = `${INSTANCES}/${encodeURIComponent(id)}`;
  const path = `${endpoint}/${action}`;
  const response = await fetchWithAuth(config.apiBase, `${path}?${params}`, {
    method: 'POST',
  });
  if (!response.ok) await jsonOrThrow(response);
}
