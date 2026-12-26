'use client';

import { useMemo } from 'react';

import { useLocale } from '@/components/providers/LocaleProvider';
import type { Locale } from './locales';

/** The `Intl` locale each console language formats dates and numbers in. */
const INTL_LOCALE: Readonly<Record<Locale, string>> = {
  en: 'en-US',
  'zh-CN': 'zh-CN',
};

/** Default date+time fields matching `Date.prototype.toLocaleString(locale)` when options omit them. */
const DEFAULT_DATE_TIME_OPTIONS: Readonly<Intl.DateTimeFormatOptions> = {
  year: 'numeric',
  month: 'numeric',
  day: 'numeric',
  hour: 'numeric',
  minute: 'numeric',
  second: 'numeric',
};

/** Default date fields matching `Date.prototype.toLocaleDateString(locale)` when date fields are omitted. */
const DEFAULT_DATE_OPTIONS: Readonly<Intl.DateTimeFormatOptions> = {
  year: 'numeric',
  month: 'numeric',
  day: 'numeric',
};

const DATE_TIME_OPTION_KEYS: ReadonlyArray<keyof Intl.DateTimeFormatOptions> = [
  'weekday',
  'year',
  'month',
  'day',
  'dayPeriod',
  'hour',
  'minute',
  'second',
  'fractionalSecondDigits',
  'dateStyle',
  'timeStyle',
];

const DATE_OPTION_KEYS: ReadonlyArray<keyof Intl.DateTimeFormatOptions> = [
  'weekday',
  'year',
  'month',
  'day',
  'dateStyle',
  'timeStyle',
];

const MAX_CACHE_ENTRIES = 64;

const explicitDateFormatters = new Map<string, Intl.DateTimeFormat>();
const localDateFormatters = new Map<
  string,
  { formatter: Intl.DateTimeFormat; sampleDate: Date; sampleOffset: number }
>();
const numberFormatters = new Map<string, Intl.NumberFormat>();

// Module-level reference dates spanning winter, summer, and historical DST so
// host timezone switches invalidate cached local-timezone formatters without
// per-call Date allocations.
const JAN_PROBE = new Date(Date.UTC(2026, 0, 15, 12, 0, 0));
const JUL_PROBE = new Date(Date.UTC(2026, 6, 15, 12, 0, 0));
const HIST_PROBE = new Date(Date.UTC(1975, 6, 15, 12, 0, 0));
let cachedEnvTz = '';
let cachedJanOffset = Number.NaN;
let cachedJulOffset = Number.NaN;
let cachedHistOffset = Number.NaN;

function getCached<V>(cache: Map<string, V>, key: string): V | undefined {
  const hit = cache.get(key);
  if (hit !== undefined) {
    cache.delete(key);
    cache.set(key, hit);
  }
  return hit;
}

function setCached<V>(cache: Map<string, V>, key: string, value: V): void {
  if (cache.has(key)) {
    cache.delete(key);
  } else if (cache.size >= MAX_CACHE_ENTRIES) {
    const oldest = cache.keys().next().value;
    if (oldest !== undefined) cache.delete(oldest);
  }
  cache.set(key, value);
}

function syncHostTimeZone(): void {
  const envTz = typeof process !== 'undefined' ? (process.env?.TZ ?? '') : '';
  const janOffset = JAN_PROBE.getTimezoneOffset();
  const julOffset = JUL_PROBE.getTimezoneOffset();
  const histOffset = HIST_PROBE.getTimezoneOffset();
  if (
    envTz !== cachedEnvTz ||
    janOffset !== cachedJanOffset ||
    julOffset !== cachedJulOffset ||
    histOffset !== cachedHistOffset
  ) {
    localDateFormatters.clear();
    cachedEnvTz = envTz;
    cachedJanOffset = janOffset;
    cachedJulOffset = julOffset;
    cachedHistOffset = histOffset;
  }
}

function hasAnyDefinedKey(
  options: Intl.DateTimeFormatOptions | undefined,
  keys: ReadonlyArray<keyof Intl.DateTimeFormatOptions>,
): boolean {
  if (!options) return false;
  return keys.some((key) => options[key] !== undefined);
}

