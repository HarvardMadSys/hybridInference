import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import {
  AUTH_NEXT_LIFETIME_MS,
  AUTH_NEXT_STORAGE_KEY,
  forgetAuthNext,
  loginHref,
  recallAuthNext,
  rememberAuthNext,
  signupHref,
} from './authNext';

class FakeStorage {
  private readonly store = new Map<string, string>();
  getItem(key: string): string | null {
    return this.store.get(key) ?? null;
  }
  setItem(key: string, value: string): void {
    this.store.set(key, String(value));
  }
  removeItem(key: string): void {
    this.store.delete(key);
  }
  clear(): void {
    this.store.clear();
  }
}

const CONSENT = '/authorize/key?callback_url=https%3A%2F%2Fagent.example.org%2Fcb&code_challenge=x';

beforeEach(() => {
  const localStorage = new FakeStorage();
  vi.stubGlobal('Storage', FakeStorage);
  vi.stubGlobal('window', { localStorage });
});

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe('remembering where a sign-up leads', () => {
  it('gives back the internal path it was given', () => {
    rememberAuthNext(CONSENT);

    expect(recallAuthNext()).toBe(CONSENT);
  });

  it.each(['https://evil.test/phish', '/\n/evil.test/phish', null])(
    'keeps nothing for %j',
    (path) => {
      rememberAuthNext(path);

      expect(window.localStorage.getItem(AUTH_NEXT_STORAGE_KEY)).toBeNull();
      expect(recallAuthNext()).toBeNull();
    },
  );

  it('forgets a destination older than a verification link', () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-11-28T00:00:00Z'));
    rememberAuthNext(CONSENT);

    vi.setSystemTime(Date.now() + AUTH_NEXT_LIFETIME_MS + 1);

    expect(recallAuthNext()).toBeNull();
    expect(window.localStorage.getItem(AUTH_NEXT_STORAGE_KEY)).toBeNull();
  });

  it('does not trust what storage holds: an off-site path is refused on the way out', () => {
    window.localStorage.setItem(
      AUTH_NEXT_STORAGE_KEY,
      JSON.stringify({ path: '//evil.test/phish', at: Date.now() }),
    );

    expect(recallAuthNext()).toBeNull();
  });

  it('ignores a value it cannot read', () => {
    window.localStorage.setItem(AUTH_NEXT_STORAGE_KEY, 'not json');

    expect(recallAuthNext()).toBeNull();
  });

  it('carries on when storage refuses', () => {
    vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => {
      throw new Error('QuotaExceededError');
    });

    expect(() => rememberAuthNext(CONSENT)).not.toThrow();
    expect(recallAuthNext()).toBeNull();
  });

  it('can be forgotten', () => {
    rememberAuthNext(CONSENT);
    forgetAuthNext();

    expect(recallAuthNext()).toBeNull();
  });
});

describe('links that carry next', () => {
  it('carries an internal path, encoded', () => {
    expect(loginHref(CONSENT)).toBe(`/login?next=${encodeURIComponent(CONSENT)}`);
    expect(signupHref(CONSENT)).toBe(`/signup?next=${encodeURIComponent(CONSENT)}`);
  });

  it('stays bare without one, or for an off-site one', () => {
    expect(loginHref(null)).toBe('/login');
    expect(signupHref(undefined)).toBe('/signup');
    expect(loginHref('https://evil.test/phish')).toBe('/login');
    expect(signupHref('//evil.test')).toBe('/signup');
  });
});
