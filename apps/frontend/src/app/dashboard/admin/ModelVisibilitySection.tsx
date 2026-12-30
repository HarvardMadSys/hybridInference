'use client';

import {
  AdminEmptyState,
  AdminLoading,
  AdminSection,
} from '@/components/features/admin/AdminPrimitives';
import { PANEL, TABLE_HEAD_CELL } from '@/components/features/admin/adminStyles';
import { useNarrow } from '@/components/features/admin/useNarrow';
import { Select, type SelectOption } from '@/components/ui/Select';
import { updateModelVisibility, type Role } from '@/lib/api/admin';

import { useModelAccess } from './useModelAccess';

const DEFAULT_VALUE = '__default__';
const SECTION = 'Model Visibility';

const ROLE_LABELS: Record<string, string> = {
  free: 'Free',
  pro: 'Pro',
  internal: 'Internal',
  admin: 'Admin',
};

const ROLE_OPTIONS: SelectOption[] = [
  { value: DEFAULT_VALUE, label: 'Use default' },
  ...Object.entries(ROLE_LABELS).map(([value, label]) => ({ value, label })),
];

const roleLabel = (role: string | null | undefined): string =>
  role ? (ROLE_LABELS[role] ?? role) : 'Use default';

interface ModelVisibilitySectionProps {
  onToast: (msg: string) => void;
  /** Called with the number of unsaved changes whenever it changes. */
  onUnsavedChange?: (count: number) => void;
}

/**
 * Runtime required-role overrides, edited in place; Save confirms and writes
 * the changed models together. Who may use a model is a security setting, so
 * the administrator confirms it with their password, a code or a fresh sign-on.
 */
export function ModelVisibilitySection({ onToast, onUnsavedChange }: ModelVisibilitySectionProps) {
  const narrow = useNarrow();
  const { models, loading, busy, dirty, isDraft, valueOf, change, loadError, editBar } =
    useModelAccess<string>({
      section: SECTION,
      savedValue: (model) => model.override_required_role ?? DEFAULT_VALUE,
      write: (modelId, value, password) =>
        updateModelVisibility(modelId, value === DEFAULT_VALUE ? null : (value as Role), password),
      confirmTitle: (count) => `Change who may use these ${count} models?`,
      warning: 'A lower role opens the model to more accounts at once.',
      savedMessage: (ids) =>
        `Updated visibility for ${ids.length === 1 ? ids[0] : `${ids.length} models`}.`,
      onToast,
      onUnsavedChange,
    });

  return (
    <AdminSection
      title={SECTION}
      description="Override each model's runtime required role without changing the catalog baseline."
    >
      {loadError}

      {loading ? (
        <AdminLoading size="sm" />
      ) : models.length === 0 ? (
        <AdminEmptyState title="No models available." />
      ) : narrow ? (
        <ul
          className={`${PANEL} divide-y divide-gray-100 ${dirty ? 'border-gray-400 shadow-sm' : ''}`}
        >
          {models.map((model) => (
            <li key={model.model_id} className="bg-white p-3">
              <p className="font-mono text-[12px] text-gray-900">{model.model_id}</p>
              <dl className="mt-2 grid grid-cols-2 gap-x-3 gap-y-1 text-[12px]">
                <div className="flex items-baseline justify-between gap-2">
                  <dt className="text-gray-500">Baseline</dt>
                  <dd className="text-gray-700">{roleLabel(model.baseline_required_role)}</dd>
                </div>
                <div className="flex items-baseline justify-between gap-2">
                  <dt className="text-gray-500">Effective</dt>
                  <dd className="text-gray-900">{roleLabel(model.effective_required_role)}</dd>
                </div>
              </dl>
              <div className="mt-2 flex items-center justify-between gap-3">
                <span className="text-[12px] text-gray-500">Runtime override</span>
                {/* A choice only changes the draft; nothing is written before Save. */}
                <Select
                  aria-label={`Runtime override for ${model.model_id}`}
                  className={`w-36 ${isDraft(model) ? 'border-amber-400' : ''}`}
                  disabled={busy}
                  value={valueOf(model)}
                  options={ROLE_OPTIONS}
                  onValueChange={(value) => change(model, value)}
                />
              </div>
            </li>
          ))}
        </ul>
      ) : (
        <div
          className={`${PANEL} relative overflow-x-auto ${dirty ? 'border-gray-400 shadow-sm' : ''}`}
        >
          <table className="w-full min-w-[28rem] text-[13px]">
            <thead className="bg-gray-50/80">
              <tr className="border-b border-gray-200">
                <th className={TABLE_HEAD_CELL}>Model</th>
                <th className={TABLE_HEAD_CELL}>Baseline</th>
                <th className={TABLE_HEAD_CELL}>Override</th>
                <th className={TABLE_HEAD_CELL}>Effective</th>
                <th className={`${TABLE_HEAD_CELL} text-right`}>Runtime Override</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-gray-100">
              {models.map((model) => (
                <tr key={model.model_id} className="bg-white">
                  <td className="px-4 py-2 font-mono text-[12px] text-gray-900">
                    {model.model_id}
                  </td>
                  <td className="px-4 py-2 text-gray-500">
                    {roleLabel(model.baseline_required_role)}
                  </td>
                  <td className="px-4 py-2 text-gray-500">
                    {roleLabel(model.override_required_role)}
                  </td>
                  <td className="px-4 py-2 text-gray-900">
                    {roleLabel(model.effective_required_role)}
                  </td>
                  <td className="px-4 py-2 text-right">
                    <Select
                      aria-label={`Runtime override for ${model.model_id}`}
                      className={`w-32 ${isDraft(model) ? 'border-amber-400' : ''}`}
                      disabled={busy}
                      value={valueOf(model)}
                      options={ROLE_OPTIONS}
                      onValueChange={(value) => change(model, value)}
                    />
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      {editBar}
    </AdminSection>
  );
}
