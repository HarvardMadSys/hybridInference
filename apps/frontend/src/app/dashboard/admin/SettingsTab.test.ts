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

  it.each([['no-tld'], ['acme@com'], ['ac me.com'], ['*acme.com'], ['acme.*'], ['x.123']])(
    'rejects malformed input %s',
    (value) => {
      const r = validateSignupDomainInput(value);
      expect(r.ok).toBe(false);
    },
  );
});
