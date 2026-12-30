'use client';

import { memo, useEffect, useRef, useState, type KeyboardEvent } from 'react';

import { Markdown } from '@/components/ui/Markdown';
import { useMoney } from '@/lib/hooks/useMoney';
import { copyToClipboard } from '@/lib/utils/clipboard';
import { moneyAmount, moneyCurrency } from '@/lib/utils/money';

import { MAX_COLUMNS, MIN_COLUMNS, comparisonTable, type CompareColumn } from './compare';
import { ModelPicker, type PlaygroundModel } from './ModelPicker';
import { decodeRate, finishNote, type Message } from './turns';

/** How close to the bottom (px) a column still counts as following its stream. */
const FOLLOW_THRESHOLD = 48;

const smallButton =
  'inline-flex h-8 shrink-0 items-center rounded-md px-2.5 text-xs font-medium text-gray-600 transition hover:bg-gray-100 hover:text-gray-900 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-gray-400 disabled:opacity-40';

interface ColumnActions {
  onSelect: (id: string) => void;
  onModelChange: (id: string, modelId: string) => void;
  onSettings: (id: string) => void;
  onStop: (id: string) => void;
  /** Answer the column's last question: again after a failure, or for the first time. */
  onAnswer: (id: string) => void;
  onContinue: (id: string) => void;
  onRemove: (id: string) => void;
}

interface CompareViewProps extends ColumnActions {
  columns: CompareColumn[];
  models: PlaygroundModel[];
  streamingIds: ReadonlySet<string>;
  /** The column the narrow layout shows, and the one Configuration edits. */
  activeId: string;
  settingsShown: boolean;
  onAdd: () => void;
}

export function CompareView({
  columns,
  models,
  streamingIds,
  activeId,
  settingsShown,
  onAdd,
  ...actions
}: CompareViewProps) {
  const { requestCost } = useMoney();
  const [copied, setCopied] = useState<boolean | null>(null);
  const busy = columns.some((column) => streamingIds.has(column.id));
  const answered = columns.some((column) => column.messages.some((m) => m.role === 'assistant'));
  const modelName = (column: CompareColumn) =>
    models.find((model) => model.id === column.selectedModelId)?.name ??
    (column.selectedModelId || 'No model');

  const copy = async () => {
    setCopied(await copyToClipboard(comparisonTable(columns, (cost) => requestCost(cost, true))));
    setTimeout(() => setCopied(null), 1500);
  };

  const onTabKey = (event: KeyboardEvent<HTMLDivElement>) => {
    if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') return;
    event.preventDefault();
    const step = event.key === 'ArrowRight' ? 1 : -1;
    const index = columns.findIndex((column) => column.id === activeId);
    const next = columns[(index + step + columns.length) % columns.length];
    actions.onSelect(next.id);
    document.getElementById(`compare-tab-${next.id}`)?.focus();
  };

  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <div className="flex shrink-0 flex-wrap items-center gap-1 border-b border-gray-100 px-2 py-1.5 sm:px-3">
        {/* A narrow window shows one column at a time; from `lg` all of them. */}
        <div
          role="tablist"
          aria-label="Compared models"
          onKeyDown={onTabKey}
          className="flex w-full gap-1 overflow-x-auto lg:hidden"
        >
          {columns.map((column) => {
            const selected = column.id === activeId;
            return (
              <button
                key={column.id}
                id={`compare-tab-${column.id}`}
                type="button"
                role="tab"
                aria-selected={selected}
                aria-controls={`compare-column-${column.id}`}
                tabIndex={selected ? 0 : -1}
                onClick={() => actions.onSelect(column.id)}
                className={`${smallButton} gap-1.5 ${selected ? 'bg-gray-100 text-gray-900' : ''}`}
              >
                <span className="max-w-[9rem] truncate">{modelName(column)}</span>
                {streamingIds.has(column.id) && (
                  <>
                    <span
                      aria-hidden="true"
                      className="h-1.5 w-1.5 animate-pulse rounded-full bg-emerald-500"
                    />
                    <span className="sr-only">Generating</span>
                  </>
                )}
              </button>
            );
          })}
        </div>
        <div className="ml-auto flex shrink-0 items-center gap-0.5">
          <button
            type="button"
            onClick={onAdd}
            disabled={busy || columns.length >= MAX_COLUMNS}
            title={
              columns.length >= MAX_COLUMNS ? `Up to ${MAX_COLUMNS} models at a time` : undefined
            }
            className={smallButton}
          >
            Add model
          </button>
          <button
            type="button"
            onClick={() => void copy()}
            disabled={busy || !answered}
            className={smallButton}
          >
            {copied === null ? 'Copy as table' : copied ? 'Copied' : 'Copy failed'}
          </button>
        </div>
      </div>
      <div className="flex min-h-0 flex-1 overflow-x-auto">
        {columns.map((column, index) => (
          <Column
            key={column.id}
            column={column}
            label={`Column ${index + 1}: ${modelName(column)}`}
            models={models}
            streaming={streamingIds.has(column.id)}
            active={column.id === activeId}
            settingsShown={settingsShown && column.id === activeId}
            removable={columns.length > MIN_COLUMNS}
            {...actions}
          />
        ))}
      </div>
    </div>
  );
}

