'use client';

import { useRef, useState } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import {
  createJoinCode,
  listJoinCodeAccounts,
  listJoinCodes,
  revokeJoinCode,
  type JoinCode,
} from '@/lib/api/admin';
import {
  ReauthPassword,
  useConfirmsWithoutPassword,
} from '@/components/features/admin/confirm/ReauthPassword';
import { useSpendAdminSso } from '@/components/features/admin/confirm/adminSsoReauth';
import { useConfirmAction } from '@/components/features/admin/confirm/useConfirmAction';
import { FIELD_HINT, FORM_LABEL, PILL } from '@/components/features/admin/adminStyles';
import { Select } from '@/components/ui/Select';
import { useAccountToast } from '@/lib/hooks/useAccountToast';
import { copyToClipboard } from '@/lib/utils/clipboard';
import { TagChip } from './TagChip';
import { USER_TAGS_QUERY_KEY, useUserTags } from './hooks/useUserTags';
import { BUTTON_DANGER, BUTTON_PRIMARY, BUTTON_SECONDARY, CONTROL, FIELD_LABEL } from './ui';

const JOIN_CODES_QUERY_KEY = ['admin', 'join-codes'] as const;
const MAX_USES = 1000;
const DEFAULT_DAYS = 30;

const STATUS: Record<JoinCode['status'], { label: string; tone: string }> = {
  live: { label: 'Live', tone: 'bg-emerald-50 text-emerald-700' },
  revoked: { label: 'Revoked', tone: 'bg-gray-100 text-gray-600' },
  tag_deleted: { label: 'Tag deleted', tone: 'bg-gray-100 text-gray-600' },
  expired: { label: 'Expired', tone: 'bg-gray-100 text-gray-600' },
  used_up: { label: 'Used up', tone: 'bg-gray-100 text-gray-600' },
};

/** A date as a date field holds it, in the administrator's time zone. */
function dateField(date: Date): string {
  const two = (value: number) => String(value).padStart(2, '0');
  return `${date.getFullYear()}-${two(date.getMonth() + 1)}-${two(date.getDate())}`;
}

/** The last moment of a date field's day: a code works through the day it names. */
export function endOfDay(day: string): Date {
  return new Date(`${day}T23:59:59`);
}

/** The sign-up link that fills *code* in. After the `#`, so no server logs it. */
export function joinLink(code: string): string {
  return `${window.location.origin}/signup#code=${encodeURIComponent(code)}`;
}

function CopyLine({ label, value }: { label: string; value: string }) {
  const [copied, setCopied] = useState<boolean | null>(null);
  return (
    <div className="flex items-center gap-2">
      <span className="w-10 shrink-0 text-[12px] text-gray-600">{label}</span>
      <code className="min-w-0 flex-1 select-all break-all rounded bg-white px-2 py-1 font-mono text-[12px] text-gray-900">
        {value}
      </code>
      <button
        type="button"
        className={BUTTON_SECONDARY}
        aria-label={`Copy the ${label.toLowerCase()}`}
        onClick={() => void copyToClipboard(value).then(setCopied)}
      >
        {copied === null ? 'Copy' : copied ? 'Copied' : 'Copy failed'}
      </button>
    </div>
  );
}

function JoinCodeAccounts({ codeId }: { codeId: string }) {
  const accounts = useQuery({
    queryKey: [...JOIN_CODES_QUERY_KEY, codeId, 'accounts'],
    queryFn: () => listJoinCodeAccounts(codeId),
  });
  if (accounts.isPending) return <p className="text-[12px] text-gray-500">Loading accounts…</p>;
  if (accounts.isError) {
    return <p className="text-[12px] text-red-600">The accounts could not be loaded.</p>;
  }
  if (accounts.data.length === 0) {
    return <p className="text-[12px] text-gray-500">No account has used this code.</p>;
  }
  return (
    <ul className="max-h-48 space-y-0.5 overflow-y-auto text-[12px] text-gray-700">
      {accounts.data.map((account) => (
        <li key={account.user_id} className="flex flex-wrap gap-x-2">
          <span>{account.email ?? account.user_id}</span>
          {account.user_name && <span className="text-gray-500">{account.user_name}</span>}
          {!account.email_verified && <span className="text-amber-700">address not verified</span>}
          {account.status !== 'active' && <span className="text-gray-500">{account.status}</span>}
        </li>
      ))}
    </ul>
  );
}

/**
 * The Users tab's join codes: make one for a class or a workshop, see how far
 * it is used, and revoke it. Whoever signs up with a live one needs no
 * approval and gets its tag, so making one is confirmed; revoking one is not
 * held up by a password.
 */
