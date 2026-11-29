'use client';

import { useEffect, useId, useRef, useState, type MutableRefObject } from 'react';
import { useRouter } from 'next/navigation';
import { useQueryClient } from '@tanstack/react-query';
import { AdminNotice } from '@/components/features/admin/AdminPrimitives';
import {
  BUTTON_DANGER,
  BUTTON_PRIMARY,
  BUTTON_SECONDARY,
  CHECKBOX,
  CONTROL,
  FIELD_HINT,
  FIELD_INVALID,
  FORM_LABEL,
} from '@/components/features/admin/adminStyles';
import {
  ReauthPassword,
  useConfirmsWithoutPassword,
} from '@/components/features/admin/confirm/ReauthPassword';
import { useSpendAdminSso } from '@/components/features/admin/confirm/adminSsoReauth';
import { useConfirmAction } from '@/components/features/admin/confirm/useConfirmAction';
import { Select } from '@/components/ui/Select';
import { ORGANIZATION_LIMIT_MAX_USD, readLimit } from '@/components/features/organization/limits';
import { SearchBox } from '@/components/features/console-shared/SearchBox';
import {
  LimitBar,
  RetryButton,
  SEARCH_MAX_LENGTH,
  useFailedRead,
} from '@/components/features/organization/parts';
import { memberName } from '@/components/features/organization/text';
import { connectionChoice, organizationRefusal } from '@/lib/api/adminOrganizations';
import type {
  Organization,
  OrganizationAdministrator,
  OrganizationConnection,
} from '@/lib/api/organization';
import {
  ADMIN_ORGANIZATIONS_QUERY_KEY,
  useAdminOrganizationList,
  useAttachConnection,
  useDeleteOrganization,
  useDetachConnection,
  useRestoreOrganization,
  useSetOrganizationLimit,
  useSetOrganizationRole,
  useSuspendOrganization,
} from '@/lib/hooks/queries/useAdminOrganizations';
import { organizationQueryKey, useOrganizationMembers } from '@/lib/hooks/queries/useOrganization';
import { useAccountToast } from '@/lib/hooks/useAccountToast';
import { useMoney } from '@/lib/hooks/useMoney';
import { getErrorMessage } from '@/lib/utils/errors';
import { moneyAmount, moneyCurrency } from '@/lib/utils/money';

/**
 * What only the platform administrator changes on the Settings page of an
 * organization: its status, its SSO connections, its administrators and its
 * monthly limit. The organization console draws these in its own sections
 * when the platform administrator reads them (`SettingsView`).
 *
 * The Admin console is in English, so these are not translated.
 */

const LIST = '/dashboard/admin/organizations';

function members(count: number): string {
  return count === 1 ? '1 member' : `${count} members`;
}

/** A checkbox inside a confirmation, whose body is fixed when it opens: it keeps its own state. */
function BoxRef({
  valueRef,
  label,
  hint,
}: {
  valueRef: MutableRefObject<boolean>;
  label: string;
  hint: (checked: boolean) => string;
}) {
  const [checked, setChecked] = useState(valueRef.current);
  const hintId = useId();
  return (
    <div>
      <label className="flex items-start gap-2 text-[13px] text-gray-900">
        <input
          type="checkbox"
          className={`${CHECKBOX} mt-0.5`}
          aria-describedby={hintId}
          checked={checked}
          onChange={(event) => {
            valueRef.current = event.target.checked;
            setChecked(event.target.checked);
          }}
        />
        {label}
      </label>
      <p id={hintId} className={`${FIELD_HINT} ml-6`}>
        {hint(checked)}
      </p>
    </div>
  );
}

