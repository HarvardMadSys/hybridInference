'use client';

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';

import { useAuth } from '@/components/providers';
import { isDocumentKeptSignedOut } from '@/lib/api/client';
import {
  getOpenInfraDashboard,
  getOpenInfraHistory,
  type FleetHealth,
  type OpenInfraDashboard,
  type OpenInfraHistory,
} from '@/lib/api/openinfra';
import { fill } from '@/lib/utils/interpolate';
import { buildCharts, type ChartSpec } from './charts';
import { ExportControl } from './ExportControl';
import { NONE, useInfraFormat, type InfraFormat } from './format';
import { GrainControl, GrainPasswordDialog, savePassword, savedPassword } from './GrainControl';
import { smallButton } from './InfraDialog';
import {
  DEFAULT_HOURS,
  RANGES,
  bucketTokens,
  deployFromHash,
  deployKey,
  deploySummaries,
  filterDash,
  filterHist,
  findDeploy,
  grainAccess,
  grainFromSearch,
  isFine,
  historyRows,
  hoursFromSearch,
  kpisFromHist,
  perMin,
  prefillDecodeTps,
  resolveDeploy,
  viewFleet,
  type RangeKpis,
} from './model';
import { Disclosure, Glossary, ModelCards } from './overview';
import {
  EngineCards,
  GpuFleet,
  KpiTiles,
  RecentRequests,
  RequestShape,
  SectionHeading,
  ServedSection,
  type Tile,
} from './sections';
import { ChartPanel } from './TimeSeriesChart';

/**
 * The charts every reader sees, in the order they tell the story: how much a
 * model serves, how fast, and how full it is. The others wait behind "More".
 */
const KEY_CHARTS = {
  gpu: ['gpu-sm', 'gpu-vram', 'gpu-power', 'gpu-temp'],
  engine: ['requests-per-min', 'tokens-per-min', 'ttft', 'itl', 'requests', 'kv-cache'],
} as const;

/** *charts* split into the key ones, in *keys*' order, and the rest, in theirs. */
export function splitCharts(
  charts: readonly ChartSpec[],
  keys: readonly string[],
): { key: ChartSpec[]; more: ChartSpec[] } {
  const byId = new Map(charts.map((spec) => [spec.id, spec]));
  return {
    key: keys.flatMap((id) => byId.get(id) ?? []),
    more: charts.filter((spec) => !keys.includes(spec.id)),
  };
}

/** How often the page asks for fresh numbers while it is visible. */
export const REFRESH_MS = 30_000;
/** How often over the last 15 minutes, whose points are 5 seconds apart. */
export const FAST_REFRESH_MS = 5_000;

/** How often while it draws a fine history, more than 7,200 points a line: it is large. */
export const FINE_REFRESH_MS = 300_000;

/** How often the page refreshes while it shows the last `hours`, a point per `grain` seconds. */
export function refreshMs(hours: number, grain: number | null = null): number {
  if (grain !== null && isFine(hours, grain)) return FINE_REFRESH_MS;
  return hours <= 0.25 ? FAST_REFRESH_MS : REFRESH_MS;
}

/** Record the range and the spacing in the address, so it can be shared as is. */
function writeAddress(hours: number, grain: number | null, mode: 'push' | 'replace'): void {
  const url = new URL(window.location.href);
  if (hours === DEFAULT_HOURS) url.searchParams.delete('hours');
  else url.searchParams.set('hours', String(hours));
  if (grain === null) url.searchParams.delete('grain');
  else url.searchParams.set('grain', String(grain));
  const next = `${url.pathname}${url.search}${url.hash}`;
  if (next === `${window.location.pathname}${window.location.search}${window.location.hash}`) {
    return;
  }
  if (mode === 'push') window.history.pushState(null, '', next);
  else window.history.replaceState(null, '', next);
}

type Phase = 'loading' | 'ready' | 'unavailable' | 'error';

const PILL: Record<FleetHealth, string> = {
  healthy: 'border-emerald-200 bg-emerald-50 text-emerald-700',
  busy: 'border-amber-200 bg-amber-50 text-amber-800',
  degraded: 'border-red-200 bg-red-50 text-red-700',
  offline: 'border-gray-200 bg-gray-100 text-gray-600',
};

