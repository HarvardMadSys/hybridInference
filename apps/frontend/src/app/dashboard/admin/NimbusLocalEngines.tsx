'use client';

import { useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { AdminLoading, AdminNotice } from '@/components/features/admin/AdminPrimitives';
import {
  BUTTON_DANGER,
  BUTTON_PRIMARY,
  BUTTON_SECONDARY,
  PANEL_HEADING,
} from '@/components/features/admin/adminStyles';
import type { ConfirmAction } from '@/components/features/admin/confirm/useConfirmAction';
import {
  ReauthPassword,
  useConfirmsWithoutPassword,
} from '@/components/features/admin/confirm/ReauthPassword';
import { useSpendAdminSso } from '@/components/features/admin/confirm/adminSsoReauth';
import { Switch } from '@/components/ui/Switch';
import {
  changeNimbusInstance,
  getNimbusModel,
  saveNimbusModel,
  saveNimbusInstance,
  type NimbusEngine,
  type NimbusEngineInput,
  type NimbusInstances,
  type RemoteStrategy,
  type NimbusAction,
  type NimbusInstance,
} from '@/lib/api/nimbus';
import { APIError, conflictMessage, getErrorMessage } from '@/lib/utils/errors';
import { NimbusInstanceEditor } from './NimbusInstanceEditor';

export function useNimbusModel(modelId: string) {
  return useQuery({
    queryKey: ['admin', 'nimbus', 'instances', modelId],
    queryFn: () => getNimbusModel(modelId),
    enabled: !!modelId,
    gcTime: 0,
    refetchInterval: ({ state }) => (state.data?.instances.length ? 5000 : false),
    retry: false,
  });
}

const LOAD_APART_POLLS = 40;

const STATES = {
  running: 'Running',
  stopped: 'Stopped',
  draining: 'Draining',
  starting: 'Starting',
  backoff: 'Backoff',
  unknown: 'Unknown',
};

function ProcessControls({
  instance,
  disabled,
  change,
}: {
  instance: NimbusInstance;
  disabled: boolean;
  change: (action: NimbusAction, force?: boolean) => void;
}) {
  const { state, enabled } = instance;
  const canRestart = !disabled && enabled && (state === 'running' || state === 'backoff');
  return (
    <button
      type="button"
      className={`${BUTTON_SECONDARY} w-[72px] justify-center`}
      disabled={!canRestart}
      onClick={() => change('restart')}
    >
      Restart
    </button>
  );
}

function DrainingNotice({
  instance,
  disabled,
  change,
}: {
  instance: NimbusInstance;
  disabled: boolean;
  change: (action: NimbusAction, force?: boolean) => void;
}) {
  if (instance.state !== 'draining') return null;
  const count = instance.draining_requests;
  return (
    <AdminNotice
      tone="warning"
      action={
        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            className={BUTTON_DANGER}
            disabled={disabled || !instance.pid}
            onClick={() => change('restart', true)}
          >
            Force Restart
          </button>
          <button
            type="button"
            className={BUTTON_DANGER}
            disabled={disabled || !instance.pid}
            onClick={() => change('stop', true)}
          >
            Force Stop
          </button>
        </div>
      }
    >
      Waiting for {count == null ? 'in-flight' : count} active local request
      {count === 1 ? '' : 's'} to finish before completing the process change.
    </AdminNotice>
  );
}

function ProcessStatus({ instance }: { instance: NimbusInstance }) {
  const { state, draining_requests: remaining } = instance;
  const badge =
    state === 'running'
      ? 'bg-emerald-50 text-emerald-700'
      : state === 'stopped'
        ? 'bg-gray-100 text-gray-600'
        : 'bg-amber-50 text-amber-800';

  return (
    <span className={`rounded-full px-2 py-0.5 text-[12px] font-medium ${badge}`}>
      {STATES[state]}
      {state === 'draining' && remaining != null ? ` (${remaining} in flight)` : ''}
    </span>
  );
}

function HealthNotices({ instance }: { instance: NimbusInstance }) {
  const warnings: string[] = [];
  if (instance.state === 'running' && instance.router_state) {
    const { cache_mirror: cache, engine_sync: sync } = instance.router_state;
    if (cache?.kind === 'zmq' && cache.subscribed === false) {
      warnings.push('ZMQ KV cache mirror is disconnected; prefix cache events are not arriving.');
    }
    if (sync?.enabled) {
      if (sync.last_poll_ok === false) {
        warnings.push('SGLang load polling (/v1/loads) failed; check engine connectivity.');
      } else if (
        typeof sync.load_apart === 'number'
          ? sync.load_apart >= LOAD_APART_POLLS
          : Boolean(sync.load_apart)
      ) {
        warnings.push('SGLang engine load disagrees with Nimbus active request tracking.');
      }
    }
  }
  return (
    <>
      {warnings.map((warning) => (
        <AdminNotice key={warning} tone="warning">
          {warning}
        </AdminNotice>
      ))}
      {instance.error_code || instance.error_summary ? (
        <AdminNotice>
          <strong>{instance.error_code}</strong> {instance.error_summary}
        </AdminNotice>
      ) : null}
    </>
  );
}

interface Editor {
  version: NimbusInstances;
  engine?: NimbusEngine;
  instance?: NimbusInstance;
}

export function NimbusLocalEngines({
  modelId,
  query,
  strategy,
  writes,
  onRefresh,
  onEditingChange,
  staticCount,
}: {
  modelId: string;
  query: ReturnType<typeof useNimbusModel>;
  strategy: RemoteStrategy | 'nimbus';
  writes: ConfirmAction;
  onRefresh: (previous: NimbusInstances, current: NimbusInstances) => void;
  onEditingChange: (editing: boolean) => void;
  staticCount: number;
}) {
  const { data } = query;
  const spendSso = useSpendAdminSso();
  const withoutPassword = useConfirmsWithoutPassword();
  // Poll process status without rebasing a form onto another administrator's changes.
  const [editor, setEditor] = useState<Editor | null>(null);
  const [error, setError] = useState<string | null>(null);
  function edit(engine?: NimbusEngine, instance?: NimbusInstance) {
    if (!data) return;
    setError(null);
    onEditingChange(true);
    setEditor({ version: data, engine, instance });
  }

  function close() {
    setEditor(null);
    setError(null);
    onEditingChange(false);
  }

  async function refresh(version: NimbusInstances) {
    const fresh = await query.refetch();
    if (!fresh.isError && fresh.data) onRefresh(version, fresh.data);
  }

  // Engine edits must never activate a draft policy or silently submit cloud defaults.
  async function saveEngines(
    version: NimbusInstances,
    engines: NimbusEngineInput[],
    password?: string,
  ) {
    const { active, remote_strategy, cloud_ttft, cloud_max_input_tokens } = version.model;
    await saveNimbusModel(
      version,
      modelId,
      {
        remote_strategy,
        cloud_ttft,
        cloud_max_input_tokens,
        engines,
        strategy: version.strategy ?? (active ? 'nimbus' : strategy),
      },
      password,
    );
    await refresh(version);
  }

  async function save(input: NimbusEngineInput) {
    if (!editor) return;
    const { version, instance, engine } = editor;
    setError(null);
    const write = async (password?: string) => {
      if (instance && !engine && input.spec) {
        // Managed processes bound to legacy catalog rows keep their static route.
        await saveNimbusInstance(version, instance.instance_id, input.spec, password);
        await refresh(version);
      } else {
        const rows = version.model.engines;
        await saveEngines(
          version,
          engine ? rows.map((row) => (row.route_id === engine.route_id ? input : row)) : [input],
          password,
        );
      }
      close();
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
            if (err instanceof APIError && err.status === 409) void query.refetch();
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
      confirmLabel: 'Save engine',
      body: (
        <div className="space-y-2 break-all">
          <p>
            Connect {modelId} to {input.base_url}
            {input.spec?.kv_events_endpoint && ` and ${input.spec.kv_events_endpoint}`}
            {input.admission_lease_socket && ` via ${input.admission_lease_socket}`}?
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
      await refresh(data);
    };

    if (force) {
      const label = action === 'stop' ? 'Force Stop' : 'Force Restart';
      writes.request({
        title: `${label} ${instance.label || instance.engine_url}?`,
        confirmLabel: label,
        tone: 'danger',
        body: `This will interrupt ${remaining ?? 'all'} remaining local streaming requests on PID ${instance.pid}.`,
        run,
      });
    } else {
      void writes.perform({ run }).then(setError);
    }
  }

  function remove(engine: NimbusEngine) {
    if (!data) return;
    writes.request({
      title: `Remove ${engine.base_url}?`,
      body: engine.instance_id
        ? 'Remove the local route and its stopped process configuration.'
        : 'Remove the local route. The external process stays running.',
      confirmLabel: 'Remove engine',
      tone: 'danger',
      run: () =>
        saveEngines(
          data,
          data.model.engines.filter((row) => row.route_id !== engine.route_id),
        ),
    });
  }

  function toggleRoute(engine: NimbusEngine) {
    if (!data) return;
    const rows = data.model.engines.map((row) =>
      row.route_id === engine.route_id ? { ...row, disabled: !row.disabled } : row,
    );
    void writes.perform({ run: () => saveEngines(data, rows) }).then(setError);
  }

  const disabled = writes.busy || !!editor || query.isError;
  const engines = data?.model.engines ?? [];
  const instances = data?.instances ?? [];
  const managed = new Map(instances.map((instance) => [instance.instance_id, instance]));
  const legacy = instances.filter(
    (instance) => !engines.some((row) => row.instance_id === instance.instance_id),
  );

  function row(engine: NimbusEngine | undefined, instance?: NimbusInstance) {
    const address = instance?.engine_url ?? engine?.base_url;
    const requiredByActivePolicy = Boolean(data?.model.active) && !staticCount;
    const processStopped =
      !engine?.instance_id ||
      (!instance?.enabled &&
        instance?.state === 'stopped' &&
        data?.manager_reachable &&
        data.manager_applied);
    const removable = processStopped && !requiredByActivePolicy;
    const removeHint = !processStopped
      ? 'Stop the process and wait for the manager to confirm it has stopped.'
      : requiredByActivePolicy
        ? 'Switch Routing policy to Fixed or RouteWise before removing the local engine.'
        : undefined;
    const lockExternalEnabled = Boolean(
      engine && !engine.instance_id && !engine.disabled && requiredByActivePolicy,
    );
    return (
      <article
        key={engine?.route_id ?? instance?.instance_id}
        className="space-y-3 rounded-lg border border-gray-200 p-3"
        aria-label={instance?.label || address}
      >
        <div className="flex flex-col gap-3 lg:grid lg:grid-cols-[minmax(0,1fr)_auto] lg:items-center lg:gap-4">
          <div className="min-w-0">
            <div className="flex flex-wrap items-center gap-2">
              <h4 className={`${PANEL_HEADING} break-all`}>{instance?.label || address}</h4>
              {instance ? (
                <ProcessStatus instance={instance} />
              ) : (
                <span className="text-gray-500">
                  {engine?.instance_id ? 'Process status unavailable' : 'External socket'}
                </span>
              )}
            </div>
            <p className="mt-1 break-all text-[12px] text-gray-600">
              {[
                instance?.label && address,
                engine?.provider_model_id,
                instance && (instance.router_state?.policy ?? instance.policy),
                engine && !engine.instance_id && engine.admission_lease_socket,
              ]
                .filter(Boolean)
                .join(' · ')}
            </p>
          </div>
          <div className="flex flex-wrap items-center gap-x-4 gap-y-2 sm:grid sm:grid-cols-[100px_220px] sm:items-center sm:gap-3">
            <div>
              {instance ? (
                <label className="inline-flex items-center gap-2 whitespace-nowrap text-[12px] text-gray-700">
                  <Switch
                    checked={instance.enabled}
                    disabled={disabled || instance.state === 'draining'}
                    onCheckedChange={(on) => change(instance, on ? 'start' : 'stop')}
                  />{' '}
                  Enabled
                </label>
              ) : engine && !engine.instance_id ? (
                <label
                  className="inline-flex items-center gap-2 whitespace-nowrap text-[12px] text-gray-700"
                  title={
                    lockExternalEnabled
                      ? 'Switch Routing policy to Fixed or RouteWise before disabling the local engine.'
                      : undefined
                  }
                >
                  <Switch
                    checked={!engine.disabled}
                    disabled={disabled || lockExternalEnabled}
                    onCheckedChange={() => toggleRoute(engine)}
                  />{' '}
                  Enabled
                </label>
              ) : (
                <label className="inline-flex items-center gap-2 whitespace-nowrap text-[12px] text-gray-500">
                  <Switch checked={false} disabled /> Enabled
                </label>
              )}
            </div>
            <div className="flex items-center justify-end gap-2">
              {instance ? (
                <ProcessControls
                  instance={instance}
                  disabled={disabled}
                  change={(action, force) => change(instance, action, force)}
                />
              ) : null}
              <button
                type="button"
                className={`${BUTTON_SECONDARY} w-[56px] justify-center`}
                disabled={disabled || (!!engine?.instance_id && !instance)}
                onClick={() => edit(engine, instance)}
              >
                Edit
              </button>
              {engine ? (
                <button
                  type="button"
                  className={`${BUTTON_DANGER} w-[76px] justify-center`}
                  disabled={disabled || !removable}
                  title={removeHint}
                  onClick={() => remove(engine)}
                >
                  Remove
                </button>
              ) : (
                <span aria-hidden className="hidden w-[76px] sm:inline-block" />
              )}
            </div>
          </div>
        </div>
        {instance && (
          <DrainingNotice
            instance={instance}
            disabled={disabled}
            change={(action, force) => change(instance, action, force)}
          />
        )}
        {instance && <HealthNotices instance={instance} />}
      </article>
    );
  }

  const hasLocalEngine = engines.length > 0 || staticCount > 0 || legacy.length > 0;
  const hasDynamicControls =
    query.isError ||
    query.isPending ||
    !!editor ||
    !!error ||
    engines.length > 0 ||
    legacy.length > 0 ||
    !staticCount ||
    (!!data && (!data.manager_reachable || !data.manager_applied));

  return (
    <div>
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-gray-100 px-4 py-3">
        <div className="flex flex-wrap items-center gap-2">
          <h3 className="text-[14px] font-semibold text-gray-900">Local</h3>
          <span className="rounded bg-gray-100 px-1.5 py-0.5 text-[11px] font-medium text-gray-700">
            Nimbus
          </span>
          {strategy !== 'nimbus' && (
            <span className="text-[12px] text-gray-500">
              Inactive while policy is {strategy === 'fixed' ? 'Fixed' : 'RouteWise'}
            </span>
          )}
        </div>
        {!hasLocalEngine && (
          <button
            type="button"
            className={BUTTON_PRIMARY}
            disabled={disabled || !data}
            onClick={() => edit()}
          >
            Add local engine
          </button>
        )}
      </div>
      {hasDynamicControls && (
        <div className="space-y-3 p-4">
          {query.isError && (
            <AdminNotice
              role="alert"
              action={
                <button type="button" onClick={() => void query.refetch()}>
                  Retry
                </button>
              }
            >
              {getErrorMessage(query.error)}
            </AdminNotice>
          )}
          {query.isPending && <AdminLoading label="Loading local engines…" />}
          {data && (
            <>
              {!data.manager_reachable ? (
                <AdminNotice tone="warning">
                  nimbus-manager is unreachable. External sockets remain available. Saved changes
                  will apply when it reconnects.
                </AdminNotice>
              ) : (
                !data.manager_applied && (
                  <AdminNotice tone="warning">
                    Waiting for nimbus-manager to apply the saved configuration.
                  </AdminNotice>
                )
              )}
              {editor ? (
                <NimbusInstanceEditor
                  engine={editor.engine}
                  instance={editor.instance}
                  runtimeDir={data.runtime_dir}
                  kvEndpointRequired={data.kv_endpoint_required}
                  busy={writes.busy}
                  error={error}
                  onSave={save}
                  onCancel={close}
                />
              ) : (
                error && (
                  <AdminNotice role="alert" onDismiss={() => setError(null)}>
                    {error}
                  </AdminNotice>
                )
              )}
              {engines.map((engine) =>
                row(engine, engine.instance_id ? managed.get(engine.instance_id) : undefined),
              )}
              {legacy.map((instance) => row(undefined, instance))}
              {!editor && !engines.length && !staticCount && !legacy.length && (
                <p className="py-2 text-center text-[13px] text-gray-500">
                  No local routes configured.
                </p>
              )}
            </>
          )}
        </div>
      )}
    </div>
  );
}
