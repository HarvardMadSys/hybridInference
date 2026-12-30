import '@testing-library/jest-dom/vitest';

import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const fetchWithAuth = vi.fn();

vi.mock('@/components/features/auth/ProtectedRoute', () => ({
  ProtectedRoute: ({ children }: { children: React.ReactNode }) => <>{children}</>,
}));

const INTERNAL_USER = { role: 'internal', playground_access: true };
let user = INTERNAL_USER;
vi.mock('@/components/providers', () => ({
  useAuth: () => ({ state: { loading: false, user } }),
}));

vi.mock('@/components/providers/SiteConfigProvider', () => ({
  useBranding: () => ({ appName: 'FreeInference', exampleApiKeyEnvVar: 'FREEINFERENCE_API_KEY' }),
  useSiteConfig: () => ({}),
}));

vi.mock('@/lib/api/client', () => ({
  fetchWithAuth: (...args: unknown[]) => fetchWithAuth(...args),
  // Like the real one: a non-2xx body becomes an Error carrying its message.
  jsonOrThrow: async (resp: { ok?: boolean; status?: number; json: () => Promise<unknown> }) => {
    if (resp.ok === false) {
      const body = (await resp.json()) as { error?: { message?: string } };
      throw new APIError('UNKNOWN_ERROR', body.error?.message ?? 'Request failed', resp.status);
    }
    return resp.json();
  },
}));

// Read once each time a comparison draws a reply.
vi.mock('./turns', async (original) => {
  const turns = await original<typeof import('./turns')>();
  return { ...turns, decodeRate: vi.fn(turns.decodeRate) };
});

import { chooseOption, openOptions, optionLabels } from '@/test-utils/select';

import { APIError } from '@/lib/utils/errors';

import PlaygroundPage from './page';
import { decodeRate } from './turns';

const MODELS = {
  ok: true,
  json: async () => ({
    models: [{ id: 'glm-4.6', name: 'GLM 4.6', provider: 'zai', providers: [] }],
  }),
};

/** A minimal stand-in for the streaming half of `fetch`. */
function sseResponse(frames: string[]) {
  const encoder = new TextEncoder();
  let i = 0;
  return {
    ok: true,
    body: {
      getReader: () => ({
        read: async () =>
          i < frames.length
            ? { done: false, value: encoder.encode(frames[i++]) }
            : { done: true, value: undefined },
      }),
    },
  };
}

function routeFrame(extra: Record<string, unknown> = {}): string {
  return `data: ${JSON.stringify({
    choices: [],
    _playground_route: { provider: 'zai', endpoint_id: 'glm-4.6:zai-api', ...extra },
  })}\n\n`;
}

function contentFrame(content: string): string {
  return `data: ${JSON.stringify({ choices: [{ index: 0, delta: { content } }] })}\n\n`;
}

function mockStream(frames: string[]): void {
  fetchWithAuth.mockImplementation(async (_base: string, path: string) =>
    path === '/internal/playground/models' ? MODELS : sseResponse(frames),
  );
}

/**
 * Give the page a window whose width the test controls: `wide` is a window
 * with room for Configuration beside the conversation.
 */
function stubWindowWidth(wide: boolean): { setWide: (next: boolean) => void } {
  const listeners = new Set<() => void>();
  const query = {
    matches: wide,
    addEventListener: (_type: string, listener: () => void) => listeners.add(listener),
    removeEventListener: (_type: string, listener: () => void) => listeners.delete(listener),
  };
  vi.stubGlobal('matchMedia', () => query);
  return {
    setWide(next: boolean) {
      query.matches = next;
      act(() => listeners.forEach((listener) => listener()));
    },
  };
}

function openHistory(): void {
  const toggle = screen.getByRole('button', { name: 'History' });
  if (toggle.getAttribute('aria-expanded') !== 'true') fireEvent.click(toggle);
}

async function sendPrompt(text = 'hi'): Promise<void> {
  const send = await screen.findByRole('button', { name: 'Send' });
  fireEvent.change(screen.getByPlaceholderText(/Type a message/), { target: { value: text } });
  await waitFor(() => expect(send).not.toBeDisabled());
  fireEvent.click(send);
}

function frame(body: Record<string, unknown>): string {
  return `data: ${JSON.stringify(body)}\n\n`;
}

function errorResponse(message: string, status = 502) {
  return { ok: false, status, json: async () => ({ error: { message } }) };
}

/** Chat responses served in order; the models request always succeeds. */
function mockChats(...responses: unknown[]): void {
  fetchWithAuth.mockImplementation(async (_base: string, path: string) =>
    path === '/internal/playground/models' ? MODELS : responses.shift(),
  );
}

/** The `messages` each chat request carried, in order. */
function sentHistories(): unknown[] {
  return fetchWithAuth.mock.calls
    .filter(([, path]) => path === '/internal/playground/chat')
    .map(([, , init]) => JSON.parse((init as { body: string }).body).messages);
}

/** A stream the test feeds frame by frame. */
function controlledStream() {
  const encoder = new TextEncoder();
  const queue: string[] = [];
  let ended = false;
  let wake: (() => void) | null = null;
  let parkedReject: ((reason: unknown) => void) | null = null;
  const read = () =>
    new Promise<{ done: boolean; value?: Uint8Array }>((resolve, reject) => {
      const next = () => {
        if (queue.length) resolve({ done: false, value: encoder.encode(queue.shift()) });
        else if (ended) resolve({ done: true, value: undefined });
        else {
          // Park exactly the way a real reader does; `failRead` rejects the
          // parked read the way a real one rejects when its signal aborts.
          parkedReject = reject;
          wake = next;
        }
      };
      next();
    });
  const poke = () => {
    const w = wake;
    wake = null;
    parkedReject = null;
    w?.();
  };
  return {
    response: { ok: true, body: { getReader: () => ({ read }) } },
    push: (f: string) => {
      queue.push(f);
      poke();
    },
    end: () => {
      ended = true;
      poke();
    },
    failRead: () => {
      const reject = parkedReject;
      poke();
      reject?.(new DOMException('The operation was aborted.', 'AbortError'));
    },
  };
}

