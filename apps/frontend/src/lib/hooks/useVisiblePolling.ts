import { useEffect } from 'react';

/**
 * Calls `read` again `intervalMs` after the previous call answered, while the
 * page is visible. In a hidden tab a read that falls due waits, and is made at
 * once when the reader comes back. Only one is out at a time. The first read
 * is the caller's; `read` handles its own failure.
 */
export function useVisiblePolling(
  read: () => Promise<void>,
  intervalMs: number,
  enabled = true,
): void {
  useEffect(() => {
    if (!enabled) return;
    let stopped = false;
    let due = false;
    let timer: ReturnType<typeof setTimeout>;
    const schedule = () => {
      timer = setTimeout(() => {
        if (document.visibilityState === 'hidden') due = true;
        else void poll();
      }, intervalMs);
    };
    const poll = async () => {
      due = false;
      await read();
      if (!stopped) schedule();
    };
    const onVisible = () => {
      if (due && document.visibilityState !== 'hidden') void poll();
    };
    schedule();
    document.addEventListener('visibilitychange', onVisible);
    return () => {
      stopped = true;
      clearTimeout(timer);
      document.removeEventListener('visibilitychange', onVisible);
    };
  }, [read, intervalMs, enabled]);
}
