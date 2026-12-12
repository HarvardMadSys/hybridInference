'use client';

import Link from 'next/link';
import {
  FormEvent,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
  type RefObject,
} from 'react';
import type {
  DiscoveredProviderModel,
  DiscoverProviderModelsResponse,
  ProviderDefinitionItem,
  RuntimeModelCapabilities,
} from '@/lib/api/admin';
import {
  createProviderDefinition,
  createProviderRouteCandidate,
  createProviderRouteModel,
  discoverProviderModels,
  listProviderRoutes,
  probeProviderDefinition,
} from '@/lib/api/admin';
import { useAccountToast } from '@/lib/hooks/useAccountToast';
import { useMoney } from '@/lib/hooks/useMoney';
import { APIError, conflictMessage, getErrorMessage } from '@/lib/utils/errors';
import { ReauthPassword, useConfirmMode } from '@/components/features/admin/confirm/ReauthPassword';
import {
  useAdminSsoReauth,
  useSpendAdminSso,
} from '@/components/features/admin/confirm/adminSsoReauth';
import { useConfirmAction } from '@/components/features/admin/confirm/useConfirmAction';
import { withoutSecret } from '@/components/features/admin/confirm/withoutSecret';
import { SsoReauthConfirm } from '@/components/features/auth/SsoReauth';
import {
  BUTTON_PRIMARY,
  BUTTON_SECONDARY,
  CHECKBOX,
  FIELD_INVALID,
} from '@/components/features/admin/adminStyles';
import { ADMIN_MODELS_PATH, ADMIN_ROUTING_PATH } from '@/components/features/configuration/paths';
import { canonicalBaseUrl, PROVIDER_SLUG_PATTERN, slugify, typedSlug } from './providerFields';

/** The largest context window or output a route may declare (`RUNTIME_MODEL_MAX_TOKENS`). */
const MAX_TOKENS = 10_000_000;
/** A new model's output cap unless the administrator sets another. */
const DEFAULT_MAX_OUTPUT = 8192;
/** The longest gateway model ID (`model_id` in `CreateProviderRouteModelRequest`). */
const MAX_MODEL_ID_LENGTH = 255;
/** The longest name a provider can have (`PROVIDER_DISPLAY_NAME_MAX_LENGTH`). */
const MAX_SERVER_NAME_LENGTH = 120;
/** The console's playground. It reads no model from its address, so the link names none. */
const PLAYGROUND_PATH = '/dashboard/playground';

const INPUT =
  'mt-1 w-full rounded-lg border border-gray-200 bg-white px-3 py-2 text-[13px] focus:border-gray-400 focus:outline-none disabled:cursor-not-allowed disabled:opacity-60';
const LABEL = 'block text-[12px] font-medium text-gray-500';
const HELP = 'mt-1 text-[11px] leading-5 text-gray-500';
const PROBLEM = 'mt-1 text-[11px] leading-5 text-red-600 [overflow-wrap:anywhere]';
const NOTICE =
  'rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-[12px] text-amber-900';

/** Each step's heading names the dialog. */
const TITLE_ID = 'gpu-server-dialog-title';
const CONTEXT_HELP_ID = 'gpu-model-context-help';
const SIGN_IN_FIRST_ID = 'gpu-server-sign-in-first';

function inputClass(invalid: boolean, extra = ''): string {
  return [INPUT, invalid ? FIELD_INVALID : '', extra].filter(Boolean).join(' ');
}

/** The ids an input is described by, leaving out those that do not apply. */
function describedBy(...ids: (string | false | null | undefined)[]): string | undefined {
  return ids.filter(Boolean).join(' ') || undefined;
}

/**
 * The gateway model ID offered for a model a server serves: the last part of
 * the name it serves the model under, in lower case, so `Qwen/Qwen3-8B` is
 * offered as `qwen3-8b` and Ollama's `llama3.1:8b` as `llama3.1-8b`.
 */
export function suggestedModelId(servedId: string): string {
  const name = servedId.split('/').filter(Boolean).pop() ?? servedId;
  const id = name
    .toLowerCase()
    .replace(/[^a-z0-9._-]+/g, '-')
    .replace(/^[-.]+|[-.]+$/g, '')
    .slice(0, 255);
  return id || 'model';
}

/** Whether the gateway keeps an ID for its auto models (`is_auto_model_id`): `auto` and `auto-…`. */
function isAutoModelId(id: string): boolean {
  return id === 'auto' || id.startsWith('auto-');
}

function wholeNumber(value: string): number | null {
  const trimmed = value.trim();
  if (!/^\d+$/.test(trimmed)) return null;
  const parsed = Number(trimmed);
  return Number.isSafeInteger(parsed) ? parsed : null;
}

function priceValid(value: string): boolean {
  const trimmed = value.trim();
  if (!trimmed) return false;
  const parsed = Number(trimmed);
  return Number.isFinite(parsed) && parsed >= 0;
}

// ---------------------------------------------------------------------------
// Step 1: the server
// ---------------------------------------------------------------------------

type ServerField = 'name' | 'slug' | 'baseUrl';

/** What step 1 refuses, beside the field each refusal concerns. */
type ServerProblems = Partial<Record<ServerField, string>>;

const SERVER_FIELDS: readonly ServerField[] = ['name', 'slug', 'baseUrl'];
const SERVER_FIELD_IDS: Record<ServerField, string> = {
  name: 'gpu-server-name',
  slug: 'gpu-server-slug',
  baseUrl: 'gpu-server-base-url',
};

/** The listed provider whose Base URL names the same server, if one does. */
function providerAt(
  baseUrl: string,
  providers: readonly ProviderDefinitionItem[],
): ProviderDefinitionItem | undefined {
  const server = canonicalBaseUrl(baseUrl);
  if (server == null) return undefined;
  return providers.find((item) => canonicalBaseUrl(item.default_base_url) === server);
}

/**
 * Why a server one provider already connects is refused: a second provider
 * for it would give its routes the IDs they have already.
 */
function alreadyConnected(owner: ProviderDefinitionItem): string {
  return (
    `${owner.display_name} (${owner.provider}) already connects to this Base URL. Add more of ` +
    `that server's models under Routing → Routes, with the provider ${owner.provider}. ` +
    'Connecting the same server again cannot work: its routes would get the same IDs.'
  );
}

