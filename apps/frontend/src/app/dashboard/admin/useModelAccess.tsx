'use client';

import { useRef, useState, type ReactNode } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';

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
import { writeEach } from '@/components/features/admin/confirm/writeEach';
import {
  listModelVisibility,
  type AdminModelVisibilityItem,
  type ListAdminModelVisibilityResponse,
} from '@/lib/api/admin';
import { getErrorMessage } from '@/lib/utils/errors';

import { useReportUnsaved } from './useReportUnsaved';

const QUERY_KEY = ['admin', 'model-access'];

/**
 * Who may use each model, for the two sections of Routing → Models that change
 * it (its role, and the applications it is reserved for): one list for both, so
 * each shows what the other saved, and one way to edit it. A choice changes a
 * draft; Save confirms the changed models and writes them one by one.
 */
export function useModelAccess<T>({
  section,
  savedValue,
  same = Object.is,
  write,
  confirmTitle,
  warning,
  savedMessage,
  onToast,
  onUnsavedChange,
}: {
  section: string;
  /** What the gateway holds for a model. */
  savedValue: (model: AdminModelVisibilityItem) => T;
  same?: (a: T, b: T) => boolean;
  write: (modelId: string, value: T, password?: string) => Promise<AdminModelVisibilityItem>;
  /** The confirmation's title for several models. */
  confirmTitle: (count: number) => string;
  /** What the change does, above the confirmation's password. */
  warning: string;
  savedMessage: (modelIds: string[]) => string;
  onToast: (msg: string) => void;
  onUnsavedChange?: (count: number) => void;
}) {
  const queryClient = useQueryClient();
  // Read again each time the tab opens, as an administrator's page is.
  const { data, error, isFetching, refetch } = useQuery({
    queryKey: QUERY_KEY,
    queryFn: listModelVisibility,
    staleTime: 0,
    gcTime: 0,
    retry: false,
  });
  const failed = error !== null && !isFetching;
  const writes = useConfirmAction();
  const password = useRef('');
  const confirmMode = useConfirmMode();
  const withoutPassword = confirmMode !== 'password';
  const spendSso = useSpendAdminSso();
  // Model id → the value chosen for it; only real changes are kept.
  const [drafts, setDrafts] = useState<Record<string, T>>({});
  const [saveError, setSaveError] = useState<string | null>(null);

  const models = data?.models ?? [];
  const isDraft = (model: AdminModelVisibilityItem) => model.model_id in drafts;
  const valueOf = (model: AdminModelVisibilityItem) =>
    isDraft(model) ? drafts[model.model_id] : savedValue(model);
  const withoutDraft = (modelId: string) => (held: Record<string, T>) => {
    const { [modelId]: _dropped, ...rest } = held;
    return rest;
  };
  const change = (model: AdminModelVisibilityItem, value: T) =>
    setDrafts((held) =>
      same(value, savedValue(model))
        ? withoutDraft(model.model_id)(held)
        : { ...held, [model.model_id]: value },
    );

  const cancel = () => {
    if (writes.busy) return;
    setDrafts({});
    setSaveError(null);
  };

  const changed = models.filter(isDraft);
  useReportUnsaved(changed.length, onUnsavedChange);

  const save = () => {
    if (changed.length === 0) return;
    if (confirmMode === 'sso' && changed.length > 1) {
      setSaveError(SSO_ONE_CHANGE);
      return;
    }
    const pending = changed.map((model) => ({ id: model.model_id, value: drafts[model.model_id] }));
    // Written already: a retry from the same confirmation skips them.
    const written = new Set<string>();
    setSaveError(null);
    password.current = '';
    writes.request({
      title:
        pending.length === 1
          ? `Change who may use ${pending[0].id}?`
          : confirmTitle(pending.length),
      confirmLabel: 'Save changes',
      busyLabel: 'Saving…',
      body: (
        <div className="space-y-2">
          <p>
            {warning}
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
            ({ id }) => id,
            async ({ id, value }) => {
              if (written.has(id)) return;
              const updated = await spendSso(() => write(id, value, given || undefined));
              written.add(id);
              queryClient.setQueryData<ListAdminModelVisibilityResponse>(
                QUERY_KEY,
                (held) =>
                  held && {
                    ...held,
                    models: held.models.map((item) => (item.model_id === id ? updated : item)),
                  },
              );
              setDrafts(withoutDraft(id));
            },
          );
        } finally {
          void queryClient.invalidateQueries({ queryKey: ['user', 'models'] });
        }
        password.current = '';
        onToast(savedMessage(pending.map(({ id }) => id)));
      },
    });
  };

  const loadError: ReactNode = failed && (
    <div className="mb-3">
      <AdminNotice
        action={
          <button type="button" onClick={() => void refetch()} className={NOTICE_ACTION}>
            Retry
          </button>
        }
      >
        {getErrorMessage(error)}
      </AdminNotice>
    </div>
  );
  const editBar: ReactNode = (
    <>
      <EditBar
        target={section}
        changeCount={changed.length}
        onCancel={cancel}
        onSave={save}
        busy={writes.busy}
        error={saveError}
        inPlace
      />
      {writes.dialog}
    </>
  );
  return {
    models,
    applications: data?.applications ?? [],
    loading: !data && !failed,
    busy: writes.busy,
    dirty: changed.length > 0,
    isDraft,
    valueOf,
    change,
    loadError,
    editBar,
  };
}
