'use client';

import { useMoney } from '@/lib/hooks/useMoney';
import { useCallback, useEffect, useState } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { usePathname, useRouter, useSearchParams } from 'next/navigation';
import { useSiteConfig } from '@/components/providers/SiteConfigProvider';
import { useAccountToast } from '@/lib/hooks/useAccountToast';
import { getErrorMessage } from '@/lib/utils/errors';
import { userAccountLabel } from '@/lib/utils/userLabel';
import {
  approveUser,
  batchApproveUsers,
  deleteUser,
  hardDeleteUser,
  rejectUser,
  resumeUser,
  updateUser,
  type UpdateUserData,
} from '@/lib/api/admin';
import { SummaryCards } from './SummaryCards';
import { UserTagsPanel } from './UserTagsPanel';
import { JoinCodesPanel } from './JoinCodesPanel';
import { useReports } from '@/report-ui/useReports';
import { SavedViews } from './SavedViews';
import { FilterBar } from './FilterBar';
import { UserTable } from './UserTable';
import { ServiceAccountCreate } from './ServiceAccountCreate';
import { Pagination, PAGE_SIZE_OPTIONS } from './Pagination';
import { useUsers, USERS_LIST_QUERY_KEY } from './hooks/useUsers';
import { USERS_SUMMARY_QUERY_KEY } from './hooks/useUsersSummary';
import { useBulkUsageTotals, USAGE_TOTALS_QUERY_KEY } from './hooks/useUserUsageTotals';
import { useBulkCostHistory } from './hooks/useUserCostHistory';
import { useBulkTurnAverages } from './hooks/useUserTurnAverages';
import { useBulkAskQuestionFractions } from './hooks/useUserAskQuestionFractions';
import { useBulkAutomationScores } from './hooks/useUserAutomationScores';
import { useBulkUserLabels } from './hooks/useUserLabels';
import { COST_HISTORY_DAYS } from './lib/costHistory';
import { DEFAULT_FILTER_STATE, filterStateFromUrl, filterStateToUrl } from './lib/filterTypes';
import { useOrganizations } from './hooks/useOrganizations';
import { OPEN_USER_PARAM } from './lib/userLink';
import { getViewById } from './lib/views';
import { parseHiddenColumns, type ColumnId } from './lib/columns';
import type { Density, FilterState, UserRow } from './types';
import type { SummaryCardId } from './SummaryCards';

const DENSITY_KEY = 'admin.users.density';
const PAGE_SIZE_KEY = 'admin.users.pageSize';
const HIDDEN_COLUMNS_KEY = 'admin.users.hiddenColumns';
const DEFAULT_PAGE_SIZE = PAGE_SIZE_OPTIONS[1]; // 100

/**
 * The page size saved in an earlier session, or the default. Read as the tab
 * first renders, before the list is fetched: read after it, a saved size
 * other than the default fetched the list twice, first at the default size.
 * The tab renders only in the browser (behind `ProtectedRoute`); the guard
 * keeps a render without `window` at the default.
 */
function savedPageSize(): number {
  if (typeof window === 'undefined') return DEFAULT_PAGE_SIZE;
  const saved = Number(window.localStorage.getItem(PAGE_SIZE_KEY));
  return PAGE_SIZE_OPTIONS.includes(saved as (typeof PAGE_SIZE_OPTIONS)[number])
    ? saved
    : DEFAULT_PAGE_SIZE;
}

/** Up to three names, then how many more: "a, b, c and 4 more". */
function listLabels(labels: string[]): string {
  return labels.length <= 3
    ? labels.join(', ')
    : `${labels.slice(0, 3).join(', ')} and ${labels.length - 3} more`;
}

