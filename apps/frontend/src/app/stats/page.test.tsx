// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { PublicStats } from '@/lib/api/publicStats';

import StatsPage, { generateMetadata } from './page';
import { LocaleProvider } from '@/components/providers/LocaleProvider';
import type { Catalog } from '@/lib/i18n/translate';
import zhCN from '@/lib/i18n/messages/zh-CN.json';
import { LEVEL_STEPS } from './format';
import { StatsContent } from './StatsContent';

// Charts are loaded with next/dynamic; jsdom cannot lay out recharts anyway.
vi.mock('next/dynamic', () => ({
  default: () => () => <div data-testid="chart" />,
}));

vi.mock('@/components/providers/SiteConfigProvider', () => ({
  useBranding: () => ({ appName: 'Example Inference' }),
}));

// The page's metadata is computed on the server, from the request's language
// and the runtime site configuration; neither exists here.
vi.mock('@/lib/i18n/request.server', () => ({
  requestTranslator: async () => (_slot: string, fallback: string) => fallback,
}));
vi.mock('@/config/site-config.server', () => ({
  loadRuntimeSiteConfig: async () => ({ branding: { appName: 'Runtime Example' } }),
}));

const weeks = ['2026-07-27', '2026-08-03'];
const stats: PublicStats = {
  schema_version: 1,
  generated_at: '2026-08-05T07:30:00+00:00',
  window: { start: '2026-07-31T07:33:00+00:00', end: '2026-08-05T07:00:00+00:00', days: 6 },
  weeks,
  first_week_partial: true,
  last_week_partial: true,
  totals: {
    tokens: 832_000_000_000,
    input_tokens: 828_000_000_000,
    output_tokens: 4_000_000_000,
    requests: 8_553_192,
    accounts: 471,
    cached_input_share: 0.9288,
  },
  registrations: { approved: 1466, waiting: 1066 },
  daily: [{ date: '2026-07-31', input_tokens: 10, output_tokens: 1, requests: 2 }],
  countries: {
    total: 83,
    total_min_requests: 71,
    continents: 6,
    weekly: [
      { any: 47, min_requests: 40 },
      { any: 55, min_requests: 48 },
    ],
    top: [{ code: 'USA', alpha2: 'US', share: 0.4506 }],
    all: [
      { code: 'USA', alpha2: 'US', continent: 'NA', level: 5 },
      { code: 'KEN', alpha2: 'KE', continent: 'AF', level: 1 },
    ],
  },
  languages: {
    total: 23,
    weekly: [11, 12],
    items: [
      { code: 'en', accounts: 393 },
      { code: 'lt', accounts: null },
    ],
    accounts_classified: 442,
    accounts_non_english: 181,
    messages_sampled: 16_598,
  },
  agents: {
    clients_total: 157,
    clients_multi_account: 53,
    products_total: 28,
    weekly: [
      { clients: 24, products: 16 },
      { clients: 41, products: 19 },
    ],
    products: [
      { name: 'Hermes Agent', kind: 'general', tokens: 118_000_000_000, accounts: 98 },
      { name: 'gptme', kind: 'coding', tokens: 1_700_000, accounts: null },
      { name: 'Cherry Studio', kind: 'chat', tokens: 7_700_000, accounts: 11 },
    ],
    kinds: [
      { kind: 'coding', token_share: 0.685 },
      { kind: 'general', token_share: 0.167 },
      { kind: 'custom', token_share: 0.025 },
      { kind: 'chat', token_share: 0.001 },
      { kind: 'direct', token_share: 0.122 },
    ],
    kind_weekly: weeks.map(() => ({ coding: 0.7, general: 0.2, custom: 0, chat: 0, direct: 0.1 })),
  },
  thresholds: { min_client_requests: 10, min_country_requests: 100, min_public_accounts: 3 },
};

const models: NonNullable<PublicStats['models']> = {
  items: [
    {
      name: 'minimax-m3',
      requests: 6_000_000,
      tokens: 200_000_000_000,
      daily_requests: [2],
      daily_tokens: [5],
    },
    {
      name: 'glm-5.1',
      requests: 2_000_000,
      tokens: 600_000_000_000,
      daily_requests: [1],
      daily_tokens: [11],
    },
  ],
  other: { requests: 553_192, tokens: 32_000_000_000, daily_requests: [1], daily_tokens: [1] },
};

function mockFetch(response: Partial<Response> & { json?: () => Promise<unknown> }) {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: true, status: 200, ...response }));
}