function fleetLabel(fleet: FleetHealth, f: InfraFormat): string {
  const { t } = f;
  switch (fleet) {
    case 'healthy':
      return t('openinfra.fleet.healthy', 'healthy');
    case 'busy':
      return t('openinfra.fleet.busy', 'busy');
    case 'degraded':
      return t('openinfra.fleet.degraded', 'degraded');
    default:
      return t('openinfra.fleet.offline', 'offline');
  }
}

function rangeButtonLabel(hours: number, f: InfraFormat): { label: string; title: string } {
  const { t } = f;
  if (hours === 0.25) {
    return {
      label: t('openinfra.range.15m', '15m'),
      title: t('openinfra.range.15m_title', '5-second averages'),
    };
  }
  if (hours === 2) {
    return {
      label: t('openinfra.range.2h', '2h'),
      title: t('openinfra.range.2h_title', '1-minute averages'),
    };
  }
  if (hours === 24) {
    return {
      label: t('openinfra.range.24h', '24h'),
      title: t('openinfra.range.24h_title', '20-minute averages'),
    };
  }
  return {
    label: t('openinfra.range.7d', '7d'),
    title: t('openinfra.range.7d_title', 'hourly averages'),
  };
}

/** What a figure is: an average over the range shown, or the live snapshot. */
function rangeNote(averaged: boolean, hours: number, f: InfraFormat): string {
  const { t } = f;
  if (!averaged) return t('openinfra.range.live', 'live');
  if (hours > 48) {
    return fill(t('openinfra.range.avg_days', '{days}d avg'), { days: f.n(hours / 24, 1) });
  }
  if (hours < 1) {
    return fill(t('openinfra.range.avg_minutes', '{minutes}m avg'), {
      minutes: f.n(hours * 60, 0),
    });
  }
  return fill(t('openinfra.range.avg_hours', '{hours}h avg'), { hours: f.n(hours, 2) });
}

function UpdatedAgo({ ts, f }: { ts: number; f: InfraFormat }) {
  const { t } = f;
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, []);
  return (
    <span className="text-sm text-gray-500">
      {fill(t('openinfra.updated', 'Updated {ago}'), { ago: f.ago(ts, now) })}
    </span>
  );
}

function ChartGrid({
  charts,
  deploy,
  f,
  columns,
}: {
  charts: ChartSpec[];
  deploy: string;
  f: InfraFormat;
  columns: 'two' | 'three';
}) {
  return (
    <div className={`grid gap-3 md:grid-cols-2 ${columns === 'three' ? 'xl:grid-cols-3' : ''}`}>
      {charts.map((spec) => (
        <ChartPanel key={spec.id} spec={spec} deploy={deploy} f={f} />
      ))}
    </div>
  );
}

