import { describe, expect, it } from 'vitest';

import { PROVIDER_SLUG_PATTERN, canonicalBaseUrl, slugify, typedSlug } from './providerFields';

/** A `pattern` attribute as a browser compiles it: the whole value, with the `v` flag. */
function asPattern(pattern: string, flags = 'v') {
  return new RegExp(`^(?:${pattern})$`, flags);
}

describe('PROVIDER_SLUG_PATTERN', () => {
  it('compiles with the v flag, as browsers compile a pattern attribute', () => {
    expect(() => asPattern(PROVIDER_SLUG_PATTERN)).not.toThrow();
    // Unescaped, the `-` is invalid there, and the browser drops the whole check.
    expect(() => asPattern('[a-z0-9][a-z0-9_-]{0,63}')).toThrow(SyntaxError);
  });

  // `u` is how browsers without the `v` flag compile it.
  it.each(['v', 'u'])('takes the slugs the gateway takes, with the %s flag', (flags) => {
    const slug = asPattern(PROVIDER_SLUG_PATTERN, flags);
    expect(slug.test('lab_gpu-1')).toBe(true);
    expect(slug.test('a'.repeat(64))).toBe(true);
    for (const refused of ['-lab', '_lab', 'Lab', 'a'.repeat(65)]) {
      expect(slug.test(refused), refused).toBe(false);
    }
  });
});

describe('slugify', () => {
  it('makes a slug of a display name', () => {
    expect(slugify('Lab GPU')).toBe('lab_gpu');
    expect(slugify('  Lab GPU (A100)  ')).toBe('lab_gpu_a100');
  });

  it('leaves no _ or - at either end', () => {
    expect(slugify('_lab_')).toBe('lab');
    expect(slugify('Lab GPU!')).toBe('lab_gpu');
    expect(slugify('-Lab GPU-')).toBe('lab_gpu');
    expect(slugify('Lab GPU -')).toBe('lab_gpu');
  });

  it('keeps at most 64 characters, still with no _ or - at the end', () => {
    expect(slugify('a'.repeat(70))).toBe('a'.repeat(64));
    expect(slugify(`${'a'.repeat(63)} b`)).toBe('a'.repeat(63));
  });

  it('makes only slugs the gateway takes', () => {
    const slug = asPattern(PROVIDER_SLUG_PATTERN);
    for (const name of ['-Lab', '_Lab GPU_', 'Lab GPU -', `${'a'.repeat(63)}-b`, 'Über GPU']) {
      expect(slug.test(slugify(name)), name).toBe(true);
    }
  });
});

describe('typedSlug', () => {
  it('keeps a trailing _ or -, which the next keystroke continues', () => {
    expect(typedSlug('lab_')).toBe('lab_');
    expect(typedSlug('lab-')).toBe('lab-');
    expect(typedSlug('Lab ')).toBe('lab_');
    // A slug made in one go drops it.
    expect(slugify('lab_')).toBe('lab');
  });

  it('drops a leading _ or -, which no slug starts with', () => {
    expect(typedSlug('_lab')).toBe('lab');
    expect(typedSlug('-lab')).toBe('lab');
    expect(typedSlug(' lab')).toBe('lab');
  });

  it('lower-cases, writes other characters as _, and keeps at most 64', () => {
    expect(typedSlug('Lab GPU')).toBe('lab_gpu');
    expect(typedSlug('a'.repeat(70))).toBe('a'.repeat(64));
  });
});

describe('canonicalBaseUrl', () => {
  it('reads a Base URL without a scheme as https, as the gateway does', () => {
    expect(canonicalBaseUrl('10.0.0.5:8000/v1')).toBe('https://10.0.0.5:8000/v1');
  });

  it('lower-cases the scheme and host, and keeps the path as written', () => {
    expect(canonicalBaseUrl('HTTP://GPU.Example.COM:8000/V1')).toBe(
      'http://gpu.example.com:8000/V1',
    );
  });

  it('drops a trailing /', () => {
    expect(canonicalBaseUrl('http://gpu.example.com:8000/v1/')).toBe(
      'http://gpu.example.com:8000/v1',
    );
    expect(canonicalBaseUrl('http://gpu.example.com:8000/')).toBe('http://gpu.example.com:8000');
  });

  it('names one server the same however it is written', () => {
    expect(canonicalBaseUrl('gpu.example.com:8000/v1/')).toBe(
      canonicalBaseUrl(' HTTPS://GPU.example.com:8000/v1 '),
    );
  });

  it('returns null for what is not a URL', () => {
    expect(canonicalBaseUrl('')).toBeNull();
    expect(canonicalBaseUrl('   ')).toBeNull();
    expect(canonicalBaseUrl('http://')).toBeNull();
    expect(canonicalBaseUrl('gpu server:8000')).toBeNull();
  });
});
