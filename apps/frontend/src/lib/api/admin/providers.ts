import { fetchWithAuth, jsonOrThrow } from '../client';
import { config } from '@/config/env';

const API_BASE = config.apiBase;

// ========================================
// Provider Quotas
// ========================================

export interface ProviderQuotaUsage {
  display_label?: string | null;
  display_unit?: string | null;
  label: string;
  used: number | null;
  limit: number | null;
  unit: string;
  reset_at: string | null;
}

export interface ProviderQuotaResult {
  name: string;
  display_name: string;
  key_index: number | null;
  key_configured: boolean;
  key_masked: string | null;
  fetched_at: string | null;
  ok: boolean;
  error: string | null;
  usages: ProviderQuotaUsage[];
  disabled: boolean;
  /** Handle for toggling this single key; null for cookie-based credentials. */
  key_ref: string | null;
  key_disabled: boolean;
}

interface AdminProviderQuotasResponse {
  generated_at: string;
  providers: ProviderQuotaResult[];
}

export async function getProviderQuotas(): Promise<AdminProviderQuotasResponse> {
  const resp = await fetchWithAuth(API_BASE, '/admin/provider-quotas');
  return jsonOrThrow<AdminProviderQuotasResponse>(resp);
}

export interface ProviderKeyByRefResponse {
  provider: string;
  key_ref: string;
  source: 'db' | 'env';
  status: 'active' | 'disabled';
  pools_updated: number;
}

export async function setProviderQuotaKeyDisabled(
  provider: string,
  keyRef: string,
  disabled: boolean,
): Promise<ProviderKeyByRefResponse> {
  const action = disabled ? 'disable' : 'enable';
  const resp = await fetchWithAuth(API_BASE, `/admin/provider-keys/by-ref/${action}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ provider, key_ref: keyRef }),
  });
  return jsonOrThrow<ProviderKeyByRefResponse>(resp);
}

// ========================================
// Provider Availability (disable / enable)
// ========================================

export interface RoutableProvider {
  provider: string;
  display_name: string;
  model_count: number;
  endpoint_count: number;
  disabled: boolean;
}

interface ListRoutableProvidersResponse {
  providers: RoutableProvider[];
}

interface SetProviderDisabledResponse {
  provider: string;
  disabled: boolean;
  affected_model_count: number;
}

export async function getRoutableProviders(): Promise<ListRoutableProvidersResponse> {
  const resp = await fetchWithAuth(API_BASE, '/admin/providers/routable');
  return jsonOrThrow<ListRoutableProvidersResponse>(resp);
}

export async function setProviderDisabled(
  provider: string,
  disabled: boolean,
): Promise<SetProviderDisabledResponse> {
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/providers/${encodeURIComponent(provider)}/disabled`,
    {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ disabled }),
    },
  );
  return jsonOrThrow<SetProviderDisabledResponse>(resp);
}

// ========================================
// Provider API Keys (admin-managed runtime credentials)
// ========================================

export type ProviderDefinitionSource = 'built_in' | 'custom';
type ProviderDefinitionAdapterKind = 'openai_compat';

export interface ProviderDefinitionItem {
  provider: string;
  display_name: string;
  adapter_kind: string;
  default_base_url: string;
  source: ProviderDefinitionSource;
  status: string;
  keys_count: number;
  models_count: number;
  /**
   * A custom provider connected without a key, never given one since: its
   * routes send no `Authorization` header. Adding a key ends it for good, and
   * the provider then needs a key like any other.
   */
  serves_without_key?: boolean;
  created_at: string | null;
  updated_at: string | null;
}

interface ListProviderDefinitionsResponse {
  providers: ProviderDefinitionItem[];
  adapter_kinds: ProviderDefinitionAdapterKind[];
}

interface ProbeProviderDefinitionPayload {
  default_base_url: string;
  /**
   * The key the server takes. Leave it out (or `null`) for a server started
   * without one, such as vLLM or SGLang without `--api-key`, or Ollama: it is
   * then asked without an `Authorization` header, and so are its routes.
   */
  api_key?: string | null;
  probe_model_id: string;
}