/** Suspend or restore, and delete: the actions on the organization itself. */
export function OrganizationStatusActions({ organization }: { organization: Organization }) {
  const router = useRouter();
  const queryClient = useQueryClient();
  const toast = useAccountToast();
  const confirmation = useConfirmAction();
  const suspend = useSuspendOrganization(organization.id);
  const restore = useRestoreOrganization(organization.id);
  const remove = useDeleteOrganization(organization.id);
  const withoutPassword = useConfirmsWithoutPassword();
  const spendSso = useSpendAdminSso();
  const password = useRef('');
  const disableConnections = useRef(true);
  const suspended = organization.status === 'suspended';
  const name = organization.name;

  function askSuspend() {
    confirmation.request({
      title: `Suspend ${name}?`,
      tone: 'danger',
      confirmLabel: 'Suspend organization',
      busyLabel: 'Suspending…',
      body: (
        <p>
          The gateway refuses its {members(organization.member_count)}: their sign-ins, their
          sessions and their API keys. It does not refuse a platform administrator. Nothing is
          deleted, and a restore brings everything back.
        </p>
      ),
      run: async () => {
        await suspend.mutateAsync(undefined);
        toast.success(`${name} is suspended.`);
      },
    });
  }

  function askRestore() {
    confirmation.request({
      title: `Restore ${name}?`,
      confirmLabel: 'Restore organization',
      busyLabel: 'Restoring…',
      body: (
        <p>Its members can sign in again, and their sessions and API keys work again at once.</p>
      ),
      run: async () => {
        await restore.mutateAsync(undefined);
        toast.success(`${name} is active again.`);
      },
    });
  }

  function askDelete() {
    password.current = '';
    disableConnections.current = true;
    confirmation.request({
      title: 'Delete organization',
      tone: 'danger',
      confirmLabel: 'Delete organization',
      busyLabel: 'Deleting…',
      requireText: name,
      body: (
        <div className="space-y-3">
          <p>This removes {name}. You cannot undo it.</p>
          <ul className="list-disc space-y-1 pl-5">
            <li>
              The gateway suspends the accounts of its {members(organization.member_count)}: the
              sessions end and the API keys are revoked. It does not suspend a platform
              administrator, or an account that waits for approval.
            </li>
            <li>The memberships, the administrators and the limits are removed.</li>
            <li>Its SSO connections belong to no organization.</li>
          </ul>
          <p className="text-[12px] text-gray-500">The usage records of the accounts stay.</p>
          <BoxRef
            valueRef={disableConnections}
            label="Turn off the SSO connections of this organization"
            hint={(checked) =>
              checked
                ? 'Their SSO_PROVIDERS entries are switched off, so nobody signs in through them. Admin → Settings can switch them on again.'
                : 'The entries stay on. Where an entry makes accounts (auto_create), a person who signs in through it for the first time gets a personal account, in no organization.'
            }
          />
          {withoutPassword ? null : <p>Confirm with your password.</p>}
          <ReauthPassword valueRef={password} label="Your password" />
        </div>
      ),
      run: async () => {
        const given = password.current;
        if (!given && !withoutPassword) {
          throw new Error('Enter your password to delete the organization.');
        }
        let done;
        try {
          done = await spendSso(() =>
            remove.mutateAsync({
              // The name that the typed text was compared with.
              confirmName: name,
              disableConnections: disableConnections.current,
              ...(given ? { password: given } : {}),
            }),
          );
        } catch (error) {
          const code = organizationRefusal(error);
          if (
            code === 'organization_changed' ||
            code === 'settings_changed' ||
            code === 'confirm_name_mismatch'
          ) {
            // The organization (its name) or the settings changed meanwhile: show them as they
            // are now. This dialog keeps the name it was opened with, so the next try needs a
            // new dialog.
            void queryClient.invalidateQueries({ queryKey: organizationQueryKey(organization.id) });
            void queryClient.invalidateQueries({ queryKey: ADMIN_ORGANIZATIONS_QUERY_KEY });
            throw new Error(
              `${getErrorMessage(error)} Close this dialog and open it again: the page now reads the organization as it is.`,
            );
          }
          throw error;
        }
        password.current = '';
        const off = done.connections_disabled.length;
        toast.success(
          `${name} was deleted. ${done.accounts_suspended === 1 ? '1 account is' : `${done.accounts_suspended} accounts are`} suspended${
            off > 0
              ? `, and ${off === 1 ? '1 SSO connection is' : `${off} SSO connections are`} off`
              : ''
          }.`,
        );
        router.push(LIST);
      },
    });
  }

  return (
    <div className="flex flex-wrap items-center gap-2">
      {suspended ? (
        <button
          type="button"
          className={BUTTON_SECONDARY}
          onClick={askRestore}
          disabled={confirmation.busy}
        >
          Restore organization
        </button>
      ) : (
        <button
          type="button"
          className={BUTTON_SECONDARY}
          onClick={askSuspend}
          disabled={confirmation.busy}
        >
          Suspend organization
        </button>
      )}
      <button
        type="button"
        className={BUTTON_DANGER}
        onClick={askDelete}
        disabled={confirmation.busy}
      >
        Delete organization
      </button>
      {confirmation.dialog}
    </div>
  );
}

