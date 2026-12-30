'use client';

import Link from 'next/link';
import { organizationPagesHref } from '@/components/features/admin/organizations/organizationStatus';
import { useRef, useState, type ReactNode } from 'react';
import { EditBar } from '@/components/features/admin/confirm/EditBar';
import {
  ReauthPassword,
  useConfirmsWithoutPassword,
} from '@/components/features/admin/confirm/ReauthPassword';
import { useSpendAdminSso } from '@/components/features/admin/confirm/adminSsoReauth';
import type { ConfirmAction } from '@/components/features/admin/confirm/useConfirmAction';
import { useMoney } from '@/lib/hooks/useMoney';
import { copyToClipboard } from '@/lib/utils/clipboard';
import { moneyAmount, moneyCurrency } from '@/lib/utils/money';
import { relTime } from '@/lib/utils/formatTime';
import { hasRole } from '@/components/providers/AuthProvider';
import { Select } from '@/components/ui/Select';
import {
  getUserDetail,
  removeUserPhone,
  resetUserTwoFactor,
  rotateServiceAccountKey,
} from '@/lib/api/admin';
import type {
  AdminModelVisibilityItem,
  AdminUser,
  UpdateUserData,
  UserDetail,
  UserSsoIdentity,
} from '@/lib/api/admin';
import { useLeaveGuard } from '../useLeaveGuard';
import { useReports } from '@/report-ui/useReports';
import { UserProjects } from './UserProjects';
import { UserRecentRequests } from './UserRecentRequests';
import { UserActiveHours } from './UserActiveHours';
import { UserTagsSection } from './UserTagsSection';
import { TIER_LABELS } from './filters/TierFilter';
import {
  BUTTON_DANGER,
  BUTTON_PRIMARY,
  BUTTON_SECONDARY,
  CONTROL,
  FIELD_LABEL,
  SECTION,
} from './ui';

const ROLE_OPTIONS = (['free', 'pro', 'internal', 'admin'] as const).map((role) => ({
  value: role,
  label: TIER_LABELS[role],
}));

export { relTime };

function shortDate(s: string | null): string {
  if (!s) return '—';
  return new Date(s).toLocaleDateString('en-US', {
    year: 'numeric',
    month: 'short',
    day: 'numeric',
  });
}

interface ActivityStatsData {
  avg_turns: number | null;
  avg_user_turns: number | null;
  ask_question_fraction: number | null;
}

function hasActivityStats(d: ActivityStatsData): boolean {
  return d.avg_turns != null || d.avg_user_turns != null || d.ask_question_fraction != null;
}

/** Small "note" glyph shared by the admin-note card and the table row marker. */
export function NoteIcon({ className = '' }: { className?: string }) {
  return (
    <svg className={className} viewBox="0 0 20 20" fill="currentColor" aria-hidden="true">
      <path d="M5.433 13.917l1.262-3.155A4 4 0 017.58 9.42l6.92-6.918a2.121 2.121 0 013 3l-6.92 6.918c-.383.383-.84.685-1.343.886l-3.154 1.262a.5.5 0 01-.65-.65z" />
      <path d="M3.5 5.75c0-.69.56-1.25 1.25-1.25H10A.75.75 0 0010 3H4.75A2.75 2.75 0 002 5.75v9.5A2.75 2.75 0 004.75 18h9.5A2.75 2.75 0 0017 15.25V10a.75.75 0 00-1.5 0v5.25c0 .69-.56 1.25-1.25 1.25h-9.5c-.69 0-1.25-.56-1.25-1.25v-9.5z" />
    </svg>
  );
}

/** One figure in a stat strip: label, value and an optional caption. */
function Stat({ label, value, sub }: { label: string; value: string; sub?: string }) {
  return (
    <div className="min-w-0 bg-white px-4 py-3">
      <div className="text-[11px] font-medium text-gray-500">{label}</div>
      <div className="mt-0.5 truncate text-[18px] font-semibold tabular-nums text-gray-900">
        {value}
      </div>
      {sub && <div className="text-[11px] tabular-nums text-gray-500">{sub}</div>}
    </div>
  );
}

/**
 * All-time turn averages and ask-question share for a user. Computing them
 * scans the user's entire api_logs history, so this stays collapsed behind a
 * button by default and fetches on demand (mirroring the automation-score and
 * usage-insights panels). If the parent's detail already carries the values
 * (e.g. a prior opt-in fetch), they render immediately.
 */
function ActivityStats({ userId, initial }: { userId: string; initial: ActivityStatsData }) {
  const [data, setData] = useState<ActivityStatsData | null>(
    hasActivityStats(initial) ? initial : null,
  );
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(false);

  const compute = async () => {
    setLoading(true);
    setError(false);
    try {
      const d = await getUserDetail(userId, { includeActivityStats: true });
      setData({
        avg_turns: d.avg_turns,
        avg_user_turns: d.avg_user_turns,
        ask_question_fraction: d.ask_question_fraction,
      });
    } catch {
      setError(true);
    } finally {
      setLoading(false);
    }
  };

  if (!data) {
    return (
      <div className="flex items-center justify-between gap-3 border-t border-gray-100 px-4 py-2.5">
        <div>
          <div className="text-[11px] font-medium text-gray-500">Activity stats</div>
          <p className="text-[11px] text-gray-500">
            All-time avg turns &amp; ask-question share — computed on demand.
          </p>
          {error && <p className="text-[11px] text-red-500">Failed to compute. Try again.</p>}
        </div>
        <button onClick={compute} disabled={loading} className={`${BUTTON_SECONDARY} shrink-0`}>
          {loading && (
            <span className="h-3 w-3 animate-spin rounded-full border-2 border-gray-200 border-t-gray-900" />
          )}
          {loading ? 'Computing…' : 'Compute activity stats'}
        </button>
      </div>
    );
  }

  return (
    <div className="grid grid-cols-3 gap-px border-t border-gray-100 bg-gray-100">
      <Stat
        label="Avg turns"
        value={data.avg_turns != null ? data.avg_turns.toFixed(1) : '—'}
        sub="per request"
      />
      <Stat
        label="Avg user turns"
        value={data.avg_user_turns != null ? data.avg_user_turns.toFixed(1) : '—'}
        sub="per request"
      />
      <Stat
        label="Ask-question"
        value={
          data.ask_question_fraction != null
            ? `${(data.ask_question_fraction * 100).toFixed(0)}%`
            : '—'
        }
        sub="of opening turns"
      />
    </div>
  );
}

