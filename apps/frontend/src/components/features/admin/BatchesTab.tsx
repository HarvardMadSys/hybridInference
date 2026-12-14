'use client';

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';

import {
  AdminEmptyState,
  AdminLoading,
  AdminNotice,
  AdminSection,
} from '@/components/features/admin/AdminPrimitives';
import { BUTTON_SECONDARY, ROW_ACTION } from '@/components/features/admin/adminStyles';
import { BatchDetails } from '@/components/features/admin/BatchDetails';
import {
  BATCH_HEALTH_REFRESH_MS,
  MODEL_QUEUE_REFRESH_MS,
  useBatchHealth,
  useNowSeconds,
} from '@/components/features/admin/batchHealthContext';
import { agoText, countText, exactText } from '@/components/features/admin/batchHealthText';
import { BatchList, batchRowId, type BatchRow } from '@/components/features/admin/BatchList';
import {
  FINISHED_FILTERS,
  openBatchesSentence,
  ownerLabel,
  sortOpenBatches,
  type FinishedFilter,
} from '@/components/features/admin/batchListText';
import {
  batchLiveState,
  modelLiveState,
  ownerRunningElsewhereByBatch,
} from '@/components/features/admin/batchLiveState';
import { useConfirmAction } from '@/components/features/admin/confirm/useConfirmAction';
import { OwnerUsageTable } from '@/components/features/admin/OwnerUsageTable';
import { usePagedBatches } from '@/components/features/batches/usePagedBatches';
import {
  adminCancelBatch,
  getBatchSummary,
  getModelQueue,
  listAllBatches,
  type AdminBatchSummary,
  type BatchHealth,
  type ConsoleBatch,
  type ConsoleBatchPage,
  type ModelQueue,
} from '@/lib/api/batches';
import { getErrorMessage } from '@/lib/utils/errors';

/** Open batches read at once: every one, as far as the list API goes (it refuses more). */
const OPEN_LIMIT = 500;

/** The Open batches section, which selecting an owner under usage scrolls to. */
const OPEN_SECTION_ID = 'open-batches';

/**
 * A page of finished batches, newest first. The list API takes one category,
 * so with none it lists every batch and leaves the open ones out, reading on
 * past pages that held open batches only.
 */
async function listFinishedBatches(
  userId: string,
  filter: FinishedFilter,
  after: string | null,
): Promise<ConsoleBatchPage> {
  if (filter) return listAllBatches({ userId, category: filter, after });
  for (let cursor = after; ; ) {
    const page = await listAllBatches({ userId, after: cursor });
    const data = page.data.filter((batch) => batch.category !== 'processing');
    if (data.length > 0 || !page.has_more || page.last_id === null) return { ...page, data };
    cursor = page.last_id;
  }
}

/** Whether a model of these batches waits for a GPU, which the GPU host's jobs explain. */
function waitsForGpu(batches: ConsoleBatch[], health: BatchHealth | null): boolean {
  if (!health) return false;
  const models = new Set(batches.flatMap((batch) => batch.models));
  return health.models.some(
    (row) => models.has(row.model_id) && modelLiveState(row, health).kind === 'gpu_wait',
  );
}

/**
 * The on-demand GPU host's jobs, which say why a batch's model waits for a
 * GPU ("its GPU job is waiting for a node"). Read only while `wanted` (a
 * model of the open batches waits for a GPU) and the page is visible, and at
 * most once a minute, as Models reads them. A host that is not configured or
 * could not be read, and a failed read, give null: the rows then read as
 * they do without the host.
 */
function useGpuJobs(wanted: boolean): ModelQueue | null {
  const [queue, setQueue] = useState<ModelQueue | null>(null);
  const askedAt = useRef<number | null>(null);
  // Only the latest read may land.
  const generation = useRef(0);

  useEffect(() => {
    if (!wanted) return;
    const read = async () => {
      if (document.visibilityState === 'hidden') return;
      if (askedAt.current !== null && Date.now() - askedAt.current < MODEL_QUEUE_REFRESH_MS) {
        return;
      }
      const mine = ++generation.current;
      askedAt.current = Date.now();
      try {
        const next = await getModelQueue();
        if (mine === generation.current) setQueue(next.configured && !next.error ? next : null);
      } catch {
        if (mine === generation.current) setQueue(null);
      }
    };
    void read();
    const timer = setInterval(() => void read(), MODEL_QUEUE_REFRESH_MS);
    const onVisible = () => void read();
    document.addEventListener('visibilitychange', onVisible);
    return () => {
      clearInterval(timer);
      document.removeEventListener('visibilitychange', onVisible);
    };
  }, [wanted]);

  return queue;
}

