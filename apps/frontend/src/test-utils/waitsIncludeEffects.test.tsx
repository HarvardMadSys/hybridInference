import { useEffect, useState } from 'react';
import { cleanup, getConfig, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { makeWaitsIncludeEffects } from './waitsIncludeEffects';

/** Keeps the thread busy, as a large page or a loaded machine does. */
function block(ms: number) {
  const end = performance.now() + ms;
  while (performance.now() < end);
}

/** Loads something, and takes longer to draw it than the 5 ms React gives a task. */
function SlowPage({ onDrawn }: { onDrawn: () => void }) {
  const [loaded, setLoaded] = useState(false);
  useEffect(() => void Promise.resolve().then(() => setLoaded(true)), []);
  useEffect(() => {
    if (loaded) onDrawn();
  }, [loaded, onDrawn]);
  if (loaded) block(6);
  return loaded ? <p>Loaded</p> : null;
}

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

// vitest.setup.ts has put the change in place already, as it does for every test with a page.
describe('findBy… and waitFor', () => {
  it.each([
    ['findBy…', () => screen.findByText('Loaded')],
    ['waitFor', () => waitFor(() => screen.getByText('Loaded'))],
  ])('%s returns after the effects of a slow change', async (_name, wait) => {
    // The machine is busy elsewhere just after the library asked for the timer that ends a wait.
    const ask = setTimeout;
    vi.stubGlobal('setTimeout', (callback: () => void, ms?: number) => {
      const timer = ask(callback, ms);
      if (ms === 0) block(2);
      return timer;
    });
    const onDrawn = vi.fn();
    render(<SlowPage onDrawn={onDrawn} />);
    await wait();
    expect(onDrawn).toHaveBeenCalledOnce();
  });

  it('end while a test holds the clock', async () => {
    vi.useFakeTimers({ now: 0 });
    render(<p>Loaded</p>);
    const wait = screen.findByText('Loaded');
    // Once every settled promise has been handled, only the library's own timer is left to fire.
    await new Promise<void>((resolve) => process.nextTick(resolve));
    vi.advanceTimersByTime(0);
    await wait;
    expect(Date.now()).toBe(0);
  });

  it('keep the error of a wait that fails', async () => {
    const error = new Error('Not yet');
    const wait = waitFor(
      () => {
        throw error;
      },
      { timeout: 10 },
    );
    await expect(wait).rejects.toBe(error);
  });

  it('are changed once, however often a worker runs the set-up', () => {
    const { asyncWrapper } = getConfig();
    makeWaitsIncludeEffects();
    expect(getConfig().asyncWrapper).toBe(asyncWrapper);
  });
});
