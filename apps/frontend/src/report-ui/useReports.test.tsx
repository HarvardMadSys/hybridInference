import '@testing-library/jest-dom/vitest';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { cleanup, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { SiteConfigProvider } from '@/components/providers/SiteConfigProvider';
import { buildTimeSiteConfig } from '@/config/site-config';
import { useBulkUserLabels } from '@/app/dashboard/admin/users/hooks/useUserLabels';
import { useBulkAutomationScores } from '@/app/dashboard/admin/users/hooks/useUserAutomationScores';
import { PortraitsPage, PublicStatsPage } from './ReportPages';
import { useReports } from './useReports';

const calls = vi.hoisted(() => ({
  labels: vi.fn(async () => ({ a: { day: '2026-01-01', labels: ['saved'] } })),
  scores: vi.fn(async () => ({ a: { score: 0.2 } })),
  notFound: vi.fn(() => null),
}));
vi.mock('next/navigation', () => ({ notFound: calls.notFound }));
vi.mock('./active', () => ({
  reports: {
    portraits: { Page: () => <div>History</div>, labels: calls.labels },
    automation: { scores: calls.scores },
    PublicStats: () => <div>Published charts</div>,
  },
}));

function Probe() {
  const { insights, DuplicateAccounts } = useReports();
  const labels = useBulkUserLabels(['a']);
  const scores = useBulkAutomationScores(['a'], true);
  return (
    <>
      <PortraitsPage />
      <PublicStatsPage />
      {(insights || DuplicateAccounts) && <p>Missing component</p>}
      <p>{labels.data?.a?.labels[0]}</p>
      <p>{scores.data?.a?.score}</p>
    </>
  );
}

function fixture(client: QueryClient, enabled: boolean) {
  return (
    <QueryClientProvider client={client}>
      <SiteConfigProvider
        initialConfig={{
          ...buildTimeSiteConfig,
          features: { ...buildTimeSiteConfig.features, publicStats: enabled },
          reportPanels: enabled
            ? {
                usage_insights: 'Insights',
                duplicate_accounts: 'Duplicates',
                user_portraits: 'History',
                automation_score: 'Score',
              }
            : undefined,
        }}
      >
        <Probe />
      </SiteConfigProvider>
    </QueryClientProvider>
  );
}

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe('report availability', () => {
  it('makes no report queries and rejects a direct visit without runtime capabilities', () => {
    render(fixture(new QueryClient(), false));
    expect(calls.notFound).toHaveBeenCalled();
    expect(screen.getByText(/not published/)).toBeVisible();
    expect(calls.labels).not.toHaveBeenCalled();
    expect(calls.scores).not.toHaveBeenCalled();
  });

  it('requires installed components and discards cached results when the gateway disables a report', async () => {
    const client = new QueryClient();
    const { rerender } = render(fixture(client, true));
    expect(screen.getByText('History')).toBeVisible();
    expect(screen.getByText('Published charts')).toBeVisible();
    expect(screen.queryByText('Missing component')).toBeNull();
    await waitFor(() => expect(screen.getByText('0.2')).toBeVisible());
    expect(screen.getByText('saved')).toBeVisible();
    rerender(fixture(client, false));
    expect(screen.queryByText('History')).toBeNull();
    expect(screen.queryByText('Published charts')).toBeNull();
    expect(screen.queryByText('saved')).toBeNull();
    expect(screen.queryByText('0.2')).toBeNull();
    expect(calls.labels).toHaveBeenCalledTimes(1);
    expect(calls.scores).toHaveBeenCalledTimes(1);
  });
});
