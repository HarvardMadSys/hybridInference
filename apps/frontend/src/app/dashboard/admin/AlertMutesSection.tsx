'use client';

import { Fragment, useCallback, useEffect, useRef, useState } from 'react';

import { useNarrow } from '@/components/features/admin/useNarrow';
import {
  ReauthPassword,
  useConfirmsWithoutPassword,
} from '@/components/features/admin/confirm/ReauthPassword';
import { useSpendAdminSso } from '@/components/features/admin/confirm/adminSsoReauth';
import { useConfirmAction } from '@/components/features/admin/confirm/useConfirmAction';
import { AlertTypeMute, listAlertMutes, muteAlertType, unmuteAlertType } from '@/lib/api/admin';
import { getErrorMessage } from '@/lib/utils/errors';
import {
  AdminEmptyState,
  AdminLoading,
  AdminNotice,
  AdminSection,
} from '@/components/features/admin/AdminPrimitives';
import {
  BUTTON_PRIMARY,
  NOTICE_ACTION,
  PANEL,
  PILL,
  TABLE_HEAD_CELL,
} from '@/components/features/admin/adminStyles';
import { Select } from '@/components/ui/Select';

/** `seconds: null` mutes the type until an admin lifts it. */
const MUTE_OPTIONS: { value: string; label: string; seconds: number | null }[] = [
  { value: '1h', label: '1 hour', seconds: 60 * 60 },
  { value: '24h', label: '24 hours', seconds: 24 * 60 * 60 },
  { value: '7d', label: '7 days', seconds: 7 * 24 * 60 * 60 },
  { value: 'forever', label: 'Until unmuted', seconds: null },
];

/**
 * The durations a type can be muted for: within its `max_mute_seconds`, and
 * never until unmuted when it has one.
 */
function muteOptionsFor(type: AlertTypeMute) {
  const max = type.max_mute_seconds;
  if (max == null) return MUTE_OPTIONS;
  return MUTE_OPTIONS.filter((option) => option.seconds !== null && option.seconds <= max);
}

// A mute can run for 30 days, but setTimeout fires at once for any delay past
// 2^31-1 ms (~24.8 days), so the check for a lapsed mute waits in bounded steps.
const MAX_LAPSE_CHECK_MS = 6 * 60 * 60 * 1000;

function formatUntil(epochSeconds: number): string {
  return new Date(epochSeconds * 1000).toLocaleString('en-US', {
    month: 'short',
    day: 'numeric',
    hour: 'numeric',
    minute: '2-digit',
  });
}

function statusText(type: AlertTypeMute): string {
  if (!type.muted) return 'Sending';
  if (type.muted_until === null) return 'Muted until unmuted';
  return `Muted until ${formatUntil(type.muted_until)}`;
}

/** Group rows under their section, keeping the server's catalog order. */
function groupTypes(types: AlertTypeMute[]): [string, AlertTypeMute[]][] {
  const groups = new Map<string, AlertTypeMute[]>();
  for (const type of types) {
    const members = groups.get(type.group) ?? [];
    members.push(type);
    groups.set(type.group, members);
  }
  return [...groups.entries()];
}

interface AlertMutesSectionProps {
  onToast: (msg: string) => void;
}

