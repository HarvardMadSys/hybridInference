import type { Change } from '@/components/features/admin/confirm/ChangeList';
import type { ProviderRoute, RouteCapabilities, RuntimeModelCapabilities } from '@/lib/api/admin';

export type DeclaredChoice = '' | 'yes' | 'no';

/** One row of a reasoning-effort map: the level clients send, and what the upstream gets. */
export type EffortRow = { publicLevel: string; upstreamLevel: string };

/** The capability fields as typed, before they are a valid declaration. */
export type CapabilityDraft = {
  contextLength: string;
  maxOutputLength: string;
  imageInput: DeclaredChoice;
  toolCalling: DeclaredChoice;
  // Input modalities the form has no field for (audio, video): sent back as
  // they came, so saving the other fields never drops one.
  otherInputModalities: string[];
  // The route's reasoning-effort map, one row per public level, in offer order.
  // No rows: the route keeps the map it has by default (or none).
  effortRows: EffortRow[];
};

export const emptyCapabilityDraft: CapabilityDraft = {
  contextLength: '',
  maxOutputLength: '',
  imageInput: '',
  toolCalling: '',
  otherInputModalities: [],
  effortRows: [],
};

export type EffortMap = Record<string, string>;

export function effortRowsFrom(map: EffortMap | null | undefined): EffortRow[] {
  return Object.entries(map ?? {}).map(([publicLevel, upstreamLevel]) => ({
    publicLevel,
    upstreamLevel,
  }));
}

/** Whether two maps send the same levels the same way, in the same order (none = empty). */
export function sameEffortMap(a: EffortMap | null | undefined, b: EffortMap | null | undefined) {
  const left = Object.entries(a ?? {});
  const right = Object.entries(b ?? {});
  return (
    left.length === right.length &&
    left.every(([level, value], index) => right[index][0] === level && right[index][1] === value)
  );
}

/** "low → high, high → xhigh, max → max" */
export function describeEffortMap(map: EffortMap | null | undefined) {
  const entries = Object.entries(map ?? {});
  return entries.length
    ? entries.map(([level, value]) => `${level} → ${value}`).join(', ')
    : 'No mapping';
}

// The backend's rule (serving.adapters.reasoning_effort): a short token.
const EFFORT_LEVEL_RE = /^[A-Za-z0-9][A-Za-z0-9_.-]{0,31}$/;
const MAX_EFFORT_ROWS = 16;

/** The rows as a map, or why they are not one. Blank rows are ignored. */
export function readEffortRows(rows: EffortRow[]): {
  map: EffortMap | null;
  error: string | null;
} {
  const filled = rows
    .map((row) => ({
      publicLevel: row.publicLevel.trim(),
      upstreamLevel: row.upstreamLevel.trim(),
    }))
    .filter((row) => row.publicLevel || row.upstreamLevel);
  if (filled.length === 0) return { map: null, error: null };
  if (filled.length > MAX_EFFORT_ROWS) {
    return { map: null, error: `Map at most ${MAX_EFFORT_ROWS} levels.` };
  }
  const map: EffortMap = {};
  for (const row of filled) {
    if (!row.publicLevel || !row.upstreamLevel) {
      return { map: null, error: 'Fill in both levels of each row, or remove the row.' };
    }
    if (!EFFORT_LEVEL_RE.test(row.publicLevel) || !EFFORT_LEVEL_RE.test(row.upstreamLevel)) {
      return {
        map: null,
        error: 'A level is one short word: letters, digits, "_", "." or "-" (up to 32).',
      };
    }
    if (row.publicLevel in map) {
      return { map: null, error: `Public level "${row.publicLevel}" is listed twice.` };
    }
    map[row.publicLevel] = row.upstreamLevel;
  }
  return { map, error: null };
}