describe('StatsPage', () => {
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it('renders the headline figures and their breakdowns', async () => {
    mockFetch({ json: async () => stats });
    render(<StatsPage />);

    expect(await screen.findByText('832B')).toBeInTheDocument();
    expect(screen.getByRole('heading', { level: 1 })).toHaveTextContent(
      'Example Inference usage stats',
    );
    expect(screen.getByText('83')).toBeInTheDocument();
    expect(screen.getByText('23')).toBeInTheDocument();
    expect(screen.getByText('157')).toBeInTheDocument();
    expect(screen.getByText('Approved users').nextElementSibling).toHaveTextContent('1,466');
    expect(screen.getByText('Waiting list').nextElementSibling).toHaveTextContent('1,066');
    expect(screen.getAllByText('United States').length).toBeGreaterThan(0);
    expect(screen.getByText('Hermes Agent')).toBeInTheDocument();
    // Chat apps are listed apart from the agent table.
    expect(screen.queryByRole('cell', { name: /^Cherry Studio/ })).not.toBeInTheDocument();
    expect(screen.getByText(/1 chat app \(Cherry Studio\)/)).toBeInTheDocument();
    // Small account counts are withheld, not shown as numbers.
    expect(screen.getAllByText('<3').length).toBe(2);
    expect(fetch).toHaveBeenCalledWith(expect.stringMatching(/\/public-stats$/), expect.anything());
  });

  it('counts everything recorded in the tiles and the window in the charts', async () => {
    const allTime: NonNullable<PublicStats['all_time']> = {
      since: '2026-03-02',
      tokens: 2_100_000_000_000,
      input_tokens: 2_090_000_000_000,
      output_tokens: 10_000_000_000,
      requests: 20_000_000,
      accounts: 902,
      countries: { total: 121, total_min_requests: 95, continents: 6 },
      languages: { total: 31, accounts_classified: 800, accounts_non_english: 300 },
      agents: { clients_total: 210, clients_multi_account: 70, products_total: 33 },
    };
    mockFetch({ json: async () => ({ ...stats, all_time: allTime }) });
    render(<StatsPage />);

    const tokens = await screen.findByText('Tokens served', { selector: 'p' });
    expect(tokens.nextElementSibling).toHaveTextContent('2.1T');
    expect(tokens.parentElement).toHaveTextContent('20M requests from 902 accounts');
    expect(screen.getByText('Countries & territories').nextElementSibling).toHaveTextContent('121');
    expect(screen.getByText('Languages').nextElementSibling).toHaveTextContent('31');
    expect(screen.getByText('Agent clients').nextElementSibling).toHaveTextContent('210');
    expect(screen.getByText(/^Totals since .*2026.*last 6 days\.$/)).toBeInTheDocument();
    // The tokens chart's introduction stays with the window.
    expect(screen.getByText(/^832B tokens over 6 days/)).toBeInTheDocument();
  });

  it('folds traffic by model until it is opened', async () => {
    mockFetch({ json: async () => ({ ...stats, models }) });
    render(<StatsPage />);

    const toggle = await screen.findByRole('button', { name: 'Traffic by model' });
    expect(toggle).toHaveAttribute('aria-expanded', 'false');
    expect(screen.getByText(/glm-5\.1 served 72% of all tokens/)).toBeInTheDocument();
    expect(screen.queryByText('Other models')).not.toBeInTheDocument();
    expect(screen.getByText('Models.')).toBeInTheDocument();

    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute('aria-expanded', 'true');
    const body = within(document.getElementById('stats-models-body') as HTMLElement);
    // Busiest first by the chosen measure; the pooled rest always last.
    const names = () =>
      body
        .getAllByRole('row')
        .slice(1)
        .map((r) => r.firstChild?.textContent);
    expect(names()).toEqual(['glm-5.1', 'minimax-m3', 'Other models']);
    expect(body.getByRole('cell', { name: '600B' })).toBeInTheDocument();
    // The rows are a table to assistive technology, named by their heading.
    expect(body.getByRole('table', { name: 'Tokens per day, by model' })).toBeInTheDocument();

    fireEvent.click(body.getByRole('button', { name: 'Requests' }));
    expect(names()).toEqual(['minimax-m3', 'glm-5.1', 'Other models']);
    expect(body.getByRole('cell', { name: '6M' })).toBeInTheDocument();
    expect(body.getByRole('table', { name: 'Requests per day, by model' })).toBeInTheDocument();

    fireEvent.focus(body.getByRole('img', { name: /^glm-5\.1, requests per day/ }));
    expect(body.getByRole('status')).toHaveTextContent('1 request');
    expect(body.getByRole('status')).toHaveTextContent('partial day');

    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute('aria-expanded', 'false');
    expect(screen.queryByText('Other models')).not.toBeInTheDocument();
  });

  it('shades each country code as the map does, and names it for a screen reader', async () => {
    mockFetch({ json: async () => stats });
    render(<StatsPage />);

    const kenya = await screen.findByTitle('Kenya');
    expect(kenya).toHaveTextContent('KEN');
    expect(within(kenya).getByText('Kenya')).toHaveClass('sr-only');
    expect(kenya).toHaveStyle({
      backgroundColor: LEVEL_STEPS.light[0].fill,
      color: LEVEL_STEPS.light[0].ink,
    });
    expect(screen.getByTitle('United States')).toHaveStyle({
      backgroundColor: LEVEL_STEPS.light[4].fill,
      color: LEVEL_STEPS.light[4].ink,
    });
    // One scale for the map and the codes.
    for (const label of ['Fewer requests', 'More requests', 'No requests']) {
      expect(screen.getByText(label)).toBeInTheDocument();
    }
    // The country data reaches back as far as the window here.
    expect(screen.queryByText(/Country counts start/)).not.toBeInTheDocument();
  });

  it('says when the country counts start later than the window', async () => {
    const later = { ...stats, countries: { ...stats.countries, since: '2026-08-02' } };
    mockFetch({ json: async () => later });
    render(<StatsPage />);
    expect(
      await screen.findByText(/^Requests came from 83 .* Country counts start on .*2026\.$/),
    ).toBeInTheDocument();
  });

  it('dashes the way to a partial week, and says so beside each weekly chart', async () => {
    mockFetch({ json: async () => stats });
    render(<StatsPage />);
    // Countries, languages and agents each have a weekly chart.
    expect(await screen.findAllByText('Partial week')).toHaveLength(3);
    cleanup();

    mockFetch({
      json: async () => ({ ...stats, first_week_partial: false, last_week_partial: false }),
    });
    render(<StatsPage />);
    expect(await screen.findByText('832B')).toBeInTheDocument();
    expect(screen.queryByText('Partial week')).not.toBeInTheDocument();
  });

  it('lists the top languages, and the rest on request', async () => {
    const codes = [
      'en',
      'zh',
      'ru',
      'es',
      'pt',
      'ja',
      'de',
      'fr',
      'ko',
      'vi',
      'id',
      'it',
      'pl',
      'tr',
    ];
    const items = codes.map((code, i) => ({ code, accounts: 400 - i }));
    mockFetch({ json: async () => ({ ...stats, languages: { ...stats.languages, items } }) });
    render(<StatsPage />);

    const toggle = await screen.findByRole('button', { name: 'Show all 14 languages' });
    expect(toggle).toHaveAttribute('aria-expanded', 'false');
    const list = within(document.getElementById('stats-languages-list') as HTMLElement);
    expect(list.getAllByRole('listitem')).toHaveLength(12);
    expect(list.queryByText('Turkish')).not.toBeInTheDocument();

    fireEvent.click(toggle);
    expect(list.getAllByRole('listitem')).toHaveLength(14);
    expect(list.getByText('Turkish')).toBeInTheDocument();
    expect(toggle).toHaveAccessibleName('Show the top 12');
    expect(toggle).toHaveAttribute('aria-expanded', 'true');
  });

  it('keeps each agent product’s kind with its name, where a phone has no room for the column', async () => {
    mockFetch({ json: async () => stats });
    render(<StatsPage />);
    expect(
      await screen.findByRole('cell', { name: 'Hermes Agent, General-purpose' }),
    ).toBeVisible();
    expect(screen.getByRole('cell', { name: 'gptme, Coding' })).toBeInTheDocument();
    // Two languages leave nothing to fold away.
    expect(screen.queryByRole('button', { name: /^Show all/ })).not.toBeInTheDocument();
  });

  it('leaves out traffic by model for snapshots made before it was counted', async () => {
    mockFetch({ json: async () => stats });
    render(<StatsPage />);
    expect(await screen.findByText('832B')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Traffic by model' })).not.toBeInTheDocument();
    expect(screen.queryByText('Models.')).not.toBeInTheDocument();
  });

  it('says so when the deployment does not publish stats', async () => {
    mockFetch({ ok: false, status: 404 });
    render(<StatsPage />);
    expect(await screen.findByText(/not published for this site/)).toBeInTheDocument();
  });

  it('reports a failed load without breaking the page', async () => {
    vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new Error('offline')));
    const { container } = render(<StatsPage />);
    expect(await screen.findByText(/could not be loaded/)).toBeInTheDocument();
    expect(container.querySelector('.animate-pulse')).toBeNull();
  });

  it('holds the page in place while the snapshot loads', async () => {
    let answer: (response: unknown) => void = () => {};
    vi.stubGlobal(
      'fetch',
      vi.fn(
        () =>
          new Promise((resolve) => {
            answer = resolve;
          }),
      ),
    );
    const { container } = render(<StatsPage />);

    expect(await screen.findByText('Loading usage stats…')).toBeInTheDocument();
    // Placeholders where the tiles and first chart will be, hidden from screen readers.
    const placeholder = container.querySelector('.animate-pulse');
    expect(placeholder?.closest('[aria-hidden="true"]')).toBeInTheDocument();

    answer({ ok: true, status: 200, json: async () => stats });
    expect(await screen.findByText('832B')).toBeInTheDocument();
    expect(container.querySelector('.animate-pulse')).toBeNull();
  });

  it('leaves out account tiles for snapshots made before they were counted', async () => {
    const { registrations: _omitted, ...older } = stats;
    mockFetch({ json: async () => older });
    render(<StatsPage />);
    expect(await screen.findByText('832B')).toBeInTheDocument();
    expect(screen.queryByText('Approved users')).not.toBeInTheDocument();
    expect(screen.queryByText('Waiting list')).not.toBeInTheDocument();
    expect(screen.queryByText('Accounts.')).not.toBeInTheDocument();
  });

  it('says nobody is waiting when the waiting list is empty', async () => {
    mockFetch({ json: async () => ({ ...stats, registrations: { approved: 20, waiting: 0 } }) });
    render(<StatsPage />);
    expect(await screen.findByText('No sign-ups are waiting for review')).toBeInTheDocument();
  });

  it('omits the language section when the snapshot has none', async () => {
    mockFetch({ json: async () => ({ ...stats, languages: null }) });
    render(<StatsPage />);
    expect(await screen.findByText('Not measured on this deployment')).toBeInTheDocument();
    expect(
      screen.queryByRole('heading', { name: 'Languages people write in' }),
    ).not.toBeInTheDocument();
  });
});

