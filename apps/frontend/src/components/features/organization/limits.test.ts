import { describe, expect, it } from 'vitest';
import { ORGANIZATION_LIMIT_MAX_USD, parseLimit, readLimit } from './limits';

describe('a typed limit', () => {
  it('is an amount of zero or more, nothing, or not a limit at all', () => {
    expect(parseLimit('80')).toBe(80);
    expect(parseLimit(' 12.5 ')).toBe(12.5);
    expect(parseLimit('0')).toBe(0);
    expect(parseLimit('12.3456')).toBe(12.3456);
    expect(parseLimit('')).toBeNull();
    expect(parseLimit('   ')).toBeNull();
    expect(parseLimit('-1')).toBeUndefined();
    expect(parseLimit('ten')).toBeUndefined();
    expect(parseLimit('Infinity')).toBeUndefined();
  });
});

describe('a limit field, read for a save', () => {
  it('says what is wrong with an amount that cannot be saved', () => {
    expect(readLimit('eighty', 80, 'USD', 1000)).toEqual({ problem: 'invalid' });
    expect(readLimit('80.12345', 80, 'USD', 1000)).toEqual({ problem: 'invalid' });
    expect(readLimit('1000.01', 80, 'USD', 1000)).toEqual({ problem: 'above' });
    // The limit of the organization is the nearer bound, so it is the one named.
    expect(readLimit('1000000', 80, 'USD', 1000)).toEqual({ problem: 'above' });
  });

  it('has no ceiling without a limit of the organization, but the bound of the gateway in USD', () => {
    expect(readLimit('5000', 80, 'USD', null)).toEqual({ amount: 5000, changed: true });
    expect(readLimit('999999.9999', 80, 'USD', null)).toEqual({
      amount: 999999.9999,
      changed: true,
    });
    expect(readLimit('1000000', 80, 'USD', null)).toEqual({ problem: 'invalid' });
    // The gateway bounds the USD equivalent of an amount in another currency.
    expect(readLimit('1000000', 500, 'CNY', null)).toEqual({ amount: 1000000, changed: true });
  });
});

describe('the highest limit the gateway takes in USD', () => {
  it('is that of a member by default, and higher for an organization', () => {
    expect(readLimit('2000000', null, 'USD', null)).toEqual({ problem: 'invalid' });
    expect(readLimit('2000000', null, 'USD', null, ORGANIZATION_LIMIT_MAX_USD)).toEqual({
      amount: 2_000_000,
      changed: true,
    });
    expect(readLimit('10000000000', null, 'USD', null, ORGANIZATION_LIMIT_MAX_USD)).toEqual({
      problem: 'invalid',
    });
  });
});