/** What an admin can change in the account-settings card, as the editor holds it. */
interface AccountDraft {
  role: string;
  quota: string;
  maxConcurrent: string;
  disabledModels: string[];
}

/**
 * The daily quota as the editor holds it, in the detail's own currency. Empty
 * for a key without one, which the gateway holds to its default.
 */
function savedQuota(detail: UserDetail): string {
  return moneyAmount(detail, 'quota_daily')?.toString() ?? '';
}

function savedAccount(detail: UserDetail): AccountDraft {
  return {
    role: detail.role || 'free',
    quota: savedQuota(detail),
    maxConcurrent: detail.max_concurrent_requests?.toString() ?? '',
    disabledModels: [...(detail.disabled_models ?? [])].sort(),
  };
}

const quotaLabel = (detail: UserDetail) => `Daily quota (${moneyCurrency(detail)})`;

/**
 * Why a changed daily quota cannot be sent, or `null`. The API takes an amount
 * from 0 up (0 is a deliberate "no spend"); an emptied field is not a number,
 * and `Number('')` would otherwise send it as 0.
 */
function quotaError(detail: UserDetail, draft: AccountDraft): string | null {
  if (draft.quota === savedAccount(detail).quota) return null;
  const raw = draft.quota.trim();
  if (raw === '') {
    return `Enter a daily quota in ${moneyCurrency(detail)}. Use 0 to allow no spend.`;
  }
  const value = Number(raw);
  if (!Number.isFinite(value) || value < 0) return 'Enter a daily quota of 0 or more.';
  return null;
}

/** Why a changed concurrency limit cannot be sent, or `null`. Empty is the role's default. */
function maxConcurrentError(detail: UserDetail, draft: AccountDraft): string | null {
  if (draft.maxConcurrent === savedAccount(detail).maxConcurrent) return null;
  const raw = draft.maxConcurrent.trim();
  if (raw === '' || (Number.isInteger(Number(raw)) && Number(raw) >= 1)) return null;
  return 'Enter a whole number from 1, or leave it empty.';
}

/** The PATCH body for what the draft changes; empty for a no-op. An invalid limit is left out. */
function accountPatch(detail: UserDetail, draft: AccountDraft): UpdateUserData {
  const saved = savedAccount(detail);
  const patch: UpdateUserData = {};
  if (draft.role !== saved.role) patch.role = draft.role;
  if (draft.quota !== saved.quota && quotaError(detail, draft) === null) {
    // The native amount, in the currency the detail was read in.
    patch.quota_daily_cost = Number(draft.quota.trim());
    patch.currency = moneyCurrency(detail);
  }
  const nextDisabledModels = [...draft.disabledModels].sort();
  if (JSON.stringify(nextDisabledModels) !== JSON.stringify(saved.disabledModels)) {
    patch.disabled_models = nextDisabledModels;
  }
  if (draft.maxConcurrent !== saved.maxConcurrent && maxConcurrentError(detail, draft) === null) {
    const raw = draft.maxConcurrent.trim();
    patch.max_concurrent_requests = raw === '' ? null : Number(raw);
  }
  return patch;
}

/** How many changes a patch makes: each field once, and each model whose access changes. */
function countChanges(detail: UserDetail, patch: UpdateUserData): number {
  const fields = [patch.role, patch.quota_daily_cost, patch.max_concurrent_requests].filter(
    (value) => value !== undefined,
  ).length;
  if (patch.disabled_models === undefined) return fields;
  const before = new Set(savedAccount(detail).disabledModels);
  const after = new Set(patch.disabled_models);
  const models = [...new Set([...before, ...after])].filter(
    (modelId) => before.has(modelId) !== after.has(modelId),
  );
  return fields + models.length;
}

/**
 * Role, limits and model access for an active user, edited in place. The
 * changes are drafts until Save sends them as one update.
 */
