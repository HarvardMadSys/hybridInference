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
      const localOpts: Intl.DateTimeFormatOptions = {
        month: 'long',
        day: '2-digit',
        hour: '2-digit',
        minute: '2-digit',
      };
      for (let i = 0; i < 40; i++) {
        fmt.dateTime(Date.UTC(2026, 9, 1 + (i % 28), 8, i, 0), dateOpts);
        fmt.dateTime(Date.UTC(2026, 9, 1 + (i % 28), 8, i, 0), localOpts);
        fmt.date(Date.UTC(2026, 9, 1 + (i % 28)), dateOpts);
        fmt.number(i * 100.5, numOpts);
      }
      expect(buildDate).toHaveBeenCalledTimes(3);
      expect(buildNumber).toHaveBeenCalledTimes(1);

      // Default calls (no options) stay on native toLocale* without constructing JS-cached wrappers.
      for (let i = 0; i < 10; i++) {
        fmt.dateTime(Date.UTC(2026, 9, 1 + i, 8, 0, 0));
        fmt.date(Date.UTC(2026, 9, 1 + i));
        fmt.number(i * 100.5);
      }
      expect(buildDate).toHaveBeenCalledTimes(3);
      expect(buildNumber).toHaveBeenCalledTimes(1);
    } finally {
      buildDate.mockRestore();
      buildNumber.mockRestore();
    }
  });

  it('tracks system timezone changes for local-timezone custom options', () => {
    const originalTz = process.env.TZ;
    const sample = new Date('2026-10-17T01:30:00Z');
    const auditOpts: Intl.DateTimeFormatOptions = {
      month: 'short',
      day: '2-digit',
      hour: '2-digit',
      minute: '2-digit',
    };
    const auditNumericOpts: Intl.DateTimeFormatOptions = {
      month: 'short',
      day: 'numeric',
      hour: '2-digit',
      minute: '2-digit',
    };
    const { result } = renderFormatter('en');
    const fmt = result.current;

    try {
      for (const tz of ['UTC', 'America/Los_Angeles', 'Asia/Shanghai', 'UTC']) {
        process.env.TZ = tz;
        expect(fmt.dateTime(sample, auditOpts)).toBe(sample.toLocaleString('en-US', auditOpts));
        expect(fmt.dateTime(sample, auditNumericOpts)).toBe(
          sample.toLocaleString('en-US', auditNumericOpts),
        );
        expect(fmt.date(sample, { month: 'short', day: 'numeric' })).toBe(
          sample.toLocaleDateString('en-US', { month: 'short', day: 'numeric' }),
        );
      }
      process.env.TZ = 'UTC';
      expect(fmt.dateTime(sample, auditOpts)).toBe('Oct 17, 01:30 AM');
      process.env.TZ = 'America/Los_Angeles';
      expect(fmt.dateTime(sample, auditOpts)).toBe('Oct 16, 06:30 PM');

      // Same-probe IANA zones with different spring DST dates (Beirut vs Cairo).
      const winterDate = new Date('2026-01-20T12:00:00Z');
      const aprilDate = new Date('2026-04-02T12:00:00Z');
      process.env.TZ = 'Asia/Beirut';
      expect(fmt.dateTime(winterDate, auditOpts)).toBe(
        winterDate.toLocaleString('en-US', auditOpts),
      );
      process.env.TZ = 'Africa/Cairo';
      expect(fmt.dateTime(aprilDate, auditOpts)).toBe(aprilDate.toLocaleString('en-US', auditOpts));

      // timeStyle: 'long' and 'full' include host timezone names and must not go stale.
      for (const style of ['long', 'full'] as const) {
        process.env.TZ = 'Asia/Shanghai';
        const shanghai = fmt.dateTime(sample, { timeStyle: style });
        expect(shanghai).toBe(sample.toLocaleString('en-US', { timeStyle: style }));
        process.env.TZ = 'Australia/Perth';
        const perth = fmt.dateTime(sample, { timeStyle: style });
        expect(perth).toBe(sample.toLocaleString('en-US', { timeStyle: style }));
      }
    } finally {
      if (originalTz === undefined) {
        delete process.env.TZ;
      } else {
        process.env.TZ = originalTz;
      }
    }
  });

  it('bounds formatter caches with LRU eviction', () => {
    const NumberFormat = Intl.NumberFormat;
    function constructNumber(locales?: Intl.LocalesArgument, options?: Intl.NumberFormatOptions) {
      return new NumberFormat(locales, options);
    }
    const buildNumber = vi.spyOn(Intl, 'NumberFormat').mockImplementation(constructNumber);

    try {
      const { result } = renderFormatter('en');
      const fmt = result.current;
      const hotOpts: Intl.NumberFormatOptions = {
        style: 'currency',
        currency: 'USD',
        minimumFractionDigits: 1,
      };
      const coldOpts: Intl.NumberFormatOptions = {
        style: 'currency',
        currency: 'EUR',
        minimumFractionDigits: 1,
      };
      // Populate coldOpts first, then hotOpts, then flood 70 unique option shapes
      // while touching hotOpts midway so coldOpts is evicted and hotOpts stays cached.
      fmt.number(10, coldOpts);
      fmt.number(10, hotOpts);
      for (let i = 0; i < 70; i++) {
        if (i === 35) fmt.number(10, hotOpts);
        fmt.number(10, {
          minimumSignificantDigits: 1 + (i % 10),
          maximumSignificantDigits: 10 + Math.floor(i / 10),
        });
      }
      const callsBeforeRecheck = buildNumber.mock.calls.length;
      fmt.number(20, hotOpts);
      expect(buildNumber).toHaveBeenCalledTimes(callsBeforeRecheck);
      fmt.number(20, coldOpts);
      expect(buildNumber).toHaveBeenCalledTimes(callsBeforeRecheck + 1);
    } finally {
      buildNumber.mockRestore();
    }
  });
});
