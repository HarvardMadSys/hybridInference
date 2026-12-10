// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('@/lib/api/admin', () => ({
  getExperimentPair: vi.fn(),
  listExperimentPairs: vi.fn(),
}));

import { getExperimentPair, listExperimentPairs } from '@/lib/api/admin';
import { chooseOption } from '@/test-utils/select';
import { makeSample } from '@/test-utils/experiments';

import {
  PAIRS_PAGE_SIZE,
  ExperimentPairsPanel,
  shadowOutcome,
  primaryOutcome,
} from './ExperimentPairsPanel';

const answered = makeSample();
const declined = makeSample({
  id: 2,
  shadow_request_id: 'shd_declined',
  primary_request_id: 'req_declined',
  decline_reason: 'experiment_cap',
  shadow: {
    ...answered.shadow,
    status: null,
    endpoint_id: null,
    latency_ms: null,
    ttft_ms: null,
    status_code: null,
  },
  answers_identical: null,
});
const timedOut = makeSample({
  id: 3,
  shadow_request_id: 'shd_timeout',
  primary_request_id: 'req_timeout',
  shadow: { ...answered.shadow, status: 'timeout', status_code: null, latency_ms: 300_000 },
  answers_identical: null,
});

function page(samples = [answered, declined, timedOut], nextCursor: string | null = null) {
  return { experiment_id: 'glm-candidate', samples, next_cursor: nextCursor };
}

function rows(): HTMLElement[] {
  return within(screen.getByRole('table', { name: 'Samples' }))
    .getAllByRole('row')
    .slice(1);
}

