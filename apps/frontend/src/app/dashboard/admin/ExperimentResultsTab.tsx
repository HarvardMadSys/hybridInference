'use client';

import dynamic from 'next/dynamic';
import Link from 'next/link';
import { usePathname, useRouter, useSearchParams } from 'next/navigation';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';

import {
  AdminEmptyState,
  AdminLoading,
  AdminNotice,
  AdminSection,
} from '@/components/features/admin/AdminPrimitives';
import { FORM_LABEL, NOTICE_ACTION, PILL } from '@/components/features/admin/adminStyles';
import { ExperimentPairsPanel } from '@/components/features/admin/ExperimentPairsPanel';
import { EXPERIMENTS_TAB_PATH } from '@/components/features/admin/experimentRoutes';
import {
  INACTIVE_REASON_LABELS,
  KIND_LABELS,
  SUMMARY_WINDOW_OPTIONS,
  formatCount,
  formatPercent,
  formatWhen,
  hasExpired,
  labelOf,
  surfacesLabel,
  variantLabel,
} from '@/components/features/admin/experimentText';
import { Select, type SelectOption } from '@/components/ui/Select';
import {
  EXPERIMENT_SURFACES,
  listExperiments,
  type Experiment,
  type ExperimentSummary,
  type ExperimentSummaryHours,
  type ExperimentVersionCount,
} from '@/lib/api/admin';
import { APIError, getErrorMessage } from '@/lib/utils/errors';

// Carries the recharts bundle; the experiment and its samples show first.
const ExperimentSummaryPanel = dynamic(
  () =>
    import('@/components/features/admin/ExperimentSummaryPanel').then(
      (m) => m.ExperimentSummaryPanel,
    ),
  { ssr: false, loading: () => <AdminLoading /> },
);

const DEFAULT_WINDOW: ExperimentSummaryHours = 24;
/** The version picker's value for every version. */
const EVERY_VERSION = 'all';

/**
 * The experiments in the order the picker lists them: running first, then the
 * most recently saved, so the one being watched is at the top.
 */
export function pickerOrder(experiments: readonly Experiment[]): Experiment[] {
  const savedAt = (experiment: Experiment) =>
    experiment.updated_at ? Date.parse(experiment.updated_at) : Number.NEGATIVE_INFINITY;
  return [...experiments].sort(
    (a, b) =>
      Number(b.state === 'running') - Number(a.state === 'running') ||
      savedAt(b) - savedAt(a) ||
      a.experiment_id.localeCompare(b.experiment_id),
  );
}

/** The window an address names (`window=7d`), or the default for any other. */
export function windowFromParam(value: string | null): ExperimentSummaryHours {
  return SUMMARY_WINDOW_OPTIONS.find((option) => option.label === value)?.hours ?? DEFAULT_WINDOW;
}

/** The version an address names (`version=3`), or null for every version. */
export function versionFromParam(value: string | null): number | null {
  if (!value || !/^\d+$/.test(value)) return null;
  const version = Number.parseInt(value, 10);
  return version >= 1 && Number.isSafeInteger(version) ? version : null;
}

/** The APIs an experiment copies, for a sentence: "every API", or their names. */
function apisPhrase(surfaces: readonly string[]): string {
  const label = surfacesLabel(surfaces, EXPERIMENT_SURFACES);
  return label === 'Every API' ? 'every API' : label;
}

function windowLabel(hours: ExperimentSummaryHours): string {
  return SUMMARY_WINDOW_OPTIONS.find((option) => option.hours === hours)?.label ?? `${hours}h`;
}

/** What an experiment is doing, in one word, for the picker. */
function stateWord(experiment: Experiment): string {
  if (experiment.active) return 'running';
  if (experiment.state === 'running' && !hasExpired(experiment)) {
    return labelOf(INACTIVE_REASON_LABELS, experiment.inactive_reason).toLowerCase();
  }
  return hasExpired(experiment) ? 'expired' : 'stopped';
}

/**
 * The version picker's options: every version, then each version the window
 * holds samples of, newest first, with the current version and the one the
 * address names kept even when the window holds none of theirs.
 */
