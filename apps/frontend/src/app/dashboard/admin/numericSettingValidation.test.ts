import { describe, expect, it } from 'vitest';

import { validateNumericSettingInput } from './numericSettingValidation';

describe('validateNumericSettingInput', () => {
  it('rejects empty input', () => {
    const r = validateNumericSettingInput('', { integer: true });
    expect(r.ok).toBe(false);
  });

  it('rejects non-numeric input', () => {
    const r = validateNumericSettingInput('abc', { integer: true });
    expect(r.ok).toBe(false);
  });

  it('accepts boundary values', () => {
    expect(validateNumericSettingInput('1', { min: 1, max: 10, integer: true }).ok).toBe(true);
    expect(validateNumericSettingInput('10', { min: 1, max: 10, integer: true }).ok).toBe(true);
  });
});
