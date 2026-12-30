import '@testing-library/jest-dom/vitest';
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from 'vitest';

type StreamOptions = {
  onToken: (delta: string) => void;
  onSources: (sources: unknown[]) => void;
  signal: AbortSignal;
  visitor?: boolean;
};

const stream = vi.hoisted(() => ({
  options: null as StreamOptions | null,
  finish: () => undefined as void,
}));
const drawn = vi.hoisted(() => ({ texts: [] as string[] }));

const session = vi.hoisted(() => ({ loading: false, isAuthenticated: true }));
const features = vi.hoisted(() => ({ rag: true, ragPublic: false }));

vi.mock('@/components/providers', () => ({ useAuth: () => ({ state: session }) }));
// The page behind sign-in, as the real one shows it: nothing to a visitor.
vi.mock('@/components/features/auth/ProtectedRoute', () => ({
  ProtectedRoute: ({ children }: { children: React.ReactNode }) =>
    session.isAuthenticated ? <>{children}</> : <div>sign-in</div>,
}));
vi.mock('@/components/providers/SiteConfigProvider', () => ({
  useBranding: () => ({ appName: 'Console', docsUrl: '' }),
  useSiteConfig: () => ({ features }),
}));
vi.mock('@/lib/api/chat', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/api/chat')>()),
  streamRagChat: (options: StreamOptions) =>
    new Promise<void>((resolve) => {
      stream.options = options;
      stream.finish = resolve;
    }),
}));
// Each time the reply's Markdown is drawn, and with what.
vi.mock('@/components/ui/Markdown', () => ({
  Markdown: ({ text }: { text: string }) => {
    drawn.texts.push(text);
    return <div data-testid="reply">{text}</div>;
  },
}));

import { MAX_TURN_CHARS } from '@/lib/api/chat';
import ChatPage from './page';

let frames: FrameRequestCallback[];

function nextFrame() {
  act(() => {
    for (const callback of frames.splice(0)) callback(performance.now());
  });
}

async function ask(question: string) {
  render(<ChatPage />);
  fireEvent.change(screen.getByRole('textbox'), { target: { value: question } });
  await act(async () => {
    fireEvent.click(screen.getByRole('button', { name: 'Send' }));
  });
}