export interface ProbeProviderDefinitionResponse {
  ok: boolean;
  streaming: boolean;
  first_event_ttft_ms: number | null;
  first_content_ttft_ms: number | null;
  preview: string | null;
}

interface DiscoverProviderModelsPayload {
  default_base_url: string;
  /** As for a probe: only the key typed here is sent, never a stored one. */
  api_key?: string | null;
}

/** One model a server lists: the name it serves it under, its route's provider model ID. */
export interface DiscoveredProviderModel {
  id: string;
  owned_by: string | null;
  /** The context window the server reports (vLLM's `max_model_len`), when it does. */
  context_length: number | null;
}

export interface DiscoverProviderModelsResponse {
  /** The Base URL as the gateway read it: `https://` added when it had no scheme. */
  base_url: string;
  models: DiscoveredProviderModel[];
  /** The server listed more models than the gateway returns. */
  truncated: boolean;
}

interface CreateProviderDefinitionPayload extends ProbeProviderDefinitionPayload {
  provider: string;
  display_name: string;
  adapter_kind: ProviderDefinitionAdapterKind;
  api_key_label?: string | null;
  /**
   * The administrator's password, confirming the new provider: its Base URL
   * receives the requests routed to it and the key stored for it. `''` when a
   * code or a fresh sign-on confirms instead; without one the gateway asks first
   * (`ADMIN_CONFIRMATION_REQUIRED`).
   */
  password?: string;
}

export interface UpdateProviderDefinitionPayload {
  display_name?: string | null;
  default_base_url?: string | null;
  api_key?: string | null;
  probe_model_id?: string | null;
  /**
   * The administrator's password, confirming a new Base URL: the provider's
   * stored keys are sent there. Without one the gateway asks first
   * (`ADMIN_CONFIRMATION_REQUIRED`); a code or a fresh sign-on also confirms.
   */
  password?: string;
}

interface DeleteProviderDefinitionResponse {
  provider: string;
  deleted_keys: number;
  removed_routes?: number;
  removed_models?: number;
}

export async function listProviderDefinitions(): Promise<ListProviderDefinitionsResponse> {
  const resp = await fetchWithAuth(API_BASE, '/admin/provider-definitions');
  return jsonOrThrow<ListProviderDefinitionsResponse>(resp);
}

export async function probeProviderDefinition(
  payload: ProbeProviderDefinitionPayload,
): Promise<ProbeProviderDefinitionResponse> {
  const resp = await fetchWithAuth(API_BASE, '/admin/provider-definitions/verify', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
  return jsonOrThrow<ProbeProviderDefinitionResponse>(resp);
}

/**
 * The models an OpenAI-compatible server serves (`GET <Base URL>/models`),
 * for **Connect GPU server** to offer before anything is saved. Sends only the
 * key given here, and saves and audits nothing.
 */
export async function discoverProviderModels(
  payload: DiscoverProviderModelsPayload,
): Promise<DiscoverProviderModelsResponse> {
  const resp = await fetchWithAuth(API_BASE, '/admin/provider-definitions/discover', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
  return jsonOrThrow<DiscoverProviderModelsResponse>(resp);
}

export async function createProviderDefinition(
  payload: CreateProviderDefinitionPayload,
): Promise<ProviderDefinitionItem> {
  const resp = await fetchWithAuth(API_BASE, '/admin/provider-definitions', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
  return jsonOrThrow<ProviderDefinitionItem>(resp);
}

export async function updateProviderDefinition(
  provider: string,
  payload: UpdateProviderDefinitionPayload,
): Promise<ProviderDefinitionItem> {
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/provider-definitions/${encodeURIComponent(provider)}`,
    {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    },
  );
  return jsonOrThrow<ProviderDefinitionItem>(resp);
}

/**
 * Delete a provider. A built-in provider's routes leave the model catalog with
 * it, so the administrator confirms that: `password`, or `''` when a code or a
 * fresh sign-on confirms instead; without one the gateway asks first
 * (`ADMIN_CONFIRMATION_REQUIRED`). Deleting a custom provider needs none.
 */
export async function deleteProviderDefinition(
  provider: string,
  password?: string,
): Promise<DeleteProviderDefinitionResponse> {
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/provider-definitions/${encodeURIComponent(provider)}`,
    password === undefined
      ? { method: 'DELETE' }
      : {
          method: 'DELETE',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ password }),
        },
  );
  return jsonOrThrow<DeleteProviderDefinitionResponse>(resp);
}

