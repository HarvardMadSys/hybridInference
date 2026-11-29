'use client';

import { useId, useRef, useState } from 'react';
import { AdminNotice } from '@/components/features/admin/AdminPrimitives';
import { FORM_LABEL } from '@/components/features/admin/adminStyles';
import { ConfirmDialog } from '@/components/features/configuration/ConfirmDialog';
import { ORGANIZATION_LIMIT_MAX_USD, readLimit } from '@/components/features/organization/limits';
import { RetryButton } from '@/components/features/organization/parts';
import { InputField } from '@/components/ui/InputField';
import { Select } from '@/components/ui/Select';
import { connectionChoice, type AvailableConnection } from '@/lib/api/adminOrganizations';
import { useCreateOrganization } from '@/lib/hooks/queries/useAdminOrganizations';
import { useAccountToast } from '@/lib/hooks/useAccountToast';
import { useMoney } from '@/lib/hooks/useMoney';
import { getErrorMessage } from '@/lib/utils/errors';

/**
 * A new organization: a name, an `SSO_PROVIDERS` entry that belongs to no
 * organization, and a monthly limit in the ledger currency. The accounts that
 * the member rule matches become its members at once. More connections are
 * attached on the Settings page of the organization.
 *
 * `connections` is undefined while the list that gives them is read, and
 * `null` once that read failed.
 */
export function NewOrganizationDialog({
  connections,
  onRetry,
  retrying = false,
  onClose,
}: {
  connections: AvailableConnection[] | null | undefined;
  onRetry: () => void;
  retrying?: boolean;
  onClose: () => void;
}) {
  const money = useMoney();
  const toast = useAccountToast();
  const create = useCreateOrganization();
  const [name, setName] = useState('');
  const [chosen, setChosen] = useState('');
  const [limit, setLimit] = useState('');
  const [error, setError] = useState<string | null>(null);
  const submitting = useRef(false);
  const nameRef = useRef<HTMLInputElement>(null);
  const selectId = useId();
  const currency = money.currency;
  const choices = connections ?? [];
  const providerId = chosen || choices[0]?.provider_id || '';

  async function confirm(): Promise<void> {
    if (submitting.current || !connections) return;
    const trimmed = name.trim();
    if (!trimmed) {
      setError('Enter the name of the organization.');
      return;
    }
    if (!providerId) {
      setError('Choose an SSO connection.');
      return;
    }
    const read = readLimit(limit, null, currency, null, ORGANIZATION_LIMIT_MAX_USD);
    if ('problem' in read) {
      setError(`Enter an amount in ${currency}, such as 500 or 1200.50, or leave it empty.`);
      return;
    }
    submitting.current = true;
    setError(null);
    try {
      const made = await create.mutateAsync({
        name: trimmed,
        providerIds: [providerId],
        limit: { amount: read.amount, currency },
      });
      toast.success(
        made.members_added === 1
          ? `${made.organization.name} created, with 1 member.`
          : `${made.organization.name} created, with ${made.members_added} members.`,
      );
      onClose();
    } catch (err) {
      setError(getErrorMessage(err));
    } finally {
      submitting.current = false;
    }
  }

  return (
    <ConfirmDialog
      title="New organization"
      confirmLabel="Create organization"
      busyLabel="Creating…"
      busy={create.isPending}
      confirmDisabled={!connections || choices.length === 0}
      error={error}
      initialFocusRef={nameRef}
      onConfirm={() => void confirm()}
      onCancel={onClose}
    >
      <form
        className="space-y-4"
        onSubmit={(event) => {
          event.preventDefault();
          void confirm();
        }}
      >
        <InputField
          ref={nameRef}
          label="Name"
          value={name}
          onChange={(event) => setName(event.target.value)}
          maxLength={80}
          disabled={create.isPending}
          autoComplete="off"
        />
        <div>
          <label htmlFor={selectId} className={FORM_LABEL}>
            SSO connection
          </label>
          <Select
            id={selectId}
            aria-label="SSO connection"
            value={providerId}
            onValueChange={setChosen}
            options={choices.map((connection) => ({
              value: connection.provider_id,
              label: connectionChoice(connection),
            }))}
            placeholder={connections ? 'No connection to attach' : 'Loading…'}
            disabled={create.isPending || choices.length === 0}
            className="w-full"
          />
        </div>
        <InputField
          label={`Monthly limit (${currency})`}
          value={limit}
          onChange={(event) => setLimit(event.target.value)}
          inputMode="decimal"
          placeholder="No limit"
          disabled={create.isPending}
          autoComplete="off"
        />
        <p className="text-[12px] text-gray-500">
          The accounts that match the member rule become members. Give the administrator role on the
          Settings page of the organization.
        </p>
        <button type="submit" className="hidden" tabIndex={-1} disabled={create.isPending} />
      </form>
      {/* Create is off until the connections are read. A read that failed gives
          the reason and the way to try again; one in progress needs neither. */}
      {connections === null ? (
        <AdminNotice role="alert" action={<RetryButton busy={retrying} onRetry={onRetry} />}>
          The SSO connections could not be read, so no organization can be made.
        </AdminNotice>
      ) : connections !== undefined && connections.length === 0 ? (
        <AdminNotice tone="warning">
          Each SSO_PROVIDERS entry belongs to an organization. Add an entry in Admin → Settings
          first.
        </AdminNotice>
      ) : null}
    </ConfirmDialog>
  );
}
