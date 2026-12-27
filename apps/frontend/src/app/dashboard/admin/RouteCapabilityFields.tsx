import { Select } from '@/components/ui/Select';
import type { ProviderRoute } from '@/lib/api/admin';
import { nonStandardEffortLevels, STANDARD_EFFORT_LEVELS } from '@/lib/utils/reasoningEffort';

import {
  describeEffortMap,
  effortRowsFrom,
  listWords,
  readEffortRows,
  type CapabilityDraft,
  type CapabilityDraftReading,
  type DeclaredChoice,
  type EffortMap,
  type EffortRow,
} from './routeCapabilities';

export {
  capabilityChanges,
  capabilityDefaultsLabel,
  capabilityDraftFrom,
  describeCapabilities,
  describeEffortMap,
  emptyCapabilityDraft,
  readCapabilityDraft,
  readEffortRows,
  sameCapabilities,
  sameCapabilityDraft,
  sameEffortMap,
  type CapabilityDraft,
  type CapabilityDraftReading,
  type DeclaredChoice,
  type EffortRow,
} from './routeCapabilities';

const FIELD_CLASS =
  'mt-1 w-full rounded-lg border border-gray-200 bg-white px-3 py-2 text-[13px] focus:border-gray-400 focus:outline-none';

/** What the form knows about an existing route's reasoning effort. */
export type RouteEffortContext = {
  /** The route's adapter sends `reasoning_effort`; otherwise no map can apply. */
  mappable: boolean;
  /** The public levels the live route offers clients now (`null`: unknown). */
  published?: string[] | null;
  /** Current public levels, omitted when creating a model. */
  modelLevels?: string[] | null;
  coverage?: ProviderRoute['model_reasoning_coverage'];
  original?: Pick<
    ProviderRoute,
    'reasoning_included' | 'reasoning_efforts_published' | 'self_hosted'
  >;
  draftLocal?: boolean;
  /** The map the route has without a console value, kept when no rows are set. */
  defaultMap?: EffortMap | null;
  presetLabel?: string | null;
  source?: ProviderRoute['reasoning_effort_source'];
  onRestore?: () => void;
};

function CoveragePreview({
  context,
  levels,
}: {
  context: RouteEffortContext;
  levels: string[] | null | undefined;
}) {
  const { coverage, original, draftLocal } = context;
  if (!coverage) return null;
  const included = !original || original.reasoning_included;
  // Replace only the edited route's contribution. The server counts every
  // eligible route, including engines hidden from the generic route editor.
  const counts = new Map(coverage.levels.map((row) => [row.effort, { ...row }]));
  if (coverage.default_effort && !counts.has(coverage.default_effort)) {
    counts.set(coverage.default_effort, { effort: coverage.default_effort, local: 0, cloud: 0 });
  }
  if (included && levels) {
    for (const name of original?.reasoning_efforts_published ?? []) {
      const row = counts.get(name);
      if (row) row[original?.self_hosted ? 'local' : 'cloud']--;
    }
    for (const name of levels) {
      const row = counts.get(name) ?? { effort: name, local: 0, cloud: 0 };
      row[draftLocal ? 'local' : 'cloud']++;
      counts.set(name, row);
    }
  }
  return (
    <div className="mt-2 rounded-lg border border-gray-200 p-3 text-[12px]">
      <p className="font-medium text-gray-800">Reasoning coverage</p>
      <p className="mt-1 text-gray-500">
        {!included
          ? 'This route does not serve interactive requests. Coverage stays unchanged.'
          : levels
            ? 'Estimated coverage with this mapping on enabled interactive routes.'
            : 'Current coverage. An enabled route needs a mapping or preset.'}
      </p>
      <ul className="mt-2 space-y-1">
        {Array.from(counts.values(), ({ effort, local, cloud }) => {
          const total = local + cloud;
          const isDefault = coverage.default_effort === effort;
          const label = !total
            ? isDefault
              ? 'No route left for the default'
              : 'No longer listed'
            : [
                local && `${local} local`,
                cloud && `${cloud} cloud`,
                !local && 'Cloud only',
                total === 1 && 'Single route',
              ]
                .filter(Boolean)
                .join(' · ');
          return (
            <li key={effort} className="flex flex-wrap justify-between gap-x-3">
              <span className="text-gray-800">
                {effort}
                {isDefault && ' (default)'}
              </span>
              <span className={total < 2 || !local ? 'text-amber-700' : 'text-gray-600'}>
                {label}
              </span>
            </li>
          );
        })}
      </ul>
    </div>
  );
}

