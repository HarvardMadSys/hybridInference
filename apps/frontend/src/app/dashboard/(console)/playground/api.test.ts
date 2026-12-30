import { describe, expect, it } from 'vitest';

import {
  CODE_LANGUAGES,
  buildCode,
  buildRequest,
  parseStreamEvent,
  type RequestOptions,
} from './api';

const OPTIONS: RequestOptions = {
  model: 'glm-4.6',
  history: [
    { role: 'user', content: 'hi' },
    { role: 'assistant', content: 'hello' },
  ],
  systemPrompt: 'Be terse.',
  temperature: 0.5,
  maxTokens: 512,
  reasoningEffort: null,
  provider: 'glm-4.6:zai-api',
};

describe('buildRequest', () => {
  it('moves the system prompt to instructions for Responses and never pins a route', () => {
    expect(buildRequest('responses', OPTIONS)).toEqual({
      model: 'glm-4.6',
      instructions: 'Be terse.',
      input: OPTIONS.history,
      temperature: 0.5,
      max_output_tokens: 512,
      store: false,
      stream: true,
    });
  });

  it.each(['chat', 'responses', 'messages'] as const)(
    'omits all controls on Auto for %s',
    (api) => {
      const body = buildRequest(api, OPTIONS);
      for (const key of ['thinking', 'reasoning', 'reasoning_effort', 'output_config']) {
        expect(body).not.toHaveProperty(key);
        for (const { value } of CODE_LANGUAGES) {
          expect(buildCode(value, api, 'https://test', OPTIONS)).not.toContain(key);
        }
      }
    },
  );

  it('uses the protocol-specific Off switch in requests and copied examples', () => {
    const options = { ...OPTIONS, reasoningEffort: 'none' };
    expect(buildRequest('chat', options)).toMatchObject({ reasoning_effort: 'none' });
    expect(buildRequest('responses', options)).toMatchObject({ reasoning: { effort: 'none' } });
    const body = buildRequest('messages', options);
    expect(body).toMatchObject({ thinking: { type: 'disabled' } });
    expect(body).not.toHaveProperty('output_config');
    for (const { value } of CODE_LANGUAGES) {
      const code = buildCode(value, 'messages', 'https://test', options);
      expect(code).toContain('thinking');
      expect(code).toContain('"type": "disabled"');
      expect(code).not.toContain('effort');
    }
  });

  it('sends the reasoning effort in each format shape', () => {
    const options = { ...OPTIONS, reasoningEffort: 'high' };
    expect(buildRequest('chat', options)).toMatchObject({ reasoning_effort: 'high' });
    expect(buildRequest('responses', options)).toMatchObject({
      reasoning: { effort: 'high' },
    });
    expect(buildRequest('messages', options)).toMatchObject({
      output_config: { effort: 'high' },
    });
  });
});