describe('ExperimentPairsPanel', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(listExperimentPairs).mockResolvedValue(page());
  });

  afterEach(() => {
    cleanup();
  });

  it('lists each sample with both arms side by side', async () => {
    render(<ExperimentPairsPanel experimentId="glm-candidate" hours={24} />);

    await screen.findByRole('table', { name: 'Samples' });
    expect(listExperimentPairs).toHaveBeenCalledWith('glm-candidate', {
      outcome: 'all',
      limit: PAIRS_PAGE_SIZE,
      cursor: null,
      hours: 24,
      version: null,
    });
    const [first, second, third] = rows();
    expect(within(first).getByText('OK 200')).toBeInTheDocument();
    expect(within(first).getByText('OK')).toBeInTheDocument();
    expect(within(first).getByText('Differs')).toBeInTheDocument();
    expect(within(first).getByText('1,500 ms · first token 420 ms')).toBeInTheDocument();
    expect(within(second).getByText("Declined: Experiment's in-flight cap")).toBeInTheDocument();
    expect(within(third).getByText('Timeout')).toBeInTheDocument();
    expect(within(third).getByText('300.0 s · first token 420 ms')).toBeInTheDocument();
  });

  it('narrows the list to one outcome, starting it again', async () => {
    render(<ExperimentPairsPanel experimentId="glm-candidate" hours={24} />);
    await screen.findByRole('table', { name: 'Samples' });
    vi.mocked(listExperimentPairs).mockResolvedValue(page([timedOut]));

    chooseOption('Show samples', 'Shadow failed');

    await waitFor(() =>
      expect(listExperimentPairs).toHaveBeenLastCalledWith('glm-candidate', {
        outcome: 'shadow_failed',
        limit: PAIRS_PAGE_SIZE,
        cursor: null,
        hours: 24,
        version: null,
      }),
    );
    await waitFor(() => expect(rows()).toHaveLength(1));
  });

  it('lists only the samples of the version chosen', async () => {
    render(<ExperimentPairsPanel experimentId="glm-candidate" hours={168} version={3} />);

    await screen.findByRole('table', { name: 'Samples' });
    expect(listExperimentPairs).toHaveBeenCalledWith('glm-candidate', {
      outcome: 'all',
      limit: PAIRS_PAGE_SIZE,
      cursor: null,
      hours: 168,
      version: 3,
    });
  });

  it("shows a dash for a user's request whose id is not known yet", async () => {
    vi.mocked(listExperimentPairs).mockResolvedValue(
      page([makeSample({ primary_request_id: null })]),
    );
    render(<ExperimentPairsPanel experimentId="glm-candidate" hours={24} />);

    await screen.findByRole('table', { name: 'Samples' });
    const [only] = rows();
    expect(
      within(only).getByTitle("User's request not recorded; shadow shd_0001"),
    ).toHaveTextContent('—');
  });

  it('says when no sample matches the filter', async () => {
    render(<ExperimentPairsPanel experimentId="glm-candidate" hours={24} />);
    await screen.findByRole('table', { name: 'Samples' });
    vi.mocked(listExperimentPairs).mockResolvedValue(page([]));

    chooseOption('Show samples', 'Answers differ');

    expect(
      await screen.findByText('No samples match “Answers differ” in this window.'),
    ).toBeInTheDocument();
  });

  it('loads the next page after the rows already shown', async () => {
    vi.mocked(listExperimentPairs)
      .mockResolvedValueOnce(page([answered], 'cursor-1'))
      .mockResolvedValueOnce(page([declined]));
    render(<ExperimentPairsPanel experimentId="glm-candidate" hours={24} />);
    await screen.findByRole('table', { name: 'Samples' });

    fireEvent.click(screen.getByRole('button', { name: 'Load more' }));

    await waitFor(() => expect(rows()).toHaveLength(2));
    expect(vi.mocked(listExperimentPairs).mock.calls[1][1]).toMatchObject({
      cursor: 'cursor-1',
    });
    expect(screen.queryByRole('button', { name: 'Load more' })).not.toBeInTheDocument();
  });

  it('shows a sample in full, with the text the experiment kept', async () => {
    vi.mocked(getExperimentPair).mockResolvedValue({
      ...answered,
      has_text: true,
      text: {
        prompt: 'What is 2 + 2?',
        primary_response: 'It is 4.',
        shadow_response: 'Four.',
      },
    });
    render(<ExperimentPairsPanel experimentId="glm-candidate" hours={24} />);
    await screen.findByRole('table', { name: 'Samples' });

    const details = within(rows()[0]).getByRole('button', { name: 'Details' });
    fireEvent.click(details);

    expect(await screen.findByText('What is 2 + 2?')).toBeInTheDocument();
    expect(getExperimentPair).toHaveBeenCalledWith('glm-candidate', 'shd_0001');
    expect(screen.getByText('shd_0001')).toBeInTheDocument();
    expect(screen.getByText('It is 4.')).toBeInTheDocument();
    expect(screen.getByText('Four.')).toBeInTheDocument();
    expect(details).toHaveAttribute('aria-expanded', 'true');

    fireEvent.click(details);
    expect(screen.queryByText('What is 2 + 2?')).not.toBeInTheDocument();
  });

  it('says why a sample has no text', async () => {
    vi.mocked(getExperimentPair).mockResolvedValue({ ...answered, text: null });
    render(<ExperimentPairsPanel experimentId="glm-candidate" hours={24} />);
    await screen.findByRole('table', { name: 'Samples' });

    fireEvent.click(within(rows()[0]).getByRole('button', { name: 'Details' }));

    expect(await screen.findByText(/No text was kept for this sample/)).toBeInTheDocument();
  });

  it("says a prompt experiment's kept prompt is the user's, not the shadow's", async () => {
    const changed = makeSample({ variant_kind: 'prompt' });
    vi.mocked(listExperimentPairs).mockResolvedValue(page([changed]));
    vi.mocked(getExperimentPair).mockResolvedValue({
      ...changed,
      has_text: true,
      text: { prompt: 'What is 2 + 2?', primary_response: 'It is 4.', shadow_response: '4.' },
    });
    render(<ExperimentPairsPanel experimentId="glm-candidate" hours={24} />);
    await screen.findByRole('table', { name: 'Samples' });

    fireEvent.click(within(rows()[0]).getByRole('button', { name: 'Details' }));

    expect(await screen.findByText('What is 2 + 2?')).toBeInTheDocument();
    expect(
      screen.getByText("The user's, as sent. The shadow's had version 3's change added."),
    ).toBeInTheDocument();
  });

  it('adds no note to the prompt of an engine experiment', async () => {
    vi.mocked(getExperimentPair).mockResolvedValue({
      ...answered,
      has_text: true,
      text: { prompt: 'What is 2 + 2?', primary_response: 'It is 4.', shadow_response: '4.' },
    });
    render(<ExperimentPairsPanel experimentId="glm-candidate" hours={24} />);
    await screen.findByRole('table', { name: 'Samples' });

    fireEvent.click(within(rows()[0]).getByRole('button', { name: 'Details' }));

    expect(await screen.findByText('What is 2 + 2?')).toBeInTheDocument();
    expect(screen.queryByText(/The user's, as sent/)).not.toBeInTheDocument();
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

  it('treats a shadow that found no capacity as saying nothing about the target', () => {
    const withStatus = (status: string | null) =>
      shadowOutcome({ ...answered, shadow: { ...answered.shadow, status } });
    expect(withStatus('ok').tone).toBe('ok');
    expect(withStatus('error').tone).toBe('failed');
    expect(withStatus('timeout').tone).toBe('failed');
    expect(withStatus('no_capacity')).toEqual({ label: 'No capacity', tone: 'neutral' });
    expect(withStatus('cancelled').tone).toBe('neutral');
    expect(withStatus(null).label).toBe('No result');
    expect(shadowOutcome(declined)).toEqual({
      label: "Declined: Experiment's in-flight cap",
      tone: 'declined',
    });
  });
});
