// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('@/lib/api/admin', () => ({
  getExperimentSummary: vi.fn(),
}));

import { getExperimentSummary, type ExperimentSummary } from '@/lib/api/admin';
import { APIError } from '@/lib/utils/errors';
import { makeSummary } from '@/test-utils/experiments';

import { ExperimentSummaryPanel, chartBuckets } from './ExperimentSummaryPanel';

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

  it('names the declines and how the shadows ended, keeping a code it does not know', async () => {
    render(<ExperimentSummaryPanel experimentId="glm-candidate" hours={24} />);

    await screen.findByText("Experiment's in-flight cap");
    expect(screen.getByText('brand_new_reason')).toBeInTheDocument();
    expect(screen.getByText('Error · http_503')).toBeInTheDocument();
  });

  it('breaks the samples down by the dimension chosen, the API first', async () => {
    render(<ExperimentSummaryPanel experimentId="glm-candidate" hours={24} />);

    const byApi = await screen.findByRole('table', { name: 'Samples by API' });
    expect(within(byApi).getByText('chat')).toBeInTheDocument();
    expect(within(byApi).getByText('responses')).toBeInTheDocument();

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
  it('draws buckets off the grid as they came', () => {
    const offGrid = { ...makeSummary().buckets[0], start: '2026-12-05T11:30:00Z' };

    expect(chartBuckets(makeSummary({ buckets: [offGrid] }))).toEqual([offGrid]);
  });
});
