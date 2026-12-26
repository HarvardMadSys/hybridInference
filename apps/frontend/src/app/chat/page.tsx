'use client';

import { useCallback, useEffect, useRef, useState } from 'react';
import Link from 'next/link';
import { useAuth } from '@/components/providers';
import { ProtectedRoute } from '@/components/features/auth/ProtectedRoute';
import { Button } from '@/components/ui/Button';
import { Markdown } from '@/components/ui/Markdown';
import { MAX_TURN_CHARS, streamRagChat, type RagSource } from '@/lib/api/chat';
import { APIError } from '@/lib/utils/errors';
import { useBranding, useSiteConfig } from '@/components/providers/SiteConfigProvider';
import { useT } from '@/components/providers/useT';
import { drawInterval } from '@/lib/utils/drawInterval';
import { fill } from '@/lib/utils/interpolate';

/** How close to the bottom (px) still counts as following the answer. */
const FOLLOW_THRESHOLD = 48;

interface UiMessage {
  role: 'user' | 'assistant';
  content: string;
  sources?: RagSource[];
  streaming?: boolean;
}

function docUrl(source: string, docsUrl: string): string {
  // The public docs are a Sphinx site; a page named `quickstart.md` builds to
  // `quickstart.html`. Best-effort deep link — falls back to a readable label.
  const docsBase = docsUrl.replace(/\/+$/, '');
  const docPath = source.replace(/^\/+/, '').replace(/\.md$/, '.html');
  return `${docsBase}/${docPath}`;
}

function updateLast(messages: UiMessage[], patch: Partial<UiMessage>): UiMessage[] {
  if (messages.length === 0) return messages;
  const next = messages.slice();
  next[next.length - 1] = { ...next[next.length - 1], ...patch };
  return next;
}

function SourceChips({ sources, docsUrl }: { sources: RagSource[]; docsUrl: string }) {
  const t = useT();
  if (!sources.length) return null;
  return (
    <div className="mt-3 flex flex-wrap gap-2 border-t border-gray-100 pt-3">
      <span className="text-xs font-medium text-gray-500">
        {t('chat.sources_label', 'Sources')}
      </span>
      {sources.map((s) => (
        <a
          key={s.id}
          href={docUrl(s.source, docsUrl)}
          target="_blank"
          rel="noopener noreferrer"
          title={s.title}
          className="max-w-full truncate rounded-full bg-gray-100 px-2.5 py-1 text-xs text-gray-600 transition-colors hover:bg-crimson/10 hover:text-crimson"
        >
          [{s.n}] {s.title}
        </a>
      ))}
    </div>
  );
}

