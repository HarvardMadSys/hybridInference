import { config } from '@/config/env';
import { fetchWithAuth, jsonOrThrow } from './client';

export type NimbusPolicy = 'certified_commit' | 'eager' | 'lazy';
export type NimbusAction = 'start' | 'stop' | 'restart' | 'delete';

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
    engine_sync?: { enabled?: boolean; last_poll_ok?: boolean | null; load_apart?: boolean };
  } | null;
}

export interface NimbusVersion {
  epoch: string;
  revision: number;
}

export interface NimbusInstances extends NimbusVersion {
  manager_reachable: boolean;
  manager_applied: boolean;
  runtime_dir: string;
  kv_endpoint_required: boolean;
  instances: NimbusInstance[];
  external_sockets: { path: string; models: string[] }[];
}

const INSTANCES = '/admin/nimbus/instances';

export const nimbusInstancesQuery = {
  queryKey: ['admin', 'nimbus', 'instances'],
  queryFn: async () => jsonOrThrow<NimbusInstances>(await fetchWithAuth(config.apiBase, INSTANCES)),
  staleTime: 0,
};

// Guard each write with the snapshot the administrator actually edited.
export async function saveNimbusInstance(
  version: NimbusVersion,
  id: string,
  spec: NimbusSpec,
  create: boolean,
  password?: string,
) {
  const response = await fetchWithAuth(
    config.apiBase,
    create ? INSTANCES : `${INSTANCES}/${encodeURIComponent(id)}`,
    {
      method: create ? 'POST' : 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        ...spec,
        instance_id: create ? id : undefined,
        expected_epoch: version.epoch,
        expected_revision: version.revision,
        password,
      }),
    },
  );
  if (!response.ok) await jsonOrThrow(response);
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
  const path = action === 'delete' ? endpoint : `${endpoint}/${action}`;
  const response = await fetchWithAuth(config.apiBase, `${path}?${params}`, {
    method: action === 'delete' ? 'DELETE' : 'POST',
  });
  if (!response.ok) await jsonOrThrow(response);
}
