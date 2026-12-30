'use client';

import Link from 'next/link';
import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  useSyncExternalStore,
  type KeyboardEvent,
  type ChangeEvent,
  type RefObject,
} from 'react';
import { ProtectedRoute } from '@/components/features/auth/ProtectedRoute';
import { useAuth } from '@/components/providers';
import { hasRole, mayUsePlayground } from '@/components/providers/AuthProvider';
import { useBranding } from '@/components/providers/SiteConfigProvider';
import { adapterLabel } from '@/lib/utils/adapterLabel';
import { Markdown } from '@/components/ui/Markdown';
import { Select } from '@/components/ui/Select';
import { config } from '@/config/env';
import { fetchWithAuth, jsonOrThrow } from '@/lib/api/client';
import { copyToClipboard } from '@/lib/utils/clipboard';
import { drawInterval } from '@/lib/utils/drawInterval';
import { sortModelsById } from '@/lib/utils/modelOrder';
import { ModelPicker, type PlaygroundModel } from './ModelPicker';
import {
  API_OPTIONS,
  CODE_LANGUAGES,
  buildCode,
  buildRequest,
  endpointFor,
  parseStreamEvent,
  type CodeLanguage,
  type PlaygroundApi,
  type ToolCallDelta,
} from './api';
import { CodeBlock } from './CodeBlock';
import { CompareView, SendCost } from './CompareView';
import { MAX_COLUMNS, MIN_COLUMNS, sendWhenSlotFrees, type Slots } from './compare';
import { McpConnectDialog, type McpConnectRequest } from './McpConnectDialog';
import {
  decodeRate,
  finishNote,
  isUsableReply,
  lastRequestHistory,
  requestHistory,
  type Message,
  type RoutingInfo,
  type ToolCall,
} from './turns';
import {
  resolveToolCall,
  selectedTools as pickTools,
  serverFor,
  type McpServer,
  type McpTool,
  type ServerSelection,
} from './tools';

const API_BASE = config.apiBase;

/** How close to the bottom (px) still counts as following the stream. */
const FOLLOW_THRESHOLD = 48;
const UNDO_MS = 8000;
/**
 * The backend sends at least a keepalive every 15 s, so this much silence means
 * the connection is gone -- even when a proxy in between keeps it open, as the
 * console's own rewrite proxy does after the backend drops.
 */
const STREAM_IDLE_MS = 45_000;
const NO_MESSAGES: Message[] = [];
const NO_SERVERS: McpServer[] = [];
const NO_TOOLS: ServerSelection[] = [];
const NO_SESSIONS: PlaygroundSession[] = [];

function isAbsoluteUrl(value: string): boolean {
  return /^https?:\/\//i.test(value);
}

interface PlaygroundSession {
  id: string;
  connectionId: string;
  title: string;
  selectedModelId: string;
  selectedProvider: string | null;
  systemPrompt: string;
  temperature: number;
  maxTokens: number;
  reasoningEffort: string | null;
  api: PlaygroundApi;
  servers: McpServer[];
  tools: ServerSelection[];
  messages: Message[];
  input: string;
  /** Set on a comparison's columns: sessions with the same one share the message box. */
  compareId?: string;
}

interface UndoAction {
  label: string;
  restore: () => void;
  /** The session whose action this is: the timer pauses only while *it* streams. */
  sessionId: string;
}

let messageCounter = 0;

function messageId(): string {
  messageCounter += 1;
  return `m-${messageCounter}`;
}

function newConnectionId(): string {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return crypto.randomUUID();
  }
  return `conn-${Date.now()}-${Math.random().toString(36).slice(2)}`;
}

function createSession(id: string, defaultModelId = ''): PlaygroundSession {
  return {
    id,
    connectionId: newConnectionId(),
    title: 'New session',
    selectedModelId: defaultModelId,
    selectedProvider: null,
    systemPrompt: '',
    temperature: 0.7,
    maxTokens: 4096,
    reasoningEffort: null,
    api: 'chat',
    servers: [],
    tools: [],
    messages: [],
    input: '',
  };
}

/** A new session with the settings of `source`; MCP servers stay behind. */
function sessionLike(id: string, source: PlaygroundSession): PlaygroundSession {
  return {
    ...createSession(id, source.selectedModelId),
    selectedProvider: source.selectedProvider,
    systemPrompt: source.systemPrompt,
    temperature: source.temperature,
    maxTokens: source.maxTokens,
    reasoningEffort: source.reasoningEffort,
    api: source.api,
  };
}

/** The session on another model, without the choices that model does not offer. */
function withModel(
  session: PlaygroundSession,
  modelId: string,
  models: PlaygroundModel[],
): PlaygroundSession {
  const efforts = models.find((model) => model.id === modelId)?.reasoning_efforts ?? [];
  return {
    ...session,
    selectedModelId: modelId,
    selectedProvider: null,
    reasoningEffort:
      session.reasoningEffort && efforts.includes(session.reasoningEffort)
        ? session.reasoningEffort
        : null,
  };
}

/** `source`'s settings on the first model that `columns` do not compare yet. */
function nextColumn(
  id: string,
  source: PlaygroundSession,
  columns: PlaygroundSession[],
  models: PlaygroundModel[],
): PlaygroundSession {
  const compared = new Set(columns.map((column) => column.selectedModelId));
  const model = models.find((candidate) => !compared.has(candidate.id));
  const column = sessionLike(id, source);
  return model ? withModel(column, model.id, models) : column;
}

/** The session with those it is compared with, or on its own. */
function sessionGroup(
  sessions: PlaygroundSession[],
  session: PlaygroundSession,
): PlaygroundSession[] {
  return session.compareId
    ? sessions.filter((candidate) => candidate.compareId === session.compareId)
    : [session];
}

function effortLabel(effort: string) {
  return effort === 'none' ? 'Off' : effort;
}

function getSessionTitle(session: PlaygroundSession): string {
  const first = session.messages.find((m) => m.role === 'user')?.content.trim();
  if (first) {
    return first.length > 40 ? `${first.slice(0, 40)}...` : first;
  }
  return session.title;
}

/** The model that last answered here, else the last one asked, else the one selected. */
function getSessionModelId(session: PlaygroundSession): string {
  const replies = session.messages.filter((m) => m.role === 'assistant').reverse();
  return (replies.find(isUsableReply) ?? replies[0])?.modelId ?? session.selectedModelId;
}

function getMessageCount(messages: Message[]): string {
  if (messages.length === 0) return 'No messages';
  if (messages.length === 1) return '1 message';
  return `${messages.length} messages`;
}

function formatDuration(ms: number): string {
  if (ms < 1000) return `${ms}ms`;
  return `${(ms / 1000).toFixed(1)}s`;
}

/** Merge streamed tool-call fragments into the calls already shown for a turn. */
function applyToolDeltas(current: ToolCall[] | undefined, deltas: ToolCallDelta[]): ToolCall[] {
  const calls = [...(current ?? [])];
  for (const delta of deltas) {
    const position = calls.findIndex((call) => call?.index === delta.index);
    const existing = position >= 0 ? calls[position] : undefined;
    const merged: ToolCall = {
      id: existing?.id ?? '',
      name: existing?.name ?? '',
      index: delta.index,
      arguments: existing?.arguments ?? '',
      ...(existing?.mcpName ? { mcpName: existing.mcpName } : {}),
      ...(existing?.serverUrl ? { serverUrl: existing.serverUrl } : {}),
      ...(existing?.status ? { status: existing.status } : {}),
      ...(existing?.complete !== undefined ? { complete: existing.complete } : {}),
      ...(existing?.result !== undefined ? { result: existing.result } : {}),
      ...(existing?.error !== undefined ? { error: existing.error } : {}),
      ...(delta.id ? { id: delta.id } : {}),
      ...(delta.name
        ? {
            name: delta.nameMode === 'append' ? (existing?.name ?? '') + delta.name : delta.name,
          }
        : {}),
      ...(delta.arguments
        ? {
            arguments:
              delta.argumentsMode === 'replace'
                ? delta.arguments
                : (existing?.arguments ?? '') + delta.arguments,
          }
        : {}),
    };
    if (position >= 0) calls[position] = merged;
    else calls.push(merged);
  }
  return calls;
}

function routingLines(routing: RoutingInfo): string[] {
  const lines = [`endpoint: ${routing.endpointId}`];
  if (routing.provider && routing.provider !== routing.endpointId) {
    lines.push(`provider: ${adapterLabel(routing.provider)}`);
  }
  if (routing.host) lines.push(`host: ${routing.host}`);
  if (routing.fallback) lines.push('served by fallback');
  for (const attempt of routing.failedAttempts ?? []) {
    lines.push(`failed: ${attempt.endpointId || attempt.provider} (${attempt.errorType})`);
  }
  return lines;
}

/** From this width Configuration is a panel beside the conversation; below it, a drawer. */
const PANEL_QUERY = '(min-width: 1280px)';

function subscribeToPanelQuery(onChange: () => void): () => void {
  if (typeof window.matchMedia !== 'function') return () => {};
  const query = window.matchMedia(PANEL_QUERY);
  query.addEventListener('change', onChange);
  return () => query.removeEventListener('change', onChange);
}

function panelQueryMatches(): boolean {
  return typeof window.matchMedia === 'function' && window.matchMedia(PANEL_QUERY).matches;
}

const FOCUSABLE =
  'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';

/**
 * While `open`, Escape closes the panel and Tab stays inside it, so the
 * keyboard cannot reach the conversation its backdrop covers.
 */
function useOverlayKeys(
  open: boolean,
  panelRef: RefObject<HTMLElement | null>,
  onClose: () => void,
): void {
  const closeRef = useRef(onClose);
  useEffect(() => {
    closeRef.current = onClose;
  });
  useEffect(() => {
    if (!open) return;
    const onKey = (event: globalThis.KeyboardEvent) => {
      if (event.key === 'Escape') {
        // A picker inside the panel consumes its own Escape.
        if (!event.defaultPrevented) closeRef.current();
        return;
      }
      const panel = panelRef.current;
      if (event.key !== 'Tab' || !panel) return;
      const items = [...panel.querySelectorAll<HTMLElement>(FOCUSABLE)];
      if (items.length === 0) return;
      const first = items[0];
      const last = items[items.length - 1];
      const current = document.activeElement;
      if (!panel.contains(current)) {
        event.preventDefault();
        first.focus();
      } else if (event.shiftKey && current === first) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && current === last) {
        event.preventDefault();
        first.focus();
      }
    };
    document.addEventListener('keydown', onKey);
    return () => document.removeEventListener('keydown', onKey);
  }, [open, panelRef]);
}

// Hover-revealed controls must still show for keyboard focus and on touch screens.
const REVEAL_ON_HOVER =
  'opacity-0 group-hover:opacity-100 group-focus-within:opacity-100 focus-visible:opacity-100 [@media(hover:none)]:opacity-100';