/** Detach one connection. The members stay; new accounts of the connection no longer join. */
export function DetachConnection({
  organization,
  connection,
}: {
  organization: Organization;
  connection: OrganizationConnection;
}) {
  const toast = useAccountToast();
  const confirmation = useConfirmAction();
  const detach = useDetachConnection(organization.id);
  const label = connection.display_name || connection.provider_id;

  return (
    <>
      <button
        type="button"
        className={BUTTON_SECONDARY}
        aria-label={`Detach ${label}`}
        disabled={confirmation.busy}
        onClick={() =>
          confirmation.request({
            title: `Detach ${label}?`,
            confirmLabel: 'Detach connection',
            busyLabel: 'Detaching…',
            body: (
              <p>
                The members of {organization.name} stay members. An account that signs in through
                this connection for the first time no longer becomes one. The SSO_PROVIDERS entry
                stays as it is, and can be attached again.
              </p>
            ),
            run: async () => {
              await detach.mutateAsync(connection.provider_id);
              toast.success(`${label} is detached.`);
            },
          })
        }
      >
        Detach
      </button>
      {confirmation.dialog}
    </>
  );
}

/**
 * Attach one more `SSO_PROVIDERS` entry that belongs to no organization. The
 * accounts that it matches become members at once.
 */
export function AttachConnection({ organization }: { organization: Organization }) {
  const toast = useAccountToast();
  const confirmation = useConfirmAction();
  const attach = useAttachConnection(organization.id);
  // A list with no parameter reads no usage: it gives the free connections.
  const query = useAdminOrganizationList({});
  const read = useFailedRead(query);
  const free = query.data?.available_connections;
  const [chosen, setChosen] = useState('');
  const selectId = useId();
  const providerId =
    free && free.some((entry) => entry.provider_id === chosen)
      ? chosen
      : (free?.[0]?.provider_id ?? '');

  if (read.failed && !free) {
    return (
      <AdminNotice
        role="alert"
        action={<RetryButton busy={read.retrying} onRetry={() => void query.refetch()} />}
      >
        The SSO connections that can be attached could not be read.
      </AdminNotice>
    );
  }
  if (free && free.length === 0) {
    return (
      <p className="text-[12px] text-gray-500">
        Each SSO_PROVIDERS entry belongs to an organization, so none can be attached. Add an entry
        in Admin → Settings first.
      </p>
    );
  }
  return (
    <div className="flex flex-wrap items-center gap-2">
      <Select
        id={selectId}
        aria-label="SSO connection to attach"
        value={providerId}
        onValueChange={setChosen}
        options={(free ?? []).map((entry) => ({
          value: entry.provider_id,
          label: connectionChoice(entry),
        }))}
        placeholder="Loading…"
        disabled={!free || confirmation.busy}
        className="min-w-[16rem]"
      />
      <button
        type="button"
        className={BUTTON_SECONDARY}
        disabled={!free || !providerId || confirmation.busy}
        onClick={() =>
          confirmation.request({
            title: `Attach ${providerId}?`,
            confirmLabel: 'Attach connection',
            busyLabel: 'Attaching…',
            body: (
              <p>
                The accounts that sign in through it and have an email in its domains become members
                of {organization.name}, now and at their next sign-in. Their sessions end once, so
                they sign in again as members.
              </p>
            ),
            run: async () => {
              const done = await attach.mutateAsync(providerId);
              toast.success(
                `${providerId} is attached: ${done.members_added === 1 ? '1 account' : `${done.members_added} accounts`} became members.`,
              );
            },
          })
        }
      >
        Attach connection
      </button>
      {confirmation.dialog}
    </div>
  );
}

/** Take back the administrator role of one administrator: the account stays a member. */
export function RemoveAdministrator({
  organization,
  administrator,
}: {
  organization: Organization;
  administrator: OrganizationAdministrator;
}) {
  const toast = useAccountToast();
  const confirmation = useConfirmAction();
  const setRole = useSetOrganizationRole(organization.id);
  const name = memberName(administrator);
  return (
    <>
      <button
        type="button"
        className={BUTTON_SECONDARY}
        aria-label={`Remove role of ${name}`}
        disabled={confirmation.busy}
        onClick={() =>
          confirmation.request({
            title: `Take back the role of ${name}?`,
            confirmLabel: 'Remove role',
            busyLabel: 'Removing…',
            body: (
              <p>
                {name} stays a member of {organization.name}, and no longer reads or changes its
                members.
              </p>
            ),
            run: async () => {
              await setRole.mutateAsync({ userId: administrator.user_id, role: 'member' });
              toast.success(`${name} is no longer an administrator of ${organization.name}.`);
            },
          })
        }
      >
        Remove role
      </button>
      {confirmation.dialog}
    </>
  );
}

