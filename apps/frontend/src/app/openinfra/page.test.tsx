// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from 'vitest';

import { LocaleProvider } from '@/components/providers/LocaleProvider';
import type { HistoryGrain } from '@/lib/api/openinfra';
import type { Catalog } from '@/lib/i18n/translate';
import zhCN from '@/lib/i18n/messages/zh-CN.json';
import OpenInfraPage, { generateMetadata } from './page';
import { savePassword } from './GrainControl';
import { OpenInfraContent } from './OpenInfraContent';
import { dashboard, history } from './testFixtures';

const api = vi.hoisted(() => ({
  getOpenInfraDashboard: vi.fn(),
  getOpenInfraHistory: vi.fn(),
  getOpenInfraRequests: vi.fn(),
  exportOpenInfra: vi.fn(),
}));
vi.mock('@/lib/api/openinfra', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/api/openinfra')>()),
  ...api,
}));

const auth = vi.hoisted(() => ({
  state: { isAuthenticated: false, user: null, loading: false } as {
    isAuthenticated: boolean;
    user: null | { is_admin: boolean };
    loading?: boolean;
  },
}));
vi.mock('@/components/providers', () => ({ useAuth: () => ({ state: auth.state }) }));

const site = vi.hoisted(() => ({ openinfraUrl: '' }));
vi.mock('@/config/site-config.server', () => ({
  loadRuntimeSiteConfig: async () => ({
    openinfraUrl: site.openinfraUrl,
    branding: { appName: 'Runtime Example' },
  }),
}));
const redirect = vi.hoisted(() =>
  vi.fn((url: string) => {
    throw new Error(`NEXT_REDIRECT ${url}`);
  }),
);
vi.mock('next/navigation', () => ({ redirect }));

const saved = vi.hoisted(() => [] as Array<{ name: string; mime: string }>);
vi.mock('./download', () => ({
  saveFile: (name: string, _content: unknown, mime: string) => saved.push({ name, mime }),
}));

// The page's metadata is computed on the server, from the request's language
// and the runtime site configuration (mocked above); there is no request here.
vi.mock('@/lib/i18n/request.server', () => ({
  requestTranslator: async () => (_slot: string, fallback: string) => fallback,
}));

function ok<T>(data: T) {
  return { status: 'ok' as const, data };
}

async function loaded() {
  return screen.findByRole('heading', { name: 'Served' });
}

beforeEach(() => {
  window.history.replaceState(null, '', '/openinfra');
  window.sessionStorage.clear();
  api.getOpenInfraDashboard.mockReset().mockResolvedValue(ok(dashboard()));
  api.getOpenInfraHistory.mockReset().mockResolvedValue(ok(history()));
  api.getOpenInfraRequests.mockReset();
  api.exportOpenInfra.mockReset();
  auth.state = { isAuthenticated: false, user: null, loading: false };
  saved.length = 0;
  // jsdom has no canvas; the charts draw nothing and keep their labels.
  vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockReturnValue(null);
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
});