beforeEach(() => {
  Object.assign(session, { loading: false, isAuthenticated: true });
  Object.assign(features, { rag: true, ragPublic: false });
  frames = [];
  drawn.texts = [];
  stream.options = null;
  vi.stubGlobal('requestAnimationFrame', (callback: FrameRequestCallback) => frames.push(callback));
  vi.stubGlobal('cancelAnimationFrame', (handle: number) => {
    frames[handle - 1] = () => undefined;
  });
  Element.prototype.scrollTo = vi.fn();
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe('the docs assistant', () => {
  it('asks as a visitor when signed out, where the deployment lets visitors ask', async () => {
    session.isAuthenticated = false;
    features.ragPublic = true;
    await ask('How do I get a key?');
    expect(stream.options?.visitor).toBe(true);
    expect(screen.getByRole('link', { name: 'Sign in' })).toHaveAttribute('href', '/login');
  });

  it('asks as the account when signed in, though visitors may ask too', async () => {
    features.ragPublic = true;
    await ask('How do I get a key?');
    expect(stream.options?.visitor).toBe(false);
    expect(screen.queryByRole('link', { name: 'Sign in' })).not.toBeInTheDocument();
  });

  it.each([
    ['visitors may not ask', { rag: true, ragPublic: false }, false],
    ['the assistant is off', { rag: false, ragPublic: true }, false],
    ['the session is still loading', { rag: true, ragPublic: true }, true],
  ])('leaves a signed-out page to the sign-in guard while %s', (_when, flags, loading) => {
    Object.assign(session, { isAuthenticated: false, loading });
    Object.assign(features, flags);
    render(<ChatPage />);
    expect(screen.getByText('sign-in')).toBeInTheDocument();
    expect(screen.queryByRole('textbox')).not.toBeInTheDocument();
  });

  it('limits the question to the maximum turn length before sending', () => {
    render(<ChatPage />);
    expect(screen.getByRole('textbox')).toHaveAttribute('maxlength', String(MAX_TURN_CHARS));
  });

  // Drawing on every token parsed the whole reply again for each one.
  it('draws the streaming reply once per frame, with every token that arrived in it', async () => {
    await ask('How do I get a key?');

    act(() => {
      for (const token of ['Open ', 'the ', 'dashboard']) stream.options?.onToken(token);
    });
    expect(drawn.texts).toEqual([]);

    nextFrame();
    expect(drawn.texts).toEqual(['Open the dashboard']);

    act(() => stream.options?.onToken('.'));
    nextFrame();
    expect(drawn.texts).toEqual(['Open the dashboard', 'Open the dashboard.']);
  });

  it('draws the tokens of the last frame when the stream ends before it', async () => {
    await ask('How do I get a key?');

    act(() => stream.options?.onToken('Done'));
    await act(async () => stream.finish());

    expect(screen.getByTestId('reply')).toHaveTextContent('Done');
    // The frame that was pending draws nothing more.
    nextFrame();
    expect(drawn.texts.at(-1)).toBe('Done');
  });

  // Each draw parses the whole reply again, so one a frame grew quadratic.
  it('draws a long reply less often than once per frame, and whole at the end', async () => {
    let now = 1_000;
    const clock = vi.spyOn(performance, 'now').mockImplementation(() => now);
    onTestFinished(() => clock.mockRestore());
    await ask('How do I get a key?');
    const long = 'a'.repeat(10_000);
    act(() => stream.options?.onToken(long));
    nextFrame();
    expect(drawn.texts).toEqual([long]);

    act(() => stream.options?.onToken('b'));
    now += 16;
    nextFrame();
    expect(drawn.texts).toHaveLength(1);
    now += 150;
    nextFrame();
    expect(drawn.texts.at(-1)).toBe(`${long}b`);

    act(() => stream.options?.onToken('c'));
    now += 16;
    nextFrame();
    await act(async () => stream.finish());
    expect(drawn.texts.at(-1)).toBe(`${long}bc`);
  });

  it.each([
    ['isComposing', { isComposing: true }],
    ['key code 229, as Safari does', { keyCode: 229 }],
  ])('does not send on the Enter that accepts an input candidate (%s)', async (_how, init) => {
    render(<ChatPage />);
    const box = screen.getByRole('textbox');
    fireEvent.change(box, { target: { value: '怎么获取' } });

    await act(async () => {
      fireEvent.keyDown(box, { key: 'Enter', ...init });
    });
    expect(stream.options).toBeNull();
    expect(box).toHaveValue('怎么获取');

    await act(async () => {
      fireEvent.keyDown(box, { key: 'Enter' });
    });
    expect(stream.options).not.toBeNull();
  });

  it('stops following the answer once the reader scrolls up, until the next question', async () => {
    await ask('How do I get a key?');
    act(() => stream.options?.onToken('Open the dashboard'));
    nextFrame();

    const scrollTo = vi.mocked(Element.prototype.scrollTo);
    const pane = screen.getByTestId('reply').closest('.overflow-y-auto') as HTMLElement;
    const place = (top: number) => {
      Object.defineProperty(pane, 'scrollHeight', { value: 2000, configurable: true });
      Object.defineProperty(pane, 'clientHeight', { value: 500, configurable: true });
      Object.defineProperty(pane, 'scrollTop', { value: top, configurable: true });
      fireEvent.scroll(pane);
    };
    place(1500);
    scrollTo.mockClear();
    act(() => stream.options?.onToken('.'));
    nextFrame();
    expect(scrollTo).toHaveBeenCalledWith({ top: 2000, behavior: 'smooth' });

    place(300);
    scrollTo.mockClear();
    act(() => stream.options?.onToken(' Then choose API keys.'));
    nextFrame();
    expect(screen.getByTestId('reply')).toHaveTextContent('Then choose API keys.');
    await act(async () => stream.finish());
    expect(scrollTo).not.toHaveBeenCalled();

    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'And then?' } });
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Send' }));
    });
    expect(scrollTo).toHaveBeenCalled();
  });
});
