// @vitest-environment jsdom
import { act, cleanup, renderHook } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { useVisiblePolling } from './useVisiblePolling';

const EVERY_MS = 5_000;
let visibility: DocumentVisibilityState;

const advance = (ms: number) => act(async () => void (await vi.advanceTimersByTimeAsync(ms)));
const show = (state: DocumentVisibilityState) =>
  act(async () => {
    visibility = state;
    document.dispatchEvent(new Event('visibilitychange'));
  });

beforeEach(() => {
  vi.useFakeTimers();
  visibility = 'visible';
  vi.spyOn(document, 'visibilityState', 'get').mockImplementation(() => visibility);
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
});

describe('useVisiblePolling', () => {
  it('leaves the first read to the caller, then reads on the interval until unmounted', async () => {
    const read = vi.fn(async () => undefined);
    const { unmount } = renderHook(() => useVisiblePolling(read, EVERY_MS));
    expect(read).not.toHaveBeenCalled();

    await advance(EVERY_MS);
    await advance(EVERY_MS);
    expect(read).toHaveBeenCalledTimes(2);

    unmount();
    await advance(EVERY_MS * 3);
    expect(read).toHaveBeenCalledTimes(2);
  });

  it('does not read in a hidden tab, and reads once on coming back overdue', async () => {
    const read = vi.fn(async () => undefined);
    renderHook(() => useVisiblePolling(read, EVERY_MS));

    await show('hidden');
    await advance(EVERY_MS * 10);
    expect(read).not.toHaveBeenCalled();

    await show('visible');
    expect(read).toHaveBeenCalledTimes(1);
    await advance(EVERY_MS);
    expect(read).toHaveBeenCalledTimes(2);
  });

  it('does not read on coming back before the next one is due', async () => {
    const read = vi.fn(async () => undefined);
    renderHook(() => useVisiblePolling(read, EVERY_MS));

    await show('hidden');
    await advance(EVERY_MS / 2);
    await show('visible');
    expect(read).not.toHaveBeenCalled();
    await advance(EVERY_MS / 2);
    expect(read).toHaveBeenCalledTimes(1);
  });

  it('never has two reads out, however slow they are', async () => {
    let answer!: () => void;
    const read = vi.fn(() => new Promise<void>((resolve) => (answer = resolve)));
    renderHook(() => useVisiblePolling(read, EVERY_MS));

    await advance(EVERY_MS * 4);
    await show('hidden');
    await show('visible');
    expect(read).toHaveBeenCalledTimes(1);

    await act(async () => answer());
    await advance(EVERY_MS);
    expect(read).toHaveBeenCalledTimes(2);
  });

  it('reads nothing while disabled', async () => {
    const read = vi.fn(async () => undefined);
    renderHook(() => useVisiblePolling(read, EVERY_MS, false));
    await advance(EVERY_MS * 3);
    expect(read).not.toHaveBeenCalled();
  });
});
