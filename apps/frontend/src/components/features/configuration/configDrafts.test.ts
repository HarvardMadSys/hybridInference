import { describe, expect, it } from 'vitest';

import type { ConfigEntry } from '@/lib/api/config';

import {
  appliesNow,
  buildPatch,
  canMarkSecret,
  draftError,
  errorForKey,
  hasStoredValue,
  isDirty,
  isLocked,
  looksSecret,
  matchesQuery,
  matchingChoice,
  settleDraft,
} from './configDrafts';

function entry(overrides: Partial<ConfigEntry>): ConfigEntry {
  return {
    key: 'SETTING',
    category: 'general',
    description: '',
    type: 'str',
    secret: false,
    required: false,
    missing: false,
    is_set: true,
    value: '',
    default: null,
    source: 'default',
    restart_required: false,
    pending_restart: false,
    environment_ignored: false,
    immutable: false,
    locked: false,
    setup: false,
    choices: [],
    case_sensitive: false,
    applies_when: null,
    one_time: false,
    origin: 'static',
    custom: false,
    invalid: null,
    used_by: [],
    security_relevant: false,
    document: false,
    updated_at: null,
    updated_by: null,
    group: null,
    apply_mode: 'live',
    ...overrides,
  };
}

describe('the PATCH body', () => {
  it('replaces a secret with the typed string and clears it with ""', () => {
    const entries = [
      entry({ key: 'SMTP_PASSWORD', secret: true, value: null }),
      entry({ key: 'SLACK_WEBHOOK_URL', secret: true, value: null }),
    ];

    const { values } = buildPatch(entries, {
      SMTP_PASSWORD: { kind: 'replace', value: 'hunter2' },
      SLACK_WEBHOOK_URL: { kind: 'clear' },
    });

    expect(values).toEqual({ SMTP_PASSWORD: 'hunter2', SLACK_WEBHOOK_URL: '' });
  });

  it('refuses a number field that does not hold its type', () => {
    const entries = [
      entry({ key: 'PORT', type: 'int', value: 25 }),
      entry({ key: 'RATIO', type: 'float', value: 0.5 }),
    ];

    const { values, errors } = buildPatch(entries, {
      PORT: { kind: 'value', value: '2.5' },
      RATIO: { kind: 'value', value: '' },
    });

    expect(values).toEqual({});
    expect(errors).toEqual({ PORT: 'Enter a whole number.', RATIO: 'Enter a number.' });
  });

  it('holds back an edit its editor says is not valid yet, even one at the saved value', () => {
    const catalog = entry({ key: 'MODEL_CATALOG', type: 'text', value: '{"a": 1}' });
    const draft = { kind: 'value' as const, value: '{"a": 1}', error: 'a: Enter a number.' };

    expect(isDirty(catalog, draft)).toBe(true);
    expect(settleDraft(catalog, draft)).toBe(draft);
    expect(draftError(catalog, draft)).toBe('a: Enter a number.');
    expect(buildPatch([catalog], { MODEL_CATALOG: draft })).toEqual({
      values: {},
      errors: { MODEL_CATALOG: 'a: Enter a number.' },
    });
  });

  it('accepts no edit to a setting the backend locked, set or not', () => {
    // The erasure fence already runs on API_KEY_SECRET: its own key is empty
    // and can no longer be set.
    const fence = entry({
      key: 'ERASURE_FENCE_SECRET',
      secret: true,
      immutable: true,
      is_set: false,
      locked: true,
    });

    expect(isLocked(fence)).toBe(true);
    expect(isDirty(fence, { kind: 'replace', value: 'new' })).toBe(false);
    expect(buildPatch([fence], { ERASURE_FENCE_SECRET: { kind: 'replace', value: 'x' } })).toEqual({
      values: {},
      errors: {},
    });
  });
});

const STORED_AT = '2026-10-01T12:00:00Z';

describe('marking a variable secret', () => {
  const stored = {
    secret: false,
    source: 'database' as const,
    is_set: true,
    value: 'v',
    updated_at: STORED_AT,
  };

  it.each(['discovered', 'numbered', 'custom'] as const)(
    'applies to a stored %s variable',
    (origin) => {
      expect(canMarkSecret(entry({ ...stored, origin }))).toBe(true);
    },
  );

  it('applies to a reset row too, which keeps the flag', () => {
    // No value stored: the environment's applies, and the row is a reset.
    expect(
      canMarkSecret(entry({ ...stored, origin: 'discovered', source: 'environment', value: 'e' })),
    ).toBe(true);
  });

  it('does not apply to a built-in setting, whose secret flag is fixed', () => {
    expect(canMarkSecret(entry({ ...stored, origin: 'static' }))).toBe(false);
  });

  it('does not apply to a secret, to a variable with no row, or to a locked setting', () => {
    const variable = { ...stored, origin: 'custom' as const };

    expect(canMarkSecret(entry({ ...variable, secret: true, value: null }))).toBe(false);
    expect(canMarkSecret(entry({ ...variable, source: 'environment', updated_at: null }))).toBe(
      false,
    );
    expect(canMarkSecret(entry({ ...variable, locked: true }))).toBe(false);
  });
});

describe('a stored value', () => {
  it('is not a reset row, nor nothing at all', () => {
    expect(hasStoredValue(entry({ source: 'environment', updated_at: STORED_AT }))).toBe(false);
    expect(hasStoredValue(entry({ source: 'default', updated_at: null }))).toBe(false);
  });
});

