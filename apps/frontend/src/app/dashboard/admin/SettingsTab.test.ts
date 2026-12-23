import { describe, expect, it } from 'vitest';

import { validateSignupDomainInput } from './signupDomainValidation';

describe('validateSignupDomainInput', () => {
  it('rejects empty input', () => {
    const r = validateSignupDomainInput('');
    expect(r.ok).toBe(false);
  });

  it('rejects bare *. with no suffix', () => {
    const r = validateSignupDomainInput('*.');
    expect(r.ok).toBe(false);
  });

  it.each([
    ['no-tld'],
    ['acme@com'],
    ['ac me.com'],
    ['*acme.com'],
    ['acme.*'],
    ['x.123'],
    ['bücher'],
    ['bücher.de/path'],
    ['bücher.de:80'],
    ['bücher..de'],
  ])('rejects malformed input %s', (value) => {
    const r = validateSignupDomainInput(value);
    expect(r.ok).toBe(false);
  });

  it.each([
    ['Bücher.de', 'xn--bcher-kva.de', false],
    ['*.bücher.de', 'xn--bcher-kva.de', true],
    ['例子.中国', 'xn--fsqu00a.xn--fiqs8s', false],
    ['xn--fsqu00a.xn--fiqs8s', 'xn--fsqu00a.xn--fiqs8s', false],
  ])('takes %s as the gateway stores it', (value, domain, isWildcard) => {
    expect(validateSignupDomainInput(value)).toEqual({ ok: true, domain, isWildcard });
  });
});
