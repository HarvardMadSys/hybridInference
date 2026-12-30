/** Pure request, stream and code helpers for the Playground's API selector. */

import { branding as neutralBranding } from '@/config/branding';

import type { HistoryMessage, RoutingInfo, UsageCost } from './turns';
import {
  chatTools,
  formatHistory,
  messagesTools,
  responsesTools,
  type SelectedTool,
} from './tools';

export type PlaygroundApi = 'chat' | 'responses' | 'messages';

export const API_OPTIONS: { value: PlaygroundApi; label: string }[] = [
  { value: 'chat', label: 'Chat Completions' },
  { value: 'responses', label: 'Responses' },
  { value: 'messages', label: 'Anthropic Messages' },
];

export type CodeLanguage = 'python' | 'curl';

export const CODE_LANGUAGES: { value: CodeLanguage; label: string }[] = [
  { value: 'python', label: 'Python' },
  { value: 'curl', label: 'cURL' },
];

const ENDPOINTS: Record<PlaygroundApi, string> = {
  chat: '/internal/playground/chat',
  responses: '/internal/playground/responses',
  messages: '/internal/playground/messages',
};

export function endpointFor(api: PlaygroundApi): string {
  return ENDPOINTS[api];
}

export interface RequestOptions {
  model: string;
  history: HistoryMessage[];
  systemPrompt: string;
  temperature: number;
  maxTokens: number;
  reasoningEffort: string | null;
  provider: string | null;
  tools?: SelectedTool[];
}

function messagesReasoning(effort: string | null): Record<string, unknown> {
  if (effort === 'none') return { thinking: { type: 'disabled' } };
  return effort ? { output_config: { effort } } : {};
}

/** The body each API format expects, from the same session state. */
export function buildRequest(api: PlaygroundApi, options: RequestOptions): Record<string, unknown> {
  const { model, history, systemPrompt, temperature, maxTokens, reasoningEffort, provider } =
    options;
  const tools = options.tools ?? [];
  if (api === 'responses') {
    return {
      model,
      ...(systemPrompt.trim() ? { instructions: systemPrompt.trim() } : {}),
      input: formatHistory('responses', history),
      temperature,
      max_output_tokens: maxTokens,
      ...(reasoningEffort ? { reasoning: { effort: reasoningEffort } } : {}),
      ...(tools.length ? { tools: responsesTools(tools) } : {}),
      store: false,
      stream: true,
    };
  }
  if (api === 'messages') {
    return {
      model,
      ...(systemPrompt.trim() ? { system: systemPrompt.trim() } : {}),
      messages: formatHistory('messages', history),
      temperature,
      max_tokens: maxTokens,
      ...messagesReasoning(reasoningEffort),
      ...(tools.length ? { tools: messagesTools(tools) } : {}),
      stream: true,
    };
  }
  return {
    model,
    system_prompt: systemPrompt,
    messages: formatHistory('chat', history),
    temperature,
    max_tokens: maxTokens,
    ...(reasoningEffort ? { reasoning_effort: reasoningEffort } : {}),
    ...(tools.length ? { tools: chatTools(tools) } : {}),
    ...(provider ? { provider } : {}),
  };
}

/** One streamed piece of a tool call the model is assembling. */
export interface ToolCallDelta {
  index: number;
  id?: string;
  name?: string;
  /** Chat Completions streams names in fragments; whole names replace. */
  nameMode?: 'append' | 'replace';
  arguments?: string;
  /** Arguments stream in fragments; a finished item carries them whole, and replaces. */
  argumentsMode?: 'append' | 'replace';
}

export interface StreamEvent {
  content?: string;
  reasoning?: string;
  tokens?: number;
  /** Those of `tokens` spent reasoning, whether or not they were streamed. */
  reasoningTokens?: number;
  promptTokens?: number;
  cost?: UsageCost;
  finishReason?: string;
  error?: string;
  routing?: RoutingInfo;
  toolCalls?: ToolCallDelta[];
}

function errorMessage(raw: unknown): string | null {
  if (!raw) return null;
  if (typeof raw === 'string') return raw;
  if (typeof raw === 'object') {
    const message = (raw as Record<string, unknown>).message;
    if (typeof message === 'string' && message) return message;
  }
  return 'The upstream reported an error.';
}

