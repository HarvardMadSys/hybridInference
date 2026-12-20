'use client';

import { useState } from 'react';
import Link from 'next/link';
import { useQuery } from '@tanstack/react-query';
import {
  AdminEmptyState,
  AdminLoading,
  AdminNotice,
  AdminSection,
} from '@/components/features/admin/AdminPrimitives';
import {
  BUTTON_DANGER,
  BUTTON_PRIMARY,
  BUTTON_SECONDARY,
  FIELD_LABEL,
  PANEL_HEADING,
  SECTION,
} from '@/components/features/admin/adminStyles';
import { useConfirmAction } from '@/components/features/admin/confirm/useConfirmAction';
import {
  ReauthPassword,
  useConfirmsWithoutPassword,
} from '@/components/features/admin/confirm/ReauthPassword';
import { useSpendAdminSso } from '@/components/features/admin/confirm/adminSsoReauth';
import { routingModelPath } from '@/components/features/admin/routingRoutes';
import { Switch } from '@/components/ui/Switch';
import {
  changeNimbusInstance,
  nimbusInstancesQuery,
  saveNimbusInstance,
  type NimbusAction,
  type NimbusInstance,
  type NimbusSpec,
  type NimbusVersion,
} from '@/lib/api/nimbus';
import { APIError, conflictMessage, getErrorMessage } from '@/lib/utils/errors';
import { NimbusInstanceEditor } from './NimbusInstanceEditor';

function ModelLinks({ models }: { models: string[] }) {
  return (
    <div className="flex flex-wrap gap-x-3 gap-y-1 text-[12px] text-gray-600">
      {models.length ? 'Routes' : 'No linked routes'}
      {models.map((model) => (
        <Link
          className="break-all font-medium underline"
          key={model}
          href={routingModelPath(model)}
        >
          {model}
        </Link>
      ))}
    </div>
  );
}

function activeRequests(router: NimbusInstance['router_state']) {
  const { leases, in_flight, residents, waiting } = router ?? {};
  if ([leases, in_flight, residents, waiting].every((count) => count == null)) return null;
  // Leases and router stages can describe the same requests. Match the manager's drain count.
  return Math.max(leases ?? 0, (in_flight ?? 0) + (residents ?? 0) + (waiting ?? 0));
}

function Metrics({ instance }: { instance: NimbusInstance }) {
  const router = instance.router_state;
  const cache = router?.cache_mirror;
  const sync = router?.engine_sync;
  const items = [
    ['Policy', router?.policy ?? instance.policy],
    ['Active requests', activeRequests(router)],
    [
      'KV cache (tokens)',
      router?.kv_capacity == null ? null : `${router.kv_in_use ?? '—'} / ${router.kv_capacity}`,
    ],
    [
      'ZMQ cache mirror',
      !cache
        ? null
        : cache.kind !== 'zmq'
          ? 'Off'
          : cache.subscribed
            ? 'Subscribed'
            : 'Disconnected',
    ],
    [
      'Engine sync',
      !sync
        ? null
        : !sync.enabled
          ? 'Off'
          : sync.last_poll_ok == null
            ? 'Pending'
            : !sync.last_poll_ok
              ? 'Poll failed'
              : sync.load_apart
                ? 'Out of sync'
                : 'In sync',
    ],
  ] as const;
  return (
    <dl className="grid grid-cols-2 gap-x-2 gap-y-3 border-y border-gray-100 py-3 lg:grid-cols-5">
      {items.map(([label, value]) => (
        <div key={label} className="first:col-span-2 lg:first:col-span-1">
          <dt className={FIELD_LABEL}>{label}</dt>
          <dd className="mt-1 break-words text-[12px] font-medium tabular-nums text-gray-900 sm:text-[13px]">
            {value ?? '—'}
          </dd>
        </div>
      ))}
    </dl>
  );
}

const STATES = {
  running: 'Running',
  stopped: 'Stopped',
  draining: 'Draining',
  starting: 'Starting',
  backoff: 'Backoff',
  unknown: 'Unknown',
};