describe('OpenInfraPage', () => {
  it('shows every model as a card, the first one opened, with every section', async () => {
    render(<OpenInfraContent />);
    expect(screen.getByText('Loading OpenInfra…')).toBeInTheDocument();
    await loaded();

    const cards = within(screen.getByRole('navigation', { name: 'Models' })).getAllByRole('button');
    // The offline row left under chat-model's name gets no card of its own.
    expect(cards.map((card) => card.getAttribute('aria-label'))).toEqual([
      'chat-model',
      'code-model',
      'embed-model',
    ]);
    expect(cards[0]).toHaveAttribute('aria-pressed', 'true');
    // The address now names it, so it can be shared. An effect writes it,
    // after the render that shows the page.
    await waitFor(() => expect(window.location.hash).toBe('#chat-model'));
    expect(screen.getByText('chat-model · GPU 0,1 · node-a')).toBeInTheDocument();
    expect(api.getOpenInfraHistory).toHaveBeenCalledWith(2);

    for (const name of [
      'Models',
      'Served',
      'Speed and load',
      'Recent requests',
      'GPUs',
      'Host machine',
    ]) {
      expect(screen.getByRole('heading', { level: 2, name })).toBeInTheDocument();
    }
    expect(
      screen.getByText('3 models · 6 GPUs online · 2M tokens served in the last 24 hours'),
    ).toBeInTheDocument();
    // Served by chat-model alone: 10 requests and 14K tokens in the last hour.
    expect(screen.getByText('14K')).toBeInTheDocument();
    // Its node and its two GPUs.
    expect(screen.getByText(/lab · 2 GPU/)).toBeInTheDocument();
    expect(screen.getAllByText('#0')).toHaveLength(1);
    expect(screen.getAllByText('#1')).toHaveLength(1);
    // The charts that matter most, labelled for a screen reader; the
    // specialist ones wait behind "More".
    for (const name of ['Requests / min (requests/min)', 'TTFT (s)', 'GPU SM (%)', /^CPU \(/]) {
      expect(screen.getByRole('img', { name })).toBeInTheDocument();
    }
    expect(screen.queryByRole('img', { name: /^DCGM NVLink/ })).not.toBeInTheDocument();
    // Its requests, in view without opening anything, and nobody else's.
    const [table] = screen.getAllByRole('table');
    expect(screen.getAllByRole('table')).toHaveLength(1);
    expect(within(table).getAllByRole('row')).toHaveLength(2);
    expect(within(table).getByText('chat-model-instruct')).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'More GPU charts (7)' }));
    expect(screen.getByRole('img', { name: /^DCGM NVLink/ })).toBeInTheDocument();
    fireEvent.click(
      screen.getByRole('button', {
        name: 'More engine charts, every figure and request shape',
      }),
    );
    expect(screen.getAllByRole('img', { name: /\)$/ }).length).toBeGreaterThanOrEqual(28);
    // Their shape, behind "More", above the requests.
    const [shape, requests] = screen.getAllByRole('table');
    expect(requests).toBe(table);
    // Two header rows, then the one engine: its sample, then mean, median,
    // P10 and P90 of the input, cached and output tokens of a request.
    const shapeRows = within(shape).getAllByRole('row');
    expect(shapeRows).toHaveLength(3);
    expect(within(shapeRows[2]).getByRole('rowheader')).toHaveTextContent('chat-model');
    expect(
      within(shapeRows[2])
        .getAllByRole('cell')
        .map((td) => td.textContent),
    ).toEqual([
      '1,840',
      ...['9.1K', '7.3K', '640', '21.5K'],
      ...['6K', '5.2K', '0', '15K'],
      ...['310', '180', '24', '880'],
    ]);
    expect(screen.getByText('tokens per request · last 60 min')).toBeInTheDocument();
    expect(screen.getByText('healthy')).toBeInTheDocument();
  });

  it('says on each card what the model runs on and how busy it is', async () => {
    const data = dashboard();
    data.sglang = data.sglang.map((s) =>
      s.id === 'node-a-code' ? { ...s, status: 'degraded' as const } : s,
    );
    api.getOpenInfraDashboard.mockResolvedValue(ok(data));
    render(<OpenInfraContent />);
    await loaded();

    const chat = screen.getByRole('button', { name: 'chat-model' });
    expect(chat).toHaveAccessibleDescription(
      /^chat-model-instruct · 2× Example 80GB · node-a · sglang/,
    );
    // Tokens in the last day, then requests a minute and time to first token
    // averaged over the range shown.
    expect(within(chat).getByText('336K')).toBeInTheDocument();
    expect(within(chat).getByText('30')).toBeInTheDocument();
    expect(within(chat).getByText('requests / min, 2h avg')).toBeInTheDocument();
    expect(within(chat).getByText('0.50s')).toBeInTheDocument();
    expect(within(chat).getByText('to first token, 2h avg')).toBeInTheDocument();
    expect(within(chat).getByText('Online')).toBeInTheDocument();

    // A degraded engine is one with a long queue or busy SMs: very busy.
    const code = screen.getByRole('button', { name: 'code-model' });
    expect(within(code).getByText('Very busy')).toBeInTheDocument();
    expect(within(code).getByText('672K')).toBeInTheDocument();
    expect(
      within(screen.getByRole('button', { name: 'embed-model' })).getByText('1M'),
    ).toBeVisible();
  });

  it('lists the newest requests, and every one kept for the model on request', async () => {
    const data = dashboard();
    const [chat] = data.requests;
    const events = (count: number) =>
      Array.from({ length: count }, (_, i) => ({ ...chat, ts: chat.ts - i * 1_000 }));
    data.requests = events(12);
    api.getOpenInfraDashboard.mockResolvedValue(ok(data));
    api.getOpenInfraRequests.mockResolvedValue(
      ok({ generated_at: chat.ts, engine: 'node-a-chat', kept: 200, requests: events(15) }),
    );

    render(<OpenInfraContent />);
    await loaded();
    // A header row and the ten newest of the snapshot's twelve.
    expect(within(screen.getByRole('table')).getAllByRole('row')).toHaveLength(11);

    fireEvent.click(screen.getByRole('button', { name: 'Show every request kept' }));
    await waitFor(() =>
      expect(within(screen.getByRole('table')).getAllByRole('row')).toHaveLength(16),
    );
    expect(api.getOpenInfraRequests).toHaveBeenCalledWith('node-a-chat');
    expect(screen.getByText('15 anonymized · no prompts')).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'Show the newest 10' }));
    expect(within(screen.getByRole('table')).getAllByRole('row')).toHaveLength(11);
  });

  it('keeps the newest requests when the full list cannot be loaded', async () => {
    api.getOpenInfraRequests.mockResolvedValue({ status: 'error' });
    render(<OpenInfraContent />);
    await loaded();

    fireEvent.click(screen.getByRole('button', { name: 'Show every request kept' }));
    expect(await screen.findByRole('alert')).toHaveTextContent(
      'The full list could not be loaded; the newest requests are shown.',
    );
    expect(within(screen.getByRole('table')).getAllByRole('row')).toHaveLength(2);
  });

  it('explains its terms on request', async () => {
    render(<OpenInfraContent />);
    await loaded();
    expect(screen.queryByText(/^Time to first token:/)).not.toBeInTheDocument();

    const open = screen.getByRole('button', { name: 'What do these numbers mean?' });
    expect(open).toHaveAttribute('aria-expanded', 'false');
    fireEvent.click(open);
    expect(screen.getByText(/^Time to first token:/)).toBeInTheDocument();
    expect(screen.getByText(/^GPU memory that holds the conversations/)).toBeInTheDocument();
    const close = screen.getByRole('button', { name: 'Hide the explanations' });
    expect(close).toHaveAttribute('aria-expanded', 'true');
    fireEvent.click(close);
    expect(screen.queryByText(/^Time to first token:/)).not.toBeInTheDocument();
  });

  it('switches deployment from its card and the address', async () => {
    render(<OpenInfraContent />);
    await loaded();

    fireEvent.click(screen.getByRole('button', { name: 'code-model' }));
    expect(window.location.hash).toBe('#code-model');
    expect(screen.getByText('code-model · GPU 2,3 · node-a')).toBeInTheDocument();
    const card = screen.getByRole('button', { name: 'code-model' });
    expect(card).toHaveAttribute('aria-pressed', 'true');
    expect(card).toHaveAccessibleDescription(/ · vllm/);

    act(() => {
      window.history.pushState(null, '', '/openinfra#embed-model');
      window.dispatchEvent(new HashChangeEvent('hashchange'));
    });
    expect(screen.getByText('embed-model · GPU 0 · node-b')).toBeInTheDocument();
  });

  it('says an engine its on-demand proxy stopped is idle, not offline', async () => {
    const data = dashboard();
    data.sglang = data.sglang.map((s) =>
      s.id === 'node-b-embed' ? { ...s, status: 'idle' as const } : s,
    );
    api.getOpenInfraDashboard.mockResolvedValue(ok(data));
    window.history.replaceState(null, '', '/openinfra#embed-model');

    render(<OpenInfraContent />);
    await loaded();
    expect(
      within(screen.getByRole('button', { name: 'embed-model' })).getByText('Idle'),
    ).toBeInTheDocument();
    fireEvent.click(
      screen.getByRole('button', {
        name: 'More engine charts, every figure and request shape',
      }),
    );
    expect(screen.getByText('node-b · idle')).toBeInTheDocument();
    cleanup();

    render(
      <LocaleProvider locale="zh-CN" catalog={zhCN as Catalog} moduleLocale="">
        <OpenInfraContent />
      </LocaleProvider>,
    );
    const card = await screen.findByRole('button', { name: 'embed-model' });
    expect(within(card).getByText('空闲')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '更多引擎图表、全部指标和请求形态' }));
    expect(screen.getByText('node-b · 空闲')).toBeInTheDocument();
  });

  it("averages the engine card's request rate and TTFT over the range", async () => {
    const data = dashboard();
    // The snapshot covers one second: one request finished, none began answering.
    data.sglang = data.sglang.map((s) =>
      s.id === 'node-a-chat' ? { ...s, req_per_min: 60, ttft_avg_s: null } : s,
    );
    api.getOpenInfraDashboard.mockResolvedValue(ok(data));
    window.history.replaceState(null, '', '/openinfra#chat-model');
    render(<OpenInfraContent />);
    await loaded();
    fireEvent.click(
      screen.getByRole('button', {
        name: 'More engine charts, every figure and request shape',
      }),
    );
    // The history's points over the 2 hours: 30 a minute, 0.5s to the first token.
    const figure = (label: string) => screen.getByText(label).nextElementSibling?.textContent;
    expect(figure('req/min, 2h avg')).toBe('30');
    expect(figure('TTFT, 2h avg')).toBe('0.50s');
  });

  it("keeps the engine card's last reading where the history has none of it", async () => {
    const data = dashboard();
    data.sglang = data.sglang.map((s) =>
      s.id === 'node-a-chat' ? { ...s, req_per_min: 60, ttft_avg_s: 0.25 } : s,
    );
    api.getOpenInfraDashboard.mockResolvedValue(ok(data));
    const hist = history();
    hist.sglang = hist.sglang.filter((r) => r.server_id !== 'node-a-chat');
    api.getOpenInfraHistory.mockResolvedValue(ok(hist));
    window.history.replaceState(null, '', '/openinfra#chat-model');
    render(<OpenInfraContent />);
    await loaded();
    fireEvent.click(
      screen.getByRole('button', {
        name: 'More engine charts, every figure and request shape',
      }),
    );
    const figure = (label: string) => screen.getByText(label).nextElementSibling?.textContent;
    expect(figure('req/min, live')).toBe('60');
    expect(figure('TTFT, live')).toBe('0.25s');
  });

  it.each([
    ['no GPU reports it', null, '2h avg · tensor —'],
    ['it is measured as zero', 0, '2h avg · tensor 0%'],
    ['it is measured', 0.25, '2h avg · tensor 25%'],
  ])('writes the tensor activity under "GPU busy" when %s', async (_when, value, hint) => {
    const data = dashboard();
    data.gpus = data.gpus.map((g) => ({ ...g, tensor_active: value }));
    api.getOpenInfraDashboard.mockResolvedValue(ok(data));
    const hist = history();
    hist.gpu = hist.gpu.map((r) => ({ ...r, tensor_active: value }));
    api.getOpenInfraHistory.mockResolvedValue(ok(hist));
    render(<OpenInfraContent />);
    await loaded();
    expect(await screen.findByText(hint)).toBeInTheDocument();
  });

  it('opens on the deployment and range the address names', async () => {
    window.history.replaceState(null, '', '/openinfra?hours=168#embed-model');
    render(<OpenInfraContent />);
    await loaded();

    expect(api.getOpenInfraHistory).toHaveBeenCalledWith(168);
    expect(screen.getByRole('button', { name: '7d' })).toHaveAttribute('aria-pressed', 'true');
    expect(screen.getByText('embed-model · GPU 0 · node-b')).toBeInTheDocument();
    expect(screen.getAllByText(/^7d avg/).length).toBeGreaterThan(0);
  });

  it('loads another range when one is picked, and records it in the address', async () => {
    render(<OpenInfraContent />);
    await loaded();

    fireEvent.click(screen.getByRole('button', { name: '24h' }));
    await waitFor(() => expect(api.getOpenInfraHistory).toHaveBeenLastCalledWith(24));
    expect(window.location.search).toBe('?hours=24');
    expect(screen.getByRole('button', { name: '24h' })).toHaveAttribute('aria-pressed', 'true');
    expect((await screen.findAllByText(/^24h avg/)).length).toBeGreaterThan(0);

    fireEvent.click(screen.getByRole('button', { name: '2h' }));
    await waitFor(() => expect(api.getOpenInfraHistory).toHaveBeenLastCalledWith(2));
    expect(window.location.search).toBe('');
  });

  it('draws the charts at the granularity picked, and records it in the address', async () => {
    render(<OpenInfraContent />);
    await loaded();
    const picker = screen.getByLabelText('Granularity');
    expect(picker).toHaveValue('auto');
    // Over 2 hours every spacing offered is anyone's, down to five seconds.
    expect(within(picker).getByRole('option', { name: '5s' })).toBeEnabled();

    fireEvent.change(picker, { target: { value: '5' } });
    await waitFor(() => expect(api.getOpenInfraHistory).toHaveBeenLastCalledWith(2, { grain: 5 }));
    expect(window.location.search).toBe('?grain=5');
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();

    fireEvent.change(picker, { target: { value: 'auto' } });
    await waitFor(() => expect(api.getOpenInfraHistory).toHaveBeenLastCalledWith(2));
    expect(window.location.search).toBe('');
  });

  it('asks for the password before five-second points over more than 10 hours', async () => {
    window.history.replaceState(null, '', '/openinfra?hours=24');
    render(<OpenInfraContent />);
    await loaded();
    const picker = screen.getByLabelText('Granularity');
    expect(within(picker).getByRole('option', { name: '5s · password' })).toBeEnabled();
    expect(within(picker).getByRole('option', { name: '5m' })).toBeEnabled();

    fireEvent.change(picker, { target: { value: '5' } });
    const dialog = await screen.findByRole('dialog', { name: 'Password needed' });
    // Nothing is asked of the gateway until a password is given.
    expect(api.getOpenInfraHistory).toHaveBeenLastCalledWith(24);

    // A wrong one is refused: the charts keep the range's own points, and it asks again.
    api.getOpenInfraHistory.mockImplementation(async (_hours: number, chosen?: HistoryGrain) =>
      chosen && chosen.password !== 'right' ? { status: 'password' } : ok(history()),
    );
    fireEvent.change(within(dialog).getByLabelText('Password'), { target: { value: 'wrong' } });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Show' }));
    expect(await screen.findByText('That password is not right.')).toBeInTheDocument();
    expect(api.getOpenInfraHistory).toHaveBeenCalledWith(24, { grain: 5, password: 'wrong' });
    expect(window.location.search).toBe('?hours=24');

    const again = screen.getByRole('dialog', { name: 'Password needed' });
    fireEvent.change(within(again).getByLabelText('Password'), { target: { value: 'right' } });
    fireEvent.click(within(again).getByRole('button', { name: 'Show' }));
    await waitFor(() =>
      expect(api.getOpenInfraHistory).toHaveBeenLastCalledWith(24, { grain: 5, password: 'right' }),
    );
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
    expect(window.location.search).toBe('?hours=24&grain=5');
    expect(picker).toHaveValue('5');
    // A history that large is refreshed every five minutes.
    expect(screen.getByText(/^Refreshed every 300 seconds/)).toBeInTheDocument();
  });

  // Chrome evicts a page from its back-forward cache when a BroadcastChannel
  // message reaches it there, and every page that runs the analytics counter
  // holds this channel open (src/components/analytics/PublicAnalytics.tsx). So
  // one the tab showed earlier is loaded afresh, not shown again with the
  // password in the tab. The message carries nothing.
  it('tells the pages that run the analytics counter when it keeps the password', async () => {
    const counted = new BroadcastChannel('hybridinference:tab-credentials');
    onTestFinished(() => counted.close());
    const heard = new Promise<unknown>((resolve) => {
      counted.addEventListener('message', (event) => resolve(event.data), { once: true });
    });

    savePassword('right');

    expect(window.sessionStorage.getItem('openinfra.history_password')).toBe('right');
    await expect(heard).resolves.toBeNull();
  });

  it('drops a granularity too fine for the range picked', async () => {
    window.history.replaceState(null, '', '/openinfra?grain=5');
    render(<OpenInfraContent />);
    await loaded();
    expect(api.getOpenInfraHistory).toHaveBeenLastCalledWith(2, { grain: 5 });

    fireEvent.click(screen.getByRole('button', { name: '7d' }));
    await waitFor(() => expect(api.getOpenInfraHistory).toHaveBeenLastCalledWith(168));
    expect(window.location.search).toBe('?hours=168');
    const picker = screen.getByLabelText('Granularity');
    expect(picker).toHaveValue('auto');
    expect(within(picker).getByRole('option', { name: '5s' })).toBeDisabled();
  });

  it('offers only the 20-minute and hourly spacings over more than a day', async () => {
    window.history.replaceState(null, '', '/openinfra?grain=300');
    render(<OpenInfraContent />);
    await loaded();
    expect(api.getOpenInfraHistory).toHaveBeenLastCalledWith(2, { grain: 300 });

    // The gateway draws a longer range from its 20-minute and hourly averages alone.
    fireEvent.click(screen.getByRole('button', { name: '7d' }));
    await waitFor(() => expect(api.getOpenInfraHistory).toHaveBeenLastCalledWith(168));
    expect(window.location.search).toBe('?hours=168');
    const picker = screen.getByLabelText('Granularity');
    expect(picker).toHaveValue('auto');
    expect(within(picker).getByRole('option', { name: '1m' })).toBeDisabled();
    expect(within(picker).getByRole('option', { name: '5m' })).toBeDisabled();
    expect(within(picker).getByRole('option', { name: '20m' })).toBeEnabled();
    expect(within(picker).getByRole('option', { name: '1h' })).toBeEnabled();
  });

  it('drops one-second points once the session loads as anyone but an administrator', async () => {
    window.history.replaceState(null, '', '/openinfra?grain=1');
    auth.state = { isAuthenticated: false, user: null, loading: true };
    const { rerender } = render(<OpenInfraContent />);
    await act(async () => {});
    expect(api.getOpenInfraHistory).not.toHaveBeenCalled();

    auth.state = { isAuthenticated: true, user: { is_admin: false }, loading: false };
    rerender(<OpenInfraContent />);
    await loaded();
    await waitFor(() => expect(window.location.search).toBe(''));
    expect(api.getOpenInfraHistory).toHaveBeenCalledTimes(1);
    expect(api.getOpenInfraHistory).toHaveBeenLastCalledWith(2);
  });

  it('says so when an administrator’s session no longer reads one-second points', async () => {
    window.history.replaceState(null, '', '/openinfra?grain=1');
    auth.state = { isAuthenticated: true, user: { is_admin: true }, loading: false };
    api.getOpenInfraHistory.mockImplementation(async (_hours: number, chosen?: HistoryGrain) =>
      chosen ? { status: 'admin' } : ok(history()),
    );
    render(<OpenInfraContent />);
    await loaded();

    expect(
      await screen.findByText(/^That granularity is shown to administrators only/),
    ).toBeInTheDocument();
    expect(api.getOpenInfraHistory).toHaveBeenCalledWith(2, { grain: 1, admin: true });
    // The charts go back to the range's own spacing, and the refreshes stop asking.
    await waitFor(() => expect(api.getOpenInfraHistory).toHaveBeenLastCalledWith(2));
    expect(window.location.search).toBe('');
  });

  it('reads a chosen granularity once it knows whether the reader is an administrator', async () => {
    window.history.replaceState(null, '', '/openinfra?grain=1');
    auth.state = { isAuthenticated: false, user: null, loading: true };
    const { rerender } = render(<OpenInfraContent />);
    await act(async () => {});
    expect(api.getOpenInfraHistory).not.toHaveBeenCalled();

    auth.state = { isAuthenticated: true, user: { is_admin: true }, loading: false };
    rerender(<OpenInfraContent />);
    await loaded();
    expect(api.getOpenInfraHistory).toHaveBeenCalledTimes(1);
    expect(api.getOpenInfraHistory).toHaveBeenLastCalledWith(2, { grain: 1, admin: true });
    expect(window.location.search).toBe('?grain=1');
  });

  it('says so when the deployment serves no history that fine', async () => {
    window.history.replaceState(null, '', '/openinfra?hours=24&grain=5');
    window.sessionStorage.setItem('openinfra.history_password', 'kept');
    api.getOpenInfraHistory.mockImplementation(async (_hours: number, chosen?: HistoryGrain) =>
      chosen ? { status: 'locked' } : ok(history()),
    );
    render(<OpenInfraContent />);
    await loaded();

    expect(await screen.findByText(/^This site serves no history that fine/)).toBeInTheDocument();
    expect(api.getOpenInfraHistory).toHaveBeenCalledWith(24, { grain: 5, password: 'kept' });
    await waitFor(() => expect(api.getOpenInfraHistory).toHaveBeenLastCalledWith(24));
    expect(window.location.search).toBe('?hours=24');
  });

  it('says so when the deployment does not publish the page', async () => {
    api.getOpenInfraDashboard.mockResolvedValue({ status: 'unavailable' });
    render(<OpenInfraContent />);
    expect(await screen.findByText(/not published for this site/)).toBeInTheDocument();
    expect(screen.queryByRole('heading', { name: 'Served' })).not.toBeInTheDocument();
  });

  it('reports a failed load without breaking the page', async () => {
    api.getOpenInfraDashboard.mockResolvedValue({ status: 'error' });
    render(<OpenInfraContent />);
    expect(await screen.findByText(/could not be loaded/)).toBeInTheDocument();
  });

  it('keeps the snapshot when only the history fails', async () => {
    api.getOpenInfraHistory.mockResolvedValue({ status: 'error' });
    render(<OpenInfraContent />);
    await loaded();
    expect(screen.getByRole('status')).toHaveTextContent('The charts could not be refreshed');
    // The tiles fall back to the snapshot.
    expect(screen.getAllByText(/^live/).length).toBeGreaterThan(0);
  });

  it('keeps what it shows when a refresh fails, and says it is stale', async () => {
    render(<OpenInfraContent />);
    await loaded();
    api.getOpenInfraDashboard.mockResolvedValue({ status: 'error' });

    fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
    expect(await screen.findByRole('status')).toHaveTextContent(
      'The latest numbers could not be loaded',
    );
    expect(screen.getByRole('heading', { name: 'Served' })).toBeInTheDocument();
  });

  it('refreshes the last 15 minutes every 5 seconds', async () => {
    window.history.replaceState(null, '', '/openinfra?hours=0.25');
    vi.useFakeTimers({ shouldAdvanceTime: true });
    render(<OpenInfraContent />);
    await loaded();
    expect(api.getOpenInfraHistory).toHaveBeenLastCalledWith(0.25);
    expect(screen.getByRole('button', { name: '15m' })).toHaveAttribute('aria-pressed', 'true');
    expect(screen.getByText(/^Refreshed every 5 seconds/)).toBeInTheDocument();
    expect(screen.getAllByText(/^15m avg/).length).toBeGreaterThan(0);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(5_000);
    });
    expect(api.getOpenInfraDashboard).toHaveBeenCalledTimes(2);
    expect(api.getOpenInfraHistory).toHaveBeenLastCalledWith(0.25);
  });

  it('shows answers slower than the refresh interval, and asks once at a time', async () => {
    window.history.replaceState(null, '', '/openinfra?hours=0.25');
    vi.useFakeTimers();
    api.getOpenInfraDashboard.mockImplementation(
      () => new Promise((resolve) => setTimeout(() => resolve(ok(dashboard())), 6_000)),
    );
    render(<OpenInfraContent />);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(5_000);
    });
    expect(api.getOpenInfraDashboard).toHaveBeenCalledTimes(1);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1_000);
    });
    expect(screen.getByRole('heading', { name: 'Served' })).toBeInTheDocument();
    // The next refresh is not held back.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(4_000);
    });
    expect(api.getOpenInfraDashboard).toHaveBeenCalledTimes(2);
  });

  it('labels the averages with the range they were read over', async () => {
    render(<OpenInfraContent />);
    await loaded();
    api.getOpenInfraHistory.mockResolvedValue({ status: 'error' });
    fireEvent.click(screen.getByRole('button', { name: '7d' }));
    expect(await screen.findByRole('status')).toHaveTextContent('show the last history loaded');
    expect(screen.queryByText(/7d avg/)).not.toBeInTheDocument();
    expect(screen.getAllByText(/^2h avg/).length).toBeGreaterThan(0);
  });

  it('writes the context memory as unknown, not empty, when no engine reports it', async () => {
    const data = dashboard();
    data.sglang = data.sglang.map((s) => ({ ...s, token_usage: null }));
    api.getOpenInfraDashboard.mockResolvedValue(ok(data));
    const hist = history();
    hist.sglang = hist.sglang.map((r) => ({ ...r, token_usage: null }));
    api.getOpenInfraHistory.mockResolvedValue(ok(hist));
    render(<OpenInfraContent />);
    await loaded();
    const tile = screen.getAllByText('Context memory')[0].parentElement!;
    expect(tile).toHaveTextContent('—');
    expect(tile).not.toHaveTextContent('0%');
  });

  it('opens a chart larger, saves its CSV, and closes on Escape', async () => {
    render(<OpenInfraContent />);
    await loaded();

    fireEvent.click(screen.getByRole('button', { name: 'CSV: GPU SM' }));
    expect(saved).toEqual([
      { name: expect.stringMatching(/^gpu-sm-chat-model-.+\.csv$/), mime: 'text/csv' },
    ]);

    fireEvent.click(screen.getByRole('button', { name: 'Zoom: GPU SM' }));
    const dialog = screen.getByRole('dialog', { name: 'GPU SM' });
    expect(within(dialog).getByText(/streaming multiprocessor/)).toBeInTheDocument();
    expect(within(dialog).getByRole('button', { name: 'Reset' })).toHaveFocus();
    fireEvent.keyDown(window, { key: 'Escape' });
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  });

  it('leaves a plain wheel to the page, and zooms a chart with Ctrl or ⌘ held', async () => {
    render(<OpenInfraContent />);
    await loaded();
    const canvas = screen.getByRole('img', { name: 'GPU SM (%)' });
    const wheel = (init: WheelEventInit) => {
      const event = new WheelEvent('wheel', { deltaY: -100, cancelable: true, ...init });
      canvas.dispatchEvent(event);
      return event.defaultPrevented;
    };
    expect(wheel({})).toBe(false);
    expect(wheel({ ctrlKey: true })).toBe(true);
    expect(wheel({ metaKey: true })).toBe(true);

    // The large view zooms on a plain wheel.
    fireEvent.click(screen.getByRole('button', { name: 'Zoom: GPU SM' }));
    const large = within(screen.getByRole('dialog')).getByRole('img', { name: 'GPU SM (%)' });
    const event = new WheelEvent('wheel', { deltaY: -100, cancelable: true });
    large.dispatchEvent(event);
    expect(event.defaultPrevented).toBe(true);
  });

  it('offers the export to administrators only', async () => {
    render(<OpenInfraContent />);
    await loaded();
    expect(screen.queryByRole('button', { name: 'Export' })).not.toBeInTheDocument();
    cleanup();

    auth.state = { isAuthenticated: true, user: { is_admin: true } };
    api.exportOpenInfra.mockResolvedValue({
      filename: 'openinfra-export-7d.json',
      blob: new Blob(['{}']),
    });
    render(<OpenInfraContent />);
    await loaded();

    fireEvent.click(screen.getByRole('button', { name: 'Export' }));
    const dialog = screen.getByRole('dialog', { name: 'Export data' });
    fireEvent.change(within(dialog).getByLabelText('Days'), { target: { value: '7' } });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Download JSON' }));

    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
    expect(api.exportOpenInfra).toHaveBeenCalledWith(7, null);
    expect(saved).toEqual([{ name: 'openinfra-export-7d.json', mime: 'application/json' }]);
  });

  it('exports at the granularity the charts are drawn at', async () => {
    window.history.replaceState(null, '', '/openinfra?grain=60');
    auth.state = { isAuthenticated: true, user: { is_admin: true } };
    api.exportOpenInfra.mockResolvedValue({ filename: 'x.json', blob: new Blob(['{}']) });
    render(<OpenInfraContent />);
    await loaded();

    fireEvent.click(screen.getByRole('button', { name: 'Export' }));
    const dialog = screen.getByRole('dialog', { name: 'Export data' });
    expect(within(dialog).getByLabelText('Granularity')).toHaveValue('60');
    expect(within(dialog).getByLabelText('Days')).toHaveValue('30');

    // Ten-second points fit 7 days, not 30: the days shorten and the longer ones are disabled.
    fireEvent.change(within(dialog).getByLabelText('Granularity'), { target: { value: '10' } });
    expect(within(dialog).getByLabelText('Days')).toHaveValue('7');
    expect(within(dialog).getByRole('option', { name: '30' })).toBeDisabled();
    fireEvent.click(within(dialog).getByRole('button', { name: 'Download JSON' }));

    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
    expect(api.exportOpenInfra).toHaveBeenCalledWith(7, 10);
  });

  it('shows a refused export in the dialog', async () => {
    auth.state = { isAuthenticated: true, user: { is_admin: true } };
    api.exportOpenInfra.mockRejectedValue(new Error('Admin access required.'));
    render(<OpenInfraContent />);
    await loaded();

    fireEvent.click(screen.getByRole('button', { name: 'Export' }));
    fireEvent.click(screen.getByRole('button', { name: 'Download JSON' }));

    expect(await screen.findByRole('alert')).toHaveTextContent('Admin access required.');
    expect(screen.getByRole('dialog', { name: 'Export data' })).toBeInTheDocument();
    expect(api.exportOpenInfra).toHaveBeenCalledWith(30, null);
  });
});

