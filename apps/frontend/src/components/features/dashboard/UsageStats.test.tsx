// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { SiteConfigProvider } from '@/components/providers/SiteConfigProvider';
import { buildTimeSiteConfig } from '@/config/site-config';
import { UsageStats } from './UsageStats';

vi.mock('@/lib/hooks', () => ({
  useUsageStats: vi.fn(),
}));

import { useUsageStats } from '@/lib/hooks';

const mockedUseUsageStats = useUsageStats as unknown as ReturnType<typeof vi.fn>;

afterEach(() => {
  cleanup();
});

/** The figure shown beside a secondary label such as "Cache reads". */
function detail(label: string): string | null | undefined {
  return screen.getByText(label).nextElementSibling?.textContent;
}

const baseStats = {
  period: 'today' as const,
  quota: {
    has_key: true,
    daily_limit_usd: 10,
    spent_today_usd: 0,
    remaining_today_usd: 10,
    reset_at: new Date('2030-01-01T00:00:00Z').toISOString(),
    reset_timezone: 'UTC',
    contact_email: 'admin@example.com',
  },
  usage: { requests: 0, prompt_tokens: 0, completion_tokens: 0, cost_usd: 0 },
};

describe('UsageStats max_concurrency', () => {
  it('renders the concurrency line when max_concurrency is set', () => {
    mockedUseUsageStats.mockReturnValue({
      data: { ...baseStats, quota: { ...baseStats.quota, max_concurrency: 5 } },
      isLoading: false,
      error: null,
    });
    render(<UsageStats />);
    expect(screen.getByText(/Max concurrent requests:\s*5/)).toBeInTheDocument();
  });

  it('renders "Unlimited" when max_concurrency is 0', () => {
    mockedUseUsageStats.mockReturnValue({
      data: { ...baseStats, quota: { ...baseStats.quota, max_concurrency: 0 } },
      isLoading: false,
      error: null,
    });
    render(<UsageStats />);
    expect(screen.getByText(/Max concurrent requests:\s*Unlimited/)).toBeInTheDocument();
  });

  it('hides the concurrency line when max_concurrency is undefined', () => {
    mockedUseUsageStats.mockReturnValue({
      data: baseStats,
      isLoading: false,
      error: null,
    });
    render(<UsageStats />);
    expect(screen.queryByText(/Max concurrent requests:/)).not.toBeInTheDocument();
  });
});

describe('UsageStats quota note', () => {
  it('invites an email to the support address when the deployment has no note', () => {
    mockedUseUsageStats.mockReturnValue({ data: baseStats, isLoading: false, error: null });
    render(<UsageStats />);
    expect(screen.getByText(/Need more quota\? Email/)).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'admin@example.com' })).toHaveAttribute(
      'href',
      'mailto:admin@example.com',
    );
  });

  it('asks the operator, as the 429 does, when there is no address at all', () => {
    mockedUseUsageStats.mockReturnValue({
      data: { ...baseStats, quota: { ...baseStats.quota, contact_email: '' } },
      isLoading: false,
      error: null,
    });
    render(<UsageStats />);
    expect(
      screen.getByText(
        'Need more quota? Contact the operator of this deployment and explain your use case.',
      ),
    ).toBeInTheDocument();
    expect(screen.queryByRole('link', { name: /@/ })).not.toBeInTheDocument();
  });

  it('shows the deployment’s note as written, in place of the email', () => {
    const note = 'Quotas are dynamically adjusted based on usage and load.';
    mockedUseUsageStats.mockReturnValue({
      data: { ...baseStats, quota: { ...baseStats.quota, quota_note: note } },
      isLoading: false,
      error: null,
    });
    render(<UsageStats />);
    expect(screen.getByText(note)).toBeInTheDocument();
    expect(screen.queryByText(/Need more quota/)).not.toBeInTheDocument();
    expect(screen.queryByRole('link', { name: 'admin@example.com' })).not.toBeInTheDocument();
  });
});