function InstanceCard({
  instance,
  managerCurrent,
  disabled,
  edit,
  change,
}: {
  instance: NimbusInstance;
  managerCurrent: boolean;
  disabled: boolean;
  edit: () => void;
  change: (action: NimbusAction, force?: boolean) => void;
}) {
  const { instance_id: id, state, enabled, draining_requests: remaining } = instance;
  const deleteReason = instance.models.length
    ? 'Unlink this instance from all routes first.'
    : enabled || state !== 'stopped' || !managerCurrent
      ? 'Disable this instance and wait for the manager to confirm it has stopped.'
      : undefined;
  const badge =
    state === 'running'
      ? 'bg-emerald-50 text-emerald-700'
      : state === 'stopped'
        ? 'bg-gray-100 text-gray-600'
        : 'bg-amber-50 text-amber-800';
  return (
    <article className={`${SECTION} space-y-3`} aria-label={id}>
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-2">
            <h3 className={`${PANEL_HEADING} break-all`}>{instance.label || id}</h3>
            <span className={`rounded-full px-2 py-0.5 text-[12px] font-medium ${badge}`}>
              {STATES[state]}
              {state === 'draining' && remaining != null ? ` (${remaining} in flight)` : ''}
            </span>
          </div>
          <p className="mt-1 break-all text-[12px] text-gray-600">
            {instance.label && `${id} · `}
            {instance.engine_url}
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <label className="mr-2 flex items-center gap-2 text-[12px] text-gray-700">
            <Switch
              checked={enabled}
              disabled={disabled || state === 'draining'}
              onCheckedChange={(on) => change(on ? 'start' : 'stop')}
            />{' '}
            Enabled
          </label>
          {state === 'draining' ? (
            <>
              <button
                className={BUTTON_DANGER}
                disabled={disabled || !instance.pid}
                onClick={() => change('restart', true)}
              >
                Force Restart
              </button>
              <button
                className={BUTTON_DANGER}
                disabled={disabled || !instance.pid}
                onClick={() => change('stop', true)}
              >
                Force Stop
              </button>
            </>
          ) : enabled && (state === 'running' || state === 'backoff') ? (
            <button
              className={BUTTON_SECONDARY}
              disabled={disabled}
              onClick={() => change('restart')}
            >
              Restart
            </button>
          ) : null}
          <button className={BUTTON_SECONDARY} disabled={disabled} onClick={edit}>
            Edit
          </button>
          <button
            className={BUTTON_DANGER}
            disabled={disabled || !!deleteReason}
            title={deleteReason}
            onClick={() => change('delete')}
          >
            Delete
          </button>
        </div>
      </div>
      <div className="flex flex-wrap justify-between gap-x-4 gap-y-1 text-[12px] text-gray-500">
        <code className="break-all">{instance.lease_socket}</code>
        <span>
          PID {instance.pid ?? '—'} · Uptime{' '}
          {instance.uptime_sec == null ? '—' : `${Math.floor(instance.uptime_sec)}s`} · Restarts{' '}
          {instance.restart_count ?? '—'}
        </span>
      </div>
      {instance.error_code || instance.error_summary ? (
        <AdminNotice>
          <strong>{instance.error_code}</strong> {instance.error_summary}
        </AdminNotice>
      ) : null}
      <Metrics instance={instance} />
      <ModelLinks models={instance.models} />
    </article>
  );
}