// A document that runs the analytics counter reloads when it moves here (see
// src/components/analytics/PublicAnalytics.tsx), but until the new document
// arrives it still draws this page, and the counter in it could read what is
// typed into it or kept for the tab.
describe('OpenInfraPage, in a document that runs the analytics counter', () => {
  let Content: typeof OpenInfraContent;
  let grainControl: typeof import('./GrainControl');

  beforeEach(async () => {
    // Whether a document is kept signed out is module state: fresh modules are
    // a fresh document.
    vi.resetModules();
    const client = await import('@/lib/api/client');
    ({ OpenInfraContent: Content } = await import('./OpenInfraContent'));
    grainControl = await import('./GrainControl');
    client.keepDocumentSignedOut();
  });

  it('never asks for the password for a granularity that needs one', async () => {
    window.history.replaceState(null, '', '/openinfra?hours=24');
    render(<Content />);
    await loaded();

    fireEvent.change(screen.getByLabelText('Granularity'), { target: { value: '5' } });

    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 20));
    });
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(screen.queryByLabelText('Password')).not.toBeInTheDocument();
    expect(api.getOpenInfraHistory).toHaveBeenLastCalledWith(24);
  });

  it('never sends a password kept for the tab, nor asks for one when refused', async () => {
    // Kept by a page shown since: this one comes back from the browser's cache.
    window.sessionStorage.setItem('openinfra.history_password', 'kept');
    window.history.replaceState(null, '', '/openinfra?hours=24&grain=5');
    api.getOpenInfraHistory.mockImplementation(async (_hours: number, chosen?: HistoryGrain) =>
      chosen && !chosen.password ? { status: 'password' } : ok(history()),
    );
    render(<Content />);
    await loaded();

    await waitFor(() => expect(api.getOpenInfraHistory).toHaveBeenLastCalledWith(24));
    expect(api.getOpenInfraHistory).toHaveBeenCalledWith(24, { grain: 5 });
    for (const [, chosen] of api.getOpenInfraHistory.mock.calls) {
      expect(chosen?.password).toBeUndefined();
    }
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  });

  it('neither reads nor keeps a password for the tab', () => {
    window.sessionStorage.setItem('openinfra.history_password', 'kept');
    expect(grainControl.savedPassword()).toBe('');

    window.sessionStorage.clear();
    grainControl.savePassword('typed');
    expect(window.sessionStorage.getItem('openinfra.history_password')).toBeNull();
  });
});