function routingInfo(raw: unknown): RoutingInfo | null {
  if (!raw || typeof raw !== 'object') return null;
  const r = raw as Record<string, unknown>;
  const endpointId = typeof r.endpoint_id === 'string' ? r.endpoint_id : '';
  if (!endpointId) return null;
  const rawAttempts = Array.isArray(r.failed_attempts) ? r.failed_attempts : [];
  const failedAttempts = rawAttempts
    .filter(
      (attempt): attempt is Record<string, unknown> => !!attempt && typeof attempt === 'object',
    )
    .map((attempt) => ({
      provider: typeof attempt.provider === 'string' ? attempt.provider : '',
      endpointId:
        typeof attempt.endpoint_id === 'string'
          ? attempt.endpoint_id
          : typeof attempt.provider === 'string'
            ? attempt.provider
            : '',
      errorType: typeof attempt.error_type === 'string' ? attempt.error_type : '',
    }));
  return {
    provider: typeof r.provider === 'string' ? r.provider : '',
    endpointId,
    ...(typeof r.host === 'string' && r.host ? { host: r.host } : {}),
    ...(r.fallback === true ? { fallback: true } : {}),
    ...(failedAttempts.length > 0 ? { failedAttempts } : {}),
  };
}

function asRecord(value: unknown): Record<string, unknown> {
  return value && typeof value === 'object' ? (value as Record<string, unknown>) : {};
}

/**
 * The reasoning tokens that are part of a usage block's output count. Some
 * providers count them beside it instead, which shows in the total.
 */
function reasoningInOutput(usage: Record<string, unknown>, side: 'chat' | 'responses'): number {
  const [prompt, output, details] =
    side === 'chat'
      ? [usage.prompt_tokens, usage.completion_tokens, usage.completion_tokens_details]
      : [usage.input_tokens, usage.output_tokens, usage.output_tokens_details];
  const reasoning = Number(usage.reasoning_tokens ?? asRecord(details).reasoning_tokens ?? 0);
  const counted = Number(prompt ?? 0) + Number(output ?? 0);
  const beside = Number(usage.total_tokens ?? 0) >= counted + reasoning;
  return beside || reasoning > Number(output ?? 0) ? 0 : reasoning;
}

/**
 * The prompt's and the reasoning's token counts and the charge in a usage block.
 * The gateway adds the charge to Chat Completions and Responses, not to
 * Anthropic Messages, whose usage has no reasoning count either.
 */
function usageFigures(
  usage: Record<string, unknown>,
  side: 'chat' | 'responses',
): Partial<StreamEvent> {
  const promptTokens = side === 'chat' ? usage.prompt_tokens : usage.input_tokens;
  const reasoningTokens = reasoningInOutput(usage, side);
  const { cost, cost_usd, currency } = usage as UsageCost;
  return {
    ...(typeof promptTokens === 'number' && promptTokens ? { promptTokens } : {}),
    ...(reasoningTokens ? { reasoningTokens } : {}),
    ...(cost != null || cost_usd != null ? { cost: { cost, cost_usd, currency } } : {}),
  };
}

/** Why a reply stopped early, by the name Chat Completions gives it. */
const CHAT_FINISH_REASONS = new Map([
  ['max_output_tokens', 'length'], // Responses
  ['max_tokens', 'length'], // Anthropic Messages
  ['refusal', 'content_filter'], // Anthropic Messages
]);

function chatFinishReason(reason: string): string {
  return CHAT_FINISH_REASONS.get(reason) ?? reason;
}