function AccountSettings({
  detail,
  availableModels,
  confirmation,
  onSave,
}: {
  detail: UserDetail;
  availableModels: AdminModelVisibilityItem[];
  confirmation: ConfirmAction;
  onSave: (patch: UpdateUserData) => Promise<void>;
}) {
  // Only the fields the administrator has changed; the others show the saved values.
  const [draft, setDraft] = useState<Partial<AccountDraft>>({});
  const [saveError, setSaveError] = useState<string | null>(null);
  // A higher role, or a lower one for an administrator, is confirmed with the
  // administrator's password.
  const password = useRef('');
  // An administrator with an authenticator app confirms with its code instead.
  const withoutPassword = useConfirmsWithoutPassword();
  const spendSso = useSpendAdminSso();
  const busy = confirmation.busy;
  const current: AccountDraft = { ...savedAccount(detail), ...draft };
  const patch = accountPatch(detail, current);
  const changes = countChanges(detail, patch);
  const invalidQuota = quotaError(detail, current);
  const invalidMaxConcurrent = maxConcurrentError(detail, current);
  const blocked = invalidQuota
    ? 'Fix the daily quota before saving.'
    : invalidMaxConcurrent
      ? 'Fix the concurrency limit before saving.'
      : null;
  // An invalid limit is still an unsaved change: the bar says why it cannot be saved.
  const changeCount = changes + (invalidQuota ? 1 : 0) + (invalidMaxConcurrent ? 1 : 0);
  useLeaveGuard(changeCount);

  const change = (next: Partial<AccountDraft>) => {
    setSaveError(null);
    setDraft((prev) => {
      const updated = { ...prev, ...next };
      const saved = savedAccount(detail);
      // Reverted fields follow later refetches like untouched fields.
      for (const key of Object.keys(updated) as (keyof AccountDraft)[]) {
        if (JSON.stringify(updated[key]) === JSON.stringify(saved[key])) delete updated[key];
      }
      return updated;
    });
  };

  const toggleDisabledModel = (modelId: string) => {
    change({
      disabledModels: current.disabledModels.includes(modelId)
        ? current.disabledModels.filter((value) => value !== modelId)
        : [...current.disabledModels, modelId].sort(),
    });
  };

  const cancel = () => {
    if (busy) return;
    setSaveError(null);
    setDraft({});
  };

  const save = async () => {
    if (blocked || changes === 0) return;
    const pendingPatch = patch;
    setSaveError(null);
    const raisedRole = pendingPatch.role;
    if (raisedRole !== undefined && !hasRole(savedAccount(detail).role, raisedRole)) {
      // A higher role reaches more models and reserved keys, and an admin
      // everything: the backend asks for the password, which the admin token
      // cannot give.
      password.current = '';
      const account = detail.email || detail.login_name || detail.phone || detail.id;
      confirmation.request({
        key: 'account settings',
        title: `Give ${account} the ${raisedRole} role?`,
        confirmLabel: 'Save changes',
        busyLabel: 'Saving…',
        tone: raisedRole === 'admin' ? 'danger' : 'default',
        body: (
          <div className="space-y-2">
            <p>
              {raisedRole === 'admin'
                ? 'An administrator can change every setting and every account, and keeps that access until the role is taken away.'
                : `The ${raisedRole} role reaches more models and the provider keys reserved for it.`}
              {withoutPassword ? null : ' Confirm with your password.'}
            </p>
            <ReauthPassword valueRef={password} label="Your password" />
          </div>
        ),
        run: async () => {
          const given = password.current;
          if (!given && !withoutPassword)
            throw new Error('Enter your password to raise this role.');
          await spendSso(() => onSave({ ...pendingPatch, ...(given ? { password: given } : {}) }));
          password.current = '';
          setDraft({});
        },
      });
      return;
    }
    if (
      pendingPatch.role !== undefined &&
      pendingPatch.role !== 'admin' &&
      savedAccount(detail).role === 'admin'
    ) {
      // Taking the admin role away decides who administers, as giving it
      // does: the backend asks the signed-in administrator to confirm, which
      // the admin token cannot.
      password.current = '';
      const account = detail.email || detail.login_name || detail.phone || detail.id;
      confirmation.request({
        key: 'account settings',
        title: `Take the admin role from ${account}?`,
        confirmLabel: 'Save changes',
        busyLabel: 'Saving…',
        tone: 'danger',
        body: (
          <div className="space-y-2">
            <p>
              The account can no longer change settings or other accounts.
              {withoutPassword ? null : ' Confirm with your password.'}
            </p>
            <ReauthPassword valueRef={password} label="Your password" />
          </div>
        ),
        run: async () => {
          const given = password.current;
          if (!given && !withoutPassword)
            throw new Error('Enter your password to take the admin role away.');
          // '' says a code or a fresh single sign-on confirms instead of a password.
          await spendSso(() => onSave({ ...pendingPatch, password: withoutPassword ? '' : given }));
          password.current = '';
          setDraft({});
        },
      });
      return;
    }
    const failure = await confirmation.perform({
      key: 'account settings',
      run: async () => {
        await onSave(pendingPatch);
        setDraft({});
      },
    });
    setSaveError(failure);
  };

  return (
    <section
      aria-label="Account settings"
      className={`${SECTION} space-y-4 ${changeCount > 0 ? 'border-gray-400 shadow-sm' : ''}`}
    >
      <div className={FIELD_LABEL}>Account settings</div>

      <div className="flex flex-wrap items-start gap-3">
        <label className="block">
          <div className="mb-1 text-[11px] font-medium text-gray-500">Role</div>
          {/* A choice only changes the draft. */}
          <Select
            aria-label="Role"
            value={current.role}
            onValueChange={(role) => change({ role })}
            options={ROLE_OPTIONS}
            disabled={busy}
            className="w-28"
          />
        </label>
        {detail.has_key && (
          <label className="block">
            <div className="mb-1 text-[11px] font-medium text-gray-500">{quotaLabel(detail)}</div>
            {/* Text, not a number field: that one reads a typo as empty. */}
            <input
              type="text"
              inputMode="decimal"
              value={current.quota}
              onChange={(e) => change({ quota: e.target.value })}
              disabled={busy}
              placeholder="Default"
              aria-invalid={invalidQuota ? true : undefined}
              aria-describedby={invalidQuota ? 'account-quota-error' : undefined}
              className={`${CONTROL} w-28`}
            />
            {invalidQuota ? (
              <p id="account-quota-error" className="mt-1 text-[11px] text-red-600">
                {invalidQuota}
              </p>
            ) : null}
          </label>
        )}
        <label className="block">
          <div className="mb-1 text-[11px] font-medium text-gray-500">Max concurrent</div>
          <input
            type="text"
            inputMode="numeric"
            value={current.maxConcurrent}
            onChange={(e) => change({ maxConcurrent: e.target.value })}
            disabled={busy}
            placeholder="Role default"
            aria-invalid={invalidMaxConcurrent ? true : undefined}
            aria-describedby={invalidMaxConcurrent ? 'account-concurrency-error' : undefined}
            className={`${CONTROL} w-28`}
          />
          {invalidMaxConcurrent ? (
            <p id="account-concurrency-error" className="mt-1 text-[11px] text-red-600">
              {invalidMaxConcurrent}
            </p>
          ) : null}
        </label>
      </div>

      {availableModels.length > 0 && (
        <div className="space-y-2" data-testid="disabled-models-panel">
          <div>
            <div className="text-[11px] font-medium text-gray-500">Model access</div>
            <p className="mt-0.5 text-[12px] text-gray-500">
              Disabled models stay hidden for this user even if their role would normally allow
              them. Models above the user&apos;s role are locked and cannot be enabled here.
            </p>
          </div>
          <div className="grid gap-1.5 sm:grid-cols-2">
            {availableModels.map((model) => {
              const roleLocked = !hasRole(current.role, model.effective_required_role);
              const isDisabled = current.disabledModels.includes(model.model_id);
              if (roleLocked) {
                return (
                  <label
                    key={model.model_id}
                    className="flex cursor-not-allowed items-center gap-2 rounded-md border border-gray-200 bg-gray-50 px-3 py-1.5 text-[12px] text-gray-500"
                  >
                    <input
                      type="checkbox"
                      checked={false}
                      disabled
                      readOnly
                      className="cursor-not-allowed"
                      aria-label={`${model.model_id} requires ${model.effective_required_role} role`}
                    />
                    <span className="truncate font-medium text-gray-500">{model.model_id}</span>
                    <span className="ml-auto shrink-0 text-[10px] font-semibold text-gray-500">
                      requires {model.effective_required_role}
                    </span>
                  </label>
                );
              }
              return (
                <label
                  key={model.model_id}
                  className={`flex cursor-pointer items-center gap-2 rounded-md border px-3 py-1.5 text-[12px] transition ${
                    isDisabled
                      ? 'border-red-200 bg-red-50 text-gray-500'
                      : 'border-gray-200 bg-white text-gray-700 hover:border-gray-300'
                  }`}
                >
                  <input
                    type="checkbox"
                    checked={!isDisabled}
                    onChange={() => toggleDisabledModel(model.model_id)}
                    disabled={busy}
                    aria-label={`Allow ${model.model_id}`}
                  />
                  <span
                    className={`truncate font-medium ${
                      isDisabled ? 'text-gray-500 line-through' : 'text-gray-900'
                    }`}
                  >
                    {model.model_id}
                  </span>
                  {isDisabled && (
                    <span className="ml-auto shrink-0 text-[10px] font-semibold text-red-500">
                      disabled
                    </span>
                  )}
                </label>
              );
            })}
          </div>
        </div>
      )}

      {/* The write flow is the table's: only this save makes the bar busy. */}
      <EditBar
        target="account settings"
        changeCount={changeCount}
        onCancel={cancel}
        onSave={() => void save()}
        busy={confirmation.savingKey === 'account settings'}
        held={confirmation.busy}
        error={saveError}
        blocked={blocked}
        inPlace
      />
    </section>
  );
}