function tiles(k: RangeKpis, hours: number, f: InfraFormat) {
  const { t } = f;
  const range = rangeNote(k.averaged, hours, f);
  const memPct = k.memory_total_mb ? (100 * (k.memory_used_mb || 0)) / k.memory_total_mb : null;
  const ramPct = k.ram_total_mb ? (100 * (k.ram_used_mb || 0)) / k.ram_total_mb : null;
  const total = prefillDecodeTps(k);
  const host: Tile[] = [
    {
      key: 'cpu',
      label: t('openinfra.kpi.cpu', 'CPU'),
      value: f.pct(k.cpu_util_pct),
      hint: fill(t('openinfra.kpi.cpu_hint', '{range} · load {load}'), {
        range,
        load: f.n(k.load1, 2),
      }),
    },
    {
      key: 'ram',
      label: t('openinfra.kpi.ram', 'Memory'),
      value: f.pct(ramPct),
      hint: fill(t('openinfra.kpi.memory_hint', '{range} · {used} / {total} GB'), {
        range,
        used: f.gb(k.ram_used_mb),
        total: f.gb(k.ram_total_mb),
      }),
    },
  ];
  const gpu: Tile[] = [
    {
      key: 'sm',
      label: t('openinfra.kpi.sm', 'GPU busy'),
      value: f.pct(k.avg_utilization_pct),
      hint: fill(t('openinfra.kpi.sm_hint', '{range} · tensor {tensor}'), {
        range,
        tensor:
          k.tensor_active === null || k.tensor_active === undefined
            ? NONE
            : f.pct(k.tensor_active * 100),
      }),
    },
    {
      key: 'vram',
      label: t('openinfra.kpi.vram', 'GPU memory'),
      value: f.pct(memPct),
      hint: fill(t('openinfra.kpi.memory_hint', '{range} · {used} / {total} GB'), {
        range,
        used: f.gb(k.memory_used_mb, 1),
        total: f.gb(k.memory_total_mb, 1),
      }),
    },
  ];
  const engine: Tile[] = [
    {
      key: 'queue',
      label: t('openinfra.kpi.queue', 'Waiting'),
      value: f.n(k.queue_reqs, 1),
      hint: fill(t('openinfra.kpi.queue_hint', '{range} · {running} in progress'), {
        range,
        running: f.n(k.running_reqs, 1),
      }),
    },
    {
      key: 'tokens',
      label: t('openinfra.kpi.tokens', 'Tokens / min'),
      value: total === null ? NONE : f.compact(perMin(total)),
      hint: fill(t('openinfra.kpi.tokens_hint', '{range} · read and written'), { range }),
    },
    {
      key: 'cache',
      label: t('openinfra.kpi.cache_hit', 'Cache hit'),
      value:
        k.cache_hit_rate === null || k.cache_hit_rate === undefined
          ? NONE
          : f.pct(k.cache_hit_rate * 100),
      hint: fill(t('openinfra.kpi.cache_hit_hint', '{range} · prompt tokens reused'), { range }),
    },
    {
      key: 'kv',
      label: t('openinfra.kpi.kv_fill', 'Context memory'),
      value:
        k.token_usage === null || k.token_usage === undefined ? NONE : f.pct(k.token_usage * 100),
      hint:
        k.used_tokens !== null && k.used_tokens !== undefined
          ? fill(t('openinfra.kpi.kv_fill_hint', '{range} · {tokens} tokens held'), {
              range,
              tokens: f.compact(k.used_tokens),
            })
          : range,
    },
  ];
  return { host, gpu, engine };
}

/**
 * The public OpenInfra page: live metrics of the deployment's own servers,
 * one deployment at a time (named after `#` in the address) over the range in
 * `?hours=`, refreshed while the page is visible: every 5 seconds over the last
 * 15 minutes, every 30 seconds otherwise. The charts' points are spaced as the
 * range has them, or as the reader chooses (`?grain=`, in seconds); a spacing
 * too fine for anyone to read asks for the password first. One-second points
 * are an administrator's: read through the admin API, as are every spacing an
 * administrator chooses, without the password; anyone else is not offered them.
 */