export function versionOptions(
  versions: readonly ExperimentVersionCount[],
  current: number,
  chosen: number | null,
): SelectOption[] {
  const counts = new Map(versions.map((row) => [row.version, row.samples]));
  const listed = new Set<number>(counts.keys());
  listed.add(current);
  if (chosen !== null) listed.add(chosen);
  return [
    { value: EVERY_VERSION, label: 'Every version' },
    ...[...listed]
      .sort((a, b) => b - a)
      .map((version) => {
        const samples = counts.get(version);
        return {
          value: String(version),
          label: `Version ${version}${version === current ? ' (current)' : ''}`,
          description:
            samples === undefined
              ? 'No samples in this window'
              : `${formatCount(samples)} ${samples === 1 ? 'sample' : 'samples'} in this window`,
        };
      }),
  ];
}

/**
 * Admin → Experiments → Results: one experiment's comparison and samples.
 *
 * The address keeps what is shown, so a link or a reload opens the same view:
 * `experiment` names the experiment (the first in {@link pickerOrder} when it
 * names none), `window` the window and `version` the version whose samples
 * count (every version when it names none). The picker lists every stored
 * experiment, stopped and expired ones included, since their results stay
 * until the retention removes them.
 */
export function ExperimentResultsTab() {
  const router = useRouter();
  const pathname = usePathname();
  const searchParams = useSearchParams();
  const [experiments, setExperiments] = useState<Experiment[] | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  // The versions the shown summary's window holds, keyed by what it covers.
  const [versions, setVersions] = useState<{
    key: string;
    rows: ExperimentVersionCount[];
  } | null>(null);
  const loadSeq = useRef(0);

  const load = useCallback(async () => {
    const seq = ++loadSeq.current;
    setLoading(true);
    try {
      const next = await listExperiments();
      if (seq !== loadSeq.current) return;
      setExperiments(next.experiments);
      setLoadError(null);
    } catch (err) {
      if (seq !== loadSeq.current) return;
      setLoadError(err instanceof APIError && err.message ? err.message : getErrorMessage(err));
    } finally {
      if (seq === loadSeq.current) setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const ordered = useMemo(() => pickerOrder(experiments ?? []), [experiments]);
  const named = searchParams?.get('experiment') ?? null;
  const experimentId = named ?? ordered[0]?.experiment_id ?? null;
  const experiment = ordered.find((row) => row.experiment_id === experimentId) ?? null;
  const hours = windowFromParam(searchParams?.get('window') ?? null);
  const version = versionFromParam(searchParams?.get('version') ?? null);
  const versionsKey = `${experimentId ?? ''}\u0000${hours}`;
  const windowVersions = versions?.key === versionsKey ? versions.rows : [];

  /** Write the view into the address; a null drops the parameter. */
  const show = useCallback(
    (changes: Record<string, string | null>) => {
      const params = new URLSearchParams(searchParams?.toString() ?? '');
      for (const [name, value] of Object.entries(changes)) {
        if (value === null) params.delete(name);
        else params.set(name, value);
      }
      const query = params.toString();
      router.replace(query ? `${pathname}?${query}` : (pathname ?? ''), { scroll: false });
    },
    [pathname, router, searchParams],
  );

  const onSummary = useCallback(
    (summary: ExperimentSummary) => {
      if (summary.experiment_id !== experimentId || summary.hours !== hours) return;
      setVersions({ key: versionsKey, rows: summary.versions });
    },
    [experimentId, hours, versionsKey],
  );

  if (loading && experiments === null) {
    return <AdminLoading label="Loading experiments…" />;
  }
  if (experiments === null) {
    return (
      <AdminNotice
        role="alert"
        action={
          <button type="button" className={NOTICE_ACTION} onClick={() => void load()}>
            Retry
          </button>
        }
      >
        Could not load the experiments: {loadError}
      </AdminNotice>
    );
  }
  if (ordered.length === 0) {
    return (
      <AdminEmptyState title="No experiments yet.">
        Create one in{' '}
        <Link href={EXPERIMENTS_TAB_PATH} prefetch={false} className="underline">
          Experiments
        </Link>
        ; its results show here once its first samples are written.
      </AdminEmptyState>
    );
  }

  const experimentOptions: SelectOption[] = ordered.map((row) => ({
    value: row.experiment_id,
    label: row.name,
    description: `${row.experiment_id} · ${stateWord(row)}`,
    keywords: row.source_model,
  }));
  if (experimentId !== null && experiment === null) {
    experimentOptions.unshift({
      value: experimentId,
      label: experimentId,
      description: 'Not found',
    });
  }

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-end gap-4">
        <div className="min-w-[16rem]">
          <span id="experiment-results-picker" className={FORM_LABEL}>
            Experiment
          </span>
          <Select
            aria-labelledby="experiment-results-picker"
            className="w-80 max-w-full"
            value={experimentId ?? ''}
            onValueChange={(value) => show({ experiment: value, version: null })}
            options={experimentOptions}
          />
        </div>
        {loadError ? (
          <AdminNotice
            action={
              <button type="button" className={NOTICE_ACTION} onClick={() => void load()}>
                Retry
              </button>
            }
          >
            Could not refresh the experiments: {loadError}
          </AdminNotice>
        ) : null}
      </div>

      {experiment === null ? (
        <AdminNotice tone="warning" role="status">
          There is no experiment <code className="text-[12px]">{experimentId}</code>: it may have
          been deleted, and its results with it. Choose another above.
        </AdminNotice>
      ) : (
        <ExperimentResults
          key={experiment.experiment_id}
          experiment={experiment}
          hours={hours}
          version={version}
          windowVersions={windowVersions}
          onSummary={onSummary}
          onWindow={(next) => show({ window: next === DEFAULT_WINDOW ? null : windowLabel(next) })}
          onVersion={(next) => show({ version: next === null ? null : String(next) })}
        />
      )}
    </div>
  );
}

/** One experiment's comparison and samples, over one window and version. */
function ExperimentResults({
  experiment,
  hours,
  version,
  windowVersions,
  onSummary,
  onWindow,
  onVersion,
}: {
  experiment: Experiment;
  hours: ExperimentSummaryHours;
  version: number | null;
  windowVersions: readonly ExperimentVersionCount[];
  onSummary: (summary: ExperimentSummary) => void;
  onWindow: (hours: ExperimentSummaryHours) => void;
  onVersion: (version: number | null) => void;
}) {
  const current = experiment.version;
  const sampledVersions = windowVersions.map((row) => row.version).sort((a, b) => a - b);
  return (
    <AdminSection
      title={`Results: ${experiment.name}`}
      description={
        <>
          The user&apos;s request against its shadow, sent to{' '}
          <code className="text-[12px]">
            {variantLabel(experiment.variant, experiment.source_model)}
          </code>
          , for {formatPercent(experiment.rate)} of the requests to{' '}
          <code className="text-[12px]">{experiment.source_model}</code> from{' '}
          {apisPhrase(experiment.filters.surfaces)}. A window never reaches back before the
          experiment was created.
        </>
      }
      actions={
        <>
          <span className={`${PILL} bg-indigo-50 text-indigo-700`}>
            {labelOf(KIND_LABELS, experiment.variant.kind)}
          </span>
          <div
            role="group"
            aria-label="Results window"
            className="inline-flex overflow-hidden rounded-lg border border-gray-200 bg-white"
          >
            {SUMMARY_WINDOW_OPTIONS.map((option) => (
              <button
                key={option.hours}
                type="button"
                aria-pressed={hours === option.hours}
                onClick={() => onWindow(option.hours)}
                className={`px-3 py-1 text-[12px] font-medium transition ${
                  hours === option.hours
                    ? 'bg-gray-900 text-white'
                    : 'text-gray-600 hover:bg-gray-50'
                }`}
              >
                {option.label}
              </button>
            ))}
          </div>
          <Select
            aria-label="Version"
            className="w-48"
            value={version === null ? EVERY_VERSION : String(version)}
            onValueChange={(value) =>
              onVersion(value === EVERY_VERSION ? null : versionFromParam(value))
            }
            options={versionOptions(windowVersions, current, version)}
          />
        </>
      }
    >
      <div className="space-y-6">
        {version !== null && version !== current ? (
          <AdminNotice tone="warning" role="status">
            These are the samples of version {version}. The experiment is now at version {current}
            {experiment.updated_at ? `, saved ${formatWhen(experiment.updated_at)}` : ''}
            {experiment.updated_by ? ` by ${experiment.updated_by}` : ''}, so what it runs may have
            changed since.
          </AdminNotice>
        ) : null}
        {version === null && sampledVersions.length > 1 ? (
          <p className="text-[12px] text-gray-500">
            This window holds the samples of versions {sampledVersions.join(', ')}. Choose a version
            to read only the samples taken since an edit.
          </p>
        ) : null}
        <ExperimentSummaryPanel
          experimentId={experiment.experiment_id}
          hours={hours}
          version={version}
          onSummary={onSummary}
        />
        <ExperimentPairsPanel
          experimentId={experiment.experiment_id}
          hours={hours}
          version={version}
        />
      </div>
    </AdminSection>
  );
}
