'use client';

import { FormEvent, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useAccountToast } from '@/lib/hooks/useAccountToast';
import { AdminNotice } from '@/components/features/admin/AdminPrimitives';
import { NOTICE_ACTION } from '@/components/features/admin/adminStyles';
import { EditBar } from '@/components/features/admin/confirm/EditBar';
import {
  ReauthPassword,
  SSO_ONE_CHANGE,
  useConfirmMode,
} from '@/components/features/admin/confirm/ReauthPassword';
import { useSpendAdminSso } from '@/components/features/admin/confirm/adminSsoReauth';
import { useConfirmAction } from '@/components/features/admin/confirm/useConfirmAction';
import { withoutSecret } from '@/components/features/admin/confirm/withoutSecret';
import { useNarrow } from '@/components/features/admin/useNarrow';
import { writeEach } from '@/components/features/admin/confirm/writeEach';
import type { ProviderKeysRequest } from '@/components/features/admin/providerSelection';
import {
  ProviderApiKeyItem,
  ProviderKeyMinRole,
  addProviderKey,
  deleteProviderKey,
  disableProviderEnvKey,
  enableProviderEnvKey,
  listProviderKeyProviders,
  listProviderKeys,
  removeProviderEnvKey,
  setProviderEnvKeyMinRole,
  setProviderKeyMinRole,
  setProviderKeyStatus,
  verifyProviderKey,
} from '@/lib/api/admin';
import { getErrorMessage } from '@/lib/utils/errors';
import { Select } from '@/components/ui/Select';

import { useLeaveGuard } from './useLeaveGuard';

interface Props {
  refreshKey?: number;
  initialProvider?: string;
  /**
   * Keep `initialProvider` when it is not listed, and say that its keys are not
   * managed here: it was asked for. Off, it is only the provider shown last,
   * and one no longer listed gives way to the first provider.
   */
  keepUnlistedProvider?: boolean;
  /**
   * The registry's "Manage keys", on the same page, asked for a provider after
   * these keys opened. Each new request shows its provider, kept even when it
   * is not listed, as a choice in the selector would -- unless tier changes are
   * unsaved or a key change is in flight, which hold the selector too.
   */
  request?: ProviderKeysRequest;
  onProviderChange?: (provider: string) => void;
  /** A key was added or deleted: the registry's key counts change with it. */
  onKeysChange?: () => void;
}

const MIN_ROLES: ProviderKeyMinRole[] = ['free', 'pro', 'internal', 'admin'];

// Why adding a key waits: it would switch away from unsaved tier changes.
const TIERS_LOCKED = 'Save or discard the tier changes first';

// Label for the reservation column. 'free' is the absence of a reservation, so
// it reads as "shared" rather than as a tier name.
function minRoleLabel(minRole: ProviderKeyMinRole): string {
  return minRole === 'free' ? 'shared' : `${minRole}+`;
}

// The tier this row declares, which is what editing it changes.
function declaredTier(key: ProviderApiKeyItem): ProviderKeyMinRole {
  return key.declared_min_role ?? key.min_role;
}

// Env and DB ids live in different namespaces, so a draft is keyed by both.
function draftId(key: ProviderApiKeyItem): string {
  return `${key.source}:${key.id}`;
}

// How a key is named in messages: its masked prefix, never the secret.
function keyName(key: ProviderApiKeyItem): string {
  return key.label ? `${key.key_prefix} (${key.label})` : key.key_prefix;
}

function formatRelative(s: string | null): string {
  if (!s) return '—';
  const ms = Date.now() - new Date(s).getTime();
  const m = Math.floor(ms / 60000);
  if (m < 1) return 'just now';
  if (m < 60) return `${m}m ago`;
  const h = Math.floor(m / 60);
  if (h < 24) return `${h}h ago`;
  const d = Math.floor(h / 24);
  return `${d}d ago`;
}

