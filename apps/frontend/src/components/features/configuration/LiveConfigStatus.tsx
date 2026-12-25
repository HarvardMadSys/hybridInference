'use client';

import { useCallback, useEffect, useRef, useState } from 'react';

import {
  getLiveConfigStatus,
  type LiveConfigStatus as LiveStatus,
  type LiveGroupInstance,
  type LiveGroupStatus,
} from '@/lib/api/config';
import { useVisiblePolling } from '@/lib/hooks/useVisiblePolling';
import { getErrorMessage } from '@/lib/utils/errors';
import { useNarrow } from '@/components/features/admin/useNarrow';

import { PILL, TABLE_CELL, TABLE_HEAD_CELL } from '../admin/adminStyles';

/** How often the panel re-reads the status while it is on screen. */
const POLL_MS = 5_000;

type Tone = 'ok' | 'busy' | 'warn' | 'bad' | 'idle';

const TONE_CLASS: Record<Tone, string> = {
  ok: 'bg-emerald-50 text-emerald-700',
  busy: 'bg-sky-50 text-sky-700',
  warn: 'bg-amber-50 text-amber-800',
  bad: 'bg-red-50 text-red-700',
  idle: 'bg-gray-100 text-gray-600',
};

/** One process's standing on a group, in words, with the revision it has reached. */
export function describeInstance(
  instance: LiveGroupInstance,
  revision: number | null,
  epoch: string | null,
): { label: string; tone: Tone } {
  const report = instance.status ?? {};
  if (instance.lifecycle === 'stopped') return { label: 'Stopped', tone: 'idle' };
  if (instance.stale) return { label: 'Unknown — no heartbeat', tone: 'warn' };
  if (!instance.supports) return { label: 'Unsupported build', tone: 'warn' };
  if (report.epoch !== epoch) return { label: 'Not reported yet', tone: 'warn' };
  switch (report.state) {
    case 'applied':
    case 'paused': {
      const current = revision !== null && report.reconciled_revision === revision;
      const name = report.state === 'paused' ? 'Paused (no channel)' : 'Applied';
      return current
        ? { label: name, tone: report.state === 'paused' ? 'idle' : 'ok' }
        : { label: 'Applying', tone: 'busy' };
    }
    case 'applying':
      return { label: 'Applying', tone: 'busy' };
    case 'invalid':
      return { label: 'Invalid — previous values in use', tone: 'bad' };
    case 'failed':
      return { label: 'Failed — previous values in use', tone: 'bad' };
    case 'cleanup_blocked':
      return { label: 'Blocked by cleanup', tone: 'bad' };
    case 'unsupported':
      return { label: 'Unsupported', tone: 'warn' };
    case 'dormant':
      return { label: 'Waiting for restart', tone: 'idle' };
    case 'dormant-frozen':
      return { label: 'Frozen until restart', tone: 'warn' };
    default:
      return { label: 'Not reported yet', tone: 'warn' };
  }
}

function heartbeat(instance: LiveGroupInstance): string {
  const age = instance.heartbeat_age_seconds;
  if (age === null) return '—';
  if (age >= 86400) return `${Math.floor(age / 86400)} d ago`;
  if (age >= 3600) return `${Math.floor(age / 3600)} h ago`;
  if (age >= 60) return `${Math.floor(age / 60)} min ago`;
  return age < 1 ? 'just now' : `${Math.round(age)} s ago`;
}

function contractText(group: LiveGroupStatus): string {
  if (!group.contract) {
    return 'Not activated: saved changes apply after a restart, as before.';
  }
  if (!group.contract.active) {
    return 'Deactivated: processes that applied it keep those values until they restart.';
  }
  return 'Active: saved changes apply without a restart.';
}

function instanceNotes(instance: LiveGroupInstance): string[] {
  const report = instance.status ?? {};
  return [
    report.error_code ? `error: ${report.error_code}` : null,
    report.error_keys?.length ? report.error_keys.join(', ') : null,
    report.cleanup_degraded ? 'cleanup degraded' : null,
    report.pending_keys?.length ? `differs from saved: ${report.pending_keys.join(', ')}` : null,
    report.read_stale ? 'last read failed' : null,
    typeof report.detail?.detector === 'string' ? `detector ${report.detail.detector}` : null,
  ].filter((note): note is string => Boolean(note));
}