/** How many members the choice of a new administrator shows: a search finds the others. */
const CHOICES = 50;
const SEARCH_DELAY_MS = 300;

/**
 * Give a member the administrator role. The member list of the organization
 * gives the choices: active members that are not administrators, of the
 * organization or of the platform, the first by name, or those that a search
 * by name or email finds on the gateway. The platform administrator confirms,
 * as for a higher role in Admin → Users.
 */
export function AddAdministrator({ organization }: { organization: Organization }) {
  const toast = useAccountToast();
  const confirmation = useConfirmAction();
  const setRole = useSetOrganizationRole(organization.id);
  const withoutPassword = useConfirmsWithoutPassword();
  const spendSso = useSpendAdminSso();
  const password = useRef('');
  const [searchInput, setSearchInput] = useState('');
  const [search, setSearch] = useState('');
  useEffect(() => {
    const timer = setTimeout(() => setSearch(searchInput.trim()), SEARCH_DELAY_MS);
    return () => clearTimeout(timer);
  }, [searchInput]);
  const query = useOrganizationMembers({
    status: 'active',
    search: search || undefined,
    sortBy: 'name',
    order: 'asc',
    limit: CHOICES,
  });
  const read = useFailedRead(query);
  const choices = query.data?.members.filter(
    (member) => member.role !== 'admin' && !member.protected && !member.removed,
  );
  const [chosen, setChosen] = useState('');
  const selectId = useId();
  const hintId = useId();
  const userId =
    choices && choices.some((member) => member.user_id === chosen)
      ? chosen
      : (choices?.[0]?.user_id ?? '');
  const picked = choices?.find((member) => member.user_id === userId);
  const more = !!query.data && query.data.total > query.data.members.length;
  // What the choice holds, said where a screen reader hears it: the hint is a
  // live region, and the choice and the button point to it. While a new search
  // is read, the choice still holds the answer of the one before: the hint
  // then says nothing, so that it never speaks of a search it has no answer for.
  let hint: string | null = null;
  if (choices && !query.isPlaceholderData) {
    if (choices.length === 0) {
      hint = more
        ? search
          ? `The first ${CHOICES} members that match are administrators already. Narrow the search.`
          : `The first ${CHOICES} members by name are administrators already. Find the others with the search.`
        : search
          ? 'No active member that is not an administrator matches this search.'
          : 'No active member can be given the role: each one is an administrator already.';
    } else if (more) {
      hint = search
        ? `The first ${CHOICES} members that match. Narrow the search to find the others.`
        : `The first ${CHOICES} members by name. Find the others with the search.`;
    }
  }

  return (
    <div className="space-y-1.5">
      <div className="flex flex-wrap items-center gap-2">
        {/* The search has the width of the choice beside it, not that of the whole row. */}
        <div className="flex w-full sm:w-72">
          <SearchBox
            value={searchInput}
            onChange={setSearchInput}
            placeholder="Find a member by name or email"
            label="Find a member"
            maxLength={SEARCH_MAX_LENGTH}
          />
        </div>
        <Select
          id={selectId}
          aria-label="Member to give the administrator role"
          value={userId}
          onValueChange={setChosen}
          options={(choices ?? []).map((member) => {
            const name = memberName(member);
            return {
              value: member.user_id,
              label: member.email && member.email !== name ? `${name} · ${member.email}` : name,
              keywords: member.email ?? undefined,
            };
          })}
          placeholder={
            choices ? 'No member to choose' : read.failed ? 'Members not read' : 'Loading…'
          }
          searchPlaceholder="Search these members"
          disabled={!choices || choices.length === 0 || confirmation.busy}
          aria-describedby={hint ? hintId : undefined}
          className="min-w-[16rem]"
        />
        <button
          type="button"
          className={BUTTON_SECONDARY}
          disabled={!picked || confirmation.busy}
          aria-describedby={hint ? hintId : undefined}
          onClick={() => {
            if (!picked) return;
            const name = memberName(picked);
            password.current = '';
            confirmation.request({
              title: `Give ${name} the administrator role of ${organization.name}?`,
              confirmLabel: 'Add administrator',
              busyLabel: 'Adding…',
              body: (
                <div className="space-y-2">
                  <p>
                    An organization administrator reads the usage of each member, sets their limits
                    and models, and removes members.
                    {withoutPassword ? null : ' Confirm with your password.'}
                  </p>
                  <ReauthPassword valueRef={password} label="Your password" />
                </div>
              ),
              run: async () => {
                const given = password.current;
                if (!given && !withoutPassword) {
                  throw new Error('Enter your password to give the role.');
                }
                await spendSso(() =>
                  setRole.mutateAsync({
                    userId: picked.user_id,
                    role: 'admin',
                    ...(given ? { password: given } : {}),
                  }),
                );
                password.current = '';
                toast.success(`${name} is an administrator of ${organization.name}.`);
              },
            });
          }}
        >
          Add administrator
        </button>
        {confirmation.dialog}
      </div>
      {/* A failed read keeps the search: the text can be changed, or the same read tried again. */}
      {read.failed && !choices ? (
        <AdminNotice
          role="alert"
          action={<RetryButton busy={read.retrying} onRetry={() => void query.refetch()} />}
        >
          The members could not be read, so no administrator can be added.
        </AdminNotice>
      ) : null}
      <p id={hintId} role="status" className={FIELD_HINT}>
        {hint}
      </p>
    </div>
  );
}