describe('UsageStats help', () => {
  it('says Today and This Month start at 00:00 UTC, as the quota does', () => {
    mockedUseUsageStats.mockReturnValue({ data: baseStats, isLoading: false, error: null });
    render(<UsageStats />);
    fireEvent.click(screen.getByRole('button', { name: 'About Estimated cost' }));
    expect(
      screen.getByText(/Today and This Month start at 00:00 UTC, when the daily quota resets/),
    ).toBeInTheDocument();
    expect(screen.queryByText(/follows your timezone/)).not.toBeInTheDocument();
  });

  it('opens on a press rather than only on hover, and closes on Escape', () => {
    mockedUseUsageStats.mockReturnValue({ data: baseStats, isLoading: false, error: null });
    render(<UsageStats />);
    const button = screen.getByRole('button', { name: 'About Output tokens' });
    expect(screen.queryByRole('tooltip')).not.toBeInTheDocument();
    expect(button).toHaveAttribute('aria-expanded', 'false');

    fireEvent.click(button);
    const tip = screen.getByRole('tooltip');
    expect(tip).toHaveTextContent(/may already be counted in Output Tokens/);
    expect(button).toHaveAttribute('aria-expanded', 'true');
    expect(button).toHaveAccessibleDescription(/Tokens generated by the model/);

    fireEvent.keyDown(document, { key: 'Escape' });
    expect(screen.queryByRole('tooltip')).not.toBeInTheDocument();
    expect(button).toHaveAttribute('aria-expanded', 'false');
  });
});

describe('UsageStats cache and reasoning tokens', () => {
  it('shows cache reads with their share of input, and reasoning tokens', () => {
    mockedUseUsageStats.mockReturnValue({
      data: {
        ...baseStats,
        usage: {
          ...baseStats.usage,
          prompt_tokens: 2000,
          completion_tokens: 300,
          cache_read_tokens: 500,
          cache_write_tokens: 120,
          reasoning_tokens: 80,
        },
      },
      isLoading: false,
      error: null,
    });
    render(<UsageStats />);
    expect(detail('Cache reads')).toBe('500 · 25%');
    expect(detail('Cache writes')).toBe('120');
    // Reasoning is a count of its own, never a share of output tokens.
    expect(detail('Reasoning tokens')).toBe('80');
  });

  it('hides cache writes when none were reported and treats missing fields as zero', () => {
    // An older backend omits the new fields entirely.
    mockedUseUsageStats.mockReturnValue({ data: baseStats, isLoading: false, error: null });
    render(<UsageStats />);
    expect(detail('Cache reads')).toBe('0 · 0%');
    expect(screen.queryByText('Cache writes')).not.toBeInTheDocument();
    expect(detail('Reasoning tokens')).toBe('0');
  });

  it('caps the cache share at 100% when a provider over-reports cache reads', () => {
    mockedUseUsageStats.mockReturnValue({
      data: {
        ...baseStats,
        usage: { ...baseStats.usage, prompt_tokens: 100, cache_read_tokens: 150 },
      },
      isLoading: false,
      error: null,
    });
    render(<UsageStats />);
    expect(detail('Cache reads')).toBe('150 · 100%');
  });
});

describe('UsageStats reasoning reporting', () => {
  function renderUsage(usage: Record<string, unknown>) {
    mockedUseUsageStats.mockReturnValue({
      data: {
        ...baseStats,
        usage: { ...baseStats.usage, requests: 4, ...usage },
      },
      isLoading: false,
      error: null,
    });
    render(<UsageStats />);
  }

  it('says not reported when no request reported a count, rather than 0', () => {
    renderUsage({ reasoning_tokens: null, reasoning_tokens_known_requests: 0 });
    expect(detail('Reasoning tokens')).toBe('Not reported');
  });

  it('shows a reported zero as 0', () => {
    renderUsage({ reasoning_tokens: 0, reasoning_tokens_known_requests: 4 });
    expect(detail('Reasoning tokens')).toBe('0');
  });

  it('labels a sum that only some requests reported, without the total', () => {
    renderUsage({ reasoning_tokens: 1250, reasoning_tokens_known_requests: 3 });
    expect(detail('Reasoning tokens')).toBe('1,250 · reported by only 3 requests');
  });

  it('labels a sum one request reported in the singular', () => {
    renderUsage({ reasoning_tokens: 40, reasoning_tokens_known_requests: 1 });
    expect(detail('Reasoning tokens')).toBe('40 · reported by only 1 request');
  });

  it('shows an exact sum when every request reported', () => {
    renderUsage({ reasoning_tokens: 1250, reasoning_tokens_known_requests: 4 });
    expect(detail('Reasoning tokens')).toBe('1,250');
  });

  it('reads an older backend without a reporting count as an exact sum', () => {
    renderUsage({ reasoning_tokens: 80 });
    expect(detail('Reasoning tokens')).toBe('80');
  });
});