/** A draft holding what a route serves with now, for editing or as a new route's start. */
export function capabilityDraftFrom(capabilities: RouteCapabilities): CapabilityDraft {
  return {
    contextLength: String(capabilities.context_length),
    maxOutputLength: String(capabilities.max_output_length),
    imageInput: capabilities.input_modalities.includes('image') ? 'yes' : 'no',
    toolCalling: capabilities.supports_tools ? 'yes' : 'no',
    otherInputModalities: capabilities.input_modalities.filter(
      (modality) => modality !== 'text' && modality !== 'image',
    ),
    effortRows: effortRowsFrom(capabilities.reasoning_effort_map),
  };
}

// The backend's bound (RUNTIME_MODEL_MAX_TOKENS): the largest window a model ships with.
const MAX_DECLARED_TOKENS = 10_000_000;
const TOKEN_COUNT_ERROR = `Enter a whole number of tokens from 1 to ${MAX_DECLARED_TOKENS.toLocaleString('en-US')}.`;

function tokenCountOrNull(value: string) {
  const trimmed = value.trim();
  if (!/^\d+$/.test(trimmed)) return null;
  const parsed = Number.parseInt(trimmed, 10);
  return parsed > 0 && parsed <= MAX_DECLARED_TOKENS ? parsed : null;
}

export type CapabilityDraftReading = {
  payload: RuntimeModelCapabilities | null;
  contextLengthError: string | null;
  maxOutputLengthError: string | null;
  effortMapError: string | null;
};

// One reading of the four fields, used both for the inline messages and to
// gate the form's buttons, so a field can never block a form without saying why.
// An empty field has no message: it is visibly unanswered.
export function readCapabilityDraft(draft: CapabilityDraft): CapabilityDraftReading {
  const contextLength = tokenCountOrNull(draft.contextLength);
  const maxOutputLength = tokenCountOrNull(draft.maxOutputLength);
  const contextLengthError =
    draft.contextLength.trim() && contextLength === null ? TOKEN_COUNT_ERROR : null;
  let maxOutputLengthError =
    draft.maxOutputLength.trim() && maxOutputLength === null ? TOKEN_COUNT_ERROR : null;
  if (contextLength !== null && maxOutputLength !== null && maxOutputLength > contextLength) {
    maxOutputLengthError = 'Max output cannot exceed the context length.';
  }
  const effort = readEffortRows(draft.effortRows);
  const payload: RuntimeModelCapabilities | null =
    contextLength !== null &&
    maxOutputLength !== null &&
    maxOutputLengthError === null &&
    effort.error === null &&
    draft.imageInput &&
    draft.toolCalling
      ? {
          context_length: contextLength,
          max_output_length: maxOutputLength,
          input_modalities: [
            'text',
            ...(draft.imageInput === 'yes' ? ['image'] : []),
            ...draft.otherInputModalities,
          ],
          supports_tools: draft.toolCalling === 'yes',
          // No rows: no map is sent, which keeps the route's default one.
          ...(effort.map ? { reasoning_effort_map: effort.map } : {}),
        }
      : null;
  return { payload, contextLengthError, maxOutputLengthError, effortMapError: effort.error };
}

/**
 * Whether two declarations are the same as this form shows them. Text input is
 * implied: the form always sends it, so a declaration without it (which
 * the model catalog does not refuse) is not a different one.
 */
export function sameCapabilities(a: RouteCapabilities, b: RouteCapabilities) {
  const modalities = (capabilities: RouteCapabilities) =>
    [...new Set(capabilities.input_modalities.filter((modality) => modality !== 'text'))]
      .sort()
      .join(',');
  return (
    a.context_length === b.context_length &&
    a.max_output_length === b.max_output_length &&
    a.supports_tools === b.supports_tools &&
    modalities(a) === modalities(b) &&
    sameEffortMap(a.reasoning_effort_map, b.reasoning_effort_map)
  );
}

/**
 * Whether two drafts hold the same answers: "8192" and "08192" are one
 * count, and a value the form would refuse is compared as typed.
 */
