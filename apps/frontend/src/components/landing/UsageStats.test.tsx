// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { cleanup, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type { PublicStatsResult } from '@/lib/api/publicStats';
import { UsageStats } from './UsageStats';

const getPublicStats = vi.fn<() => Promise<PublicStatsResult>>();
let publicStats = true;

vi.mock('@/lib/api/publicStats', () => ({
  getPublicStats: () => getPublicStats(),
}));

vi.mock('@/components/providers/SiteConfigProvider', () => ({
  useSiteConfig: () => ({ features: { publicStats } }),
}));

const totals = {
  tokens: 4_200_000,
  input_tokens: 4_000_000,
  output_tokens: 200_000,
  requests: 12_345,
  accounts: 80,
  cached_input_share: 0,
};
const countries = { total: 12, total_min_requests: 9, continents: 4 };
const agents = { clients_total: 7, clients_multi_account: 3, products_total: 2 };

function snapshot(allTime: boolean): PublicStatsResult {
  return {
    status: 'ok',
    stats: {
      totals,
      countries,
      agents,
      thresholds: { min_client_requests: 3, min_country_requests: 100, min_public_accounts: 5 },
      window: { start: '2026-10-01', end: '2026-10-30', days: 30 },
      ...(allTime
        ? {
            all_time: {
              ...totals,
              tokens: 237_000_000,
              since: '2025-09-15T00:00:00Z',
              countries: { total: 41, total_min_requests: 30, continents: 6 },
              agents: { clients_total: 180, clients_multi_account: 55, products_total: 25 },
            },
          }
        : {}),
    },
  } as unknown as PublicStatsResult;
}

describe('UsageStats', () => {
  afterEach(() => {
    cleanup();
  });

  beforeEach(() => {
    publicStats = true;
    getPublicStats.mockReset();
  });

  it('shows the all-time figures as the /stats tiles do, and links there', async () => {
    getPublicStats.mockResolvedValue(snapshot(true));

    render(<UsageStats />);

    // The /stats page's own labels, notes and compact numbers.
    expect(await screen.findByText('237M')).toBeInTheDocument();
    expect(screen.getByText('Tokens served')).toBeInTheDocument();
    expect(screen.getByText('12.3K requests from 80 accounts')).toBeInTheDocument();
    expect(screen.getByText('41')).toBeInTheDocument();
    expect(screen.getByText('30 with 100+ requests, on 6 continents')).toBeInTheDocument();
    expect(screen.getByText('180')).toBeInTheDocument();
    expect(screen.getByText(/since Sep 15, 2025/)).toBeInTheDocument();
    expect(screen.getByRole('link', { name: /see the usage stats/i })).toHaveAttribute(
      'href',
      '/stats',
    );
  });

  it("falls back to the window's totals for a snapshot without all-time figures", async () => {
    getPublicStats.mockResolvedValue(snapshot(false));

    render(<UsageStats />);

    expect(await screen.findByText('4.2M')).toBeInTheDocument();
    expect(screen.getByText('7')).toBeInTheDocument();
    expect(screen.getByText(/over the last 30 days/)).toBeInTheDocument();
  });

  it('renders nothing when the snapshot is unavailable', async () => {
    getPublicStats.mockResolvedValue({ status: 'unavailable' });

    const { container } = render(<UsageStats />);

    await waitFor(() => expect(getPublicStats).toHaveBeenCalled());
    expect(container).toBeEmptyDOMElement();
  });

  it('does not ask for stats a deployment does not publish', () => {
    publicStats = false;

    const { container } = render(<UsageStats />);

    expect(getPublicStats).not.toHaveBeenCalled();
    expect(container).toBeEmptyDOMElement();
  });
});