/** The monthly limit of the organization, in the currency it was read in. */
export function OrganizationLimit({ organization }: { organization: Organization }) {
  const money = useMoney();
  const toast = useAccountToast();
  const save = useSetOrganizationLimit(organization.id);
  const currency = moneyCurrency(organization);
  const stored = moneyAmount(organization, 'monthly_limit');
  const initial = stored === null ? '' : String(stored);
  const [value, setValue] = useState(initial);
  const [error, setError] = useState<string | null>(null);
  const submitting = useRef(false);
  const fieldId = useId();
  const noteId = `${fieldId}-note`;
  // A saved limit comes back with the organization: the field then shows it as
  // the gateway keeps it, with nothing left to save.
  const shown = useRef(initial);
  useEffect(() => {
    if (shown.current !== initial) {
      shown.current = initial;
      setValue(initial);
    }
  }, [initial]);

  const read = readLimit(value, stored, currency, null, ORGANIZATION_LIMIT_MAX_USD);
  const unchanged = 'amount' in read && !read.changed;

  async function submit(): Promise<void> {
    if (submitting.current || unchanged) return;
    if ('problem' in read) {
      setError(`Enter an amount in ${currency}, such as 500 or 1200.50, or leave it empty.`);
      return;
    }
    submitting.current = true;
    setError(null);
    try {
      await save.mutateAsync({ amount: read.amount, currency });
      toast.success(
        read.amount === null
          ? 'Monthly limit of the organization cleared.'
          : 'Monthly limit of the organization saved.',
      );
    } catch (err) {
      setError(getErrorMessage(err));
    } finally {
      submitting.current = false;
    }
  }

  return (
    <form
      className="max-w-md"
      onSubmit={(event) => {
        event.preventDefault();
        void submit();
      }}
    >
      <label htmlFor={fieldId} className={FORM_LABEL}>
        Monthly limit of the organization ({currency})
      </label>
      <div className="flex items-center gap-2">
        <input
          id={fieldId}
          value={value}
          onChange={(event) => {
            setValue(event.target.value);
            setError(null);
          }}
          inputMode="decimal"
          autoComplete="off"
          placeholder="No limit"
          disabled={save.isPending}
          aria-invalid={error ? true : undefined}
          aria-describedby={noteId}
          className={`${CONTROL} w-40 ${error ? FIELD_INVALID : ''}`}
        />
        <button type="submit" className={BUTTON_PRIMARY} disabled={save.isPending || unchanged}>
          {save.isPending ? 'Saving…' : 'Save'}
        </button>
      </div>
      {error ? (
        <p id={noteId} role="alert" className="mt-1 text-[12px] text-red-600">
          {error}
        </p>
      ) : (
        <p id={noteId} className={FIELD_HINT}>
          {money.value(organization, 'spent_month', { maximumFractionDigits: 2 })} spent this month
          (UTC). A request is refused when the limit of the member or the limit of the organization
          is reached. Leave empty for no limit.
        </p>
      )}
      <div className="mt-2 max-w-[16rem]">
        <LimitBar spent={moneyAmount(organization, 'spent_month')} limit={stored} />
      </div>
    </form>
  );
}