export function AlertMutesSection({ onToast }: AlertMutesSectionProps) {
  const [types, setTypes] = useState<AlertTypeMute[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [writeError, setWriteError] = useState<string | null>(null);
  const narrow = useNarrow(767);
  const writes = useConfirmAction();
  const password = useRef('');
  const withoutPassword = useConfirmsWithoutPassword();
  const spendSso = useSpendAdminSso();

  // Same guard as AlertSnoozeSection: a reload still in flight when the
  // section unmounts must not land its setState on a torn-down tree.
  const mounted = useRef(true);

  const load = useCallback(async (quiet = false) => {
    if (!quiet) setLoading(true);
    setError(null);
    try {
      const response = await listAlertMutes();
      if (!mounted.current) return;
      setTypes(response.types);
    } catch (e) {
      if (!mounted.current) return;
      setError(getErrorMessage(e));
    } finally {
      if (mounted.current) setLoading(false);
    }
  }, []);

  useEffect(() => {
    mounted.current = true;
    void load();
    return () => {
      mounted.current = false;
    };
  }, [load]);

  // Reload quietly once the soonest timed mute lapses, so a mute that has run
  // out stops reading as muted. Keyed on `types` rather than on the deadline,
  // so a bounded wait that ends before the deadline arms the next one.
  useEffect(() => {
    const deadlines = types
      .filter((type) => type.muted && type.muted_until !== null)
      .map((type) => type.muted_until as number);
    if (deadlines.length === 0) return;
    const untilLapse = Math.min(...deadlines) * 1000 - Date.now();
    const delay = Math.min(Math.max(untilLapse, 0) + 2_000, MAX_LAPSE_CHECK_MS);
    const id = setTimeout(() => void load(true), delay);
    return () => clearTimeout(id);
  }, [types, load]);

  const replaceRow = (updated: AlertTypeMute) => {
    setTypes((prev) =>
      prev.map((type) => (type.alert_type === updated.alert_type ? updated : type)),
    );
  };

  // Muting and unmuting undo each other, so each writes on its choice. A
  // failure shows above the table, apart from a load error and its Retry.
  const apply = async (run: () => Promise<void>) => {
    setWriteError(null);
    const failure = await writes.perform({ run });
    if (failure && mounted.current) setWriteError(failure);
  };

  const onMute = (type: AlertTypeMute, optionValue: string) => {
    const option = muteOptionsFor(type).find((o) => o.value === optionValue);
    if (!option) return;
    const muted = (updated: AlertTypeMute) => {
      replaceRow(updated);
      onToast(
        option.seconds === null
          ? `Muted "${type.label}" until unmuted`
          : `Muted "${type.label}" for ${option.label}`,
      );
    };
    if (!type.mute_needs_confirmation) {
      void apply(async () => {
        const updated = await muteAlertType(type.alert_type, option.seconds);
        if (!mounted.current) return;
        muted(updated);
      });
      return;
    }
    // These alerts report what administrator credentials do, so whoever holds
    // one cannot quietly switch them off: the administrator confirms a mute.
    setWriteError(null);
    password.current = '';
    writes.request({
      title: `Mute "${type.label}" for ${option.label}?`,
      confirmLabel: 'Mute',
      busyLabel: 'Muting…',
      body: (
        <div className="space-y-2">
          <p>
            These alerts report what administrator credentials do. While the mute lasts they are
            held, and what was found is reported once it ends.
            {withoutPassword ? null : ' Confirm the mute with your password.'}
          </p>
          <ReauthPassword valueRef={password} label="Your password" />
        </div>
      ),
      run: async () => {
        const given = password.current;
        if (!given && !withoutPassword) throw new Error('Enter your password to mute.');
        // '' says a code or a fresh single sign-on confirms instead of a password.
        const updated = await spendSso(() =>
          muteAlertType(type.alert_type, option.seconds, withoutPassword ? '' : given),
        );
        password.current = '';
        if (!mounted.current) return;
        muted(updated);
      },
    });
  };

  const onUnmute = (type: AlertTypeMute) =>
    void apply(async () => {
      const updated = await unmuteAlertType(type.alert_type);
      if (!mounted.current) return;
      replaceRow(updated);
      onToast(`Unmuted "${type.label}"`);
    });

  const mutedCount = types.filter((type) => type.muted).length;

  return (
    <AdminSection
      title="Alert Types"
      badge={
        mutedCount > 0 && (
          <span className={`${PILL} bg-amber-50 text-amber-700`}>{mutedCount} muted</span>
        )
      }
      description="Mute one kind of backend alert without silencing the rest. A muted type sends nothing, and an incident that opens while it is muted also closes without a recovery message. An incident that was already posted still gets its recovery."
    >
      {error && (
        <div className="mb-3">
          <AdminNotice
            action={
              <button type="button" onClick={() => void load()} className={NOTICE_ACTION}>
                Retry
              </button>
            }
          >
            {error}
          </AdminNotice>
        </div>
      )}
      {writeError && (
        <div className="mb-3">
          <AdminNotice role="alert" onDismiss={() => setWriteError(null)}>
            {writeError}
          </AdminNotice>
        </div>
      )}

      {loading ? (
        <AdminLoading size="sm" />
      ) : types.length === 0 ? (
        !error && <AdminEmptyState title="No alert types available." />
      ) : narrow ? (
        <div className={`${PANEL} divide-y divide-gray-100`}>
          {groupTypes(types).map(([group, members]) => (
            <div key={group} className="bg-white">
              <p className="bg-gray-50 px-4 py-1.5 text-[11px] font-semibold uppercase tracking-wide text-gray-500">
                {group}
              </p>
              <ul className="divide-y divide-gray-100">
                {members.map((type) => {
                  const isSaving = writes.busy;
                  return (
                    <li key={type.alert_type} className="p-4">
                      <div className="flex items-start justify-between gap-3">
                        <div className="min-w-0">
                          <p className="font-medium text-gray-900">{type.label}</p>
                          <p className="mt-0.5 text-[12px] text-gray-500">{type.description}</p>
                          <code className="mt-0.5 inline-block text-[11px] text-gray-500">
                            {type.key_pattern}
                          </code>
                        </div>
                        <span className="inline-flex shrink-0 items-center gap-2">
                          <span
                            className={`inline-block h-2 w-2 rounded-full ${
                              type.muted ? 'bg-amber-500' : 'bg-emerald-500'
                            }`}
                          />
                          <span className="text-[12px] text-gray-900">{statusText(type)}</span>
                        </span>
                      </div>
                      {type.muted && type.muted_by && (
                        <p className="mt-1 text-[11px] text-gray-500">by {type.muted_by}</p>
                      )}
                      <div className="mt-2 flex items-center gap-2">
                        <Select
                          aria-label={`Mute ${type.label}`}
                          value=""
                          placeholder={type.muted ? 'Change…' : 'Mute for…'}
                          options={MUTE_OPTIONS}
                          disabled={isSaving}
                          onValueChange={(value) => onMute(type, value)}
                          className="w-36"
                        />
                        {type.muted && (
                          <button
                            type="button"
                            disabled={isSaving}
                            onClick={() => onUnmute(type)}
                            className={BUTTON_PRIMARY}
                          >
                            Unmute
                          </button>
                        )}
                      </div>
                    </li>
                  );
                })}
              </ul>
            </div>
          ))}
        </div>
      ) : (
        <div className={`${PANEL} relative overflow-x-auto`}>
          <table className="w-full min-w-[40rem] text-[13px]">
            <thead className="bg-gray-50/80">
              <tr className="border-b border-gray-200">
                <th className={TABLE_HEAD_CELL}>Alert</th>
                <th className={`${TABLE_HEAD_CELL} w-56`}>Status</th>
                <th className={`${TABLE_HEAD_CELL} text-right`}>Mute</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-gray-100">
              {groupTypes(types).map(([group, members]) => (
                <Fragment key={group}>
                  <tr className="bg-gray-50">
                    <th
                      colSpan={3}
                      scope="colgroup"
                      className="px-4 py-1.5 text-left text-[11px] font-semibold uppercase tracking-wide text-gray-500"
                    >
                      {group}
                    </th>
                  </tr>
                  {members.map((type) => {
                    const isSaving = writes.busy;
                    return (
                      <tr key={type.alert_type} className="bg-white align-top">
                        <td className="px-4 py-2.5">
                          <div className="font-medium text-gray-900">{type.label}</div>
                          <div className="mt-0.5 text-[12px] text-gray-500">{type.description}</div>
                          <code className="mt-0.5 inline-block text-[11px] text-gray-500">
                            {type.key_pattern}
                          </code>
                        </td>
                        <td className="whitespace-nowrap px-4 py-2.5">
                          <span className="inline-flex items-center gap-2">
                            <span
                              className={`inline-block h-2 w-2 rounded-full ${
                                type.muted ? 'bg-amber-500' : 'bg-emerald-500'
                              }`}
                            />
                            <span className="text-gray-900">{statusText(type)}</span>
                          </span>
                          {type.muted && type.muted_by && (
                            <div className="mt-0.5 text-[11px] text-gray-500">
                              by {type.muted_by}
                            </div>
                          )}
                        </td>
                        <td className="whitespace-nowrap px-4 py-2.5 text-right">
                          <div className="inline-flex items-center gap-2">
                            {/* A command, not a setting: the value stays empty, so the
                                same duration can be chosen again to restart a mute. */}
                            <Select
                              aria-label={`Mute ${type.label}`}
                              value=""
                              placeholder={type.muted ? 'Change…' : 'Mute for…'}
                              options={muteOptionsFor(type)}
                              disabled={isSaving}
                              onValueChange={(value) => onMute(type, value)}
                              className="w-36"
                            />
                            {type.muted && (
                              <button
                                type="button"
                                disabled={isSaving}
                                onClick={() => onUnmute(type)}
                                className={BUTTON_PRIMARY}
                              >
                                Unmute
                              </button>
                            )}
                          </div>
                        </td>
                      </tr>
                    );
                  })}
                </Fragment>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {writes.dialog}
    </AdminSection>
  );
}