describe('PlaygroundPage', () => {
  beforeEach(() => {
    fetchWithAuth.mockReset();
    // jsdom has no layout engine, so the chat pane's auto-scroll is a no-op.
    Element.prototype.scrollTo = vi.fn() as unknown as typeof Element.prototype.scrollTo;
    Element.prototype.scrollIntoView = vi.fn();
  });

  afterEach(() => {
    cleanup();
    user = INTERNAL_USER;
  });

  it('serves an ordinary account the gateway lets in, without the MCP tools', async () => {
    user = { role: 'free', playground_access: true };
    mockStream([contentFrame('hello back'), 'data: [DONE]\n\n']);
    render(<PlaygroundPage />);

    await screen.findByRole('button', { name: 'Model: GLM 4.6' });
    expect(screen.getByLabelText('Temperature')).toBeInTheDocument();
    expect(screen.queryByText('Tools (MCP)')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '+ Add MCP server' })).not.toBeInTheDocument();
  });

  it('turns away an account the gateway does not let in, and loads nothing', () => {
    user = { role: 'free', playground_access: false };
    render(<PlaygroundPage />);

    expect(screen.getByRole('heading', { name: 'Access Required' })).toBeInTheDocument();
    expect(fetchWithAuth).not.toHaveBeenCalled();
  });

  it('preserves a pinned provider when reselecting the current model', async () => {
    fetchWithAuth.mockResolvedValue({
      ok: true,
      json: async () => ({
        models: [
          {
            id: 'glm-4.6',
            name: 'GLM 4.6',
            provider: 'zai',
            providers: [
              { id: 'glm-4.6:zai-api', name: 'Z.AI' },
              { id: 'glm-4.6:chutes-api', name: 'Chutes' },
            ],
          },
        ],
      }),
    });
    render(<PlaygroundPage />);
    const picker = await screen.findByRole('button', { name: 'Model: GLM 4.6' });
    chooseOption('Provider', 'Chutes');

    fireEvent.click(picker);
    fireEvent.click(screen.getByRole('option', { name: /GLM 4.6, glm-4.6/ }));

    expect(screen.getByRole('combobox', { name: 'Provider' })).toHaveTextContent('Chutes');
    expect(screen.queryByRole('listbox')).not.toBeInTheDocument();
    expect(picker).toHaveFocus();
  });

  it('shows Auto and hides the pinned provider when the format is not Chat', async () => {
    fetchWithAuth.mockResolvedValue({
      ok: true,
      json: async () => ({
        models: [
          {
            id: 'glm-4.6',
            name: 'GLM 4.6',
            provider: 'zai',
            providers: [
              { id: 'glm-4.6:zai-api', name: 'Z.AI' },
              { id: 'glm-4.6:chutes-api', name: 'Chutes' },
            ],
          },
        ],
      }),
    });
    render(<PlaygroundPage />);
    await screen.findByRole('button', { name: 'Model: GLM 4.6' });
    chooseOption('Provider', 'Chutes');
    expect(screen.getByText('glm-4.6:chutes-api')).toBeInTheDocument();

    chooseOption('API', 'Responses');

    expect(screen.getByRole('combobox', { name: 'Provider' })).toHaveTextContent('Auto');
    expect(screen.queryByText('glm-4.6:chutes-api')).toBeNull();
  });

  it('defaults to the first model by id, and resets the provider when changing models while preserving each session draft and settings', async () => {
    fetchWithAuth.mockResolvedValue({
      ok: true,
      json: async () => ({
        models: [
          {
            id: 'glm-4.6',
            name: 'GLM 4.6',
            provider: 'zai',
            providers: [
              { id: 'glm-4.6:zai-api', name: 'Z.AI' },
              { id: 'glm-4.6:chutes-api', name: 'Chutes' },
            ],
          },
          {
            id: 'deepseek-v4',
            name: 'DeepSeek V4',
            provider: 'deepseek',
            providers: [
              { id: 'deepseek-v4:direct-api', name: 'DeepSeek' },
              { id: 'deepseek-v4:chutes-api', name: 'Chutes' },
            ],
          },
        ],
      }),
    });
    render(<PlaygroundPage />);
    await screen.findByRole('button', { name: 'Model: DeepSeek V4' });
    chooseOption('Provider', 'Chutes');
    fireEvent.change(screen.getByPlaceholderText(/Type a message/), {
      target: { value: 'First session draft' },
    });
    fireEvent.change(screen.getByPlaceholderText('You are a research assistant...'), {
      target: { value: 'First session instructions' },
    });

    fireEvent.click(screen.getByRole('button', { name: 'New chat' }));
    fireEvent.click(screen.getByRole('button', { name: 'Model: DeepSeek V4' }));
    fireEvent.click(screen.getByRole('option', { name: /GLM 4.6, glm-4.6/ }));
    chooseOption('Provider', 'Chutes');
    fireEvent.change(screen.getByPlaceholderText(/Type a message/), {
      target: { value: 'Second session draft' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Model: GLM 4.6' }));
    fireEvent.click(screen.getByRole('option', { name: /DeepSeek V4, deepseek-v4/ }));

    expect(screen.getByRole('combobox', { name: 'Provider' })).toHaveTextContent('Auto');
    expect(screen.getByPlaceholderText(/Type a message/)).toHaveValue('Second session draft');
    openHistory();
    expect(screen.getAllByRole('button', { name: /New session No messages/ })).toHaveLength(2);
    openHistory();
    fireEvent.click(
      screen.getAllByRole('button', { name: /New session No messages · deepseek-v4/ })[1],
    );
    expect(screen.getByRole('combobox', { name: 'Provider' })).toHaveTextContent('Chutes');
    expect(screen.getByPlaceholderText(/Type a message/)).toHaveValue('First session draft');
    expect(screen.getByPlaceholderText('You are a research assistant...')).toHaveValue(
      'First session instructions',
    );
  });

  it('keeps streaming into its own session while another session is active', async () => {
    const first = controlledStream();
    mockChats(first.response);
    render(<PlaygroundPage />);
    await screen.findByRole('button', { name: 'Model: GLM 4.6' });
    await sendPrompt('first question');

    // Leaving the streaming session is allowed again, and the fresh session's
    // controls are live while the background turn runs.
    fireEvent.click(screen.getByRole('button', { name: 'New chat' }));
    expect(screen.getByPlaceholderText(/Type a message/)).toHaveValue('');
    expect(screen.getByLabelText('Temperature')).not.toBeDisabled();

    await act(async () => first.push(contentFrame('background ')));
    await act(async () => first.push(contentFrame('reply')));
    openHistory();
    fireEvent.click(screen.getByRole('button', { name: /first question/ }));
    await waitFor(() => expect(screen.getByText(/background reply/)).toBeInTheDocument());
  });

  it('can start a stream in another session while one is running', async () => {
    const first = controlledStream();
    const second = controlledStream();
    mockChats(first.response, second.response);
    render(<PlaygroundPage />);
    await screen.findByRole('button', { name: 'Model: GLM 4.6' });
    await sendPrompt('one');
    fireEvent.click(screen.getByRole('button', { name: 'New chat' }));
    await sendPrompt('two');

    // Both turns are in flight; each writes into its own session.
    await act(async () => first.push(contentFrame('reply-one')));
    await act(async () => second.push(contentFrame('reply-two')));
    await act(async () => {
      first.end();
      second.end();
    });
    await waitFor(() => expect(screen.getByText(/reply-two/)).toBeInTheDocument());

    openHistory();
    fireEvent.click(screen.getByRole('button', { name: /^one \d/ }));
    expect(screen.getByText(/reply-one/)).toBeInTheDocument();
    // Back to idle: the label reads Send again (disabled only because the
    // editor is empty, not because something is streaming).
    expect(screen.getByRole('button', { name: 'Send' })).toBeDisabled();
  });

  it('protects the streaming session from deletion but not the others', async () => {
    const first = controlledStream();
    mockChats(first.response);
    render(<PlaygroundPage />);
    await screen.findByRole('button', { name: 'Model: GLM 4.6' });
    await sendPrompt('busy');
    fireEvent.click(screen.getByRole('button', { name: 'New chat' }));

    openHistory();
    expect(screen.queryByRole('button', { name: /Delete session busy/ })).toBeNull();
    openHistory();
    fireEvent.click(screen.getByRole('button', { name: /Delete session New session/ }));
    openHistory();
    expect(screen.queryByRole('button', { name: /Delete session New session/ })).toBeNull();

    // The background stream survives the deletion of the other session.
    await act(async () => first.push(contentFrame('still streaming')));
    openHistory();
    fireEvent.click(screen.getByRole('button', { name: /busy/ }));
    await waitFor(() => expect(screen.getByText(/still streaming/)).toBeInTheDocument());
  });

  it('stops only the active session stream', async () => {
    const first = controlledStream();
    mockChats(first.response);
    render(<PlaygroundPage />);
    await screen.findByRole('button', { name: 'Model: GLM 4.6' });
    await sendPrompt('stoppable');
    fireEvent.click(screen.getByRole('button', { name: 'New chat' }));

    // Another session's stream shows no Stop control here.
    expect(screen.queryByRole('button', { name: 'Stop' })).toBeNull();
    openHistory();
    fireEvent.click(screen.getByRole('button', { name: /stoppable/ }));
    fireEvent.click(await screen.findByRole('button', { name: 'Stop' }));
    // Aborting makes the parked read reject, exactly as a real reader does.
    await act(async () => first.failRead());
    await waitFor(() => expect(screen.queryByRole('button', { name: 'Stop' })).toBeNull());
  });

  it('renders assistant markdown as styled elements, not literal text', async () => {
    mockStream([contentFrame('- one\n- two'), 'data: [DONE]\n\n']);
    const { container } = render(<PlaygroundPage />);
    await sendPrompt();

    // The page used to lean on `prose`, which is a no-op here — the typography
    // plugin is not installed. The utilities have to be on the elements.
    await waitFor(() => expect(container.querySelector('ul')).toHaveClass('list-disc'));
    expect(container.querySelectorAll('li')).toHaveLength(2);
    expect(screen.queryByText('- one')).toBeNull();
  });

  it('flags a fallback and names the attempt that failed', async () => {
    mockStream([
      routeFrame({ host: 'api.z.ai' }),
      routeFrame({
        provider: 'chutes',
        endpoint_id: 'glm-4.6:chutes-api',
        host: 'llm.chutes.ai',
        fallback: true,
        failed_attempts: [
          {
            provider: 'zai',
            endpoint_id: 'glm-4.6:zai-api',
            error_type: 'HTTPStatusError',
          },
        ],
      }),
      contentFrame('hi'),
      'data: [DONE]\n\n',
    ]);
    render(<PlaygroundPage />);
    await sendPrompt();

    // Last frame wins: the fallback is what actually served the response.
    const badge = await screen.findByTitle(/served by fallback/);
    expect(badge).toHaveTextContent('glm-4.6:chutes-api');
    expect(badge).toHaveClass('text-amber-700');
    expect(badge.getAttribute('title')).toContain('failed: glm-4.6:zai-api (HTTPStatusError)');
  });

  it('keeps the routing badge when the stream dies mid-turn', async () => {
    const encoder = new TextEncoder();
    let sent = false;
    fetchWithAuth.mockImplementation(async (_base: string, path: string) => {
      if (path === '/internal/playground/models') return MODELS;
      return {
        ok: true,
        body: {
          getReader: () => ({
            read: async () => {
              if (sent) throw new Error('network error');
              sent = true;
              return { done: false, value: encoder.encode(routeFrame()) };
            },
          }),
        },
      };
    });
    render(<PlaygroundPage />);
    await sendPrompt();

    // A router exception after the routing frame is exactly when knowing the
    // endpoint matters most, so the error must not wipe the badge.
    await screen.findByText('Error: Lost the connection to the server mid-reply.');
    expect(screen.getByTitle(/endpoint: glm-4\.6:zai-api/)).toBeInTheDocument();
  });

  it('retries a failed turn with the same question', async () => {
    mockChats(
      errorResponse('upstream down'),
      sseResponse([contentFrame('second try'), 'data: [DONE]\n\n']),
    );
    render(<PlaygroundPage />);
    await sendPrompt();
    fireEvent.click(await screen.findByRole('button', { name: 'Retry' }));

    await screen.findByText('second try');
    expect(screen.queryByText(/upstream down/)).toBeNull();
    expect(sentHistories()[1]).toEqual([{ role: 'user', content: 'hi' }]);
  });

  it('surfaces a model-list failure with a retry', async () => {
    fetchWithAuth.mockRejectedValueOnce(new Error('Service unavailable')).mockResolvedValue(MODELS);
    render(<PlaygroundPage />);

    expect(
      await screen.findByText(/Couldn't load models: Service unavailable/),
    ).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Model: Models unavailable' })).toBeDisabled();
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    expect(await screen.findByRole('button', { name: 'Model: GLM 4.6' })).toBeEnabled();
    expect(screen.queryByText(/Couldn't load models/)).toBeNull();
  });

  it('says when the reply was cut off by Max Tokens', async () => {
    mockStream([
      contentFrame('partial'),
      frame({ choices: [{ index: 0, delta: {}, finish_reason: 'length' }] }),
      'data: [DONE]\n\n',
    ]);
    render(<PlaygroundPage />);
    await sendPrompt();
    expect(await screen.findByText(/Cut off at the Max Tokens limit/)).toBeInTheDocument();
  });

  it('moves the last question back into the editor, with undo', async () => {
    mockStream([contentFrame('answer'), 'data: [DONE]\n\n']);
    render(<PlaygroundPage />);
    await sendPrompt('my question');
    await screen.findByText('answer');

    fireEvent.click(screen.getByRole('button', { name: 'Edit' }));
    expect(screen.getByRole('textbox', { name: 'Message' })).toHaveValue('my question');
    expect(screen.queryByText('answer')).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: 'Undo' }));
    expect(screen.getByText('answer')).toBeInTheDocument();
    expect(screen.getByRole('textbox', { name: 'Message' })).toHaveValue('');
  });

  it('can undo clearing the conversation', async () => {
    mockStream([contentFrame('answer'), 'data: [DONE]\n\n']);
    render(<PlaygroundPage />);
    await sendPrompt();
    await screen.findByText('answer');

    fireEvent.click(screen.getByRole('button', { name: 'Clear conversation' }));
    expect(screen.getByText('Start a conversation')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Undo' }));
    expect(screen.getByText('answer')).toBeInTheDocument();
  });

  it('can undo deleting a session', async () => {
    fetchWithAuth.mockResolvedValue(MODELS);
    render(<PlaygroundPage />);
    await screen.findByRole('button', { name: 'Model: GLM 4.6' });
    fireEvent.click(screen.getByRole('button', { name: 'New chat' }));
    openHistory();
    expect(screen.getAllByRole('button', { name: /^Delete session/ })).toHaveLength(2);

    openHistory();
    fireEvent.click(screen.getAllByRole('button', { name: /^Delete session/ })[0]);
    expect(screen.queryByRole('dialog', { name: 'History' })).toBeNull();
    expect(screen.getByRole('button', { name: 'Undo' })).toBeEnabled();
    openHistory();
    expect(screen.queryAllByRole('button', { name: /^Delete session/ })).toHaveLength(0);
    fireEvent.click(screen.getByRole('button', { name: 'Close history' }));
    fireEvent.click(screen.getByRole('button', { name: 'Undo' }));
    openHistory();
    expect(screen.getAllByRole('button', { name: /^Delete session/ })).toHaveLength(2);
  });

  it('starts a new session with the current settings', async () => {
    fetchWithAuth.mockResolvedValue(MODELS);
    render(<PlaygroundPage />);
    await screen.findByRole('button', { name: 'Model: GLM 4.6' });
    fireEvent.change(screen.getByLabelText('Temperature'), { target: { value: '1.5' } });
    fireEvent.change(screen.getByLabelText('Max tokens'), { target: { value: '8192' } });
    fireEvent.change(screen.getByLabelText('System prompt'), {
      target: { value: 'Be terse.' },
    });

    fireEvent.click(screen.getByRole('button', { name: 'New chat' }));
    expect(screen.getByLabelText('Temperature')).toHaveValue('1.5');
    expect(screen.getByLabelText('Max tokens')).toHaveValue('8192');
    expect(screen.getByLabelText('System prompt')).toHaveValue('Be terse.');
  });

  it('keeps the API format and reasoning effort in a new session', async () => {
    fetchWithAuth.mockResolvedValue({
      ok: true,
      json: async () => ({
        models: [
          {
            id: 'glm-4.6',
            name: 'GLM 4.6',
            provider: 'zai',
            providers: [],
            reasoning_efforts: ['low', 'high'],
          },
        ],
      }),
    });
    render(<PlaygroundPage />);
    await screen.findByRole('button', { name: 'Model: GLM 4.6' });
    chooseOption('API', 'Responses');
    chooseOption('Reasoning effort', 'high');

    fireEvent.click(screen.getByRole('button', { name: 'New chat' }));
    expect(screen.getByRole('combobox', { name: 'API' })).toHaveTextContent('Responses');
    expect(screen.getByRole('combobox', { name: 'Reasoning effort' })).toHaveTextContent('high');
  });

  it('keeps reasoning expansion to the message it was opened on', async () => {
    mockStream([
      frame({ choices: [{ index: 0, delta: { reasoning_content: 'pondering' } }] }),
      contentFrame('answer'),
      'data: [DONE]\n\n',
    ]);
    render(<PlaygroundPage />);
    await sendPrompt();
    fireEvent.click(await screen.findByRole('button', { name: /^(Thought for|Thinking)/ }));
    expect(screen.getByText('pondering')).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'New chat' }));
    await sendPrompt();
    await screen.findByRole('button', { name: /^(Thought for|Thinking)/ });
    expect(screen.queryByText('pondering')).toBeNull();
  });

  it('reports a failed copy instead of claiming success', async () => {
    Object.defineProperty(window, 'isSecureContext', { value: true, configurable: true });
    Object.defineProperty(navigator, 'clipboard', {
      value: { writeText: vi.fn().mockRejectedValue(new Error('denied')) },
      configurable: true,
    });
    document.execCommand = vi.fn(() => false);
    mockStream([contentFrame('answer'), 'data: [DONE]\n\n']);
    render(<PlaygroundPage />);
    await sendPrompt();
    await screen.findByText('answer');

    fireEvent.click(screen.getAllByRole('button', { name: 'Copy message' })[1]);
    expect(await screen.findByRole('button', { name: 'Copy failed' })).toBeInTheDocument();
  });

  it('stops following the stream once the reader scrolls up', async () => {
    const stream = controlledStream();
    mockChats(stream.response);
    render(<PlaygroundPage />);
    await sendPrompt();
    const chat = screen.getByRole('region', { name: 'Conversation' });
    const scrollTo = vi.mocked(Element.prototype.scrollTo);
    const place = (top: number) => {
      Object.defineProperty(chat, 'scrollHeight', { value: 1000, configurable: true });
      Object.defineProperty(chat, 'clientHeight', { value: 400, configurable: true });
      Object.defineProperty(chat, 'scrollTop', { value: top, configurable: true });
      fireEvent.scroll(chat);
    };
    place(600);
    place(200);
    expect(screen.getByRole('button', { name: /Jump to latest/ })).toBeInTheDocument();

    scrollTo.mockClear();
    stream.push(contentFrame('more text'));
    await screen.findByText('more text');
    expect(scrollTo).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole('button', { name: /Jump to latest/ }));
    expect(scrollTo).toHaveBeenCalled();
    expect(screen.queryByRole('button', { name: /Jump to latest/ })).toBeNull();
    stream.end();
  });

  it('does not scroll the visible session while a background session streams', async () => {
    const first = controlledStream();
    mockChats(first.response);
    render(<PlaygroundPage />);
    await screen.findByRole('button', { name: 'Model: GLM 4.6' });
    await sendPrompt('background turn');

    // Switch to a fresh session C; the first turn keeps streaming in secret.
    fireEvent.click(screen.getByRole('button', { name: 'New chat' }));
    const scrollTo = vi.mocked(Element.prototype.scrollTo);
    scrollTo.mockClear();

    // Background deltas flush into their own session but must not yank the
    // visible session's scroll — even though the stream began while its
    // session was the visible one.
    await act(async () => first.push(contentFrame('background ')));
    await act(async () => first.push(contentFrame('deltas')));
    await act(async () => first.push(routeFrame()));
    await act(async () => first.end());

    expect(scrollTo).not.toHaveBeenCalled();

    // The background turn did land in its own session.
    openHistory();
    fireEvent.click(screen.getByRole('button', { name: /^background turn/ }));
    await waitFor(() => expect(screen.getByText(/background deltas/)).toBeInTheDocument());
  });

  it('follows the stream of the session the reader is watching', async () => {
    const first = controlledStream();
    mockChats(first.response);
    render(<PlaygroundPage />);
    await screen.findByRole('button', { name: 'Model: GLM 4.6' });
    await sendPrompt('watched turn');

    const scrollTo = vi.mocked(Element.prototype.scrollTo);
    scrollTo.mockClear();
    await act(async () => first.push(contentFrame('visible ')));
    await act(async () => first.push(contentFrame('deltas')));
    await act(async () => first.end());

    // The visible session's own stream still auto-scrolls.
    expect(scrollTo).toHaveBeenCalled();
    await waitFor(() => expect(screen.getByText(/visible deltas/)).toBeInTheDocument());
  });

  it('scrolls once the drawn text is on the page, not before', async () => {
    const stream = controlledStream();
    mockChats(stream.response);
    render(<PlaygroundPage />);
    await sendPrompt();
    const seen: string[] = [];
    const chat = screen.getByRole('region', { name: 'Conversation' });
    chat.scrollTo = (() => seen.push(chat.textContent ?? '')) as typeof chat.scrollTo;

    stream.push(contentFrame('newest text'));
    await screen.findByText('newest text');

    expect(seen.length).toBeGreaterThan(0);
    expect(seen.every((text) => text.includes('newest text'))).toBe(true);
    stream.end();
  });

  it('draws a long reasoning phase less often than once a frame', async () => {
    const frames: FrameRequestCallback[] = [];
    vi.stubGlobal('requestAnimationFrame', (callback: FrameRequestCallback) =>
      frames.push(callback),
    );
    const clock = vi.spyOn(performance, 'now').mockReturnValue(10_000);
    try {
      const stream = controlledStream();
      mockChats(stream.response);
      render(<PlaygroundPage />);
      await sendPrompt();
      const conversation = screen.getByRole('region', { name: 'Conversation' });
      const think = (text: string) =>
        act(async () =>
          stream.push(frame({ choices: [{ index: 0, delta: { reasoning_content: text } }] })),
        );
      const nextFrame = (at: number) => {
        clock.mockReturnValue(at);
        act(() => frames.splice(0).forEach((callback) => callback(at)));
      };

      await think('x'.repeat(5000));
      nextFrame(10_100);
      fireEvent.click(screen.getByRole('button', { name: /^Thinking/ }));
      expect(conversation).toHaveTextContent('xxx');

      // 5,000 characters are drawn every 100 ms.
      await think('later thought');
      nextFrame(10_116);
      expect(conversation).not.toHaveTextContent('later thought');
      nextFrame(10_300);
      expect(conversation).toHaveTextContent('later thought');
      await act(async () => stream.end());
    } finally {
      clock.mockRestore();
      vi.unstubAllGlobals();
    }
  });

  it('never lets an old Undo overwrite a newer conversation', async () => {
    mockChats(
      sseResponse([contentFrame('first answer'), 'data: [DONE]\n\n']),
      sseResponse([contentFrame('second answer'), 'data: [DONE]\n\n']),
    );
    render(<PlaygroundPage />);
    await sendPrompt('first');
    await screen.findByText('first answer');
    fireEvent.click(screen.getByRole('button', { name: 'Clear conversation' }));
    expect(screen.getByRole('button', { name: 'Undo' })).toBeInTheDocument();

    await sendPrompt('second');
    await screen.findByText('second answer');
    expect(screen.queryByRole('button', { name: 'Undo' })).toBeNull();
    expect(screen.queryByText('first answer')).toBeNull();
  });

  it('expires the Undo of an idle session while another session streams', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const first = controlledStream();
      mockChats(first.response);
      render(<PlaygroundPage />);
      await screen.findByRole('button', { name: 'Model: GLM 4.6' });
      await sendPrompt('streaming one');

      // Session C: idle, gets the Undo action. Its Undo is live even though
      // session A streams — the pause is per session, not global.
      fireEvent.click(screen.getByRole('button', { name: 'New chat' }));
      openHistory();
      fireEvent.click(screen.getAllByRole('button', { name: /Delete session/ })[0]);
      expect(screen.getByRole('button', { name: 'Undo' })).toBeEnabled();

      // The countdown runs to expiry while A's stream keeps going.
      await act(() => vi.advanceTimersByTimeAsync(8_000));
      expect(screen.queryByRole('button', { name: 'Undo' })).toBeNull();

      // And A's stream is unaffected: it still lands its deltas.
      await act(async () => first.push(contentFrame(' done')));
      openHistory();
      fireEvent.click(screen.getByRole('button', { name: /^streaming one/ }));
      await act(async () => first.end());
      await waitFor(() => expect(screen.getByText(/done/)).toBeInTheDocument());
    } finally {
      vi.useRealTimers();
    }
  });

  it('keeps the Undo timer paused until its own session stops streaming', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const first = controlledStream();
      mockChats(first.response);
      render(<PlaygroundPage />);
      await screen.findByRole('button', { name: 'Model: GLM 4.6' });
      await sendPrompt('busy session');
      await act(async () => first.push(contentFrame('partial')));
      await screen.findByText('partial');

      // Clearing mid-stream creates an Undo whose own session is still
      // streaming: paused, and seven seconds do not advance the countdown.
      fireEvent.click(screen.getByRole('button', { name: 'Clear conversation' }));
      expect(screen.getByRole('button', { name: 'Undo' })).toBeDisabled();
      await act(() => vi.advanceTimersByTimeAsync(7_000));
      expect(screen.getByRole('button', { name: 'Undo' })).toBeDisabled();

      // The turn winds down; the timer then runs its full span from the unpause.
      await act(async () => first.end());
      await waitFor(() => expect(screen.getByRole('button', { name: 'Undo' })).toBeEnabled());
      await act(() => vi.advanceTimersByTimeAsync(7_000));
      expect(screen.getByRole('button', { name: 'Undo' })).toBeInTheDocument();
      await act(() => vi.advanceTimersByTimeAsync(1_000));
      expect(screen.queryByRole('button', { name: 'Undo' })).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });

  it('opens Configuration independently from History on a phone', async () => {
    mockStream([]);
    render(<PlaygroundPage />);
    await screen.findByRole('button', { name: 'Model: GLM 4.6' });

    const toggle = screen.getByRole('button', { name: 'Configuration' });
    const drawer = screen.getByRole('complementary', { name: 'Configuration' });
    expect(toggle).toHaveAttribute('aria-controls', drawer.id);
    expect(toggle).toHaveAttribute('aria-expanded', 'false');

    fireEvent.click(toggle);

    expect(toggle).toHaveAttribute('aria-expanded', 'true');
    expect(screen.getByRole('button', { name: 'Close configuration' })).toHaveFocus();

    fireEvent.keyDown(document, { key: 'Escape' });

    expect(toggle).toHaveAttribute('aria-expanded', 'false');
    expect(toggle).toHaveFocus();

    // The empty conversation offers the same drawer, and closing returns focus.
    fireEvent.click(screen.getByRole('button', { name: 'Open configuration' }));
    expect(toggle).toHaveAttribute('aria-expanded', 'true');
    fireEvent.click(screen.getByRole('button', { name: 'Close configuration' }));
    expect(toggle).toHaveAttribute('aria-expanded', 'false');
    expect(toggle).toHaveFocus();
  });

  it('searches History and returns to the selected conversation without changing configuration', async () => {
    mockStream([contentFrame('first answer'), 'data: [DONE]\n\n']);
    render(<PlaygroundPage />);
    await sendPrompt('first question');
    await screen.findByText('first answer');
    fireEvent.change(screen.getByLabelText('Temperature'), { target: { value: '1.5' } });
    fireEvent.click(screen.getByRole('button', { name: 'New chat' }));
    fireEvent.change(screen.getByLabelText('Temperature'), { target: { value: '0.2' } });

    expect(screen.queryByRole('dialog', { name: 'History' })).toBeNull();
    openHistory();
    expect(screen.getByRole('searchbox', { name: 'Search sessions' })).toHaveFocus();
    fireEvent.change(screen.getByRole('searchbox'), { target: { value: 'not found' } });
    expect(screen.getByText('No matching sessions.')).toBeInTheDocument();
    fireEvent.change(screen.getByRole('searchbox'), { target: { value: 'first question' } });
    fireEvent.click(screen.getByRole('button', { name: /^first question/ }));
    expect(screen.queryByRole('dialog', { name: 'History' })).toBeNull();
    expect(screen.getByLabelText('Message')).toHaveFocus();
    expect(screen.getByLabelText('Temperature')).toHaveValue('1.5');
    expect(screen.getByText('first answer')).toBeInTheDocument();
  });

  it('labels and finds a History chat by the model that answered, not the one selected later', async () => {
    const models = {
      ok: true,
      json: async () => ({
        models: [
          { id: 'glm-4.6', name: 'GLM 4.6', provider: 'zai', providers: [] },
          { id: 'deepseek-v4', name: 'DeepSeek V4', provider: 'deepseek', providers: [] },
        ],
      }),
    };
    const chats: unknown[] = [
      errorResponse('upstream down'),
      sseResponse([contentFrame('an answer'), 'data: [DONE]\n\n']),
      errorResponse('upstream down'),
    ];
    fetchWithAuth.mockImplementation(async (_base: string, path: string) =>
      path === '/internal/playground/models' ? models : chats.shift(),
    );
    const pickModel = (from: string, to: RegExp) => {
      fireEvent.click(screen.getByRole('button', { name: `Model: ${from}` }));
      fireEvent.click(screen.getByRole('option', { name: to }));
    };
    const expectLabel = (label: string) => {
      openHistory();
      expect(screen.getByRole('button', { name: /^a question/ })).toHaveTextContent(label);
      fireEvent.click(screen.getByRole('button', { name: 'Close history' }));
    };
    render(<PlaygroundPage />);
    await screen.findByRole('button', { name: 'Model: DeepSeek V4' });

    // Nothing answered yet: the model that was asked.
    await sendPrompt('a question');
    await screen.findByText(/upstream down/);
    pickModel('DeepSeek V4', /GLM 4.6, glm-4.6/);
    expectLabel('2 messages · deepseek-v4');

    await sendPrompt('again');
    await screen.findByText('an answer');
    pickModel('GLM 4.6', /DeepSeek V4, deepseek-v4/);
    expectLabel('4 messages · glm-4.6');

    // A model that only failed never answered.
    await sendPrompt('once more');
    await waitFor(() => expect(screen.getAllByText(/upstream down/)).toHaveLength(2));
    expectLabel('6 messages · glm-4.6');

    // The search reads the same label, and an empty chat keeps its selected model.
    fireEvent.click(screen.getByRole('button', { name: 'New chat' }));
    openHistory();
    fireEvent.change(screen.getByRole('searchbox'), { target: { value: 'glm-4.6' } });
    expect(screen.getByRole('button', { name: /^a question/ })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /^New session/ })).toBeNull();
    fireEvent.change(screen.getByRole('searchbox'), { target: { value: 'deepseek' } });
    expect(screen.queryByRole('button', { name: /^a question/ })).toBeNull();
    expect(
      screen.getByRole('button', { name: /^New session No messages · deepseek-v4/ }),
    ).toBeInTheDocument();
  });

  it('closes History with Escape and keeps the two mobile drawers mutually exclusive', async () => {
    mockStream([]);
    render(<PlaygroundPage />);
    await screen.findByRole('button', { name: 'Model: GLM 4.6' });
    const configuration = screen.getByRole('button', { name: 'Configuration' });
    const history = screen.getByRole('button', { name: 'History' });
    fireEvent.click(configuration);
    openHistory();
    expect(configuration).toHaveAttribute('aria-expanded', 'false');
    fireEvent.keyDown(document, { key: 'Escape' });
    expect(history).toHaveAttribute('aria-expanded', 'false');
    expect(history).toHaveFocus();
    openHistory();
    fireEvent.click(configuration);
    expect(history).toHaveAttribute('aria-expanded', 'false');
    expect(configuration).toHaveAttribute('aria-expanded', 'true');
    fireEvent.click(screen.getByRole('button', { name: 'New chat' }));
    expect(configuration).toHaveAttribute('aria-expanded', 'false');
  });

  it('keeps Tab inside History while it is open', async () => {
    mockStream([]);
    render(<PlaygroundPage />);
    await screen.findByRole('button', { name: 'Model: GLM 4.6' });
    openHistory();

    const history = screen.getByRole('dialog', { name: 'History' });
    const close = within(history).getByRole('button', { name: 'Close history' });
    const session = within(history).getByRole('button', { name: /^New session/ });
    expect(history).toHaveAttribute('aria-modal', 'true');

    // Forwards off the last control and backwards off the first both wrap.
    session.focus();
    fireEvent.keyDown(document, { key: 'Tab' });
    expect(close).toHaveFocus();
    fireEvent.keyDown(document, { key: 'Tab', shiftKey: true });
    expect(session).toHaveFocus();

    // Focus that escaped to the page behind is brought back in.
    screen.getByLabelText('Message').focus();
    fireEvent.keyDown(document, { key: 'Tab' });
    expect(close).toHaveFocus();
  });

  it('leaves focus in the message box when a new chat closes a drawer', async () => {
    mockStream([]);
    render(<PlaygroundPage />);
    await screen.findByRole('button', { name: 'Model: GLM 4.6' });
    for (const name of ['History', 'Configuration']) {
      fireEvent.click(screen.getByRole('button', { name }));
      const newChat = screen.getByRole('button', { name: 'New chat' });
      newChat.focus();
      fireEvent.click(newChat);
      expect(screen.getByRole('button', { name })).toHaveAttribute('aria-expanded', 'false');
      expect(screen.getByLabelText('Message')).toHaveFocus();
    }
  });

  it('closes only the connect dialog, not the drawer under it, on Escape', async () => {
    mockStream([]);
    render(<PlaygroundPage />);
    await screen.findByRole('button', { name: 'Model: GLM 4.6' });
    const configuration = screen.getByRole('button', { name: 'Configuration' });
    fireEvent.click(configuration);
    const add = screen.getByRole('button', { name: '+ Add MCP server' });
    add.focus();
    fireEvent.click(add);

    // A list open inside the dialog takes the first Escape for itself.
    const authentication = screen.getByRole('combobox', { name: 'Authentication' });
    openOptions(authentication);
    fireEvent.keyDown(authentication, { key: 'Escape' });
    expect(authentication).toHaveAttribute('aria-expanded', 'false');
    expect(screen.getByRole('dialog')).toBeInTheDocument();

    fireEvent.keyDown(screen.getByLabelText('MCP server URL'), { key: 'Escape' });
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(configuration).toHaveAttribute('aria-expanded', 'true');
    expect(add).toHaveFocus();
  });

  it('says on the History button that another session is still generating', async () => {
    const first = controlledStream();
    mockChats(first.response);
    render(<PlaygroundPage />);
    await screen.findByRole('button', { name: 'Model: GLM 4.6' });
    const history = screen.getByRole('button', { name: 'History' });
    await sendPrompt('background turn');
    expect(history).not.toHaveAccessibleDescription();

    fireEvent.click(screen.getByRole('button', { name: 'New chat' }));
    expect(history).toHaveAccessibleDescription('1 session is generating in the background');

    await act(async () => first.end());
    await waitFor(() => expect(history).not.toHaveAccessibleDescription());
  });

  describe('in a wide window', () => {
    afterEach(() => vi.unstubAllGlobals());

    it('keeps focus in a field when widening turns the drawer into the panel', async () => {
      const { setWide } = stubWindowWidth(false);
      mockStream([]);
      render(<PlaygroundPage />);
      await screen.findByRole('button', { name: 'Model: GLM 4.6' });
      fireEvent.click(screen.getByRole('button', { name: 'Configuration' }));
      const panel = screen.getByRole('complementary', { name: 'Configuration' });
      const field = panel.querySelector('textarea')!;
      field.focus();

      setWide(true);

      expect(screen.queryByRole('button', { name: 'Close configuration' })).toBeNull();
      expect(field).toHaveFocus();
    });

    it('shows Configuration beside the conversation until it is collapsed', async () => {
      stubWindowWidth(true);
      mockStream([]);
      render(<PlaygroundPage />);
      await screen.findByRole('button', { name: 'Model: GLM 4.6' });
      const toggle = screen.getByRole('button', { name: 'Configuration' });

      // A panel, not a drawer: nothing to close, and focus is left alone.
      expect(toggle).toHaveAttribute('aria-expanded', 'true');
      expect(screen.queryByRole('button', { name: 'Close configuration' })).toBeNull();
      expect(screen.queryByRole('button', { name: 'Open configuration' })).toBeNull();

      // Neither a new chat nor History puts the panel away.
      fireEvent.click(screen.getByRole('button', { name: 'New chat' }));
      openHistory();
      fireEvent.keyDown(document, { key: 'Escape' });
      expect(toggle).toHaveAttribute('aria-expanded', 'true');

      fireEvent.click(toggle);
      expect(toggle).toHaveAttribute('aria-expanded', 'false');
      // Escape is the drawer's key; a collapsed panel has nothing to close.
      fireEvent.keyDown(document, { key: 'Escape' });
      expect(toggle).toHaveAttribute('aria-expanded', 'false');

      fireEvent.click(screen.getByRole('button', { name: 'Open configuration' }));
      expect(toggle).toHaveAttribute('aria-expanded', 'true');
    });
  });

  it('renders a text block followed by a tool call at a later block index', async () => {
    stubWindowWidth(true);
    fetchWithAuth.mockImplementation(async (_base: string, path: string) => {
      if (path === '/internal/playground/models') return MODELS;
      if (path === '/internal/playground/mcp/tools') {
        return {
          ok: true,
          json: async () => ({
            tools: [
              { name: 'search', description: 'Search docs', inputSchema: { type: 'object' } },
            ],
          }),
        };
      }
      return sseResponse([
        frame({ type: 'content_block_start', index: 0, content_block: { type: 'text', text: '' } }),
        frame({
          type: 'content_block_delta',
          index: 0,
          delta: { type: 'text_delta', text: 'Let me check.' },
        }),
        frame({
          type: 'content_block_start',
          index: 1,
          content_block: { type: 'tool_use', id: 'tu1', name: 'search', input: {} },
        }),
        frame({
          type: 'content_block_delta',
          index: 1,
          delta: { type: 'input_json_delta', partial_json: '{"q":"x"}' },
        }),
        frame({ type: 'content_block_stop', index: 1 }),
        frame({ type: 'message_delta', delta: { stop_reason: 'tool_use' } }),
      ]);
    });

    render(<PlaygroundPage />);
    await screen.findByRole('button', { name: 'Model: GLM 4.6' });
    fireEvent.click(screen.getByRole('button', { name: '+ Add MCP server' }));
    fireEvent.change(screen.getByLabelText('MCP server URL'), {
      target: { value: 'https://mcp.example/mcp' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Connect' }));
    fireEvent.click(await screen.findByRole('checkbox', { name: /search/ }));
    chooseOption('API', 'Anthropic Messages');
    await sendPrompt('weather?');

    expect(await screen.findByText('Let me check.')).toBeInTheDocument();
    expect(screen.getAllByText('search').length).toBeGreaterThan(1);
    expect(screen.getByRole('button', { name: 'Run' })).not.toBeDisabled();
  });

  it('accumulates a Chat Completions tool name split across fragments', async () => {
    stubWindowWidth(true);
    fetchWithAuth.mockImplementation(async (_base: string, path: string) => {
      if (path === '/internal/playground/models') return MODELS;
      if (path === '/internal/playground/mcp/tools') {
        return {
          ok: true,
          json: async () => ({
            tools: [
              {
                name: 'get_weather',
                description: 'Current weather',
                inputSchema: { type: 'object' },
              },
            ],
          }),
        };
      }
      return sseResponse([
        frame({
          choices: [
            {
              index: 0,
              delta: {
                tool_calls: [
                  {
                    index: 0,
                    id: 'c1',
                    type: 'function',
                    function: { name: 'get_', arguments: '' },
                  },
                ],
              },
              finish_reason: null,
            },
          ],
        }),
        frame({
          choices: [
            {
              index: 0,
              delta: {
                tool_calls: [
                  { index: 0, function: { name: 'weather', arguments: '{"city":"Paris"}' } },
                ],
              },
              finish_reason: null,
            },
          ],
        }),
        frame({ choices: [{ index: 0, delta: {}, finish_reason: 'tool_calls' }] }),
      ]);
    });

    render(<PlaygroundPage />);
    await screen.findByRole('button', { name: 'Model: GLM 4.6' });
    fireEvent.click(screen.getByRole('button', { name: '+ Add MCP server' }));
    fireEvent.change(screen.getByLabelText('MCP server URL'), {
      target: { value: 'https://mcp.example/mcp' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Connect' }));
    fireEvent.click(await screen.findByRole('checkbox', { name: /get_weather/ }));
    await sendPrompt('weather?');

    expect(await screen.findByRole('button', { name: 'Run' })).not.toBeDisabled();
  });

  it.each([
    ['only in the finished item', []],
    ['in fragments and again in the finished item', ['{"city":', '"Paris"}']],
    ['in fragments that fall short of the finished item', ['{"city":']],
  ])('runs a Responses tool call whose arguments arrive %s', async (_how, fragments) => {
    stubWindowWidth(true);
    fetchWithAuth.mockImplementation(async (_base: string, path: string) => {
      if (path === '/internal/playground/models') return MODELS;
      if (path === '/internal/playground/mcp/tools') {
        return {
          ok: true,
          json: async () => ({
            tools: [
              {
                name: 'get_weather',
                description: 'Current weather',
                inputSchema: { type: 'object' },
              },
            ],
          }),
        };
      }
      if (path === '/internal/playground/mcp/call') {
        return { ok: true, json: async () => ({ content: 'Sunny', isError: false }) };
      }
      const item = { type: 'function_call', id: 'fc_1', call_id: 'c1', name: 'get_weather' };
      return sseResponse([
        frame({
          type: 'response.output_item.added',
          output_index: 0,
          item: { ...item, arguments: '' },
        }),
        ...fragments.map((delta) =>
          frame({ type: 'response.function_call_arguments.delta', output_index: 0, delta }),
        ),
        frame({
          type: 'response.output_item.done',
          output_index: 0,
          item: { ...item, arguments: '{"city":"Paris"}', status: 'completed' },
        }),
        frame({ type: 'response.completed', response: { status: 'completed' } }),
      ]);
    });

    render(<PlaygroundPage />);
    await screen.findByRole('button', { name: 'Model: GLM 4.6' });
    fireEvent.click(screen.getByRole('button', { name: '+ Add MCP server' }));
    fireEvent.change(screen.getByLabelText('MCP server URL'), {
      target: { value: 'https://mcp.example/mcp' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Connect' }));
    fireEvent.click(await screen.findByRole('checkbox', { name: /get_weather/ }));
    chooseOption('API', 'Responses');
    await sendPrompt('weather?');

    const run = await screen.findByRole('button', { name: 'Run' });
    await waitFor(() => expect(run).not.toBeDisabled());
    fireEvent.click(run);

    await waitFor(() => {
      const call = fetchWithAuth.mock.calls.find(
        (args) => args[1] === '/internal/playground/mcp/call',
      );
      expect(JSON.parse(call?.[2].body).arguments).toEqual({ city: 'Paris' });
    });
  });

  it('runs a tool call with the server as the session has it now', async () => {
    stubWindowWidth(true);
    fetchWithAuth.mockImplementation(async (_base: string, path: string) => {
      if (path === '/internal/playground/models') return MODELS;
      if (path === '/internal/playground/mcp/tools') {
        const tools = [{ name: 'search', description: 'Docs', inputSchema: { type: 'object' } }];
        return { ok: true, json: async () => ({ tools }) };
      }
      if (path === '/internal/playground/mcp/call') return errorResponse('Unauthorized', 401);
      return sseResponse([
        frame({
          choices: [
            {
              index: 0,
              delta: {
                tool_calls: [{ index: 0, id: 'c1', function: { name: 'search', arguments: '{}' } }],
              },
            },
          ],
        }),
      ]);
    });
    const connect = async (token: string) => {
      fireEvent.click(screen.getByRole('button', { name: '+ Add MCP server' }));
      fireEvent.change(screen.getByLabelText('MCP server URL'), {
        target: { value: 'https://mcp.example/mcp' },
      });
      chooseOption('Authentication', 'Access token / API key');
      fireEvent.change(screen.getByLabelText('access token'), { target: { value: token } });
      fireEvent.click(screen.getByRole('button', { name: 'Connect' }));
      await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    };
    const sentTokens = () =>
      fetchWithAuth.mock.calls
        .filter(([, path]) => path === '/internal/playground/mcp/call')
        .map(([, , init]) => JSON.parse(init.body).headers.Authorization);

    render(<PlaygroundPage />);
    await screen.findByRole('button', { name: 'Model: GLM 4.6' });
    await connect('expired');
    fireEvent.click(screen.getByRole('checkbox', { name: /search/ }));
    await sendPrompt('look it up');
    fireEvent.click(await screen.findByRole('button', { name: 'Run' }));
    await screen.findByText('Unauthorized');

    await connect('fresh');
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    await waitFor(() => expect(sentTokens()).toEqual(['Bearer expired', 'Bearer fresh']));
    await screen.findByText('Unauthorized');

    fireEvent.click(screen.getByRole('button', { name: /^Remove .*mcp\.example/ }));
    expect(screen.queryByRole('button', { name: 'Retry' })).toBeNull();
  });

  it('connects an MCP server from the dialog with a Bearer token and a description', async () => {
    stubWindowWidth(true);
    fetchWithAuth.mockImplementation(async (_base: string, path: string) => {
      if (path === '/internal/playground/models') return MODELS;
      if (path === '/internal/playground/mcp/tools') {
        return {
          ok: true,
          json: async () => ({
            tools: [
              { name: 'search', description: 'Search docs', inputSchema: { type: 'object' } },
            ],
          }),
        };
      }
      return sseResponse([]);
    });

    render(<PlaygroundPage />);
    await screen.findByRole('button', { name: 'Model: GLM 4.6' });
    fireEvent.click(screen.getByRole('button', { name: '+ Add MCP server' }));
    fireEvent.change(screen.getByLabelText('MCP server URL'), {
      target: { value: 'https://mcp.example/mcp' },
    });
    fireEvent.change(screen.getByLabelText(/Description/), { target: { value: 'Docs search' } });
    chooseOption('Authentication', 'Access token / API key');
    fireEvent.change(screen.getByLabelText('access token'), { target: { value: 'tok' } });
    fireEvent.click(screen.getByRole('button', { name: 'Connect' }));

    expect(await screen.findByRole('checkbox', { name: /search/ })).toBeInTheDocument();
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(screen.getByText('Docs search')).toBeInTheDocument();
    const call = fetchWithAuth.mock.calls.find(
      (args) => args[1] === '/internal/playground/mcp/tools',
    );
    expect(JSON.parse(call?.[2].body).headers).toEqual({ Authorization: 'Bearer tok' });
  });

  it('aborts every live stream when the page unmounts', async () => {
    const first = controlledStream();
    const second = controlledStream();
    mockChats(first.response, second.response);
    const { unmount } = render(<PlaygroundPage />);
    await screen.findByRole('button', { name: 'Model: GLM 4.6' });
    await sendPrompt('first stream');
    fireEvent.click(screen.getByRole('button', { name: 'New chat' }));
    await sendPrompt('second stream');

    // Both turns are parked mid-stream, one per session.
    const signals: AbortSignal[] = [];
    fetchWithAuth.mock.calls.forEach(([, , init]) => {
      const signal = (init as { signal?: AbortSignal } | undefined)?.signal;
      if (signal) signals.push(signal);
    });
    expect(signals).toHaveLength(2);
    expect(signals.every((s) => !s.aborted)).toBe(true);

    unmount();

    // Unmount pulled the plug on both streams; each turn's parked read
    // observes the abort through its own controller.
    expect(signals.every((s) => s.aborted)).toBe(true);
  });

  it('can undo a clear made mid-stream', async () => {
    const stream = controlledStream();
    mockChats(stream.response);
    render(<PlaygroundPage />);
    await sendPrompt();
    stream.push(contentFrame('partial'));
    await screen.findByText('partial');

    fireEvent.click(screen.getByRole('button', { name: 'Clear conversation' }));
    stream.end();
    await waitFor(() => expect(screen.getByRole('button', { name: 'Undo' })).toBeEnabled());
    fireEvent.click(screen.getByRole('button', { name: 'Undo' }));
    expect(screen.getByText('partial')).toBeInTheDocument();
    expect(screen.getByText('Stopped. The partial reply is kept as context.')).toBeInTheDocument();
  });

  it('ends the turn on an in-band error even if the connection stays open', async () => {
    const stream = controlledStream();
    mockChats(stream.response, sseResponse([contentFrame('fine'), 'data: [DONE]\n\n']));
    render(<PlaygroundPage />);
    await sendPrompt('first');
    stream.push(contentFrame('half an answer'));
    await screen.findByText('half an answer');
    stream.push(frame({ error: { message: 'upstream reset' } }));

    // No end(): the upstream never closes, yet the turn is over and still an error.
    expect(await screen.findByText('Error: upstream reset')).toBeInTheDocument();
    await waitFor(() => expect(screen.queryByRole('button', { name: 'Stop' })).toBeNull());
    await sendPrompt('second');
    await screen.findByText('fine');
    expect(sentHistories()[1]).toEqual([{ role: 'user', content: 'second' }]);
  });

  describe('a connection that goes quiet', () => {
    beforeEach(() => vi.useFakeTimers({ shouldAdvanceTime: true }));
    afterEach(() => vi.useRealTimers());

    it('gives up after 45 s of silence and keeps it out of context', async () => {
      // Sends one frame, then nothing, until the request is aborted -- as the
      // console's proxy does once the backend has dropped.
      const encoder = new TextEncoder();
      let sent = false;
      fetchWithAuth.mockImplementation(
        async (_base: string, path: string, init?: { signal?: AbortSignal }) => {
          if (path === '/internal/playground/models') return MODELS;
          if (sent) return sseResponse([contentFrame('fine'), 'data: [DONE]\n\n']);
          sent = true;
          let first = true;
          const read = () =>
            first
              ? ((first = false),
                Promise.resolve({ done: false, value: encoder.encode(contentFrame('half')) }))
              : new Promise((_resolve, reject) =>
                  init?.signal?.addEventListener('abort', () =>
                    reject(new DOMException('aborted', 'AbortError')),
                  ),
                );
          return { ok: true, body: { getReader: () => ({ read }) } };
        },
      );
      render(<PlaygroundPage />);
      await sendPrompt('first');
      await screen.findByText('half');

      await act(() => vi.advanceTimersByTimeAsync(44_000));
      expect(screen.getByRole('button', { name: 'Stop' })).toBeInTheDocument();
      await act(() => vi.advanceTimersByTimeAsync(1_000));

      expect(
        await screen.findByText(/^Error: Lost the connection: nothing from the server for 45 s\./),
      ).toBeInTheDocument();
      expect(screen.getByText('half')).toBeInTheDocument();
      expect(screen.queryByText(/^Stopped/)).toBeNull();
      await sendPrompt('second');
      await screen.findByText('fine');
      expect(sentHistories()[1]).toEqual([{ role: 'user', content: 'second' }]);
    });
  });

  it('sends Anthropic Messages to the messages endpoint with that format', async () => {
    mockStream([
      `event: content_block_delta\ndata: ${JSON.stringify({
        type: 'content_block_delta',
        delta: { type: 'text_delta', text: 'Anthropic reply' },
      })}\n\n`,
      `event: message_delta\ndata: ${JSON.stringify({
        type: 'message_delta',
        delta: { stop_reason: 'end_turn' },
        usage: { output_tokens: 2 },
      })}\n\n`,
    ]);
    render(<PlaygroundPage />);
    await screen.findByRole('button', { name: 'Model: GLM 4.6' });
    chooseOption('API', 'Anthropic Messages');
    await sendPrompt('hello');

    expect(await screen.findByText('Anthropic reply')).toBeInTheDocument();
    const call = fetchWithAuth.mock.calls.find(
      ([, path]) => path === '/internal/playground/messages',
    );
    expect(call).toBeTruthy();
    const body = JSON.parse((call?.[2] as { body: string }).body);
    expect(body).toMatchObject({
      model: 'glm-4.6',
      messages: [{ role: 'user', content: 'hello' }],
      temperature: 0.7,
      max_tokens: 4096,
      stream: true,
    });
    expect(body).not.toHaveProperty('system_prompt');
  });

  it('renders Responses text deltas from the responses endpoint', async () => {
    mockStream([
      `event: response.output_text.delta\ndata: ${JSON.stringify({
        type: 'response.output_text.delta',
        delta: 'Responses reply',
      })}\n\n`,
    ]);
    render(<PlaygroundPage />);
    await screen.findByRole('button', { name: 'Model: GLM 4.6' });
    chooseOption('API', 'Responses');
    await sendPrompt('hello');

    expect(await screen.findByText('Responses reply')).toBeInTheDocument();
    expect(
      fetchWithAuth.mock.calls.some(([, path]) => path === '/internal/playground/responses'),
    ).toBe(true);
  });

  it('warns about a stopped default without silently choosing another level', async () => {
    fetchWithAuth.mockResolvedValue({
      ok: true,
      json: async () => ({
        models: [
          {
            id: 'example',
            name: 'Example',
            provider: 'example',
            providers: [],
            reasoning_efforts: ['low'],
            default_effort: 'high',
          },
        ],
      }),
    });
    render(<PlaygroundPage />);
    const picker = await screen.findByRole('combobox', { name: 'Reasoning effort' });
    expect(picker).toHaveTextContent('Auto (high)');
    expect(screen.getByText(/The default is temporarily unavailable/)).toBeVisible();
    openOptions(picker);
    expect(optionLabels()).toEqual(['Auto (high)', 'low']);
    chooseOption('Reasoning effort', 'low');
    expect(screen.queryByText(/The default is temporarily unavailable/)).toBeNull();
  });

  it('shows the strict default, preserves order and sends Off after changing API', async () => {
    fetchWithAuth.mockImplementation(async (_base: string, path: string) =>
      path === '/internal/playground/models'
        ? {
            ok: true,
            json: async () => ({
              models: [
                {
                  id: 'glm-4.6',
                  name: 'GLM 4.6',
                  provider: 'zai',
                  providers: [],
                  reasoning_efforts: ['none', 'high', 'low', 'max'],
                  default_effort: 'high',
                },
              ],
            }),
          }
        : sseResponse([
            'event: content_block_delta\ndata: {"type":"content_block_delta","delta":{"type":"text_delta","text":"fast reply"}}\n\n',
          ]),
    );
    render(<PlaygroundPage />);
    const picker = await screen.findByRole('combobox', { name: 'Reasoning effort' });
    expect(picker).toHaveTextContent('Auto (high)');
    openOptions(picker);
    expect(optionLabels()).toEqual(['Auto (high)', 'Off', 'high', 'low', 'max']);
    chooseOption('Reasoning effort', 'Off');
    chooseOption('API', 'Anthropic Messages');
    await sendPrompt('hi');
    await screen.findByText('fast reply');
    const call = fetchWithAuth.mock.calls.find(
      ([, path]) => path === '/internal/playground/messages',
    );
    const body = JSON.parse((call?.[2] as { body: string }).body);
    expect(body.thinking).toEqual({ type: 'disabled' });
    expect(body).not.toHaveProperty('output_config');
  });

  it("offers the model's reasoning efforts and sends the chosen level", async () => {
    fetchWithAuth.mockImplementation(async (_base: string, path: string) =>
      path === '/internal/playground/models'
        ? {
            ok: true,
            json: async () => ({
              models: [
                {
                  id: 'glm-4.6',
                  name: 'GLM 4.6',
                  provider: 'zai',
                  providers: [],
                  reasoning_efforts: ['low', 'high'],
                },
              ],
            }),
          }
        : sseResponse([routeFrame(), contentFrame('effort reply')]),
    );
    render(<PlaygroundPage />);
    await screen.findByRole('button', { name: 'Model: GLM 4.6' });
    chooseOption('Reasoning effort', 'high');
    await sendPrompt('think hard');
    await screen.findByText('effort reply');

    const call = fetchWithAuth.mock.calls.find(([, path]) => path === '/internal/playground/chat');
    const body = JSON.parse((call?.[2] as { body: string }).body);
    expect(body.reasoning_effort).toBe('high');
  });

  it('shows Python first, then the cURL form of the selected API', async () => {
    mockStream([]);
    render(<PlaygroundPage />);
    await screen.findByRole('button', { name: 'Model: GLM 4.6' });
    chooseOption('API', 'Anthropic Messages');
    fireEvent.click(screen.getByRole('button', { name: 'View code' }));

    const dialog = await screen.findByRole('dialog', { name: 'API request code' });
    const python = within(dialog).getByRole('tab', { name: 'Python' });
    const curl = within(dialog).getByRole('tab', { name: 'cURL' });
    expect(python).toHaveAttribute('aria-selected', 'true');
    expect(curl).toHaveAttribute('aria-selected', 'false');
    expect(dialog).toHaveTextContent('from anthropic import Anthropic');
    expect(dialog).toHaveTextContent('client.messages.create(');

    fireEvent.click(curl);
    expect(curl).toHaveAttribute('aria-selected', 'true');
    expect(dialog).toHaveTextContent('/v1/messages');
    // The deployment's own key variable, the one its home page tells people to export.
    expect(dialog).toHaveTextContent('x-api-key: $FREEINFERENCE_API_KEY');
    expect(dialog).toHaveTextContent('Start with export FREEINFERENCE_API_KEY=... from API Keys.');
    expect(dialog).toHaveTextContent('anthropic-version: 2023-06-01');
    expect(within(dialog).getByRole('button', { name: 'Copy' })).toBeInTheDocument();

    fireEvent.keyDown(document, { key: 'Escape' });
    await waitFor(() =>
      expect(screen.queryByRole('dialog', { name: 'API request code' })).not.toBeInTheDocument(),
    );
  });

  /** The messages in the open dialog's cURL body, whichever API it is for. */
  function codeMessages(): unknown {
    const dialog = screen.getByRole('dialog', { name: 'API request code' });
    fireEvent.click(within(dialog).getByRole('tab', { name: 'cURL' }));
    const code = within(dialog).getByRole('tabpanel').textContent ?? '';
    const body = JSON.parse(code.slice(code.indexOf("-d '") + 4, code.lastIndexOf("'")));
    return body.messages ?? body.input;
  }

  it.each([
    ['Chat Completions', contentFrame('the reply')],
    ['Responses', frame({ type: 'response.output_text.delta', delta: 'the reply' })],
    [
      'Anthropic Messages',
      frame({
        type: 'content_block_delta',
        index: 0,
        delta: { type: 'text_delta', text: 'the reply' },
      }),
    ],
  ])('shows the %s request that was sent, without its reply', async (api, reply) => {
    const stream = controlledStream();
    mockChats(stream.response);
    render(<PlaygroundPage />);
    await screen.findByRole('button', { name: 'Model: GLM 4.6' });
    if (api !== 'Chat Completions') chooseOption('API', api);
    await sendPrompt('hello');
    stream.push(reply);
    await screen.findByText('the reply');
    fireEvent.click(screen.getByRole('button', { name: 'View code' }));

    // Still streaming, then finished: the same request either way.
    expect(codeMessages()).toEqual([{ role: 'user', content: 'hello' }]);
    stream.end();
    await screen.findByRole('button', { name: 'Send' });
    expect(codeMessages()).toEqual([{ role: 'user', content: 'hello' }]);
  });

  it('shows the request that failed, and adds a typed message after the reply', async () => {
    mockChats(errorResponse('upstream down'), sseResponse([contentFrame('the reply')]));
    render(<PlaygroundPage />);
    await sendPrompt('hello');
    await screen.findByText(/upstream down/);
    fireEvent.click(screen.getByRole('button', { name: 'View code' }));
    expect(screen.getByRole('dialog', { name: 'API request code' })).toHaveTextContent(
      'The same request against the public API',
    );
    expect(codeMessages()).toEqual([{ role: 'user', content: 'hello' }]);

    await sendPrompt('again');
    await screen.findByText('the reply');
    fireEvent.change(screen.getByPlaceholderText(/Type a message/), { target: { value: 'next' } });
    expect(codeMessages()).toEqual([
      { role: 'user', content: 'again' },
      { role: 'assistant', content: 'the reply' },
      { role: 'user', content: 'next' },
    ]);
  });

  it('highlights the generated code and switches tabs with arrow keys', async () => {
    mockStream([]);
    render(<PlaygroundPage />);
    await screen.findByRole('button', { name: 'Model: GLM 4.6' });
    fireEvent.click(screen.getByRole('button', { name: 'View code' }));

    const dialog = await screen.findByRole('dialog', { name: 'API request code' });
    expect(dialog.querySelector('.token.keyword')).not.toBeNull();
    expect(dialog.querySelector('.token.string')).not.toBeNull();

    const python = within(dialog).getByRole('tab', { name: 'Python' });
    python.focus();
    fireEvent.keyDown(within(dialog).getByRole('tablist'), { key: 'ArrowRight' });
    expect(within(dialog).getByRole('tab', { name: 'cURL' })).toHaveAttribute(
      'aria-selected',
      'true',
    );
    expect(within(dialog).getByRole('tab', { name: 'cURL' })).toHaveFocus();
  });

  describe('comparing models', () => {
    const NAMES: Record<string, string> = {
      a: 'Model A',
      b: 'Model B',
      c: 'Model C',
      d: 'Model D',
    };

    /** Each model's chat replies, in the order it is asked. */
    function mockModels(replies: Record<string, unknown[]>): void {
      fetchWithAuth.mockImplementation(
        async (_base: string, path: string, init?: { body: string }) => {
          if (path === '/internal/playground/models') {
            return {
              ok: true,
              json: async () => ({
                models: Object.entries(NAMES).map(([id, name]) => ({
                  id,
                  name,
                  provider: 'zai',
                  providers: [],
                })),
              }),
            };
          }
          return replies[JSON.parse(init!.body).model].shift();
        },
      );
    }

    function requests(): { model: string; messages: unknown[]; temperature: number }[] {
      return fetchWithAuth.mock.calls
        .filter(([, path]) => path === '/internal/playground/chat')
        .map(([, , init]) => JSON.parse((init as { body: string }).body));
    }

    function reply(content: string, usage: Record<string, unknown> = {}) {
      return sseResponse([
        contentFrame(content),
        frame({ choices: [{ delta: {}, finish_reason: 'stop' }], usage }),
        'data: [DONE]\n\n',
      ]);
    }

    const column = (name: string) => screen.getByRole('region', { name });

    async function openComparison(): Promise<void> {
      render(<PlaygroundPage />);
      await screen.findByRole('button', { name: 'Model: Model A' });
      fireEvent.click(screen.getByRole('button', { name: 'Compare' }));
    }

    it('sends one message to every column, and shows what each answer took', async () => {
      const a = controlledStream();
      const b = controlledStream();
      mockModels({ a: [a.response], b: [b.response] });
      await openComparison();
      expect(screen.getByText('Sends 2 requests, each charged on its own')).toBeInTheDocument();
      await sendPrompt('which is better?');

      expect(requests().map(({ model }) => model)).toEqual(['a', 'b']);
      expect(requests().map(({ messages }) => messages)).toEqual([
        [{ role: 'user', content: 'which is better?' }],
        [{ role: 'user', content: 'which is better?' }],
      ]);

      // Both stream at once, each into its own column.
      await act(async () => b.push(contentFrame('from B')));
      await act(async () => a.push(contentFrame('from A')));
      expect(await within(column('Column 1: Model A')).findByText('from A')).toBeInTheDocument();
      expect(within(column('Column 2: Model B')).getByText('from B')).toBeInTheDocument();
      expect(screen.getByRole('button', { name: 'Sending...' })).toBeDisabled();

      const usage = { prompt_tokens: 12, completion_tokens: 30 };
      await act(async () => {
        a.push(frame({ choices: [], usage: { ...usage, cost_usd: 0.002 } }));
        a.end();
        b.push(frame({ choices: [], usage: { ...usage, cost_usd: 0.003 } }));
        b.end();
      });
      expect(
        await within(column('Column 1: Model A')).findByText(
          /ms to first token .*12 tokens in · 30 tokens out · \$0\.0020/,
        ),
      ).toBeInTheDocument();
      expect(screen.getByText(/last round \$0\.0050/)).toBeInTheDocument();
    });

    it('draws only the streaming reply again while one column streams', async () => {
      const stream = controlledStream();
      mockModels({
        a: [reply('first A'), stream.response],
        b: [reply('first B'), reply('done B')],
      });
      await openComparison();
      await sendPrompt('one');
      await screen.findByText('first A');
      await waitFor(() => expect(screen.queryByText('Sending...')).toBeNull());
      await sendPrompt('two');
      await screen.findByText('done B');
      await act(async () => stream.push(contentFrame('partial')));
      await screen.findByText('partial');

      vi.mocked(decodeRate).mockClear();
      await act(async () => stream.push(contentFrame(' answer')));
      await screen.findByText('partial answer');

      const drawn = vi.mocked(decodeRate).mock.calls.map(([message]) => message.content);
      expect(new Set(drawn)).toEqual(new Set(['partial answer']));
      await act(async () => stream.end());
    });

    it('leaves the other columns alone when one fails, and retries only that one', async () => {
      mockModels({ a: [errorResponse('model down'), reply('back up')], b: [reply('fine')] });
      await openComparison();
      await sendPrompt();

      const first = column('Column 1: Model A');
      const second = column('Column 2: Model B');
      expect(await within(first).findByText('Error: model down')).toBeInTheDocument();
      expect(await within(second).findByText('fine')).toBeInTheDocument();
      expect(within(second).queryByRole('button', { name: 'Retry' })).toBeNull();

      fireEvent.click(await within(first).findByRole('button', { name: 'Retry' }));
      expect(await within(first).findByText('back up')).toBeInTheDocument();
      expect(within(first).queryByText('Error: model down')).toBeNull();
      expect(requests().map(({ model }) => model)).toEqual(['a', 'b', 'a']);
    });

    it('stops one column, or all of them', async () => {
      const streams = { a: controlledStream(), b: controlledStream() };
      mockModels({ a: [streams.a.response], b: [streams.b.response] });
      await openComparison();
      await sendPrompt();
      const signals = fetchWithAuth.mock.calls
        .filter(([, path]) => path === '/internal/playground/chat')
        .map(([, , init]) => (init as { signal: AbortSignal }).signal);

      const first = column('Column 1: Model A');
      await act(async () => streams.a.push(contentFrame('half of A')));
      await within(first).findByText('half of A');
      fireEvent.click(within(first).getByRole('button', { name: 'Stop this one' }));
      expect(signals.map((signal) => signal.aborted)).toEqual([true, false]);
      await act(async () => streams.a.failRead());
      expect(
        await within(first).findByText('Stopped. The partial reply is kept as context.'),
      ).toBeInTheDocument();

      fireEvent.click(screen.getByRole('button', { name: 'Stop all' }));
      expect(signals.map((signal) => signal.aborted)).toEqual([true, true]);
      await act(async () => streams.b.failRead());
      await waitFor(() => expect(screen.queryByRole('button', { name: 'Stop all' })).toBeNull());
    });

    it('carries one column on as a chat with only its own history', async () => {
      mockModels({ a: [reply('from A')], b: [reply('from B'), reply('more from B')] });
      await openComparison();
      await sendPrompt('first');
      await screen.findByText('from A');
      fireEvent.click(
        await within(column('Column 2: Model B')).findByRole('button', {
          name: 'Continue with this one',
        }),
      );

      expect(screen.queryByRole('region', { name: /^Column/ })).toBeNull();
      expect(screen.getByText('from B')).toBeInTheDocument();
      expect(screen.queryByText('from A')).toBeNull();
      await sendPrompt('second');
      await screen.findByText('more from B');
      expect(requests()).toHaveLength(3);
      expect(requests()[2]).toMatchObject({
        model: 'b',
        messages: [
          { role: 'user', content: 'first' },
          { role: 'assistant', content: 'from B' },
          { role: 'user', content: 'second' },
        ],
      });

      // The comparison is still in History, as one entry.
      openHistory();
      fireEvent.click(screen.getByRole('button', { name: 'first Comparison · a, b' }));
      expect(within(column('Column 1: Model A')).getByText('from A')).toBeInTheDocument();
    });

    it('starts a column refused by the concurrency cap when another one ends', async () => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      try {
        const a = controlledStream();
        mockModels({
          a: [a.response],
          b: [errorResponse('Too many concurrent requests (limit: 1).', 429), reply('from B')],
        });
        await openComparison();
        await sendPrompt();
        const second = column('Column 2: Model B');
        expect(await within(second).findByText(/at its limit of requests at once/)).toBeVisible();

        await act(() => vi.advanceTimersByTimeAsync(3000));
        expect(requests()).toHaveLength(2);

        await act(async () => a.end());
        await act(() => vi.advanceTimersByTimeAsync(1000));
        expect(await within(second).findByText('from B')).toBeInTheDocument();
        expect(within(second).queryByText(/^Error/)).toBeNull();
      } finally {
        vi.useRealTimers();
      }
    });

    it('starts a waiting column when another one fails before it answers', async () => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      try {
        let fail: (response: unknown) => void = () => {};
        const failing = new Promise((resolve) => {
          fail = resolve;
        });
        const refused = errorResponse('Too many concurrent requests (limit: 2).', 429);
        const b = controlledStream();
        mockModels({ a: [failing], b: [b.response], c: [refused, reply('from C')] });
        await openComparison();
        fireEvent.click(screen.getByRole('button', { name: 'Add model' }));
        await sendPrompt();
        const third = column('Column 3: Model C');
        expect(await within(third).findByText(/at its limit of requests at once/)).toBeVisible();

        // B still runs: only A's failure can have made room.
        await act(async () => fail(errorResponse('model down')));
        await act(() => vi.advanceTimersByTimeAsync(2000));
        expect(await within(third).findByText('from C')).toBeInTheDocument();
      } finally {
        vi.useRealTimers();
      }
    });

    it('fails a column at once when the quota is spent', async () => {
      mockModels({ a: [reply('from A')], b: [errorResponse('Daily quota exhausted.', 429)] });
      await openComparison();
      await sendPrompt();
      expect(await screen.findByText('Error: Daily quota exhausted.')).toBeInTheDocument();
      expect(requests()).toHaveLength(2);
    });

    it('keeps settings per column', async () => {
      mockModels({ a: [reply('from A')], b: [reply('from B')] });
      await openComparison();
      fireEvent.click(
        within(column('Column 2: Model B')).getByRole('button', { name: 'Settings' }),
      );
      expect(screen.getByText('For column 2 only.')).toBeInTheDocument();
      // Text only: a comparison offers no tools.
      expect(screen.queryByText('Tools (MCP)')).toBeNull();
      fireEvent.change(screen.getByLabelText('Temperature'), { target: { value: '0.1' } });
      await sendPrompt();
      await screen.findByText('from B');
      expect(requests().map(({ temperature }) => temperature)).toEqual([0.7, 0.1]);
    });

    it('adds a model to an answered comparison, up to four, and removes one with Undo', async () => {
      mockModels({ a: [reply('from A')], b: [reply('from B')], c: [reply('from C')] });
      await openComparison();
      expect(screen.queryByRole('button', { name: 'Remove column' })).toBeNull();
      await sendPrompt('question');
      await screen.findByText('from A');

      // The new column holds the question, and asks it only when told to.
      const add = screen.getByRole('button', { name: 'Add model' });
      await waitFor(() => expect(add).toBeEnabled());
      fireEvent.click(add);
      expect(requests()).toHaveLength(2);
      const third = column('Column 3: Model C');
      fireEvent.click(within(third).getByRole('button', { name: 'Ask this model' }));
      expect(await within(third).findByText('from C')).toBeInTheDocument();
      expect(requests()[2].messages).toEqual([{ role: 'user', content: 'question' }]);

      await waitFor(() => expect(add).toBeEnabled());
      fireEvent.click(add);
      expect(column('Column 4: Model D')).toBeInTheDocument();
      expect(add).toBeDisabled();

      fireEvent.click(
        within(column('Column 1: Model A')).getByRole('button', { name: 'Remove column' }),
      );
      expect(screen.getAllByRole('region', { name: /^Column/ })).toHaveLength(3);
      // Undo puts it back in its place, and leaves what was typed since.
      fireEvent.change(screen.getByLabelText('Message'), { target: { value: 'draft' } });
      fireEvent.click(screen.getByRole('button', { name: 'New chat' }));
      fireEvent.click(screen.getByRole('button', { name: 'Undo' }));
      expect(within(column('Column 1: Model A')).getByText('from A')).toBeInTheDocument();
      expect(column('Column 4: Model D')).toBeInTheDocument();
      expect(screen.getByLabelText('Message')).toHaveValue('draft');
    });

    it('shows one column at a time on a narrow window, picked by its tab', async () => {
      mockModels({});
      await openComparison();
      const tabs = screen.getAllByRole('tab');
      expect(tabs.map((tab) => tab.textContent)).toEqual(['Model A', 'Model B']);
      expect(column('Column 1: Model A')).toHaveClass('flex');
      expect(column('Column 2: Model B')).toHaveClass('hidden', 'lg:flex');

      fireEvent.keyDown(tabs[0], { key: 'ArrowRight' });
      expect(tabs[1]).toHaveAttribute('aria-selected', 'true');
      expect(tabs[1]).toHaveFocus();
      expect(column('Column 1: Model A')).toHaveClass('hidden', 'lg:flex');
      expect(column('Column 2: Model B')).toHaveClass('flex');
    });

    it('copies the comparison as a table', async () => {
      const writeText = vi.fn().mockResolvedValue(undefined);
      vi.stubGlobal('isSecureContext', true);
      vi.stubGlobal('navigator', { ...navigator, clipboard: { writeText } });
      try {
        mockModels({
          a: [reply('from A', { prompt_tokens: 5, completion_tokens: 9, cost_usd: 0.5 })],
          b: [reply('from B')],
        });
        await openComparison();
        await sendPrompt('q');
        const copy = screen.getByRole('button', { name: 'Copy as table' });
        await waitFor(() => expect(copy).toBeEnabled());
        fireEvent.click(copy);
        expect(await screen.findByRole('button', { name: 'Copied' })).toBeInTheDocument();
        const lines = writeText.mock.calls[0][0].split('\n');
        expect(lines[2]).toMatch(/^\| q \| Model A \| from A \| .*\| 5 \| 9 \| \$0\.50 \|$/);
        expect(lines[3]).toMatch(/^\| q \| Model B \| from B \| .*\| — \|$/);
      } finally {
        vi.unstubAllGlobals();
      }
    });
  });
});
