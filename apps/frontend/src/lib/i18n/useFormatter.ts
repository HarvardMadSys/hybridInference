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

const dateFormatters = new Map<string, Intl.DateTimeFormat>();
const numberFormatters = new Map<string, Intl.NumberFormat>();

function hasAnyDefinedKey(
  options: Intl.DateTimeFormatOptions | undefined,
  keys: ReadonlyArray<keyof Intl.DateTimeFormatOptions>,
): boolean {
  if (!options) return false;
  return keys.some((key) => options[key] !== undefined);
}

function getDateFormatter(
  mode: 'dateTime' | 'date',
  locale: string,
  options?: Intl.DateTimeFormatOptions,
): Intl.DateTimeFormat {
  let effective = options;
  if (mode === 'dateTime') {
    if (!hasAnyDefinedKey(options, DATE_TIME_OPTION_KEYS)) {
      effective = { ...options, ...DEFAULT_DATE_TIME_OPTIONS };
    }
  } else {
    if (options?.timeStyle !== undefined) {
      throw new TypeError("Invalid option 'timeStyle' for date-only formatting");
    }
    if (!hasAnyDefinedKey(options, DATE_OPTION_KEYS)) {
      effective = { ...options, ...DEFAULT_DATE_OPTIONS };
    }
  }
  const key = `${mode} ${locale} ${effective ? JSON.stringify(effective) : ''}`;
  let formatter = dateFormatters.get(key);
  if (!formatter) {
    formatter = new Intl.DateTimeFormat(locale, effective);
    dateFormatters.set(key, formatter);
  }
  return formatter;
}

function getNumberFormatter(locale: string, options?: Intl.NumberFormatOptions): Intl.NumberFormat {
  const key = `${locale} ${options ? JSON.stringify(options) : ''}`;
  let formatter = numberFormatters.get(key);
  if (!formatter) {
    formatter = new Intl.NumberFormat(locale, options);
    numberFormatters.set(key, formatter);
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
  return getDateFormatter(mode, locale, options).format(parsed);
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
      number: (value, options) => getNumberFormatter(intl, options).format(value),
    }),
    [intl],
  );
}