/**
 * One free-text setting (the admin note, the suspension message): edited in
 * place and written by Save. A value is trimmed, and an empty one clears it.
 */
function TextSetting({
  name,
  target,
  saved,
  confirmation,
  onSave,
  header,
  emptyText,
  placeholder,
  rows,
  className,
}: {
  /** The field's name, as its label. */
  name: string;
  /** What the Save / Discard buttons name, e.g. "admin note". */
  target: string;
  saved: string | null;
  confirmation: ConfirmAction;
  onSave: (next: string | null) => Promise<void>;
  header: ReactNode;
  /** What an empty value means, shown under the field while it is empty. */
  emptyText: string;
  placeholder: string;
  rows: number;
  className: string;
}) {
  // `null` until the administrator types; the field then shows the draft.
  const [draft, setDraft] = useState<{ value: string; saved: string | null } | null>(null);
  const [saveError, setSaveError] = useState<string | null>(null);
  const busy = confirmation.busy;
  // Keep typed whitespace so a word can be appended, but a reverted draft must
  // stop shadowing the saved value when another section refreshes the detail.
  const hasDraftChange = draft !== null && (draft.value.trim() || null) !== (draft.saved ?? null);
  const value = draft && (hasDraftChange || draft.saved === saved) ? draft.value : (saved ?? '');
  const next = value.trim() ? value.trim() : null;
  const changed = draft !== null && next !== (saved ?? null);
  useLeaveGuard(changed ? 1 : 0);

  const cancel = () => {
    if (busy) return;
    setDraft(null);
    setSaveError(null);
  };

  const save = async () => {
    if (!changed) return;
    const pending = next;
    setSaveError(null);
    const failure = await confirmation.perform({
      key: target,
      run: async () => {
        await onSave(pending);
        setDraft(null);
      },
    });
    setSaveError(failure);
  };

  return (
    <section className={`${className} ${changed ? 'shadow-sm' : ''}`}>
      {header}
      <textarea
        value={value}
        onChange={(e) => {
          setDraft({ value: e.target.value, saved });
          setSaveError(null);
        }}
        disabled={busy}
        rows={rows}
        maxLength={2000}
        placeholder={placeholder}
        aria-label={name}
        className="block w-full resize-y rounded-md border border-gray-300 bg-white px-3 py-2 text-[13px] leading-relaxed text-gray-800 placeholder:text-gray-500 focus:border-gray-500 focus:outline-none disabled:opacity-60"
      />
      <div className="flex items-start justify-between gap-3 text-[11px] text-gray-500">
        <span>{next === null ? emptyText : null}</span>
        <span className="shrink-0 tabular-nums">{value.length} / 2000</span>
      </div>
      {/* The write flow is the table's: only this save makes the bar busy. */}
      <EditBar
        target={target}
        changeCount={changed ? 1 : 0}
        onCancel={cancel}
        onSave={() => void save()}
        busy={confirmation.savingKey === target}
        held={confirmation.busy}
        error={saveError}
        inPlace
      />
    </section>
  );
}

/**
 * The identities that can sign in to the account through an identity provider,
 * each with the one thing an administrator can do to it: unlink it. That is
 * how a wrong link is undone, and how an account whose identity at the same
 * provider changed is freed to link the new one. Linking is the owner's alone:
 * it takes a sign-in at the provider.
 */
