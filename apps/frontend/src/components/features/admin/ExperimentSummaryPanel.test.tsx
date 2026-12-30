import '@testing-library/jest-dom/vitest';
import type { ReactNode } from 'react';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('recharts', () => ({
  Bar: () => null,
  CartesianGrid: () => null,
  ComposedChart: ({ children }: { children?: ReactNode }) => <div>{children}</div>,
  Legend: () => null,
  Line: () => null,
  LineChart: ({ children }: { children?: ReactNode }) => <div>{children}</div>,
  ResponsiveContainer: ({ children }: { children?: ReactNode }) => <div>{children}</div>,
  Tooltip: () => null,
  XAxis: () => null,
  YAxis: () => null,
}));

vi.mock('@/lib/api/admin', () => ({
  getExperimentSummary: vi.fn(),
}));

import { getExperimentSummary, type ExperimentSummary } from '@/lib/api/admin';
import { APIError } from '@/lib/utils/errors';
import { makeSummary } from '@/test-utils/experiments';

import { ExperimentSummaryPanel, chartBuckets, trendPoints } from './ExperimentSummaryPanel';

function tile(label: string): HTMLElement {
  const name = screen.getByText(label, { selector: 'p' });
  return name.parentElement as HTMLElement;
}

describe('ExperimentSummaryPanel', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(getExperimentSummary).mockResolvedValue(makeSummary());
  });

  afterEach(() => {
    cleanup();
  });

  it('shows what was sampled, the outcomes of both arms and their success rates', async () => {
    render(<ExperimentSummaryPanel experimentId="glm-candidate" hours={24} />);

    await screen.findByRole('table', { name: 'Outcomes of both arms' });
    expect(within(tile('Samples')).getByText('100')).toBeInTheDocument();
    expect(within(tile('Shadows')).getByText('92')).toBeInTheDocument();
    expect(within(tile('Declined')).getByText('6')).toBeInTheDocument();

    const outcomes = screen.getByRole('table', { name: 'Outcomes of both arms' });
    const succeeded = within(outcomes).getByRole('row', { name: /User's request succeeded/ });
    expect(
      within(succeeded)
        .getAllByRole('cell')
        .map((cell) => cell.textContent),
    ).toEqual(['80', '7']);
    expect(screen.getByText(/3 aborted/)).toBeInTheDocument();

    expect(screen.getByText('96.7%')).toBeInTheDocument();
    expect(screen.getByText('91.1%')).toBeInTheDocument();
    expect(screen.getByText('-5.6 pp')).toBeInTheDocument();
    expect(screen.getByText(/95% CI -10.0 pp to -1.1 pp/)).toBeInTheDocument();
    expect(screen.getByText(/20 of 80/)).toBeInTheDocument();
  });

  it('compares each measurement arm against arm, with the paired difference and its interval', async () => {
    render(<ExperimentSummaryPanel experimentId="glm-candidate" hours={24} />);

    const table = await screen.findByRole('table', { name: 'Measurements by arm' });
    const latency = within(table).getByRole('row', { name: /^Latency/ });
    expect(
      within(latency)
        .getAllByRole('cell')
        .map((cell) => cell.textContent),
    ).toEqual([
      '1,200 ms',
      '1,500 ms',
      '2,400 ms / 3,600 ms',
      '3,000 ms / 4,500 ms',
      '+310 ms',
      '+250 ms to +370 ms',
      '80',
    ]);
    const throughput = within(table).getByRole('row', { name: /^Throughput/ });
    expect(
      within(throughput)
        .getAllByRole('cell')
        .map((cell) => cell.textContent),
    ).toEqual([
      '120 tok/s',
      '90.0 tok/s',
      '240 tok/s / 360 tok/s',
      '180 tok/s / 270 tok/s',
      '−30.3 tok/s',
      '−41.0 tok/s to −19.5 tok/s',
      '25',
    ]);
    // A measurement the gateway did not send has no row.
    expect(within(table).queryByRole('row', { name: /^Cost/ })).not.toBeInTheDocument();
  });

  it('names the declines and how the shadows ended, keeping a code it does not know', async () => {
    render(<ExperimentSummaryPanel experimentId="glm-candidate" hours={24} />);

    await screen.findByText("Experiment's in-flight cap");
    expect(screen.getByText('brand_new_reason')).toBeInTheDocument();
    expect(screen.getByText('Error · http_503')).toBeInTheDocument();
  });

  it('says which setting the global cap is, and nothing beside the other reasons', async () => {
    vi.mocked(getExperimentSummary).mockResolvedValue(
      makeSummary({
        declines: [
          { reason: 'global_cap', count: 4 },
          { reason: 'experiment_cap', count: 2 },
        ],
      }),
    );
    render(<ExperimentSummaryPanel experimentId="glm-candidate" hours={24} />);

    const row = (await screen.findByText('Global in-flight cap')).closest('li')!;
    expect(row).toHaveTextContent('under All experiments: "Shadows at once, per process"');
    expect(screen.getByText("Experiment's in-flight cap").closest('li')).toHaveTextContent(
      /^Experiment's in-flight cap2$/,
    );
  });

  it('breaks the samples down by the dimension chosen, the API first', async () => {
    render(<ExperimentSummaryPanel experimentId="glm-candidate" hours={24} />);

    const byApi = await screen.findByRole('table', { name: 'Samples by API' });
    expect(within(byApi).getByText('chat')).toBeInTheDocument();
    expect(within(byApi).getByText('responses')).toBeInTheDocument();
    expect(within(byApi).getByText('−31.5 tok/s')).toBeInTheDocument();

    const dimensions = screen.getByRole('group', { name: 'Break down by' });
    fireEvent.click(within(dimensions).getByRole('button', { name: 'Stream mode' }));
    const byStream = screen.getByRole('table', { name: 'Samples by Stream mode' });
    expect(within(byStream).getByText('true')).toBeInTheDocument();

    fireEvent.click(within(dimensions).getByRole('button', { name: "User's endpoint" }));
    expect(
      within(screen.getByRole('table', { name: "Samples by User's endpoint" })).getByText(
        'glm-4.7:zai-api',
      ),
    ).toBeInTheDocument();

    fireEvent.click(within(dimensions).getByRole('button', { name: "Shadow's endpoint" }));
    expect(screen.getByText('Nothing to break down in this window.')).toBeInTheDocument();
  });

  it('asks the gateway for a fresh summary on Refresh', async () => {
    render(<ExperimentSummaryPanel experimentId="glm-candidate" hours={24} />);
    await screen.findByRole('table', { name: 'Outcomes of both arms' });

    fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));

    await waitFor(() =>
      expect(getExperimentSummary).toHaveBeenLastCalledWith('glm-candidate', {
        hours: 24,
        version: null,
        refresh: true,
      }),
    );
  });

  it('counts only the version chosen, and says which versions the window holds', async () => {
    const heard = vi.fn();
    vi.mocked(getExperimentSummary).mockResolvedValue(makeSummary({ version: 3 }));
    render(
      <ExperimentSummaryPanel
        experimentId="glm-candidate"
        hours={24}
        version={3}
        onSummary={heard}
      />,
    );

    await screen.findByRole('table', { name: 'Outcomes of both arms' });
    expect(getExperimentSummary).toHaveBeenCalledWith('glm-candidate', {
      hours: 24,
      version: 3,
      refresh: false,
    });
    expect(heard).toHaveBeenCalledWith(expect.objectContaining({ version: 3 }));
  });

  it("shows the gateway's reason when the summary fails, and retries", async () => {
    vi.mocked(getExperimentSummary).mockRejectedValueOnce(
      new APIError('UNKNOWN_ERROR', 'The summary took too long; try a shorter window', 503),
    );
    render(<ExperimentSummaryPanel experimentId="glm-candidate" hours={720} />);

    expect(
      await screen.findByText(
        'Could not load the comparison: The summary took too long; try a shorter window',
      ),
    ).toBeInTheDocument();
    vi.mocked(getExperimentSummary).mockResolvedValueOnce(makeSummary({ hours: 720 }));
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));

    expect(await screen.findByRole('table', { name: 'Outcomes of both arms' })).toBeInTheDocument();
  });

  it('says when the window holds no samples yet', async () => {
    vi.mocked(getExperimentSummary).mockResolvedValue(
      makeSummary({
        counts: { sampled: 0, declined: 0, copied: 0, primary_missing: 0, shadow_missing: 0 },
      }),
    );
    render(<ExperimentSummaryPanel experimentId="glm-candidate" hours={24} />);

    expect(await screen.findByText('No samples in this window yet.')).toBeInTheDocument();
  });

  it('never shows a late answer for a window no longer chosen', async () => {
    let answerDay: (summary: ExperimentSummary) => void = () => undefined;
    vi.mocked(getExperimentSummary)
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            answerDay = resolve;
          }),
      )
      .mockResolvedValueOnce(
        makeSummary({
          hours: 168,
          counts: { sampled: 7, declined: 0, copied: 7, primary_missing: 0, shadow_missing: 0 },
        }),
      );
    const { rerender } = render(<ExperimentSummaryPanel experimentId="glm-candidate" hours={24} />);
    rerender(<ExperimentSummaryPanel experimentId="glm-candidate" hours={168} />);

    await waitFor(() => expect(within(tile('Samples')).getByText('7')).toBeInTheDocument());
    answerDay(makeSummary());

    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(within(tile('Samples')).getByText('7')).toBeInTheDocument();
  });
});