export default function UsersTab() {
  const { currency } = useMoney();
  const { joinCodesEnabled } = useSiteConfig();
  const { DuplicateAccounts, portraits, automation } = useReports();
  const toast = useAccountToast();
  // Filter state — initialized from URL on mount so reload + shared links
  // preserve filters. `applyFilterState` (below) keeps state and URL in sync.
  const router = useRouter();
  const pathname = usePathname();
  const searchParams = useSearchParams();
  const [showServiceAccountCreate, setShowServiceAccountCreate] = useState(false);
  const [filterState, setFilterState] = useState<FilterState>(() =>
    filterStateFromUrl(searchParams, currency),
  );
  // An account a link asked to open. Not a filter: it leaves the address once
  // the account is open or found missing (below), and a filter change rewrites
  // the address without it.
  const openUserId = searchParams.get(OPEN_USER_PARAM);
  // An id a link named that the list for its filters did not show, with those
  // filters as an address: the note about it lasts as long as they do.
  const [missingOpenUser, setMissingOpenUser] = useState<{ id: string; filters: string } | null>(
    null,
  );
  const [density, setDensity] = useState<Density>('comfortable');

  // Pagination state. `page` is zero-based; `pageSize` is persisted across
  // sessions like `density`. Filter changes reset back to the first page.
  const [page, setPage] = useState(0);
  const [pageSize, setPageSize] = useState<number>(savedPageSize);

  // In Next.js App Router, useSearchParams() is reactive: it returns a new
  // object on every URL change (including browser back/forward). Sync
  // filterState whenever searchParams changes so the table stays in sync with
  // the URL even when the user navigates history without going through
  // applyFilterState.
  useEffect(() => {
    setFilterState(filterStateFromUrl(searchParams, currency));
    // Filters changed (incl. browser back/forward) — return to the first page
    // so the user isn't stranded on an out-of-range offset.
    setPage(0);
  }, [searchParams, currency]);

  const applyFilterState = useCallback(
    (next: FilterState) => {
      // A view saved before tiers existed has no role. Fill every missing key
      // from the default so the address and the table agree.
      const normalized: FilterState = {
        ...DEFAULT_FILTER_STATE,
        ...next,
        role: next.role ?? null,
        serviceAccount: next.serviceAccount ?? null,
      };
      setFilterState(normalized);
      setPage(0);
      const qs = filterStateToUrl(normalized, currency);
      router.replace(qs ? `${pathname}?${qs}` : pathname, { scroll: false });
    },
    [pathname, router, currency],
  );

  // A filter or sort changed by hand: the list is no longer the chosen view's.
  const changeFilters = (next: FilterState) => applyFilterState({ ...next, view: null });

  // The link has done its work once the account is open: the same address
  // without `open`, so a reload or a copy of it opens nothing.
  const dropOpenUser = useCallback(() => {
    const params = new URLSearchParams(searchParams.toString());
    params.delete(OPEN_USER_PARAM);
    const qs = params.toString();
    router.replace(qs ? `${pathname}?${qs}` : pathname, { scroll: false });
  }, [searchParams, pathname, router]);

  // Persisted density
  useEffect(() => {
    const saved = localStorage.getItem(DENSITY_KEY) as Density | null;
    if (saved === 'compact' || saved === 'comfortable') setDensity(saved);
  }, []);
  useEffect(() => {
    localStorage.setItem(DENSITY_KEY, density);
  }, [density]);

  // Persisted page size (read by `savedPageSize` as the tab first renders)
  useEffect(() => {
    localStorage.setItem(PAGE_SIZE_KEY, String(pageSize));
  }, [pageSize]);

  // Persisted column visibility (the "Columns" menu)
  const [hiddenColumns, setHiddenColumns] = useState<ColumnId[]>([]);
  const [hiddenColumnsLoaded, setHiddenColumnsLoaded] = useState(false);
  useEffect(() => {
    setHiddenColumns(parseHiddenColumns(localStorage.getItem(HIDDEN_COLUMNS_KEY)));
    setHiddenColumnsLoaded(true);
  }, []);
  useEffect(() => {
    // Skip the first render so the empty default doesn't overwrite the saved list.
    if (hiddenColumnsLoaded)
      localStorage.setItem(HIDDEN_COLUMNS_KEY, JSON.stringify(hiddenColumns));
  }, [hiddenColumns, hiddenColumnsLoaded]);

  // Data
  const queryClient = useQueryClient();
  const usersQuery = useUsers(filterState, pageSize, page * pageSize);
  const organizations = useOrganizations();

  // Refresh after a mutation. Each visited page/filter is its own cache entry,
  // and a mutation can shift totals/ordering across all of them, so invalidate
  // the whole list family rather than refetching only the active offset (which
  // would leave other cached pages stale within the hook's staleTime window).
  const refreshUsers = useCallback(
    () =>
      Promise.all([
        queryClient.invalidateQueries({ queryKey: USERS_LIST_QUERY_KEY }),
        queryClient.invalidateQueries({ queryKey: USAGE_TOTALS_QUERY_KEY }),
        queryClient.invalidateQueries({ queryKey: USERS_SUMMARY_QUERY_KEY }),
      ]),
    [queryClient],
  );

  // Surface query errors via toast (non-fatal — table also shows inline error)
  useEffect(() => {
    if (usersQuery.error) {
      toast.error(getErrorMessage(usersQuery.error));
    }
  }, [toast, usersQuery.error]);

  const users = usersQuery.data?.users ?? [];
  const total = usersQuery.data?.total ?? 0;

  // A link to an account the list does not show, such as one deleted since
  // the link was made: say so, then drop `open` as an opened link does. Only a
  // settled list for the filters the address names counts. When an address
  // with `open` reaches a tab already showing other filters, the list is the
  // old one until the sync above catches up.
  const filters = filterStateToUrl(filterState, currency);
  const listMatchesAddress =
    filters === filterStateToUrl(filterStateFromUrl(searchParams, currency), currency);
  const listSettled = usersQuery.isSuccess && !usersQuery.isFetching && listMatchesAddress;
  const openUserListed = openUserId !== null && users.some((u) => u.id === openUserId);
  useEffect(() => {
    if (!openUserId || !listSettled || openUserListed) return;
    setMissingOpenUser({ id: openUserId, filters });
    dropOpenUser();
  }, [openUserId, listSettled, openUserListed, filters, dropOpenUser]);
  // Any change of filters, from a control or a step back or forward, ends it.
  useEffect(() => {
    setMissingOpenUser((missing) => (missing && missing.filters !== filters ? null : missing));
  }, [filters]);
  const missingOpenUserId = missingOpenUser?.filters === filters ? missingOpenUser.id : null;
  // The list leaves out (null) every all-time total its sort does not need;
  // they are read for the page in bulk.
  const usageTotalsQuery = useBulkUsageTotals(
    users
      .filter(
        (u) =>
          u.usage_alltime_requests == null ||
          u.usage_alltime_tokens == null ||
          u.usage_alltime_prompt_tokens === null ||
          u.usage_alltime_completion_tokens === null ||
          u.usage_alltime_cache_read_tokens === null,
      )
      .map((u) => u.id),
  );

  // Clamp the page when the total shrinks beneath the current offset without a
  // filter change — e.g. an admin deletes/approves the last users on a later
  // page, so a refetch of the same offset comes back empty. Only act on a
  // settled result for the current query (isSuccess && !isFetching); otherwise
  // the transient total=0 while a freshly-navigated page loads would bounce the
  // user straight back to page 0 and break forward navigation.
  useEffect(() => {
    if (!usersQuery.isSuccess || usersQuery.isFetching) return;
    const lastPage = Math.max(0, Math.ceil(total / pageSize) - 1);
    if (page > lastPage) setPage(lastPage);
  }, [usersQuery.isSuccess, usersQuery.isFetching, total, page, pageSize]);

  const onPageSizeChange = (size: number) => {
    setPageSize(size);
    setPage(0);
  };

  // Map AdminUser[] (from listUsers) → UserRow[] expected by the table.
  // AdminUser.role is `string`, AdminUser.usage_*_usd are `number`; UserRow
  // expects a typed role/status union and string-serialised decimals.
  const userRows: UserRow[] = users.map((u) => ({
    ...u,
    role: (u.role as UserRow['role']) ?? 'free',
    status: (u.status as UserRow['status']) ?? 'active',
    usage_today_usd: String(u.usage_today_usd),
    usage_month_usd: String(u.usage_month_usd),
    usage_alltime_usd: String(u.usage_alltime_usd),
    usage_alltime_requests:
      u.usage_alltime_requests ?? usageTotalsQuery.data?.[u.id]?.requests ?? null,
    usage_alltime_tokens: u.usage_alltime_tokens ?? usageTotalsQuery.data?.[u.id]?.tokens ?? null,
    usage_alltime_prompt_tokens:
      u.usage_alltime_prompt_tokens ?? usageTotalsQuery.data?.[u.id]?.prompt_tokens ?? null,
    usage_alltime_completion_tokens:
      u.usage_alltime_completion_tokens ?? usageTotalsQuery.data?.[u.id]?.completion_tokens ?? null,
    usage_alltime_cache_read_tokens:
      u.usage_alltime_cache_read_tokens ?? usageTotalsQuery.data?.[u.id]?.cache_read_tokens ?? null,
  }));

  const userIds = users.map((u) => u.id);
  // Read in the compact view too: it has no trend column, but marks anomalies.
  const histQuery = useBulkCostHistory(userIds, COST_HISTORY_DAYS);
  const costHistories = histQuery.data ?? {};
  // The figures of a hidden column are not fetched, nor before the saved choice is known.
  const columnShown = (id: ColumnId) => hiddenColumnsLoaded && !hiddenColumns.includes(id);
  const turnQuery = useBulkTurnAverages(
    userIds,
    columnShown('avgTurns') || columnShown('avgUserTurns'),
  );
  const turnAverages = turnQuery.data ?? {};
  const askQuestionQuery = useBulkAskQuestionFractions(userIds, columnShown('askQuestion'));
  const askQuestionFractions = askQuestionQuery.data ?? {};
  // Labels show only in the comfortable view, so the compact one need not fetch them.
  const labelsQuery = useBulkUserLabels(userIds, !!portraits && density === 'comfortable');
  const userLabels = portraits ? (labelsQuery.data ?? {}) : {};

  // Automation score (human vs. script) is computed on demand: the admin clicks
  // the "Automation" column header to run it for the current page, then can
  // click again to sort the page by score (client-side, since it is a computed
  // metric the server doesn't sort by).
  const [scoreRun, setScoreRun] = useState(false);
  const [scoreSortDir, setScoreSortDir] = useState<'desc' | 'asc' | null>(null);
  const scoreQuery = useBulkAutomationScores(userIds, !!automation && scoreRun);
  const automationScores = automation ? (scoreQuery.data ?? {}) : {};
  const scoreState: 'idle' | 'loading' | 'loaded' = scoreQuery.isFetching
    ? 'loading'
    : scoreRun
      ? 'loaded'
      : 'idle';

  useEffect(() => {
    if (scoreQuery.error) toast.error(getErrorMessage(scoreQuery.error));
  }, [scoreQuery.error, toast]);

  // Re-gate scoring whenever the visible set of users changes (pagination,
  // page-size, or filters). Without this, a single header click would leave
  // `scoreRun` true and auto-fire the comparatively expensive bulk scoring on
  // every subsequent page, defeating the on-demand gate.
  useEffect(() => {
    setScoreRun(false);
    setScoreSortDir(null);
  }, [page, pageSize, filterState]);

  const onScoreHeader = () => {
    if (!scoreRun) {
      setScoreRun(true);
      setScoreSortDir('desc');
      return;
    }
    setScoreSortDir((d) => (d === 'desc' ? 'asc' : d === 'asc' ? null : 'desc'));
  };

  const byScore = (a: UserRow, b: UserRow) =>
    automation?.compare(automationScores[a.id], automationScores[b.id], scoreSortDir ?? 'desc') ??
    0;
  const displayRows = automation && scoreSortDir ? [...userRows].sort(byScore) : userRows;

  // Card click → apply built-in view filter
  const onCardClick = (cardId: SummaryCardId) => {
    const view = getViewById(cardId);
    if (view) applyFilterState(view.filterState);
  };

  // Write handlers — wrap the admin API fns and refetch on success. A failure
  // is thrown, not toasted: UserTable shows it in the confirmation that asked
  // for the write or beside the save that made it, and toasts it otherwise.
  const labelOf = (id: string) => userAccountLabel(users.find((u) => u.id === id)) || id;
  // A `password` confirms an action that takes an administrator away, or one
  // that makes an account with a role above free active again (UserTable asks
  // for it; '' when a code or a fresh single sign-on confirms). For any other
  // there is none, and the request is the one it always was.
  const handlers = {
    onApprove: async (id: string, password?: string) => {
      const label = labelOf(id);
      await (password === undefined ? approveUser(id) : approveUser(id, undefined, password));
      toast.success(`Approved ${label}`);
      void refreshUsers();
    },
    onApproveMany: async (ids: string[]) => {
      const result = await batchApproveUsers(ids);
      void refreshUsers();
      // Users someone else approved, rejected or deleted meanwhile are left
      // alone by the server and reported here. So is one that approving would
      // give a role above free: it is approved on its own, which asks the
      // administrator to confirm.
      const skipped = result.skipped
        .filter((s) => s.reason !== 'needs_confirmation')
        .map((s) => labelOf(s.user_id));
      const confirmedAlone = result.skipped
        .filter((s) => s.reason === 'needs_confirmation')
        .map((s) => labelOf(s.user_id));
      const oneAtATime = confirmedAlone.length === 1 ? 'on its own' : 'one at a time';
      const approved = result.approved.length;
      if (approved === 0) {
        // Nothing was written: say so in the confirmation, as a failed write does.
        const why = [
          ...(skipped.length > 0
            ? [`${listLabels(skipped)} ${skipped.length === 1 ? 'is' : 'are'} no longer pending`]
            : []),
          ...(confirmedAlone.length > 0
            ? [`approve ${listLabels(confirmedAlone)} ${oneAtATime}, which asks you to confirm`]
            : []),
        ];
        throw new Error(`None of the selected users was approved: ${why.join('; ')}.`);
      }
      toast.success(
        approved === 1
          ? `Approved ${labelOf(result.approved[0].user_id)}`
          : `Approved ${approved} users`,
      );
      if (skipped.length > 0) {
        toast.error(`Not approved, no longer pending: ${listLabels(skipped)}`);
      }
      if (confirmedAlone.length > 0) {
        toast.error(
          `Not approved, needs your confirmation: approve ${listLabels(confirmedAlone)} ${oneAtATime}`,
        );
      }
    },
    onReject: async (id: string, reason: string, password?: string) => {
      const label = labelOf(id);
      await (password === undefined ? rejectUser(id, reason) : rejectUser(id, reason, password));
      toast.success(`Rejected ${label}`);
      void refreshUsers();
    },
    onUpdate: async (id: string, patch: UpdateUserData) => {
      await updateUser(id, patch);
      toast.success('Saved');
      void refreshUsers();
    },
    onSuspend: async (id: string, suspensionMessage?: string | null, password?: string) => {
      // Always send suspension_message (null when blank) so re-suspending
      // clears any stale message from a prior suspension.
      await updateUser(id, {
        status: 'suspended',
        suspension_message: suspensionMessage ?? null,
        ...(password !== undefined ? { password } : {}),
      });
      toast.success('Suspended');
      void refreshUsers();
    },
    onResume: async (id: string, password?: string) => {
      const label = labelOf(id);
      await (password === undefined ? resumeUser(id) : resumeUser(id, undefined, password));
      toast.success(`Resumed ${label}`);
      void refreshUsers();
    },
    onDelete: async (id: string, reason: string, password?: string) => {
      const label = labelOf(id);
      await (password === undefined ? deleteUser(id, reason) : deleteUser(id, reason, password));
      toast.success(`Deleted ${label}`);
      void refreshUsers();
    },
    onHardDelete: async (id: string, reason: string, password?: string) => {
      const label = labelOf(id);
      await (password === undefined
        ? hardDeleteUser(id, reason || undefined)
        : hardDeleteUser(id, reason || undefined, password));
      toast.success(`Permanently deleted ${label}`);
      void refreshUsers();
    },
  };

  return (
    <div className="space-y-4">
      <SummaryCards onCardClick={onCardClick} activeView={filterState.view} />

      <UserTagsPanel
        activeTag={filterState.tag ?? null}
        onShowMembers={(tag) => changeFilters({ ...filterState, tag })}
      />

      {joinCodesEnabled && (
        <JoinCodesPanel onShowMembers={(tag) => changeFilters({ ...filterState, tag })} />
      )}

      {DuplicateAccounts && <DuplicateAccounts />}

      {showServiceAccountCreate && (
        <ServiceAccountCreate
          onClose={() => setShowServiceAccountCreate(false)}
          onCreated={() => {
            void queryClient.invalidateQueries({ queryKey: USERS_LIST_QUERY_KEY });
          }}
        />
      )}

      {/* Keep toolbar popovers visible even when the table has few or no rows.
          UserTable owns the horizontal scrolling; only its content is clipped. */}
      <div className="rounded-lg border border-gray-200 bg-white">
        <div className="space-y-3 rounded-t-lg border-b border-gray-200 bg-gray-50/50 p-3">
          <div className="flex items-center justify-between gap-2">
            <SavedViews current={filterState} onApply={applyFilterState} />
            <button
              type="button"
              onClick={() => setShowServiceAccountCreate(true)}
              className="shrink-0 rounded-md bg-gray-900 px-3 py-1.5 text-[13px] font-medium text-white hover:bg-gray-700"
            >
              New service account
            </button>
          </div>
          <FilterBar
            state={filterState}
            onChange={changeFilters}
            density={density}
            onDensityChange={setDensity}
            hiddenColumns={hiddenColumns}
            onHiddenColumnsChange={setHiddenColumns}
            organizations={organizations}
            roleCounts={usersQuery.data?.role_counts}
            serviceAccountCount={usersQuery.data?.service_account_count}
          />
        </div>

        {usersQuery.isLoading && (
          <div className="flex justify-center py-16">
            <span className="h-5 w-5 animate-spin rounded-full border-2 border-gray-200 border-t-gray-900" />
          </div>
        )}
        {usersQuery.error && (
          <div className="m-3 rounded-md border border-red-200 bg-red-50 p-3 text-[13px] text-red-700">
            Failed to load users.
            <button type="button" onClick={() => usersQuery.refetch()} className="ml-2 underline">
              Retry
            </button>
          </div>
        )}
        {usageTotalsQuery.isError && (
          <div role="status" className="m-3 text-[13px] text-gray-500">
            Historical request and token totals could not be loaded.
            <button
              type="button"
              onClick={() => usageTotalsQuery.refetch()}
              className="ml-2 underline"
            >
              Retry statistics
            </button>
          </div>
        )}
        {missingOpenUserId && (
          <div role="status" className="m-3 text-[13px] text-gray-500">
            No account with the ID{' '}
            <span className="font-mono text-gray-700">{missingOpenUserId}</span> is listed. It may
            have been permanently deleted.
          </div>
        )}
        {!usersQuery.isLoading && (
          <>
            <UserTable
              users={displayRows}
              costHistories={costHistories}
              turnAverages={turnAverages}
              askQuestionFractions={askQuestionFractions}
              automationScores={automationScores}
              userLabels={userLabels}
              scoreState={scoreState}
              scoreSortDir={scoreSortDir}
              onScoreHeader={onScoreHeader}
              density={density}
              hiddenColumns={hiddenColumns}
              filterState={filterState}
              onSortChange={(sortBy) => changeFilters({ ...filterState, sortBy })}
              // Also for a row of an organization that the list above did not name.
              showOrganization={
                organizations.length > 0 || users.some((user) => user.organization != null)
              }
              openUserId={openUserId}
              onOpenedFromLink={dropOpenUser}
              {...handlers}
            />
            <div className="border-t border-gray-200 px-3">
              <Pagination
                page={page}
                pageSize={pageSize}
                total={total}
                count={users.length}
                onPageChange={setPage}
                onPageSizeChange={onPageSizeChange}
              />
            </div>
          </>
        )}
      </div>
    </div>
  );
}
