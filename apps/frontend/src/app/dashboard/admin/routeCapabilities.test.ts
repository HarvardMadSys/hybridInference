import { describe, expect, it } from 'vitest';

import type { RouteCapabilities } from '@/lib/api/admin';

import {
  capabilityChanges,
  capabilityDefaultsLabel,
  capabilityDraftFrom,
  describeCapabilities,
  describeEffortMap,
  readCapabilityDraft,
  readEffortRows,
  sameCapabilities,
  sameCapabilityDraft,
  sameEffortMap,
} from './routeCapabilities';

const baseCapabilities: RouteCapabilities = {
  context_length: 131072,
  max_output_length: 8192,
  input_modalities: ['text', 'image'],
  supports_tools: true,
  reasoning_effort_map: { low: 'low', high: 'xhigh' },
};

describe('routeCapabilities pure helpers', () => {
  it('describes capabilities and default sources cleanly', () => {
    expect(describeCapabilities(baseCapabilities)).toBe(
      '131,072 context · 8,192 output · text and images · tools · effort low, high',
    );
    expect(
      describeCapabilities({
        context_length: 32768,
        max_output_length: 4096,
        input_modalities: ['text'],
        supports_tools: false,
      }),
    ).toBe('32,768 context · 4,096 output · text only · no tools');
    expect(capabilityDefaultsLabel({ source: 'runtime' })).toBe(
      'Default from when this route was added',
    );
    expect(capabilityDefaultsLabel({ source: 'yaml' })).toBe('Default from model catalog');
    expect(capabilityDefaultsLabel({ source: 'override' })).toBe('Default from model catalog');
  });

  it('compares capabilities and effort maps with implied text modality and key order', () => {
    expect(
      sameCapabilities(baseCapabilities, {
        ...baseCapabilities,
        input_modalities: ['image'],
      }),
    ).toBe(true);
    expect(
      sameCapabilities(baseCapabilities, {
        ...baseCapabilities,
        reasoning_effort_map: { high: 'xhigh', low: 'low' },
      }),
    ).toBe(false);
    expect(sameEffortMap(null, {})).toBe(true);
    expect(describeEffortMap({ low: 'low', high: 'max' })).toBe('low → low, high → max');
    expect(describeEffortMap(null)).toBe('No mapping');
  });

  it('parses, compares, and diffs capability drafts and effort rows', () => {
    const draft = capabilityDraftFrom(baseCapabilities);
    expect(readCapabilityDraft(draft).payload).toEqual(baseCapabilities);
    expect(
      sameCapabilityDraft(draft, {
        ...draft,
        contextLength: '0131072',
        effortRows: [...draft.effortRows, { publicLevel: ' ', upstreamLevel: '' }],
      }),
    ).toBe(true);
    expect(
      readEffortRows([
        { publicLevel: 'high', upstreamLevel: 'high' },
        { publicLevel: 'high', upstreamLevel: 'max' },
      ]).error,
    ).toBe('Public level "high" is listed twice.');
    expect(
      capabilityChanges(baseCapabilities, {
        ...baseCapabilities,
        max_output_length: 16384,
        supports_tools: false,
      }),
    ).toEqual([
      { label: 'Max output', before: '8,192 tokens', after: '16,384 tokens' },
      { label: 'Tool calling', before: 'Supported', after: 'Not supported' },
    ]);
  });
});
