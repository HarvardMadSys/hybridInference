import { describe, expect, it } from 'vitest';

import { parseClientTool } from '@/components/features/admin/RequestsTab';

describe('parseClientTool', () => {
  it('recognises every name Codex sends', () => {
    for (const ua of [
      'codex_cli_rs/0.160.0 (Linux)',
      'codex-tui/0.160.0 (Pop!_OS 22.04)',
      'Codex Desktop/1.2.3 (Mac OS)',
      'codex-cli/0.1',
    ]) {
      expect(parseClientTool(ua), ua).toBe('codex');
    }
  });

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
    expect(parseClientTool('codexium/1.0.0')).toBe('codexium');
  });
});