/** The owner the lists are narrowed to, with a button that lists every owner again. */
function OwnerChip({ label, onClear }: { label: string; onClear: () => void }) {
  return (
    <span
      className="inline-flex items-center gap-1 rounded-full border border-blue-200 bg-blue-50 py-0.5 pl-2.5 pr-1 text-[12px] text-blue-800"
      data-testid="owner-chip"
    >
      Owner: <span className="font-medium">{label}</span>
      <button
        type="button"
        className="rounded-full px-1 text-[14px] leading-none opacity-70 hover:opacity-100"
        aria-label="Show every owner’s batches"
        title="Show every owner’s batches"
        onClick={onClear}
      >
        ×
      </button>
    </span>
  );
}

/** The finished list's filter, as a small segmented control. */
function FinishedFilterControl({
  value,
  onChange,
}: {
  value: FinishedFilter;
  onChange: (value: FinishedFilter) => void;
}) {
  return (
    <div
      role="group"
      aria-label="Which finished batches"
      className="inline-flex overflow-hidden rounded-md border border-gray-200 bg-white"
    >
      {FINISHED_FILTERS.map((option) => (
        <button
          key={option.value || 'all'}
          type="button"
          aria-pressed={value === option.value}
          title={option.help}
          onClick={() => onChange(option.value)}
          className={`px-2.5 py-1 text-[12px] font-medium transition ${
            value === option.value ? 'bg-gray-900 text-white' : 'text-gray-600 hover:bg-gray-50'
          }`}
        >
          {option.label}
        </button>
      ))}
    </div>
  );
}

/**
 * Admin → Batches → Batches: where every batch stands, and whether its
 * requests really run or wait (and for what), then who has used how much.
 * The open batches are read again as often as the section's health state,
 * and the GPU host's jobs once a minute while a model of theirs waits for a
 * GPU; an administrator can cancel any open batch (audited). `initialBatchId`
 * opens that batch's details, as the Request log links it.
 */