function SingleSignOn({
  detail,
  confirmation,
  onUnlink,
}: {
  detail: UserDetail;
  confirmation: ConfirmAction;
  onUnlink: (identityId: string, password?: string) => Promise<void>;
}) {
  // Unlinking is confirmed like a higher role: with the administrator's
  // password, or with a code when they have an authenticator app.
  const password = useRef('');
  const withoutPassword = useConfirmsWithoutPassword();
  const spendSso = useSpendAdminSso();
  const identities = detail.sso_identities;
  if (identities.length === 0) return null;
  const account = detail.email || detail.login_name || detail.phone || detail.id;

  const requestUnlink = (identity: UserSsoIdentity) => {
    password.current = '';
    confirmation.request({
      key: 'single sign-on',
      title: `Unlink ${identity.provider_name} from ${account}?`,
      confirmLabel: 'Unlink',
      busyLabel: 'Unlinking…',
      tone: 'danger',
      body: (
        <div className="space-y-2">
          <p>
            {identity.email ?? 'This identity'} will no longer sign in to this account through{' '}
            {identity.provider_name}. Sessions and API keys stay as they are: suspend the account to
            cut off access.
          </p>
          <p>
            An account with no password will have no way to sign in until it resets its password.
          </p>
          {withoutPassword ? null : <p>Confirm with your password.</p>}
          <ReauthPassword valueRef={password} label="Your password" />
        </div>
      ),
      run: async () => {
        const given = password.current;
        if (!given && !withoutPassword)
          throw new Error('Enter your password to unlink this identity.');
        await spendSso(() => onUnlink(identity.id, given || undefined));
        password.current = '';
      },
    });
  };

  return (
    <section aria-label="Single sign-on" className={`${SECTION} space-y-3`}>
      <div className={FIELD_LABEL}>Single sign-on</div>
      <ul className="divide-y divide-gray-100">
        {identities.map((identity) => (
          <li
            key={identity.id}
            className="flex flex-wrap items-center justify-between gap-3 py-2.5 first:pt-0 last:pb-0"
          >
            <div className="min-w-0">
              <div className="truncate text-[13px] font-medium text-gray-900">
                {identity.provider_name}
              </div>
              <div className="truncate text-[12px] text-gray-600">{identity.email ?? '—'}</div>
              <div className="text-[11px] text-gray-500">
                Connected {shortDate(identity.linked_at)} · Last sign-in{' '}
                {relTime(identity.last_login_at)}
              </div>
            </div>
            <button
              type="button"
              onClick={() => requestUnlink(identity)}
              disabled={confirmation.busy}
              aria-label={`Unlink ${identity.provider_name}`}
              className={`${BUTTON_DANGER} shrink-0`}
            >
              Unlink
            </button>
          </li>
        ))}
      </ul>
    </section>
  );
}

interface UserDetailPanelProps {
  user: AdminUser;
  detail: UserDetail;
  availableModels: AdminModelVisibilityItem[];
  /** The table's one write flow; every write in this panel goes through it. */
  confirmation: ConfirmAction;
  /** Write a change to this user, then show the saved values. Throws on failure. */
  onUpdate: (patch: UpdateUserData) => Promise<void>;
  /** Unlink one single sign-on identity, then show what is left. Throws on failure. */
  onUnlinkSsoIdentity: (identityId: string, password?: string) => Promise<void>;
  // Lifecycle actions: Suspend and the deletes ask first; Reactivate and Resume act at
  // once, but for an account with a role above free, which they ask to confirm (and
  // when the gateway asks). Every one of them asks an administrator to confirm.
  onSuspend: (user: AdminUser) => void;
  onReactivate: (user: AdminUser) => void;
  onResume: (user: AdminUser) => void;
  onRequestDelete: (user: AdminUser) => void;
  onRequestHardDelete: (user: AdminUser) => void;
  /** Re-read this user after its user tags changed. */
  onTagsChanged?: () => Promise<void>;
  /** Re-read this user after its API key was rotated. */
  onKeyRotated?: () => Promise<void>;
  /** Re-read this user after its mobile number was removed. */
  onPhoneRemoved?: () => Promise<void>;
}

/**
 * The way back in for someone who lost the device their authenticator app is
 * on: another administrator removes it, and the account adds one again.
 */
function TwoFactorReset({
  detail,
  confirmation,
}: {
  detail: UserDetail;
  confirmation: ConfirmAction;
}) {
  const [removed, setRemoved] = useState(false);
  const password = useRef('');
  const withoutPassword = useConfirmsWithoutPassword();
  const spendSso = useSpendAdminSso();
  if (removed) return null;
  const account = detail.email || detail.login_name || detail.phone || detail.id;

  const request = () => {
    password.current = '';
    confirmation.request({
      title: `Remove the authenticator app of ${account}?`,
      confirmLabel: 'Remove',
      busyLabel: 'Removing…',
      tone: 'danger',
      body: (
        <div className="space-y-2">
          <p>
            Its codes and recovery codes stop working. The account signs in with its password and
            adds an authenticator app again in Settings; where administrators must have one, an
            administrator has no administrator access until then.
            {withoutPassword ? null : ' Confirm with your password.'}
          </p>
          <ReauthPassword valueRef={password} label="Your password" />
        </div>
      ),
      run: async () => {
        const given = password.current;
        if (!given && !withoutPassword)
          throw new Error('Enter your password to remove the authenticator.');
        await spendSso(() => resetUserTwoFactor(detail.id, given || undefined));
        password.current = '';
        setRemoved(true);
      },
    });
  };

  return (
    <div className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-gray-200 bg-white px-4 py-3">
      <div>
        <div className="text-[11px] font-medium uppercase tracking-wide text-gray-500">
          Two-factor authentication
        </div>
        <p className="text-[12px] text-gray-500">
          This account has an authenticator app. Remove it if they lost the device.
        </p>
      </div>
      <button
        type="button"
        onClick={request}
        disabled={confirmation.busy}
        className={BUTTON_DANGER}
      >
        Remove authenticator
      </button>
    </div>
  );
}

/**
 * A mobile number signs its account in with a code alone. Another
 * administrator removes one the owner lost, or one bound from a session that
 * was not theirs. Only the number goes: suspend the account to cut off access.
 */