describe('parseStreamEvent', () => {
  it('reads chat content, reasoning, usage and routing', () => {
    expect(
      parseStreamEvent('chat', {
        choices: [
          { index: 0, delta: { content: 'Hi', reasoning_content: 'hmm' }, finish_reason: 'stop' },
        ],
        usage: { prompt_tokens: 5, completion_tokens: 7, cost_usd: 0.25 },
        _playground_route: {
          provider: 'zai',
          endpoint_id: 'glm-4.6:zai-api',
          fallback: true,
        },
      }),
    ).toEqual({
      content: 'Hi',
      reasoning: 'hmm',
      tokens: 7,
      promptTokens: 5,
      cost: { cost_usd: 0.25 },
      finishReason: 'stop',
      routing: {
        provider: 'zai',
        endpointId: 'glm-4.6:zai-api',
        fallback: true,
      },
    });
  });

  it('reads Responses text deltas and the terminal usage', () => {
    expect(
      parseStreamEvent('responses', {
        type: 'response.output_text.delta',
        delta: 'Hello',
      }),
    ).toEqual({ content: 'Hello' });
    expect(
      parseStreamEvent('responses', {
        type: 'response.completed',
        response: {
          status: 'completed',
          usage: { input_tokens: 5, output_tokens: 12, cost: 2, currency: 'CNY' },
        },
      }),
    ).toEqual({
      tokens: 12,
      promptTokens: 5,
      cost: { cost: 2, currency: 'CNY' },
      finishReason: 'completed',
    });
  });

  it('reads the reasoning tokens inside the output count', () => {
    const chat = (usage: Record<string, unknown>) =>
      parseStreamEvent('chat', { choices: [], usage })?.reasoningTokens;
    const counts = { prompt_tokens: 5, completion_tokens: 12, total_tokens: 17 };
    expect(chat({ ...counts, reasoning_tokens: 9 })).toBe(9);
    expect(chat({ ...counts, completion_tokens_details: { reasoning_tokens: 9 } })).toBe(9);
    // A provider that counts reasoning beside the output says so in the total.
    expect(chat({ ...counts, total_tokens: 26, reasoning_tokens: 9 })).toBeUndefined();
    expect(
      parseStreamEvent('responses', {
        type: 'response.completed',
        response: {
          status: 'completed',
          usage: {
            input_tokens: 5,
            output_tokens: 12,
            output_tokens_details: { reasoning_tokens: 9 },
            total_tokens: 17,
          },
        },
      })?.reasoningTokens,
    ).toBe(9);
  });

  it('reads Anthropic text and thinking deltas, stop reason and usage', () => {
    expect(
      parseStreamEvent('messages', {
        type: 'content_block_delta',
        delta: { type: 'text_delta', text: 'Hi' },
      }),
    ).toEqual({ content: 'Hi' });
    expect(
      parseStreamEvent('messages', {
        type: 'content_block_delta',
        delta: { type: 'thinking_delta', thinking: 'hmm' },
      }),
    ).toEqual({ reasoning: 'hmm' });
    expect(
      parseStreamEvent('messages', {
        type: 'message_delta',
        delta: { stop_reason: 'end_turn' },
        usage: { output_tokens: 9 },
      }),
    ).toEqual({ tokens: 9, finishReason: 'end_turn' });
  });

  it.each([
    ['max_output_tokens', 'length'],
    ['content_filter', 'content_filter'],
  ])('names a Responses reply stopped by %s as Chat Completions does', (reason, finishReason) => {
    expect(
      parseStreamEvent('responses', {
        type: 'response.incomplete',
        response: { status: 'incomplete', incomplete_details: { reason } },
      }),
    ).toEqual({ finishReason });
  });

  it.each([
    ['max_tokens', 'length'],
    ['refusal', 'content_filter'],
  ])('names an Anthropic reply stopped by %s as Chat Completions does', (reason, finishReason) => {
    expect(
      parseStreamEvent('messages', { type: 'message_delta', delta: { stop_reason: reason } }),
    ).toEqual({ finishReason });
  });

  it('surfaces an error in every format', () => {
    expect(parseStreamEvent('chat', { error: { message: 'chat failed' } })?.error).toBe(
      'chat failed',
    );
    expect(parseStreamEvent('chat', { error: 'plain failure' })?.error).toBe('plain failure');
    expect(
      parseStreamEvent('responses', { type: 'error', message: 'responses failed' })?.error,
    ).toBe('responses failed');
    expect(
      parseStreamEvent('responses', {
        type: 'response.failed',
        response: { error: { message: 'failed response' } },
      })?.error,
    ).toBe('failed response');
    expect(
      parseStreamEvent('messages', {
        type: 'error',
        error: { type: 'overloaded_error', message: 'messages failed' },
      })?.error,
    ).toBe('messages failed');
  });

  it('ignores payloads it cannot use', () => {
    expect(parseStreamEvent('responses', { type: 'response.created' })).toBeNull();
    expect(parseStreamEvent('chat', { choices: [] })).toBeNull();
    expect(parseStreamEvent('messages', null)).toBeNull();
  });
});

