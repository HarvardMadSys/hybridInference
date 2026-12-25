import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { describe, expect, it, vi } from 'vitest';
import {
  LEVEL_STEPS,
  countryName,
  fmtCompact,
  fmtDate,
  fmtDay,
  fmtWhole,
  languageName,
  levelStep,
  type Appearance,
} from './format';

// The dark card is the console's surface; read it where the theme defines it.
const css = readFileSync(resolve(__dirname, '../../styles/console-theme.css'), 'utf8');
const SURFACES: Record<Appearance, string> = {
  light: '#ffffff',
  dark: /--console-surface:\s*(#[0-9a-fA-F]{6})/.exec(css)?.[1] ?? '',
};

function channel(hex: string, index: number): number {
  const value = Number.parseInt(hex.slice(1 + index * 2, 3 + index * 2), 16) / 255;
  return value <= 0.04045 ? value / 12.92 : ((value + 0.055) / 1.055) ** 2.4;
}

function luminance(hex: string): number {
  const [r, g, b] = [0, 1, 2].map((index) => channel(hex, index));
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
}

/** WCAG contrast ratio. */
function contrast(a: string, b: string): number {
  const [lighter, darker] = [luminance(a), luminance(b)].sort((x, y) => y - x);
  return (lighter + 0.05) / (darker + 0.05);
}

describe('country levels', () => {
  it.each(['light', 'dark'] as const)(
    'stand further from the %s card at each level, with legible labels',
    (appearance) => {
      const surface = SURFACES[appearance];
      expect(surface).toMatch(/^#[0-9a-f]{6}$/i);
      const steps = LEVEL_STEPS[appearance];
      expect(steps).toHaveLength(5);

      const fromCard = steps.map((step) => contrast(step.fill, surface));
      for (let i = 1; i < fromCard.length; i++) {
        expect(fromCard[i]).toBeGreaterThan(fromCard[i - 1]);
      }
      // The quietest level is still a mark on the card, not part of it.
      expect(fromCard[0]).toBeGreaterThanOrEqual(2);
      // A country code on its chip clears WCAG AA.
      for (const step of steps) {
        expect(contrast(step.ink, step.fill)).toBeGreaterThanOrEqual(4.5);
      }
    },
  );

  it('clamps a level outside 1 to 5 onto the ramp', () => {
    expect(levelStep(0, 'light')).toBe(LEVEL_STEPS.light[0]);
    expect(levelStep(3, 'light')).toBe(LEVEL_STEPS.light[2]);
    expect(levelStep(9, 'dark')).toBe(LEVEL_STEPS.dark[4]);
  });
});

describe('cached Intl formatters', () => {
  it('reuses Intl.NumberFormat, Intl.DateTimeFormat, and Intl.DisplayNames per locale', () => {
    const NumberFormat = Intl.NumberFormat;
    const DateTimeFormat = Intl.DateTimeFormat;
    const DisplayNames = Intl.DisplayNames;
    function constructNumber(locales?: Intl.LocalesArgument, options?: Intl.NumberFormatOptions) {
      return new NumberFormat(locales, options);
    }
    function constructDate(locales?: Intl.LocalesArgument, options?: Intl.DateTimeFormatOptions) {
      return new DateTimeFormat(locales, options);
    }
    function constructDisplay(locales: Intl.LocalesArgument, options: Intl.DisplayNamesOptions) {
      return new DisplayNames(locales, options);
    }
    const buildNumber = vi.spyOn(Intl, 'NumberFormat').mockImplementation(constructNumber);
    const buildDate = vi.spyOn(Intl, 'DateTimeFormat').mockImplementation(constructDate);
    const buildDisplay = vi.spyOn(Intl, 'DisplayNames').mockImplementation(constructDisplay);

    try {
      for (let i = 0; i < 30; i++) {
        fmtCompact(25_000 + i, 'en-US');
        fmtWhole(500 + i, 'en-US');
        fmtDay('2026-10-17', 'en-US');
        fmtDate('2026-10-17T08:00:00Z', 'en-US');
        countryName('USA', 'US', 'en');
        languageName('fr', 'en');
      }
      expect(fmtDay('not-a-date', 'en-US')).toBe('Invalid Date');
      expect(fmtDate('not-a-date', 'en-US')).toBe('Invalid Date');
      // 2 NumberFormats (compact + whole), 2 DateTimeFormats (day + date),
      // and 3 DisplayNames (region/en, language/en, language/fr for native name).
      expect(buildNumber).toHaveBeenCalledTimes(2);
      expect(buildDate).toHaveBeenCalledTimes(2);
      expect(buildDisplay).toHaveBeenCalledTimes(3);
    } finally {
      buildNumber.mockRestore();
      buildDate.mockRestore();
      buildDisplay.mockRestore();
    }
  });
});
