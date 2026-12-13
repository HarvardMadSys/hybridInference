import { describe, expect, it } from 'vitest';

import type { HistoryMessage } from './turns';
import { formatHistory, resolveToolCall, selectedTools, wireName } from './tools';

const CALL = {
  id: 'call-1',
  name: 'search_web',
  mcpName: 'search web',
  arguments: '{"q":"x"}',
  status: 'done' as const,
  result: 'found it',
  serverUrl: 'https://mcp.example/mcp',
};

describe('wireName', () => {
  it('keeps valid characters and replaces the rest', () => {
    expect(wireName('search web')).toBe('search_web');
    expect(wireName('a.b/c')).toBe('a_b_c');
    expect(wireName('')).toBe('tool');
  });
});

describe('formatHistory', () => {
  it('leaves plain messages and unresolved calls alone', () => {
    const plain: HistoryMessage[] = [
      { role: 'user', content: 'q' },
      { role: 'assistant', content: 'a' },
    ];
    expect(formatHistory('chat', plain)).toEqual([
      { role: 'user', content: 'q' },
      { role: 'assistant', content: 'a' },
    ]);
    const unresolved: HistoryMessage[] = [
      { role: 'user', content: 'q' },
      { role: 'assistant', content: '', toolCalls: [{ ...CALL, status: undefined }] },
    ];
    expect(formatHistory('messages', unresolved)).toEqual([{ role: 'user', content: 'q' }]);
  });
});

describe('selectedTools', () => {
  const servers = [
    {
      id: 's1',
      url: 'https://mcp.example/mcp',
      headers: { Authorization: 'Bearer x' },
      tools: [{ name: 'search', inputSchema: { type: 'object' } }],
    },
  ];

  it('ignores a selection whose tool or server is gone', () => {
    expect(selectedTools(servers, [{ serverId: 's1', name: 'missing' }])).toEqual([]);
    expect(selectedTools([], [{ serverId: 's1', name: 'search' }])).toEqual([]);
  });

  it('gives same-named tools on different servers distinct wire names', () => {
    const two = [
      ...servers,
      {
        id: 's2',
        url: 'https://other.example/mcp',
        headers: {},
        tools: [{ name: 'search', inputSchema: { type: 'object' } }],
      },
    ];
    const selected = selectedTools(two, [
      { serverId: 's1', name: 'search' },
      { serverId: 's2', name: 'search' },
    ]);
    expect(selected.map((tool) => tool.wire)).toEqual(['search', 'search_2']);
    expect(resolveToolCall({ id: 'c', name: 'search_2', arguments: '{}' }, selected)).toMatchObject(
      { serverUrl: 'https://other.example/mcp', mcpName: 'search' },
    );
  });
});

describe('failed tool calls', () => {
  const failed = {
    ...CALL,
    status: 'error' as const,
    result: undefined,
    error: 'upstream rejected the arguments',
  };

  it('keeps the error content so the model can correct its arguments', () => {
    const history: HistoryMessage[] = [
      { role: 'user', content: 'q' },
      { role: 'assistant', content: '', toolCalls: [failed] },
    ];
    expect(formatHistory('chat', history)).toMatchObject([
      {},
      {},
      { role: 'tool', tool_call_id: 'call-1', content: 'upstream rejected the arguments' },
    ]);
    expect(formatHistory('messages', history)).toMatchObject([
      {},
      {},
      {
        role: 'user',
        content: [
          {
            type: 'tool_result',
            tool_use_id: 'call-1',
            content: 'upstream rejected the arguments',
            is_error: true,
          },
        ],
      },
    ]);
  });
});

describe('unrun tool calls in history', () => {
  it('does not emit an empty assistant after filtering', () => {
    const history: HistoryMessage[] = [
      { role: 'user', content: 'q' },
      {
        role: 'assistant',
        content: '',
        toolCalls: [{ id: 'c1', name: 'search', arguments: '{}', complete: true }],
      },
    ];
    expect(formatHistory('messages', history)).toEqual([{ role: 'user', content: 'q' }]);
  });
});