describe('buildCode', () => {
  it('offers Python before cURL', () => {
    expect(CODE_LANGUAGES.map((option) => option.label)).toEqual(['Python', 'cURL']);
  });

  it('shows a chat completion call with a bearer key', () => {
    const code = buildCode('curl', 'chat', 'https://gw.example/', OPTIONS);
    expect(code).toContain('curl https://gw.example/v1/chat/completions \\');
    expect(code).toContain('Authorization: Bearer $HYBRIDINFERENCE_API_KEY');
    expect(code).toContain('"model": "glm-4.6"');
  });

  it("reads the key from the deployment's own variable in every language and format", () => {
    for (const api of ['chat', 'responses', 'messages'] as const) {
      const curl = buildCode('curl', api, 'https://gw.example', OPTIONS, 'EXAMPLE_API_KEY');
      const python = buildCode('python', api, 'https://gw.example', OPTIONS, 'EXAMPLE_API_KEY');
      expect(curl).toContain('$EXAMPLE_API_KEY');
      expect(python).toContain('api_key=os.environ["EXAMPLE_API_KEY"],');
      expect(`${curl}\n${python}`).not.toContain('HYBRIDINFERENCE_API_KEY');
    }
  });

  it('keeps the chosen provider as an X-Route-Pin header on Chat only', () => {
    expect(buildCode('curl', 'chat', 'https://gw.example', OPTIONS)).toContain(
      "-H 'X-Route-Pin: glm-4.6:zai-api'",
    );
    expect(buildCode('python', 'chat', 'https://gw.example', OPTIONS)).toContain(
      'extra_headers={"X-Route-Pin": "glm-4.6:zai-api"}',
    );
    for (const api of ['responses', 'messages'] as const) {
      expect(buildCode('curl', api, 'https://gw.example', OPTIONS)).not.toContain('X-Route-Pin');
      expect(buildCode('python', api, 'https://gw.example', OPTIONS)).not.toContain('X-Route-Pin');
    }
    const unpinned = { ...OPTIONS, provider: null };
    expect(buildCode('curl', 'chat', 'https://gw.example', unpinned)).not.toContain('X-Route-Pin');
  });

  it('escapes a quote in the prompt so the shell command stays valid', () => {
    const code = buildCode('curl', 'chat', 'https://gw.example', {
      ...OPTIONS,
      history: [{ role: 'user', content: "it's fine" }],
    });
    expect(code).toContain("it'\\''s fine");
  });

  it('skips the usage-only chunk, which has no choices, in the Python Chat loop', () => {
    const code = buildCode('python', 'chat', 'https://gw.example', OPTIONS);
    expect(code).toContain(
      [
        'for chunk in stream:',
        '    if chunk.choices:',
        '        print(chunk.choices[0].delta.content or "", end="")',
      ].join('\n'),
    );
  });

  it('writes a Python Responses call with instructions and input', () => {
    const code = buildCode('python', 'responses', 'https://gw.example', OPTIONS);
    expect(code).toContain('client.responses.create(');
    expect(code).toContain('instructions="Be terse."');
    expect(code).toContain('input=[');
    expect(code).toContain('max_output_tokens=512');
    expect(code).toContain('store=False');

    const withEffort = buildCode('python', 'responses', 'https://gw.example', {
      ...OPTIONS,
      reasoningEffort: 'low',
    });
    expect(withEffort).toContain('reasoning={"effort": "low"}');
  });

  it('writes a Python Anthropic call with its own SDK and base URL', () => {
    const code = buildCode('python', 'messages', 'https://gw.example', OPTIONS);
    expect(code).toContain('from anthropic import Anthropic');
    expect(code).toContain('base_url="https://gw.example"');
    expect(code).toContain('client.messages.create(');
    expect(code).toContain('system="Be terse."');
    expect(code).toContain('max_tokens=512');

    const withEffort = buildCode('python', 'messages', 'https://gw.example', {
      ...OPTIONS,
      reasoningEffort: 'medium',
    });
    expect(withEffort).toContain('output_config={"effort": "medium"}');
  });
});

const TOOL = {
  serverId: 'mcp-1',
  serverUrl: 'https://mcp.example/mcp',
  serverHeaders: {},
  tool: {
    name: 'search web',
    description: 'Find pages',
    inputSchema: { type: 'object', properties: { q: { type: 'string' } } },
  },
  wire: 'search_web',
};