export function ProviderKeysTab({
  refreshKey = 0,
  initialProvider = '',
  keepUnlistedProvider = true,
  request,
  onProviderChange,
  onKeysChange,
}: Props) {
  const toast = useAccountToast();
  const narrow = useNarrow(767);
  const confirmation = useConfirmAction();
  // A key's tier decides which accounts spend it: the administrator confirms a change.
  const tierPassword = useRef('');
  const confirmMode = useConfirmMode();
  const withoutPassword = confirmMode !== 'password';
  const spendSso = useSpendAdminSso();
  const [providers, setProviders] = useState<string[]>([]);
  const [providersLoaded, setProvidersLoaded] = useState(false);
  const [selectedProvider, setSelectedProvider] = useState<string>(initialProvider);
  // The keys last read, with the provider they belong to: they are shown under no other.
  const [loaded, setLoaded] = useState<{ provider: string; keys: ProviderApiKeyItem[] } | null>(
    null,
  );
  const [loading, setLoading] = useState(false);
  const [loadError, setLoadError] = useState<string | null>(null);
  const loadId = useRef(0);
  // The listed providers that serve without a key: connected without one.
  const [keyless, setKeyless] = useState<string[]>([]);

  const [addOpen, setAddOpen] = useState(false);
  const [formProvider, setFormProvider] = useState<string>(initialProvider);
  const [formApiKey, setFormApiKey] = useState('');
  const [formLabel, setFormLabel] = useState('');
  const [formMinRole, setFormMinRole] = useState<ProviderKeyMinRole>('free');
  const [verifyingKey, setVerifyingKey] = useState(false);
  const [verifiedKeySignature, setVerifiedKeySignature] = useState<string | null>(null);

  const [addError, setAddError] = useState<string | null>(null);

  // draftId → the chosen tier; only real changes are kept.
  const [tierDrafts, setTierDrafts] = useState<Record<string, ProviderKeyMinRole>>({});
  const [tierSaveError, setTierSaveError] = useState<string | null>(null);

  // Whether the provider shown was asked for, so is kept when it is not listed:
  // as it opened, and again with each request.
  const askedFor = useRef(keepUnlistedProvider);

  const loadProviders = useCallback(async () => {
    try {
      const resp = await listProviderKeyProviders();
      const names = resp.providers;
      setProviders(names);
      setKeyless(resp.serves_without_key ?? []);
      setProvidersLoaded(true);
      if (names.length > 0) {
        const pick = (current: string) =>
          current && (askedFor.current || names.includes(current)) ? current : names[0];
        setSelectedProvider(pick);
        setFormProvider(pick);
      }
    } catch (err) {
      toast.error(`Failed to load providers: ${getErrorMessage(err)}`);
    }
  }, [toast]);

  const loadKeys = useCallback(
    async (provider: string) => {
      const id = ++loadId.current;
      setLoading(true);
      setLoadError(null);
      try {
        const resp = await listProviderKeys(provider);
        if (id === loadId.current) setLoaded({ provider, keys: resp.keys });
      } catch (err) {
        if (id !== loadId.current) return;
        const message = `Failed to load keys: ${getErrorMessage(err)}`;
        setLoadError(message);
        toast.error(message);
      } finally {
        if (id === loadId.current) setLoading(false);
      }
    },
    [toast],
  );

  useEffect(() => {
    void loadProviders();
  }, [loadProviders, refreshKey]);

  useEffect(() => {
    if (providers.includes(selectedProvider)) void loadKeys(selectedProvider);
  }, [loadKeys, providers, selectedProvider, refreshKey]);

  useEffect(() => {
    onProviderChange?.(selectedProvider);
  }, [onProviderChange, selectedProvider]);

  // Tier drafts and their error belong to the provider shown, so a switch drops
  // what is left of them; it is only possible while no tier change is unsaved.
  const showProvider = (provider: string) => {
    setSelectedProvider(provider);
    setTierDrafts({});
    setTierSaveError(null);
  };

  const resetAddForm = () => {
    setFormApiKey('');
    setFormLabel('');
    setFormMinRole('free');
    setVerifiedKeySignature(null);
    setAddError(null);
  };

  const formKeySignature =
    formProvider && formApiKey.trim() ? `${formProvider}\u0000${formApiKey.trim()}` : null;
  const keyVerified = verifiedKeySignature != null && verifiedKeySignature === formKeySignature;

  // The form is what is added: Add key writes it, and a failure stays in the
  // form with the typed key masked out.
  const onAdd = async (e: FormEvent<HTMLFormElement>) => {
    e.preventDefault();
    if (tiersChanged || !providers.includes(formProvider) || !formApiKey.trim()) return;
    const provider = formProvider;
    const apiKey = formApiKey.trim();
    const label = formLabel.trim();
    const minRole = formMinRole;
    setAddError(null);
    const failure = await confirmation.perform({
      key: 'add key',
      run: async () => {
        const resp = await addProviderKey(provider, apiKey, label || undefined, minRole).catch(
          (err: unknown) => {
            throw new Error(withoutSecret(getErrorMessage(err), apiKey));
          },
        );
        if (resp.pools_updated === 0) {
          toast.error(
            'Key saved but not attached to any live pool — it will NOT be used ' +
              'for inference. This provider has no multi-key-capable adapter loaded.',
          );
        } else {
          toast.success(`Key added (${resp.pools_updated} pool(s) updated)`);
        }
        resetAddForm();
        setAddOpen(false);
        onKeysChange?.();
        // The gateway ends serving without a key with the first key, for good.
        setKeyless((current) => current.filter((name) => name !== provider));
        if (provider === selectedProvider) {
          await loadKeys(selectedProvider);
        } else {
          showProvider(provider);
        }
      },
    });
    if (failure) setAddError(failure);
  };

  const cancelAdd = () => {
    if (confirmation.busy) return;
    resetAddForm();
    setAddOpen(false);
  };

  // A check against the upstream that stores nothing.
  const onVerifyKey = async () => {
    if (!providers.includes(formProvider) || !formApiKey.trim() || !formKeySignature) return;
    const apiKey = formApiKey.trim();
    setVerifyingKey(true);
    try {
      await verifyProviderKey(formProvider, apiKey);
      setVerifiedKeySignature(formKeySignature);
      toast.success('Provider key verified');
    } catch (err) {
      setVerifiedKeySignature(null);
      toast.error(`Verify failed: ${withoutSecret(getErrorMessage(err), apiKey)}`);
    } finally {
      setVerifyingKey(false);
    }
  };

  const requestDelete = (key: ProviderApiKeyItem) => {
    const id = key.id;
    if (!id) return;
    const provider = selectedProvider;
    confirmation.request({
      title: `Delete key ${key.key_prefix}?`,
      confirmLabel: 'Delete',
      busyLabel: 'Deleting…',
      tone: 'danger',
      body: (
        <p>
          The {key.provider} key {keyName(key)} is removed from its pools and deleted. This cannot
          be undone.
        </p>
      ),
      run: async () => {
        await deleteProviderKey(id);
        toast.success('Key deleted');
        onKeysChange?.();
        await loadKeys(provider);
      },
    });
  };

  const requestRemoveEnv = (key: ProviderApiKeyItem) => {
    const id = key.id;
    if (!id) return;
    const provider = selectedProvider;
    confirmation.request({
      title: `Delete key ${key.key_prefix}?`,
      confirmLabel: 'Delete',
      busyLabel: 'Deleting…',
      tone: 'danger',
      body: (
        <p>
          The {key.provider} key {keyName(key)} is removed from its pools and its saved setting is
          cleared. The environment variable does not put it back.
        </p>
      ),
      run: async () => {
        await removeProviderEnvKey(key.provider, id);
        toast.success(
          'Key cleared from configuration. The environment variable does not put it back.',
        );
        onKeysChange?.();
        await loadKeys(provider);
      },
    });
  };

  // Enable and Disable act on the click: each undoes the other.
  const setEnvStatus = async (key: ProviderApiKeyItem, enable: boolean) => {
    const id = key.id;
    if (!id) return;
    const provider = selectedProvider;
    const failure = await confirmation.perform({
      run: async () => {
        if (enable) {
          const resp = await enableProviderEnvKey(key.provider, id);
          if (resp.pools_updated === 0) {
            toast.error('Env key re-enabled but could not be re-added to any pool.');
          } else {
            toast.success('Env key enabled');
          }
        } else {
          await disableProviderEnvKey(key.provider, id);
          toast.success('Env key disabled');
        }
        await loadKeys(provider);
      },
    });
    if (failure) toast.error(`${enable ? 'Enable' : 'Disable'} failed: ${failure}`);
  };

  const setDbStatus = async (key: ProviderApiKeyItem, enable: boolean) => {
    const id = key.id;
    if (!id) return;
    const provider = selectedProvider;
    const failure = await confirmation.perform({
      run: async () => {
        const resp = await setProviderKeyStatus(id, enable);
        if (enable && resp.pools_updated === 0) {
          toast.error('Key enabled but not attached to any live pool — it will not be used.');
        } else {
          toast.success(enable ? 'Key enabled' : 'Key disabled');
        }
        await loadKeys(provider);
      },
    });
    if (failure) toast.error(`${enable ? 'Enable' : 'Disable'} failed: ${failure}`);
  };

  const sortedKeys = useMemo(
    () =>
      (loaded?.provider === selectedProvider ? [...loaded.keys] : []).sort((a, b) =>
        a.source === b.source ? 0 : a.source === 'db' ? -1 : 1,
      ),
    [loaded, selectedProvider],
  );

  const tiersTarget = `${selectedProvider} key tiers`;
  const changedTiers = sortedKeys.filter((k) => k.id && draftId(k) in tierDrafts);
  // Unsaved tier changes hold the provider selector and adding a key, which
  // would switch the page to another provider's keys. Leaving the page, for
  // another Routing page or tab, asks first.
  const tiersChanged = changedTiers.length > 0;
  useLeaveGuard(changedTiers.length);

  // Each request is followed once, as it is made: one held by unsaved tier
  // changes is not taken up later, when they are saved.
  const followed = useRef(0);
  useEffect(() => {
    if (!request || request.serial <= followed.current) return;
    followed.current = request.serial;
    if (tiersChanged) {
      toast.error(`Save or discard the tier changes before managing ${request.provider} keys.`);
      return;
    }
    if (confirmation.busy) {
      toast.error(`Wait for the key change in progress before managing ${request.provider} keys.`);
      return;
    }
    askedFor.current = true;
    setSelectedProvider(request.provider);
    setFormProvider(request.provider);
    setTierDrafts({});
    setTierSaveError(null);
    // The registry above may have listed it since these keys opened.
    void loadProviders();
  }, [request, tiersChanged, confirmation.busy, loadProviders, toast]);

  const changeTierDraft = (key: ProviderApiKeyItem, value: ProviderKeyMinRole) => {
    setTierDrafts((prev) => {
      const next = { ...prev };
      if (value === declaredTier(key)) delete next[draftId(key)];
      else next[draftId(key)] = value;
      return next;
    });
  };

  const cancelTiers = () => {
    if (confirmation.busy) return;
    setTierDrafts({});
    setTierSaveError(null);
  };

  const saveTiers = () => {
    if (changedTiers.length === 0) return;
    if (confirmMode === 'sso' && changedTiers.length > 1) {
      setTierSaveError(SSO_ONE_CHANGE);
      return;
    }
    const provider = selectedProvider;
    const pending = changedTiers.map((key) => ({ key, minRole: tierDrafts[draftId(key)] }));
    // Written already: a retry from the same confirmation skips them.
    const written = new Set<string>();
    setTierSaveError(null);
    tierPassword.current = '';
    const only = pending[0];
    confirmation.request({
      key: 'tiers',
      title:
        pending.length > 1
          ? `Change the tiers of ${pending.length} ${provider} keys?`
          : only.minRole === 'free'
            ? `Share ${keyName(only.key)} with every tier?`
            : `Reserve ${keyName(only.key)} for ${only.minRole} and above?`,
      confirmLabel: 'Save changes',
      busyLabel: 'Saving…',
      body: (
        <div className="space-y-2">
          <p className="[overflow-wrap:anywhere]">
            A key&apos;s tier decides which accounts spend it: a lower tier spends its quota and
            budget on more of them.
            {withoutPassword ? null : ' Confirm the change with your password.'}
          </p>
          <ReauthPassword valueRef={tierPassword} label="Your password" />
        </div>
      ),
      run: async () => {
        const given = tierPassword.current;
        if (!given && !withoutPassword) throw new Error('Enter your password to save.');
        const unpooled: string[] = [];
        let wrote = false;
        try {
          await writeEach(
            pending,
            ({ key }) => keyName(key),
            async ({ key, minRole }) => {
              const id = key.id as string;
              if (written.has(draftId(key))) return;
              // Env keys carry no row id, so they are addressed by provider + env id.
              const resp = await spendSso(() =>
                key.source === 'env'
                  ? setProviderEnvKeyMinRole(key.provider, id, minRole, given || undefined)
                  : setProviderKeyMinRole(id, minRole, given || undefined),
              );
              written.add(draftId(key));
              wrote = true;
              if (resp.pools_updated === 0) unpooled.push(keyName(key));
              setTierDrafts((prev) => {
                const next = { ...prev };
                delete next[draftId(key)];
                return next;
              });
            },
          );
          tierPassword.current = '';
          toast.success(
            pending.length > 1
              ? `Updated reserved tiers for ${pending.length} keys`
              : only.minRole === 'free'
                ? 'Key shared with every tier'
                : `Key reserved for ${only.minRole} and above`,
          );
        } finally {
          // What was written stands even when a later key failed.
          if (unpooled.length > 0) {
            toast.error(
              `Saved, but no live pool holds ${
                pending.length === 1 ? 'this key' : unpooled.join(', ')
              } right now — the new tier applies once it is back in rotation.`,
            );
          }
          if (wrote) await loadKeys(provider);
        }
      },
    });
  };

  const renderTierControl = (k: ProviderApiKeyItem) => {
    const drafted = k.id != null && draftId(k) in tierDrafts;
    if (!k.id) {
      return <span className="text-[12px] text-gray-500">{minRoleLabel(k.min_role)}</span>;
    }
    return (
      <div className="flex flex-wrap items-center gap-1.5">
        <Select<ProviderKeyMinRole>
          aria-label={`Reserved tier for key ${k.key_prefix}`}
          value={tierDrafts[draftId(k)] ?? declaredTier(k)}
          // A draft only; Save changes writes it.
          onValueChange={(next) => changeTierDraft(k, next)}
          disabled={confirmation.busy}
          options={MIN_ROLES.map((r) => ({ value: r, label: minRoleLabel(r) }))}
          size="sm"
          className={`w-28 ${drafted ? '!border-amber-400' : ''}`}
        />
        {declaredTier(k) !== k.min_role && (
          // Another record declares something stricter for this same credential,
          // and the pool enforces that one — say so, or editing this row looks
          // like it did nothing.
          <span
            className="rounded bg-amber-50 px-1.5 py-0.5 text-[11px] font-medium text-amber-700"
            title="Another record declares a stricter tier for this same credential, so that is what is enforced."
          >
            {minRoleLabel(k.min_role)} enforced
          </span>
        )}
      </div>
    );
  };

  const renderKeyActions = (k: ProviderApiKeyItem) => {
    const disabled = k.status === 'disabled';
    if (k.reservation_only) {
      // Listed only to expose its reservation: an active DB row holds this same
      // credential and owns enable/disable/delete. Disabling the env side would
      // tombstone a hash while the key kept serving from that row, which the
      // endpoint rejects — so offer no action here.
      return (
        <span
          className="px-2 py-1 text-[12px] text-gray-500"
          title="A DB key holds this same credential — manage it on that row. This entry only carries the reservation."
        >
          reservation only
        </span>
      );
    }
    if (k.source === 'env') {
      return (
        <>
          {disabled ? (
            <button
              type="button"
              onClick={() => void setEnvStatus(k, true)}
              disabled={!k.id || confirmation.busy}
              aria-label={`Enable key ${k.key_prefix}`}
              className="rounded-md px-2 py-1 text-[12px] font-medium text-green-700 hover:bg-green-50 disabled:cursor-not-allowed disabled:opacity-30 disabled:hover:bg-transparent"
            >
              Enable
            </button>
          ) : (
            <button
              type="button"
              onClick={() => void setEnvStatus(k, false)}
              disabled={!k.id || confirmation.busy}
              aria-label={`Disable key ${k.key_prefix}`}
              className="rounded-md px-2 py-1 text-[12px] font-medium text-amber-700 hover:bg-amber-50 disabled:cursor-not-allowed disabled:opacity-30 disabled:hover:bg-transparent"
            >
              Disable
            </button>
          )}
          <button
            type="button"
            onClick={() => requestRemoveEnv(k)}
            disabled={!k.id || confirmation.busy}
            aria-label={`Delete key ${k.key_prefix}`}
            className="rounded-md px-2 py-1 text-[12px] font-medium text-red-600 hover:bg-red-50 disabled:cursor-not-allowed disabled:opacity-30 disabled:hover:bg-transparent"
          >
            Delete
          </button>
        </>
      );
    }
    return (
      <>
        <button
          type="button"
          onClick={() => void setDbStatus(k, disabled)}
          disabled={!k.id || confirmation.busy}
          aria-label={`${disabled ? 'Enable' : 'Disable'} key ${k.key_prefix}`}
          className={
            disabled
              ? 'rounded-md px-2 py-1 text-[12px] font-medium text-green-700 hover:bg-green-50 disabled:cursor-not-allowed disabled:opacity-30 disabled:hover:bg-transparent'
              : 'rounded-md px-2 py-1 text-[12px] font-medium text-amber-700 hover:bg-amber-50 disabled:cursor-not-allowed disabled:opacity-30 disabled:hover:bg-transparent'
          }
        >
          {disabled ? 'Enable' : 'Disable'}
        </button>
        <button
          type="button"
          onClick={() => requestDelete(k)}
          disabled={!k.id || confirmation.busy}
          aria-label={`Delete key ${k.key_prefix}`}
          className="rounded-md px-2 py-1 text-[12px] font-medium text-red-600 hover:bg-red-50 disabled:cursor-not-allowed disabled:opacity-30 disabled:hover:bg-transparent"
        >
          Delete
        </button>
      </>
    );
  };

  return (
    <div className="space-y-6">
      <div>
        <label
          className="block text-[12px] font-medium text-gray-500"
          htmlFor="provider-keys-select"
        >
          Selected provider
        </label>
        <Select
          id="provider-keys-select"
          value={selectedProvider}
          onValueChange={(next) => {
            showProvider(next);
            setFormProvider(next);
          }}
          options={[
            ...(selectedProvider && !providers.includes(selectedProvider)
              ? [{ value: selectedProvider, label: selectedProvider }]
              : []),
            ...providers.map((p) => ({ value: p, label: p })),
          ]}
          placeholder="(no providers loaded)"
          searchPlaceholder="Search providers…"
          // Tier drafts belong to this provider's keys, and a write in flight
          // reloads them: save or discard the drafts, and wait for the write.
          disabled={tiersChanged || confirmation.busy}
          size="lg"
          className="mt-1 w-full max-w-xs"
        />
      </div>

      {providersLoaded && selectedProvider && !providers.includes(selectedProvider) && (
        <p className="text-[13px] text-gray-500">
          Key management is unavailable for {selectedProvider}. Choose another provider above.
        </p>
      )}

      <div hidden={!providers.includes(selectedProvider)}>
        <h3 className="text-[14px] font-semibold text-gray-900">Configured keys</h3>
        {loading ? (
          <div className="flex justify-center py-12">
            <span className="h-5 w-5 animate-spin rounded-full border-2 border-gray-200 border-t-gray-900" />
          </div>
        ) : loadError && loaded?.provider !== selectedProvider ? (
          <div className="mt-3">
            <AdminNotice
              role="alert"
              action={
                <button
                  type="button"
                  onClick={() => void loadKeys(selectedProvider)}
                  className={NOTICE_ACTION}
                >
                  Retry
                </button>
              }
            >
              {loadError}
            </AdminNotice>
          </div>
        ) : sortedKeys.length === 0 ? (
          <>
            <p className="mt-3 text-[13px] text-gray-500">No keys configured for this provider.</p>
            {keyless.includes(selectedProvider) && (
              <p className="mt-1 max-w-2xl text-[12px] leading-5 text-gray-500">
                It was connected without one, so its requests go without an Authorization header. A
                key added here is sent from then on, and the provider then needs a key like any
                other.
              </p>
            )}
          </>
        ) : narrow ? (
          <ul className="mt-3 divide-y divide-gray-100 overflow-hidden rounded-lg border border-gray-200 bg-white">
            {sortedKeys.map((k) => {
              const disabled = k.status === 'disabled';
              return (
                <li
                  key={`${k.source}-${k.id ?? k.key_prefix}`}
                  className={`space-y-2 p-3 text-[13px] ${disabled ? 'opacity-60' : ''}`}
                >
                  <div className="flex items-start justify-between gap-3">
                    <div className="min-w-0">
                      <p className="truncate font-mono text-[12px] text-gray-700">{k.key_prefix}</p>
                      <p className="mt-0.5 truncate text-gray-600">{k.label ?? '—'}</p>
                    </div>
                    <div className="flex shrink-0 gap-1">
                      <span
                        className={
                          k.source === 'db'
                            ? 'rounded bg-blue-50 px-1.5 py-0.5 text-[11px] font-medium text-blue-700'
                            : 'rounded bg-gray-100 px-1.5 py-0.5 text-[11px] font-medium text-gray-600'
                        }
                      >
                        {k.source}
                      </span>
                      <span
                        className={
                          k.status === 'active'
                            ? 'rounded bg-green-50 px-1.5 py-0.5 text-[11px] font-medium text-green-700'
                            : 'rounded bg-gray-100 px-1.5 py-0.5 text-[11px] font-medium text-gray-500'
                        }
                        title={
                          k.status === 'absent'
                            ? 'A reservation is stored for this credential, but nothing is configured with it right now. It applies again if the key returns.'
                            : undefined
                        }
                      >
                        {k.status}
                      </span>
                    </div>
                  </div>
                  <div className="flex flex-wrap items-center justify-between gap-2 text-[12px]">
                    <span className="text-gray-500">Reserved for</span>
                    {renderTierControl(k)}
                  </div>
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <span className="text-[12px] text-gray-500">
                      Created {formatRelative(k.created_at)}
                    </span>
                    <div className="flex flex-wrap justify-end gap-1">{renderKeyActions(k)}</div>
                  </div>
                </li>
              );
            })}
          </ul>
        ) : (
          <div className="mt-3 overflow-x-auto rounded-lg border border-gray-200">
            <table className="min-w-[680px] w-full text-[13px]">
              <thead className="bg-gray-50 text-left text-[12px] uppercase tracking-wide text-gray-500">
                <tr>
                  <th className="px-3 py-2">Prefix</th>
                  <th className="px-3 py-2">Label</th>
                  <th className="px-3 py-2">Source</th>
                  <th className="px-3 py-2">Status</th>
                  <th className="px-3 py-2">Reserved for</th>
                  <th className="px-3 py-2">Created</th>
                  <th className="px-3 py-2 text-right">Actions</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-gray-100 bg-white">
                {sortedKeys.map((k) => {
                  const disabled = k.status === 'disabled';
                  return (
                    <tr
                      key={`${k.source}-${k.id ?? k.key_prefix}`}
                      className={disabled ? 'opacity-60' : ''}
                    >
                      <td className="px-3 py-2 font-mono text-[12px] text-gray-700">
                        {k.key_prefix}
                      </td>
                      <td className="px-3 py-2 text-gray-600">{k.label ?? '—'}</td>
                      <td className="px-3 py-2">
                        <span
                          className={
                            k.source === 'db'
                              ? 'rounded bg-blue-50 px-1.5 py-0.5 text-[11px] font-medium text-blue-700'
                              : 'rounded bg-gray-100 px-1.5 py-0.5 text-[11px] font-medium text-gray-600'
                          }
                        >
                          {k.source}
                        </span>
                      </td>
                      <td className="px-3 py-2">
                        <span
                          className={
                            k.status === 'active'
                              ? 'rounded bg-green-50 px-1.5 py-0.5 text-[11px] font-medium text-green-700'
                              : 'rounded bg-gray-100 px-1.5 py-0.5 text-[11px] font-medium text-gray-500'
                          }
                          title={
                            k.status === 'absent'
                              ? 'A reservation is stored for this credential, but nothing is configured with it right now. It applies again if the key returns.'
                              : undefined
                          }
                        >
                          {/* Rendered verbatim rather than as a disabled/active
                              binary: a stored reservation whose credential is not
                              configured anywhere is neither. */}
                          {k.status}
                        </span>
                      </td>
                      <td className="px-3 py-2">{renderTierControl(k)}</td>
                      <td className="px-3 py-2 text-gray-500">{formatRelative(k.created_at)}</td>
                      <td className="px-3 py-2 text-right">
                        <div className="flex justify-end gap-1">{renderKeyActions(k)}</div>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
        {/* The write flow also serves the key actions: only the tier save makes the bar busy. */}
        <EditBar
          target={tiersTarget}
          changeCount={changedTiers.length}
          onCancel={cancelTiers}
          onSave={saveTiers}
          busy={confirmation.savingKey === 'tiers'}
          held={confirmation.busy}
          error={tierSaveError}
          inPlace
        />
      </div>

      <div
        hidden={!providers.includes(selectedProvider)}
        className="space-y-3 rounded-lg border border-gray-200 bg-white p-4"
      >
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h3 className="text-[14px] font-semibold text-gray-900">Add a new key</h3>
          {!addOpen ? (
            <button
              type="button"
              onClick={() => setAddOpen(true)}
              // Adding a key switches to its provider, away from unsaved tier drafts.
              disabled={tiersChanged}
              title={tiersChanged ? TIERS_LOCKED : undefined}
              className="rounded-md bg-gray-900 px-4 py-2 text-[13px] font-medium text-white transition hover:bg-gray-700 disabled:cursor-not-allowed disabled:opacity-40"
            >
              Add key
            </button>
          ) : null}
        </div>
        {addOpen ? (
          <form aria-label="Add a new key" onSubmit={(e) => void onAdd(e)} className="space-y-3">
            <div className="grid gap-3 sm:grid-cols-2">
              <div>
                <label
                  className="block text-[12px] font-medium text-gray-500"
                  htmlFor="provider-keys-form-provider"
                >
                  Provider
                </label>
                <Select
                  id="provider-keys-form-provider"
                  value={formProvider}
                  onValueChange={setFormProvider}
                  options={providers.map((p) => ({ value: p, label: p }))}
                  searchPlaceholder="Search providers…"
                  disabled={confirmation.busy}
                  aria-required
                  size="lg"
                  className="mt-1 w-full"
                />
              </div>
              <div>
                <label
                  className="block text-[12px] font-medium text-gray-500"
                  htmlFor="provider-keys-form-label"
                >
                  Label (optional)
                </label>
                <input
                  id="provider-keys-form-label"
                  type="text"
                  value={formLabel}
                  onChange={(e) => setFormLabel(e.target.value)}
                  disabled={confirmation.busy}
                  maxLength={255}
                  className="mt-1 w-full rounded-lg border border-gray-200 bg-white px-3 py-2 text-[13px] focus:border-gray-400 focus:outline-none"
                />
              </div>
            </div>
            <div>
              <label
                className="block text-[12px] font-medium text-gray-500"
                htmlFor="provider-keys-form-min-role"
              >
                Reserved for
              </label>
              <Select<ProviderKeyMinRole>
                id="provider-keys-form-min-role"
                value={formMinRole}
                onValueChange={setFormMinRole}
                options={MIN_ROLES.map((r) => ({ value: r, label: minRoleLabel(r) }))}
                disabled={confirmation.busy}
                size="lg"
                className="mt-1 w-full max-w-xs"
              />
              <p className="mt-1 text-[12px] text-gray-500">
                &quot;shared&quot; lets every tier spend this key. Anything higher hides it from
                lower tiers, and entitled users spend it before the shared keys. Existing keys —
                env-sourced ones included — can be re-tiered from the table above.
              </p>
            </div>
            <div>
              <label
                className="block text-[12px] font-medium text-gray-500"
                htmlFor="provider-keys-form-key"
              >
                API key
              </label>
              <input
                id="provider-keys-form-key"
                type="password"
                value={formApiKey}
                onChange={(e) => setFormApiKey(e.target.value)}
                disabled={confirmation.busy}
                autoComplete="off"
                spellCheck={false}
                className="mt-1 w-full rounded-lg border border-gray-200 bg-white px-3 py-2 text-[13px] font-mono focus:border-gray-400 focus:outline-none"
                required
              />
            </div>
            {addError ? (
              <p
                className="rounded-lg bg-red-50 px-3 py-2 text-[12px] text-red-600 [overflow-wrap:anywhere]"
                role="alert"
              >
                {addError}
              </p>
            ) : null}
            <div className="flex justify-end gap-2">
              <button
                type="button"
                onClick={cancelAdd}
                disabled={confirmation.busy}
                className="rounded-md px-4 py-2 text-[13px] font-medium text-gray-600 transition hover:bg-gray-100 disabled:cursor-not-allowed disabled:opacity-40"
              >
                Cancel
              </button>
              <button
                type="button"
                onClick={onVerifyKey}
                disabled={verifyingKey || confirmation.busy || !formProvider || !formApiKey.trim()}
                className={
                  keyVerified
                    ? 'rounded-md border border-emerald-600 bg-emerald-600 px-4 py-2 text-[13px] font-medium text-white transition hover:bg-emerald-500 disabled:cursor-not-allowed disabled:opacity-40'
                    : 'rounded-md border border-gray-200 bg-white px-4 py-2 text-[13px] font-medium text-gray-700 transition hover:bg-gray-50 disabled:cursor-not-allowed disabled:opacity-40'
                }
              >
                {verifyingKey ? 'Verifying…' : keyVerified ? 'Verified' : 'Verify'}
              </button>
              <button
                type="submit"
                disabled={
                  confirmation.busy ||
                  verifyingKey ||
                  tiersChanged ||
                  !formProvider ||
                  !formApiKey.trim()
                }
                title={tiersChanged ? TIERS_LOCKED : undefined}
                aria-busy={confirmation.savingKey === 'add key' || undefined}
                className="rounded-md bg-gray-900 px-4 py-2 text-[13px] font-medium text-white transition hover:bg-gray-700 disabled:cursor-not-allowed disabled:opacity-40"
              >
                {confirmation.savingKey === 'add key' ? 'Adding…' : 'Add key'}
              </button>
            </div>
          </form>
        ) : null}
      </div>
      {confirmation.dialog}
    </div>
  );
}
