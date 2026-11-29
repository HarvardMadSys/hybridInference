'use client';

import { useEffect, useState } from 'react';
import Link from 'next/link';
import { useRouter } from 'next/navigation';
import {
  AdminEmptyState,
  AdminLoading,
  AdminNotice,
} from '@/components/features/admin/AdminPrimitives';
import {
  BUTTON_PRIMARY,
  BUTTON_SECONDARY,
  PANEL,
  TABLE_CELL,
  TABLE_HEAD_CELL,
} from '@/components/features/admin/adminStyles';
import { SearchBox } from '@/components/features/console-shared/SearchBox';
import { StatusPill } from '@/components/features/console-shared/StatusPill';
import {
  LimitBar,
  Pager,
  PeriodControl,
  RetryButton,
  SEARCH_MAX_LENGTH,
  StatCard,
  useFailedRead,
  useLastPage,
  useListPosition,
} from '@/components/features/organization/parts';
import { limitUse } from '@/components/features/organization/text';
import type {
  OrganizationListItem,
  OrganizationListOrder,
  OrganizationListStatus,
} from '@/lib/api/adminOrganizations';
import type { OrganizationPeriod } from '@/lib/api/organization';
import { useAdminOrganizationList } from '@/lib/hooks/queries/useAdminOrganizations';
import { useMoney } from '@/lib/hooks/useMoney';
import { useFormatter } from '@/lib/i18n/useFormatter';
import { moneyAmount } from '@/lib/utils/money';
import { NewOrganizationDialog } from './NewOrganizationDialog';
import {
  organizationPagesHref,
  organizationStatusTone,
} from '@/components/features/admin/organizations/organizationStatus';

const PAGE_SIZE = 50;
/** Whole units: the month column compares two amounts at a glance. */
const WHOLE: Intl.NumberFormatOptions = { minimumFractionDigits: 0, maximumFractionDigits: 0 };
const SEARCH_DELAY_MS = 300;

interface Order {
  by: OrganizationListOrder;
  order: 'asc' | 'desc';
}

const SEGMENT = 'rounded px-2.5 py-1 text-[12px] font-medium transition';
const SEGMENT_ON = 'bg-white text-gray-900 shadow-sm';
const SEGMENT_OFF = 'text-gray-500 hover:text-gray-900';

/** All, Active and Suspended, each with the number of organizations it has. */
function StatusTabs({
  value,
  counts,
  onChange,
}: {
  value: OrganizationListStatus;
  counts: { active: number; suspended: number } | undefined;
  onChange: (status: OrganizationListStatus) => void;
}) {
  const tabs: { status: OrganizationListStatus; label: string; count: number | undefined }[] = [
    {
      status: 'all',
      label: 'All',
      count: counts ? counts.active + counts.suspended : undefined,
    },
    { status: 'active', label: 'Active', count: counts?.active },
    { status: 'suspended', label: 'Suspended', count: counts?.suspended },
  ];
  return (
    <div
      role="group"
      aria-label="Status"
      className="inline-flex rounded-md border border-gray-200 bg-gray-50 p-0.5"
    >
      {tabs.map((tab) => (
        <button
          key={tab.status}
          type="button"
          aria-pressed={value === tab.status}
          onClick={() => onChange(tab.status)}
          className={`${SEGMENT} ${value === tab.status ? SEGMENT_ON : SEGMENT_OFF}`}
        >
          {tab.label}
          {tab.count === undefined ? null : (
            <>
              {' '}
              <span className="ml-0.5 tabular-nums text-gray-400">{tab.count}</span>
            </>
          )}
        </button>
      ))}
    </div>
  );
}

/**
 * The share of the spend of all organizations: a bar drawn on a track of one
 * length for every row, as the bars of this month are, and the percent right
 * after it. The bar and the figure have fixed places, so they line up down the
 * column under its heading.
 */
function ShareCell({ share }: { share: number | null }) {
  if (share === null) return <span className="text-gray-400">—</span>;
  const percent = Math.round(share * 100);
  // Anything spent draws enough to be seen, also a share that rounds to 0%.
  const width = share > 0 ? Math.max(3, Math.min(100, share * 100)) : 0;
  return (
    <span className="flex items-center gap-2.5">
      <span
        aria-hidden="true"
        className="block h-1.5 w-16 shrink-0 overflow-hidden rounded-full bg-gray-300"
      >
        <span className="block h-full rounded-full bg-blue-500" style={{ width: `${width}%` }} />
      </span>
      <span className="w-10 shrink-0 text-right tabular-nums text-gray-500">{percent}%</span>
    </span>
  );
}

/**
 * The spend of this month against the limit of the organization: a bar of one
 * length for each row, then "$756 / $2,500". At 80% of the limit the figure
 * turns amber, at the limit red. The column reads from its heading on the left,
 * as the share of the spend does, so the bar is under the heading; the figures
 * have a box of one width and line up on their right edge.
 */