function PhoneRemoval({
  detail,
  confirmation,
  onRemoved,
}: {
  detail: UserDetail;
  confirmation: ConfirmAction;
  onRemoved?: () => Promise<void>;
}) {
  const [removed, setRemoved] = useState(false);
  const password = useRef('');
  const withoutPassword = useConfirmsWithoutPassword();
  const spendSso = useSpendAdminSso();
  if (removed || !detail.phone) return null;
  const phone = detail.phone;
  const account = detail.email || detail.login_name || detail.id;

  const request = () => {
    password.current = '';
    confirmation.request({
      title: `Remove the mobile number of ${account}?`,
      confirmLabel: 'Remove',
      busyLabel: 'Removing…',
      tone: 'danger',
      body: (
        <div className="space-y-2">
          <p>
            {phone} stops signing in to this account. Its sessions and API keys stay, so suspend the
            account to cut off access; an account with no password or single sign-on has no way in
            until it is given one.
            {withoutPassword ? null : ' Confirm with your password.'}
          </p>
          <ReauthPassword valueRef={password} label="Your password" />
        </div>
      ),
      run: async () => {
        const given = password.current;
        if (!given && !withoutPassword)
          throw new Error('Enter your password to remove the mobile number.');
        await spendSso(() => removeUserPhone(detail.id, given || undefined));
        password.current = '';
        setRemoved(true);
        await onRemoved?.();
      },
    });
  };

  return (
    <div className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-gray-200 bg-white px-4 py-3">
      <div>
        <div className="text-[13px] font-medium text-gray-900">Mobile number</div>
        <p className="text-[12px] text-gray-400">
          {phone} signs in to this account with a code. Remove it if they lost the number or did not
          add it.
        </p>
      </div>
      <button
        type="button"
        onClick={request}
        disabled={confirmation.busy}
        className={BUTTON_DANGER}
      >
        Remove mobile number
      </button>
    </div>
  );
}

/**
 * A service account's API key. Nobody signs in to a service account, so an
 * administrator is the only one who can rotate its key: the key keeps its
 * limits and history, the old secret stops working at once, and the new one
 * is shown here once.
 */
function ServiceAccountKey({
  detail,
  confirmation,
  onRotated,
}: {
  detail: UserDetail;
  confirmation: ConfirmAction;
  onRotated?: () => Promise<void>;
}) {
  const password = useRef('');
  const withoutPassword = useConfirmsWithoutPassword();
  const spendSso = useSpendAdminSso();
  const [issued, setIssued] = useState<{ apiKey: string; oldPrefix: string } | null>(null);
  const [copied, setCopied] = useState<boolean | null>(null);
  const account = detail.login_name || detail.email || detail.id;

  const request = () => {
    password.current = '';
    confirmation.request({
      title: `Rotate the API key of ${account}?`,
      confirmLabel: 'Rotate key',
      busyLabel: 'Rotating…',
      tone: 'danger',
      body: (
        <div className="space-y-2">
          <p>
            The current key{detail.key_prefix ? ` (${detail.key_prefix}…)` : ''} stops working at
            once, and whatever uses it gets 401 until it has the new one. The key keeps its limits
            and history. The new key is shown once.
            {withoutPassword ? null : ' Confirm with your password.'}
          </p>
          <ReauthPassword valueRef={password} label="Your password" />
        </div>
      ),
      run: async () => {
        const given = password.current;
        if (!given && !withoutPassword) throw new Error('Enter your password to rotate this key.');
        const result = await spendSso(() =>
          rotateServiceAccountKey(detail.id, {
            keyPrefix: detail.key_prefix,
            password: given || undefined,
          }),
        );
        password.current = '';
        setCopied(null);
        setIssued({ apiKey: result.api_key, oldPrefix: result.old_key_prefix });
        await onRotated?.();
      },
    });
  };

  return (
    <section aria-label="Service account key" className={`${SECTION} space-y-3`}>
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <div className={FIELD_LABEL}>Service account key</div>
          <p className="text-[12px] text-gray-500">
            {detail.has_key
              ? `Active key ${detail.key_prefix ? `${detail.key_prefix}…` : ''}. Rotate it if it leaked or on schedule.`
              : 'This account has no active key.'}
          </p>
        </div>
        {detail.has_key && (
          <button
            type="button"
            onClick={request}
            disabled={confirmation.busy}
            className={`${BUTTON_DANGER} shrink-0`}
          >
            Rotate key
          </button>
        )}
      </div>
      {issued && (
        <div
          role="status"
          className="space-y-2 rounded-md border border-amber-200 bg-amber-50 p-3 text-[12px] text-amber-900"
        >
          <p>
            New key issued; {issued.oldPrefix}… no longer works. Save it now: it is not shown again.
          </p>
          <div className="flex items-center gap-2">
            <code
              aria-label="New API key"
              className="min-w-0 flex-1 select-all break-all rounded bg-white px-2 py-1.5 font-mono text-[12px] text-gray-900"
            >
              {issued.apiKey}
            </code>
            <button
              type="button"
              className={`${BUTTON_SECONDARY} shrink-0`}
              onClick={() => void copyToClipboard(issued.apiKey).then(setCopied)}
            >
              {copied === null ? 'Copy' : copied ? 'Copied' : 'Copy failed'}
            </button>
            <button
              type="button"
              className={`${BUTTON_SECONDARY} shrink-0`}
              onClick={() => setIssued(null)}
            >
              Done
            </button>
          </div>
        </div>
      )}
    </section>
  );
}