describe('grouping and search', () => {
  it('matches the name, description, category and models', () => {
    const provider = entry({
      key: 'ZAI_API_KEY',
      description: 'Zhipu key',
      used_by: ['glm-4.6'],
    });

    expect(matchesQuery(provider, 'zai')).toBe(true);
    expect(matchesQuery(provider, 'zhipu')).toBe(true);
    expect(matchesQuery(provider, 'GLM-4')).toBe(true);
    expect(matchesQuery(provider, 'providers', 'Providers')).toBe(true);
    expect(matchesQuery(provider, 'smtp')).toBe(false);
    // And whatever else a page shows it under, such as a plain name.
    expect(matchesQuery(provider, 'z.ai key', '', ['Z.ai API key'])).toBe(false);
    expect(matchesQuery(provider, 'z.ai api', '', ['Z.ai API key'])).toBe(true);
  });
});

describe('error details', () => {
  it('attributes "KEY: reason" to a key in the batch', () => {
    expect(errorForKey('SMTP_PORT: must be an integer', ['SMTP_PORT'])).toEqual({
      key: 'SMTP_PORT',
      reason: 'must be an integer',
    });
    expect(errorForKey('SMTP_PORT: must be an integer', ['OTHER'])).toBeNull();
    expect(errorForKey('Something went wrong', ['SMTP_PORT'])).toBeNull();
  });

  it('guesses secrets the way the backend does', () => {
    expect(looksSecret('MY_PROVIDER_API_KEY')).toBe(true);
    expect(looksSecret('SLACK_WEBHOOK_URL')).toBe(true);
    expect(looksSecret('MY_PROVIDER_BASE_URL')).toBe(false);
    expect(looksSecret('MY_PROVIDER_TIMEOUT')).toBe(false);
  });

  it.each([
    'MY_PROVIDER_API_KEY',
    'UPSTREAM_TOKEN',
    'SIGNING_SECRET',
    'DB_PASSWORD',
    'TEAMS_WEBHOOK',
    'PRIVATE_PEM',
    'FTP_PASS',
    'SMB_PWD',
    'GCP_CREDENTIAL',
    'SERVICE_CREDENTIALS',
    'BASIC_AUTH',
    'SENTRY_DSN',
    'UPSTREAM_BEARER',
    'CLIENT_CERT',
    'VERTEX_SA_JSON',
    'MINIMAX_SESSION_COOKIE',
  ])("treats %s as secret, as the backend's word list does", (name) => {
    expect(looksSecret(name)).toBe(true);
    // The form upper-cases a name as it is typed; the rule does not depend on it.
    expect(looksSecret(name.toLowerCase())).toBe(true);
  });
});

describe('settings that apply to one choice', () => {
  const provider = entry({
    key: 'EMAIL_PROVIDER',
    value: 'smtp',
    choices: ['smtp', 'cloudflare'],
  });
  const host = entry({
    key: 'SMTP_HOST',
    value: 'mx.test',
    applies_when: { key: 'EMAIL_PROVIDER', values: ['smtp'] },
  });
  const account = entry({
    key: 'CLOUDFLARE_ACCOUNT_ID',
    applies_when: { key: 'EMAIL_PROVIDER', values: ['cloudflare'] },
  });
  const sender = entry({ key: 'SMTP_FROM_EMAIL', value: 'noreply@example.test' });
  const entries = [provider, host, account, sender];

  it('follows the choice as the editor shows it, unsaved edit included', () => {
    expect(appliesNow(host, entries, {})).toBe(true);
    expect(appliesNow(account, entries, {})).toBe(false);
    const cloudflare = { EMAIL_PROVIDER: { kind: 'value', value: 'cloudflare' } } as const;
    expect(appliesNow(host, entries, cloudflare)).toBe(false);
    expect(appliesNow(account, entries, cloudflare)).toBe(true);
    // No condition, or a deciding setting the page does not have: it applies.
    expect(appliesNow(sender, entries, cloudflare)).toBe(true);
    expect(appliesNow(account, [account], {})).toBe(true);
  });

  it('matches a choice as the backend does, ignoring case unless told otherwise', () => {
    const level = entry({ key: 'LOG_LEVEL', choices: ['DEBUG', 'INFO'], case_sensitive: false });
    expect(matchingChoice(level, 'info')).toBe('INFO');
    expect(matchingChoice(level, 'verbose')).toBeUndefined();
    const algorithm = entry({ key: 'JWT_ALGORITHM', choices: ['HS256'], case_sensitive: true });
    expect(matchingChoice(algorithm, 'hs256')).toBeUndefined();
    expect(matchingChoice(algorithm, 'HS256')).toBe('HS256');

    // A deciding setting with no value holds its default.
    const unset = { ...provider, value: null, default: 'smtp' };
    expect(appliesNow(host, [unset, host, account], {})).toBe(true);
    expect(appliesNow(account, [unset, host, account], {})).toBe(false);

    // A deciding setting stored in another case still decides.
    const mode = entry({ key: 'MODE', value: 'FAST', choices: ['fast', 'safe'] });
    const tuned = entry({ key: 'FAST_ONLY', applies_when: { key: 'MODE', values: ['fast'] } });
    expect(appliesNow(tuned, [mode, tuned], {})).toBe(true);
  });
});
