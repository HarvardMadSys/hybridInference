import { configure, getConfig } from '@testing-library/react';

const INCLUDES_EFFECTS = Symbol.for('hybridinference.waitsIncludeEffects');

/**
 * Makes every `findBy…` and `waitFor` return only after React has run the
 * effects of what it found.
 *
 * When a change took 5 ms or longer to draw, React leaves its effects to a task
 * of their own (`setImmediate`). The testing library ends a wait with a timer of
 * 0 ms, which on a busy machine can fire before that task. The test then goes on
 * with a page that has no focus, key handler or request yet. So a wait that has
 * succeeded lasts one task longer, queued behind React's.
 */
export function makeWaitsIncludeEffects() {
  const { asyncWrapper } = getConfig();
  // Test files that share a worker share the library too: wrap it only once.
  if (INCLUDES_EFFECTS in asyncWrapper) return;
  // Node's own, kept from before a test can fake the timers: a wait then neither
  // hangs on a clock that stands still nor moves it.
  const nextTask = setImmediate;
  const includingEffects: typeof asyncWrapper = async (wait) => {
    const result = await asyncWrapper(wait);
    await new Promise<void>((resolve) => nextTask(resolve));
    return result;
  };
  configure({ asyncWrapper: Object.assign(includingEffects, { [INCLUDES_EFFECTS]: true }) });
}
