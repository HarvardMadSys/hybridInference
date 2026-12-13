import { describe, expect, it } from 'vitest';

import type { ConfigEntry } from '@/lib/api/config';
import { APIError } from '@/lib/utils/errors';

import {
  emailFieldEntry,
  emailTestFailureMessage,
  savedEmailStatus,
  senderWarning,
} from './emailDeliveryDrafts';

function entry(overrides: Partial<ConfigEntry>): ConfigEntry {
  return {
    key: 'SETTING',
    category: 'email',
    description: 'From the backend.',
    type: 'str',
    secret: false,
    required: false,
    missing: false,
    is_set: true,
    value: '',
    default: null,
    source: 'database',
    restart_required: false,
    pending_restart: false,
    environment_ignored: false,
    immutable: false,
    setup: true,
    custom: false,
    invalid: null,
    used_by: [],
    updated_at: null,
    updated_by: null,
    locked: false,
    choices: [],
    case_sensitive: false,
    applies_when: null,
    one_time: false,
    origin: 'static',
    security_relevant: false,
    document: false,
    group: null,
    apply_mode: 'live',
    ...overrides,
  };
}

const SMTP = { key: 'EMAIL_PROVIDER', values: ['smtp'] };
const CLOUDFLARE = { key: 'EMAIL_PROVIDER', values: ['cloudflare'] };
const SES = { key: 'EMAIL_PROVIDER', values: ['tencent_ses'] };

function provider(value: string | null, choices = ['smtp', 'cloudflare']): ConfigEntry {
  return entry({
    key: 'EMAIL_PROVIDER',
    value,
    default: 'smtp',
    choices,
    is_set: value !== null,
  });
}

function category(saved: string | null): ConfigEntry[] {
  return [
    provider(saved, ['smtp', 'cloudflare', 'tencent_ses']),
    entry({ key: 'SMTP_HOST', value: 'mx.test', applies_when: SMTP }),
    entry({ key: 'SMTP_USER', value: '', is_set: false, applies_when: SMTP }),
    entry({ key: 'SMTP_PASSWORD', secret: true, value: null, is_set: true, applies_when: SMTP }),
    entry({ key: 'CLOUDFLARE_ACCOUNT_ID', value: 'abc', applies_when: CLOUDFLARE }),
    entry({
      key: 'CLOUDFLARE_EMAIL_API_TOKEN',
      secret: true,
      value: null,
      applies_when: CLOUDFLARE,
    }),
    entry({ key: 'TENCENT_SES_FROM_EMAIL', value: '', is_set: false, applies_when: SES }),
    entry({ key: 'SMTP_FROM_EMAIL', value: 'hello@example.test' }),
    entry({ key: 'SMTP_FROM_NAME', value: 'Example' }),
  ];
}

describe('the saved status', () => {
  it("lists an extension's missing settings by key, and claims nothing otherwise", () => {
    const missing = category('tencent_ses').map((item) =>
      item.key === 'TENCENT_SES_FROM_EMAIL' ? { ...item, missing: true, required: true } : item,
    );

    expect(savedEmailStatus(missing)).toEqual({
      kind: 'incomplete',
      provider: 'tencent_ses',
      missing: ['TENCENT_SES_FROM_EMAIL'],
    });
    expect(savedEmailStatus(category('tencent_ses'))).toEqual({
      kind: 'unknown',
      provider: 'tencent_ses',
    });
  });

  it('reads the saved choice, not an unsaved one', () => {
    // Nothing here depends on drafts: the status is about what sends now.
    expect(savedEmailStatus(category(null))?.provider).toBe('smtp');
  });
});

describe('the sender warning', () => {
  const sender = (value: string) => [
    provider('smtp'),
    entry({ key: 'SMTP_FROM_EMAIL', value, default: 'noreply@localhost' }),
  ];

  it("leaves an extension's own sender alone", () => {
    expect(senderWarning(sender('noreply@localhost'), {}, 'tencent_ses')).toBeNull();
  });
});

describe('the names the card shows', () => {
  it('replaces a built-in description and keeps an extension one', () => {
    const host = entry({ key: 'SMTP_HOST', description: 'Required while public signup…' });
    const region = entry({ key: 'TENCENT_SES_REGION', description: 'Tencent SES region.' });

    expect(emailFieldEntry(host, 'smtp').description).toMatch(/^Your mail server's host name/);
    expect(emailFieldEntry(region, 'tencent_ses').description).toBe('Tencent SES region.');
  });
});

describe('a failed test', () => {
  it('explains a rate limit and an answer without a sentence', () => {
    expect(emailTestFailureMessage(new APIError('RATE_LIMIT_EXCEEDED', 'x', 429))).toMatch(
      /^Wait a few seconds/,
    );
    expect(emailTestFailureMessage(new APIError('HTTP_502', 'HTTP 502: Bad Gateway', 502))).toMatch(
      /^The test email could not be sent/,
    );
    expect(emailTestFailureMessage(new TypeError('Failed to fetch'))).toMatch(
      /^The test email could not be sent/,
    );
  });
});
