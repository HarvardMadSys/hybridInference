import { describe, expect, it } from 'vitest';

import type { ConsoleBatch } from '@/lib/api/batches';

import { pauseText } from './batchText';

describe('pauseText', () => {
  const english = (_slot: string, fallback: string) => fallback;
  const paused = (reason: string) =>
    ({ paused_until: 1_790_000_000, paused_reason: reason }) as ConsoleBatch;

  it("names the key's own budget, apart from the account's quota", () => {
    expect(pauseText(paused('key_budget'), english)).toMatch(
      /^Paused: the API key this batch runs under has spent its budget\./,
    );
    expect(pauseText(paused('quota'), english)).toMatch(/^Paused: your daily quota is spent\./);
    expect(pauseText(paused('monthly_quota'), english)).toMatch(
      /^Paused: your monthly quota is spent\./,
    );
  });

  it("names a project's budget and the account's, apart from the key's", () => {
    expect(pauseText(paused('project_budget'), english)).toMatch(
      /^Paused: the project this batch runs under has spent its budget\./,
    );
    expect(pauseText(paused('account_budget'), english)).toMatch(
      /^Paused: the account this batch runs under has spent its quota\./,
    );
  });

  it('says that the organization of the owner is suspended, and when it is checked again', () => {
    const text = pauseText(paused('organization_suspended'), english);
    expect(text).toMatch(/^Paused: your organization is suspended\. It is checked again after /);
    expect(text).toMatch(/it continues when a platform administrator restores the organization\.$/);
  });

  it('is nothing for a batch that is not paused', () => {
    expect(pauseText({ paused_until: null } as ConsoleBatch, english)).toBeNull();
  });
});