export function UserDetailPanel(props: UserDetailPanelProps) {
  const { automation, insights, portraits } = useReports();
  const money = useMoney();
  const {
    user: u,
    detail,
    availableModels,
    confirmation,
    onUpdate,
    onUnlinkSsoIdentity,
    onSuspend,
    onReactivate,
    onResume,
    onRequestDelete,
    onRequestHardDelete,
    onTagsChanged,
    onKeyRotated,
    onPhoneRemoved,
  } = props;
  const busy = confirmation.busy;

  // Account facts the list row has no room for.
  const facts: Array<[string, string]> = [
    ['ID', u.id],
    ['Joined', shortDate(detail.created_at)],
    ['Last login', relTime(detail.last_login_at)],
    ['API key', detail.has_key ? (detail.key_prefix ? `${detail.key_prefix}…` : 'yes') : 'none'],
    ['Email', detail.email ? (detail.email_verified ? 'verified' : 'unverified') : '—'],
    ['Two-factor', detail.two_factor_enabled ? 'on' : 'off'],
  ];

  return (
    <div className="space-y-4">
      {/* Signup reason — surfaced first and highlighted for users awaiting approval */}
      {u.signup_reason && (
        <div
          className={`rounded-lg border p-4 ${
            u.status === 'pending_approval'
              ? 'border-indigo-200 bg-indigo-50'
              : 'border-gray-200 bg-white'
          }`}
        >
          <div className={FIELD_LABEL}>Signup reason</div>
          <p className="mt-1 whitespace-pre-wrap break-words text-[13px] text-gray-700">
            {u.signup_reason}
          </p>
        </div>
      )}

      {/* Overview: account facts, usage figures and the on-demand activity stats */}
      <div className="overflow-hidden rounded-lg border border-gray-200 bg-white">
        <div className="flex flex-wrap gap-x-5 gap-y-1 border-b border-gray-100 bg-gray-50/60 px-4 py-2 text-[12px]">
          {facts.map(([k, v]) => (
            <div key={k} className="flex min-w-0 items-center gap-1.5">
              <span className="text-gray-500">{k}</span>
              <span className="truncate font-medium text-gray-700">{v}</span>
            </div>
          ))}
        </div>
        <div className="grid grid-cols-2 gap-px bg-gray-100 sm:grid-cols-4">
          <Stat
            label="Today"
            value={money.value(detail, 'usage_today', { maximumFractionDigits: 2 })}
            sub={`${detail.usage_today_requests} req`}
          />
          <Stat
            label="This month"
            value={money.value(detail, 'usage_month', { maximumFractionDigits: 2 })}
            sub={`${detail.usage_month_requests} req`}
          />
          <Stat label="Last active" value={relTime(detail.last_request_at)} />
          <Stat
            label="Quota"
            value={
              money.amount(detail, 'quota_daily') != null
                ? `${money.value(detail, 'quota_daily')}/d`
                : '—'
            }
            sub={
              // The account's own quota; its user tags may hold it lower.
              detail.tag_limits.quota_daily_cost != null
                ? `tags: ≤ ${money.format(Number(detail.tag_limits.quota_daily_cost), {
                    maximumFractionDigits: 2,
                  })}/d`
                : undefined
            }
          />
        </div>
        {/* All-time activity stats (avg turns, ask-question share) require
            full-history log scans, so they are gated behind a button to keep
            expanding a row fast. The same figures also appear per-row in the
            table above (from the bulk endpoints), so nothing is lost by default. */}
        <ActivityStats userId={u.id} initial={detail} />
        {detail.organization && (
          <div className="flex flex-wrap items-center gap-1.5 border-t border-gray-100 px-4 py-2.5 text-[12px] text-gray-700">
            <span className="mr-1 text-[11px] font-medium text-gray-500">Organization</span>
            <Link
              href={organizationPagesHref(detail.organization.id)}
              prefetch={false}
              className="font-medium text-gray-900 hover:underline"
            >
              {detail.organization.name}
            </Link>
            <span className="text-gray-300" aria-hidden="true">
              ·
            </span>
            <span>
              {detail.organization.role === 'admin' ? 'Organization administrator' : 'Member'}
            </span>
            {detail.organization.status === 'suspended' ? (
              <>
                <span className="text-gray-300" aria-hidden="true">
                  ·
                </span>
                <span className="text-amber-700">
                  {detail.role === 'admin'
                    ? 'Organization suspended: the admin role keeps this account working'
                    : 'Organization suspended: the gateway refuses this account until it is restored'}
                </span>
              </>
            ) : null}
          </div>
        )}
        {detail.models_used.length > 0 && (
          <div className="flex flex-wrap items-center gap-1.5 border-t border-gray-100 px-4 py-2.5">
            <span
              className="mr-1 text-[11px] font-medium text-gray-500"
              title={
                detail.models_used_capped
                  ? 'Models of the newest requests only: this account made more requests in the last 30 days than the list reads.'
                  : undefined
              }
            >
              Models used
              {detail.models_used_capped && (
                <span className="font-normal text-gray-400"> · latest requests</span>
              )}
            </span>
            {detail.models_used.map((m) => (
              <span
                key={m}
                className="rounded-md border border-gray-200 bg-gray-50 px-2 py-0.5 text-[11px] font-medium text-gray-600"
              >
                {m.split('/').pop()}
              </span>
            ))}
          </div>
        )}
      </div>

      <div className="grid gap-4 lg:grid-cols-5">
        <div className="space-y-4 lg:col-span-3">
          {/* Account settings (active users): role, limits and model access share one save. */}
          {u.status === 'active' && (
            <AccountSettings
              detail={detail}
              availableModels={availableModels}
              confirmation={confirmation}
              onSave={onUpdate}
            />
          )}

          {/* User tags. */}
          {u.status !== 'deleted' && (
            <UserTagsSection
              userId={u.id}
              memberships={detail.tag_memberships}
              limits={detail.tag_limits}
              confirmation={confirmation}
              onChanged={onTagsChanged ?? (async () => undefined)}
            />
          )}

          {/* Suspension message — shown to the user on the login page. */}
          {u.status === 'suspended' && (
            <TextSetting
              name="Suspension message"
              target="suspension message"
              saved={detail.suspension_message ?? null}
              confirmation={confirmation}
              onSave={(next) => onUpdate({ suspension_message: next })}
              header={
                <div className="flex items-center gap-2">
                  <div className={FIELD_LABEL}>Suspension message</div>
                  <span className="text-[10px] text-gray-500">Shown to the user at login</span>
                </div>
              }
              emptyText="No message. The user sees the default suspension notice."
              placeholder="Explain why the account is suspended and what the user can do…"
              rows={2}
              className="space-y-2 rounded-lg border border-red-200 bg-red-50/60 p-4"
            />
          )}

          {/* How the account signs in through an identity provider, whatever its status. */}
          <SingleSignOn
            detail={detail}
            confirmation={confirmation}
            onUnlink={onUnlinkSsoIdentity}
          />

          {u.is_service_account && u.status === 'active' && (
            <ServiceAccountKey
              key={`service-key-${u.id}`}
              detail={detail}
              confirmation={confirmation}
              onRotated={onKeyRotated}
            />
          )}

          {detail.two_factor_enabled && (
            <TwoFactorReset key={detail.id} detail={detail} confirmation={confirmation} />
          )}

          {detail.phone && (
            <PhoneRemoval
              key={`phone-${detail.id}`}
              detail={detail}
              confirmation={confirmation}
              onRemoved={onPhoneRemoved}
            />
          )}

          {/* Account lifecycle actions, kept apart from the everyday settings. */}
          {u.status === 'active' && (
            <div className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-gray-200 bg-white px-4 py-3">
              <div>
                <div className="text-[11px] font-medium uppercase tracking-wide text-gray-500">
                  Account access
                </div>
                <p className="text-[12px] text-gray-500">
                  Suspend blocks sign-in and API use; delete revokes keys and sessions.
                </p>
              </div>
              <div className="flex items-center gap-2">
                <button
                  type="button"
                  onClick={() => onSuspend(u)}
                  disabled={busy}
                  className={BUTTON_DANGER}
                >
                  Suspend
                </button>
                <button
                  type="button"
                  onClick={() => onRequestDelete(u)}
                  disabled={busy}
                  className={BUTTON_DANGER}
                >
                  Delete
                </button>
              </div>
            </div>
          )}
          {u.status === 'suspended' && (
            <div className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-gray-200 bg-white px-4 py-3">
              <span className="text-[13px] text-gray-500">This user is suspended.</span>
              <div className="flex items-center gap-2">
                <button
                  type="button"
                  onClick={() => onRequestDelete(u)}
                  disabled={busy}
                  className={BUTTON_DANGER}
                >
                  Delete
                </button>
                <button
                  type="button"
                  onClick={() => onReactivate(u)}
                  disabled={busy}
                  className={BUTTON_PRIMARY}
                >
                  Reactivate
                </button>
              </div>
            </div>
          )}
          {u.status === 'deleted' && (
            <div className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-gray-200 bg-white px-4 py-3">
              <span className="text-[13px] text-gray-500">
                This user has been deleted. Resume restores the account; its API keys stay revoked.
              </span>
              <div className="flex items-center gap-2">
                <button
                  type="button"
                  onClick={() => onRequestHardDelete(u)}
                  disabled={busy}
                  className={BUTTON_DANGER}
                >
                  Permanently Delete
                </button>
                <button
                  type="button"
                  onClick={() => onResume(u)}
                  disabled={busy}
                  className={BUTTON_PRIMARY}
                >
                  Resume
                </button>
              </div>
            </div>
          )}
        </div>

        {/* Admin note — internal annotation editable for every user status. */}
        <div className="lg:col-span-2">
          <TextSetting
            name="Admin note"
            target="admin note"
            saved={detail.admin_note ?? null}
            confirmation={confirmation}
            onSave={(next) => onUpdate({ admin_note: next })}
            header={
              <div className="flex items-center gap-3">
                <div className="flex items-center gap-1.5 text-[11px] font-medium uppercase tracking-wide text-gray-500">
                  <NoteIcon className="h-3.5 w-3.5 text-amber-500" />
                  Admin note
                </div>
                <span className="inline-flex items-center gap-1 text-[11px] text-gray-500">
                  <svg
                    className="h-3 w-3"
                    viewBox="0 0 20 20"
                    fill="currentColor"
                    aria-hidden="true"
                  >
                    <path
                      fillRule="evenodd"
                      d="M10 1a4.5 4.5 0 00-4.5 4.5V9H5a2 2 0 00-2 2v6a2 2 0 002 2h10a2 2 0 002-2v-6a2 2 0 00-2-2h-.5V5.5A4.5 4.5 0 0010 1zm3 8V5.5a3 3 0 10-6 0V9h6z"
                      clipRule="evenodd"
                    />
                  </svg>
                  Admins only
                </span>
              </div>
            }
            emptyText="No note yet. Context for other admins, e.g. why a quota was raised."
            placeholder="Add an internal note about this user…"
            rows={4}
            className={`${SECTION} space-y-3`}
          />
        </div>
      </div>

      {/* These panels are siblings, so their keys must be unique relative
          to each other — keying them all on `u.id` collides and makes React
          duplicate them on re-render (e.g. after a quota save), stacking extra
          copies of each box. Each key is prefixed so it stays unique here while
          still changing per user, which remounts the panels (resetting their
          computed state) when the admin switches to a different user. */}
      {/* The account's projects and the keys in each, read-only. */}
      <UserProjects key={`projects-${u.id}`} userId={u.id} />
      {/* When the account sends requests, by weekday and hour. */}
      <UserActiveHours key={`active-hours-${u.id}`} userId={u.id} />
      {/* On-demand automation score. */}
      {automation && <automation.User key={`automation-${u.id}`} userId={u.id} />}
      {/* The daily scan's portraits of this account. */}
      {portraits && <portraits.User key={`portraits-${u.id}`} userId={u.id} />}
      {/* LLM analysis of this user's requests. */}
      {insights && <insights.User key={`insights-${u.id}`} userId={u.id} />}
      {/* Recent requests made by this user. */}
      <UserRecentRequests key={`recent-${u.id}`} userId={u.id} />
    </div>
  );
}
