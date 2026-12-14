// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import {
  BATCH_HEALTH_REFRESH_MS,
  BatchHealthProvider,
  BatchProblemsBanner,
  useBatchHealth,
} from './batchHealthContext';
import { getBatchHealth } from '@/lib/api/batches';
import type { BatchHealth } from '@/lib/api/batches';

vi.mock('@/lib/api/batches', () => ({ getBatchHealth: vi.fn() }));

const NOW = 1_800_000_000;

function health(overrides: Partial<BatchHealth> = {}): BatchHealth {
  return {
    generated_at: NOW,
    enabled: true,
    default_concurrency: 64,
    yield_to_interactive: true,
    interactive_reserve: 0,
    role_concurrency: {},
    recent_seconds: 3600,
    models: [],
    workers: [
      { worker_id: 'host:1:abc', running: 0, stalled: 0, lease_expires_at: null, seen_at: NOW },
    ],
    paused: [],
    recent: [],
    this_worker: {
      worker_id: 'host:1:abc',
      running: true,
      enabled: true,
      draining: false,
      items_running: 0,
      models_running: {},
      model_holds: [],
      models_waiting_for_capacity: [],
      probing: [],
      failure_streaks: {},
      cooldown_failures: 5,
      owners_held: 0,
      shared_load_unavailable: false,
    },
    ...overrides,
  };
}

/** A health state that names itself by its one model. */
function named(model: string): BatchHealth {
  return health({
    models: [
      {
        model_id: model,
        running: 1,
        stalled: 0,
        ready: 0,
        backing_off: 0,
        paused: 0,
        held: 0,
        retrying: 0,
        ready_owners: 0,
        oldest_ready_at: null,
        next_retry_at: null,
        interactive: 0,
        max_concurrency: null,
        effective_concurrency: 64,
        room: 63,
      },
    ],
  });
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => {
    resolve = done;
  });
  return { promise, resolve };
}

/** Shows what a page reads from the provider. */
function Probe() {
  const { health: state, error, loading, refreshedAt, refresh } = useBatchHealth();
  return (
    <div>
      <span data-testid="models">
        {state ? state.models.map((m) => m.model_id).join(',') : '-'}
      </span>
      <span data-testid="error">{error ?? ''}</span>
      <span data-testid="loading">{String(loading)}</span>
      <span data-testid="refreshed">{refreshedAt === null ? '' : String(refreshedAt)}</span>
      <button type="button" onClick={() => void refresh()}>
        Read again
      </button>
    </div>
  );
}

function renderSection() {
  return render(
    <BatchHealthProvider>
      <BatchProblemsBanner />
      <Probe />
    </BatchHealthProvider>,
  );
}

/** Lets timers and settled reads run. */
async function advance(ms: number) {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
}

let visibility: 'visible' | 'hidden' = 'visible';

beforeEach(() => {
  vi.clearAllMocks();
  vi.useFakeTimers();
  vi.setSystemTime(NOW * 1000);
  visibility = 'visible';
  vi.spyOn(document, 'visibilityState', 'get').mockImplementation(() => visibility);
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
});