export type ProviderKeySource = 'env' | 'db';

/** Lowest user role allowed to spend a provider key. 'free' = shared by all tiers. */
export type ProviderKeyMinRole = 'free' | 'pro' | 'internal' | 'admin';

export interface ProviderApiKeyItem {
  id: string | null;
  provider: string;
  key_prefix: string;
  label: string | null;
  source: ProviderKeySource;
  status: string;
  created_at: string | null;
  /** The tier currently enforced for this credential (strictest declaration wins). */
  min_role: ProviderKeyMinRole;
  /**
   * The tier this record itself declares — what editing this row changes. Lower
   * than `min_role` when another record (a row with the same key, or an env
   * reservation for it) declares something stricter.
   */
  declared_min_role?: ProviderKeyMinRole;
  /**
   * True for an env entry listed only to expose its tier reservation, because an
   * active DB row holds the same credential. Only the tier is editable: the DB row
   * is what enables, disables or deletes the key.
   */
  reservation_only?: boolean;
}

export interface ListProviderApiKeysResponse {
  provider: string | null;
  keys: ProviderApiKeyItem[];
}

interface ListProviderApiKeyProvidersResponse {
  providers: string[];
  /**
   * The listed providers that serve without a key now: custom providers
   * connected without one and never given one since.
   */
  serves_without_key?: string[];
}

interface AddProviderApiKeyResponse {
  key: ProviderApiKeyItem;
  pools_updated: number;
}

interface DeleteProviderApiKeyResponse {
  id: string;
  provider: string;
  pools_updated: number;
}

interface DisableProviderEnvKeyResponse {
  id: string;
  provider: string;
  pools_updated: number;
}

interface EnableProviderEnvKeyResponse {
  id: string;
  provider: string;
  pools_updated: number;
}

interface RemoveProviderEnvKeyResponse {
  id: string;
  provider: string;
  pools_updated: number;
  cleared_settings: string[];
}

interface SetProviderApiKeyStatusResponse {
  id: string;
  provider: string;
  status: 'active' | 'disabled';
  pools_updated: number;
}

export interface SetProviderApiKeyMinRoleResponse {
  id: string;
  provider: string;
  min_role: ProviderKeyMinRole;
  pools_updated: number;
}

interface VerifyProviderApiKeyResponse {
  ok: boolean;
}

export async function listProviderKeys(provider?: string): Promise<ListProviderApiKeysResponse> {
  const params = new URLSearchParams();
  if (provider) params.set('provider', provider);
  const qs = params.toString();
  const path = qs ? `/admin/provider-keys?${qs}` : '/admin/provider-keys';
  const resp = await fetchWithAuth(API_BASE, path);
  return jsonOrThrow<ListProviderApiKeysResponse>(resp);
}

export async function listProviderKeyProviders(): Promise<ListProviderApiKeyProvidersResponse> {
  const resp = await fetchWithAuth(API_BASE, '/admin/provider-keys/providers');
  return jsonOrThrow<ListProviderApiKeyProvidersResponse>(resp);
}