describe('OpenInfraPage, the request shape', () => {
  const open = () =>
    fireEvent.click(
      screen.getByRole('button', {
        name: 'More engine charts, every figure and request shape',
      }),
    );

  it('leaves a token count no request gave as unknown, not zero', async () => {
    window.history.replaceState(null, '', '/openinfra#code-model');
    render(<OpenInfraContent />);
    await loaded();
    open();
    const [shape] = screen.getAllByRole('table');
    const cells = within(within(shape).getAllByRole('row')[2])
      .getAllByRole('cell')
      .map((td) => td.textContent);
    expect(cells.slice(1, 5)).toEqual(['20.4K', '18K', '3.1K', '46K']);
    expect(cells.slice(5, 9)).toEqual(['—', '—', '—', '—']);
    expect(cells.slice(9)).toEqual(['790', '520', '60', '2.1K']);
  });
});

describe('OpenInfraPage, the route', () => {
  afterEach(() => {
    site.openinfraUrl = '';
    redirect.mockClear();
  });

  it("serves this deployment's own page when no other is named", async () => {
    render(await OpenInfraPage());
    expect(await loaded()).toBeInTheDocument();
    expect(redirect).not.toHaveBeenCalled();
  });

  it("redirects to another deployment's page when one is named", async () => {
    site.openinfraUrl = 'https://prod.example.test/openinfra';
    await expect(OpenInfraPage()).rejects.toThrow('NEXT_REDIRECT');
    expect(redirect).toHaveBeenCalledWith('https://prod.example.test/openinfra');
    expect(api.getOpenInfraDashboard).not.toHaveBeenCalled();
  });
});