describe("the trend charts' rows", () => {
  const starts = (buckets: { start: string }[]) => buckets.map((b) => Date.parse(b.start));
  const hour = 3_600_000;

  it('fills the quiet buckets of the window, on the grid the summary counts on', () => {
    const counted = makeSummary().buckets[0];
    const filled = chartBuckets({
      since: '2026-12-04T06:02:25Z',
      until: '2026-12-05T13:20:00Z',
      bucket_seconds: 21_600,
      buckets: [
        { ...counted, start: '2026-12-04T06:00:00Z' },
        { ...counted, start: '2026-12-05T12:00:00Z', samples: 7 },
      ],
    });

    const first = Date.parse('2026-12-04T06:00:00Z');
    expect(starts(filled)).toEqual([0, 1, 2, 3, 4, 5].map((n) => first + n * 6 * hour));
    expect(filled[0].samples).toBe(100);
    expect(filled[5].samples).toBe(7);
    expect(filled[2]).toMatchObject({ samples: 0, declined: 0, shadow_latency_p50: null });
  });

  it('adds no bucket for a window that ends where one begins', () => {
    const filled = chartBuckets(makeSummary({ buckets: [] }));

    expect(filled).toHaveLength(24);
    expect(Date.parse(filled[23].start)).toBe(Date.parse('2026-12-05T11:00:00Z'));
  });

  it('draws buckets off the grid as they came', () => {
    const offGrid = { ...makeSummary().buckets[0], start: '2026-12-05T11:30:00Z' };

    expect(chartBuckets(makeSummary({ buckets: [offGrid] }))).toEqual([offGrid]);
  });

  it("splits each bucket's samples by the shadow's outcome, the user's failures apart", () => {
    const points = trendPoints(makeSummary());
    const counted = points[points.length - 1];

    expect(counted).toMatchObject({
      shadow_ok: 82,
      shadow_failed: 8,
      shadow_other: 4,
      declined: 6,
      primary_failed: 3,
      primary_tps: 120,
      shadow_tps: 90,
    });
    expect(
      counted.shadow_ok + counted.shadow_failed + counted.shadow_other + counted.declined,
    ).toBe(100);
    expect(points[0]).toMatchObject({ shadow_ok: 0, primary_failed: null, primary_latency: null });
  });
});
