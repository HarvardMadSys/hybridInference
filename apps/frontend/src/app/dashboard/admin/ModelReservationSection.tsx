'use client';

import Link from 'next/link';

import {
  AdminEmptyState,
  AdminLoading,
  AdminNotice,
  AdminSection,
} from '@/components/features/admin/AdminPrimitives';
import { PANEL, TABLE_HEAD_CELL } from '@/components/features/admin/adminStyles';
import { ADMIN_SETTINGS_PATH } from '@/components/features/configuration/paths';
import { updateModelReservation, type AdminModelVisibilityItem } from '@/lib/api/admin';

import { useModelAccess } from './useModelAccess';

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
 * authorization and the application's secret, and to administrators; everyone
 * else is told it does not exist. Checkboxes change a draft; Save confirms and
 * writes the changed models.
 */
export function ModelReservationSection({
  onToast,
  onUnsavedChange,
}: ModelReservationSectionProps) {
  const {
    models,
    applications: apps,
    loading,
    busy,
    dirty,
    isDraft,
    valueOf,
    change,
    loadError,
    editBar,
  } = useModelAccess<string[]>({
    section: SECTION,
    savedValue: (model) => model.reserved_for,
    same,
    write: updateModelReservation,
    confirmTitle: () => 'Change these reservations?',
    warning:
      "A reserved model answers only its applications' requests and administrators. Removing a reservation returns the model to its role: every account that role allows reaches it again.",
    savedMessage: (ids) =>
      ids.length === 1
        ? `Updated the reservation of ${ids[0]}.`
        : `Updated ${ids.length} reservations.`,
    onToast,
    onUnsavedChange,
  });

  const toggle = (model: AdminModelVisibilityItem, application: string, on: boolean) => {
    const current = valueOf(model).filter((app) => app !== application);
    change(model, normalized(on ? [...current, application] : current));
  };

  const withoutSecret = apps.filter((app) => app.listed && !app.secret_configured);

  return (
    <AdminSection
      title={SECTION}
      description="Reserve a model for applications that hold their users' API keys, such as an agent. Only a request with a key the application created and the application's secret, or an administrator, reaches it; every other caller is told the model does not exist. Every user of the application reaches it whatever their role, so a model kept for internal accounts can be offered through the application alone; quotas, disabled models and allowlists still apply."
    >
      {loadError}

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
          className={`${PANEL} relative overflow-x-auto ${dirty ? 'border-gray-400 shadow-sm' : ''}`}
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
                const selected = valueOf(model);
                return (
                  <tr
                    key={model.model_id}
                    className={isDraft(model) ? 'bg-amber-50/40' : 'bg-white'}
                  >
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
                            disabled={busy || (!app.listed && !on)}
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

      {editBar}
    </AdminSection>
  );
}
