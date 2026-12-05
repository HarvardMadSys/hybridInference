// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('@/lib/api/admin', () => ({
  getTrafficMirrorPair: vi.fn(),
  listTrafficMirrorPairs: vi.fn(),
}));

import { getTrafficMirrorPair, listTrafficMirrorPairs } from '@/lib/api/admin';
import { chooseOption } from '@/test-utils/select';
import { mirrorSample } from '@/test-utils/trafficMirrors';

import {
  PAIRS_PAGE_SIZE,
  TrafficMirrorPairsPanel,
  copyOutcome,
  primaryOutcome,
} from './TrafficMirrorPairsPanel';

const answered = mirrorSample();
const declined = mirrorSample({
  id: 2,
  primary_request_id: 'req_declined',
  mirror_request_id: null,
  decline_reason: 'test_cap',
  mirror: {
    ...answered.mirror,
    status: null,
    endpoint_id: null,
    latency_ms: null,
    ttft_ms: null,
    status_code: null,
  },
  answers_identical: null,
});
const timedOut = mirrorSample({
  id: 3,
  primary_request_id: 'req_timeout',
  mirror: { ...answered.mirror, status: 'timeout', status_code: null, latency_ms: 300_000 },
  answers_identical: null,
});

function page(samples = [answered, declined, timedOut], nextCursor: string | null = null) {
  return { test_id: 'glm-candidate', samples, next_cursor: nextCursor };
}

function rows(): HTMLElement[] {
  return within(screen.getByRole('table', { name: 'Samples' }))
    .getAllByRole('row')
    .slice(1);
}