export function NimbusManagementTab() {
  const query = useQuery({ ...nimbusInstancesQuery, refetchInterval: 3000, retry: false });
  const { data } = query;
  const writes = useConfirmAction();
  const spendSso = useSpendAdminSso();
  const withoutPassword = useConfirmsWithoutPassword();
  // Poll runtime state without rebasing an open form onto someone else's changes.
  const [editor, setEditor] = useState<{
    version: NimbusVersion;
    instance?: NimbusInstance;
  } | null>(null);
  const [error, setError] = useState<string | null>(null);

  function edit(instance?: NimbusInstance) {
    if (!data) return;
    setError(null);
    setEditor({ version: { epoch: data.epoch, revision: data.revision }, instance });
  }

  async function save(id: string, spec: NimbusSpec) {
    if (!editor) return;
    setError(null);
    const write = async (password?: string) => {
      await saveNimbusInstance(editor.version, id, spec, !editor.instance, password);
      setEditor(null);
      await query.refetch();
    };
    let challenge = false;
    const failure = await writes.perform({
      run: async () => {
        try {
          await write();
        } catch (err) {
          if (err instanceof APIError && err.code === 'ADMIN_CONFIRMATION_REQUIRED') {
            challenge = true;
          } else {
            throw new Error(conflictMessage(err) ?? getErrorMessage(err));
          }
        }
      },
    });
    if (!challenge) {
      setError(failure);
      return;
    }
    const password = { current: '' };
    writes.request({
      title: 'Confirm Nimbus destinations',
      confirmLabel: 'Save instance',
      body: (
        <div className="space-y-2 break-all">
          <p>
            Connect {id} to {spec.engine_url}
            {spec.kv_events_endpoint && ` and ${spec.kv_events_endpoint}`}?
          </p>
          <ReauthPassword valueRef={password} label="Your password" />
        </div>
      ),
      run: async () => {
        if (!password.current && !withoutPassword) throw new Error('Enter your password.');
        await spendSso(() => write(password.current));
      },
    });
  }

  function change(instance: NimbusInstance, action: NimbusAction, force = false) {
    if (!data || (force && !instance.pid)) return;
    const { instance_id: id, draining_requests: remaining } = instance;
    setError(null);
    const run = async () => {
      if (force) {
        const fresh = await query.refetch();
        const current = fresh.data?.instances.find((item) => item.instance_id === id);
        if (fresh.isError || current?.state !== 'draining' || current.pid !== instance.pid)
          throw new Error(
            'Cannot confirm that the same process is still draining. Check its status.',
          );
      }
      await changeNimbusInstance(data, id, action, force ? instance.pid! : undefined);
      await query.refetch();
    };
    if (force || action === 'delete') {
      const label = force ? (action === 'stop' ? 'Force Stop' : 'Force Restart') : 'Delete';
      writes.request({
        title: `${label} ${id}?`,
        confirmLabel: label,
        tone: 'danger',
        body: force
          ? `This will interrupt ${remaining ?? 'all'} remaining local streaming requests on PID ${instance.pid}.`
          : 'This removes the stopped instance and its configuration.',
        run,
      });
    } else {
      void writes.perform({ run }).then(setError);
    }
  }

  const disabled = writes.busy || !!editor || query.isError;
  return (
    <div className="mt-5 space-y-6">
      {writes.dialog}
      {query.isError ? (
        <AdminNotice
          role="alert"
          action={<button onClick={() => void query.refetch()}>Retry</button>}
        >
          {getErrorMessage(query.error)}
        </AdminNotice>
      ) : null}
      {query.isPending ? <AdminLoading label="Loading Nimbus instances…" /> : null}
      {data ? (
        <>
          {!data.manager_reachable ? (
            <AdminNotice tone="warning">
              nimbus-manager is unreachable. External sockets remain available. Saved changes will
              apply when it reconnects.
            </AdminNotice>
          ) : !data.manager_applied ? (
            <AdminNotice tone="warning">
              Waiting for nimbus-manager to apply the saved configuration.
            </AdminNotice>
          ) : null}
          <AdminSection
            title="Managed Nimbus instances"
            description="Each instance manages admission for one SGLang engine. Stopping or restarting lets active requests finish."
            actions={
              <button className={BUTTON_PRIMARY} disabled={disabled} onClick={() => edit()}>
                New instance
              </button>
            }
          >
            <div className="space-y-3">
              {editor ? (
                <NimbusInstanceEditor
                  instance={editor.instance}
                  kvEndpointRequired={data.kv_endpoint_required}
                  busy={writes.busy}
                  error={error}
                  onSave={save}
                  onCancel={() => {
                    setEditor(null);
                    setError(null);
                  }}
                />
              ) : error ? (
                <AdminNotice role="alert" onDismiss={() => setError(null)}>
                  {error}
                </AdminNotice>
              ) : null}
              {data.instances.map((instance) => (
                <InstanceCard
                  key={instance.instance_id}
                  instance={instance}
                  managerCurrent={data.manager_reachable && data.manager_applied}
                  disabled={disabled}
                  edit={() => edit(instance)}
                  change={(action, force) => change(instance, action, force)}
                />
              ))}
              {!editor && !data.instances.length ? (
                <AdminEmptyState title="No managed instances" />
              ) : null}
            </div>
          </AdminSection>
          <AdminSection
            title="External Nimbus sockets"
            description="These sockets run outside nimbus-manager. Edit their bindings in the model catalog."
          >
            <div className="space-y-2">
              {data.external_sockets.map(({ path, models }) => (
                <div className={`${SECTION} space-y-2`} key={path}>
                  <code className="break-all text-[13px] text-gray-900">{path}</code>
                  <ModelLinks models={models} />
                </div>
              ))}
              {!data.external_sockets.length ? (
                <AdminEmptyState title="No external sockets" />
              ) : null}
            </div>
          </AdminSection>
        </>
      ) : null}
    </div>
  );
}