interface ColumnProps extends ColumnActions {
  column: CompareColumn;
  label: string;
  models: PlaygroundModel[];
  streaming: boolean;
  active: boolean;
  settingsShown: boolean;
  removable: boolean;
}

function Column({
  column,
  label,
  models,
  streaming,
  active,
  settingsShown,
  removable,
  onModelChange,
  onSettings,
  onStop,
  onAnswer,
  onContinue,
  onRemove,
}: ColumnProps) {
  const { id, messages } = column;
  const scrollRef = useRef<HTMLDivElement>(null);
  const followRef = useRef(true);
  const lastTopRef = useRef(0);
  const last = messages[messages.length - 1];

  // Each column follows its own stream until the reader scrolls up in it.
  useEffect(() => {
    const el = scrollRef.current;
    if (el && followRef.current) el.scrollTop = el.scrollHeight;
  }, [messages]);
  const onScroll = () => {
    const el = scrollRef.current;
    if (!el) return;
    if (el.scrollHeight - el.scrollTop - el.clientHeight < FOLLOW_THRESHOLD) {
      followRef.current = true;
    } else if (el.scrollTop < lastTopRef.current) followRef.current = false;
    lastTopRef.current = el.scrollTop;
  };

  return (
    <section
      id={`compare-column-${id}`}
      aria-label={label}
      className={`min-h-0 min-w-0 flex-1 flex-col border-gray-200 lg:flex lg:min-w-[17rem] lg:border-r lg:last:border-r-0 ${
        active ? 'flex' : 'hidden'
      }`}
    >
      <div className="shrink-0 border-b border-gray-100 p-2">
        <ModelPicker
          models={models}
          value={column.selectedModelId}
          onChange={(modelId) => onModelChange(id, modelId)}
          disabled={streaming}
        />
      </div>

      <div
        ref={scrollRef}
        onScroll={onScroll}
        className="min-h-0 flex-1 space-y-5 overflow-y-auto px-4 py-5"
      >
        {messages.length === 0 && (
          <p className="text-sm leading-6 text-gray-500">
            The answer appears here. Every column gets the same message.
          </p>
        )}
        {messages.map((message) =>
          message.role === 'user' ? (
            <div
              key={message.id}
              className="ml-auto w-fit max-w-[85%] whitespace-pre-wrap break-words rounded-2xl rounded-tr-md bg-gray-100 px-4 py-2.5 text-sm leading-7 text-gray-800"
            >
              {message.content}
            </div>
          ) : (
            <Reply key={message.id} message={message} streaming={streaming && message === last} />
          ),
        )}
      </div>

      <div className="flex shrink-0 flex-wrap items-center gap-1 border-t border-gray-100 px-2 py-1.5">
        {streaming ? (
          <button type="button" onClick={() => onStop(id)} className={smallButton}>
            Stop this one
          </button>
        ) : (
          <>
            {last && (last.role === 'user' || last.status) && (
              <button
                type="button"
                onClick={() => onAnswer(id)}
                disabled={!column.selectedModelId}
                className={smallButton}
              >
                {last.role === 'user' ? 'Ask this model' : 'Retry'}
              </button>
            )}
            {messages.some((message) => message.role === 'assistant') && (
              <button type="button" onClick={() => onContinue(id)} className={smallButton}>
                Continue with this one
              </button>
            )}
          </>
        )}
        <div className="ml-auto flex shrink-0 gap-1">
          <button
            type="button"
            onClick={() => onSettings(id)}
            aria-expanded={settingsShown}
            aria-controls="playground-settings"
            className={`${smallButton} ${settingsShown ? 'bg-gray-100 text-gray-900' : ''}`}
          >
            Settings
          </button>
          {removable && (
            <button
              type="button"
              onClick={() => onRemove(id)}
              disabled={streaming}
              aria-label="Remove column"
              title="Remove column"
              className={smallButton}
            >
              ×
            </button>
          )}
        </div>
      </div>
    </section>
  );
}