function resolveDateOptions(
  mode: 'dateTime' | 'date',
  options: Intl.DateTimeFormatOptions,
): Intl.DateTimeFormatOptions {
  if (mode === 'dateTime') {
    return hasAnyDefinedKey(options, DATE_TIME_OPTION_KEYS)
      ? options
      : { ...options, ...DEFAULT_DATE_TIME_OPTIONS };
  }
  if (options.timeStyle !== undefined) {
    throw new TypeError("Invalid option 'timeStyle' for date-only formatting");
  }
  return hasAnyDefinedKey(options, DATE_OPTION_KEYS)
    ? options
    : { ...options, ...DEFAULT_DATE_OPTIONS };
}

function getExplicitDateFormatter(
  mode: 'dateTime' | 'date',
  locale: string,
  options: Intl.DateTimeFormatOptions,
): Intl.DateTimeFormat {
  const effective = resolveDateOptions(mode, options);
  const key = `${mode} ${locale} ${JSON.stringify(effective)}`;
  let formatter = getCached(explicitDateFormatters, key);
  if (!formatter) {
    formatter = new Intl.DateTimeFormat(locale, effective);
    setCached(explicitDateFormatters, key, formatter);
  }
  return formatter;
}

function getLocalDateFormatter(
  mode: 'dateTime' | 'date',
  locale: string,
  parsed: Date,
  options: Intl.DateTimeFormatOptions,
): Intl.DateTimeFormat {
  syncHostTimeZone();
  const effective = resolveDateOptions(mode, options);
  const offset = parsed.getTimezoneOffset();
  const key = `${mode} ${locale} ${offset} ${JSON.stringify(effective)}`;
  const hit = getCached(localDateFormatters, key);
  if (hit && hit.sampleDate.getTimezoneOffset() === hit.sampleOffset) {
    return hit.formatter;
  }
  const formatter = new Intl.DateTimeFormat(locale, effective);
  setCached(localDateFormatters, key, {
    formatter,
    sampleDate: new Date(parsed.getTime()),
    sampleOffset: offset,
  });
  return formatter;
}

function getNumberFormatter(locale: string, options: Intl.NumberFormatOptions): Intl.NumberFormat {
  const key = `${locale} ${JSON.stringify(options)}`;
  let formatter = getCached(numberFormatters, key);
  if (!formatter) {
    formatter = new Intl.NumberFormat(locale, options);
    setCached(numberFormatters, key, formatter);
  }
  return formatter;
}

function formatDateValue(
  mode: 'dateTime' | 'date',
  locale: string,
  value: string | number | Date,
  options?: Intl.DateTimeFormatOptions,
): string {
  const parsed = value instanceof Date ? value : new Date(value);
  if (Number.isNaN(parsed.getTime())) return 'Invalid Date';
  // Default formatting (no options) already uses the engine's native fast path
  // and always tracks host timezone changes.
  if (options === undefined) {
    return mode === 'dateTime' ? parsed.toLocaleString(locale) : parsed.toLocaleDateString(locale);
  }
  if (options.timeZone !== undefined) {
    return getExplicitDateFormatter(mode, locale, options).format(parsed);
  }
  if (options.timeZoneName !== undefined) {
    return mode === 'dateTime'
      ? parsed.toLocaleString(locale, options)
      : parsed.toLocaleDateString(locale, options);
  }
  return getLocalDateFormatter(mode, locale, parsed, options).format(parsed);
}

export interface Formatter {
  /** Date and time, e.g. "10/17/2026, 8:00:00 AM" / "2026/10/17 08:00:00". */
  dateTime(value: string | number | Date, options?: Intl.DateTimeFormatOptions): string;
  /** Date only, in the given `Intl` style. */
  date(value: string | number | Date, options?: Intl.DateTimeFormatOptions): string;
  /** A grouped number, e.g. "12,345". */
  number(value: number, options?: Intl.NumberFormatOptions): string;
}

/**
 * Dates and numbers in the console's language, rather than the browser's.
 *
 * A page whose words are Chinese should not print an English month beside
 * them, nor the reverse; this binds every `toLocale*` call to the language the
 * reader chose. Currency formatting follows the accounting policy in useMoney.
 */
export function useFormatter(): Formatter {
  const intl = INTL_LOCALE[useLocale()];
  return useMemo(
    () => ({
      dateTime: (value, options) => formatDateValue('dateTime', intl, value, options),
      date: (value, options) => formatDateValue('date', intl, value, options),
      number: (value, options) =>
        options === undefined
          ? value.toLocaleString(intl)
          : getNumberFormatter(intl, options).format(value),
    }),
    [intl],
  );
}