export default function PlaygroundPage() {
  const { state } = useAuth();
  const allowed = mayUsePlayground(state.user);
  const branding = useBranding();
  const [models, setModels] = useState<PlaygroundModel[]>([]);
  const [modelsLoading, setModelsLoading] = useState(true);
  const [modelsError, setModelsError] = useState<string | null>(null);
  const [mcpDialogOpen, setMcpDialogOpen] = useState(false);
  const mcpAddRef = useRef<HTMLButtonElement>(null);
  const [sessions, setSessions] = useState<PlaygroundSession[]>([createSession('s-1')]);
  const [activeSessionId, setActiveSessionId] = useState('s-1');
  // Sessions with a turn in flight. Streaming is scoped per session (issue:
  // "streaming locks the entire UI"): other sessions stay fully usable —
  // switching, editing, deleting, and starting their own streams — while a
  // session streams. Every turn owns its scratch state (pending deltas, raf
  // handle, timing, abort controller) as locals, so parallel turns cannot
  // overwrite each other.
  const [streamingIds, setStreamingIds] = useState<ReadonlySet<string>>(() => new Set());
  const [copyState, setCopyState] = useState<{ id: string; ok: boolean } | null>(null);
  const [expandedThinking, setExpandedThinking] = useState<Set<string>>(new Set());
  const [expandedRouting, setExpandedRouting] = useState<Set<string>>(new Set());
  const [showJump, setShowJump] = useState(false);
  const [undo, setUndo] = useState<UndoAction | null>(null);
  // Configuration is a panel beside the conversation on a wide window, shown
  // unless collapsed, and a drawer over it on a narrow one, closed unless
  // opened. `configChoice` is what the user last asked for where it differs
  // from that default, so a drawer left open is still open as a panel after
  // the window widens, and a collapsed panel stays away after it narrows.
  const widePanel = useSyncExternalStore(subscribeToPanelQuery, panelQueryMatches, () => false);
  const [configChoice, setConfigChoice] = useState<boolean | null>(null);
  // A comparison needs the width for its columns, so there it opens on request.
  const [columnConfigOpen, setColumnConfigOpen] = useState(false);
  const comparing = sessions.some((s) => s.id === activeSessionId && s.compareId);
  const configShown = comparing ? columnConfigOpen : (configChoice ?? widePanel);
  const configDrawerOpen = configShown && !widePanel;
  const [historyOpen, setHistoryOpen] = useState(false);
  const [historySearch, setHistorySearch] = useState('');
  const settingsRef = useRef<HTMLElement>(null);
  const historyRef = useRef<HTMLElement>(null);
  const historyButtonRef = useRef<HTMLButtonElement>(null);
  const historySearchRef = useRef<HTMLInputElement>(null);
  const [codeOpen, setCodeOpen] = useState(false);
  const [codeCopied, setCodeCopied] = useState(false);
  const [codeLang, setCodeLang] = useState<CodeLanguage>('python');
  const settingsButtonRef = useRef<HTMLButtonElement>(null);
  const settingsCloseRef = useRef<HTMLButtonElement>(null);
  const codeButtonRef = useRef<HTMLButtonElement>(null);
  const codeCloseRef = useRef<HTMLButtonElement>(null);
  const chatRef = useRef<HTMLElement>(null);
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const abortControllersRef = useRef<Map<string, AbortController>>(new Map());
  const slotsRef = useRef<Slots>({ held: new Set(), freed: 0 });
  const counterRef = useRef(2);
  const followRef = useRef(true);
  const lastScrollTopRef = useRef(0);
  // Which session is on screen right now, as a ref so an animation-frame
  // callback reads the current answer rather than the one captured when the
  // stream began: the user can switch sessions mid-stream.
  const visibleSessionRef = useRef<string>(activeSessionId);

  useEffect(() => {
    visibleSessionRef.current = activeSessionId;
  }, [activeSessionId]);

  const setConfigShown = useCallback(
    (shown: boolean) => {
      if (comparing) setColumnConfigOpen(shown);
      else setConfigChoice(shown === widePanel ? null : shown);
    },
    [comparing, widePanel],
  );
  /** Put the drawer away; a panel beside the conversation stays where it is. */
  const closeConfigDrawer = useCallback(() => {
    if (widePanel) return;
    setConfigChoice(null);
    setColumnConfigOpen(false);
  }, [widePanel]);
  const closeHistory = useCallback(() => {
    setHistoryOpen(false);
    historyButtonRef.current?.focus();
  }, []);

  useEffect(() => {
    if (configDrawerOpen) settingsCloseRef.current?.focus();
  }, [configDrawerOpen]);
  useOverlayKeys(configDrawerOpen, settingsRef, () => {
    closeConfigDrawer();
    settingsButtonRef.current?.focus();
  });

  useEffect(() => {
    if (historyOpen) historySearchRef.current?.focus();
  }, [historyOpen]);
  useOverlayKeys(historyOpen, historyRef, closeHistory);

  useEffect(() => {
    if (!codeOpen) return;
    codeCloseRef.current?.focus();
    const onKey = (event: globalThis.KeyboardEvent) => {
      if (event.key !== 'Escape') return;
      setCodeOpen(false);
      codeButtonRef.current?.focus();
    };
    document.addEventListener('keydown', onKey);
    return () => document.removeEventListener('keydown', onKey);
  }, [codeOpen]);

  // Navigating away must not leave generations running until the network or
  // idle timeout ends them: every live abort controller fires on unmount. The
  // per-turn `finally` stays authoritative for its own scratch state (raf
  // cancel, streaming-set removal, aborted stamp) — this only pulls the
  // network plug.
  useEffect(() => {
    const controllers = abortControllersRef.current;
    return () => {
      for (const controller of controllers.values()) {
        controller.abort();
      }
      controllers.clear();
    };
  }, []);

  const session = sessions.find((s) => s.id === activeSessionId) ?? sessions[0];
  // What the message box sends to: a comparison's columns, else the session.
  const shown = useMemo(
    () => (session ? sessionGroup(sessions, session) : NO_SESSIONS),
    [sessions, session],
  );
  const sessionApi = session?.api ?? 'chat';
  const modelId = session?.selectedModelId || '';
  const sysPrompt = session?.systemPrompt || '';
  const temp = session?.temperature ?? 0.7;
  const maxTok = session?.maxTokens ?? 4096;
  const reasoningEffort = session?.reasoningEffort ?? null;
  const msgs = session?.messages ?? NO_MESSAGES;
  const input = session?.input || '';
  const model = models.find((m) => m.id === modelId) ?? null;
  const reasoningEfforts = model?.reasoning_efforts ?? [];
  const defaultEffort = model?.default_effort;
  const selectedProvider = session?.selectedProvider ?? null;
  const modelProviders = model?.providers ?? [];
  const sessionServers = session?.servers ?? NO_SERVERS;
  const sessionTools = session?.tools ?? NO_TOOLS;
  const toolDefs = useMemo(
    () => pickTools(sessionServers, sessionTools),
    [sessionServers, sessionTools],
  );

  const activeStreaming = streamingIds.has(session?.id ?? '');
  const anyShownStreaming = shown.some((s) => streamingIds.has(s.id));

  const patchSession = useCallback(
    (sessionId: string, fn: (s: PlaygroundSession) => PlaygroundSession) => {
      setSessions((prev) => prev.map((s) => (s.id === sessionId ? fn(s) : s)));
    },
    [],
  );

  const patch = useCallback(
    (fn: (s: PlaygroundSession) => PlaygroundSession) => {
      patchSession(activeSessionId, fn);
    },
    [activeSessionId, patchSession],
  );

  const closeMcpDialog = useCallback(() => {
    setMcpDialogOpen(false);
    mcpAddRef.current?.focus();
  }, []);

  /** Discover a server's tools and add it; rejects with the message the dialog shows. */
  const connectMcpServer = useCallback(
    async ({ url, description, headers }: McpConnectRequest) => {
      const resp = await fetchWithAuth(API_BASE, '/internal/playground/mcp/tools', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          url,
          headers,
          connection_id: session?.connectionId ?? newConnectionId(),
        }),
      });
      const data = await jsonOrThrow<{ tools: McpTool[] }>(resp);
      const server: McpServer = {
        id: `mcp-${Date.now()}`,
        url,
        ...(description ? { description } : {}),
        headers,
        tools: Array.isArray(data.tools) ? data.tools : [],
      };
      patch((s) => ({
        ...s,
        servers: [...s.servers.filter((candidate) => candidate.url !== url), server],
        tools: s.tools.filter((pick) =>
          s.servers.some((candidate) => candidate.id === pick.serverId && candidate.url !== url),
        ),
      }));
      closeMcpDialog();
    },
    [patch, session?.connectionId, closeMcpDialog],
  );

  const toggleMcpTool = useCallback(
    (serverId: string, name: string) => {
      patch((s) => {
        const picked = s.tools.some((pick) => pick.serverId === serverId && pick.name === name);
        return {
          ...s,
          tools: picked
            ? s.tools.filter((pick) => !(pick.serverId === serverId && pick.name === name))
            : [...s.tools, { serverId, name }],
        };
      });
    },
    [patch],
  );

  const removeMcpServer = useCallback(
    (serverId: string) => {
      patch((s) => ({
        ...s,
        servers: s.servers.filter((server) => server.id !== serverId),
        tools: s.tools.filter((pick) => pick.serverId !== serverId),
      }));
    },
    [patch],
  );

  const runToolCall = useCallback(
    async (messageId: string, callIndex: number) => {
      const sessionId = activeSessionId;
      const connection = sessions.find((candidate) => candidate.id === sessionId);
      const call = connection?.messages.find((message) => message.id === messageId)?.toolCalls?.[
        callIndex
      ];
      const server = call && serverFor(call, connection?.servers ?? []);
      if (!server || !call.complete) return;
      const update = (next: Partial<ToolCall>) => {
        patchSession(sessionId, (s) => ({
          ...s,
          messages: s.messages.map((message) =>
            message.id !== messageId
              ? message
              : {
                  ...message,
                  toolCalls: (message.toolCalls ?? []).map((candidate, index) =>
                    index === callIndex ? { ...candidate, ...next } : candidate,
                  ),
                },
          ),
        }));
      };
      update({ status: 'running', error: undefined, result: undefined });
      try {
        const args = call.arguments ? JSON.parse(call.arguments) : {};
        const resp = await fetchWithAuth(API_BASE, '/internal/playground/mcp/call', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            url: server.url,
            headers: server.headers,
            connection_id: connection?.connectionId ?? '',
            name: call.mcpName ?? call.name,
            arguments: args,
          }),
        });
        const data = await jsonOrThrow<{ content: string; isError: boolean }>(resp);
        update(
          data.isError
            ? { status: 'error', result: data.content, error: data.content }
            : { status: 'done', result: data.content, error: undefined },
        );
      } catch (err) {
        update({
          status: 'error',
          error: err instanceof Error && err.message ? err.message : 'Tool call failed',
        });
      }
    },
    [activeSessionId, sessions, patchSession],
  );

  const loadModels = useCallback(() => {
    setModelsLoading(true);
    setModelsError(null);
    fetchWithAuth(API_BASE, '/internal/playground/models')
      .then((r) => jsonOrThrow<{ models: PlaygroundModel[] }>(r))
      .then((d) => {
        const sorted = sortModelsById(d.models);
        setModels(sorted);
        if (sorted.length > 0) {
          setSessions((prev) =>
            prev.map((s) => (s.selectedModelId ? s : { ...s, selectedModelId: sorted[0].id })),
          );
        }
      })
      .catch((err: unknown) => {
        setModelsError(err instanceof Error && err.message ? err.message : 'Request failed');
      })
      .finally(() => setModelsLoading(false));
  }, []);

  useEffect(() => {
    if (!allowed) return;
    loadModels();
  }, [allowed, loadModels]);

  // The countdown waits for *its* session's stream to finish: Undo is
  // disabled until then. Scoped to the Undo's own session, so a stream in
  // another session neither blocks nor restarts this timer.
  const undoPaused = undo !== null && streamingIds.has(undo.sessionId);
  useEffect(() => {
    if (!undo || undoPaused) return;
    const timer = setTimeout(() => setUndo(null), UNDO_MS);
    return () => clearTimeout(timer);
  }, [undo, undoPaused]);

  /** Scroll to the newest message, unless the reader has scrolled away (`force` overrides). */
  const scrollDown = useCallback((behavior: ScrollBehavior = 'auto', force = false) => {
    const el = chatRef.current;
    if (!el || (!force && !followRef.current)) return;
    followRef.current = true;
    setShowJump(false);
    el.scrollTo({ top: el.scrollHeight, behavior });
  }, []);

  const onChatScroll = useCallback(() => {
    const el = chatRef.current;
    if (!el) return;
    const atBottom = el.scrollHeight - el.scrollTop - el.clientHeight < FOLLOW_THRESHOLD;
    // Only an upward move detaches: growing content and smooth scrolls never do.
    if (atBottom) followRef.current = true;
    else if (el.scrollTop < lastScrollTopRef.current) followRef.current = false;
    lastScrollTopRef.current = el.scrollTop;
    setShowJump(!followRef.current);
  }, []);

  /** Deltas buffered for one in-flight turn, flushed in animation frames. */
  interface TurnDeltas {
    content: string;
    reasoning: string;
    routing: RoutingInfo | null;
    toolCalls: ToolCallDelta[];
    raf: number | null;
    /** Characters of the reply so far, and when it was last drawn. */
    length: number;
    drawnAt: number;
  }

  const flushDelta = useCallback(
    (sessionId: string, turn: TurnDeltas) => {
      if (!turn.content && !turn.reasoning && !turn.routing && turn.toolCalls.length === 0) return;
      const contentDelta = turn.content;
      const reasoningDelta = turn.reasoning;
      const routing = turn.routing;
      const toolDeltas = turn.toolCalls;
      turn.content = '';
      turn.reasoning = '';
      turn.routing = null;
      turn.toolCalls = [];
      patchSession(sessionId, (s) => {
        const copy = [...s.messages];
        const last = copy[copy.length - 1];
        if (!last) return s;
        copy[copy.length - 1] = {
          ...last,
          ...(contentDelta ? { content: last.content + contentDelta } : {}),
          ...(reasoningDelta
            ? { reasoningContent: (last.reasoningContent || '') + reasoningDelta }
            : {}),
          ...(routing ? { routing } : {}),
          ...(toolDeltas.length ? { toolCalls: applyToolDeltas(last.toolCalls, toolDeltas) } : {}),
        };
        return { ...s, messages: copy };
      });
    },
    [patchSession],
  );

  const scheduleFlush = useCallback(
    (sessionId: string, turn: TurnDeltas) => {
      if (turn.raf !== null) return;
      const draw = () => {
        const now = performance.now();
        if (now - turn.drawnAt < drawInterval(turn.length)) {
          turn.raf = requestAnimationFrame(draw);
          return;
        }
        turn.raf = null;
        turn.drawnAt = now;
        flushDelta(sessionId, turn);
        // Only the session the reader is looking at follows the stream: a
        // background turn still lands its deltas in its own session, but it
        // must not yank the visible one's scroll position. The ref, not the
        // value captured when the stream began, because the user can switch
        // sessions mid-generation.
        if (visibleSessionRef.current === sessionId) {
          scrollDown('auto');
        }
      };
      turn.raf = requestAnimationFrame(draw);
    },
    [flushDelta, scrollDown],
  );

  useEffect(() => {
    scrollDown('auto', true);
  }, [activeSessionId, scrollDown]);

  useEffect(() => {
    scrollDown(activeStreaming ? 'auto' : 'smooth');
  }, [msgs.length, scrollDown, activeStreaming]);

  // Runs on every input change, including the clear after a send and session switches.
  useLayoutEffect(() => {
    const el = textareaRef.current;
    if (!el) return;
    el.style.height = 'auto';
    el.style.height = `${Math.min(el.scrollHeight, 200)}px`;
  }, [input, activeSessionId]);

  const handleInputChange = useCallback(
    (e: ChangeEvent<HTMLTextAreaElement>) => {
      const input = e.target.value;
      for (const s of shown) patchSession(s.id, (current) => ({ ...current, input }));
    },
    [shown, patchSession],
  );

  /**
   * Put `messages` back, but only while the session still holds exactly what
   * the undone action left (`expected`): anything said since must not be lost.
   */
  const restoreMessages = useCallback(
    (sessionId: string, messages: Message[], draft: string, expected?: Message[]) => {
      setSessions((prev) =>
        prev.map((s) =>
          s.id === sessionId && (!expected || s.messages === expected)
            ? { ...s, messages, input: s.input || draft }
            : s,
        ),
      );
    },
    [],
  );

  const resetSession = useCallback(() => {
    if (!session) return;
    const wasStreaming = streamingIds.has(session.id);
    const snapshot = session.messages.map((m, i, all) =>
      wasStreaming && i === all.length - 1 && m.role === 'assistant' && !m.status
        ? { ...m, status: 'aborted' as const }
        : m,
    );
    const draft = session.input;
    const sessionId = session.id;
    // Aborting is all the turn needs: it owns its scratch state, and its
    // finally stamps the aborted placeholder — a no-op on the cleared
    // session, whose messages are already gone.
    if (wasStreaming) abortControllersRef.current.get(sessionId)?.abort();
    const cleared: Message[] = [];
    patchSession(sessionId, (s) => ({ ...s, messages: cleared, input: '' }));
    if (snapshot.length > 0 || draft) {
      setUndo({
        label: 'Conversation cleared',
        sessionId,
        restore: () => restoreMessages(sessionId, snapshot, draft, cleared),
      });
    }
  }, [session, streamingIds, patchSession, restoreMessages]);

  const newSession = useCallback(() => {
    if (!session) return;
    const id = `s-${counterRef.current++}`;
    // Carry the current settings over, so comparing runs doesn't mean redoing them.
    const ns = sessionLike(id, session);
    if (!ns.selectedModelId) ns.selectedModelId = models[0]?.id ?? '';
    setSessions((p) => [ns, ...p]);
    setActiveSessionId(id);
  }, [models, session]);

  /**
   * Open a comparison, with the draft in its message box: of the session's model
   * and the next one, or of the same columns again from inside a comparison.
   */
  const startComparison = useCallback(() => {
    if (!session) return;
    const compareId = `c-${counterRef.current++}`;
    const newId = () => `s-${counterRef.current++}`;
    const columns = shown.map((source) => sessionLike(newId(), source));
    while (columns.length < MIN_COLUMNS) {
      columns.push(nextColumn(newId(), session, columns, models));
    }
    setSessions((prev) => [
      ...columns.map((column) => ({
        ...column,
        compareId,
        title: 'New comparison',
        input: session.input,
      })),
      ...prev,
    ]);
    setActiveSessionId(columns[0].id);
    setColumnConfigOpen(false);
  }, [models, session, shown]);

  /** Add a column that has the last question to answer, when one was asked. */
  const addColumn = useCallback(() => {
    if (!session?.compareId || shown.length >= MAX_COLUMNS) return;
    const source = shown[shown.length - 1];
    const id = `s-${counterRef.current++}`;
    const question = source.messages.filter((m) => m.role === 'user').pop();
    const column: PlaygroundSession = {
      ...nextColumn(id, source, shown, models),
      compareId: session.compareId,
      title: source.title,
      input: source.input,
      messages: question ? [{ ...question, id: messageId() }] : [],
    };
    // Undoing an earlier removal now could make one column too many.
    setUndo(null);
    setSessions((prev) => prev.flatMap((s) => (s.id === source.id ? [s, column] : [s])));
    setActiveSessionId(id);
  }, [models, session, shown]);

  /** Carry one column on as a chat of its own; the comparison stays in History. */
  const continueColumn = useCallback(
    (columnId: string) => {
      const column = sessions.find((s) => s.id === columnId);
      if (!column) return;
      const id = `s-${counterRef.current++}`;
      const chat: PlaygroundSession = {
        ...sessionLike(id, column),
        title: column.title,
        messages: column.messages,
      };
      setSessions((prev) => [chat, ...prev]);
      setActiveSessionId(id);
      textareaRef.current?.focus();
    },
    [sessions],
  );

  /** Delete a session, or a comparison's columns together, or one column of it. */
  const deleteSessions = useCallback(
    (removed: PlaygroundSession[], label: string) => {
      const ids = new Set(removed.map((s) => s.id));
      const remaining = sessions.filter((s) => !ids.has(s.id));
      // The session a turn is streaming into cannot be deleted out from under
      // it; every other session deletes freely, even while something streams.
      if (removed.some((s) => streamingIds.has(s.id)) || remaining.length === 0) return;
      const index = sessions.findIndex((s) => ids.has(s.id));
      setSessions(remaining);
      if (ids.has(activeSessionId)) {
        const sibling = remaining.find((s) => s.compareId && s.compareId === removed[0].compareId);
        setActiveSessionId((sibling ?? remaining[Math.min(index, remaining.length - 1)]).id);
      }
      setUndo({
        label,
        sessionId: removed[0].id,
        restore: () => {
          setSessions((prev) => {
            if (prev.some((s) => ids.has(s.id))) return prev;
            // Sessions opened since went in at the front.
            const at = index + prev.length - remaining.length;
            // A column rejoins the message box with what was typed there since.
            const sibling = prev.find((s) => s.compareId && s.compareId === removed[0].compareId);
            const back = sibling ? removed.map((s) => ({ ...s, input: sibling.input })) : removed;
            return [...prev.slice(0, at), ...back, ...prev.slice(at)];
          });
          setActiveSessionId(removed[0].id);
        },
      });
    },
    [activeSessionId, sessions, streamingIds],
  );

  const switchSession = useCallback(
    (id: string) => {
      if (id === activeSessionId) return;
      // Nothing to detach: a background turn writes into its own session, so
      // switching the view never drops or misroutes its deltas.
      setActiveSessionId(id);
    },
    [activeSessionId],
  );

  const handleCopy = useCallback(async (text: string, id: string) => {
    const ok = await copyToClipboard(text);
    setCopyState({ id, ok });
    setTimeout(() => setCopyState((cur) => (cur?.id === id ? null : cur)), 1500);
  }, []);

  const toggleIn = (setter: typeof setExpandedThinking, id: string) => {
    setter((prev) => {
      const next = new Set(prev);
      if (next.has(id)) {
        next.delete(id);
      } else {
        next.add(id);
      }
      return next;
    });
  };

  /**
   * Stream `target`'s reply to `base`, which ends with the user message being answered.
   * A new turn retires any pending Undo; `undo` replaces it when the turn
   * itself is the undoable action. Everything the turn mutates — its buffered
   * deltas, raf handle, timing, abort controller — is a local, so turns run
   * per session and cannot overwrite each other's state.
   */
  const startTurn = useCallback(
    async (target: PlaygroundSession, base: Message[], undo: UndoAction | null = null) => {
      const { id: turnSessionId, api, selectedModelId: modelId } = target;
      if (streamingIds.has(turnSessionId) || !modelId) return;
      const tools = pickTools(target.servers, target.tools);
      const turn: TurnDeltas = {
        content: '',
        reasoning: '',
        routing: null,
        toolCalls: [],
        raf: null,
        length: 0,
        drawnAt: 0,
      };
      let sawToolCall = false;
      const timing = {
        start: 0,
        firstToken: 0,
        contentStart: 0,
        tokens: 0,
        reasoningTokens: undefined as number | undefined,
        promptTokens: undefined as number | undefined,
        cost: undefined as Message['cost'],
        finishReason: undefined as string | undefined,
      };

      setUndo(undo);
      followRef.current = true;
      patchSession(turnSessionId, (s) => ({
        ...s,
        title: getSessionTitle({ ...s, messages: base }),
        messages: [
          ...base,
          {
            id: messageId(),
            role: 'assistant',
            content: '',
            reasoningContent: '',
            modelId,
            modelName: models.find((m) => m.id === modelId)?.name,
          },
        ],
      }));
      setStreamingIds((prev) => new Set(prev).add(turnSessionId));
      const slots = slotsRef.current;
      const setWaiting = (waiting: boolean) =>
        patchSession(turnSessionId, (s) => {
          const last = s.messages[s.messages.length - 1];
          if (last?.role !== 'assistant' || Boolean(last.waiting) === waiting) return s;
          return { ...s, messages: [...s.messages.slice(0, -1), { ...last, waiting }] };
        });
      let failure: { status: 'error' | 'aborted'; error?: string } | null = null;

      const ctrl = new AbortController();
      abortControllersRef.current.set(turnSessionId, ctrl);
      let idleTimer: ReturnType<typeof setTimeout> | undefined;
      const resetIdle = () => {
        clearTimeout(idleTimer);
        idleTimer = setTimeout(() => {
          if (!failure) {
            failure = {
              status: 'error',
              error: `Lost the connection: nothing from the server for ${STREAM_IDLE_MS / 1000} s.`,
            };
          }
          ctrl.abort();
        }, STREAM_IDLE_MS);
      };
      const request = async () => {
        setWaiting(false);
        resetIdle();
        timing.start = performance.now();
        const resp = await fetchWithAuth(API_BASE, endpointFor(api), {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(
            buildRequest(api, {
              model: modelId,
              history: requestHistory(base),
              systemPrompt: target.systemPrompt,
              temperature: target.temperature,
              maxTokens: target.maxTokens,
              reasoningEffort: target.reasoningEffort,
              provider: target.selectedProvider,
              tools,
            }),
          ),
          signal: ctrl.signal,
        });

        // Throws with the backend's own message rather than its raw JSON body.
        if (!resp.ok) await jsonOrThrow(resp);
        return resp;
      };

      try {
        // One prompt to several models can pass the account's cap on requests at
        // once: a column it refuses starts when a slot frees up.
        let resp: Response;
        if (target.compareId) {
          resp = await sendWhenSlotFrees(slots, turnSessionId, ctrl.signal, request, () => {
            clearTimeout(idleTimer);
            setWaiting(true);
          });
        } else {
          slots.held.add(turnSessionId);
          resp = await request();
        }

        const reader = resp.body?.getReader();
        if (!reader) throw new Error('The response had no body.');

        const dec = new TextDecoder();
        let buf = '';
        while (true) {
          let chunk: ReadableStreamReadResult<Uint8Array>;
          try {
            chunk = await reader.read();
          } catch (err) {
            if ((err as Error).name === 'AbortError') throw err;
            // The browser's own wording ("network error", "Error in input
            // stream") says nothing about what happened: the server went away
            // in the middle of the reply.
            throw new Error('Lost the connection to the server mid-reply.');
          }
          const { done, value } = chunk;
          if (done) break;
          resetIdle();
          buf += dec.decode(value, { stream: true });
          const lines = buf.split('\n');
          buf = lines.pop() || '';
          for (const line of lines) {
            if (!line.startsWith('data: ')) continue;
            const payload = line.slice(6).trim();
            if (payload === '[DONE]') continue;
            try {
              const event = parseStreamEvent(api, JSON.parse(payload));
              if (!event) continue;
              if (event.tokens) timing.tokens = event.tokens;
              if (event.reasoningTokens) timing.reasoningTokens = event.reasoningTokens;
              if (event.promptTokens) timing.promptTokens = event.promptTokens;
              if (event.cost) timing.cost = event.cost;
              if (event.error) failure = { status: 'error', error: event.error };
              if (event.finishReason) timing.finishReason = event.finishReason;
              // The router announces one routing frame per attempt, so a
              // fallback overwrites the primary — last one wins is the one
              // that actually served the response.
              if (event.routing) {
                turn.routing = event.routing;
                scheduleFlush(turnSessionId, turn);
              }
              if (event.content || event.reasoning) {
                const now = performance.now();
                if (!timing.firstToken) timing.firstToken = now;
                if (event.content && !timing.contentStart) timing.contentStart = now;
              }
              if (event.content) {
                turn.content += event.content;
                turn.length += event.content.length;
                scheduleFlush(turnSessionId, turn);
              }
              if (event.reasoning) {
                turn.reasoning += event.reasoning;
                scheduleFlush(turnSessionId, turn);
              }
              if (event.toolCalls?.length) {
                sawToolCall = true;
                turn.toolCalls.push(...event.toolCalls);
                scheduleFlush(turnSessionId, turn);
              }
            } catch {
              /* skip */
            }
          }
          if (failure) {
            // An in-band error ends the turn even if the connection stays open.
            ctrl.abort();
            break;
          }
        }
        if (!failure && !timing.firstToken && !sawToolCall) {
          failure = { status: 'error', error: 'The model returned an empty response.' };
        }
      } catch (err) {
        if ((err as Error).name !== 'AbortError') {
          failure = { status: 'error', error: (err as Error).message || 'Request failed' };
        } else if (!failure) {
          // Stop after an upstream error keeps the error, so the turn stays out of context.
          failure = { status: 'aborted' };
        }
      } finally {
        clearTimeout(idleTimer);
        if (slots.held.delete(turnSessionId)) slots.freed += 1;
        if (turn.raf !== null) {
          cancelAnimationFrame(turn.raf);
          turn.raf = null;
        }
        flushDelta(turnSessionId, turn);
        const start = timing.start;
        const end = performance.now();
        const firstToken = timing.firstToken;
        const contentStart = timing.contentStart;
        const tokens = timing.tokens || undefined;
        const finishReason = timing.finishReason;
        const outcome = failure;
        patchSession(turnSessionId, (s) => {
          const last = s.messages[s.messages.length - 1];
          // Cleared mid-stream: leave the session (and its Undo) untouched.
          if (last?.role !== 'assistant') return s;
          const toolCalls = [...(last.toolCalls ?? [])]
            .filter((call): call is ToolCall => Boolean(call))
            .sort((a, b) => (a.index ?? 0) - (b.index ?? 0))
            .map((call, position) => {
              const withId = call.id ? call : { ...call, id: `${last.id}-call-${position}` };
              return resolveToolCall({ ...withId, complete: !outcome }, tools);
            });
          const cleaned: Message = {
            ...last,
            ...(toolCalls.length ? { toolCalls } : {}),
            durationMs: Math.round(end - start),
            ttftMs: firstToken ? Math.round(firstToken - start) : undefined,
            completionTokens: tokens,
            reasoningTokens: timing.reasoningTokens,
            promptTokens: timing.promptTokens,
            cost: timing.cost,
            waiting: false,
            ...(finishReason ? { finishReason } : {}),
            ...(outcome ?? {}),
          };
          if (cleaned.reasoningContent && firstToken) {
            cleaned.reasoningMs = Math.round((contentStart || end) - firstToken);
          } else {
            delete cleaned.reasoningContent;
          }
          return { ...s, messages: [...s.messages.slice(0, -1), cleaned] };
        });
        abortControllersRef.current.delete(turnSessionId);
        setStreamingIds((prev) => {
          const next = new Set(prev);
          next.delete(turnSessionId);
          return next;
        });
      }
    },
    [streamingIds, models, patchSession, flushDelta, scheduleFlush],
  );

  const canSend = !anyShownStreaming && shown.every((s) => s.selectedModelId);
  const send = useCallback(() => {
    const text = input.trim();
    if (!text || !canSend) return;
    for (const s of shown) {
      patchSession(s.id, (current) => ({ ...current, input: '' }));
      void startTurn(s, [...s.messages, { id: messageId(), role: 'user', content: text }]);
    }
  }, [input, canSend, shown, patchSession, startTurn]);

  /** Let the model answer now that the tool results are in the transcript. */
  const continueWithResults = useCallback(() => {
    if (activeStreaming || !session || !modelId) return;
    void startTurn(session, [...msgs]);
  }, [activeStreaming, session, modelId, msgs, startTurn]);

  /** Re-run the last reply: a retry after a failure, a fresh sample otherwise. */
  const regenerate = useCallback(() => {
    const last = msgs[msgs.length - 1];
    if (activeStreaming || last?.role !== 'assistant' || !session) return;
    const sessionId = session.id;
    const snapshot = msgs;
    void startTurn(
      session,
      msgs.slice(0, -1),
      isUsableReply(last)
        ? {
            label: 'Replaced the last reply',
            sessionId,
            restore: () => restoreMessages(sessionId, snapshot, ''),
          }
        : null,
    );
  }, [msgs, activeStreaming, session, restoreMessages, startTurn]);

  /** Have one column answer its last question, in place of a failed reply if it has one. */
  const answerColumn = (id: string) => {
    const column = shown.find((s) => s.id === id);
    if (!column) return;
    const snapshot = column.messages;
    const last = snapshot[snapshot.length - 1];
    void startTurn(
      column,
      last?.role === 'assistant' ? snapshot.slice(0, -1) : snapshot,
      isUsableReply(last)
        ? {
            label: 'Replaced the last reply',
            sessionId: id,
            restore: () => restoreMessages(id, snapshot, ''),
          }
        : null,
    );
  };

  /** Move the last question back into the editor, dropping its reply. */
  const editLast = useCallback(() => {
    if (activeStreaming || !session) return;
    const index = msgs.map((m) => m.role).lastIndexOf('user');
    if (index < 0) return;
    const sessionId = session.id;
    const snapshot = msgs;
    const draft = input;
    const remaining = msgs.slice(0, index);
    setSessions((prev) =>
      prev.map((s) =>
        s.id === sessionId ? { ...s, messages: remaining, input: msgs[index].content } : s,
      ),
    );
    setUndo({
      label: 'Moved your last message back to the editor',
      sessionId,
      restore: () =>
        setSessions((prev) =>
          prev.map((s) =>
            s.id === sessionId && s.messages === remaining
              ? { ...s, messages: snapshot, input: draft }
              : s,
          ),
        ),
    });
    textareaRef.current?.focus();
  }, [msgs, input, activeStreaming, session]);

  const onKey = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') {
      e.preventDefault();
      send();
    }
  };

  if (state.loading) {
    return (
      <div className="flex h-full items-center justify-center">
        <div className="h-6 w-6 animate-spin rounded-full border-2 border-gray-200 border-t-gray-900" />
      </div>
    );
  }

  if (!allowed) {
    return (
      <ProtectedRoute>
        <div className="flex h-full flex-col items-center justify-center gap-4 text-gray-900">
          <h1 className="text-2xl font-semibold">Access Required</h1>
          <p className="text-sm text-gray-500">Your account does not have access to Chat.</p>
          <Link
            href="/dashboard"
            className="inline-flex h-9 items-center rounded-md bg-white px-3.5 text-sm font-medium text-gray-700 shadow-sm ring-1 ring-inset ring-gray-300 transition hover:bg-gray-50 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-gray-400"
          >
            Back to Dashboard
          </Link>
        </div>
      </ProtectedRoute>
    );
  }

  const lastUserIndex = msgs.map((m) => m.role).lastIndexOf('user');
  const query = historySearch.trim().toLowerCase();
  // A comparison is one entry in History, whatever the number of its columns.
  const historyEntries = sessions
    .map((item) => sessionGroup(sessions, item))
    .filter((group, index) => group[0] === sessions[index])
    .map((group) => ({
      group,
      first: group[0],
      title: getSessionTitle(group[0]),
      modelIds: group.map(getSessionModelId).filter(Boolean).join(', '),
      active: group.some((item) => item.id === activeSessionId),
      streaming: group.some((item) => streamingIds.has(item.id)),
    }));
  const filteredEntries = historyEntries.filter(({ title, modelIds }) =>
    `${title} ${modelIds}`.toLowerCase().includes(query),
  );
  const backgroundStreams = historyEntries.filter(
    (entry) => entry.streaming && !entry.active,
  ).length;

  const toolButton =
    'inline-flex h-8 shrink-0 items-center gap-1.5 rounded-md px-2.5 text-[13px] font-medium text-gray-600 transition hover:bg-gray-100 hover:text-gray-900 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-gray-400';
  const iconButton =
    'inline-flex h-8 w-8 items-center justify-center rounded-md text-gray-500 transition hover:bg-gray-100 hover:text-gray-900 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-gray-400';
  const railLabel = 'text-[13px] font-medium text-gray-900';
  const railBlock = 'border-b border-gray-100 px-4 py-5 last:border-b-0';
  const fieldLabel = 'block text-xs font-medium text-gray-600';
  const control =
    'mt-1.5 w-full rounded-lg border border-gray-200 bg-white px-3 py-2 text-sm text-gray-900 outline-none transition placeholder:text-gray-400 hover:border-gray-300 focus:border-gray-400 focus:ring-2 focus:ring-gray-900/5 disabled:opacity-50';
  const sliderLabelRow = 'mb-2 flex items-center justify-between';

  const pageOrigin = typeof window !== 'undefined' ? window.location.origin : '';
  const codeBase =
    branding.exampleApiBase || (isAbsoluteUrl(config.apiBase) ? config.apiBase : pageOrigin);
  // The code is one session's request, so a comparison has none to show.
  const showCode = !branding.exampleHidden && !comparing;
  // Built only while the dialog shows it: it serialises the whole conversation.
  const buildCodeView = () => {
    const typedHistory = input.trim()
      ? [...requestHistory(msgs), { role: 'user' as const, content: input.trim() }]
      : lastRequestHistory(msgs);
    // Nothing to send yet: the snippet shows a sample question and says so,
    // rather than an empty `messages` list described as your own request.
    const isSample = typedHistory.length === 0;
    const text = buildCode(
      codeLang,
      sessionApi,
      codeBase,
      {
        model: modelId || 'your-model-id',
        history: isSample
          ? [{ role: 'user' as const, content: 'Hello! What can you help me with?' }]
          : typedHistory,
        systemPrompt: sysPrompt,
        temperature: temp,
        maxTokens: maxTok,
        reasoningEffort,
        provider: selectedProvider,
        tools: toolDefs,
      },
      branding.exampleApiKeyEnvVar,
    );
    return { text, isSample };
  };
  const codeView = codeOpen ? buildCodeView() : null;
  const copyCode = async () => {
    if (codeView) setCodeCopied(await copyToClipboard(codeView.text));
  };

  return (
    <ProtectedRoute>
      <div className="flex min-h-0 w-full flex-1 flex-col bg-white text-gray-900">
        <h1 className="sr-only">Chat</h1>
        <div className="flex h-12 shrink-0 items-center justify-between gap-2 border-b border-gray-200 px-2 sm:px-3">
          <div className="flex min-w-0 items-center gap-2">
            <button
              ref={settingsButtonRef}
              type="button"
              onClick={() => {
                setHistoryOpen(false);
                setConfigShown(!configShown);
              }}
              aria-expanded={configShown}
              aria-controls="playground-settings"
              aria-label="Configuration"
              className={`${toolButton} ${configShown ? 'bg-gray-100 text-gray-900' : ''}`}
            >
              <svg
                aria-hidden="true"
                className="h-4 w-4"
                fill="none"
                viewBox="0 0 24 24"
                stroke="currentColor"
                strokeWidth={1.5}
                strokeLinecap="round"
                strokeLinejoin="round"
              >
                <path d="M10.5 6h9.75M10.5 6a1.5 1.5 0 1 1-3 0m3 0a1.5 1.5 0 1 0-3 0M3.75 6H7.5m3 12h9.75m-9.75 0a1.5 1.5 0 0 1-3 0m3 0a1.5 1.5 0 0 0-3 0m-3.75 0H7.5m9-6h3.75m-3.75 0a1.5 1.5 0 0 1-3 0m3 0a1.5 1.5 0 0 0-3 0m-9.75 0h9.75" />
              </svg>
              <span className="hidden sm:inline">Configuration</span>
            </button>
            <span aria-hidden="true" className="h-4 w-px shrink-0 bg-gray-200" />
            <p className="min-w-0 truncate text-[13px] text-gray-500">
              {session ? getSessionTitle(session) : 'New session'}
            </p>
          </div>
          <div className="flex shrink-0 items-center gap-0.5">
            <button
              type="button"
              aria-label="New chat"
              onClick={() => {
                newSession();
                setHistoryOpen(false);
                closeConfigDrawer();
                textareaRef.current?.focus();
              }}
              className={toolButton}
            >
              <svg
                aria-hidden="true"
                className="h-4 w-4"
                fill="none"
                viewBox="0 0 24 24"
                stroke="currentColor"
                strokeWidth={1.5}
                strokeLinecap="round"
              >
                <path d="M12 5v14M5 12h14" />
              </svg>
              <span className="hidden sm:inline">New chat</span>
            </button>
            <button
              type="button"
              aria-label={comparing ? 'New comparison' : 'Compare'}
              title="Send one message to several models side by side"
              disabled={models.length === 0}
              onClick={() => {
                startComparison();
                setHistoryOpen(false);
                closeConfigDrawer();
                textareaRef.current?.focus();
              }}
              className={`${toolButton} disabled:opacity-40`}
            >
              <svg
                aria-hidden="true"
                className="h-4 w-4"
                fill="none"
                viewBox="0 0 24 24"
                stroke="currentColor"
                strokeWidth={1.5}
                strokeLinejoin="round"
              >
                <path d="M4 5h6v14H4zM14 5h6v14h-6z" />
              </svg>
              <span className="hidden sm:inline">{comparing ? 'New comparison' : 'Compare'}</span>
            </button>
            <button
              ref={historyButtonRef}
              type="button"
              aria-label="History"
              aria-describedby={backgroundStreams > 0 ? 'background-generations' : undefined}
              aria-expanded={historyOpen}
              aria-controls="playground-history"
              onClick={() => {
                setHistoryOpen((value) => !value);
                setHistorySearch('');
                closeConfigDrawer();
              }}
              className={`${toolButton} ${historyOpen ? 'bg-gray-100 text-gray-900' : ''}`}
            >
              <svg
                aria-hidden="true"
                className="h-4 w-4"
                fill="none"
                viewBox="0 0 24 24"
                stroke="currentColor"
                strokeWidth={1.5}
                strokeLinecap="round"
                strokeLinejoin="round"
              >
                <path d="M3 11a9 9 0 1 1 2.6 7M3 5v6h6M12 7v5l3 2" />
              </svg>
              <span className="hidden sm:inline">History</span>
              {backgroundStreams > 0 && (
                <span id="background-generations" className="flex items-center">
                  <span
                    aria-hidden="true"
                    className="h-1.5 w-1.5 animate-pulse rounded-full bg-emerald-500"
                  />
                  <span className="sr-only">
                    {backgroundStreams === 1
                      ? '1 session is generating in the background'
                      : `${backgroundStreams} sessions are generating in the background`}
                  </span>
                </span>
              )}
            </button>
            {showCode && (
              <button
                ref={codeButtonRef}
                type="button"
                aria-label="View code"
                onClick={() => {
                  setCodeCopied(false);
                  setHistoryOpen(false);
                  closeConfigDrawer();
                  setCodeOpen(true);
                }}
                className={toolButton}
              >
                <svg
                  aria-hidden="true"
                  className="h-4 w-4"
                  fill="none"
                  viewBox="0 0 24 24"
                  stroke="currentColor"
                  strokeWidth={1.5}
                  strokeLinecap="round"
                  strokeLinejoin="round"
                >
                  <path d="M8 6l-5 6 5 6M16 6l5 6-5 6" />
                </svg>
                <span className="hidden sm:inline">View code</span>
              </button>
            )}
          </div>
        </div>

        <div className="relative flex min-h-0 flex-1 overflow-hidden">
          {configDrawerOpen && (
            <div
              aria-hidden="true"
              onClick={closeConfigDrawer}
              className="fixed inset-0 !m-0 z-30 bg-black/40"
            />
          )}
          <aside
            ref={settingsRef}
            id="playground-settings"
            aria-label="Configuration"
            className={
              widePanel
                ? `w-80 shrink-0 flex-col border-r border-gray-200 bg-white ${configShown ? 'flex' : 'hidden'}`
                : `fixed inset-y-0 left-0 z-40 flex w-[85vw] max-w-xs flex-col border-r border-gray-200 bg-white shadow-2xl duration-200 motion-reduce:transition-none ${
                    configShown
                      ? 'visible translate-x-0 transition-transform'
                      : 'invisible -translate-x-full transition-[transform,visibility]'
                  }`
            }
          >
            {!widePanel && (
              <div className="flex h-14 shrink-0 items-center justify-between border-b border-gray-100 pl-4 pr-2">
                <span className="text-sm font-semibold text-gray-900">Configuration</span>
                <button
                  ref={settingsCloseRef}
                  type="button"
                  onClick={() => {
                    closeConfigDrawer();
                    settingsButtonRef.current?.focus();
                  }}
                  aria-label="Close configuration"
                  className={iconButton}
                >
                  <svg
                    aria-hidden="true"
                    className="h-4 w-4"
                    fill="none"
                    viewBox="0 0 24 24"
                    stroke="currentColor"
                    strokeWidth={1.75}
                    strokeLinecap="round"
                  >
                    <path d="M6 6l12 12M18 6L6 18" />
                  </svg>
                </button>
              </div>
            )}
            <div className="min-h-0 flex-1 overflow-y-auto pb-6">
              {comparing && (
                <p className="border-b border-gray-100 px-4 py-3 text-xs text-gray-500">
                  {`For column ${shown.findIndex((s) => s.id === activeSessionId) + 1} only.`}
                </p>
              )}
              <section className={railBlock}>
                <label htmlFor="playground-system" className={railLabel}>
                  System prompt
                </label>
                <textarea
                  id="playground-system"
                  value={sysPrompt}
                  onChange={(e) => patch((s) => ({ ...s, systemPrompt: e.target.value }))}
                  placeholder="You are a research assistant..."
                  rows={6}
                  disabled={activeStreaming}
                  className={`${control} mt-2 min-h-[10rem] resize-y leading-6`}
                />
              </section>
              <section className={railBlock}>
                <label htmlFor="playground-model" className={railLabel}>
                  Model
                </label>
                <div className="mt-2">
                  <ModelPicker
                    key={activeSessionId}
                    id="playground-model"
                    models={models}
                    value={modelId}
                    onChange={(newId) => patch((s) => withModel(s, newId, models))}
                    disabled={activeStreaming}
                    loading={modelsLoading}
                    emptyLabel={modelsError ? 'Models unavailable' : undefined}
                  />
                </div>
                {modelsError && !modelsLoading && (
                  <div className="mt-2 flex items-start justify-between gap-2 rounded-lg border border-red-200 bg-red-50 px-2.5 py-2 text-[11px] text-red-700">
                    <span className="min-w-0 break-words">
                      Couldn&apos;t load models: {modelsError}
                    </span>
                    <button
                      type="button"
                      onClick={loadModels}
                      className="shrink-0 font-medium underline-offset-2 hover:underline"
                    >
                      Retry
                    </button>
                  </div>
                )}

                <div className="mt-4">
                  <label htmlFor="playground-api" className={fieldLabel}>
                    API
                  </label>
                  <Select
                    id="playground-api"
                    size="lg"
                    className="mt-1.5 w-full"
                    value={sessionApi}
                    onValueChange={(value) => patch((s) => ({ ...s, api: value as PlaygroundApi }))}
                    disabled={activeStreaming}
                    options={API_OPTIONS}
                  />
                  <p className="mt-1.5 text-[11px] leading-4 text-gray-500">
                    Request format. View code shows the same call.
                  </p>
                </div>

                {modelProviders.length > 1 && (
                  <div className="mt-4">
                    <label htmlFor="playground-provider" className={fieldLabel}>
                      Provider
                    </label>
                    <Select
                      id="playground-provider"
                      size="lg"
                      className="mt-1.5 w-full"
                      value={sessionApi === 'chat' ? (selectedProvider ?? '') : ''}
                      onValueChange={(value) =>
                        patch((s) => ({
                          ...s,
                          selectedProvider: value || null,
                        }))
                      }
                      disabled={activeStreaming || sessionApi !== 'chat'}
                      options={[
                        { value: '', label: 'Auto' },
                        ...modelProviders.map((p) => ({ value: p.id, label: p.name })),
                      ]}
                    />
                  </div>
                )}
              </section>

              {/* The gateway calls MCP servers for internal users only. */}
              {!comparing && hasRole(state.user?.role, 'internal') && (
                <section className={railBlock}>
                  <span className={railLabel}>Tools (MCP)</span>
                  {sessionServers.map((server) => (
                    <div key={server.id} className="mt-2 rounded-lg border border-gray-200 p-2">
                      <div className="flex items-center justify-between gap-2">
                        <span className="min-w-0">
                          <span
                            className="block truncate text-[11px] text-gray-600"
                            title={server.url}
                          >
                            {server.url}
                          </span>
                          {server.description && (
                            <span className="block break-words text-[11px] leading-4 text-gray-500">
                              {server.description}
                            </span>
                          )}
                        </span>
                        <button
                          type="button"
                          onClick={() => removeMcpServer(server.id)}
                          disabled={activeStreaming}
                          aria-label={`Remove ${server.url}`}
                          className="shrink-0 text-gray-400 transition hover:text-gray-800 disabled:opacity-40"
                        >
                          ×
                        </button>
                      </div>
                      {server.tools.length === 0 ? (
                        <p className="mt-1 text-[11px] text-gray-500">No tools published.</p>
                      ) : (
                        <ul className="mt-1.5 space-y-1">
                          {server.tools.map((tool) => {
                            const picked = sessionTools.some(
                              (pick) => pick.serverId === server.id && pick.name === tool.name,
                            );
                            return (
                              <li key={tool.name}>
                                <label className="flex items-start gap-2 text-[12px] text-gray-700">
                                  <input
                                    type="checkbox"
                                    checked={picked}
                                    onChange={() => toggleMcpTool(server.id, tool.name)}
                                    disabled={activeStreaming}
                                    className="mt-0.5 accent-crimson"
                                  />
                                  <span className="min-w-0">
                                    <span className="font-medium">{tool.name}</span>
                                    {tool.description && (
                                      <span className="block break-words text-[11px] leading-4 text-gray-500">
                                        {tool.description}
                                      </span>
                                    )}
                                  </span>
                                </label>
                              </li>
                            );
                          })}
                        </ul>
                      )}
                    </div>
                  ))}
                  <button
                    ref={mcpAddRef}
                    type="button"
                    onClick={() => setMcpDialogOpen(true)}
                    disabled={activeStreaming}
                    aria-haspopup="dialog"
                    className="mt-2 w-full rounded-lg border border-dashed border-gray-300 px-3 py-2 text-[13px] font-medium text-gray-600 transition hover:border-gray-400 hover:text-gray-900 disabled:opacity-40"
                  >
                    + Add MCP server
                  </button>
                  <p className="mt-1.5 text-[11px] leading-4 text-gray-500">
                    Selected tools are sent with each turn. Run a tool call in the transcript to add
                    its result.
                  </p>
                </section>
              )}

              <section className={railBlock}>
                <span className={railLabel}>Parameters</span>
                <div className="mt-3">
                  <div className={sliderLabelRow}>
                    <label htmlFor="playground-temperature" className={fieldLabel}>
                      Temperature
                    </label>
                    <span className="rounded bg-gray-100 px-1.5 py-0.5 text-[11px] tabular-nums text-gray-600">
                      {temp.toFixed(1)}
                    </span>
                  </div>
                  <input
                    id="playground-temperature"
                    type="range"
                    min="0"
                    max="2"
                    step="0.1"
                    value={temp}
                    onChange={(e) =>
                      patch((s) => ({ ...s, temperature: parseFloat(e.target.value) }))
                    }
                    disabled={activeStreaming}
                    className="h-1.5 w-full cursor-pointer appearance-none rounded-full bg-gray-200 accent-crimson disabled:opacity-50"
                  />
                </div>

                <div className="mt-4">
                  <div className={sliderLabelRow}>
                    <label htmlFor="playground-max-tokens" className={fieldLabel}>
                      Max tokens
                    </label>
                    <span className="rounded bg-gray-100 px-1.5 py-0.5 text-[11px] tabular-nums text-gray-600">
                      {maxTok}
                    </span>
                  </div>
                  <input
                    id="playground-max-tokens"
                    type="range"
                    min="256"
                    max="32768"
                    step="256"
                    value={maxTok}
                    onChange={(e) =>
                      patch((s) => ({ ...s, maxTokens: parseInt(e.target.value, 10) }))
                    }
                    disabled={activeStreaming}
                    className="h-1.5 w-full cursor-pointer appearance-none rounded-full bg-gray-200 accent-crimson disabled:opacity-50"
                  />
                </div>

                {(reasoningEfforts.length > 0 || defaultEffort) && (
                  <div className="mt-4">
                    <label htmlFor="playground-reasoning-effort" className={fieldLabel}>
                      Reasoning effort
                    </label>
                    <Select
                      id="playground-reasoning-effort"
                      size="lg"
                      className="mt-1.5 w-full"
                      value={reasoningEffort ?? ''}
                      onValueChange={(value) =>
                        patch((s) => ({ ...s, reasoningEffort: value || null }))
                      }
                      disabled={activeStreaming}
                      options={[
                        {
                          value: '',
                          label: defaultEffort ? `Auto (${effortLabel(defaultEffort)})` : 'Auto',
                        },
                        ...reasoningEfforts.map((effort) => ({
                          value: effort,
                          label: effortLabel(effort),
                        })),
                      ]}
                    />
                    {!reasoningEffort &&
                      defaultEffort &&
                      !reasoningEfforts.includes(defaultEffort) && (
                        <p role="status" className="mt-1.5 text-xs text-amber-700">
                          The default is temporarily unavailable.{' '}
                          {reasoningEfforts.length
                            ? 'Choose another level or retry later.'
                            : 'Retry later.'}
                        </p>
                      )}
                  </div>
                )}
              </section>
            </div>

            {!comparing && (
              <div className="border-t border-gray-100 p-3">
                <button
                  type="button"
                  onClick={resetSession}
                  className="w-full rounded-lg border border-gray-200 px-3 py-2 text-[13px] font-medium text-gray-600 transition hover:border-gray-300 hover:text-gray-900"
                >
                  Clear conversation
                </button>
              </div>
            )}
          </aside>

          <section className="flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden bg-white">
            {comparing ? (
              <CompareView
                key={session.compareId}
                columns={shown}
                models={models}
                streamingIds={streamingIds}
                activeId={activeSessionId}
                settingsShown={configShown}
                onSelect={setActiveSessionId}
                onModelChange={(id, newId) => patchSession(id, (s) => withModel(s, newId, models))}
                onSettings={(id) => {
                  setHistoryOpen(false);
                  setColumnConfigOpen(!(configShown && id === activeSessionId));
                  setActiveSessionId(id);
                }}
                onStop={(id) => abortControllersRef.current.get(id)?.abort()}
                onAnswer={answerColumn}
                onContinue={continueColumn}
                onRemove={(id) =>
                  deleteSessions(
                    shown.filter((s) => s.id === id),
                    'Removed a column',
                  )
                }
                onAdd={addColumn}
              />
            ) : (
              <section
                ref={chatRef}
                onScroll={onChatScroll}
                aria-label="Conversation"
                className="min-h-0 flex-1 overflow-y-auto px-4 py-6 sm:px-8 sm:py-8"
              >
                {msgs.length === 0 ? (
                  <div className="flex h-full items-center justify-center">
                    <div className="max-w-md text-center">
                      <div className="mx-auto mb-5 flex h-14 w-14 items-center justify-center rounded-2xl border border-gray-200 bg-gray-50">
                        <svg
                          aria-hidden="true"
                          className="h-6 w-6 text-gray-400"
                          fill="none"
                          viewBox="0 0 24 24"
                          stroke="currentColor"
                        >
                          <path
                            strokeLinecap="round"
                            strokeLinejoin="round"
                            strokeWidth={1.5}
                            d="M8 9l3 3-3 3m5 0h3M5 20h14a2 2 0 002-2V6a2 2 0 00-2-2H5a2 2 0 00-2 2v12a2 2 0 002 2z"
                          />
                        </svg>
                      </div>
                      <h2 className="text-lg font-semibold tracking-tight text-gray-900">
                        Start a conversation
                      </h2>
                      <p className="mx-auto mt-1.5 max-w-xs text-sm leading-6 text-gray-500">
                        {model
                          ? `You are talking to ${model.name}. Type a message below to begin.`
                          : 'Choose a model in Configuration, then type a message below.'}
                      </p>
                      {!configShown && (
                        <button
                          type="button"
                          onClick={() => {
                            setHistoryOpen(false);
                            setConfigShown(true);
                          }}
                          className="mt-4 rounded-lg border border-gray-300 px-3 py-2 text-sm font-medium text-gray-600 transition hover:border-gray-400 hover:text-gray-900"
                        >
                          Open configuration
                        </button>
                      )}
                    </div>
                  </div>
                ) : (
                  <div className="mx-auto max-w-3xl space-y-7">
                    {msgs.map((msg, i) => {
                      const isUser = msg.role === 'user';
                      const isLast = i === msgs.length - 1;
                      const isStreamingThis = activeStreaming && isLast && !isUser;
                      const isWaiting =
                        isStreamingThis &&
                        !msg.content &&
                        !msg.reasoningContent &&
                        !msg.toolCalls?.length &&
                        !msg.status;
                      const copied = copyState?.id === msg.id ? copyState : null;
                      const hasReasoning = !!msg.reasoningContent;
                      const isThinkingExpanded = expandedThinking.has(msg.id);
                      const isRoutingExpanded = expandedRouting.has(msg.id);
                      const rate = decodeRate(msg);
                      const note = finishNote(msg);
                      const canRetry = !isUser && isLast && !activeStreaming;
                      const canEdit = isUser && i === lastUserIndex && !activeStreaming;

                      return (
                        <div key={msg.id} className="group">
                          <div
                            className={`mb-1.5 flex items-center gap-3 ${isUser ? 'justify-end' : 'justify-between'}`}
                          >
                            <div className="flex min-w-0 items-center gap-2">
                              {!isUser && (
                                <span className="flex h-6 w-6 shrink-0 items-center justify-center rounded-full bg-gray-900 text-[10px] font-semibold text-white">
                                  AI
                                </span>
                              )}
                              <span
                                className="truncate text-[13px] font-medium text-gray-700"
                                title={isUser ? 'You' : msg.modelName || model?.name || 'Assistant'}
                              >
                                {isUser ? 'You' : msg.modelName || model?.name || 'Assistant'}
                              </span>
                              {!isUser && msg.routing && (
                                <button
                                  type="button"
                                  onClick={() => toggleIn(setExpandedRouting, msg.id)}
                                  aria-expanded={isRoutingExpanded}
                                  className={`truncate rounded px-1.5 py-0.5 text-[11px] font-medium transition ${
                                    msg.routing.fallback
                                      ? 'bg-amber-50 text-amber-700'
                                      : 'bg-gray-100 text-gray-500 hover:text-gray-700'
                                  }`}
                                  title={routingLines(msg.routing).join('\n')}
                                >
                                  {msg.routing.fallback ? '↳ ' : ''}
                                  {msg.routing.endpointId}
                                </button>
                              )}
                            </div>
                            <div className="flex shrink-0 items-center gap-1.5">
                              {!isUser && msg.durationMs != null && !isStreamingThis && (
                                <span className="hidden text-[11px] tabular-nums text-gray-500 sm:inline">
                                  {msg.ttftMs != null && `${msg.ttftMs}ms TTFT · `}
                                  {rate != null && `${rate.toFixed(1)} tok/s · `}
                                  {formatDuration(msg.durationMs)}
                                </span>
                              )}
                            </div>
                          </div>
                          {!isUser && msg.routing && isRoutingExpanded && (
                            <ul className="mb-2 space-y-0.5 rounded-lg border border-gray-200 bg-gray-50 px-3 py-2 font-mono text-[11px] leading-5 text-gray-600">
                              {routingLines(msg.routing).map((line) => (
                                <li key={line} className="break-all">
                                  {line}
                                </li>
                              ))}
                            </ul>
                          )}
                          <div
                            className={
                              isUser
                                ? 'ml-auto w-fit max-w-[85%] rounded-2xl rounded-tr-md bg-gray-100 px-4 py-2.5 text-sm leading-7 text-gray-800'
                                : 'text-sm leading-7 text-gray-800'
                            }
                          >
                            {isWaiting ? (
                              <div className="flex items-center gap-2.5 text-gray-500">
                                <span className="inline-block h-3.5 w-3.5 animate-spin rounded-full border-2 border-gray-200 border-t-gray-900" />
                                <span className="text-xs">Waiting for the first token...</span>
                              </div>
                            ) : (
                              <>
                                {hasReasoning && (
                                  <div className="mb-3">
                                    <button
                                      type="button"
                                      onClick={() => toggleIn(setExpandedThinking, msg.id)}
                                      aria-expanded={isThinkingExpanded}
                                      className="flex items-center gap-1.5 text-xs text-gray-500 transition hover:text-gray-800"
                                    >
                                      <svg
                                        aria-hidden="true"
                                        className={`h-3 w-3 transition-transform ${isThinkingExpanded ? 'rotate-90' : ''}`}
                                        fill="none"
                                        viewBox="0 0 24 24"
                                        stroke="currentColor"
                                      >
                                        <path
                                          strokeLinecap="round"
                                          strokeLinejoin="round"
                                          strokeWidth={2}
                                          d="M9 5l7 7-7 7"
                                        />
                                      </svg>
                                      <span>
                                        {isStreamingThis && !msg.content
                                          ? 'Thinking...'
                                          : msg.reasoningMs != null
                                            ? `Thought for ${formatDuration(msg.reasoningMs)}`
                                            : 'Reasoning'}
                                      </span>
                                    </button>
                                    {isThinkingExpanded && (
                                      <div className="mt-2 rounded-lg border border-gray-200 bg-gray-50 px-4 py-3 text-xs leading-6 text-gray-600 whitespace-pre-wrap">
                                        {msg.reasoningContent}
                                      </div>
                                    )}
                                  </div>
                                )}
                                {isUser ? (
                                  <div className="whitespace-pre-wrap">{msg.content}</div>
                                ) : (
                                  msg.content && <Markdown text={msg.content} />
                                )}
                                {!isUser && msg.toolCalls?.length ? (
                                  <div className="mt-3 space-y-2">
                                    {msg.toolCalls.map((call, callIndex) => (
                                      <div
                                        key={`${msg.id}-${callIndex}`}
                                        className="rounded-lg border border-gray-200 bg-gray-50 px-3 py-2"
                                      >
                                        <div className="flex flex-wrap items-center justify-between gap-2">
                                          <span className="font-mono text-[12px] font-medium text-gray-800">
                                            {call.name || 'tool call'}
                                          </span>
                                          {call.status === 'done' ? (
                                            <span className="text-[11px] text-emerald-600">
                                              Result
                                            </span>
                                          ) : call.status === 'error' ? (
                                            <span className="flex items-center gap-2">
                                              <span className="text-[11px] text-red-600">
                                                Failed
                                              </span>
                                              {call.complete && serverFor(call, sessionServers) && (
                                                <button
                                                  type="button"
                                                  onClick={() =>
                                                    void runToolCall(msg.id, callIndex)
                                                  }
                                                  disabled={activeStreaming}
                                                  className="rounded border border-gray-300 px-2 py-0.5 text-[11px] font-medium text-gray-600 transition hover:border-gray-400 hover:text-gray-900 disabled:opacity-40"
                                                >
                                                  Retry
                                                </button>
                                              )}
                                            </span>
                                          ) : call.status === 'running' ? (
                                            <span className="text-[11px] text-gray-500">
                                              Running...
                                            </span>
                                          ) : call.complete && serverFor(call, sessionServers) ? (
                                            <button
                                              type="button"
                                              onClick={() => void runToolCall(msg.id, callIndex)}
                                              disabled={activeStreaming}
                                              className="rounded border border-gray-300 px-2 py-0.5 text-[11px] font-medium text-gray-600 transition hover:border-gray-400 hover:text-gray-900 disabled:opacity-40"
                                            >
                                              Run
                                            </button>
                                          ) : serverFor(call, sessionServers) ? (
                                            <span className="text-[11px] text-gray-500">
                                              Incomplete
                                            </span>
                                          ) : (
                                            <span className="text-[11px] text-gray-500">
                                              No matching MCP server
                                            </span>
                                          )}
                                        </div>
                                        <pre className="mt-1.5 overflow-x-auto whitespace-pre-wrap break-words font-mono text-[11px] leading-5 text-gray-700">
                                          {call.arguments || '{}'}
                                        </pre>
                                        {call.status === 'done' && call.result !== undefined && (
                                          <pre className="mt-2 overflow-x-auto whitespace-pre-wrap break-words rounded border border-gray-200 bg-white px-2 py-1.5 font-mono text-[11px] leading-5 text-gray-700">
                                            {call.result}
                                          </pre>
                                        )}
                                        {call.error && call.status === 'error' && (
                                          <p className="mt-1.5 break-words text-[11px] text-red-600">
                                            {call.error}
                                          </p>
                                        )}
                                      </div>
                                    ))}
                                    {isLast &&
                                      !activeStreaming &&
                                      msg.toolCalls.some(
                                        (call) =>
                                          (call.status === 'done' || call.status === 'error') &&
                                          (call.result !== undefined || call.error !== undefined),
                                      ) && (
                                        <button
                                          type="button"
                                          onClick={continueWithResults}
                                          className="rounded-lg border border-gray-200 px-3 py-1.5 text-[12px] font-medium text-gray-600 transition hover:border-gray-300 hover:text-gray-900"
                                        >
                                          Continue with results
                                        </button>
                                      )}
                                  </div>
                                ) : null}
                                {msg.status === 'error' && (
                                  <div className="mt-3 rounded-lg border border-red-200 bg-red-50 px-3 py-2 text-xs leading-5 text-red-700">
                                    <p className="break-words">{`Error: ${msg.error}`}</p>
                                    <p className="mt-0.5 text-red-600/70">
                                      This turn is left out of the context for later messages.
                                    </p>
                                  </div>
                                )}
                                {msg.status === 'aborted' && (
                                  <p className="mt-2 text-xs text-gray-500">
                                    {msg.content
                                      ? 'Stopped. The partial reply is kept as context.'
                                      : 'Stopped before any output.'}
                                  </p>
                                )}
                                {note && (
                                  <div className="mt-3 rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-xs leading-5 text-amber-700">
                                    {note}
                                  </div>
                                )}
                              </>
                            )}
                          </div>
                          <div
                            className={`mt-1 flex items-center gap-1 ${isUser ? 'justify-end' : 'justify-start'}`}
                          >
                            {canEdit && (
                              <button
                                type="button"
                                onClick={editLast}
                                className={`inline-flex h-8 items-center rounded px-2 text-[11px] text-gray-500 transition hover:bg-gray-100 hover:text-gray-900 ${REVEAL_ON_HOVER}`}
                              >
                                Edit
                              </button>
                            )}
                            {canRetry && (
                              <button
                                type="button"
                                onClick={regenerate}
                                disabled={!modelId}
                                className={`inline-flex h-8 items-center rounded px-2 text-[11px] transition hover:bg-gray-100 disabled:opacity-40 ${
                                  msg.status || note
                                    ? 'text-gray-700 hover:text-gray-900'
                                    : `text-gray-500 hover:text-gray-900 ${REVEAL_ON_HOVER}`
                                }`}
                              >
                                {msg.status ? 'Retry' : 'Regenerate'}
                              </button>
                            )}
                            {msg.content && !isStreamingThis && (
                              <button
                                type="button"
                                onClick={() => void handleCopy(msg.content, msg.id)}
                                className={`inline-flex h-8 w-8 items-center justify-center rounded text-gray-500 transition hover:bg-gray-100 hover:text-gray-700 ${REVEAL_ON_HOVER}`}
                                title={
                                  copied
                                    ? copied.ok
                                      ? 'Copied'
                                      : 'Copy failed'
                                    : 'Copy to clipboard'
                                }
                                aria-label={
                                  copied ? (copied.ok ? 'Copied' : 'Copy failed') : 'Copy message'
                                }
                              >
                                {copied?.ok ? (
                                  <svg
                                    aria-hidden="true"
                                    className="h-3.5 w-3.5 text-green-600"
                                    fill="none"
                                    viewBox="0 0 24 24"
                                    stroke="currentColor"
                                  >
                                    <path
                                      strokeLinecap="round"
                                      strokeLinejoin="round"
                                      strokeWidth={2}
                                      d="M5 13l4 4L19 7"
                                    />
                                  </svg>
                                ) : copied ? (
                                  <svg
                                    aria-hidden="true"
                                    className="h-3.5 w-3.5 text-red-500"
                                    fill="none"
                                    viewBox="0 0 24 24"
                                    stroke="currentColor"
                                  >
                                    <path
                                      strokeLinecap="round"
                                      strokeLinejoin="round"
                                      strokeWidth={2}
                                      d="M6 18L18 6M6 6l12 12"
                                    />
                                  </svg>
                                ) : (
                                  <svg
                                    aria-hidden="true"
                                    className="h-3.5 w-3.5"
                                    fill="none"
                                    viewBox="0 0 24 24"
                                    stroke="currentColor"
                                  >
                                    <path
                                      strokeLinecap="round"
                                      strokeLinejoin="round"
                                      strokeWidth={2}
                                      d="M8 16H6a2 2 0 01-2-2V6a2 2 0 012-2h8a2 2 0 012 2v2m-6 12h8a2 2 0 002-2v-8a2 2 0 00-2-2h-8a2 2 0 00-2 2v8a2 2 0 002 2z"
                                    />
                                  </svg>
                                )}
                              </button>
                            )}
                          </div>
                        </div>
                      );
                    })}
                  </div>
                )}
              </section>
            )}

            <div className="relative shrink-0 px-4 pb-4 sm:px-6">
              {showJump && msgs.length > 0 && !comparing && (
                <button
                  type="button"
                  onClick={() => scrollDown('smooth', true)}
                  className="absolute bottom-full right-4 mb-3 rounded-full border border-gray-200 bg-white/95 px-3 py-1.5 text-xs font-medium text-gray-700 shadow-lg transition hover:border-gray-300 hover:text-gray-900 sm:right-6"
                >
                  ↓ Jump to latest
                </button>
              )}
              <div className="mx-auto max-w-3xl">
                {undo && (
                  <div
                    role="status"
                    className="mb-3 flex items-center justify-between gap-3 rounded-lg border border-gray-200 bg-gray-50 px-3 py-2 text-xs text-gray-700"
                  >
                    <span className="min-w-0 truncate">{undo.label}</span>
                    <div className="flex shrink-0 items-center gap-3">
                      <button
                        type="button"
                        disabled={undoPaused}
                        onClick={() => {
                          undo.restore();
                          setUndo(null);
                        }}
                        className="font-medium text-crimson hover:opacity-80 disabled:opacity-40"
                      >
                        Undo
                      </button>
                      <button
                        type="button"
                        onClick={() => setUndo(null)}
                        aria-label="Dismiss"
                        className="text-gray-500 hover:text-gray-800"
                      >
                        ×
                      </button>
                    </div>
                  </div>
                )}
                <div className="rounded-[20px] border border-gray-200 bg-white p-2 shadow-sm transition focus-within:border-gray-300 focus-within:ring-2 focus-within:ring-gray-900/5">
                  <textarea
                    ref={textareaRef}
                    value={input}
                    onChange={handleInputChange}
                    onKeyDown={onKey}
                    aria-label="Message"
                    placeholder="Type a message... (Ctrl+Enter to send)"
                    rows={1}
                    className="max-h-[200px] min-h-[48px] w-full resize-none bg-transparent px-3 py-2.5 text-sm leading-6 text-gray-900 outline-none placeholder:text-gray-400"
                  />
                  <div className="flex items-center justify-between gap-3 px-1.5 pb-0.5 pt-1">
                    <div className="flex min-w-0 items-center gap-1.5 overflow-hidden">
                      {comparing ? (
                        <SendCost columns={shown} />
                      ) : (
                        <>
                          <span className="max-w-[10rem] truncate rounded-md bg-gray-100 px-2 py-0.5 text-[11px] font-medium text-gray-600">
                            {model ? model.name : modelsLoading ? 'Loading...' : 'No model'}
                          </span>
                          {selectedProvider && sessionApi === 'chat' && (
                            <span className="hidden max-w-[8rem] truncate rounded-md bg-gray-100 px-2 py-0.5 text-[11px] text-gray-500 sm:inline">
                              {selectedProvider}
                            </span>
                          )}
                          <span className="hidden rounded-md bg-gray-100 px-2 py-0.5 text-[11px] tabular-nums text-gray-500 sm:inline">
                            temp {temp.toFixed(1)}
                          </span>
                          <span className="hidden rounded-md bg-gray-100 px-2 py-0.5 text-[11px] tabular-nums text-gray-500 md:inline">
                            max {maxTok}
                          </span>
                          {sysPrompt.trim() && (
                            <span className="hidden rounded-md bg-gray-100 px-2 py-0.5 text-[11px] text-gray-500 md:inline">
                              instructions
                            </span>
                          )}
                        </>
                      )}
                    </div>
                    <div className="flex shrink-0 items-center gap-2">
                      {anyShownStreaming && (
                        <button
                          type="button"
                          onClick={() => {
                            for (const s of shown) abortControllersRef.current.get(s.id)?.abort();
                          }}
                          className="rounded-full border border-gray-300 px-3 py-1.5 text-[11px] font-medium text-gray-600 transition hover:border-gray-400 hover:text-gray-900"
                        >
                          {comparing ? 'Stop all' : 'Stop'}
                        </button>
                      )}
                      <button
                        type="button"
                        onClick={send}
                        disabled={!canSend || !input.trim()}
                        aria-label={anyShownStreaming ? 'Sending...' : 'Send'}
                        className="inline-flex h-9 w-9 items-center justify-center rounded-full bg-gray-900 text-white transition hover:bg-black disabled:opacity-30"
                      >
                        <svg
                          aria-hidden="true"
                          className="h-4 w-4"
                          fill="none"
                          viewBox="0 0 24 24"
                          stroke="currentColor"
                        >
                          <path
                            strokeLinecap="round"
                            strokeLinejoin="round"
                            strokeWidth={2}
                            d="M12 19V5m0 0l-6 6m6-6l6 6"
                          />
                        </svg>
                      </button>
                    </div>
                  </div>
                </div>
                <p className="mt-2 text-center text-[11px] text-gray-500">
                  Responses are generated by the selected {comparing ? 'models' : 'model'} and may
                  be inaccurate.
                </p>
              </div>
            </div>
          </section>

          {historyOpen && (
            <>
              <div
                aria-hidden="true"
                onClick={closeHistory}
                className="absolute inset-0 z-20 bg-black/40"
              />
              <aside
                ref={historyRef}
                id="playground-history"
                role="dialog"
                aria-modal="true"
                aria-label="History"
                className="absolute inset-y-0 right-0 z-30 flex w-80 max-w-[calc(100%-2.5rem)] flex-col border-l border-gray-200 bg-white shadow-xl"
              >
                <div className="flex h-12 shrink-0 items-center justify-between pl-4 pr-2">
                  <h2 className="text-sm font-semibold text-gray-900">History</h2>
                  <button
                    type="button"
                    aria-label="Close history"
                    onClick={closeHistory}
                    className={iconButton}
                  >
                    <svg
                      aria-hidden="true"
                      className="h-4 w-4"
                      fill="none"
                      viewBox="0 0 24 24"
                      stroke="currentColor"
                      strokeWidth={1.75}
                      strokeLinecap="round"
                    >
                      <path d="M6 6l12 12M18 6L6 18" />
                    </svg>
                  </button>
                </div>
                <div className="px-3 pb-2">
                  <input
                    ref={historySearchRef}
                    type="search"
                    aria-label="Search sessions"
                    placeholder="Search by title or model"
                    value={historySearch}
                    onChange={(event) => setHistorySearch(event.target.value)}
                    className="w-full rounded-lg border border-gray-200 bg-white px-3 py-2 text-[13px] text-gray-900 outline-none transition placeholder:text-gray-400 hover:border-gray-300 focus:border-gray-400 focus:ring-2 focus:ring-gray-900/5"
                  />
                </div>
                <div className="min-h-0 flex-1 space-y-0.5 overflow-y-auto px-3 pb-3">
                  {filteredEntries.length === 0 && (
                    <p className="px-2.5 py-4 text-xs text-gray-500">No matching sessions.</p>
                  )}
                  {filteredEntries.map(
                    ({ group, first: s, title, modelIds, active, streaming }) => (
                      <div
                        key={s.id}
                        className={`group relative rounded-lg transition ${
                          active
                            ? 'bg-gray-100 text-gray-900'
                            : 'text-gray-600 hover:bg-gray-50 hover:text-gray-900'
                        }`}
                      >
                        <button
                          type="button"
                          onClick={() => {
                            if (!active) switchSession(s.id);
                            setHistoryOpen(false);
                            textareaRef.current?.focus();
                          }}
                          aria-current={active ? 'true' : undefined}
                          className="w-full rounded-lg px-2.5 py-2.5 pr-8 text-left focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-gray-400"
                        >
                          <div className="flex items-center gap-2">
                            <span className="min-w-0 flex-1 truncate text-[13px] font-medium">
                              {title}
                            </span>
                            {streaming && (
                              <span className="flex shrink-0 items-center">
                                <span
                                  aria-hidden="true"
                                  className="h-1.5 w-1.5 animate-pulse rounded-full bg-emerald-500"
                                />
                                <span className="sr-only">Generating</span>
                              </span>
                            )}
                          </div>
                          <div className="mt-0.5 truncate text-[11px] text-gray-500">
                            {s.compareId ? 'Comparison' : getMessageCount(s.messages)}
                            {modelIds ? ` · ${modelIds}` : ''}
                          </div>
                        </button>
                        {historyEntries.length > 1 && !streaming && (
                          <button
                            type="button"
                            onClick={(e) => {
                              e.stopPropagation();
                              deleteSessions(group, `Deleted "${title}"`);
                              // Undo is offered above the composer, under this panel.
                              closeHistory();
                            }}
                            className={`absolute right-1 top-1 inline-flex h-8 w-8 items-center justify-center rounded text-gray-500 transition hover:bg-gray-200 hover:text-gray-700 ${REVEAL_ON_HOVER}`}
                            title="Delete session"
                            aria-label={`Delete session ${title}`}
                          >
                            <svg
                              aria-hidden="true"
                              className="h-3 w-3"
                              fill="none"
                              viewBox="0 0 24 24"
                              stroke="currentColor"
                            >
                              <path
                                strokeLinecap="round"
                                strokeLinejoin="round"
                                strokeWidth={2}
                                d="M6 18L18 6M6 6l12 12"
                              />
                            </svg>
                          </button>
                        )}
                      </div>
                    ),
                  )}
                </div>
                <p className="shrink-0 border-t border-gray-100 px-4 py-3 text-[11px] leading-5 text-gray-500">
                  Each session keeps its own configuration. Sessions last until you leave or reload
                  this page.
                </p>
              </aside>
            </>
          )}
        </div>

        {mcpDialogOpen && (
          <McpConnectDialog onClose={closeMcpDialog} onConnect={connectMcpServer} />
        )}

        {codeView && (
          <div
            className="fixed inset-0 !m-0 z-50 flex items-start justify-center bg-black/40 p-4 pt-[10vh]"
            role="presentation"
            onMouseDown={(event) => {
              if (event.target !== event.currentTarget) return;
              setCodeOpen(false);
              codeButtonRef.current?.focus();
            }}
          >
            <div
              role="dialog"
              aria-modal="true"
              aria-label="API request code"
              className="flex max-h-[75vh] w-full max-w-2xl flex-col overflow-hidden rounded-2xl border border-gray-200 bg-white shadow-2xl"
            >
              <div className="flex items-start justify-between gap-3 border-b border-gray-100 px-5 py-4">
                <div className="min-w-0">
                  <h2 className="text-sm font-semibold text-gray-900">View code</h2>
                  <p className="mt-0.5 text-xs text-gray-500">
                    {codeView.isSample
                      ? 'A sample request against the public API, using your own key. Send a message and it shows your own.'
                      : 'The same request against the public API, using your own key.'}
                  </p>
                </div>
                <button
                  ref={codeCloseRef}
                  type="button"
                  onClick={() => {
                    setCodeOpen(false);
                    codeButtonRef.current?.focus();
                  }}
                  aria-label="Close code view"
                  className="inline-flex h-8 w-8 items-center justify-center rounded-md text-gray-500 transition hover:bg-gray-100 hover:text-gray-700 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-gray-400"
                >
                  <svg
                    aria-hidden="true"
                    className="h-4 w-4"
                    fill="none"
                    viewBox="0 0 24 24"
                    stroke="currentColor"
                    strokeWidth={2}
                    strokeLinecap="round"
                    strokeLinejoin="round"
                  >
                    <path d="M6 18L18 6M6 6l12 12" />
                  </svg>
                </button>
              </div>
              <div
                role="tablist"
                aria-label="Code language"
                className="flex shrink-0 gap-1 border-b border-gray-100 px-5 py-2"
                onKeyDown={(event) => {
                  if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') return;
                  event.preventDefault();
                  const index = CODE_LANGUAGES.findIndex((option) => option.value === codeLang);
                  const step = event.key === 'ArrowRight' ? 1 : -1;
                  const next =
                    CODE_LANGUAGES[(index + step + CODE_LANGUAGES.length) % CODE_LANGUAGES.length];
                  setCodeLang(next.value);
                  document.getElementById(`code-language-${next.value}`)?.focus();
                }}
              >
                {CODE_LANGUAGES.map((option) => {
                  const selected = option.value === codeLang;
                  return (
                    <button
                      key={option.value}
                      id={`code-language-${option.value}`}
                      role="tab"
                      type="button"
                      aria-selected={selected}
                      tabIndex={selected ? 0 : -1}
                      onClick={() => setCodeLang(option.value)}
                      className={`inline-flex h-8 items-center rounded-md px-2.5 text-xs font-medium transition focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-gray-400 ${
                        selected
                          ? 'bg-gray-100 text-gray-900'
                          : 'text-gray-500 hover:bg-gray-50 hover:text-gray-800'
                      }`}
                    >
                      {option.label}
                    </button>
                  );
                })}
              </div>
              <div
                role="tabpanel"
                aria-labelledby={`code-language-${codeLang}`}
                className="min-h-0 flex-1 overflow-auto bg-gray-50 p-4"
              >
                <CodeBlock code={codeView.text} language={codeLang} />
              </div>
              <div className="flex items-center justify-between gap-3 border-t border-gray-100 px-5 py-3">
                <span className="min-w-0 text-[11px] leading-4 text-gray-500">
                  Start with{' '}
                  <code className="font-mono">export {branding.exampleApiKeyEnvVar}=...</code> from
                  API Keys.
                </span>
                <button
                  type="button"
                  onClick={copyCode}
                  className="inline-flex h-8 shrink-0 items-center rounded-lg border border-gray-200 bg-white px-3 text-xs font-medium text-gray-700 transition hover:border-gray-300 hover:text-gray-900 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-gray-400"
                >
                  {codeCopied ? 'Copied' : 'Copy'}
                </button>
              </div>
            </div>
          </div>
        )}
      </div>
    </ProtectedRoute>
  );
}
