'use client';

import Link from 'next/link';
import { useCallback, useEffect, useRef, useState } from 'react';
import { useQueryClient } from '@tanstack/react-query';

import {
  AdminEmptyState,
  AdminLoading,
  AdminNotice,
  AdminSection,
} from '@/components/features/admin/AdminPrimitives';
import { NOTICE_ACTION, PANEL, TABLE_HEAD_CELL } from '@/components/features/admin/adminStyles';
import { EditBar } from '@/components/features/admin/confirm/EditBar';
import {
  ReauthPassword,
  SSO_ONE_CHANGE,
  useConfirmMode,
} from '@/components/features/admin/confirm/ReauthPassword';
import { useSpendAdminSso } from '@/components/features/admin/confirm/adminSsoReauth';
import { useConfirmAction } from '@/components/features/admin/confirm/useConfirmAction';
import { writeEach } from '@/components/features/admin/confirm/writeEach';
import { ADMIN_SETTINGS_PATH } from '@/components/features/configuration/paths';
import type { AdminModelVisibilityItem, ReservationApplication } from '@/lib/api/admin';
import { listModelVisibility, updateModelReservation } from '@/lib/api/admin';
import { getErrorMessage } from '@/lib/utils/errors';

import { useReportUnsaved } from './useReportUnsaved';

const SECTION = 'Reserved Models';
const LINK = 'font-medium text-gray-700 underline hover:text-gray-900';
const INTEGRATIONS = `${ADMIN_SETTINGS_PATH}?tab=integrations`;

interface ModelReservationSectionProps {
  onToast: (msg: string) => void;
  /** Called with the number of unsaved changes whenever it changes. */
  onUnsavedChange?: (count: number) => void;
}

/** The applications a set of names holds, in one order, so two sets compare as strings. */
const normalized = (apps: readonly string[]) => [...new Set(apps)].sort();
const same = (a: readonly string[], b: readonly string[]) =>
  normalized(a).join(',') === normalized(b).join(',');

/**
 * Which applications each model is reserved for. A reserved model is served
 * only to requests that carry a key the application created through API key
 * authorization and the application's secret; everyone else is told it does
 * not exist. Checkboxes change a draft; Save confirms and writes the changed
 * models.
 */