describe('OpenInfraPage, for a reader who chose Chinese', () => {
  it('writes every section, label and description in Chinese', async () => {
    render(
      <LocaleProvider locale="zh-CN" catalog={zhCN as Catalog} moduleLocale="">
        <OpenInfraContent />
      </LocaleProvider>,
    );
    expect(await screen.findByRole('heading', { name: '服务量' })).toBeInTheDocument();
    for (const heading of ['模型', '速度与负载', 'GPU', '主机']) {
      expect(screen.getByRole('heading', { level: 2, name: heading })).toBeInTheDocument();
    }
    fireEvent.click(screen.getByRole('button', { name: '放大：TTFT' }));

    // No sentence escaped translation: runs of three or more English words
    // with no Chinese in them. Names and units are shorter than that.
    const english: string[] = [];
    const walk = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
    while (walk.nextNode()) {
      const text = walk.currentNode.textContent?.trim() ?? '';
      if (/[A-Za-z]{3,}(\s+[A-Za-z]{2,}){2,}/.test(text) && !/[一-鿿]/.test(text)) {
        english.push(text);
      }
    }
    expect(english).toEqual([]);
  });
});

describe('OpenInfraPage metadata', () => {
  it('names the site as the deployment configures it, not as the image was built', async () => {
    const meta = await generateMetadata();
    expect(meta.title).toBe('OpenInfra | Runtime Example');
    expect(meta.description).toBe(
      'Live GPU, host and inference-engine metrics from the servers behind Runtime Example.',
    );
  });
});