function InstanceCard({
  instance,
  standing,
}: {
  instance: LiveGroupInstance;
  standing: { label: string; tone: Tone };
}) {
  const report = instance.status ?? {};
  return (
    <div className="rounded border border-gray-100 bg-white p-2.5">
      <div className="flex items-start justify-between gap-2">
        <div className="min-w-0">
          <p className="break-all font-mono text-[12px] text-gray-900">
            {instance.instance_id}
            {instance.this_process ? (
              <span className="ml-1 font-sans text-[11px] text-gray-500">(this one)</span>
            ) : null}
          </p>
          <p className="break-all text-[11px] text-gray-500">
            {instance.host ?? '—'} · build {instance.build}
          </p>
        </div>
        <span className={`${PILL} ${TONE_CLASS[standing.tone]} shrink-0`}>{standing.label}</span>
      </div>
      <dl className="mt-2 grid grid-cols-2 gap-x-3 gap-y-1 text-[11px]">
        <div>
          <dt className="text-gray-500">Revision</dt>
          <dd className="tabular-nums text-gray-900">
            {report.reconciled_revision ?? '—'}{' '}
            <span className="text-gray-500">(checked {report.checked_revision ?? '—'})</span>
          </dd>
        </div>
        <div>
          <dt className="text-gray-500">Heartbeat</dt>
          <dd className="text-gray-900">{heartbeat(instance)}</dd>
        </div>
        <div className="col-span-2">
          <dt className="text-gray-500">Notes</dt>
          <dd className="text-gray-900">{instanceNotes(instance).join('; ') || '—'}</dd>
        </div>
      </dl>
    </div>
  );
}