function ReasoningEffortFields({
  idPrefix,
  rows,
  error,
  onChange,
  context,
  disabled,
}: {
  idPrefix: string;
  rows: EffortRow[];
  error: string | null;
  onChange: (rows: EffortRow[]) => void;
  context?: RouteEffortContext;
  disabled: boolean;
}) {
  const labelId = `${idPrefix}-effort-label`;
  if (context && !context.mappable) {
    return (
      <div className="mt-4">
        <p id={labelId} className="text-[12px] font-medium text-gray-500">
          Reasoning effort levels
        </p>
        <p className="mt-1 text-[11px] leading-5 text-gray-500">
          Effort capability has not been declared for this route. Its adapter has no
          reasoning_effort mapping.
        </p>
      </div>
    );
  }
  const update = (index: number, change: Partial<EffortRow>) =>
    onChange(rows.map((row, at) => (at === index ? { ...row, ...change } : row)));
  const customMap = readEffortRows(rows).map;
  const defaultMap = context?.defaultMap;
  const levels = customMap
    ? Object.keys(customMap)
    : defaultMap
      ? Object.keys(defaultMap)
      : context?.published;
  const source = customMap
    ? context?.source === 'configured'
      ? 'Route configuration'
      : 'Custom mapping'
    : context?.presetLabel
      ? `Preset · ${context.presetLabel}`
      : defaultMap || context?.source === 'configured'
        ? 'Route configuration'
        : null;
  const modelLevels = context?.coverage ? undefined : context?.modelLevels;
  // A legacy model lists only the levels every route takes, so a level this route
  // leaves out is one the model's listing loses.
  const dropped =
    levels && modelLevels ? modelLevels.filter((level) => !levels.includes(level)) : [];
  // A route whose levels are unknown leaves the model listing none at all.
  // Only `null` says so: a new route's are not known here, and it may still
  // take the model's catalog levels.
  const losesAll = levels === null && Boolean(modelLevels?.length);
  const unusual = nonStandardEffortLevels(
    rows.map((row) => row.publicLevel.trim()).filter((level) => level !== ''),
  );
  const suggestionsId = `${idPrefix}-effort-suggestions`;
  return (
    <div className="mt-4" role="group" aria-labelledby={labelId}>
      <p id={labelId} className="text-[12px] font-medium text-gray-500">
        Reasoning effort levels
      </p>
      <p className="mt-1 text-[12px] leading-5 text-gray-700">
        {levels == null
          ? 'Effort capability has not been declared for this route.'
          : levels.length
            ? `Client choices on this route: ${levels.join(', ')}`
            : 'This route offers no effort choices. The model keeps its usual thinking behavior.'}
      </p>
      {source && <p className="mt-1 text-[11px] text-gray-500">{source}</p>}
      {context?.coverage && !error && <CoveragePreview context={context} levels={levels} />}
      {modelLevels !== undefined && (
        <p className="mt-1 text-[11px] leading-5 text-gray-500">
          {modelLevels === null
            ? 'The model lists no levels in /v1/models while any of its routes has unknown levels.'
            : modelLevels.length
              ? `The model lists ${modelLevels.join(', ')} in /v1/models, the levels all its routes take.`
              : 'The model lists no levels in /v1/models.'}
        </p>
      )}
      {dropped.length > 0 && (
        <p className="mt-1 text-[11px] leading-5 text-amber-700">
          This route does not take {listWords(dropped)}, which the model lists now. A model lists
          only the levels every one of its routes takes.
        </p>
      )}
      {losesAll && modelLevels && (
        <p className="mt-1 text-[11px] leading-5 text-amber-700">
          This route&apos;s levels are unknown, so the model would stop listing{' '}
          {listWords(modelLevels)} in /v1/models. Add a mapping to keep them.
        </p>
      )}
      <details className="mt-2 rounded-lg border border-gray-200 px-3 py-2">
        <summary className="cursor-pointer text-[12px] font-medium text-gray-700">
          Advanced mapping
        </summary>
        <p className="mt-2 text-[11px] leading-5 text-gray-500">
          Map each public level, the name clients send, to the value sent upstream as
          reasoning_effort. The standard names are {STANDARD_EFFORT_LEVELS.join(', ')}. A custom
          mapping replaces the default and limits the route to the public levels listed here.
        </p>
        <datalist id={suggestionsId}>
          {STANDARD_EFFORT_LEVELS.map((level) => (
            <option key={level} value={level} />
          ))}
        </datalist>
        {rows.length === 0 && defaultMap && (
          <div className="mt-2 flex flex-wrap items-center gap-2">
            <span className="text-[12px] text-gray-700">{describeEffortMap(defaultMap)}</span>
            <button
              type="button"
              onClick={() => onChange(effortRowsFrom(defaultMap))}
              disabled={disabled}
              className="rounded-lg border border-gray-200 px-3 py-1.5 text-[12px] text-gray-700 hover:bg-gray-50"
            >
              Customize mapping
            </button>
          </div>
        )}
        {rows.map((row, index) => (
          <div key={index} className="mt-2 flex items-center gap-2">
            <input
              aria-label={`Public level ${index + 1}`}
              placeholder="Public level, e.g. high"
              list={suggestionsId}
              value={row.publicLevel}
              onChange={(event) => update(index, { publicLevel: event.target.value })}
              disabled={disabled}
              className={`${FIELD_CLASS} mt-0`}
            />
            <span aria-hidden className="text-gray-500">
              →
            </span>
            <input
              aria-label={`Upstream value ${index + 1}`}
              placeholder="Sent upstream as"
              value={row.upstreamLevel}
              onChange={(event) => update(index, { upstreamLevel: event.target.value })}
              disabled={disabled}
              className={`${FIELD_CLASS} mt-0`}
            />
            <button
              type="button"
              onClick={() => onChange(rows.filter((_row, at) => at !== index))}
              disabled={disabled}
              className="shrink-0 rounded-lg border border-gray-200 px-2 py-2 text-[12px] text-gray-600 hover:bg-gray-50"
            >
              Remove
            </button>
          </div>
        ))}
        {(rows.length > 0 || !defaultMap) && (
          <button
            type="button"
            onClick={() => onChange([...rows, { publicLevel: '', upstreamLevel: '' }])}
            disabled={disabled}
            className="mt-2 rounded-lg border border-gray-200 px-3 py-1.5 text-[12px] text-gray-700 hover:bg-gray-50"
          >
            Add level
          </button>
        )}
        {error && <p className="mt-1 text-[11px] leading-5 text-red-600">{error}</p>}
        {unusual.length > 0 && (
          <p className="mt-1 text-[11px] leading-5 text-amber-700">
            {unusual.length === 1 ? 'Not a standard name' : 'Not standard names'}:{' '}
            {listWords(unusual)}. Most clients offer only the standard names, and the Anthropic
            model list shows only low, medium, high, xhigh and max.
          </p>
        )}
        {context?.onRestore && (
          <button
            type="button"
            onClick={context.onRestore}
            disabled={disabled}
            className="ml-2 mt-2 rounded px-1 text-[12px] font-medium text-gray-900 hover:bg-gray-100"
          >
            Use default effort settings
          </button>
        )}
      </details>
    </div>
  );
}

