/** Compact English relative timestamp for admin tables and configuration rows. */
export function relTime(
  iso: string | null,
  options?: {
    emptyLabel?: string;
    invalidLabel?: string;
    includeYear?: boolean;
  },
): string {
  const emptyLabel = options?.emptyLabel ?? 'Never';
  if (!iso) return emptyLabel;
  const then = new Date(iso).getTime();
  if (Number.isNaN(then)) {
    return options?.invalidLabel ?? 'Invalid Date';
  }
  const minutes = Math.floor((Date.now() - then) / 60_000);
  if (minutes < 1) return 'just now';
  if (minutes < 60) return `${minutes}m ago`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours}h ago`;
  const days = Math.floor(hours / 24);
  if (days < 30) return `${days}d ago`;
  return new Date(iso).toLocaleDateString(
    'en-US',
    options?.includeYear
      ? { month: 'short', day: 'numeric', year: 'numeric' }
      : { month: 'short', day: 'numeric' },
  );
}

/** Format an epoch-second deadline for alert mute / snooze banners. */
export function formatUntil(epochSeconds: number): string {
  return new Date(epochSeconds * 1000).toLocaleString('en-US', {
    month: 'short',
    day: 'numeric',
    hour: 'numeric',
    minute: '2-digit',
  });
}