describe('StatsPage, for a reader who chose Chinese', () => {
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it('writes every section, number and name in Chinese', async () => {
    // More languages than the list shows, and country counts that start late,
    // so the toggle and the start date are written too.
    const codes = ['en', 'zh', 'ru', 'es', 'pt', 'ja', 'de', 'fr', 'ko', 'vi', 'id', 'it', 'pl'];
    const languages = {
      ...stats.languages,
      items: codes.map((code, i) => ({ code, accounts: 400 - i })),
    };
    mockFetch({
      json: async () => ({
        ...stats,
        models,
        languages,
        countries: { ...stats.countries, since: '2026-08-02' },
      }),
    });
    render(
      <LocaleProvider locale="zh-CN" catalog={zhCN as Catalog} moduleLocale="">
        <StatsContent />
      </LocaleProvider>,
    );

    expect(await screen.findByRole('heading', { level: 1 })).toHaveTextContent(
      'Example Inference 使用统计',
    );
    fireEvent.click(screen.getByRole('button', { name: '各模型的流量' }));
    for (const heading of [
      '国家和地区',
      '大家用什么语言写作',
      '调用 API 的 Agent',
      '这些数字是怎么统计的',
    ]) {
      expect(screen.getByRole('heading', { name: heading })).toBeInTheDocument();
    }
    // Country names and compact numbers follow the language too.
    expect(screen.getAllByText('美国').length).toBeGreaterThan(0);
    expect(screen.getByText('已通过的用户').nextElementSibling).toHaveTextContent('1,466');
    expect(screen.getByText('其他模型')).toBeInTheDocument();
    // Chinese sentences join without a space between them.
    expect(
      screen.getByText(
        '请求来自 6 个大洲的 83 个国家和地区。国家和地区的统计从 2026年8月2日 开始。',
      ),
    ).toBeInTheDocument();
    expect(screen.getAllByText('不完整的一周')).toHaveLength(3);
    expect(screen.getByText('没有请求')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '显示全部 13 种语言' })).toBeInTheDocument();

    // No sentence escaped translation: runs of three or more English words
    // with no Chinese in them. Product and model names are shorter than that.
    const english: string[] = [];
    const walk = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
    while (walk.nextNode()) {
      const text = walk.currentNode.textContent?.trim() ?? '';
      if (/[A-Za-z]{3,}(\s+[A-Za-z]{2,}){2,}/.test(text) && !/[\u4e00-\u9fff]/.test(text)) {
        english.push(text);
      }
    }
    expect(english).toEqual([]);
  });
});

describe('StatsPage metadata', () => {
  it('names the site as the deployment configures it, not as the image was built', async () => {
    const meta = await generateMetadata();
    expect(meta.title).toBe('Usage stats | Runtime Example');
    expect(meta.description).toBe(
      'Tokens served, countries, languages and agents on Runtime Example, refreshed daily.',
    );
  });
});