export function ModelReservationSection({
  onToast,
  onUnsavedChange,
}: ModelReservationSectionProps) {
  const queryClient = useQueryClient();
  const writes = useConfirmAction();
  const password = useRef('');
  const confirmMode = useConfirmMode();
  const withoutPassword = confirmMode !== 'password';
  const spendSso = useSpendAdminSso();
  const [models, setModels] = useState<AdminModelVisibilityItem[]>([]);
  const [apps, setApps] = useState<ReservationApplication[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  // Model id → the applications chosen for it; only real changes are kept.
  const [drafts, setDrafts] = useState<Record<string, string[]>>({});
  const [saveError, setSaveError] = useState<string | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const response = await listModelVisibility();
      setModels(response.models);
      setApps(response.applications);
    } catch (e) {
      setError(getErrorMessage(e));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const saved = (model: AdminModelVisibilityItem) => model.reserved_for;
  const chosen = (model: AdminModelVisibilityItem) => drafts[model.model_id] ?? saved(model);

  const toggle = (model: AdminModelVisibilityItem, application: string, on: boolean) => {
    const current = chosen(model).filter((app) => app !== application);
    const next = normalized(on ? [...current, application] : current);
    setDrafts((prev) => {
      const copy = { ...prev };
      if (same(next, saved(model))) delete copy[model.model_id];
      else copy[model.model_id] = next;
      return copy;
    });
  };

  const cancel = () => {
    if (writes.busy) return;
    setDrafts({});
    setSaveError(null);
  };

  const changed = models.filter((model) => model.model_id in drafts);
  useReportUnsaved(changed.length, onUnsavedChange);

  const save = () => {
    if (changed.length === 0) return;
    if (confirmMode === 'sso' && changed.length > 1) {
      setSaveError(SSO_ONE_CHANGE);
      return;
    }
    const pending = changed.map((model) => ({ model, apps: drafts[model.model_id] }));
    // Written already: a retry from the same confirmation skips them.
    const written = new Set<string>();
    setSaveError(null);
    password.current = '';
    writes.request({
      title:
        pending.length === 1
          ? `Change who may use ${pending[0].model.model_id}?`
          : 'Change these reservations?',
      confirmLabel: 'Save changes',
      busyLabel: 'Saving…',
      body: (
        <div className="space-y-2">
          <p>
            A reserved model answers only its applications&apos; requests. Removing a reservation
            returns the model to its role: every account that role allows reaches it again.
            {withoutPassword ? null : ' Confirm the change with your password.'}
          </p>
          <ReauthPassword valueRef={password} label="Your password" />
        </div>
      ),
      run: async () => {
        const given = password.current;
        if (!given && !withoutPassword) throw new Error('Enter your password to save.');
        try {
          await writeEach(
            pending,
            ({ model }) => model.model_id,
            async ({ model, apps }) => {
              if (written.has(model.model_id)) return;
              const updated = await spendSso(() =>
                updateModelReservation(model.model_id, apps, given || undefined),
              );
              written.add(model.model_id);
              setModels((prev) =>
                prev.map((item) => (item.model_id === model.model_id ? updated : item)),
              );
              setDrafts((prev) => {
                const next = { ...prev };
                delete next[model.model_id];
                return next;
              });
            },
          );
        } finally {
          void queryClient.invalidateQueries({ queryKey: ['user', 'models'] });
        }
        password.current = '';
        onToast(
          pending.length === 1
            ? `Updated the reservation of ${pending[0].model.model_id}.`
            : `Updated ${pending.length} reservations.`,
        );
      },
    });
  };

  const withoutSecret = apps.filter((app) => app.listed && !app.secret_configured);

  return (
    <AdminSection
      title={SECTION}
      description="Reserve a model for applications that hold their users' API keys, such as an agent. Only a request with a key the application created and the application's secret reaches it; every other caller is told the model does not exist. Every user of the application reaches it whatever their role, so a model kept for internal accounts can be offered through the application alone; quotas, disabled models and allowlists still apply."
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

      {withoutSecret.length > 0 && (
        <div className="mb-3">
          <AdminNotice tone="warning">
            {withoutSecret.map((app) => app.application).join(', ')}{' '}
            {withoutSecret.length === 1 ? 'has' : 'have'} no secret, so no reserved model answers{' '}
            {withoutSecret.length === 1 ? 'it' : 'them'}. Set{' '}
            <code className="text-[12px]">API_KEY_AUTHORIZATION_APPLICATION_SECRETS</code> under{' '}
            <Link href={INTEGRATIONS} prefetch={false} className={LINK}>
              Settings → Integrations
            </Link>
            .
          </AdminNotice>
        </div>
      )}

      {loading ? (
        <AdminLoading size="sm" />
      ) : apps.length === 0 ? (
        <AdminEmptyState title="No application to reserve models for.">
          Applications come from{' '}
          <code className="text-[12px]">API_KEY_AUTHORIZATION_CALLBACKS</code> under{' '}
          <Link href={INTEGRATIONS} prefetch={false} className={LINK}>
            Settings → Integrations
          </Link>
          .
        </AdminEmptyState>
      ) : models.length === 0 ? (
        <AdminEmptyState title="No models available." />
      ) : (
        <div
          className={`${PANEL} relative overflow-x-auto ${changed.length > 0 ? 'border-gray-400 shadow-sm' : ''}`}
        >
          <table className="w-full min-w-[28rem] text-[13px]">
            <thead className="bg-gray-50/80">
              <tr className="border-b border-gray-200">
                <th className={TABLE_HEAD_CELL}>Model</th>
                <th className={TABLE_HEAD_CELL}>Role elsewhere</th>
                {apps.map((app) => (
                  <th key={app.application} className={`${TABLE_HEAD_CELL} text-center`}>
                    <span className="font-mono text-[12px] normal-case">{app.application}</span>
                    {app.listed ? null : (
                      <span className="block text-[11px] font-normal normal-case text-gray-500">
                        no longer listed
                      </span>
                    )}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody className="divide-y divide-gray-100">
              {models.map((model) => {
                const selected = chosen(model);
                const draft = model.model_id in drafts;
                return (
                  <tr key={model.model_id} className={draft ? 'bg-amber-50/40' : 'bg-white'}>
                    <td className="px-4 py-2 font-mono text-[12px] text-gray-900">
                      {model.model_id}
                    </td>
                    <td className="px-4 py-2 text-gray-500">{model.effective_required_role}</td>
                    {apps.map((app) => {
                      const on = selected.includes(app.application);
                      return (
                        <td key={app.application} className="px-4 py-2 text-center">
                          {/* An application taken off the list can be removed, not added. */}
                          <input
                            type="checkbox"
                            aria-label={`Reserve ${model.model_id} for ${app.application}`}
                            className="h-4 w-4 accent-gray-900"
                            checked={on}
                            disabled={writes.busy || (!app.listed && !on)}
                            onChange={(event) =>
                              toggle(model, app.application, event.target.checked)
                            }
                          />
                        </td>
                      );
                    })}
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}

      <EditBar
        target={SECTION}
        changeCount={changed.length}
        onCancel={cancel}
        onSave={save}
        busy={writes.busy}
        error={saveError}
        inPlace
      />
      {writes.dialog}
    </AdminSection>
  );
}