describe('BatchHealthProvider', () => {
  it('reads once for the section and gives every page the answer', async () => {
    vi.mocked(getBatchHealth).mockResolvedValue(named('first'));
    renderSection();
    expect(screen.getByTestId('loading')).toHaveTextContent('true');
    await advance(0);
    expect(getBatchHealth).toHaveBeenCalledTimes(1);
    expect(screen.getByTestId('models')).toHaveTextContent('first');
    expect(screen.getByTestId('loading')).toHaveTextContent('false');
    expect(screen.getByTestId('refreshed')).toHaveTextContent(String(NOW));
  });

  it('reads again every 15 seconds while the page is shown', async () => {
    vi.mocked(getBatchHealth)
      .mockResolvedValueOnce(named('first'))
      .mockResolvedValueOnce(named('second'));
    renderSection();
    await advance(0);
    await advance(BATCH_HEALTH_REFRESH_MS);
    expect(getBatchHealth).toHaveBeenCalledTimes(2);
    expect(screen.getByTestId('models')).toHaveTextContent('second');
    expect(screen.getByTestId('refreshed')).toHaveTextContent(
      String(NOW + BATCH_HEALTH_REFRESH_MS / 1000),
    );
  });

  it('does not read while the page is hidden, and reads at once on coming back', async () => {
    vi.mocked(getBatchHealth).mockResolvedValue(health());
    renderSection();
    await advance(0);
    visibility = 'hidden';
    await advance(BATCH_HEALTH_REFRESH_MS * 3);
    expect(getBatchHealth).toHaveBeenCalledTimes(1);

    visibility = 'visible';
    await act(async () => {
      document.dispatchEvent(new Event('visibilitychange'));
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(getBatchHealth).toHaveBeenCalledTimes(2);
  });

  it('does not read on coming back soon after the last read', async () => {
    vi.mocked(getBatchHealth).mockResolvedValue(health());
    renderSection();
    await advance(0);
    visibility = 'hidden';
    document.dispatchEvent(new Event('visibilitychange'));
    await advance(BATCH_HEALTH_REFRESH_MS / 3);
    visibility = 'visible';
    await act(async () => {
      document.dispatchEvent(new Event('visibilitychange'));
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(getBatchHealth).toHaveBeenCalledTimes(1);
  });

  it('keeps the last state when a read fails, and clears the error once one succeeds', async () => {
    vi.mocked(getBatchHealth)
      .mockResolvedValueOnce(named('first'))
      .mockRejectedValueOnce(new Error('gateway away'))
      .mockResolvedValueOnce(named('third'));
    renderSection();
    await advance(0);
    await advance(BATCH_HEALTH_REFRESH_MS);
    expect(screen.getByTestId('models')).toHaveTextContent('first');
    expect(screen.getByTestId('error')).toHaveTextContent('gateway away');
    expect(screen.getByTestId('refreshed')).toHaveTextContent(String(NOW));

    await advance(BATCH_HEALTH_REFRESH_MS);
    expect(screen.getByTestId('models')).toHaveTextContent('third');
    expect(screen.getByTestId('error')).toBeEmptyDOMElement();
  });

  it('drops an answer that arrives after a newer read', async () => {
    const slow = deferred<BatchHealth>();
    vi.mocked(getBatchHealth)
      .mockReturnValueOnce(slow.promise)
      .mockResolvedValueOnce(named('newer'));
    renderSection();
    fireEvent.click(screen.getByRole('button', { name: 'Read again' }));
    await advance(0);
    expect(screen.getByTestId('models')).toHaveTextContent('newer');

    await act(async () => {
      slow.resolve(named('older'));
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(screen.getByTestId('models')).toHaveTextContent('newer');
    expect(screen.getByTestId('loading')).toHaveTextContent('false');
  });

  it('waits for a slow read rather than replacing it, so one lands', async () => {
    const slow = deferred<BatchHealth>();
    vi.mocked(getBatchHealth)
      .mockReturnValueOnce(slow.promise)
      .mockResolvedValueOnce(named('next'));
    renderSection();
    await advance(0);
    // Slower than the timer: no tick starts another read meanwhile.
    await advance(3 * BATCH_HEALTH_REFRESH_MS);
    expect(getBatchHealth).toHaveBeenCalledTimes(1);

    await act(async () => {
      slow.resolve(named('slow'));
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(screen.getByTestId('models')).toHaveTextContent('slow');
    await advance(BATCH_HEALTH_REFRESH_MS);
    expect(getBatchHealth).toHaveBeenCalledTimes(2);
    expect(screen.getByTestId('models')).toHaveTextContent('next');
  });

  it('stops reading once the section is gone', async () => {
    vi.mocked(getBatchHealth).mockResolvedValue(health());
    const { unmount } = renderSection();
    await advance(0);
    unmount();
    await advance(BATCH_HEALTH_REFRESH_MS * 2);
    expect(getBatchHealth).toHaveBeenCalledTimes(1);
  });
});

describe('useBatchHealth', () => {
  it('needs the provider', () => {
    vi.spyOn(console, 'error').mockImplementation(() => {});
    // React reports the render error to the window too; jsdom would print it.
    const handled = (event: ErrorEvent) => event.preventDefault();
    window.addEventListener('error', handled);
    try {
      expect(() => render(<Probe />)).toThrow(/BatchHealthProvider/);
    } finally {
      window.removeEventListener('error', handled);
    }
  });
});

describe('BatchProblemsBanner', () => {
  it('shows nothing while batch work can run', async () => {
    vi.mocked(getBatchHealth).mockResolvedValue(health());
    renderSection();
    await advance(0);
    expect(screen.queryByTestId('batch-problems')).toBeNull();
  });

  it('shows each deployment-wide fault once, with where to fix it', async () => {
    vi.mocked(getBatchHealth).mockResolvedValue(health({ enabled: false }));
    renderSection();
    await advance(0);
    const banner = screen.getByTestId('batch-problems');
    expect(banner).toHaveTextContent(
      'Batch processing is off. No batch request starts, and the batch API answers 404. Turn it on in Settings.',
    );
    expect(within(banner).getByRole('link', { name: 'Open Settings' })).toHaveAttribute(
      'href',
      '/dashboard/admin/settings?tab=batches#BATCH_ENABLED',
    );
  });

  it('shows a release handoff as a note', async () => {
    const draining = health();
    draining.this_worker!.draining = true;
    vi.mocked(getBatchHealth).mockResolvedValue(draining);
    renderSection();
    await advance(0);
    expect(
      screen.getByText(
        'The batch worker is handing over to a new release; the new gateway process takes the work.',
      ).tagName,
    ).toBe('P');
  });

  it('says once when the state cannot be read, and since when the pages show an older one', async () => {
    vi.mocked(getBatchHealth)
      .mockResolvedValueOnce(health())
      .mockRejectedValueOnce(new Error('gateway away'))
      .mockResolvedValueOnce(health());
    renderSection();
    await advance(0);
    await advance(BATCH_HEALTH_REFRESH_MS);
    expect(screen.getByRole('alert')).toHaveTextContent(
      'Could not read the state of batch processing (gateway away); the pages show it as of 15 s ago.',
    );

    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    await advance(0);
    expect(getBatchHealth).toHaveBeenCalledTimes(3);
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('says so when the first read fails', async () => {
    vi.mocked(getBatchHealth).mockRejectedValue(new Error('gateway away'));
    renderSection();
    await advance(0);
    expect(screen.getByRole('alert')).toHaveTextContent(
      'Could not read the state of batch processing: gateway away',
    );
  });
});