function ChatView({ visitor = false }: { visitor?: boolean }) {
  const t = useT();
  const runtimeBranding = useBranding();
  const exampleQuestions = [
    t('chat.example_1', 'How do I get an API key?'),
    t('chat.example_2', 'Which models can I use for coding?'),
    fill(t('chat.example_3', 'How do I set up Cursor with {app_name}?'), {
      app_name: runtimeBranding.appName,
    }),
    t('chat.example_4', 'What request headers does the API accept?'),
  ];
  const [messages, setMessages] = useState<UiMessage[]>([]);
  const [input, setInput] = useState('');
  const [isStreaming, setIsStreaming] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const abortRef = useRef<AbortController | null>(null);
  const scrollRef = useRef<HTMLDivElement | null>(null);
  const followRef = useRef(true);
  const lastScrollTopRef = useRef(0);

  useEffect(() => {
    if (!followRef.current) return;
    scrollRef.current?.scrollTo({ top: scrollRef.current.scrollHeight, behavior: 'smooth' });
  }, [messages]);

  const onScroll = useCallback(() => {
    const el = scrollRef.current;
    if (!el) return;
    const atBottom = el.scrollHeight - el.scrollTop - el.clientHeight < FOLLOW_THRESHOLD;
    // Only an upward move detaches: growing content and smooth scrolls never do.
    if (atBottom) followRef.current = true;
    else if (el.scrollTop < lastScrollTopRef.current) followRef.current = false;
    lastScrollTopRef.current = el.scrollTop;
  }, []);

  useEffect(() => () => abortRef.current?.abort(), []);

  const send = useCallback(
    async (text: string) => {
      const question = text.trim();
      if (!question || isStreaming) return;
      setError(null);
      setInput('');

      const history = messages
        .filter((m) => !m.streaming)
        .map((m) => ({ role: m.role, content: m.content }));

      // A new question is shown even to a reader who had scrolled up.
      followRef.current = true;
      setMessages((prev) => [
        ...prev,
        { role: 'user', content: question },
        { role: 'assistant', content: '', streaming: true },
      ]);
      setIsStreaming(true);

      const controller = new AbortController();
      abortRef.current = controller;
      let acc = '';
      // The reply is drawn once per animation frame, with every token that
      // arrived in it, rather than once per token, and a long one less often.
      let frame: number | null = null;
      let drawnAt = 0;
      const draw = () => {
        const now = performance.now();
        if (now - drawnAt < drawInterval(acc.length)) {
          frame = requestAnimationFrame(draw);
          return;
        }
        frame = null;
        drawnAt = now;
        const content = acc;
        setMessages((prev) => updateLast(prev, { content }));
      };

      try {
        await streamRagChat({
          messages: [...history, { role: 'user', content: question }],
          visitor,
          signal: controller.signal,
          onSources: (sources) => setMessages((prev) => updateLast(prev, { sources })),
          onToken: (delta) => {
            acc += delta;
            if (frame === null) frame = requestAnimationFrame(draw);
          },
        });
      } catch (err) {
        if (!(err instanceof DOMException && err.name === 'AbortError')) {
          const message =
            err instanceof APIError
              ? err.message || t('chat.error_generic', 'Something went wrong. Please try again.')
              : t('chat.error_generic', 'Something went wrong. Please try again.');
          setError(message);
          if (!acc) {
            setMessages((prev) => prev.slice(0, -1)); // drop empty assistant bubble
          }
        }
      } finally {
        // Whatever arrived since the last frame, with the end of the stream.
        if (frame !== null) cancelAnimationFrame(frame);
        const content = acc;
        setMessages((prev) =>
          updateLast(prev, content ? { content, streaming: false } : { streaming: false }),
        );
        setIsStreaming(false);
        abortRef.current = null;
      }
    },
    [isStreaming, messages, t, visitor],
  );

  const stop = useCallback(() => abortRef.current?.abort(), []);

  const isEmpty = messages.length === 0;

  return (
    <div className="flex h-[calc(100vh-14rem)] min-h-[28rem] flex-col">
      <div className="mb-4">
        <h1 className="text-2xl font-bold tracking-tight">{t('chat.title', 'Docs Assistant')}</h1>
        <p className="mt-1 text-sm text-gray-500">
          {fill(t('chat.subtitle_lead', 'Ask anything about {app_name}.'), {
            app_name: runtimeBranding.appName,
          })}{' '}
          {t('chat.subtitle_grounded', 'Answers are grounded in the')}{' '}
          {runtimeBranding.docsUrl ? (
            <a
              href={runtimeBranding.docsUrl}
              target="_blank"
              rel="noopener noreferrer"
              className="text-crimson hover:underline"
            >
              {t('chat.official_docs', 'official documentation')}
            </a>
          ) : (
            t('chat.official_docs', 'official documentation')
          )}
          .
        </p>
        {visitor && (
          // Also what a session that ended on this page leaves its user with.
          <p className="mt-1 text-sm text-gray-500">
            {t(
              'chat.visitor_note',
              'You are not signed in, so you can ask one question every few seconds.',
            )}{' '}
            <Link href="/login" prefetch={false} className="text-crimson hover:underline">
              {t('chat.visitor_sign_in', 'Sign in')}
            </Link>
          </p>
        )}
      </div>

      <div
        ref={scrollRef}
        onScroll={onScroll}
        className="flex-1 space-y-4 overflow-y-auto rounded-xl border border-gray-200 bg-gray-50/50 p-4"
      >
        {isEmpty ? (
          <div className="flex h-full flex-col items-center justify-center gap-4 text-center">
            <p className="text-sm text-gray-500">
              {t('chat.empty_hint', 'Try one of these to get started:')}
            </p>
            <div className="flex max-w-md flex-wrap justify-center gap-2">
              {exampleQuestions.map((q) => (
                <button
                  key={q}
                  type="button"
                  onClick={() => send(q)}
                  className="rounded-full border border-gray-200 bg-white px-3 py-1.5 text-sm text-gray-700 transition-colors hover:border-crimson hover:text-crimson"
                >
                  {q}
                </button>
              ))}
            </div>
          </div>
        ) : (
          messages.map((m, i) => (
            <div key={i} className={m.role === 'user' ? 'flex justify-end' : 'flex justify-start'}>
              <div
                className={
                  m.role === 'user'
                    ? 'max-w-[85%] rounded-2xl rounded-br-sm bg-black px-4 py-2.5 text-sm text-white'
                    : 'max-w-[85%] rounded-2xl rounded-bl-sm bg-white px-4 py-3 text-sm text-gray-800 shadow-sm ring-1 ring-gray-200/70'
                }
              >
                {m.role === 'user' ? (
                  <div className="whitespace-pre-wrap break-words">{m.content}</div>
                ) : m.content ? (
                  <Markdown text={m.content} />
                ) : m.streaming ? (
                  <span className="text-gray-500">{t('chat.thinking', 'Thinking…')}</span>
                ) : null}
                {m.role === 'assistant' && m.sources && (
                  <SourceChips sources={m.sources} docsUrl={runtimeBranding.docsUrl} />
                )}
              </div>
            </div>
          ))
        )}
      </div>

      {error && (
        <p className="mt-2 text-sm text-red-600" role="alert">
          {error}
        </p>
      )}

      <form
        className="mt-4 flex items-end gap-2"
        onSubmit={(e) => {
          e.preventDefault();
          send(input);
        }}
      >
        <textarea
          value={input}
          // The server refuses a longer question.
          maxLength={MAX_TURN_CHARS}
          onChange={(e) => setInput(e.target.value)}
          onKeyDown={(e) => {
            // Enter that accepts an input method's candidate. Safari ends the
            // composition first and marks the key with 229 instead.
            if (e.nativeEvent.isComposing || e.keyCode === 229) return;
            if (e.key === 'Enter' && !e.shiftKey) {
              e.preventDefault();
              send(input);
            }
          }}
          placeholder={fill(t('chat.input_placeholder', 'Ask a question about {app_name}…'), {
            app_name: runtimeBranding.appName,
          })}
          rows={1}
          className="max-h-40 min-h-[2.75rem] flex-1 resize-none rounded-lg border border-gray-300 px-3 py-2.5 text-sm focus:border-black focus:outline-none focus:ring-1 focus:ring-black"
        />
        {isStreaming ? (
          <Button type="button" variant="secondary" onClick={stop}>
            {t('chat.stop', 'Stop')}
          </Button>
        ) : (
          <Button type="submit" disabled={!input.trim()}>
            {t('chat.send', 'Send')}
          </Button>
        )}
      </form>
    </div>
  );
}

export default function ChatPage() {
  const t = useT();
  const { state } = useAuth();
  const { features } = useSiteConfig();
  // While the session loads, ProtectedRoute shows its spinner to everyone.
  if (features.rag && features.ragPublic && !state.loading && !state.isAuthenticated) {
    return <ChatView visitor />;
  }
  return (
    <ProtectedRoute>
      {features.rag ? (
        <ChatView />
      ) : (
        <div className="mx-auto w-full max-w-xl rounded-xl border border-gray-200 bg-white p-8 text-center text-gray-600 shadow-sm">
          {t(
            'chat.unavailable',
            'The documentation assistant is not enabled for this distribution.',
          )}
        </div>
      )}
    </ProtectedRoute>
  );
}