export function JoinCodesPanel({ onShowMembers }: { onShowMembers: (tag: string) => void }) {
  const toast = useAccountToast();
  const queryClient = useQueryClient();
  const confirmation = useConfirmAction();
  const password = useRef('');
  const withoutPassword = useConfirmsWithoutPassword();
  const spendSso = useSpendAdminSso();
  const [expanded, setExpanded] = useState(false);
  const [creating, setCreating] = useState(false);
  const [created, setCreated] = useState<(JoinCode & { code: string }) | null>(null);
  const [showing, setShowing] = useState<string | null>(null);
  const [label, setLabel] = useState('');
  const [tag, setTag] = useState('');
  const [uses, setUses] = useState('');
  const [lastDay, setLastDay] = useState('');
  const [domain, setDomain] = useState('');
  const [error, setError] = useState<string | null>(null);
  const codes = useQuery({
    queryKey: JOIN_CODES_QUERY_KEY,
    queryFn: listJoinCodes,
    enabled: expanded,
  });
  const tags = useUserTags(expanded).data?.tags ?? [];
  const chosen = tags.find((item) => item.name === tag);
  const unlimited =
    chosen !== undefined && chosen.quota_daily_cost == null && chosen.quota_monthly_cost == null;

  const refresh = () =>
    Promise.all([
      queryClient.invalidateQueries({ queryKey: JOIN_CODES_QUERY_KEY }),
      queryClient.invalidateQueries({ queryKey: USER_TAGS_QUERY_KEY }),
    ]);

  const openForm = () => {
    setCreated(null);
    setError(null);
    setLabel('');
    setTag('');
    setUses('');
    setDomain('');
    setLastDay(dateField(new Date(Date.now() + DEFAULT_DAYS * 24 * 60 * 60 * 1000)));
    setCreating(true);
  };

  const requestCreate = () => {
    const name = label.trim();
    const limit = Number(uses);
    const expires = endOfDay(lastDay);
    if (!name) return setError('Give the code a label, such as the class it is for.');
    if (!tag) return setError('Choose the tag each account gets.');
    if (!Number.isInteger(limit) || limit < 1 || limit > MAX_USES) {
      return setError(`Enter how many accounts it may make, from 1 to ${MAX_USES}.`);
    }
    if (!(expires.getTime() > Date.now())) return setError('Choose a last day from today on.');
    setError(null);
    password.current = '';
    confirmation.request({
      title: `Make a join code for ${name}?`,
      confirmLabel: 'Make code',
      busyLabel: 'Making…',
      body: (
        <div className="space-y-2">
          <p>
            Whoever has the code can make an account with no administrator&apos;s review, up to{' '}
            {limit} account{limit === 1 ? '' : 's'}.
            {withoutPassword ? null : ' Confirm with your password.'}
          </p>
          <ReauthPassword valueRef={password} label="Your password" />
        </div>
      ),
      run: async () => {
        const given = password.current;
        if (!given && !withoutPassword) throw new Error('Enter your password to make the code.');
        const result = await spendSso(() =>
          createJoinCode({
            label: name,
            tag,
            max_uses: limit,
            expires_at: expires.toISOString(),
            ...(domain.trim() ? { email_domain: domain.trim() } : {}),
            ...(given ? { password: given } : {}),
          }),
        );
        password.current = '';
        setCreated(result);
        setCreating(false);
        await refresh();
      },
    });
  };

  const requestRevoke = (code: JoinCode) =>
    confirmation.request({
      title: `Revoke the join code for ${code.label}?`,
      confirmLabel: 'Revoke',
      busyLabel: 'Revoking…',
      tone: 'danger',
      body: (
        <p>
          Nobody can sign up with it from now on, and it cannot be turned back on. The {code.uses}{' '}
          account{code.uses === 1 ? '' : 's'} it made stay as they are.
        </p>
      ),
      run: async () => {
        await revokeJoinCode(code.id);
        if (created?.id === code.id) setCreated(null);
        toast.success(`Revoked the join code for ${code.label}`);
        await refresh();
      },
    });

  return (
    <section aria-label="Join codes" className="rounded-lg border border-gray-200 bg-white">
      <div className="flex flex-wrap items-center gap-2 px-3 py-2">
        <span className={FIELD_LABEL}>Join codes</span>
        <span className="text-[12px] text-gray-500">
          Let a class or workshop sign up without approval.
        </span>
        <button
          type="button"
          className="ml-auto text-[12px] font-medium text-gray-600 hover:text-gray-900"
          onClick={() => setExpanded((open) => !open)}
          aria-expanded={expanded}
        >
          {expanded ? 'Hide join codes' : 'Manage join codes'}
        </button>
      </div>

      {expanded && (
        <div className="space-y-3 border-t border-gray-100 p-3">
          {created && (
            <div
              role="status"
              className="space-y-2 rounded-md border border-emerald-200 bg-emerald-50 p-3"
            >
              <p className="text-[13px] text-emerald-900">
                The join code for {created.label} is ready. Copy it now: it is shown only once.
              </p>
              <CopyLine label="Code" value={created.code} />
              <CopyLine label="Link" value={joinLink(created.code)} />
            </div>
          )}

          {codes.isPending && <p className="text-[12px] text-gray-500">Loading join codes…</p>}
          {codes.isError && (
            <p className="text-[12px] text-red-600">Join codes could not be loaded.</p>
          )}
          {codes.data?.length === 0 && !creating && (
            <p className="text-[12px] text-gray-500">No join codes yet.</p>
          )}
          {codes.data?.map((code) => (
            <div key={code.id} className="space-y-2" data-testid={`join-code-${code.id}`}>
              <div className="flex flex-wrap items-start gap-3">
                <div className="min-w-0 flex-1 space-y-0.5">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="text-[13px] font-medium text-gray-900">{code.label}</span>
                    <span className={`${PILL} ${STATUS[code.status].tone}`}>
                      {STATUS[code.status].label}
                    </span>
                    {code.tag && <TagChip name={code.tag} />}
                  </div>
                  <p className="text-[12px] text-gray-500">
                    {code.uses} of {code.max_uses} used · until{' '}
                    {new Date(code.expires_at).toLocaleDateString(undefined, {
                      year: 'numeric',
                      month: 'short',
                      day: 'numeric',
                    })}
                    {code.email_domain ? ` · only ${code.email_domain}` : ''}
                  </p>
                </div>
                <div className="flex shrink-0 flex-wrap gap-2">
                  <button
                    type="button"
                    className={BUTTON_SECONDARY}
                    onClick={() => setShowing(showing === code.id ? null : code.id)}
                    aria-expanded={showing === code.id}
                  >
                    Accounts
                  </button>
                  {code.tag && (
                    <button
                      type="button"
                      className={BUTTON_SECONDARY}
                      onClick={() => onShowMembers(code.tag as string)}
                    >
                      Show tag&apos;s users
                    </button>
                  )}
                  {code.status === 'live' && (
                    <button
                      type="button"
                      className={BUTTON_DANGER}
                      onClick={() => requestRevoke(code)}
                      disabled={confirmation.busy}
                      aria-label={`Revoke ${code.label}`}
                    >
                      Revoke
                    </button>
                  )}
                </div>
              </div>
              {showing === code.id && <JoinCodeAccounts codeId={code.id} />}
            </div>
          ))}

          {creating ? (
            <form
              className="space-y-3 rounded-md border border-gray-200 bg-gray-50/60 p-3"
              onSubmit={(e) => {
                e.preventDefault();
                requestCreate();
              }}
              noValidate
            >
              <div className="flex flex-wrap items-end gap-3">
                <label className="block min-w-[12rem] flex-1">
                  <span className={FORM_LABEL}>Label</span>
                  <input
                    value={label}
                    onChange={(e) => setLabel(e.target.value)}
                    placeholder="e.g. CS 101, spring"
                    maxLength={120}
                    className={`${CONTROL} w-full`}
                  />
                </label>
                <div>
                  <span className={FORM_LABEL}>Tag</span>
                  <Select
                    aria-label="Tag for each account"
                    value={tag}
                    onValueChange={setTag}
                    options={[
                      { value: '', label: 'Choose a tag…' },
                      ...tags.map((item) => ({
                        value: item.name,
                        label: item.name,
                        description: item.description,
                      })),
                    ]}
                    className="w-44"
                  />
                </div>
                <label className="block">
                  <span className={FORM_LABEL}>Accounts at most</span>
                  <input
                    type="number"
                    min={1}
                    max={MAX_USES}
                    value={uses}
                    onChange={(e) => setUses(e.target.value)}
                    className={`${CONTROL} w-28`}
                  />
                </label>
                <label className="block">
                  <span className={FORM_LABEL}>Last day</span>
                  <input
                    type="date"
                    value={lastDay}
                    min={dateField(new Date())}
                    onChange={(e) => setLastDay(e.target.value)}
                    className={`${CONTROL} w-40`}
                  />
                </label>
                <label className="block">
                  <span className={FORM_LABEL}>Email domain (optional)</span>
                  <input
                    value={domain}
                    onChange={(e) => setDomain(e.target.value)}
                    placeholder="example.edu"
                    className={`${CONTROL} w-44`}
                  />
                </label>
              </div>
              <p className={FIELD_HINT}>
                The tag&apos;s limits apply to each account, not to the class together: 30 accounts
                with a quota of 2 a day can spend 60 a day. A domain such as{' '}
                <code>*.example.edu</code> takes the domains below it.
              </p>
              {unlimited && (
                <p role="status" className="text-[12px] text-amber-700">
                  The tag {tag} sets no spending quota, so each account may spend up to the
                  gateway&apos;s default. Set one under User tags first to hold the class to a
                  budget.
                </p>
              )}
              {error && (
                <p role="alert" className="text-[12px] text-red-600">
                  {error}
                </p>
              )}
              <div className="flex gap-2">
                <button type="submit" className={BUTTON_PRIMARY} disabled={confirmation.busy}>
                  Make code
                </button>
                <button
                  type="button"
                  className={BUTTON_SECONDARY}
                  onClick={() => setCreating(false)}
                  disabled={confirmation.busy}
                >
                  Cancel
                </button>
              </div>
            </form>
          ) : (
            <button type="button" className={BUTTON_SECONDARY} onClick={openForm}>
              New join code
            </button>
          )}
        </div>
      )}
      {confirmation.dialog}
    </section>
  );
}