/** Normalize one decoded SSE payload, whatever API format produced it. */
export function parseStreamEvent(api: PlaygroundApi, parsed: unknown): StreamEvent | null {
  const event = asRecord(parsed);
  if (Object.keys(event).length === 0) return null;
  const result: StreamEvent = {};

  if (api === 'chat') {
    const error = errorMessage(event.error);
    if (error) result.error = error;
    const routing = routingInfo(event._playground_route);
    if (routing) result.routing = routing;
    const usage = asRecord(event.usage);
    if (typeof usage.completion_tokens === 'number' && usage.completion_tokens) {
      result.tokens = usage.completion_tokens;
    }
    Object.assign(result, usageFigures(usage, 'chat'));
    const choices = Array.isArray(event.choices) ? event.choices : [];
    const choice = asRecord(choices[0]);
    if (typeof choice.finish_reason === 'string' && choice.finish_reason) {
      result.finishReason = choice.finish_reason;
    }
    const delta = asRecord(choice.delta);
    if (typeof delta.content === 'string') result.content = delta.content;
    if (typeof delta.reasoning_content === 'string') result.reasoning = delta.reasoning_content;
    const rawCalls = Array.isArray(delta.tool_calls) ? delta.tool_calls : [];
    const calls: ToolCallDelta[] = [];
    rawCalls.forEach((raw, fallbackIndex) => {
      const call = asRecord(raw);
      const fn = asRecord(call.function);
      const index = typeof call.index === 'number' ? call.index : fallbackIndex;
      calls.push({
        index,
        ...(typeof call.id === 'string' && call.id ? { id: call.id } : {}),
        ...(typeof fn.name === 'string' && fn.name
          ? { name: fn.name, nameMode: 'append' as const }
          : {}),
        ...(typeof fn.arguments === 'string' && fn.arguments ? { arguments: fn.arguments } : {}),
      });
    });
    if (calls.length > 0) result.toolCalls = calls;
  } else if (api === 'responses') {
    const response = asRecord(event.response);
    if (event.type === 'response.output_text.delta' && typeof event.delta === 'string') {
      result.content = event.delta;
    } else if (event.type === 'response.output_item.added') {
      const item = asRecord(event.item);
      if (item.type === 'function_call') {
        const index = typeof event.output_index === 'number' ? event.output_index : 0;
        result.toolCalls = [
          {
            index,
            ...(typeof item.call_id === 'string' && item.call_id ? { id: item.call_id } : {}),
            ...(typeof item.name === 'string' && item.name ? { name: item.name } : {}),
          },
        ];
      }
    } else if (event.type === 'response.function_call_arguments.delta') {
      const index = typeof event.output_index === 'number' ? event.output_index : 0;
      if (typeof event.delta === 'string') {
        result.toolCalls = [{ index, arguments: event.delta }];
      }
    } else if (event.type === 'response.output_item.done') {
      const item = asRecord(event.item);
      if (item.type === 'function_call') {
        const index = typeof event.output_index === 'number' ? event.output_index : 0;
        result.toolCalls = [
          {
            index,
            ...(typeof item.call_id === 'string' && item.call_id ? { id: item.call_id } : {}),
            ...(typeof item.name === 'string' && item.name ? { name: item.name } : {}),
            ...(typeof item.arguments === 'string' && item.arguments
              ? { arguments: item.arguments, argumentsMode: 'replace' as const }
              : {}),
          },
        ];
      }
    } else if (event.type === 'response.completed' || event.type === 'response.incomplete') {
      const usage = asRecord(response.usage);
      if (typeof usage.output_tokens === 'number' && usage.output_tokens) {
        result.tokens = usage.output_tokens;
      }
      Object.assign(result, usageFigures(usage, 'responses'));
      const { reason } = asRecord(response.incomplete_details);
      if (typeof reason === 'string' && reason) result.finishReason = chatFinishReason(reason);
      else if (typeof response.status === 'string') result.finishReason = response.status;
    } else if (event.type === 'response.failed') {
      result.error = errorMessage(response.error) ?? 'The upstream reported an error.';
    } else if (event.type === 'error') {
      result.error = errorMessage(event) ?? 'The upstream reported an error.';
    }
  } else {
    const delta = asRecord(event.delta);
    const usage = asRecord(event.usage);
    if (event.type === 'content_block_delta') {
      if (delta.type === 'text_delta' && typeof delta.text === 'string') {
        result.content = delta.text;
      } else if (delta.type === 'thinking_delta' && typeof delta.thinking === 'string') {
        result.reasoning = delta.thinking;
      } else if (delta.type === 'input_json_delta' && typeof delta.partial_json === 'string') {
        const index = typeof event.index === 'number' ? event.index : 0;
        result.toolCalls = [{ index, arguments: delta.partial_json }];
      }
    } else if (event.type === 'content_block_start') {
      const block = asRecord(event.content_block);
      if (block.type === 'tool_use') {
        const index = typeof event.index === 'number' ? event.index : 0;
        result.toolCalls = [
          {
            index,
            ...(typeof block.id === 'string' && block.id ? { id: block.id } : {}),
            ...(typeof block.name === 'string' && block.name ? { name: block.name } : {}),
          },
        ];
      }
    } else if (event.type === 'message_delta') {
      if (typeof usage.output_tokens === 'number' && usage.output_tokens) {
        result.tokens = usage.output_tokens;
      }
      if (typeof delta.stop_reason === 'string' && delta.stop_reason) {
        result.finishReason = chatFinishReason(delta.stop_reason);
      }
    } else if (event.type === 'error') {
      result.error = errorMessage(event.error) ?? 'The upstream reported an error.';
    }
  }

  return Object.keys(result).length > 0 ? result : null;
}

