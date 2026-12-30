import { describe, expect, it } from 'vitest';

import { PHONE_COUNTRY_CODES, phoneCountryForNumber } from './phone-countries';

describe('PHONE_COUNTRY_CODES', () => {
  it('covers the full international catalog with unique ISO codes, flags, names, and calling codes', () => {
    expect(PHONE_COUNTRY_CODES.length).toBeGreaterThanOrEqual(240);
    const isos = PHONE_COUNTRY_CODES.map((country) => country.iso);
    expect(new Set(isos).size).toBe(PHONE_COUNTRY_CODES.length);

    for (const country of PHONE_COUNTRY_CODES) {
      expect(country.iso).toMatch(/^[A-Z]{2}$/);
      expect(country.code).toMatch(/^\+\d+$/);
      expect(country.flag.length).toBeGreaterThan(0);
      expect(country.name.length).toBeGreaterThan(0);
    }

    // Representative entries including non-shortlist countries and shared calling codes.
    expect(PHONE_COUNTRY_CODES.find((country) => country.iso === 'US')).toMatchObject({
      code: '+1',
      flag: '🇺🇸',
      name: 'United States',
    });
    expect(PHONE_COUNTRY_CODES.find((country) => country.iso === 'LV')).toMatchObject({
      code: '+371',
      flag: '🇱🇻',
      name: 'Latvia',
    });
  });

  it('prefers the longest matching calling code and preserves the selected shared-code country', () => {
    expect(phoneCountryForNumber('+14155550123', 'GB')?.iso).toBe('US');
    expect(phoneCountryForNumber('+14165550123', 'CA')?.iso).toBe('CA');
    expect(phoneCountryForNumber('+447911123456', 'US')?.iso).toBe('GB');
    expect(phoneCountryForNumber('+37121234567', 'US')?.iso).toBe('LV');
    expect(phoneCountryForNumber('+8613812345678', 'US')?.iso).toBe('CN');
    expect(phoneCountryForNumber('+80012345678', 'CN')).toBeUndefined();
  });
});