function MonthCell({ organization }: { organization: OrganizationListItem }) {
  const money = useMoney();
  const spent = moneyAmount(organization, 'spent_month');
  const limit = moneyAmount(organization, 'monthly_limit');
  const spentText = money.value(organization, 'spent_month', WHOLE);
  const use = limitUse(spent, limit);
  if (!use) {
    return (
      <span className="inline-flex items-center gap-2.5">
        {/* No bar without a limit, but its place: the figure stays where the others are. */}
        <span aria-hidden="true" className="w-16 shrink-0" />
        <span className="min-w-[7.5rem] whitespace-nowrap text-right tabular-nums text-gray-700">
          {spentText}
          <span className="text-gray-400"> / no limit</span>
        </span>
      </span>
    );
  }
  const tone =
    use.tone === 'over' ? 'text-red-600' : use.tone === 'near' ? 'text-amber-600' : 'text-gray-700';
  return (
    <span className="inline-flex items-center gap-2.5">
      <span className="relative w-16 shrink-0">
        {/* The mark hangs left of the bar and moves nothing in the column. */}
        {use.tone === 'ok' ? null : (
          <span
            title={use.tone === 'over' ? 'At the limit' : 'Near the limit'}
            className={`absolute -left-3.5 top-1/2 -translate-y-1/2 text-[9px] leading-none ${
              use.tone === 'over' ? 'text-red-500' : 'text-amber-500'
            }`}
          >
            ▲
          </span>
        )}
        <LimitBar spent={spent} limit={limit} />
      </span>
      <span className={`min-w-[7.5rem] whitespace-nowrap text-right tabular-nums ${tone}`}>
        {spentText} / {money.value(organization, 'monthly_limit', WHOLE)}
      </span>
    </span>
  );
}

/**
 * The Organizations tab: each organization of the deployment with the usage
 * of a period, the totals over all of them, and the way to make one. A row
 * opens the pages of its organization.
 */