export function BatchesTab({ initialBatchId = '' }: { initialBatchId?: string }) {
  const confirmation = useConfirmAction();
  const { health, refreshedAt, loading: healthLoading, refresh: refreshHealth } = useBatchHealth();
  const now = useNowSeconds();
  const [owner, setOwner] = useState('');
  const [filter, setFilter] = useState<FinishedFilter>('');
  const [openId, setOpenId] = useState<string | null>(initialBatchId || null);
  const [summary, setSummary] = useState<AdminBatchSummary | null>(null);
  const [summaryError, setSummaryError] = useState<string | null>(null);
  const summaryGeneration = useRef(0);
  // The owner and filter both lists are read for.
  const listsKey = JSON.stringify([owner, filter]);

  const openBatches = usePagedBatches(
    (after) => listAllBatches({ userId: owner, category: 'processing', limit: OPEN_LIMIT, after }),
    owner,
  );
  const finishedBatches = usePagedBatches(
    (after) => listFinishedBatches(owner, filter, after),
    listsKey,
  );

  const loadSummary = useCallback(async () => {
    const mine = ++summaryGeneration.current;
    setSummaryError(null);
    try {
      const totals = await getBatchSummary();
      if (mine === summaryGeneration.current) setSummary(totals);
    } catch (err) {
      if (mine === summaryGeneration.current) setSummaryError(getErrorMessage(err));
    }
  }, []);

  useEffect(() => {
    void loadSummary();
  }, [loadSummary]);

  // What the open batches' requests do changes by the second: read them as
  // often as the health state they are shown against, and at once on coming
  // back to the page after longer, as the health state is.
  const reloadOpen = openBatches.reload;
  useEffect(() => {
    let askedAt = Date.now();
    const read = () => {
      askedAt = Date.now();
      void reloadOpen();
    };
    const timer = setInterval(() => {
      if (document.visibilityState !== 'hidden') read();
    }, BATCH_HEALTH_REFRESH_MS);
    const onVisible = () => {
      if (
        document.visibilityState !== 'hidden' &&
        Date.now() - askedAt >= BATCH_HEALTH_REFRESH_MS
      ) {
        read();
      }
    };
    document.addEventListener('visibilitychange', onVisible);
    return () => {
      clearInterval(timer);
      document.removeEventListener('visibilitychange', onVisible);
    };
  }, [reloadOpen]);

  useEffect(() => {
    if (initialBatchId) setOpenId(initialBatchId);
  }, [initialBatchId]);

  // A finished status is final: a batch that finished between the reads of
  // the two lists is shown once, in the finished list.
  const finishedIds = useMemo(
    () => new Set(finishedBatches.batches.map((batch) => batch.id)),
    [finishedBatches.batches],
  );
  const openShown = useMemo(
    () => openBatches.batches.filter((batch) => !finishedIds.has(batch.id)),
    [openBatches.batches, finishedIds],
  );
  const gpuWait = useMemo(() => waitsForGpu(openShown, health), [openShown, health]);
  const queue = useGpuJobs(gpuWait);
  const openRows = useMemo(() => {
    // What each owner runs in their other open batches counts toward their
    // plan's limit, which may be why a batch with room on its model waits.
    const elsewhere = ownerRunningElsewhereByBatch(openShown);
    return sortOpenBatches(
      openShown.map((batch) => ({
        batch,
        state: batchLiveState(batch, health, now, {
          ownerRunningElsewhere: elsewhere[batch.id],
          queue,
        }),
      })),
    );
  }, [openShown, health, now, queue]);
  const finishedRows = useMemo<BatchRow[]>(
    () =>
      finishedBatches.batches.map((batch) => ({
        batch,
        state: batchLiveState(batch, health, now),
      })),
    [finishedBatches.batches, health, now],
  );

  // Whether the finished list holds more than its first page ("Show more"
  // was used since it was read from the top): reading it again from the top
  // would drop those pages, and the details open on one of their rows.
  const finishedPaged = useRef(false);
  // Batches that finished since then, which the finished list does not show yet.
  const [finishedSince, setFinishedSince] = useState(0);
  const reloadFinishedPage = finishedBatches.reload;
  const reloadFinished = useCallback(() => {
    finishedPaged.current = false;
    setFinishedSince(0);
    return reloadFinishedPage();
  }, [reloadFinishedPage]);
  useEffect(() => {
    // Other filters read the finished list from its first page.
    finishedPaged.current = false;
    setFinishedSince(0);
  }, [listsKey]);

  // The batch whose details are open, for the effect below.
  const openIdRef = useRef(openId);
  openIdRef.current = openId;
  // The batch whose details were open when it left the open list.
  const [finishedOpenId, setFinishedOpenId] = useState<string | null>(null);

  // A batch that leaves the open list has finished: read the finished list
  // again, so it shows there without a Refresh, or, while it holds more than
  // its first page, say how many finished and read it on request.
  const openSeen = useRef<{ owner: string; ids: Set<string> }>({ owner, ids: new Set() });
  useEffect(() => {
    if (openBatches.loading) return;
    const ids = new Set(openBatches.batches.map((batch) => batch.id));
    const seen = openSeen.current;
    // Another owner's list replaces this one: nothing of it finished.
    openSeen.current = { owner, ids: seen.owner === owner ? ids : new Set() };
    if (seen.owner !== owner) return;
    const gone = [...seen.ids].filter((id) => !ids.has(id));
    if (gone.length === 0) return;
    const shown = openIdRef.current;
    if (shown !== null && gone.includes(shown)) setFinishedOpenId(shown);
    if (finishedPaged.current) setFinishedSince((count) => count + gone.length);
    else void reloadFinished();
  }, [openBatches.batches, openBatches.loading, owner, reloadFinished]);

  // Whether both lists have been read for the current owner and filter:
  // until then a batch may still turn up in one of them. A new owner or
  // filter makes the lists load again (`loading` turns true, then false), so
  // the key is taken only once both are back; the open list is read again
  // every few seconds under the same key, which keeps it read.
  const listsKeyRef = useRef(listsKey);
  listsKeyRef.current = listsKey;
  const [readFor, setReadFor] = useState<string | null>(null);
  useEffect(() => {
    if (!openBatches.loading && !finishedBatches.loading) setReadFor(listsKeyRef.current);
  }, [openBatches.loading, finishedBatches.loading]);
  const listsRead = readFor === listsKey;

  // A batch whose details are open but that neither list holds (linked from
  // elsewhere and older, of another owner, or finished and older than the
  // finished batches listed) still shows, on its own above the lists. It
  // shows once both lists are read and no finished read is under way, so a
  // batch that just left the open list does not flash there before the
  // finished list is read again (the effect above starts that read after
  // this render, and until then the open list it last took in still holds
  // the batch). Once shown alone it stays while the lists are read again.
  const inOpen = openId !== null && openBatches.batches.some((batch) => batch.id === openId);
  const openListed =
    inOpen || (openId !== null && finishedBatches.batches.some((batch) => batch.id === openId));
  const lastOpen = openSeen.current;
  const leftOpenNow =
    openId !== null &&
    !inOpen &&
    !openBatches.loading &&
    lastOpen.owner === owner &&
    lastOpen.ids.has(openId);
  const settled = listsRead && !finishedBatches.loading;
  const [aloneId, setAloneId] = useState<string | null>(null);
  const alone = openId !== null && !openListed && !leftOpenNow && (settled || aloneId === openId);
  useEffect(() => {
    if (settled && !leftOpenNow) setAloneId(alone ? openId : null);
  }, [settled, leftOpenNow, alone, openId]);

  const linkedListed =
    initialBatchId !== '' &&
    (openBatches.batches.some((batch) => batch.id === initialBatchId) ||
      finishedBatches.batches.some((batch) => batch.id === initialBatchId));

  // Bring the linked batch's row into view once, when it first shows.
  const scrolledTo = useRef<string | null>(null);
  useEffect(() => {
    if (!linkedListed || scrolledTo.current === initialBatchId) return;
    scrolledTo.current = initialBatchId;
    document.getElementById(batchRowId(initialBatchId))?.scrollIntoView?.({ block: 'start' });
  }, [linkedListed, initialBatchId]);

  const ownerUsage = summary?.users.find((user) => user.user_id === owner);
  const ownerBatch = [...openBatches.batches, ...finishedBatches.batches].find(
    (batch) => batch.user_id === owner,
  );
  const ownerName = ownerLabel(
    owner,
    ownerUsage?.user_name ?? ownerBatch?.user_name,
    ownerUsage?.email ?? ownerBatch?.user_email,
  );
  const ownerChip = owner ? <OwnerChip label={ownerName} onClear={() => setOwner('')} /> : null;

  const toggleOwner = useCallback(
    (userId: string) => setOwner((current) => (current === userId ? '' : userId)),
    [],
  );
  // The usage table is far below the lists: selecting an owner there brings
  // the lists it narrows into view.
  function ownerFromUsage(userId: string) {
    if (owner === userId) {
      setOwner('');
      return;
    }
    setOwner(userId);
    document.getElementById(OPEN_SECTION_ID)?.scrollIntoView?.({ block: 'start' });
  }
  const toggleDetails = useCallback(
    (batchId: string) => setOpenId((current) => (current === batchId ? null : batchId)),
    [],
  );

  function refresh() {
    void refreshHealth();
    void openBatches.reload();
    void reloadFinished();
    void loadSummary();
  }

  function cancel(batch: ConsoleBatch) {
    confirmation.request({
      title: 'Cancel batch',
      body: (
        <p>
          Cancel <code>{batch.id}</code> of <code>{batch.user_id}</code>? Requests that have not
          started will not run; running ones finish.
        </p>
      ),
      confirmLabel: 'Cancel batch',
      busyLabel: 'Cancelling…',
      cancelLabel: 'Keep running',
      tone: 'danger',
      run: async () => {
        // The cancel answer is the bare batch: keep the owner labels and the
        // activity the list added until the next read.
        const updated = await adminCancelBatch(batch.id);
        openBatches.replace({
          ...updated,
          user_name: batch.user_name,
          user_email: batch.user_email,
          activity: updated.activity ?? batch.activity,
        });
        // Read the open list again: a read already under way, made before
        // the cancel, is dropped rather than showing the batch running again.
        void openBatches.reload();
      },
    });
  }

  const listProps = {
    now,
    health,
    openId,
    onToggle: toggleDetails,
    owner,
    onOwner: toggleOwner,
    onCancel: cancel,
    cancelBusy: confirmation.busy,
  };

  return (
    <div className="space-y-8">
      {confirmation.dialog}
      <div className="flex flex-wrap items-center justify-end gap-2">
        {refreshedAt !== null && (
          <span className="text-[11px] text-gray-500" title={exactText(refreshedAt)}>
            Updated {agoText(refreshedAt, now)}
          </span>
        )}
        <button
          type="button"
          className={BUTTON_SECONDARY}
          aria-busy={healthLoading || openBatches.loading || undefined}
          onClick={refresh}
        >
          Refresh
        </button>
      </div>

      {alone && openId !== null && (
        <AdminSection
          title={`Batch ${openId}`}
          description={
            finishedOpenId === openId
              ? 'It finished, and is not among the finished batches listed.'
              : owner
                ? 'Not among the listed batches: it belongs to another owner, or is older than the finished batches listed.'
                : 'Not among the listed batches: it is older than the finished batches listed, or no longer kept.'
          }
          actions={
            <button type="button" className={ROW_ACTION} onClick={() => setOpenId(null)}>
              Close
            </button>
          }
        >
          <BatchDetails batchId={openId} health={health} now={now} />
        </AdminSection>
      )}

      <AdminSection
        id={OPEN_SECTION_ID}
        title="Open batches"
        description={
          openRows.length > 0 ? openBatchesSentence(openRows.map((row) => row.state)) : undefined
        }
        actions={ownerChip}
      >
        {openBatches.error && (
          <div className="mb-3">
            <AdminNotice tone="error">{openBatches.error}</AdminNotice>
          </div>
        )}
        {openBatches.batches.length >= OPEN_LIMIT && (
          <p className="mb-3 text-[12px] text-gray-500">
            {owner
              ? `Showing this owner’s newest ${OPEN_LIMIT.toLocaleString('en-US')} open batches.`
              : `Showing the newest ${OPEN_LIMIT.toLocaleString('en-US')} open batches. Select an owner under Usage by owner to list only theirs.`}
          </p>
        )}
        {openBatches.loading && openBatches.batches.length === 0 ? (
          <AdminLoading label="Loading open batches" size="sm" />
        ) : openRows.length === 0 ? (
          openBatches.error ? null : (
            <AdminEmptyState title="No open batches." />
          )
        ) : (
          <BatchList label="Open batches" rows={openRows} {...listProps} />
        )}
      </AdminSection>

      <AdminSection
        title="Finished batches"
        description="Newest first."
        actions={
          <>
            {ownerChip}
            <FinishedFilterControl value={filter} onChange={setFilter} />
          </>
        }
      >
        {finishedBatches.error && (
          <div className="mb-3">
            <AdminNotice tone="error">{finishedBatches.error}</AdminNotice>
          </div>
        )}
        {finishedSince > 0 && (
          <p
            className="mb-3 flex flex-wrap items-center gap-2 text-[12px] text-gray-600"
            role="status"
          >
            {countText(finishedSince, 'batch', 'batches')} finished since this list was read.
            <button type="button" className={ROW_ACTION} onClick={() => void reloadFinished()}>
              Show them
            </button>
          </p>
        )}
        {finishedBatches.loading && finishedBatches.batches.length === 0 ? (
          <AdminLoading label="Loading finished batches" size="sm" />
        ) : finishedBatches.batches.length === 0 ? (
          finishedBatches.error ? null : (
            <AdminEmptyState title="No finished batches">
              {owner || filter
                ? 'No finished batch matches these filters.'
                : 'No finished batch is stored.'}
            </AdminEmptyState>
          )
        ) : (
          <BatchList label="Finished batches" rows={finishedRows} {...listProps} />
        )}
        {finishedBatches.hasMore && !finishedBatches.loading && (
          <div className="mt-3">
            <button
              type="button"
              className={BUTTON_SECONDARY}
              disabled={finishedBatches.loadingMore}
              aria-busy={finishedBatches.loadingMore || undefined}
              onClick={() => {
                finishedPaged.current = true;
                void finishedBatches.loadMore();
              }}
            >
              Show more
            </button>
          </div>
        )}
      </AdminSection>

      <AdminSection
        title="Usage by owner"
        description="Batches still kept (finished ones are deleted after the retention period). Cost leaves out attempts whose cost is unknown. Select an owner to list only their batches."
      >
        {summaryError && <AdminNotice tone="error">{summaryError}</AdminNotice>}
        {!summary ? (
          summaryError ? null : (
            <AdminLoading label="Loading usage" size="sm" />
          )
        ) : summary.users.length === 0 ? (
          <AdminEmptyState title="No batches">No owner has a stored batch.</AdminEmptyState>
        ) : (
          <OwnerUsageTable summary={summary} owner={owner} onOwner={ownerFromUsage} now={now} />
        )}
      </AdminSection>
    </div>
  );
}
