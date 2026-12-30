import { useEffect } from 'react';
import { cleanup, getConfig, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { makeWaitsIncludeEffects } from './waitsIncludeEffects';

function Page({ onDrawn }: { onDrawn: () => void }) {
  useEffect(() => {
    // Use the same queue as a deferred React effect without timing a slow render.
    setImmediate(onDrawn);
  }, [onDrawn]);
  return <p>Loaded</p>;
}

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

describe('waits that include effects', () => {
  it.each([
    ['findByText', () => screen.findByText('Loaded')],
    ['waitFor', () => waitFor(() => screen.getByText('Loaded'))],
  ])('%s returns the match after queued work, even with a frozen clock', async (_name, wait) => {
    const onDrawn = vi.fn();
    render(<Page onDrawn={onDrawn} />);
    vi.useFakeTimers({ now: 0 });
    const match = wait();

    // Run Testing Library's zero-delay timer before the queued effect gets a turn.
    await new Promise<void>((resolve) => process.nextTick(resolve));
    vi.advanceTimersByTime(0);
    expect(await match).toBe(screen.getByText('Loaded'));
    expect(onDrawn).toHaveBeenCalledOnce();
    expect(Date.now()).toBe(0);
  });

  it('propagates the original wait error', async () => {
    const error = new Error('Not ready');
    const result = waitFor(
      () => {
        throw error;
      },
      { timeout: 0 },
    );
    await expect(result).rejects.toBe(error);
  });

  it('does not stack wrappers when setup runs again', () => {
    const { asyncWrapper } = getConfig();
    makeWaitsIncludeEffects();
    expect(getConfig().asyncWrapper).toBe(asyncWrapper);
  });
});
