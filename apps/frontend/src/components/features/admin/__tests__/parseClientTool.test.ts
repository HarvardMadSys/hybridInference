import { describe, expect, it } from 'vitest';

import { parseClientTool } from '@/components/features/admin/RequestsTab';

describe('parseClientTool', () => {
  it('returns null for empty / missing user agents', () => {
    expect(parseClientTool(null)).toBeNull();
    expect(parseClientTool(undefined)).toBeNull();
    expect(parseClientTool('')).toBeNull();
    expect(parseClientTool('   ')).toBeNull();
  });

  it('still recognizes the official OpenAI Python SDK user agent', () => {
    expect(parseClientTool('OpenAI/Python 1.40.0')).toBe('openai-python');
    expect(parseClientTool('openai-python/1.0.0')).toBe('openai-python');
  });

  it('falls back to the leading token for unknown slash-delimited agents', () => {
    expect(parseClientTool('myagent/1.0.0')).toBe('myagent');
  });
});