describe('tools', () => {
  it('sends a selected tool in each format shape under a wire-safe name', () => {
    const options = { ...OPTIONS, tools: [TOOL] };
    expect(buildRequest('chat', options).tools).toEqual([
      {
        type: 'function',
        function: {
          name: 'search_web',
          description: 'Find pages',
          parameters: TOOL.tool.inputSchema,
        },
      },
    ]);
    expect(buildRequest('responses', options).tools).toEqual([
      {
        type: 'function',
        name: 'search_web',
        description: 'Find pages',
        parameters: TOOL.tool.inputSchema,
      },
    ]);
    expect(buildRequest('messages', options).tools).toEqual([
      {
        name: 'search_web',
        description: 'Find pages',
        input_schema: TOOL.tool.inputSchema,
      },
    ]);
  });

  it('reads streamed tool-call fragments from each format', () => {
    expect(
      parseStreamEvent('chat', {
        choices: [
          {
            delta: {
              tool_calls: [
                { index: 0, id: 'call-1', function: { name: 'search', arguments: '{"q":' } },
              ],
            },
          },
        ],
      })?.toolCalls,
    ).toEqual([{ index: 0, id: 'call-1', name: 'search', nameMode: 'append', arguments: '{"q":' }]);

    expect(
      parseStreamEvent('responses', {
        type: 'response.output_item.added',
        output_index: 1,
        item: { type: 'function_call', call_id: 'call-2', name: 'search' },
      })?.toolCalls,
    ).toEqual([{ index: 1, id: 'call-2', name: 'search' }]);
    expect(
      parseStreamEvent('responses', {
        type: 'response.function_call_arguments.delta',
        output_index: 1,
        delta: '{"q":"x"}',
      })?.toolCalls,
    ).toEqual([{ index: 1, arguments: '{"q":"x"}' }]);
    expect(
      parseStreamEvent('responses', {
        type: 'response.output_item.done',
        output_index: 1,
        item: {
          type: 'function_call',
          call_id: 'call-2',
          name: 'search',
          arguments: '{"q":"x"}',
        },
      })?.toolCalls,
    ).toEqual([
      {
        index: 1,
        id: 'call-2',
        name: 'search',
        arguments: '{"q":"x"}',
        argumentsMode: 'replace',
      },
    ]);

    expect(
      parseStreamEvent('messages', {
        type: 'content_block_start',
        index: 0,
        content_block: { type: 'tool_use', id: 'toolu_1', name: 'search' },
      })?.toolCalls,
    ).toEqual([{ index: 0, id: 'toolu_1', name: 'search' }]);
    expect(
      parseStreamEvent('messages', {
        type: 'content_block_delta',
        index: 0,
        delta: { type: 'input_json_delta', partial_json: '{"q":' },
      })?.toolCalls,
    ).toEqual([{ index: 0, arguments: '{"q":' }]);
  });
});

describe('Python code with tools', () => {
  it('includes the selected tools and the executed tool history', () => {
    const call = {
      id: 'call-1',
      name: 'search_web',
      mcpName: 'search web',
      arguments: '{"q":"x"}',
      status: 'done' as const,
      result: 'found it',
    };
    const options = {
      ...OPTIONS,
      tools: [TOOL],
      history: [
        { role: 'user' as const, content: 'q' },
        { role: 'assistant' as const, content: '', toolCalls: [call] },
      ],
    };
    const chat = buildCode('python', 'chat', 'https://gw.example', options);
    expect(chat).toContain('tools=');
    expect(chat).toContain('"name": "search_web"');
    expect(chat).toContain('"role": "tool"');
    expect(chat).toContain('found it');

    const messages = buildCode('python', 'messages', 'https://gw.example', options);
    expect(messages).toContain('tools=');
    expect(messages).toContain('"type": "tool_use"');
    expect(messages).toContain('"type": "tool_result"');

    const responses = buildCode('python', 'responses', 'https://gw.example', options);
    expect(responses).toContain('tools=');
    expect(responses).toContain('"type": "function_call"');
  });
});