/** What step 1 refuses before the server is asked anything. */
function serverProblems(
  fields: { name: string; slug: string; baseUrl: string },
  providers: readonly ProviderDefinitionItem[],
): ServerProblems {
  const problems: ServerProblems = {};
  if (fields.name.trim().length > MAX_SERVER_NAME_LENGTH) {
    problems.name = `A server name has at most ${MAX_SERVER_NAME_LENGTH} characters.`;
  }
  const slug = fields.slug.trim();
  const named = providers.find((item) => item.provider === slug);
  if (named) problems.slug = `${named.display_name} already uses the slug ${slug}. Choose another.`;
  const url = fields.baseUrl.trim();
  if (!/^https?:\/\//i.test(url)) {
    problems.baseUrl =
      'Start the Base URL with http:// or https://. An engine that serves plain HTTP needs ' +
      'http://: the gateway otherwise assumes https, and the TLS handshake fails.';
  } else if (/[?#]/.test(url)) {
    problems.baseUrl = 'A Base URL cannot include a query or fragment (? or #).';
  } else {
    const owner = providerAt(url, providers);
    if (owner) problems.baseUrl = alreadyConnected(owner);
  }
  return problems;
}

// ---------------------------------------------------------------------------
// Step 2: the models
// ---------------------------------------------------------------------------

/** One model the server lists, and how the administrator would serve it. */
interface ModelChoice {
  served: DiscoveredProviderModel;
  selected: boolean;
  /** The gateway model ID: a new model's, or the model it adds a route to. */
  modelId: string;
  contextLength: string;
  maxOutput: string;
  tools: boolean;
  images: boolean;
}

function choiceFor(served: DiscoveredProviderModel, selected: boolean): ModelChoice {
  const context = served.context_length;
  return {
    served,
    selected,
    modelId: suggestedModelId(served.id),
    contextLength: context ? String(context) : '',
    maxOutput: context ? String(Math.min(context, DEFAULT_MAX_OUTPUT)) : '',
    tools: false,
    images: false,
  };
}

/**
 * The choices for the models a server lists: a model in `previous`, the
 * choices made for the same server, keeps the administrator's edits, matched
 * by the name it is served under, and a new one gets a fresh choice. A model
 * is chosen for the administrator only when it is the only one listed and its
 * suggested ID names no existing model: adding a route to a model others use
 * is always their own choice.
 */
function keepChoices(
  previous: readonly ModelChoice[],
  listed: readonly DiscoveredProviderModel[],
  existing: ReadonlySet<string> | null,
): ModelChoice[] {
  const before = new Map(previous.map((choice) => [choice.served.id, choice]));
  return listed.map((served) => {
    const kept = before.get(served.id);
    if (kept) return { ...kept, served };
    const onlyNewOne =
      listed.length === 1 && existing != null && !existing.has(suggestedModelId(served.id));
    return choiceFor(served, onlyNewOne);
  });
}

/** A new model, or a route added to the model that has the ID already. */
type SaveKind = 'model' | 'route';

type ChoiceField = 'modelId' | 'context' | 'output';

/** Why a chosen model cannot be connected as it stands, and the field to fix. */
interface ChoiceProblem {
  field: ChoiceField;
  message: string;
}

function choiceProblem(
  choice: ModelChoice,
  chosenIds: ReadonlyMap<string, number>,
  kind: SaveKind,
): ChoiceProblem | null {
  const id = choice.modelId.trim();
  const ofId = (message: string): ChoiceProblem => ({ field: 'modelId', message });
  if (!id) return ofId('Enter a gateway model ID.');
  if (/\s/.test(id)) return ofId('A gateway model ID has no spaces.');
  if (id.length > MAX_MODEL_ID_LENGTH) {
    return ofId(`A gateway model ID has at most ${MAX_MODEL_ID_LENGTH} characters.`);
  }
  if ((chosenIds.get(id) ?? 0) > 1) return ofId('Two models cannot share a gateway model ID.');
  if (kind === 'model' && isAutoModelId(id)) {
    return ofId('auto and IDs that start with auto- are reserved for auto models.');
  }
  const context = wholeNumber(choice.contextLength);
  if (context == null || context < 1 || context > MAX_TOKENS) {
    return { field: 'context', message: 'Enter the context length in tokens.' };
  }
  const output = wholeNumber(choice.maxOutput);
  if (output == null || output < 1) {
    return { field: 'output', message: 'Enter the max output in tokens.' };
  }
  if (output > context) {
    return { field: 'output', message: 'Max output cannot be larger than the context length.' };
  }
  return null;
}

function capabilitiesOf(choice: ModelChoice): RuntimeModelCapabilities {
  return {
    context_length: wholeNumber(choice.contextLength) ?? 0,
    max_output_length: wholeNumber(choice.maxOutput) ?? 0,
    input_modalities: choice.images ? ['text', 'image'] : ['text'],
    supports_tools: choice.tools,
  };
}

// ---------------------------------------------------------------------------
// Connect, and what became of each model
// ---------------------------------------------------------------------------

/** The server as Connect added it: what each model's save, and Try again, send. */
interface ConnectedServer {
  provider: string;
  baseUrl: string;
  prices: { prompt: string; completion: string };
}

/** One chosen model, as Connect saves it. */
interface PlannedSave {
  servedId: string;
  modelId: string;
  kind: SaveKind;
  capabilities: RuntimeModelCapabilities;
}

/** What became of one chosen model. */
interface ConnectResult extends PlannedSave {
  error: string | null;
  /** Whether Try again may save it: see {@link saveFailure}. */
  retryable: boolean;
}

// The gateway's own reason: the shared mapping puts the sign-in pages' words in
// place of some sentences, which would hide why a save was refused.
function gatewayReason(err: unknown): string {
  return err instanceof APIError && err.message ? err.message : getErrorMessage(err);
}

/**
 * Why a model's save failed, and whether Try again may save it. A save the
 * gateway asks to confirm says what it would do (send the provider's keys
 * elsewhere, open a model to other accounts): the administrator confirmed
 * adding the provider, not that, so it is never sent again with their
 * confirmation. A conflict (an alias, or a model created meanwhile) cannot be
 * settled by trying again either. A server still loading a model can.
 */
function saveFailure(err: unknown): { reason: string; retryable: boolean } {
  if (err instanceof APIError && err.code === 'ADMIN_CONFIRMATION_REQUIRED') {
    return {
      reason: `${gatewayReason(err)} It needs a confirmation of its own: add it under Routing → Routes, which asks for one.`,
      retryable: false,
    };
  }
  return {
    reason: gatewayReason(err),
    retryable: !(err instanceof APIError && err.statusCode === 409),
  };
}

// ---------------------------------------------------------------------------
// The dialog
// ---------------------------------------------------------------------------

const FOCUSABLE =
  'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';

/**
 * A modal dialog's keys, as ConfirmDialog keeps them: Escape closes it unless
 * `locked`, Tab and Shift+Tab stay inside it, and focus goes back where it was
 * when it opened once it closes. While another modal dialog is open beside it
 * (the code the gateway may ask for while a request waits), the keys are that
 * dialog's, wherever the focus is.
 */
function useModalKeys(
  open: boolean,
  locked: boolean,
  onClose: () => void,
): RefObject<HTMLDivElement> {
  const dialogRef = useRef<HTMLDivElement>(null);
  // The handler is installed once per opening; these keep it reading the latest props.
  const lockedRef = useRef(locked);
  const onCloseRef = useRef(onClose);
  useEffect(() => {
    lockedRef.current = locked;
    onCloseRef.current = onClose;
  });

  useEffect(() => {
    if (!open) return undefined;
    const opener = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    const onKey = (event: globalThis.KeyboardEvent) => {
      const dialog = dialogRef.current;
      if (!dialog) return;
      const modals = Array.from(document.querySelectorAll('[aria-modal="true"]'));
      if (modals.some((modal) => !dialog.contains(modal) && !modal.contains(dialog))) return;
      if (event.key === 'Escape') {
        if (!lockedRef.current) onCloseRef.current();
        return;
      }
      if (event.key !== 'Tab') return;
      const focusables = dialog.querySelectorAll<HTMLElement>(FOCUSABLE);
      if (focusables.length === 0) return;
      const first = focusables[0];
      const last = focusables[focusables.length - 1];
      const active = document.activeElement;
      const inside = active instanceof HTMLElement && dialog.contains(active) ? active : null;
      // Round from outside, or past either end. From a step's heading or a
      // result line, which take focus but are not in the Tab order, the browser
      // moves on unless no control lies that way.
      const wraps = event.shiftKey
        ? !inside || !(inside.compareDocumentPosition(first) & Node.DOCUMENT_POSITION_PRECEDING)
        : !inside || !(inside.compareDocumentPosition(last) & Node.DOCUMENT_POSITION_FOLLOWING);
      if (!wraps) return;
      event.preventDefault();
      (event.shiftKey ? last : first).focus();
    };
    window.addEventListener('keydown', onKey);
    return () => {
      window.removeEventListener('keydown', onKey);
      opener?.focus();
    };
  }, [open]);

  return dialogRef;
}

/** A step's heading, which names the dialog and takes focus when the step opens. */
function StepHeading({
  headingRef,
  title,
  children,
}: {
  headingRef: RefObject<HTMLHeadingElement>;
  title: string;
  children: ReactNode;
}) {
  return (
    <div className="border-b border-gray-100 px-5 py-4">
      <h3
        ref={headingRef}
        id={TITLE_ID}
        tabIndex={-1}
        className="text-[16px] font-semibold text-gray-900 focus:outline-none"
      >
        {title}
      </h3>
      {children}
    </div>
  );
}

/**
 * A step's buttons, with what went wrong beside them and, when `status` is
 * given, a line read out as it changes.
 */
function StepFooter({
  error = null,
  status,
  children,
}: {
  error?: string | null;
  status?: string;
  children: ReactNode;
}) {
  return (
    <div className="space-y-2 border-t border-gray-100 px-5 py-4">
      {error ? (
        <p
          className="rounded-lg bg-red-50 px-3 py-2 text-[12px] text-red-600 [overflow-wrap:anywhere]"
          role="alert"
        >
          {error}
        </p>
      ) : null}
      <div className="flex flex-wrap items-center justify-end gap-2">
        {status === undefined ? null : (
          <p
            role="status"
            aria-live="polite"
            className="mr-auto min-w-0 text-[12px] text-gray-600 [overflow-wrap:anywhere]"
          >
            {status}
          </p>
        )}
        {children}
      </div>
    </div>
  );
}

/** One model the server lists: whether to serve it, and how. */
function ModelChoiceRow({
  choice,
  index,
  kind,
  problem,
  disabled,
  onChange,
}: {
  choice: ModelChoice;
  index: number;
  kind: SaveKind;
  problem: ChoiceProblem | null;
  disabled: boolean;
  onChange: (change: Partial<ModelChoice>) => void;
}) {
  const served = choice.served.id;
  const id = choice.modelId.trim();
  // By position: a served name may hold characters an id list cannot.
  const field = `gpu-model-${index}`;
  const problemId = `${field}-problem`;
  const invalid = (name: ChoiceField) => problem?.field === name;
  const problemOf = (name: ChoiceField) => invalid(name) && problemId;
  return (
    <li className="space-y-3 px-3 py-3">
      <label className="flex items-start gap-2 text-[13px] text-gray-900">
        <input
          type="checkbox"
          checked={choice.selected}
          onChange={(event) => onChange({ selected: event.target.checked })}
          disabled={disabled}
          className={`${CHECKBOX} mt-0.5`}
        />
        <span className="min-w-0">
          <span className="font-mono [overflow-wrap:anywhere]">{served}</span>
          {choice.served.owned_by && (
            <span className="ml-2 text-[11px] text-gray-500">{choice.served.owned_by}</span>
          )}
        </span>
      </label>
      {choice.selected && (
        <div className="space-y-2 pl-6">
          <div className="grid gap-3 sm:grid-cols-3">
            <div>
              <label className={LABEL} htmlFor={`${field}-id`}>
                Gateway model ID
              </label>
              <input
                id={`${field}-id`}
                value={choice.modelId}
                onChange={(event) => onChange({ modelId: event.target.value })}
                disabled={disabled}
                aria-label={`Gateway model ID for ${served}`}
                aria-invalid={invalid('modelId') || undefined}
                aria-describedby={describedBy(problemOf('modelId'))}
                className={inputClass(invalid('modelId'), 'font-mono')}
              />
            </div>
            <div>
              <label className={LABEL} htmlFor={`${field}-context`}>
                Context length
              </label>
              <input
                id={`${field}-context`}
                inputMode="numeric"
                value={choice.contextLength}
                onChange={(event) => onChange({ contextLength: event.target.value })}
                disabled={disabled}
                aria-label={`Context length for ${served}`}
                aria-invalid={invalid('context') || undefined}
                aria-describedby={describedBy(problemOf('context'), CONTEXT_HELP_ID)}
                className={inputClass(invalid('context'))}
              />
            </div>
            <div>
              <label className={LABEL} htmlFor={`${field}-output`}>
                Max output
              </label>
              <input
                id={`${field}-output`}
                inputMode="numeric"
                value={choice.maxOutput}
                onChange={(event) => onChange({ maxOutput: event.target.value })}
                disabled={disabled}
                aria-label={`Max output for ${served}`}
                aria-invalid={invalid('output') || undefined}
                aria-describedby={describedBy(problemOf('output'))}
                className={inputClass(invalid('output'))}
              />
            </div>
          </div>
          <div className="flex flex-wrap gap-4 text-[12px] text-gray-700">
            <label className="flex items-center gap-1.5">
              <input
                type="checkbox"
                checked={choice.tools}
                onChange={(event) => onChange({ tools: event.target.checked })}
                disabled={disabled}
                aria-label={`Tool calls for ${served}`}
                className={CHECKBOX}
              />
              Tool calls
            </label>
            <label className="flex items-center gap-1.5">
              <input
                type="checkbox"
                checked={choice.images}
                onChange={(event) => onChange({ images: event.target.checked })}
                disabled={disabled}
                aria-label={`Image input for ${served}`}
                className={CHECKBOX}
              />
              Image input
            </label>
          </div>
          {problem ? (
            <p id={problemId} className={PROBLEM}>
              {problem.message}
            </p>
          ) : (
            <p className="text-[11px] text-gray-500 [overflow-wrap:anywhere]">
              {kind === 'route' ? (
                <>
                  Adds a route to the existing model <code className="text-[11px]">{id}</code>, so
                  some of its requests go to this server.
                </>
              ) : (
                <>
                  Creates the model <code className="text-[11px]">{id}</code>, for administrators
                  only until you open it to users.
                </>
              )}
            </p>
          )}
        </div>
      )}
    </li>
  );
}

/** The id of a result's line, which takes focus once Try again has run for it. */
function resultLineId(index: number): string {
  return `gpu-result-${index}`;
}

/** What became of one chosen model, with Try again when another try may save it. */
function ResultRow({
  result,
  index,
  disabled,
  onRetry,
}: {
  result: ConnectResult;
  index: number;
  disabled: boolean;
  onRetry: () => void;
}) {
  const lineId = resultLineId(index);
  if (result.error == null) {
    return (
      <li
        id={lineId}
        tabIndex={-1}
        className="text-emerald-700 [overflow-wrap:anywhere] focus:outline-none"
      >
        {result.kind === 'model' ? 'Created ' : 'Added a route to '}
        <code className="text-[12px]">{result.modelId}</code>
      </li>
    );
  }
  return (
    <li
      id={lineId}
      tabIndex={-1}
      className="flex flex-wrap items-start justify-between gap-x-3 gap-y-1 focus:outline-none"
    >
      <span
        id={`${lineId}-reason`}
        className="min-w-0 flex-1 text-red-600 [overflow-wrap:anywhere]"
      >
        <code className="text-[12px]">{result.modelId}</code> was not saved: {result.error}
      </span>
      {/* A model still loading on its server may need several tries. */}
      {result.retryable && (
        <button
          type="button"
          onClick={onRetry}
          disabled={disabled}
          aria-describedby={`${lineId}-reason`}
          className={BUTTON_SECONDARY}
        >
          Try again
        </button>
      )}
    </li>
  );
}

type Step = 'server' | 'models' | 'done';

interface ConnectGpuServerModalProps {
  open: boolean;
  onClose: () => void;
  /** The server was added: the registry and the routing table are read again. */
  onConnected: () => Promise<void>;
  /**
   * The providers the registry lists. Step 1 refuses a slug or a server one of
   * them has already, before the server is asked anything.
   */
  providers: ProviderDefinitionItem[];
}

/**
 * Connect a GPU server the administrator runs, with an OpenAI-compatible
 * engine (vLLM, SGLang, Ollama, or a proxy in front of one), and serve the
 * models it lists. Its routes are saved as the administrator's own servers
 * (`deployment_type: 'self_hosted'`).
 *
 * Step 1 refuses, before anything is sent, a Base URL without a scheme or with
 * a query, and a slug or a server a listed provider has. The gateway then
 * lists the server's models, saving nothing (`discoverProviderModels`).
 * Connect checks the server with the first chosen model, still saving nothing
 * (`probeProviderDefinition`), so a server that fails spends no confirmation.
 * It then adds the server as a custom provider, which the administrator
 * confirms, and saves each chosen model as a new admin-only model, or as a
 * route of the model that has its ID, each checked against the server first.
 * That confirmation covers the provider only: no model's save is ever sent
 * with it. Without a key the server is asked, and served, without one.
 */
export function ConnectGpuServerModal({
  open,
  onClose,
  onConnected,
  providers,
}: ConnectGpuServerModalProps) {
  const toast = useAccountToast();
  const money = useMoney();
  const writes = useConfirmAction();
  // The server's Base URL receives requests, and the key stored for it: the
  // administrator confirms adding it, and nothing else. Forgotten once the
  // provider is added, on Back, as its field is, and on close.
  const password = useRef('');
  const confirmMode = useConfirmMode();
  const sso = useAdminSsoReauth();
  const spendSso = useSpendAdminSso();
  const [step, setStep] = useState<Step>('server');
  const [displayName, setDisplayName] = useState('');
  const [provider, setProvider] = useState('');
  const [providerTouched, setProviderTouched] = useState(false);
  const [baseUrl, setBaseUrl] = useState('');
  const [apiKey, setApiKey] = useState('');
  const [problems, setProblems] = useState<ServerProblems>({});
  const [finding, setFinding] = useState(false);
  const [found, setFound] = useState<DiscoverProviderModelsResponse | null>(null);
  const [choices, setChoices] = useState<ModelChoice[]>([]);
  // The gateway's model IDs, or null when its routes could not be read.
  const [existing, setExisting] = useState<ReadonlySet<string> | null>(null);
  const [promptPrice, setPromptPrice] = useState('0');
  const [completionPrice, setCompletionPrice] = useState('0');
  const [error, setError] = useState<string | null>(null);
  // What Connect, or Try again, is doing, read out as it changes.
  const [progress, setProgress] = useState('');
  const [server, setServer] = useState<ConnectedServer | null>(null);
  // An account that signs in elsewhere confirms there first: Connect waits.
  // Once the provider is added, the sign-in it spent is not asked for again:
  // leaving for it while the models save would leave them unsaved.
  const signInFirst =
    confirmMode === 'sso' && sso != null && !sso.confirmed && server == null ? sso : null;
  const [results, setResults] = useState<ConnectResult[]>([]);
  // The model whose Try again button a try took away (saved, or not to be
  // tried again): its line takes focus once drawn again.
  const retried = useRef<string | null>(null);
  const busy = writes.busy;
  const dialogRef = useModalKeys(open, finding || busy, onClose);
  const nameRef = useRef<HTMLInputElement>(null);
  const headingRef = useRef<HTMLHeadingElement>(null);
  // The step focus was last moved to; null while the dialog is closed.
  const focusedStep = useRef<Step | null>(null);
  // Set when step 1 refuses what was typed, until the first field refused has focus.
  const focusProblem = useRef(false);

  useEffect(() => {
    if (open) return;
    setStep('server');
    setDisplayName('');
    setProvider('');
    setProviderTouched(false);
    setBaseUrl('');
    setApiKey('');
    setProblems({});
    setFound(null);
    setChoices([]);
    setExisting(null);
    setPromptPrice('0');
    setCompletionPrice('0');
    setError(null);
    setProgress('');
    setServer(null);
    setResults([]);
    password.current = '';
  }, [open]);

  // Focus starts on the first field, then moves to the heading of each step
  // the dialog moves to, where keyboard and screen reader users start reading.
  useEffect(() => {
    if (!open) {
      focusedStep.current = null;
      return;
    }
    if (focusedStep.current === step) return;
    (focusedStep.current === null ? nameRef.current : headingRef.current)?.focus();
    focusedStep.current = step;
  }, [open, step]);

  // A field is disabled while the server is asked, so a refusal that follows
  // the answer is focused once the field is enabled again.
  useEffect(() => {
    if (!focusProblem.current || finding) return;
    focusProblem.current = false;
    const first = SERVER_FIELDS.find((field) => problems[field]);
    if (first) document.getElementById(SERVER_FIELD_IDS[first])?.focus();
  }, [problems, finding]);

  useEffect(() => {
    if (retried.current == null) return;
    const index = results.findIndex((result) => result.servedId === retried.current);
    retried.current = null;
    document.getElementById(resultLineId(index))?.focus();
  }, [results]);

  const chosen = useMemo(() => choices.filter((choice) => choice.selected), [choices]);
  const chosenIds = useMemo(() => {
    const counts = new Map<string, number>();
    for (const choice of chosen) {
      const id = choice.modelId.trim();
      counts.set(id, (counts.get(id) ?? 0) + 1);
    }
    return counts;
  }, [chosen]);

  if (!open) return null;

  const key = apiKey.trim();
  const kindOf = (modelId: string): SaveKind => (existing?.has(modelId.trim()) ? 'route' : 'model');
  const problemOf = (choice: ModelChoice) =>
    choiceProblem(choice, chosenIds, kindOf(choice.modelId));
  const createsModels = chosen.some((choice) => kindOf(choice.modelId) === 'model');
  const pricesValid = priceValid(promptPrice) && priceValid(completionPrice);
  const canFind = Boolean(displayName.trim() && provider.trim() && baseUrl.trim()) && !finding;
  const canConnect =
    found != null &&
    chosen.length > 0 &&
    chosen.every((choice) => problemOf(choice) == null) &&
    (!createsModels || pricesValid) &&
    !signInFirst &&
    !busy;

  const updateChoice = (servedId: string, change: Partial<ModelChoice>) => {
    setChoices((current) =>
      current.map((choice) => (choice.served.id === servedId ? { ...choice, ...change } : choice)),
    );
  };

  const clearProblem = (field: ServerField) =>
    setProblems((current) => (current[field] ? { ...current, [field]: undefined } : current));

  // Shows what step 1 refuses beside its fields, the first one focused.
  const refuse = (refused: ServerProblems): boolean => {
    setProblems(refused);
    focusProblem.current = SERVER_FIELDS.some((field) => refused[field]);
    return focusProblem.current;
  };

  // Lists the server's models, and the gateway's, so a chosen ID that exists
  // adds a route to that model. Saves nothing, and asks nothing of a server
  // step 1 refuses.
  const onFind = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!canFind) return;
    setError(null);
    if (refuse(serverProblems({ name: displayName, slug: provider, baseUrl }, providers))) return;
    setFinding(true);
    try {
      const [listing, routes] = await Promise.all([
        discoverProviderModels({ default_base_url: baseUrl.trim(), api_key: key || null }),
        // Without them no ID is known to exist, and step 2 says so.
        listProviderRoutes().catch(() => null),
      ]);
      // The Base URL as the gateway read it, which a listed provider may use too.
      const owner = providerAt(listing.base_url, providers);
      if (owner) {
        refuse({ baseUrl: alreadyConnected(owner) });
        return;
      }
      const known = routes
        ? new Set(routes.routes.filter((route) => !route.removed).map((route) => route.model_id))
        : null;
      // Edits are kept for the same server only: another one's models, even of
      // the same name, run with their own context windows.
      const listedAt = canonicalBaseUrl(listing.base_url);
      const sameServer =
        listedAt != null && found != null && canonicalBaseUrl(found.base_url) === listedAt;
      setExisting(known);
      setFound(listing);
      setChoices((previous) => keepChoices(sameServer ? previous : [], listing.models, known));
      setStep('models');
    } catch (err) {
      setError(withoutSecret(gatewayReason(err), key));
    } finally {
      setFinding(false);
    }
  };

  // The page behind reads the registry and routing again. Close does not wait
  // for it, and the server and its models are saved whatever it answers.
  const refresh = () => {
    onConnected().catch((err: unknown) =>
      toast.error(
        `The server is saved, but this page could not read it again: ${getErrorMessage(err)}`,
      ),
    );
  };

  // Saves one chosen model on the provider Connect added, with no confirmation:
  // a save the gateway asks to confirm is listed as not saved (`saveFailure`).
  const saveModel = async (target: ConnectedServer, save: PlannedSave): Promise<ConnectResult> => {
    const route = {
      route_type: 'on_demand' as const,
      upstream_provider: target.provider,
      base_url: target.baseUrl,
      // A server the administrator runs, which is what this dialog connects.
      deployment_type: 'self_hosted' as const,
      provider_model_id: save.servedId,
      weight: 1,
      capabilities: save.capabilities,
    };
    try {
      await (save.kind === 'route'
        ? createProviderRouteCandidate(save.modelId, route)
        : createProviderRouteModel({
            ...route,
            model_id: save.modelId,
            strategy: 'fixed',
            // Open to users later, under Routing → Models.
            required_role: 'admin',
            prices: target.prices,
            currency: money.currency,
          }));
      return { ...save, error: null, retryable: false };
    } catch (err) {
      const { reason, retryable } = saveFailure(err);
      return { ...save, error: withoutSecret(reason, key), retryable };
    }
  };

  const onConnect = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!canConnect || !found) return;
    const given = password.current;
    if (confirmMode === 'password' && !given) {
      setError('Enter your password to connect this server.');
      return;
    }
    const target: ConnectedServer = {
      provider: provider.trim(),
      baseUrl: found.base_url,
      prices: { prompt: promptPrice.trim(), completion: completionPrice.trim() },
    };
    const plan = chosen.map((choice): PlannedSave => {
      const modelId = choice.modelId.trim();
      return {
        servedId: choice.served.id,
        modelId,
        kind: kindOf(modelId),
        capabilities: capabilitiesOf(choice),
      };
    });
    const probeModel = plan[0].servedId;
    setError(null);
    const failure = await writes.perform({
      run: async () => {
        // Checked first, saving nothing: a server that fails spends no password
        // attempt and no single sign-on, which confirms only one change.
        setProgress('Checking the server…');
        await probeProviderDefinition({
          default_base_url: target.baseUrl,
          api_key: key || null,
          probe_model_id: probeModel,
        }).catch((err: unknown) => {
          throw new Error(
            withoutSecret(
              `Checking the server with ${probeModel} failed, so nothing was saved. ${gatewayReason(err)}`,
              key,
            ),
          );
        });
        // Then the provider: confirmed, and probed by the gateway once more.
        setProgress('Adding the provider…');
        await spendSso(() =>
          createProviderDefinition({
            provider: target.provider,
            display_name: displayName.trim(),
            adapter_kind: 'openai_compat',
            default_base_url: target.baseUrl,
            api_key: key || null,
            probe_model_id: probeModel,
            // '' when a code or a fresh single sign-on confirms instead of the password.
            password: confirmMode === 'password' ? given : '',
          }),
        ).catch((err: unknown) => {
          // A refused name says why in the gateway's own words.
          throw new Error(withoutSecret(conflictMessage(err) ?? gatewayReason(err), key));
        });
        // It confirmed the provider, and confirms nothing more.
        password.current = '';
        setServer(target);
        // Then each model, on its own: one the gateway refuses leaves the others.
        const outcome: ConnectResult[] = [];
        for (let index = 0; index < plan.length; index += 1) {
          setProgress(`Saving model ${index + 1} of ${plan.length}: ${plan[index].modelId}…`);
          outcome.push(await saveModel(target, plan[index]));
        }
        setProgress('');
        setResults(outcome);
        setStep('done');
        const failed = outcome.filter((result) => result.error != null).length;
        if (failed === 0) toast.success('GPU server connected');
        else toast.error(`GPU server added; ${failed} of ${outcome.length} models were not saved`);
        refresh();
      },
    });
    if (failure == null) return;
    setProgress('');
    setError(failure);
    toast.error(failure);
  };

  // Try again: that model's save alone, as Connect made it.
  const onRetry = async (servedId: string) => {
    const previous = results.find((result) => result.servedId === servedId);
    if (!server || !previous) return;
    await writes.perform({
      key: servedId,
      run: async () => {
        setProgress(`Saving ${previous.modelId}…`);
        const next = await saveModel(server, previous);
        // Failing again, it keeps its button, and the focus stays there.
        if (next.error == null || !next.retryable) retried.current = servedId;
        setResults((current) =>
          current.map((result) => (result.servedId === servedId ? next : result)),
        );
        setProgress(
          next.error == null ? `Saved ${next.modelId}.` : `Saving ${next.modelId} failed again.`,
        );
        if (next.error == null) refresh();
      },
    });
  };

  const onBack = () => {
    setError(null);
    // Its field is drawn empty again: nothing typed before may be sent unseen.
    password.current = '';
    setStep('server');
  };

  const allSaved = results.every((result) => result.error == null);

  return (
    <div className="fixed inset-0 !m-0 z-50 flex items-center justify-center bg-black/30 px-4">
      <div
        ref={dialogRef}
        role="dialog"
        aria-modal="true"
        aria-labelledby={TITLE_ID}
        className="flex max-h-[90vh] w-full max-w-3xl flex-col rounded-lg bg-white shadow-xl"
      >
        {step === 'server' && (
          <form
            onSubmit={(event) => void onFind(event)}
            aria-label="Connect GPU server"
            className="flex min-h-0 flex-col"
          >
            <StepHeading headingRef={headingRef} title="Connect GPU server">
              <p className="mt-1 text-[12px] text-gray-500">
                Serve the models of an inference server you run, such as vLLM, SGLang or Ollama. Its
                routes are saved as Self-hosted engine routes; for a provider&apos;s hosted API, use
                Add provider.
              </p>
            </StepHeading>
            <div className="space-y-4 overflow-y-auto px-5 py-4">
              {/* Before anything is typed: the sign-in leaves this page. */}
              {signInFirst && (
                <div className="space-y-1.5 text-[12px] text-gray-700">
                  <p>
                    Confirm with {signInFirst.provider.name} first, then connect the server within
                    five minutes.
                  </p>
                  <SsoReauthConfirm reauth={signInFirst} />
                </div>
              )}
              <div className="grid gap-3 sm:grid-cols-2">
                <div>
                  <label className={LABEL} htmlFor={SERVER_FIELD_IDS.name}>
                    Server name
                  </label>
                  <input
                    ref={nameRef}
                    id={SERVER_FIELD_IDS.name}
                    value={displayName}
                    onChange={(event) => {
                      setDisplayName(event.target.value);
                      clearProblem('name');
                      if (providerTouched) return;
                      setProvider(slugify(event.target.value));
                      clearProblem('slug');
                    }}
                    disabled={finding}
                    placeholder="Lab GPU 1"
                    aria-invalid={problems.name ? true : undefined}
                    aria-describedby={describedBy(problems.name && 'gpu-server-name-problem')}
                    className={inputClass(Boolean(problems.name))}
                    required
                  />
                  {problems.name && (
                    <p id="gpu-server-name-problem" className={PROBLEM}>
                      {problems.name}
                    </p>
                  )}
                </div>
                <div>
                  <label className={LABEL} htmlFor={SERVER_FIELD_IDS.slug}>
                    Slug
                  </label>
                  <input
                    id={SERVER_FIELD_IDS.slug}
                    value={provider}
                    onChange={(event) => {
                      setProviderTouched(true);
                      setProvider(typedSlug(event.target.value));
                      clearProblem('slug');
                    }}
                    disabled={finding}
                    pattern={PROVIDER_SLUG_PATTERN}
                    aria-invalid={problems.slug ? true : undefined}
                    aria-describedby={describedBy(problems.slug && 'gpu-server-slug-problem')}
                    className={inputClass(Boolean(problems.slug), 'font-mono')}
                    required
                  />
                  {problems.slug && (
                    <p id="gpu-server-slug-problem" className={PROBLEM}>
                      {problems.slug}
                    </p>
                  )}
                </div>
              </div>
              <div>
                <label className={LABEL} htmlFor={SERVER_FIELD_IDS.baseUrl}>
                  Base URL
                </label>
                <input
                  id={SERVER_FIELD_IDS.baseUrl}
                  value={baseUrl}
                  onChange={(event) => {
                    setBaseUrl(event.target.value);
                    clearProblem('baseUrl');
                    // What the server answered concerns the address it was asked at.
                    setError(null);
                  }}
                  disabled={finding}
                  placeholder="http://10.0.0.5:8000/v1"
                  aria-invalid={problems.baseUrl ? true : undefined}
                  aria-describedby={describedBy(
                    problems.baseUrl && 'gpu-server-base-url-problem',
                    'gpu-server-base-url-help',
                  )}
                  className={inputClass(Boolean(problems.baseUrl), 'font-mono')}
                  required
                />
                {problems.baseUrl && (
                  <p id="gpu-server-base-url-problem" className={PROBLEM}>
                    {problems.baseUrl}
                  </p>
                )}
                <p id="gpu-server-base-url-help" className={HELP}>
                  The server&apos;s OpenAI-compatible API, ending in /v1. vLLM listens on port 8000,
                  SGLang on 30000 and Ollama on 11434 unless started otherwise. SGLang and Ollama
                  listen only on 127.0.0.1 unless started with --host 0.0.0.0 or
                  OLLAMA_HOST=0.0.0.0.
                </p>
              </div>
              <div>
                <label className={LABEL} htmlFor="gpu-server-api-key">
                  API key
                </label>
                <input
                  id="gpu-server-api-key"
                  type="password"
                  value={apiKey}
                  onChange={(event) => {
                    setApiKey(event.target.value);
                    setError(null);
                  }}
                  disabled={finding}
                  autoComplete="off"
                  spellCheck={false}
                  aria-describedby="gpu-server-api-key-help"
                  className={`${INPUT} font-mono`}
                />
                <p id="gpu-server-api-key-help" className={HELP}>
                  Optional: the key the server was started with, --api-key for vLLM, SGLang and
                  llama-server. Leave it blank for a server that takes none, such as Ollama.
                </p>
              </div>
              {!key && (
                <p className={NOTICE}>
                  Without a key, anyone who can reach this server can use it, not only the gateway.
                  Unless only the gateway can reach it, start the engine with --api-key; Ollama
                  takes none, so put a proxy that checks a key in front of it.
                </p>
              )}
            </div>
            <StepFooter error={error}>
              <button
                type="button"
                onClick={onClose}
                disabled={finding}
                className={BUTTON_SECONDARY}
              >
                Cancel
              </button>
              <button
                type="submit"
                disabled={!canFind}
                aria-busy={finding || undefined}
                className={BUTTON_PRIMARY}
              >
                {finding ? 'Finding models…' : 'Find models'}
              </button>
            </StepFooter>
          </form>
        )}

        {step === 'models' && found && (
          <form
            onSubmit={(event) => void onConnect(event)}
            aria-label="Choose models to serve"
            className="flex min-h-0 flex-col"
          >
            <StepHeading headingRef={headingRef} title="Choose models to serve">
              <p className="mt-1 text-[12px] text-gray-500 [overflow-wrap:anywhere]">
                {found.models.length === 1
                  ? 'One model'
                  : `${found.models.length.toLocaleString()} models`}{' '}
                at <code className="text-[12px]">{found.base_url}</code>
              </p>
            </StepHeading>
            <div className="space-y-4 overflow-y-auto px-5 py-4">
              {existing == null && (
                <p className={NOTICE}>
                  Existing models could not be checked: the gateway&apos;s routes did not load. Each
                  chosen model is saved as a new model, and an ID that exists already is refused.
                </p>
              )}
              {found.models.length === 0 ? (
                <p className="text-[13px] text-gray-700">
                  The server lists no models. Check that its engine has loaded one.
                </p>
              ) : (
                <div className="space-y-2">
                  <p id={CONTEXT_HELP_ID} className={HELP}>
                    Context length is the window the server runs the model with. For Ollama, enter
                    the CONTEXT column of <code>ollama ps</code>, not the model&apos;s maximum.
                  </p>
                  <ul className="divide-y divide-gray-100 rounded-lg border border-gray-200">
                    {choices.map((choice, index) => (
                      <ModelChoiceRow
                        key={choice.served.id}
                        choice={choice}
                        index={index}
                        kind={kindOf(choice.modelId)}
                        problem={choice.selected ? problemOf(choice) : null}
                        disabled={busy}
                        onChange={(change) => updateChoice(choice.served.id, change)}
                      />
                    ))}
                  </ul>
                </div>
              )}
              {found.truncated && (
                <p className="text-[12px] text-gray-500">
                  The server lists more models than are shown here. Add the others under Routing.
                </p>
              )}

              {createsModels && (
                <div className="grid gap-3 sm:grid-cols-2">
                  <div>
                    <label className={LABEL} htmlFor="gpu-price-prompt">
                      Prompt {money.symbol}/M
                    </label>
                    <input
                      id="gpu-price-prompt"
                      type="number"
                      min="0"
                      step="0.000001"
                      value={promptPrice}
                      onChange={(event) => setPromptPrice(event.target.value)}
                      disabled={busy}
                      aria-describedby="gpu-price-help"
                      className={INPUT}
                      required
                    />
                  </div>
                  <div>
                    <label className={LABEL} htmlFor="gpu-price-completion">
                      Completion {money.symbol}/M
                    </label>
                    <input
                      id="gpu-price-completion"
                      type="number"
                      min="0"
                      step="0.000001"
                      value={completionPrice}
                      onChange={(event) => setCompletionPrice(event.target.value)}
                      disabled={busy}
                      aria-describedby="gpu-price-help"
                      className={INPUT}
                      required
                    />
                  </div>
                  <p id="gpu-price-help" className={`${HELP} sm:col-span-2`}>
                    The price of each new model, per million tokens.
                  </p>
                </div>
              )}

              <p className="text-[12px] text-gray-600">
                Connect first checks the server with the first chosen model, and saves nothing if
                that fails. It then checks each model with one short request as it saves it.
                {key
                  ? null
                  : ' Finding models without a key does not show that the server takes none: some, such as TGI, list their models to anyone. The check at Connect does.'}
              </p>
              <div className="space-y-1">
                <p className="text-[12px] text-gray-700">
                  {key
                    ? 'Requests routed to this server, and the API key stored for it, go to its Base URL.'
                    : 'Requests routed to this server go to its Base URL.'}
                  {confirmMode === 'password' ? ' Confirm connecting it with your password.' : null}
                </p>
                {/* Gone once the provider is added, which spent the confirmation. */}
                {server == null && <ReauthPassword valueRef={password} label="Your password" />}
                {signInFirst && (
                  <p id={SIGN_IN_FIRST_ID} className={HELP}>
                    Connect waits for your sign-in at {signInFirst.provider.name}.
                  </p>
                )}
              </div>
            </div>
            <StepFooter error={error} status={progress}>
              <button type="button" onClick={onBack} disabled={busy} className={BUTTON_SECONDARY}>
                Back
              </button>
              <button type="button" onClick={onClose} disabled={busy} className={BUTTON_SECONDARY}>
                Cancel
              </button>
              <button
                type="submit"
                disabled={!canConnect}
                aria-busy={busy || undefined}
                aria-describedby={signInFirst ? SIGN_IN_FIRST_ID : undefined}
                className={BUTTON_PRIMARY}
              >
                {busy ? 'Connecting…' : 'Connect'}
              </button>
            </StepFooter>
          </form>
        )}

        {step === 'done' && (
          <section aria-label="Connection results" className="flex min-h-0 flex-col">
            <StepHeading
              headingRef={headingRef}
              title={allSaved ? 'GPU server connected' : 'GPU server added'}
            >
              <p className="mt-1 text-[12px] text-gray-500">
                <span className="font-mono">{server?.provider}</span> is a provider now: its keys
                are managed under Manage keys, and it can be switched off under Routing.
              </p>
            </StepHeading>
            <div className="space-y-3 overflow-y-auto px-5 py-4">
              <ul className="space-y-1.5 text-[13px]">
                {results.map((result, index) => (
                  <ResultRow
                    key={result.servedId}
                    result={result}
                    index={index}
                    disabled={busy}
                    onRetry={() => void onRetry(result.servedId)}
                  />
                ))}
              </ul>
              {results.some((result) => result.error == null && result.kind === 'model') && (
                <p className="text-[12px] text-gray-700">
                  New models are for administrators only.{' '}
                  <Link
                    href={PLAYGROUND_PATH}
                    prefetch={false}
                    className="font-medium underline hover:text-gray-900"
                  >
                    Try them in the playground
                  </Link>
                  , then open them to users under{' '}
                  <Link
                    href={ADMIN_MODELS_PATH}
                    prefetch={false}
                    className="font-medium underline hover:text-gray-900"
                  >
                    Routing → Models
                  </Link>
                  .
                </p>
              )}
              {!allSaved && (
                <p className="text-[12px] text-gray-700">
                  Add the models that were not saved under{' '}
                  <Link
                    href={ADMIN_ROUTING_PATH}
                    prefetch={false}
                    className="font-medium underline hover:text-gray-900"
                  >
                    Routing → Routes
                  </Link>
                  , with the provider <span className="font-mono">{server?.provider}</span>.
                </p>
              )}
            </div>
            <StepFooter status={progress}>
              <button type="button" onClick={onClose} disabled={busy} className={BUTTON_PRIMARY}>
                Close
              </button>
            </StepFooter>
          </section>
        )}
      </div>
    </div>
  );
}