function ReplyBody({ message, streaming }: { message: Message; streaming: boolean }) {
  const { requestCost } = useMoney();
  const note = finishNote(message);
  const rate = decodeRate(message);
  const figures = [
    message.ttftMs != null && `${message.ttftMs} ms to first token`,
    rate != null && `${rate.toFixed(1)} tok/s`,
    message.promptTokens != null && `${message.promptTokens} tokens in`,
    message.completionTokens != null && `${message.completionTokens} tokens out`,
    message.cost && requestCost(message.cost, true),
  ].filter(Boolean);

  return (
    <div className="break-words text-sm leading-7 text-gray-800">
      {message.modelName && (
        <p className="mb-1 truncate text-[13px] font-medium text-gray-700">{message.modelName}</p>
      )}
      {streaming && !message.content && !message.reasoningContent && (
        <p className="text-xs text-gray-500">
          {message.waiting
            ? 'Your account is at its limit of requests at once. This starts when another one ends.'
            : 'Waiting for the first token...'}
        </p>
      )}
      {message.reasoningContent && (
        <details className="mb-2 text-xs text-gray-500">
          <summary className="cursor-pointer">
            {streaming && !message.content ? 'Thinking...' : 'Reasoning'}
          </summary>
          <p className="mt-2 whitespace-pre-wrap rounded-lg border border-gray-200 bg-gray-50 px-3 py-2 leading-6 text-gray-600">
            {message.reasoningContent}
          </p>
        </details>
      )}
      {message.content && <Markdown text={message.content} />}
      {message.status === 'error' && (
        <p className="mt-2 rounded-lg border border-red-200 bg-red-50 px-3 py-2 text-xs leading-5 text-red-700">
          {`Error: ${message.error}`}
        </p>
      )}
      {message.status === 'aborted' && (
        <p className="mt-2 text-xs text-gray-500">
          {message.content
            ? 'Stopped. The partial reply is kept as context.'
            : 'Stopped before any output.'}
        </p>
      )}
      {note && (
        <p className="mt-2 rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-xs leading-5 text-amber-700">
          {note}
        </p>
      )}
      {!streaming && figures.length > 0 && (
        <p className="mt-2 text-[11px] leading-5 tabular-nums text-gray-500">
          {figures.join(' · ')}
        </p>
      )}
    </div>
  );
}

/** Memoized: each draw of one column's stream would render the replies of all of them. */
const Reply = memo(ReplyBody);

/** Beside Send: how many requests it makes, and what the last round cost in all. */
export function SendCost({ columns }: { columns: CompareColumn[] }) {
  const { requestCost } = useMoney();
  const replies = columns.flatMap(({ messages }) => {
    const last = messages[messages.length - 1];
    return last?.role === 'assistant' ? [last] : [];
  });
  const charges = replies.flatMap(({ cost }) => (cost ? [cost] : []));
  const total = {
    cost: charges.reduce((sum, charge) => sum + (moneyAmount(charge, 'cost') ?? 0), 0),
    currency: moneyCurrency(charges[0]),
  };
  // A stopped or failed answer may be charged without saying so.
  const known = charges.length === replies.length;
  return (
    <span className="text-[11px] tabular-nums leading-4 text-gray-500">
      {`Sends ${columns.length} requests, each charged on its own`}
      {charges.length > 0 && ` · last round ${known ? '' : 'at least '}${requestCost(total, true)}`}
    </span>
  );
}