export function sameCapabilityDraft(a: CapabilityDraft, b: CapabilityDraft) {
  const sameCount = (x: string, y: string) =>
    x.trim() === y.trim() ||
    (/^\d+$/.test(x.trim()) && /^\d+$/.test(y.trim()) && Number(x) === Number(y));
  return (
    sameCount(a.contextLength, b.contextLength) &&
    sameCount(a.maxOutputLength, b.maxOutputLength) &&
    a.imageInput === b.imageInput &&
    a.toolCalling === b.toolCalling &&
    [...a.otherInputModalities].sort().join(',') === [...b.otherInputModalities].sort().join(',') &&
    sameEffortRows(a.effortRows, b.effortRows)
  );
}

/** Whether two sets of rows hold the same answers, blank rows aside. */
function sameEffortRows(a: EffortRow[], b: EffortRow[]) {
  const answers = (rows: EffortRow[]) =>
    rows
      .map((row) => [row.publicLevel.trim(), row.upstreamLevel.trim()])
      .filter(([level, value]) => level || value)
      .map(([level, value]) => `${level}=${value}`)
      .join(',');
  return answers(a) === answers(b);
}

/** Where a route's default capabilities come from, as a label. */
export function capabilityDefaultsLabel(route: Pick<ProviderRoute, 'source'>) {
  return route.source === 'runtime'
    ? 'Default from when this route was added'
    : 'Default from model catalog';
}

/** "text, images and audio" */
export function listWords(words: string[]) {
  return words.length > 1
    ? `${words.slice(0, -1).join(', ')} and ${words[words.length - 1]}`
    : words.join('');
}

/** "131,072 context · 65,536 output · text and images · tools" */
export function describeCapabilities(capabilities: RouteCapabilities) {
  const media = capabilities.input_modalities
    .filter((modality) => modality !== 'text')
    .map((modality) => (modality === 'image' ? 'images' : modality));
  return [
    `${capabilities.context_length.toLocaleString('en-US')} context`,
    `${capabilities.max_output_length.toLocaleString('en-US')} output`,
    media.length ? listWords(['text', ...media]) : 'text only',
    capabilities.supports_tools ? 'tools' : 'no tools',
    ...(capabilities.reasoning_effort_map && Object.keys(capabilities.reasoning_effort_map).length
      ? [`effort ${Object.keys(capabilities.reasoning_effort_map).join(', ')}`]
      : []),
  ].join(' · ');
}

/** One row per capability, as the form names them, for listing changes. */
function capabilityRows(capabilities: RouteCapabilities): Change[] {
  const others = capabilities.input_modalities.filter(
    (modality) => modality !== 'text' && modality !== 'image',
  );
  return [
    {
      label: 'Context length',
      after: `${capabilities.context_length.toLocaleString('en-US')} tokens`,
    },
    {
      label: 'Max output',
      after: `${capabilities.max_output_length.toLocaleString('en-US')} tokens`,
    },
    {
      label: 'Image input',
      after: capabilities.input_modalities.includes('image') ? 'Accepts images' : 'Text only',
    },
    ...(others.length ? [{ label: 'Other input', after: listWords(others) }] : []),
    { label: 'Tool calling', after: capabilities.supports_tools ? 'Supported' : 'Not supported' },
    { label: 'Reasoning effort', after: describeEffortMap(capabilities.reasoning_effort_map) },
  ];
}

/** The capabilities that differ, `before → after`, in the form's order. */
export function capabilityChanges(before: RouteCapabilities, after: RouteCapabilities): Change[] {
  const old = new Map(capabilityRows(before).map((row) => [row.label, row.after]));
  const next = capabilityRows(after);
  const labels = new Set(next.map((row) => row.label));
  return [
    ...next
      .filter((row) => old.get(row.label) !== row.after)
      .map((row) => ({
        label: row.label,
        before: old.get(row.label) ?? '(none)',
        after: row.after,
      })),
    ...[...old]
      .filter(([label]) => !labels.has(label))
      .map(([label, value]) => ({ label, before: value, after: '(none)' })),
  ];
}
