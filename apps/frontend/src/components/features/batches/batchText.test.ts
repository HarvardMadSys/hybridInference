import { describe, expect, it } from 'vitest';

import type { ConsoleBatch } from '@/lib/api/batches';
import type { Formatter } from '@/lib/i18n/useFormatter';

import { formatTime, pauseText } from './batchText';

const formatter = (locale: string): Formatter => ({
  dateTime: (value, options) => new Date(value).toLocaleString(locale, options),
  date: (value, options) => new Date(value).toLocaleDateString(locale, options),
  number: (value, options) => value.toLocaleString(locale, options),
});

describe('pauseText', () => {
  const english = (_slot: string, fallback: string) => fallback;
  const paused = (reason: string) =>
    ({ paused_until: 1_790_000_000, paused_reason: reason }) as ConsoleBatch;

  it("names the key's own budget, apart from the account's quota", () => {
    expect(pauseText(paused('key_budget'), english, formatter('en-US'))).toMatch(
      /^Paused: the API key this batch runs under has spent its budget\./,
    );
    expect(pauseText(paused('quota'), english, formatter('en-US'))).toMatch(
      /^Paused: your daily quota is spent\./,
    );
    expect(pauseText(paused('monthly_quota'), english, formatter('en-US'))).toMatch(
      /^Paused: your monthly quota is spent\./,
    );
  });

  it("names a project's budget and the account's, apart from the key's", () => {
    expect(pauseText(paused('project_budget'), english, formatter('en-US'))).toMatch(
      /^Paused: the project this batch runs under has spent its budget\./,
    );
    expect(pauseText(paused('account_budget'), english, formatter('en-US'))).toMatch(
      /^Paused: the account this batch runs under has spent its quota\./,
    );
  });

  it('says that the organization of the owner is suspended, and when it is checked again', () => {
    const text = pauseText(paused('organization_suspended'), english, formatter('en-US'));
    expect(text).toMatch(/^Paused: your organization is suspended\. It is checked again after /);
    expect(text).toMatch(/it continues when a platform administrator restores the organization\.$/);
  });

  it('is nothing for a batch that is not paused', () => {
    expect(
      pauseText({ paused_until: null } as ConsoleBatch, english, formatter('en-US')),
    ).toBeNull();
  });

  it("writes the time in the console's language, not the browser's", () => {
    const chinese = new Date(1_790_000_000_000).toLocaleString('zh-CN');
    expect(formatTime(1_790_000_000, formatter('zh-CN'))).toBe(chinese);
    expect(pauseText(paused('quota'), english, formatter('zh-CN'))).toContain(`after ${chinese};`);
  });
});
