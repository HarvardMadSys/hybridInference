import { renderHook } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';

import { LocaleProvider } from '@/components/providers/LocaleProvider';
import type { Locale } from './locales';
import { useFormatter } from './useFormatter';

function renderFormatter(locale: Locale) {
  return renderHook(() => useFormatter(), {
    wrapper: ({ children }) => (
      <LocaleProvider locale={locale} catalog={undefined} moduleLocale="">
        {children}
      </LocaleProvider>
    ),
  });
}

describe('useFormatter', () => {
  it.each<[Locale, string]>([
    ['en', 'en-US'],
    ['zh-CN', 'zh-CN'],
  ])(
    'matches native toLocale* output for %s across default, options, and invalid dates',
    (locale, intlLocale) => {
      const { result } = renderFormatter(locale);
      const fmt = result.current;
      const sample = new Date('2026-10-17T08:00:00Z');

      expect(fmt.dateTime(sample)).toBe(sample.toLocaleString(intlLocale));
      expect(fmt.dateTime(sample, { timeZone: 'UTC' })).toBe(
        sample.toLocaleString(intlLocale, { timeZone: 'UTC' }),
      );
      expect(fmt.dateTime(sample, { year: undefined, timeZone: 'UTC' })).toBe(
        sample.toLocaleString(intlLocale, { year: undefined, timeZone: 'UTC' }),
      );
      expect(fmt.dateTime(sample, { month: 'short', day: 'numeric', timeZone: 'UTC' })).toBe(
        sample.toLocaleString(intlLocale, { month: 'short', day: 'numeric', timeZone: 'UTC' }),
      );
      expect(fmt.date(sample)).toBe(sample.toLocaleDateString(intlLocale));
      expect(fmt.date(sample, { timeZone: 'UTC' })).toBe(
        sample.toLocaleDateString(intlLocale, { timeZone: 'UTC' }),
      );
      expect(fmt.date(sample, { year: undefined, timeZone: 'UTC' })).toBe(
        sample.toLocaleDateString(intlLocale, { year: undefined, timeZone: 'UTC' }),
      );
      expect(fmt.date(sample, { hour: 'numeric', timeZone: 'UTC' })).toBe(
        sample.toLocaleDateString(intlLocale, { hour: 'numeric', timeZone: 'UTC' }),
      );
      expect(() => fmt.date(sample, { timeStyle: 'short' })).toThrow(TypeError);
      expect(fmt.date(sample, { year: 'numeric', month: 'short', timeZone: 'UTC' })).toBe(
        sample.toLocaleDateString(intlLocale, { year: 'numeric', month: 'short', timeZone: 'UTC' }),
      );
      expect(fmt.dateTime('not-a-date')).toBe('Invalid Date');
      expect(fmt.date('not-a-date')).toBe('Invalid Date');
      expect(fmt.number(12345.67)).toBe((12345.67).toLocaleString(intlLocale));
      expect(fmt.number(12345.67, { maximumFractionDigits: 1 })).toBe(
        (12345.67).toLocaleString(intlLocale, { maximumFractionDigits: 1 }),
      );
    },
  );

  it('reuses Intl.DateTimeFormat and Intl.NumberFormat instances across repeated calls', () => {
    const DateTimeFormat = Intl.DateTimeFormat;
    const NumberFormat = Intl.NumberFormat;
    function constructDate(locales?: Intl.LocalesArgument, options?: Intl.DateTimeFormatOptions) {
      return new DateTimeFormat(locales, options);
    }
    function constructNumber(locales?: Intl.LocalesArgument, options?: Intl.NumberFormatOptions) {
      return new NumberFormat(locales, options);
    }
    const buildDate = vi.spyOn(Intl, 'DateTimeFormat').mockImplementation(constructDate);
    const buildNumber = vi.spyOn(Intl, 'NumberFormat').mockImplementation(constructNumber);

    try {
      const { result } = renderFormatter('en');
      const fmt = result.current;
      const dateOpts: Intl.DateTimeFormatOptions = {
        month: 'long',
        day: '2-digit',
        timeZone: 'UTC',
      };
      const numOpts: Intl.NumberFormatOptions = {
        minimumFractionDigits: 2,
        maximumFractionDigits: 2,
      };
      for (let i = 0; i < 40; i++) {
        fmt.dateTime(Date.UTC(2026, 9, 1 + (i % 28), 8, i, 0), dateOpts);
        fmt.date(Date.UTC(2026, 9, 1 + (i % 28)), dateOpts);
        fmt.number(i * 100.5, numOpts);
      }
      expect(buildDate).toHaveBeenCalledTimes(2);
      expect(buildNumber).toHaveBeenCalledTimes(1);
    } finally {
      buildDate.mockRestore();
      buildNumber.mockRestore();
    }
  });
});