export async function addProviderKey(
  provider: string,
  apiKey: string,
  label?: string,
  minRole?: ProviderKeyMinRole,
): Promise<AddProviderApiKeyResponse> {
  const resp = await fetchWithAuth(API_BASE, '/admin/provider-keys', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      provider,
      api_key: apiKey,
      ...(label ? { label } : {}),
      ...(minRole ? { min_role: minRole } : {}),
    }),
  });
  return jsonOrThrow<AddProviderApiKeyResponse>(resp);
}

/** Reserve a DB-sourced key for a tier ('free' releases it back to every tier). */
/**
 * Reserve a stored key for a tier. A security setting: the administrator
 * confirms it with their password, a code or a fresh sign-on, as the gateway asks.
 */
export async function setProviderKeyMinRole(
  id: string,
  minRole: ProviderKeyMinRole,
  password?: string,
): Promise<SetProviderApiKeyMinRoleResponse> {
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/provider-keys/${encodeURIComponent(id)}/min-role`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ min_role: minRole, ...(password ? { password } : {}) }),
    },
  );
  return jsonOrThrow<SetProviderApiKeyMinRoleResponse>(resp);
}

/**
 * Reserve an env-sourced key for a tier. Env keys have no row id, so they are
 * addressed by provider + env key id (as with disable/enable-env). Confirmed
 * as {@link setProviderKeyMinRole} is.
 */
export async function setProviderEnvKeyMinRole(
  provider: string,
  envKeyId: string,
  minRole: ProviderKeyMinRole,
  password?: string,
): Promise<SetProviderApiKeyMinRoleResponse> {
  const resp = await fetchWithAuth(API_BASE, '/admin/provider-keys/min-role-env', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      provider,
      env_key_id: envKeyId,
      min_role: minRole,
      ...(password ? { password } : {}),
    }),
  });
  return jsonOrThrow<SetProviderApiKeyMinRoleResponse>(resp);
}

export async function verifyProviderKey(
  provider: string,
  apiKey: string,
): Promise<VerifyProviderApiKeyResponse> {
  const resp = await fetchWithAuth(API_BASE, '/admin/provider-keys/verify', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ provider, api_key: apiKey }),
  });
  return jsonOrThrow<VerifyProviderApiKeyResponse>(resp);
}

export async function deleteProviderKey(id: string): Promise<DeleteProviderApiKeyResponse> {
  const resp = await fetchWithAuth(API_BASE, `/admin/provider-keys/${encodeURIComponent(id)}`, {
    method: 'DELETE',
  });
  return jsonOrThrow<DeleteProviderApiKeyResponse>(resp);
}

export async function disableProviderEnvKey(
  provider: string,
  envKeyId: string,
): Promise<DisableProviderEnvKeyResponse> {
  const resp = await fetchWithAuth(API_BASE, '/admin/provider-keys/disable-env', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ provider, env_key_id: envKeyId }),
  });
  return jsonOrThrow<DisableProviderEnvKeyResponse>(resp);
}

export async function enableProviderEnvKey(
  provider: string,
  envKeyId: string,
): Promise<EnableProviderEnvKeyResponse> {
  const resp = await fetchWithAuth(API_BASE, '/admin/provider-keys/enable-env', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ provider, env_key_id: envKeyId }),
  });
  return jsonOrThrow<EnableProviderEnvKeyResponse>(resp);
}

export async function removeProviderEnvKey(
  provider: string,
  envKeyId: string,
): Promise<RemoveProviderEnvKeyResponse> {
  const resp = await fetchWithAuth(API_BASE, '/admin/provider-keys/remove-env', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ provider, env_key_id: envKeyId }),
  });
  return jsonOrThrow<RemoveProviderEnvKeyResponse>(resp);
}

export async function setProviderKeyStatus(
  id: string,
  enabled: boolean,
): Promise<SetProviderApiKeyStatusResponse> {
  const action = enabled ? 'enable' : 'disable';
  const resp = await fetchWithAuth(
    API_BASE,
    `/admin/provider-keys/${encodeURIComponent(id)}/${action}`,
    { method: 'POST' },
  );
  return jsonOrThrow<SetProviderApiKeyStatusResponse>(resp);
}
