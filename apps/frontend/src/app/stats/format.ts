import type { ClientKind } from '@/lib/api/publicStats';

export const KIND_ORDER: ClientKind[] = ['coding', 'general', 'custom', 'chat', 'direct'];

// Categorical slots checked for color-vision-deficiency separation in this
// order; "direct" is the unidentified remainder, so it gets the neutral.
export const KIND_COLORS: Record<ClientKind, string> = {
  coding: '#2a78d6',
  general: '#eb6834',
  custom: '#1baf7a',
  chat: '#eda100',
  direct: '#a6adb7',
};

export type Appearance = 'light' | 'dark';

export interface LevelStep {
  /** The fill of a country, or of a code's chip. */
  fill: string;
  /** The ink of a label set inside the fill. */
  ink: string;
}

/**
 * A country's request level (`countries.all[].level`: 1 for the fewest
 * requests, 5 for the most) as a fill, for each appearance. One blue in five
 * steps: light runs light to dark and dark runs dark to light, so the busiest
 * countries stand out from either card. The steps stay visibly apart, the
 * quietest still clears the card (2:1), and every ink clears WCAG AA (4.5:1)
 * on its fill; format.test.ts holds the ramps to that.
 */
export const LEVEL_STEPS: Record<Appearance, readonly LevelStep[]> = {
  light: [
    { fill: '#84b9f3', ink: '#111827' },
    { fill: '#519ced', ink: '#111827' },
    { fill: '#2370cd', ink: '#ffffff' },
    { fill: '#1757ac', ink: '#ffffff' },
    { fill: '#0e3d7e', ink: '#ffffff' },
  ],
  dark: [
    { fill: '#1757ac', ink: '#ffffff' },
    { fill: '#2370cd', ink: '#ffffff' },
    { fill: '#6aabf1', ink: '#111827' },
    { fill: '#9dc8f7', ink: '#111827' },
    { fill: '#cce3fd', ink: '#111827' },
  ],
};

/** Land no request came from: a neutral a step off the card. */
export const NO_REQUESTS_FILL: Record<Appearance, string> = {
  light: '#e5e7eb',
  dark: '#2b3747',
};

export function levelStep(level: number, appearance: Appearance): LevelStep {
  const steps = LEVEL_STEPS[appearance];
  return steps[Math.min(steps.length, Math.max(1, Math.round(level))) - 1];
}

/**
 * Width over height of the world map (Equal Earth, without Antarctica), so the
 * space it takes is kept while it loads.
 */
export const MAP_ASPECT = 2.278;

/**
 * The card under a chart, as an SVG paint: the console's dark surface, else
 * white. Marks are separated by gaps of it, never by a drawn border.
 */
export const CARD_SURFACE = 'var(--console-surface, #ffffff)';

export const CONTINENTS: Record<string, string> = {
  EU: 'Europe',
  AS: 'Asia',
  NA: 'North America',
  SA: 'South America',
  AF: 'Africa',
  OC: 'Oceania',
  AN: 'Antarctica',
};

// Every formatter takes the `Intl` locale to write in; the default is the
// page's original English. `useStatsFormat` binds them to the reader's language.

export function fmtCompact(n: number, locale = 'en-US'): string {
  return Math.abs(n) >= 10_000
    ? new Intl.NumberFormat(locale, { notation: 'compact', maximumFractionDigits: 1 }).format(n)
    : new Intl.NumberFormat(locale).format(Math.round(n));
}

export function fmtWhole(n: number, locale = 'en-US'): string {
  return new Intl.NumberFormat(locale).format(n);
}

export function fmtPercent(share: number): string {
  const pct = share * 100;
  return `${pct >= 10 || pct === 0 ? pct.toFixed(0) : pct >= 1 ? pct.toFixed(1) : pct.toFixed(2)}%`;
}

export function fmtDay(iso: string, locale = 'en-US'): string {
  // Dates in the snapshot are UTC calendar days; render them as such.
  return new Date(`${iso.slice(0, 10)}T00:00:00Z`).toLocaleDateString(locale, {
    month: 'short',
    day: 'numeric',
    timeZone: 'UTC',
  });
}

export function fmtDate(iso: string, locale = 'en-US'): string {
  return new Date(iso).toLocaleDateString(locale, {
    month: 'short',
    day: 'numeric',
    year: 'numeric',
    timeZone: 'UTC',
  });
}

function displayName(type: 'region' | 'language', locale: string, code: string): string | null {
  try {
    const name = new Intl.DisplayNames([locale], { type, fallback: 'none' }).of(code);
    return name ?? null;
  } catch {
    return null;
  }
}

export function countryName(code: string, alpha2: string | null, locale = 'en'): string {
  return (alpha2 && displayName('region', locale, alpha2)) || code;
}

export function languageName(code: string, locale = 'en'): { name: string; native: string | null } {
  const name = displayName('language', locale, code) ?? code;
  const native = displayName('language', code, code);
  return { name, native: native && native.toLowerCase() !== name.toLowerCase() ? native : null };
}