function singleQuote(value: string): string {
  return `'${value.replace(/'/g, `'\\''`)}'`;
}

/** Render a value as a Python literal, using SDK-friendly dict/list shapes. */
function pyLiteral(value: unknown, indent = 0): string {
  const pad = ' '.repeat(indent);
  if (value === null) return 'None';
  if (value === true) return 'True';
  if (value === false) return 'False';
  if (typeof value === 'number') return String(value);
  if (typeof value === 'string') return JSON.stringify(value);
  if (Array.isArray(value)) {
    if (value.length === 0) return '[]';
    const items = value.map((item) => pyLiteral(item, indent + 4));
    const inline = `[${items.join(', ')}]`;
    if (items.every((item) => !item.includes('\n')) && inline.length <= 72) return inline;
    return `[\n${items.map((item) => `${' '.repeat(indent + 4)}${item},`).join('\n')}\n${pad}]`;
  }
  if (typeof value === 'object') {
    const entries = Object.entries(value as Record<string, unknown>);
    if (entries.length === 0) return '{}';
    const items = entries.map(
      ([key, item]) => `${JSON.stringify(key)}: ${pyLiteral(item, indent + 4)}`,
    );
    const inline = `{${items.join(', ')}}`;
    if (items.length <= 3 && items.every((item) => !item.includes('\n')) && inline.length <= 72) {
      return inline;
    }
    return `{\n${items.map((item) => `${' '.repeat(indent + 4)}${item},`).join('\n')}\n${pad}}`;
  }
  return 'None';
}

function pyBlock(name: string, value: unknown, indent = 4): string[] {
  return [`${' '.repeat(indent)}${name}=${pyLiteral(value, indent)},`];
}

function pyHistory(
  api: 'chat' | 'responses' | 'messages',
  history: RequestOptions['history'],
  systemPrompt: string,
): string[] {
  if (api === 'chat') {
    const system = systemPrompt.trim() ? [{ role: 'system', content: systemPrompt.trim() }] : [];
    return pyBlock('messages', [...system, ...formatHistory('chat', history)]);
  }
  if (api === 'responses') return pyBlock('input', formatHistory('responses', history));
  return pyBlock('messages', formatHistory('messages', history));
}

function pyTools(api: 'chat' | 'responses' | 'messages', tools: SelectedTool[]): string[] {
  if (tools.length === 0) return [];
  if (api === 'chat') return pyBlock('tools', chatTools(tools));
  if (api === 'responses') return pyBlock('tools', responsesTools(tools));
  return pyBlock('tools', messagesTools(tools));
}

/**
 * A runnable Python call with the official SDK, for the selected API format.
 * The key is read from `apiKeyEnvVar`: the deployment's own variable name
 * (branding `example.api_key_env_var`), the one its home page tells people to
 * export, so both examples work in the same shell.
 */
export function buildPythonCode(
  api: PlaygroundApi,
  baseUrl: string,
  options: RequestOptions,
  apiKeyEnvVar: string = neutralBranding.exampleApiKeyEnvVar,
): string {
  const base = baseUrl.replace(/\/+$/, '');
  const apiKey = `    api_key=os.environ[${JSON.stringify(apiKeyEnvVar)}],`;
  const pin = routePin(api, options);
  if (api === 'messages') {
    const system = options.systemPrompt.trim()
      ? [`    system=${JSON.stringify(options.systemPrompt.trim())},`]
      : [];
    return [
      'import os',
      '',
      'from anthropic import Anthropic',
      '',
      'client = Anthropic(',
      apiKey,
      `    base_url=${JSON.stringify(base)},`,
      ')',
      '',
      'stream = client.messages.create(',
      `    model=${JSON.stringify(options.model)},`,
      `    max_tokens=${options.maxTokens},`,
      `    temperature=${options.temperature},`,
      ...Object.entries(messagesReasoning(options.reasoningEffort)).flatMap(([key, value]) =>
        pyBlock(key, value),
      ),
      ...system,
      ...pyHistory('messages', options.history, ''),
      ...pyTools('messages', options.tools ?? []),
      '    stream=True,',
      ')',
      '',
      'for event in stream:',
      '    if event.type == "content_block_delta" and event.delta.type == "text_delta":',
      '        print(event.delta.text, end="")',
    ].join('\n');
  }

  const call =
    api === 'responses'
      ? [
          'stream = client.responses.create(',
          `    model=${JSON.stringify(options.model)},`,
          ...(options.systemPrompt.trim()
            ? [`    instructions=${JSON.stringify(options.systemPrompt.trim())},`]
            : []),
          ...pyHistory('responses', options.history, ''),
          ...pyTools('responses', options.tools ?? []),
          `    temperature=${options.temperature},`,
          `    max_output_tokens=${options.maxTokens},`,
          ...(options.reasoningEffort
            ? [`    reasoning={"effort": ${JSON.stringify(options.reasoningEffort)}},`]
            : []),
          '    store=False,',
          '    stream=True,',
          ')',
          '',
          'for event in stream:',
          '    if event.type == "response.output_text.delta":',
          '        print(event.delta, end="")',
        ]
      : [
          'stream = client.chat.completions.create(',
          `    model=${JSON.stringify(options.model)},`,
          ...pyHistory('chat', options.history, options.systemPrompt),
          ...pyTools('chat', options.tools ?? []),
          `    temperature=${options.temperature},`,
          `    max_tokens=${options.maxTokens},`,
          ...(options.reasoningEffort
            ? [`    reasoning_effort=${JSON.stringify(options.reasoningEffort)},`]
            : []),
          ...(pin ? [`    extra_headers={"X-Route-Pin": ${JSON.stringify(pin)}},`] : []),
          '    stream=True,',
          ')',
          '',
          'for chunk in stream:',
          '    if chunk.choices:',
          '        print(chunk.choices[0].delta.content or "", end="")',
        ];
  return [
    'import os',
    '',
    'from openai import OpenAI',
    '',
    'client = OpenAI(',
    apiKey,
    `    base_url=${JSON.stringify(`${base}/v1`)},`,
    ')',
    '',
    ...call,
  ].join('\n');
}

/**
 * The body of the public `/v1/chat/completions` call the playground's Chat turn
 * stands for. The internal route takes `system_prompt` and always streams; the
 * public schema ignores unknown fields and defaults to a non-streaming reply,
 * so the system prompt moves into `messages` and `stream` is set explicitly.
 */
export function publicChatBody(options: RequestOptions): Record<string, unknown> {
  const system = options.systemPrompt.trim();
  const tools = options.tools ?? [];
  return {
    model: options.model,
    messages: [
      ...(system ? [{ role: 'system', content: system }] : []),
      ...formatHistory('chat', options.history),
    ],
    temperature: options.temperature,
    max_tokens: options.maxTokens,
    ...(options.reasoningEffort ? { reasoning_effort: options.reasoningEffort } : {}),
    ...(tools.length ? { tools: chatTools(tools) } : {}),
    stream: true,
  };
}

/**
 * The provider pin the public API reads from `X-Route-Pin`. Only Chat
 * Completions takes a pin, so a provider left on the session from an earlier
 * Chat turn does not leak into the other formats' code.
 */
function routePin(api: PlaygroundApi, options: RequestOptions): string | null {
  return api === 'chat' && options.provider ? options.provider : null;
}

/** The equivalent public-API call in the selected code language. */
export function buildCode(
  language: CodeLanguage,
  api: PlaygroundApi,
  baseUrl: string,
  options: RequestOptions,
  apiKeyEnvVar: string = neutralBranding.exampleApiKeyEnvVar,
): string {
  if (language === 'python') return buildPythonCode(api, baseUrl, options, apiKeyEnvVar);
  const base = baseUrl.replace(/\/+$/, '');
  const body = api === 'chat' ? publicChatBody(options) : buildRequest(api, options);
  const json = JSON.stringify(body, null, 2);
  const pin = routePin(api, options);
  if (api === 'messages') {
    return [
      `curl ${base}/v1/messages \\`,
      `  -H "x-api-key: $${apiKeyEnvVar}" \\`,
      `  -H "anthropic-version: 2023-06-01" \\`,
      `  -H "Content-Type: application/json" \\`,
      `  -d ${singleQuote(json)}`,
    ].join('\n');
  }
  const path = api === 'responses' ? '/v1/responses' : '/v1/chat/completions';
  return [
    `curl ${base}${path} \\`,
    `  -H "Authorization: Bearer $${apiKeyEnvVar}" \\`,
    `  -H "Content-Type: application/json" \\`,
    ...(pin ? [`  -H ${singleQuote(`X-Route-Pin: ${pin}`)} \\`] : []),
    `  -d ${singleQuote(json)}`,
  ].join('\n');
}