export function OpenInfraContent(): JSX.Element {
  const f = useInfraFormat();
  const { t } = f;
  const { state } = useAuth();
  const isAdmin = Boolean(state.user?.is_admin);
  // Who reads is not known until the session is: until then a chosen spacing waits.
  const authLoading = state.loading;

  // Read from the address once mounted, so the server and the first client
  // render agree.
  const [hours, setHours] = useState<number | null>(null);
  // Seconds between the charts' points; null for the range's own spacing.
  const [grain, setGrain] = useState<number | null>(null);
  const [password, setPassword] = useState('');
  // The range and spacing the password is being asked for.
  const [ask, setAsk] = useState<{ hours: number; grain: number; wrong: boolean } | null>(null);
  // Why the charts were sent back to the range's own spacing: the deployment
  // serves none that fine (`unset`), or only an administrator's session reads it.
  const [locked, setLocked] = useState<'unset' | 'admin' | null>(null);
  const [selected, setSelected] = useState('');
  const [dash, setDash] = useState<OpenInfraDashboard | null>(null);
  const [hist, setHist] = useState<OpenInfraHistory | null>(null);
  // The range `hist` covers: another one than chosen while that one loads or fails.
  const [histHours, setHistHours] = useState<number | null>(null);
  const [phase, setPhase] = useState<Phase>('loading');
  const [problem, setProblem] = useState<'history' | 'refresh' | null>(null);
  const [loading, setLoading] = useState(false);
  const loadSeq = useRef(0);
  const inFlight = useRef(false);
  const haveDash = useRef(false);
  const loadedAt = useRef(0);

  useEffect(() => {
    const fromAddress = () => {
      const h = hoursFromSearch(window.location.search);
      const g = grainFromSearch(window.location.search);
      setHours(h);
      setGrain(g !== null && grainAccess(h, g) === 'refused' ? null : g);
      setPassword(savedPassword());
      setSelected(deployFromHash(window.location.hash));
    };
    fromAddress();
    const onHash = () => setSelected(deployFromHash(window.location.hash));
    window.addEventListener('hashchange', onHash);
    window.addEventListener('popstate', fromAddress);
    return () => {
      window.removeEventListener('hashchange', onHash);
      window.removeEventListener('popstate', fromAddress);
    };
  }, []);

  // Only the newest load's answer is used: a range picked meanwhile, or the
  // page closing, makes an older one moot.
  const load = useCallback(async (h: number, g: number | null, pw: string, admin: boolean) => {
    const id = ++loadSeq.current;
    inFlight.current = true;
    setLoading(true);
    const [dashboard, history] = await Promise.all([
      getOpenInfraDashboard(),
      g === null
        ? getOpenInfraHistory(h)
        : admin
          ? getOpenInfraHistory(h, { grain: g, admin: true })
          : getOpenInfraHistory(h, pw ? { grain: g, password: pw } : { grain: g }),
    ]);
    if (id !== loadSeq.current) return;
    inFlight.current = false;
    setLoading(false);
    loadedAt.current = Date.now();
    if (dashboard.status === 'unavailable') {
      setPhase('unavailable');
      return;
    }
    if (dashboard.status === 'error') {
      // Keep what is on screen and say it is stale, rather than blank it.
      if (haveDash.current) setProblem('refresh');
      else setPhase('error');
      return;
    }
    haveDash.current = true;
    setDash(dashboard.data);
    setPhase('ready');
    if (history.status === 'ok') {
      setHist(history.data);
      setHistHours(h);
      setProblem(null);
    } else if (
      g !== null &&
      (history.status === 'password' || history.status === 'locked' || history.status === 'admin')
    ) {
      // Refused at this spacing: the charts go back to the range's own, and
      // the reader is asked for the password, told there is none to give, or
      // told it takes an administrator's session (theirs may have ended).
      setGrain(null);
      writeAddress(h, null, 'replace');
      if (history.status === 'password') {
        savePassword('');
        setPassword('');
        setAsk({ hours: h, grain: g, wrong: Boolean(pw) });
      } else {
        setLocked(history.status === 'admin' ? 'admin' : 'unset');
      }
    } else {
      setProblem('history');
    }
  }, []);

  useEffect(
    () => () => {
      loadSeq.current += 1;
    },
    [],
  );

  // A chosen spacing waits for the session, so an administrator's is read as theirs.
  const waitForAuth = grain !== null && authLoading;
  const adminRead = grain !== null && isAdmin;
  useEffect(() => {
    if (hours === null || waitForAuth) return;
    if (grain !== null && grainAccess(hours, grain, adminRead) === 'admin') {
      // An administrator's spacing in the address of someone else: the range's own.
      setGrain(null);
      writeAddress(hours, null, 'replace');
      return;
    }
    void load(hours, grain, password, adminRead);
    const every = refreshMs(hours, grain);
    // One read at a time: a newer one would discard an answer slower than `every`.
    const refresh = () => {
      if (document.visibilityState !== 'hidden' && !inFlight.current) {
        void load(hours, grain, password, adminRead);
      }
    };
    const timer = setInterval(refresh, every);
    const onVisible = () => {
      if (Date.now() - loadedAt.current >= every) refresh();
    };
    document.addEventListener('visibilitychange', onVisible);
    return () => {
      clearInterval(timer);
      document.removeEventListener('visibilitychange', onVisible);
    };
  }, [hours, grain, password, adminRead, waitForAuth, load]);

  const deploy = dash ? resolveDeploy(dash, selected) : '';

  // An address naming no deployment, or one that is gone, is corrected to the
  // one shown, so it can be shared as is.
  useEffect(() => {
    if (!dash || !deploy) return;
    const wanted = `#${encodeURIComponent(deploy)}`;
    const { hash, pathname, search } = window.location;
    if (
      hash !== wanted &&
      (hash === '' || hash === '#fleet' || !findDeploy(dash, deployFromHash(hash)))
    ) {
      window.history.replaceState(null, '', `${pathname}${search}${wanted}`);
    }
  }, [dash, deploy]);

  const chooseDeploy = (id: string) => {
    const { pathname, search } = window.location;
    const next = `#${encodeURIComponent(id)}`;
    if (window.location.hash !== next) {
      window.history.pushState(null, '', `${pathname}${search}${next}`);
    }
    setSelected(id);
  };

  /** Show the last `h` hours a point per `g` seconds, with `pw` when it needs one. */
  const show = (h: number, g: number | null, pw: string) => {
    writeAddress(h, g, 'push');
    if (h === hours && g === grain && pw === password) void load(h, g, pw, g !== null && isAdmin);
    setHours(h);
    setGrain(g);
    setPassword(pw);
  };

  const chooseHours = (h: number) => {
    setLocked(null);
    // The spacing chosen is kept where the new range may have it: one too fine
    // for it is dropped, and one that now needs the password is asked for.
    const access = grain === null ? 'open' : grainAccess(h, grain, isAdmin);
    if (grain !== null && access === 'password' && !password) {
      setAsk({ hours: h, grain, wrong: false });
    }
    show(h, access === 'open' || (access === 'password' && password) ? grain : null, password);
  };

  const chooseGrain = (g: number | null) => {
    if (hours === null) return;
    setLocked(null);
    if (g !== null && grainAccess(hours, g, isAdmin) === 'password' && !password) {
      setAsk({ hours, grain: g, wrong: false });
      return;
    }
    show(hours, g, password);
  };

  const submitPassword = (pw: string) => {
    if (!ask) return;
    savePassword(pw);
    setAsk(null);
    show(ask.hours, ask.grain, pw);
  };

  const view = useMemo(() => (dash ? filterDash(dash, deploy) : null), [dash, deploy]);
  const histView = useMemo(() => filterHist(historyRows(hist), dash, deploy), [hist, dash, deploy]);
  const charts = useMemo(() => buildCharts(histView, f), [histView, f]);
  const gpuCharts = useMemo(() => splitCharts(charts.gpu, KEY_CHARTS.gpu), [charts]);
  const engineCharts = useMemo(() => splitCharts(charts.engine, KEY_CHARTS.engine), [charts]);
  const kpis = useMemo(() => (view ? kpisFromHist(view, histView) : null), [view, histView]);
  const models = useMemo(
    () => (dash ? deploySummaries(dash, historyRows(hist)) : []),
    [dash, hist],
  );
  const shown = dash ? findDeploy(dash, deploy) : null;
  const fleet = view ? viewFleet(view) : null;
  const figureHours = histHours ?? hours;
  const kpiTiles = kpis && figureHours !== null ? tiles(kpis, figureHours, f) : null;
  const showLess = t('openinfra.more.hide', 'Show less');

  return (
    <div className="space-y-8">
      <header className="flex flex-wrap items-start justify-between gap-4">
        <div className="space-y-1">
          <h1 className="text-3xl font-bold tracking-tight text-gray-950">
            {t('openinfra.title', 'OpenInfra')}
          </h1>
          <p className="max-w-3xl text-gray-600">
            {phase === 'ready'
              ? t(
                  'openinfra.subtitle',
                  'Live numbers from the GPUs and models behind this site. Pick a model to see how fast it answers and how busy its GPUs are.',
                )
              : phase === 'unavailable'
                ? t('openinfra.unavailable', 'OpenInfra is not published for this site.')
                : phase === 'error'
                  ? t(
                      'openinfra.error',
                      'OpenInfra could not be loaded. Try again in a few minutes.',
                    )
                  : t('openinfra.loading', 'Loading OpenInfra…')}
          </p>
        </div>
        {phase === 'ready' && dash ? (
          <div className="flex flex-wrap items-center gap-2">
            {fleet ? (
              <span
                className={`rounded-full border px-2.5 py-0.5 text-xs font-semibold ${PILL[fleet]}`}
              >
                {fleetLabel(fleet, f)}
              </span>
            ) : null}
            <UpdatedAgo ts={dash.generated_at} f={f} />
            <button
              type="button"
              className={smallButton}
              disabled={loading}
              onClick={() => {
                if (hours !== null) void load(hours, grain, password, adminRead);
              }}
            >
              {loading
                ? t('openinfra.refreshing', 'Refreshing…')
                : t('openinfra.refresh', 'Refresh')}
            </button>
            {isAdmin ? <ExportControl f={f} grain={grain} /> : null}
          </div>
        ) : null}
      </header>

      {/* Never in a document that runs the analytics counter, which can read
          the field: one that moves here reloads, and until it is gone it asks
          for no password (see PublicAnalytics). */}
      {ask && !isDocumentKeptSignedOut() ? (
        <GrainPasswordDialog
          wrong={ask.wrong}
          f={f}
          onSubmit={submitPassword}
          onClose={() => setAsk(null)}
        />
      ) : null}
      {phase === 'ready' && locked ? (
        <p
          role="status"
          className="rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-sm text-amber-800"
        >
          {locked === 'admin'
            ? t(
                'openinfra.grain.admin_only',
                'That granularity is shown to administrators only; sign in as one to see it. The charts keep the range’s own granularity.',
              )
            : t(
                'openinfra.grain.locked',
                'This site serves no history that fine, so the charts keep the range’s own granularity.',
              )}
        </p>
      ) : null}

      {phase === 'ready' && problem ? (
        <p
          role="status"
          className="rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-sm text-amber-800"
        >
          {problem === 'history'
            ? t(
                'openinfra.history_error',
                'The charts could not be refreshed; they show the last history loaded.',
              )
            : t(
                'openinfra.refresh_error',
                'The latest numbers could not be loaded; the page shows the last ones.',
              )}
        </p>
      ) : null}

      {phase === 'ready' && dash && view && kpiTiles ? (
        <>
          <section className="space-y-3" aria-labelledby="openinfra-models">
            <SectionHeading
              id="openinfra-models"
              title={t('openinfra.models.title', 'Models')}
              subtitle={fill(
                t(
                  'openinfra.models.subtitle',
                  '{count} models · {gpus} GPUs online · {tokens} tokens served in the last 24 hours',
                ),
                {
                  count: f.n(models.length),
                  gpus: f.n(dash.kpis.gpus_online),
                  tokens: f.compact(bucketTokens(dash.served.day)),
                },
              )}
            />
            <ModelCards
              models={models}
              range={figureHours === null ? '' : rangeNote(true, figureHours, f)}
              live={rangeNote(false, 0, f)}
              selected={shown ? deployKey(shown) : ''}
              onSelect={chooseDeploy}
              f={f}
            />
            <Disclosure
              label={t('openinfra.glossary.open', 'What do these numbers mean?')}
              hideLabel={t('openinfra.glossary.close', 'Hide the explanations')}
            >
              <Glossary f={f} />
            </Disclosure>
          </section>

          <div className="flex flex-wrap items-center justify-between gap-3 rounded-2xl border border-gray-200 bg-gray-50 px-4 py-3">
            <div className="min-w-0">
              <div className="text-xs font-medium uppercase tracking-wide text-gray-500">
                {t('openinfra.details.label', 'Showing details for')}
              </div>
              {shown ? (
                <p className="break-words font-medium text-gray-900">
                  {fill(t('openinfra.deploy_line', '{name} · GPU {gpus} · {host}'), {
                    name: deployKey(shown),
                    gpus: shown.gpu_indexes || NONE,
                    host: shown.hostname || shown.node_id || NONE,
                  })}
                </p>
              ) : null}
            </div>
            <div className="flex flex-wrap items-center gap-3">
              {hours !== null ? (
                <GrainControl
                  hours={hours}
                  grain={grain}
                  admin={isAdmin}
                  f={f}
                  onChoose={chooseGrain}
                />
              ) : null}
              <div
                role="group"
                aria-label={t('openinfra.tabs.range', 'Time range')}
                className="flex gap-1"
              >
                {RANGES.map((range) => {
                  const { label, title } = rangeButtonLabel(range.hours, f);
                  const on = range.hours === hours;
                  return (
                    <button
                      key={range.hours}
                      type="button"
                      // The range's own spacing, which a chosen one replaces.
                      title={grain === null ? title : undefined}
                      aria-pressed={on}
                      onClick={() => chooseHours(range.hours)}
                      className={`rounded-md border px-2.5 py-1 text-sm font-medium tabular-nums ${
                        on
                          ? 'border-gray-900 bg-gray-900 text-white'
                          : 'border-gray-200 bg-white text-gray-700 hover:bg-gray-50'
                      }`}
                    >
                      {label}
                    </button>
                  );
                })}
              </div>
            </div>
          </div>

          <ServedSection view={view} f={f} />

          <section className="space-y-3" aria-labelledby="openinfra-engine">
            <SectionHeading
              id="openinfra-engine"
              title={t('openinfra.engine.title', 'Speed and load')}
              subtitle={t(
                'openinfra.engine.subtitle',
                'How quickly answers start and stream, and how much is waiting',
              )}
            />
            <KpiTiles
              tiles={kpiTiles.engine}
              label={t('openinfra.engine.kpis', 'Engine figures')}
            />
            <ChartGrid charts={engineCharts.key} deploy={deploy} f={f} columns="three" />
            <Disclosure
              label={t(
                'openinfra.more.engine',
                'More engine charts, every figure and request shape',
              )}
              hideLabel={showLess}
            >
              <ChartGrid charts={engineCharts.more} deploy={deploy} f={f} columns="three" />
              <EngineCards
                view={view}
                hist={histView}
                range={figureHours === null ? '' : rangeNote(true, figureHours, f)}
                live={rangeNote(false, 0, f)}
                f={f}
              />
              <RequestShape view={view} f={f} />
            </Disclosure>
          </section>

          <section className="space-y-3" aria-labelledby="openinfra-requests">
            <SectionHeading
              id="openinfra-requests"
              title={t('openinfra.requests.title', 'Recent requests')}
              subtitle={t(
                'openinfra.requests.subtitle',
                'The latest requests this model answered: how big and how fast, never what they said',
              )}
            />
            <RecentRequests
              view={view}
              f={f}
              engineId={view.sglang.length === 1 ? view.sglang[0].id : ''}
            />
          </section>

          <section className="space-y-3" aria-labelledby="openinfra-gpu">
            <SectionHeading
              id="openinfra-gpu"
              title={t('openinfra.gpu.title', 'GPUs')}
              subtitle={t(
                'openinfra.gpu.subtitle',
                'How hard the GPUs work and how much memory they use',
              )}
            />
            <KpiTiles tiles={kpiTiles.gpu} label={t('openinfra.gpu.kpis', 'GPU figures')} />
            <ChartGrid charts={gpuCharts.key} deploy={deploy} f={f} columns="two" />
            <GpuFleet view={view} f={f} />
            {gpuCharts.more.length ? (
              <Disclosure
                label={fill(t('openinfra.more.gpu', 'More GPU charts ({count})'), {
                  count: f.n(gpuCharts.more.length),
                })}
                hideLabel={showLess}
              >
                <ChartGrid charts={gpuCharts.more} deploy={deploy} f={f} columns="three" />
              </Disclosure>
            ) : null}
          </section>

          <section className="space-y-3" aria-labelledby="openinfra-host">
            <SectionHeading
              id="openinfra-host"
              title={t('openinfra.host.title', 'Host machine')}
              subtitle={t(
                'openinfra.host.subtitle',
                'The server the GPUs are in: its CPU and memory',
              )}
            />
            <KpiTiles tiles={kpiTiles.host} label={t('openinfra.host.kpis', 'Host figures')} />
            <ChartGrid charts={charts.host} deploy={deploy} f={f} columns="two" />
          </section>

          <p className="text-xs text-gray-500">
            {fill(
              t(
                'openinfra.footer',
                'Refreshed every {seconds} seconds · hover a chart for values · Ctrl or ⌘ + scroll to zoom · drag to pan · double-click to reset · Zoom opens a chart larger',
              ),
              { seconds: String(refreshMs(hours ?? DEFAULT_HOURS, grain) / 1000) },
            )}
          </p>
        </>
      ) : null}
    </div>
  );
}