describe('TrafficMirrorPairsPanel', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(listTrafficMirrorPairs).mockResolvedValue(page());
  });

  afterEach(() => {
    cleanup();
  });

  it('lists each sample with both arms side by side', async () => {
    render(<TrafficMirrorPairsPanel testId="glm-candidate" hours={24} />);

    await screen.findByRole('table', { name: 'Samples' });
    expect(listTrafficMirrorPairs).toHaveBeenCalledWith('glm-candidate', {
      outcome: 'all',
      limit: PAIRS_PAGE_SIZE,
      cursor: null,
      hours: 24,
    });
    const [first, second, third] = rows();
    expect(within(first).getByText('OK 200')).toBeInTheDocument();
    expect(within(first).getByText('OK')).toBeInTheDocument();
    expect(within(first).getByText('Differs')).toBeInTheDocument();
    expect(within(first).getByText('1,500 ms · first token 420 ms')).toBeInTheDocument();
    expect(within(second).getByText("Declined: Test's in-flight cap")).toBeInTheDocument();
    expect(within(third).getByText('Timeout')).toBeInTheDocument();
    expect(within(third).getByText('300.0 s · first token 420 ms')).toBeInTheDocument();
  });

  it('narrows the list to one outcome, starting it again', async () => {
    render(<TrafficMirrorPairsPanel testId="glm-candidate" hours={24} />);
    await screen.findByRole('table', { name: 'Samples' });
    vi.mocked(listTrafficMirrorPairs).mockResolvedValue(page([timedOut]));

    chooseOption('Show samples', 'Copy failed');

    await waitFor(() =>
      expect(listTrafficMirrorPairs).toHaveBeenLastCalledWith('glm-candidate', {
        outcome: 'mirror_failed',
        limit: PAIRS_PAGE_SIZE,
        cursor: null,
        hours: 24,
      }),
    );
    await waitFor(() => expect(rows()).toHaveLength(1));
  });

  it('says when no sample matches the filter', async () => {
    render(<TrafficMirrorPairsPanel testId="glm-candidate" hours={24} />);
    await screen.findByRole('table', { name: 'Samples' });
    vi.mocked(listTrafficMirrorPairs).mockResolvedValue(page([]));

    chooseOption('Show samples', 'Answers differ');

    expect(
      await screen.findByText('No samples match “Answers differ” in this window.'),
    ).toBeInTheDocument();
  });

  it('loads the next page after the rows already shown', async () => {
    vi.mocked(listTrafficMirrorPairs)
      .mockResolvedValueOnce(page([answered], 'cursor-1'))
      .mockResolvedValueOnce(page([declined]));
    render(<TrafficMirrorPairsPanel testId="glm-candidate" hours={24} />);
    await screen.findByRole('table', { name: 'Samples' });

    fireEvent.click(screen.getByRole('button', { name: 'Load more' }));

    await waitFor(() => expect(rows()).toHaveLength(2));
    expect(vi.mocked(listTrafficMirrorPairs).mock.calls[1][1]).toMatchObject({
      cursor: 'cursor-1',
    });
    expect(screen.queryByRole('button', { name: 'Load more' })).not.toBeInTheDocument();
  });

  it('shows a sample in full, with the text the test kept', async () => {
    vi.mocked(getTrafficMirrorPair).mockResolvedValue({
      ...answered,
      has_text: true,
      text: {
        prompt: 'What is 2 + 2?',
        primary_response: 'It is 4.',
        mirror_response: 'Four.',
      },
    });
    render(<TrafficMirrorPairsPanel testId="glm-candidate" hours={24} />);
    await screen.findByRole('table', { name: 'Samples' });

    const details = within(rows()[0]).getByRole('button', { name: 'Details' });
    fireEvent.click(details);

    expect(await screen.findByText('What is 2 + 2?')).toBeInTheDocument();
    expect(getTrafficMirrorPair).toHaveBeenCalledWith('glm-candidate', 'req_primary_1');
    expect(screen.getByText('It is 4.')).toBeInTheDocument();
    expect(screen.getByText('Four.')).toBeInTheDocument();
    expect(details).toHaveAttribute('aria-expanded', 'true');

    fireEvent.click(details);
    expect(screen.queryByText('What is 2 + 2?')).not.toBeInTheDocument();
  });

  it('says why a sample has no text', async () => {
    vi.mocked(getTrafficMirrorPair).mockResolvedValue({ ...answered, text: null });
    render(<TrafficMirrorPairsPanel testId="glm-candidate" hours={24} />);
    await screen.findByRole('table', { name: 'Samples' });

    fireEvent.click(within(rows()[0]).getByRole('button', { name: 'Details' }));

    expect(await screen.findByText(/No text was kept for this sample/)).toBeInTheDocument();
  });
});

describe('arm outcomes', () => {
  it('reads the user arm as the summary counts it', () => {
    expect(primaryOutcome({ ...answered.primary, status_code: 200 })).toEqual({
      label: 'OK 200',
      tone: 'ok',
    });
    expect(primaryOutcome({ ...answered.primary, status_code: 499 }).label).toBe('Disconnected');
    expect(primaryOutcome({ ...answered.primary, status_code: 200, error: 'stream cut' })).toEqual({
      label: 'Error 200',
      tone: 'failed',
    });
    expect(primaryOutcome({ ...answered.primary, status_code: 503 }).label).toBe('Failed 503');
    expect(primaryOutcome({ ...answered.primary, status_code: null }).label).toBe('No result');
  });

  it('treats a copy that found no capacity as saying nothing about the target', () => {
    const withStatus = (status: string | null) =>
      copyOutcome({ ...answered, mirror: { ...answered.mirror, status } });
    expect(withStatus('ok').tone).toBe('ok');
    expect(withStatus('error').tone).toBe('failed');
    expect(withStatus('timeout').tone).toBe('failed');
    expect(withStatus('no_capacity')).toEqual({ label: 'No capacity', tone: 'neutral' });
    expect(withStatus('cancelled').tone).toBe('neutral');
    expect(withStatus(null).label).toBe('No result');
    expect(copyOutcome(declined)).toEqual({
      label: "Declined: Test's in-flight cap",
      tone: 'declined',
    });
  });
});
