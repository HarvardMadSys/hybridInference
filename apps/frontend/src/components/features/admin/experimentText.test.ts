import { describe, expect, it } from 'vitest';

import {
  DECLINE_REASON_LABELS,
  formatInterval,
  formatMs,
  formatPercent,
  formatPoints,
  formatSigned,
  formatTps,
  formatUsd,
  labelOf,
  surfacesLabel,
  variantLabel,
} from './experimentText';

describe('experimentText', () => {
  it('names a known code, and shows an unknown one as sent', () => {
    expect(labelOf(DECLINE_REASON_LABELS, 'daily_budget')).toBe('Daily budget reached');
    expect(labelOf(DECLINE_REASON_LABELS, 'rerouted')).toBe('Small call rerouted');
    expect(labelOf(DECLINE_REASON_LABELS, 'from_a_newer_gateway')).toBe('from_a_newer_gateway');
    expect(labelOf(DECLINE_REASON_LABELS, null)).toBe('—');
  });

  it('names a variant of a kind this release does not know by its kind', () => {
    const variant = { kind: 'gateway', target: null } as unknown as Parameters<
      typeof variantLabel
    >[0];
    expect(variantLabel(variant, 'glm')).toBe('gateway');
  });

  it('names the APIs an experiment copies, in the order the console lists them', () => {
    const every = ['chat', 'completions', 'messages', 'responses'];
    expect(surfacesLabel(['responses', 'messages', 'chat', 'completions'], every)).toBe(
      'Every API',
    );
    expect(surfacesLabel(['responses', 'messages', 'chat'], every)).toBe(
      'Chat completions, Messages, Responses',
    );
    expect(surfacesLabel(['embeddings', 'chat'], every)).toBe('Chat completions, embeddings');
    expect(surfacesLabel([], every)).toBe('—');
  });

  it('formats shares, differences in points, durations and costs', () => {
    expect(formatPercent(0.05)).toBe('5%');
    expect(formatPercent(0.0125)).toBe('1.25%');
    expect(formatPercent(0.0004)).toBe('0.04%');
    expect(formatPercent(0.9667)).toBe('96.7%');
    expect(formatPercent(null)).toBe('—');
    expect(formatPoints(-0.0556)).toBe('-5.6 pp');
    expect(formatPoints(0.02)).toBe('+2.0 pp');
    expect(formatMs(1234.4)).toBe('1,234 ms');
    expect(formatMs(12_345)).toBe('12.3 s');
    expect(formatTps(41.26)).toBe('41.3 tok/s');
    expect(formatTps(1234.4)).toBe('1,234 tok/s');
    expect(formatUsd(0.000123)).toBe('$0.000123');
    expect(formatUsd(0.42)).toBe('$0.4200');
    expect(formatUsd(12)).toBe('$12.00');
  });

  it('signs a difference and its interval in the measurement’s unit', () => {
    expect(formatSigned(310, formatMs)).toBe('+310 ms');
    expect(formatSigned(-42, formatMs)).toBe('−42 ms');
    expect(formatSigned(0, formatMs)).toBe('0 ms');
    expect(formatInterval(-20, 35, formatMs)).toBe('−20 ms to +35 ms');
    expect(formatInterval(null, 35, formatMs)).toBe('—');
  });
});
