/**
 * Create a lazy singleton `BroadcastChannel` accessor for a named channel.
 *
 * Returns `null` when `BroadcastChannel` is unavailable or throws (e.g.,
 * private contexts or non-browser environments).
 */
export function createLazyBroadcastChannel(name: string): () => BroadcastChannel | null {
  let channel: BroadcastChannel | null | undefined;
  return () => {
    if (channel === undefined) {
      try {
        channel = typeof BroadcastChannel === 'undefined' ? null : new BroadcastChannel(name);
      } catch {
        channel = null;
      }
    }
    return channel;
  };
}
