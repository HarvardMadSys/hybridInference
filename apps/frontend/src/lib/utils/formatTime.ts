const SHORT_DATE_FORMAT = new Intl.DateTimeFormat('en-US', {
  month: 'short',
  day: 'numeric',
});
const SHORT_DATE_YEAR_FORMAT = new Intl.DateTimeFormat('en-US', {
  month: 'short',
  day: 'numeric',
  year: 'numeric',
});
const UNTIL_FORMAT = new Intl.DateTimeFormat('en-US', {
  month: 'short',
  day: 'numeric',
  hour: 'numeric',
  minute: '2-digit',
});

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
  const date = new Date(iso);
  const then = date.getTime();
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
  return (options?.includeYear ? SHORT_DATE_YEAR_FORMAT : SHORT_DATE_FORMAT).format(date);
}

/** Format an epoch-second deadline for alert mute / snooze banners. */
export function formatUntil(epochSeconds: number): string {
  return UNTIL_FORMAT.format(new Date(epochSeconds * 1000));
}