function ProcessDetails({
  instances,
  revision,
  epoch,
  stale = false,
}: {
  instances: LiveGroupInstance[];
  revision: number | null;
  epoch: string | null;
  stale?: boolean;
}) {
  const narrow = useNarrow();
  const standings = instances.map((instance) => describeInstance(instance, revision, epoch));
  const needsAttention = standings.some(({ tone }) => tone === 'bad' || tone === 'warn');
  const [open, setOpen] = useState(!stale);
  return (
    <details
      open={open}
      onToggle={(event) => setOpen(event.currentTarget.open)}
      className="rounded border border-gray-100 bg-white"
    >
      <summary
        className={`cursor-pointer select-none px-2.5 py-2 text-[12px] font-medium ${stale ? 'bg-amber-50 text-amber-800' : 'text-gray-700'}`}
      >
        {stale
          ? `Missing heartbeats (${instances.length}) — status unknown`
          : `Reporting processes (${instances.length})${needsAttention ? ' — needs attention' : ''}`}
      </summary>
      {open ? (
        <div className="space-y-2 border-t border-gray-100 px-2.5 py-2.5">
          {stale ? (
            <p className="text-[12px] text-gray-700">
              These processes may still be serving requests. Revisions below are from their last
              reports.
            </p>
          ) : null}
          {narrow ? (
            <div className="space-y-2">
              {instances.map((instance, index) => (
                <InstanceCard
                  key={instance.instance_id}
                  instance={instance}
                  standing={standings[index]}
                />
              ))}
            </div>
          ) : (
            <div className="overflow-x-auto rounded border border-gray-100">
              <table className="min-w-full text-left">
                <thead className="bg-gray-50">
                  <tr>
                    <th scope="col" className={TABLE_HEAD_CELL}>
                      Process
                    </th>
                    <th scope="col" className={TABLE_HEAD_CELL}>
                      State
                    </th>
                    <th scope="col" className={TABLE_HEAD_CELL}>
                      Revision
                    </th>
                    <th scope="col" className={TABLE_HEAD_CELL}>
                      Heartbeat
                    </th>
                    <th scope="col" className={TABLE_HEAD_CELL}>
                      Notes
                    </th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-gray-100">
                  {instances.map((instance, index) => {
                    const report = instance.status ?? {};
                    return (
                      <tr key={instance.instance_id}>
                        <td className={TABLE_CELL}>
                          <span className="font-mono text-[12px]">{instance.instance_id}</span>
                          {instance.this_process ? (
                            <span className="ml-1 text-[11px] text-gray-500">(this one)</span>
                          ) : null}
                          <div className="text-[11px] text-gray-500">
                            {instance.host ?? '—'} · build {instance.build}
                          </div>
                        </td>
                        <td className={TABLE_CELL}>
                          <span className={`${PILL} ${TONE_CLASS[standings[index].tone]}`}>
                            {standings[index].label}
                          </span>
                        </td>
                        <td className={`${TABLE_CELL} tabular-nums`}>
                          {report.reconciled_revision ?? '—'}
                          <span className="text-[11px] text-gray-500">
                            {' '}
                            (checked {report.checked_revision ?? '—'})
                          </span>
                        </td>
                        <td className={TABLE_CELL}>{heartbeat(instance)}</td>
                        <td className={`${TABLE_CELL} text-[12px]`}>
                          {instanceNotes(instance).join('; ') || '—'}
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          )}
        </div>
      ) : null}
    </details>
  );
}

function GroupStatus({ group, status }: { group: LiveGroupStatus; status: LiveStatus }) {
  const version = group.version ?? status.version;
  const revision = version?.revision ?? null;
  const epoch = version?.epoch ?? null;
  const { coverage } = group;
  const registered = group.instances.filter((instance) => instance.lifecycle !== 'stopped');
  const reporting = registered.filter((instance) => !instance.stale);
  const stale = registered.filter((instance) => instance.stale);
  // The server also counts missing heartbeats as unknown. Keep fresh reports
  // with an unknown epoch or state visible in the reporting group.
  const unknown = coverage.unknown - stale.length;
  return (
    <div className="space-y-2">
      <p className="text-[12px] text-gray-700">
        <span className="font-medium text-gray-900">{group.name}</span>{' '}
        <span className="text-gray-500">v{group.schema_version}</span> — {contractText(group)}
      </p>
      <div role="status" className="text-[12px] text-gray-700">
        {registered.length === 0 ? (
          <p>No processes are registered.</p>
        ) : coverage.live === 0 ? (
          <p className="font-medium text-amber-800">
            No recent heartbeats. Configuration status is unknown.
          </p>
        ) : group.contract?.active ? (
          <p>
            Revision {revision ?? '—'} applied on {coverage.converged} of {coverage.live} reporting
            processes.{unknown > 0 ? ` Unknown status on ${unknown}.` : ''}
            {coverage.failed > 0 ? ` Failed on ${coverage.failed}.` : ''}
            {coverage.unsupported > 0 ? ` Unsupported on ${coverage.unsupported}.` : ''}
          </p>
        ) : null}
        {stale.length > 0 && reporting.length > 0 ? (
          <p className="text-amber-800">
            No recent heartbeat from {stale.length} of {coverage.registered} registered processes.
          </p>
        ) : null}
      </div>
      {reporting.length > 0 ? (
        <ProcessDetails instances={reporting} revision={revision} epoch={epoch} />
      ) : null}
      {stale.length > 0 ? (
        <ProcessDetails stale instances={stale} revision={revision} epoch={epoch} />
      ) : null}
      <p className="text-[11px] text-gray-500">
        Coverage is not verified. Older builds may not register. Compare with your deployment&apos;s
        process list.
      </p>
    </div>
  );
}

/**
 * Where the saved configuration stands in every backend process, for the
 * groups that apply without a restart. Shows names, states and revisions only:
 * the endpoint never returns a value.
 */
export function LiveConfigStatus({
  groupName,
  refreshKey,
}: {
  /** The group to show, e.g. `alerts.runtime`. */
  groupName: string;
  /** Changes after each save, so the panel re-reads at once. */
  refreshKey?: string | number | null;
}) {
  const [status, setStatus] = useState<LiveStatus | null>(null);
  const [error, setError] = useState<string | null>(null);

  // Only the latest read may land: the one after a save can overtake a poll.
  const generation = useRef(0);

  const read = useCallback(async () => {
    const mine = ++generation.current;
    try {
      const next = await getLiveConfigStatus();
      if (mine !== generation.current) return;
      setStatus(next);
      setError(null);
    } catch (e) {
      if (mine === generation.current) setError(getErrorMessage(e));
    }
  }, []);

  useEffect(() => {
    void read();
  }, [read, refreshKey]);
  useVisiblePolling(read, POLL_MS);

  const group = status?.groups.find((candidate) => candidate.name === groupName);
  return (
    <section
      aria-label="Applied configuration"
      className="my-3 rounded-lg border border-gray-200 bg-gray-50/60 p-3"
    >
      <h3 className="text-[12px] font-semibold text-gray-900">Applied in each backend process</h3>
      {error ? (
        <p className="mt-1 text-[12px] text-red-700" role="alert">
          Could not read the status: {error}
        </p>
      ) : null}
      {status && !status.database ? (
        <p className="mt-1 text-[12px] text-gray-600">
          This deployment has no database, so settings come from the environment and apply after a
          restart.
        </p>
      ) : null}
      {status?.database ? (
        <div className="mt-2 space-y-2">
          <p className="text-[12px] text-gray-700">
            Saved configuration:{' '}
            <span className="font-mono">
              {group?.source ?? status.source} / epoch{' '}
              {(group?.version ?? status.version)?.epoch ?? '—'} / revision{' '}
              {(group?.version ?? status.version)?.revision ?? '—'}
            </span>
          </p>
          {group ? <GroupStatus group={group} status={status} /> : null}
          <p className="text-[11px] text-gray-500">
            {groupName === 'routing.runtime'
              ? 'Route edits apply across registered backend processes. Model catalog changes marked Restart required still need a backend restart.'
              : 'Applied means the process uses the saved channel and thresholds. Use Send test to check delivery.'}
          </p>
        </div>
      ) : null}
    </section>
  );
}