export function OrganizationsAdmin() {
  const money = useMoney();
  const fmt = useFormatter();
  const router = useRouter();
  const [period, setPeriod] = useState<OrganizationPeriod>('7d');
  const [status, setStatus] = useState<OrganizationListStatus>('all');
  const [searchInput, setSearchInput] = useState('');
  const [search, setSearch] = useState('');
  const [order, setOrder] = useState<Order>({ by: 'spend', order: 'desc' });
  const [creating, setCreating] = useState(false);

  // The list is asked for once typing pauses.
  useEffect(() => {
    const timer = setTimeout(() => setSearch(searchInput.trim()), SEARCH_DELAY_MS);
    return () => clearTimeout(timer);
  }, [searchInput]);

  // A new search, status, order or period starts at the first page.
  const [page, setPage] = useListPosition(JSON.stringify([period, status, search, order]), 0);
  const query = useAdminOrganizationList({
    period,
    status,
    search: search || undefined,
    sortBy: order.by,
    order: order.order,
    limit: PAGE_SIZE,
    offset: page * PAGE_SIZE,
  });
  const { data, isLoading, refetch } = query;
  const read = useFailedRead(query);
  useLastPage(page, setPage, data?.total, PAGE_SIZE);

  function sortBy(by: OrganizationListOrder) {
    setOrder((current) =>
      current.by === by
        ? { by, order: current.order === 'asc' ? 'desc' : 'asc' }
        : // A name reads from A; a figure from its largest.
          { by, order: by === 'name' ? 'asc' : 'desc' },
    );
  }

  function header(by: OrganizationListOrder, label: string, numeric = false) {
    const active = order.by === by;
    return (
      <th
        scope="col"
        aria-sort={active ? (order.order === 'asc' ? 'ascending' : 'descending') : undefined}
        className={`${TABLE_HEAD_CELL} ${numeric ? 'text-right' : ''}`}
      >
        <button
          type="button"
          onClick={() => sortBy(by)}
          className={`inline-flex items-center gap-1 uppercase tracking-wide transition hover:text-gray-900 ${
            active ? 'text-gray-900' : ''
          }`}
        >
          {label}
          {active ? <span aria-hidden="true">{order.order === 'asc' ? '↑' : '↓'}</span> : null}
        </button>
      </th>
    );
  }

  const totals = data?.totals;
  const narrowed = search !== '' || status !== 'all';
  const none = data && data.status_counts.active + data.status_counts.suspended === 0;

  return (
    <div className="mt-4 space-y-4">
      <div className="flex flex-wrap items-center gap-3">
        <PeriodControl value={period} onChange={setPeriod} />
        <SearchBox
          value={searchInput}
          onChange={setSearchInput}
          placeholder="Search by name or domain"
          label="Search organizations"
          maxLength={SEARCH_MAX_LENGTH}
        />
        <button type="button" className={BUTTON_PRIMARY} onClick={() => setCreating(true)}>
          New organization
        </button>
      </div>

      <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
        <StatCard label="Organizations" value={totals ? fmt.number(totals.organizations) : '—'} />
        <StatCard label="Members" value={totals ? fmt.number(totals.members) : '—'} />
        <StatCard
          label="Spend"
          value={
            totals && moneyAmount(totals, 'cost') !== null
              ? money.value(totals, 'cost', { maximumFractionDigits: 2 })
              : '—'
          }
        />
        <StatCard
          label="Requests"
          value={totals && totals.requests !== null ? fmt.number(totals.requests) : '—'}
        />
      </div>

      <StatusTabs value={status} counts={data?.status_counts} onChange={setStatus} />

      {read.failed && !data ? (
        <AdminNotice
          role="alert"
          action={<RetryButton busy={read.retrying} onRetry={() => void refetch()} />}
        >
          The organizations could not be read.
        </AdminNotice>
      ) : isLoading && !data ? (
        <AdminLoading label="Loading organizations…" />
      ) : none ? (
        <AdminEmptyState title="No organization yet.">
          Make one from an SSO connection with New organization.
        </AdminEmptyState>
      ) : data && data.organizations.length === 0 && narrowed ? (
        <AdminEmptyState title="No organization matches.">
          <button
            type="button"
            className={BUTTON_SECONDARY}
            onClick={() => {
              setSearchInput('');
              setSearch('');
              setStatus('all');
            }}
          >
            Clear filters
          </button>
        </AdminEmptyState>
      ) : data ? (
        <div className={`${PANEL} overflow-x-auto`}>
          {/* Each column has its share of the width, so the status stays near the name and a
              heading stays over its figures. At the smallest width every column still holds
              its content; below it, the panel scrolls instead of squeezing them. */}
          <table className="w-full min-w-[72rem] table-fixed">
            <colgroup>
              <col className="w-[24%]" />
              <col className="w-[11%]" />
              <col className="w-[9%]" />
              <col className="w-[10%]" />
              <col className="w-[10%]" />
              <col className="w-[15%]" />
              <col className="w-[21%]" />
            </colgroup>
            <thead>
              <tr className="border-b border-gray-100">
                {header('name', 'Organization')}
                <th scope="col" className={TABLE_HEAD_CELL}>
                  Status
                </th>
                {header('members', 'Members', true)}
                {header('requests', 'Requests', true)}
                {header('spend', 'Spend', true)}
                <th scope="col" className={TABLE_HEAD_CELL}>
                  Share of spend
                </th>
                {header('month_spend', 'This month')}
              </tr>
            </thead>
            <tbody>
              {data.organizations.map((organization) => (
                <tr
                  key={organization.id}
                  onClick={() => router.push(organizationPagesHref(organization.id))}
                  className="cursor-pointer border-b border-gray-100 transition last:border-b-0 hover:bg-gray-50"
                >
                  <td className={TABLE_CELL}>
                    {/* The row's one control for the keyboard and a screen reader. */}
                    <Link
                      href={organizationPagesHref(organization.id)}
                      prefetch={false}
                      onClick={(event) => event.stopPropagation()}
                      className="block truncate font-medium text-gray-900 hover:underline"
                    >
                      {organization.name}
                    </Link>
                    {organization.domains.length > 0 ? (
                      <div className="truncate text-[12px] text-gray-500">
                        {organization.domains.join(', ')}
                      </div>
                    ) : null}
                  </td>
                  <td className={TABLE_CELL}>
                    <StatusPill tone={organizationStatusTone(organization.status)} />
                  </td>
                  <td className={`${TABLE_CELL} text-right tabular-nums`}>
                    {fmt.number(organization.member_count)}
                  </td>
                  <td className={`${TABLE_CELL} text-right tabular-nums`}>
                    {organization.requests === null ? '—' : fmt.number(organization.requests)}
                  </td>
                  <td className={`${TABLE_CELL} text-right font-medium tabular-nums text-gray-900`}>
                    {moneyAmount(organization, 'cost') === null
                      ? '—'
                      : money.value(organization, 'cost', { maximumFractionDigits: 2 })}
                  </td>
                  <td className={TABLE_CELL}>
                    <ShareCell share={organization.spend_share} />
                  </td>
                  <td className={TABLE_CELL}>
                    <MonthCell organization={organization} />
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
          <Pager
            page={page}
            pageSize={PAGE_SIZE}
            total={data.total}
            count={data.organizations.length}
            onPageChange={setPage}
          />
        </div>
      ) : null}

      {creating ? (
        <NewOrganizationDialog
          connections={data ? data.available_connections : read.failed ? null : undefined}
          onRetry={() => void refetch()}
          retrying={read.retrying}
          onClose={() => setCreating(false)}
        />
      ) : null}
    </div>
  );
}