describe('UsageStats without an active key', () => {
  it('invites the user to create a key instead of reporting an error', () => {
    mockedUseUsageStats.mockReturnValue({
      data: { ...baseStats, quota: { ...baseStats.quota, has_key: false } },
      isLoading: false,
      error: null,
    });
    render(<UsageStats />);
    expect(
      screen.getByText('You have no active API key. Create one to start using the API.'),
    ).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'Create an API key' })).toHaveAttribute(
      'href',
      '/dashboard/keys',
    );
    expect(screen.queryByText('API key not found')).not.toBeInTheDocument();
    // The quota panel belongs to a key, so it stays hidden.
    expect(screen.queryByText('Daily quota remaining')).not.toBeInTheDocument();
  });

  it('shows no invitation once the user has a key', () => {
    mockedUseUsageStats.mockReturnValue({ data: baseStats, isLoading: false, error: null });
    render(<UsageStats />);
    expect(screen.queryByRole('link', { name: 'Create an API key' })).not.toBeInTheDocument();
  });
});

describe('UsageStats data policy', () => {
  function renderWithNotice(notice: string, researchConsent = false) {
    mockedUseUsageStats.mockReturnValue({ data: baseStats, isLoading: false, error: null });
    render(
      <SiteConfigProvider
        initialConfig={{
          ...buildTimeSiteConfig,
          branding: { ...buildTimeSiteConfig.branding, dataPolicyNotice: notice },
          features: { ...buildTimeSiteConfig.features, researchConsent },
        }}
      >
        <UsageStats />
      </SiteConfigProvider>,
    );
  }

  it('claims no data policy of its own on a deployment that states none', () => {
    renderWithNotice('');
    const footnote = screen.getByText(
      'Amounts are estimates attributed from logged usage, not invoices.',
    );
    expect(footnote).toHaveTextContent(
      /^Amounts are estimates attributed from logged usage, not invoices\.$/,
    );
    expect(screen.queryByText(/open-sourced/)).not.toBeInTheDocument();
  });

  it("shows the deployment's own data-policy notice before the cost note", () => {
    renderWithNotice('Prompts are kept for 30 days.');
    expect(
      screen.getByText(/^Prompts are kept for 30 days\. Amounts are estimates/),
    ).toBeInTheDocument();
  });

  it('reminds users of a research deployment that their data may be published', () => {
    // Matches the research terms they consented to at sign-up.
    renderWithNotice('', true);
    expect(
      screen.getByText(
        /^Prompts and responses may be logged and, after anonymization, published or open-sourced for research\. Amounts are estimates/,
      ),
    ).toBeInTheDocument();
  });

  it("prefers the deployment's own notice on a research deployment too", () => {
    renderWithNotice('Prompts are kept for 30 days.', true);
    expect(screen.getByText(/^Prompts are kept for 30 days\./)).toBeInTheDocument();
    expect(screen.queryByText(/open-sourced/)).not.toBeInTheDocument();
  });
});

describe('UsageStats monthly limit', () => {
  it('shows the month against its limit when the gateway reports one', () => {
    mockedUseUsageStats.mockReturnValue({
      data: {
        ...baseStats,
        quota: { ...baseStats.quota, monthly_limit_usd: 50, spent_month_usd: 12.3 },
      },
      isLoading: false,
      error: null,
    });
    render(<UsageStats />);
    expect(screen.getByText('This month: $12.30 of $50.00 used')).toBeInTheDocument();
  });

  it('says nothing of a month without a limit', () => {
    mockedUseUsageStats.mockReturnValue({
      data: { ...baseStats, quota: { ...baseStats.quota, spent_month_usd: 12.3 } },
      isLoading: false,
      error: null,
    });
    render(<UsageStats />);
    expect(screen.queryByText(/This month:/)).not.toBeInTheDocument();
  });
});