export function RouteCapabilityFields({
  idPrefix,
  draft,
  reading,
  onChange,
  help,
  disabled = false,
  effort,
}: {
  idPrefix: string;
  draft: CapabilityDraft;
  reading: CapabilityDraftReading;
  onChange: (change: Partial<CapabilityDraft>) => void;
  help: string;
  /** While the values are being written: they stay what was saved. */
  disabled?: boolean;
  /** An existing route's effort facts; omitted for a route being added. */
  effort?: RouteEffortContext;
}) {
  return (
    <div>
      <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
        <div>
          <label
            className="text-[12px] font-medium text-gray-500"
            htmlFor={`${idPrefix}-context-length`}
          >
            Context length (tokens)
          </label>
          <input
            id={`${idPrefix}-context-length`}
            type="number"
            min="1"
            step="1"
            value={draft.contextLength}
            onChange={(event) => onChange({ contextLength: event.target.value })}
            disabled={disabled}
            className={FIELD_CLASS}
            required
          />
          {reading.contextLengthError && (
            <p className="mt-1 text-[11px] leading-5 text-red-600">{reading.contextLengthError}</p>
          )}
        </div>
        <div>
          <label
            className="text-[12px] font-medium text-gray-500"
            htmlFor={`${idPrefix}-max-output-length`}
          >
            Max output (tokens)
          </label>
          <input
            id={`${idPrefix}-max-output-length`}
            type="number"
            min="1"
            step="1"
            value={draft.maxOutputLength}
            onChange={(event) => onChange({ maxOutputLength: event.target.value })}
            disabled={disabled}
            className={FIELD_CLASS}
            required
          />
          {reading.maxOutputLengthError && (
            <p className="mt-1 text-[11px] leading-5 text-red-600">
              {reading.maxOutputLengthError}
            </p>
          )}
        </div>
        <div>
          <label
            className="text-[12px] font-medium text-gray-500"
            htmlFor={`${idPrefix}-image-input`}
          >
            Image input
          </label>
          <Select<DeclaredChoice>
            id={`${idPrefix}-image-input`}
            value={draft.imageInput}
            onValueChange={(imageInput) => onChange({ imageInput })}
            disabled={disabled}
            // "" is unanswered, not "no": the form stays invalid until one is chosen.
            options={[
              { value: '', label: 'Choose…' },
              { value: 'no', label: 'Text only' },
              { value: 'yes', label: 'Accepts images' },
            ]}
            aria-required
            size="lg"
            className="mt-1 w-full"
          />
        </div>
        <div>
          <label
            className="text-[12px] font-medium text-gray-500"
            htmlFor={`${idPrefix}-tool-calling`}
          >
            Tool calling
          </label>
          <Select<DeclaredChoice>
            id={`${idPrefix}-tool-calling`}
            value={draft.toolCalling}
            onValueChange={(toolCalling) => onChange({ toolCalling })}
            disabled={disabled}
            options={[
              { value: '', label: 'Choose…' },
              { value: 'no', label: 'Not supported' },
              { value: 'yes', label: 'Supported' },
            ]}
            aria-required
            size="lg"
            className="mt-1 w-full"
          />
        </div>
      </div>
      {draft.otherInputModalities.length > 0 && (
        <p className="mt-1 text-[11px] leading-5 text-gray-500">
          Also accepts {listWords(draft.otherInputModalities)} input, which this form leaves as
          declared.
        </p>
      )}
      <p className="mt-1 text-[11px] leading-5 text-gray-500">{help}</p>
      <ReasoningEffortFields
        idPrefix={idPrefix}
        rows={draft.effortRows}
        error={reading.effortMapError}
        onChange={(effortRows) => onChange({ effortRows })}
        context={effort}
        disabled={disabled}
      />
    </div>
  );
}
