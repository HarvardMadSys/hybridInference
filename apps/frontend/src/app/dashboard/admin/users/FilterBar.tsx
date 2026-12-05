'use client';

import { useEffect, useRef, useState } from 'react';
import type { UserRoleCounts } from '@/lib/api/admin';

import type { Density, FilterState } from './types';
import { StatusFilter } from './filters/StatusFilter';
import { SERVICE_ACCOUNT_TIER, TierFilter } from './filters/TierFilter';
import { UsageFilter } from './filters/UsageFilter';
import { ProviderFilter } from './filters/ProviderFilter';
import { QuotaFilter } from './filters/QuotaFilter';
import { OrganizationFilter } from './filters/OrganizationFilter';
import type { AdminOrganization } from '@/lib/api/admin';
import { DEFAULT_FILTER_STATE } from './lib/filterTypes';
import { SearchBox } from '@/components/features/console-shared/SearchBox';
import { ColumnPicker } from './ColumnPicker';
import type { ColumnId } from './lib/columns';

const DENSITIES: Array<[Density, string]> = [
  ['comfortable', 'Comfortable'],
  ['compact', 'Compact'],
];

interface FilterBarProps {
  state: FilterState;
  onChange: (state: FilterState) => void;
  density: Density;
  onDensityChange: (d: Density) => void;
  hiddenColumns: ColumnId[];
  onHiddenColumnsChange: (hidden: ColumnId[]) => void;
  /** The organizations of the deployment. With none, the bar has no organization filter. */
  organizations?: AdminOrganization[];
  /** Unfiltered account counts for each tier. */
  roleCounts?: UserRoleCounts;
  serviceAccountCount?: number;
}

export function FilterBar({
  state,
  onChange,
  density,
  onDensityChange,
  hiddenColumns,
  onHiddenColumnsChange,
  organizations = [],
  roleCounts,
  serviceAccountCount,
}: FilterBarProps) {
  const [searchInput, setSearchInput] = useState(state.search);
  // Keep a ref to the latest state so the debounce callback always merges into
  // the most recent state rather than the stale closure value.
  const stateRef = useRef(state);
  stateRef.current = state;

  // Sync searchInput when state.search changes externally (e.g. saved view applied)
  useEffect(() => {
    setSearchInput(state.search);
  }, [state.search]);

  // Debounce search 300ms. Read stateRef.current inside the timeout so we
  // always merge into the latest filter state — not the stale closure copy.
  useEffect(() => {
    const t = setTimeout(() => {
      if (searchInput !== stateRef.current.search) {
        onChange({ ...stateRef.current, search: searchInput });
      }
    }, 300);
    return () => clearTimeout(t);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [searchInput]);

  const isDefault = JSON.stringify(state) === JSON.stringify(DEFAULT_FILTER_STATE);

  return (
    <div className="space-y-2">
      <TierFilter
        value={state.serviceAccount ? SERVICE_ACCOUNT_TIER : state.role}
        counts={roleCounts}
        serviceAccountCount={serviceAccountCount}
        onChange={(tier) =>
          onChange({
            ...stateRef.current,
            role: tier === SERVICE_ACCOUNT_TIER ? null : tier,
            serviceAccount: tier === SERVICE_ACCOUNT_TIER ? true : null,
          })
        }
      />
      <div className="grid grid-cols-2 gap-2 sm:flex sm:flex-wrap sm:items-center">
        <div className="col-span-2 sm:col-auto sm:flex-1">
          <SearchBox
            value={searchInput}
            onChange={setSearchInput}
            placeholder="Search email, key prefix, id…"
          />
        </div>
        <StatusFilter
          value={state.status}
          onChange={(status) => onChange({ ...stateRef.current, status })}
        />
        <ProviderFilter
          value={state.provider}
          onChange={(provider) => onChange({ ...stateRef.current, provider })}
        />
        <QuotaFilter
          value={state.quotaState}
          onChange={(quotaState) => onChange({ ...stateRef.current, quotaState })}
        />
        {(organizations.length > 0 || state.organization) && (
          <OrganizationFilter
            organizations={organizations}
            value={state.organization ?? null}
            onChange={(organization) => onChange({ ...stateRef.current, organization })}
          />
        )}
      </div>
      <div className="flex flex-wrap items-center gap-2">
        <UsageFilter
          minCostToday={state.minCostToday}
          minCostMonth={state.minCostMonth}
          activeWithinHours={state.activeWithinHours}
          onChange={(patch) => onChange({ ...stateRef.current, ...patch })}
        />
        {!isDefault && (
          <button
            type="button"
            onClick={() => onChange(DEFAULT_FILTER_STATE)}
            className="h-8 rounded-md px-2 text-[12px] font-medium text-gray-500 transition hover:bg-gray-100 hover:text-gray-900"
          >
            Clear filters
          </button>
        )}
        <div className="flex w-full flex-wrap items-center gap-2 text-[12px] text-gray-500 sm:ml-auto sm:w-auto">
          <ColumnPicker hidden={hiddenColumns} onChange={onHiddenColumnsChange} />
          <span className="ml-auto sm:ml-1">Density</span>
          <div className="inline-flex rounded-md border border-gray-200 bg-gray-50 p-0.5">
            {DENSITIES.map(([d, label]) => (
              <button
                key={d}
                type="button"
                onClick={() => onDensityChange(d)}
                aria-pressed={density === d}
                className={`rounded px-2.5 py-1 font-medium transition ${
                  density === d
                    ? 'bg-white text-gray-900 shadow-sm'
                    : 'text-gray-500 hover:text-gray-900'
                }`}
              >
                {label}
              </button>
            ))}
          </div>
        </div>
      </div>
    </div>
  );
}
