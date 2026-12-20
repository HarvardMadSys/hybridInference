'use client';

import { useId, useMemo, useState, type ReactNode } from 'react';
import Link from 'next/link';
import { useQuery } from '@tanstack/react-query';
import { nimbusInstancesQuery } from '@/lib/api/nimbus';

import {
  BUTTON_DANGER,
  BUTTON_GHOST,
  BUTTON_SECONDARY,
  CHECKBOX,
  CONTROL,
  FIELD_INVALID,
  TEXT_FIELD,
} from '@/components/features/admin/adminStyles';
import { routingModelPath } from '@/components/features/admin/routingRoutes';
import { Select } from '@/components/ui/Select';
import type { ConfigEntry } from '@/lib/api/config';
import { STANDARD_EFFORT_LEVELS } from '@/lib/utils/reasoningEffort';

import { currentInput, type ConfigDraft } from './configDrafts';
import {
  isJsonObject,
  parseDocument,
  sameJson,
  type JsonObject,
  type JsonValue,
} from './documentFields';
import {
  ADAPTER_KINDS,
  ADMISSIONS,
  DEPLOYMENT_TYPES,
  MODEL_TYPES,
  NIMBUS_REMOTE_ROUTERS,
  ROUTERS,
  ROUTE_CAPABILITY_KEYS,
  adapterLabel,
  advancedKeys,
  catalogText,
  catalogWithModels,
  duplicateModel,
  effectiveRouter,
  isManagedSocket,
  listAt,
  modelProblems,
  namedInRefusal,
  newModel,
  newRoute,
  nimbusCloudMaxInputTokens,
  nimbusCloudTtft,
  nimbusRemoteRouter,
  otherRouteKeys,
  parseCatalog,
  parseList,
  parseNumberField,
  routesOf,
  stringAt,
  validLeaseSocket,
  withAdvancedKeys,
  withExplicitRoutes,
  withKey,
  withNimbusCloudMaxInputTokens,
  withNimbusCloudTtftField,
  withNimbusRemoteRouter,
  withRouter,
  type NimbusRemoteRouter,
} from './modelCatalog';
import { NOT_A_LOGIN_FIELD } from './notALoginField';
import { POLICY_DEFAULTS } from './routingPolicy';

type View = 'models' | 'json';

/** With more models than this, a search narrows the list. */
const SEARCH_FROM = 5;

const LABEL = 'mb-1 block text-[12px] font-medium text-gray-700';
const HINT = 'mt-1 text-[11px] text-gray-500';
const SECTION_TITLE = 'mb-2 text-[11px] font-semibold uppercase tracking-wide text-gray-500';
const CHIP = 'rounded bg-gray-100 px-1.5 py-0.5 text-[11px] font-medium text-gray-600';
const LINK = 'font-medium text-gray-700 underline hover:text-gray-900';

/** What the editor has made of the catalog, and the draft it last reported. */
interface Session {
  draft: ConfigDraft | undefined;
  saved: string;
  /** A stable key per model, by position, so a card keeps its state as models move. */
  uids: string[];
  /** Field texts that are not a value of their type, by `<uid>:<field>`. */
  errors: Record<string, string>;
  /** Bumped when the catalog changed elsewhere: the buffered fields start again. */
  generation: number;
}

let uidCounter = 0;
const nextUid = () => `m${(uidCounter += 1)}`;

/**
 * The model catalog's editor: each model a card, its fields grouped the way an
 * administrator thinks of them -- what it is called, what it can do, how it is
 * routed, and the endpoints that serve it -- with models and routes added,
 * copied, reordered and removed in place. What the form does not cover stays
 * editable as a model's own JSON, and the whole document is a click away. The
 * draft is the catalog's JSON text, so saving, discarding and conflicts work
 * as they do for any setting.
 */
export function ModelCatalogEditor({
  entry,
  draft,
  onChange,
  json,
  labelId,
  describedBy,
  serverError,
  disabled = false,
  defaultRouter = POLICY_DEFAULTS.default_router,
  linkToRoutes = false,
}: {
  entry: ConfigEntry;
  draft: ConfigDraft | undefined;
  onChange: (key: string, draft: ConfigDraft | undefined) => void;
  /** The catalog's JSON view: the setting's own text editor. */
  json: ReactNode;
  labelId: string;
  describedBy?: string;
  serverError?: string;
  disabled?: boolean;
  /** Resolved gateway `default_router` from `ROUTING_POLICY`, used for models that omit `router`. */
  defaultRouter?: string;
  /**
   * Link each model to its routes on Routing → Routes, where what a route
   * accepts is edited. Off in the setup wizard, which the link would leave.
   */
  linkToRoutes?: boolean;
}) {
  const text = String(currentInput(entry, draft));
  const catalog = useMemo(() => parseCatalog(text), [text]);
  const [view, setView] = useState<View>(() => (catalog !== null ? 'models' : 'json'));
  const shown: View = view === 'models' && catalog !== null ? 'models' : 'json';

  let note = 'The whole catalog as JSON.';
  if (shown === 'models') note = 'Each model is a card. Changes apply after Save and a restart.';
  else if (parseDocument(text) === null)
    note = 'This text is not a JSON object; correct it to edit models.';
  else if (catalog === null) {
    note =
      'This catalog has a shape (or a number) the model editor cannot keep exactly; edit it as JSON.';
  }

  return (
    <div>
      <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
        <p className="text-[11px] text-gray-500">{note}</p>
        <div
          role="group"
          aria-label={`Edit ${entry.key} as`}
          className="inline-flex shrink-0 rounded-md border border-gray-200 bg-gray-50 p-0.5 text-[12px]"
        >
          {(['models', 'json'] as const).map((option) => (
            <button
              key={option}
              type="button"
              aria-pressed={shown === option}
              disabled={option === 'models' && catalog === null}
              onClick={() => setView(option)}
              className={`inline-flex min-h-[32px] items-center rounded px-3 font-medium transition disabled:cursor-not-allowed disabled:opacity-40 ${
                shown === option
                  ? 'bg-white text-gray-900 shadow-sm'
                  : 'text-gray-500 hover:text-gray-900'
              }`}
            >
              {option === 'models' ? 'Models' : 'JSON'}
            </button>
          ))}
        </div>
      </div>
      {shown === 'models' && catalog !== null ? (
        <CatalogForm
          entry={entry}
          draft={draft}
          onChange={onChange}
          labelId={labelId}
          describedBy={describedBy}
          serverError={serverError}
          disabled={disabled}
          defaultRouter={defaultRouter}
          linkToRoutes={linkToRoutes}
        />
      ) : (
        json
      )}
    </div>
  );
}

function CatalogForm({
  entry,
  draft,
  onChange,
  labelId,
  describedBy,
  serverError,
  disabled,
  defaultRouter,
  linkToRoutes,
}: {
  entry: ConfigEntry;
  draft: ConfigDraft | undefined;
  onChange: (key: string, draft: ConfigDraft | undefined) => void;
  labelId: string;
  describedBy?: string;
  serverError?: string;
  disabled: boolean;
  defaultRouter: string;
  linkToRoutes: boolean;
}) {
  const listId = useId();
  const savedText = String(currentInput(entry, undefined));
  const text = String(currentInput(entry, draft));
  // The form is only shown for a text that parses.
  const catalog = useMemo(() => parseCatalog(text) ?? { document: {}, models: [] }, [text]);
  const { models } = catalog;

  const [session, setSession] = useState<Session>(() => ({
    draft,
    saved: savedText,
    uids: models.map(nextUid),
    errors: {},
    generation: 0,
  }));
  let current = session;
  // Changed somewhere else -- Discard, the JSON view, a save, a reload: the
  // fields start again from the catalog as it is now.
  if (
    session.draft !== draft ||
    (draft === undefined && session.saved !== savedText) ||
    session.uids.length !== models.length
  ) {
    current = {
      draft,
      saved: savedText,
      uids: session.uids.length === models.length ? session.uids : models.map(nextUid),
      errors: {},
      generation: session.generation + 1,
    };
    setSession(current);
  }

  const [expanded, setExpanded] = useState<Set<string>>(() => {
    const open = new Set<string>();
    current.uids.forEach((uid, index) => {
      const id = stringAt(models[index], 'id');
      if (models.length <= 2 || namedInRefusal(serverError, id)) open.add(uid);
    });
    return open;
  });
  const [search, setSearch] = useState('');
  const [confirmRemove, setConfirmRemove] = useState<string | null>(null);

  const problems = useMemo(() => modelProblems(models, defaultRouter), [models, defaultRouter]);
  const saved = useMemo(() => parseDocument(savedText), [savedText]);

  /** Report the catalog these models make, with every complaint the form has. */
  const commit = (next: JsonObject[], uids: string[], errors: Record<string, string>) => {
    const document = catalogWithModels(catalog, next);
    const formProblems = Object.values(modelProblems(next, defaultRouter)).flat();
    const fieldProblems = Object.values(errors);
    const all = [...formProblems, ...fieldProblems];
    let nextDraft: ConfigDraft | undefined;
    // The saved catalog again is no edit, whatever it already had wrong: only
    // text a field could not read keeps a draft alive.
    if (fieldProblems.length === 0 && saved !== null && sameJson(document, saved)) {
      nextDraft = undefined;
    } else {
      nextDraft = {
        kind: 'value',
        value: catalogText(document),
        ...(all.length > 0
          ? {
              error: all.length === 1 ? all[0] : `${all.length} problems in the catalog: ${all[0]}`,
            }
          : {}),
      };
    }
    setSession({ ...current, draft: nextDraft, uids, errors });
    onChange(entry.key, nextDraft);
  };

  const setModel = (index: number, model: JsonObject, dropErrorPrefixes?: readonly string[]) => {
    let errors = current.errors;
    if (dropErrorPrefixes && dropErrorPrefixes.length > 0) {
      const uid = current.uids[index];
      errors = Object.fromEntries(
        Object.entries(current.errors).filter(
          ([key]) => !dropErrorPrefixes.some((prefix) => key.startsWith(`${uid}:${prefix}`)),
        ),
      );
    }
    commit(
      models.map((item, i) => (i === index ? model : item)),
      current.uids,
      errors,
    );
  };

  const setFieldError = (key: string, error: string | null) => {
    const errors = { ...current.errors };
    if (error) errors[key] = error;
    else delete errors[key];
    if (errors[key] === current.errors[key]) return;
    commit(models, current.uids, errors);
  };

  /** Errors that belong to a model, dropped when it goes. */
  const errorsWithout = (uid: string) =>
    Object.fromEntries(
      Object.entries(current.errors).filter(([key]) => !key.startsWith(`${uid}:`)),
    );

  const ids = models.map((model) => stringAt(model, 'id'));
  const addModel = () => {
    const uid = nextUid();
    commit([...models, newModel(ids)], [...current.uids, uid], current.errors);
    setExpanded((open) => new Set(open).add(uid));
    setSearch('');
  };
  const duplicate = (index: number) => {
    const uid = nextUid();
    const next = [...models];
    next.splice(index + 1, 0, duplicateModel(models[index], ids));
    const uids = [...current.uids];
    uids.splice(index + 1, 0, uid);
    commit(next, uids, current.errors);
    setExpanded((open) => new Set(open).add(uid));
  };
  const remove = (index: number) => {
    const uid = current.uids[index];
    commit(
      models.filter((_, i) => i !== index),
      current.uids.filter((_, i) => i !== index),
      errorsWithout(uid),
    );
    setConfirmRemove(null);
  };
  const move = (index: number, by: -1 | 1) => {
    const to = index + by;
    if (to < 0 || to >= models.length) return;
    const next = [...models];
    const uids = [...current.uids];
    [next[index], next[to]] = [next[to], next[index]];
    [uids[index], uids[to]] = [uids[to], uids[index]];
    commit(next, uids, current.errors);
  };
  const toggle = (uid: string) =>
    setExpanded((open) => {
      const next = new Set(open);
      if (next.has(uid)) next.delete(uid);
      else next.add(uid);
      return next;
    });

  const needle = search.trim().toLowerCase();
  const matches = (model: JsonObject) =>
    !needle ||
    ['id', 'name', 'provider', 'provider_model_id'].some((key) =>
      stringAt(model, key).toLowerCase().includes(needle),
    ) ||
    listAt(model, 'aliases').toLowerCase().includes(needle);
  const routeCount = models.reduce((sum, model) => sum + (routesOf(model)?.length ?? 1), 0);
  const allOpen = current.uids.length > 0 && current.uids.every((uid) => expanded.has(uid));
  const otherTopLevel = Object.keys(catalog.document).filter((key) => key !== 'models');

  return (
    <fieldset
      disabled={disabled}
      aria-labelledby={labelId}
      aria-describedby={describedBy}
      className="min-w-0 space-y-3"
    >
      <datalist id={`${listId}-kinds`}>
        {ADAPTER_KINDS.map((kind) => (
          <option key={kind} value={kind} label={adapterLabel(kind)} />
        ))}
      </datalist>
      <div className="flex flex-wrap items-center gap-2">
        <p className="mr-auto text-[12px] text-gray-600">
          <span className="font-semibold text-gray-900">{models.length}</span>{' '}
          {models.length === 1 ? 'model' : 'models'} ·{' '}
          <span className="font-semibold text-gray-900">{routeCount}</span>{' '}
          {routeCount === 1 ? 'route' : 'routes'}
        </p>
        {models.length > SEARCH_FROM ? (
          <input
            type="search"
            value={search}
            onChange={(event) => setSearch(event.target.value)}
            placeholder="Search by id, name, provider or alias"
            aria-label="Search models"
            className={`${CONTROL} w-full sm:w-72`}
          />
        ) : null}
        {models.length > 1 ? (
          <button
            type="button"
            className={BUTTON_GHOST}
            onClick={() => setExpanded(allOpen ? new Set() : new Set(current.uids))}
          >
            {allOpen ? 'Collapse all' : 'Expand all'}
          </button>
        ) : null}
        <button type="button" className={BUTTON_SECONDARY} onClick={addModel}>
          + Add model
        </button>
      </div>

      {models.length === 0 ? (
        <div className="rounded-lg border border-dashed border-gray-300 px-4 py-8 text-center">
          <p className="text-[13px] font-medium text-gray-800">No models yet</p>
          <p className="mt-1 text-[12px] text-gray-500">
            Add a model, name the provider that serves it, and point a route at its endpoint.
          </p>
          <button type="button" className={`${BUTTON_SECONDARY} mt-3`} onClick={addModel}>
            + Add the first model
          </button>
        </div>
      ) : null}

      <ul className="space-y-2">
        {models.map((model, index) => {
          if (!matches(model)) return null;
          const uid = current.uids[index];
          const id = stringAt(model, 'id');
          return (
            <ModelCard
              key={uid}
              uid={uid}
              generation={current.generation}
              index={index}
              count={models.length}
              model={model}
              open={expanded.has(uid)}
              problems={problems[index] ?? []}
              fieldErrors={Object.entries(current.errors)
                .filter(([key]) => key.startsWith(`${uid}:`))
                .map(([, message]) => message)}
              refused={namedInRefusal(serverError, id)}
              kindsListId={`${listId}-kinds`}
              defaultRouter={defaultRouter}
              linkToRoutes={linkToRoutes}
              confirmingRemove={confirmRemove === uid}
              onToggle={() => toggle(uid)}
              onChange={(next, dropErrorPrefixes) => setModel(index, next, dropErrorPrefixes)}
              onFieldError={(field, error) => setFieldError(`${uid}:${field}`, error)}
              onMove={(by) => move(index, by)}
              onDuplicate={() => duplicate(index)}
              onAskRemove={() => setConfirmRemove(uid)}
              onCancelRemove={() => setConfirmRemove(null)}
              onRemove={() => remove(index)}
            />
          );
        })}
      </ul>
      {needle && !models.some(matches) ? (
        <p className="text-[12px] text-gray-500">No model matches “{search.trim()}”.</p>
      ) : null}
      {otherTopLevel.length > 0 ? (
        <p className="text-[11px] text-gray-500">
          The catalog also has {otherTopLevel.map((key) => `“${key}”`).join(', ')}, kept as they
          are; edit them in JSON.
        </p>
      ) : null}
    </fieldset>
  );
}

function ModelCard({
  uid,
  generation,
  index,
  count,
  model,
  open,
  problems,
  fieldErrors,
  refused,
  kindsListId,
  defaultRouter,
  linkToRoutes,
  confirmingRemove,
  onToggle,
  onChange,
  onFieldError,
  onMove,
  onDuplicate,
  onAskRemove,
  onCancelRemove,
  onRemove,
}: {
  uid: string;
  generation: number;
  index: number;
  count: number;
  model: JsonObject;
  open: boolean;
  problems: string[];
  fieldErrors: string[];
  refused: boolean;
  kindsListId: string;
  defaultRouter: string;
  linkToRoutes: boolean;
  confirmingRemove: boolean;
  onToggle: () => void;
  onChange: (model: JsonObject, dropErrorPrefixes?: readonly string[]) => void;
  onFieldError: (field: string, error: string | null) => void;
  onMove: (by: -1 | 1) => void;
  onDuplicate: () => void;
  onAskRemove: () => void;
  onCancelRemove: () => void;
  onRemove: () => void;
}) {
  const baseId = useId();
  const id = stringAt(model, 'id');
  const name = stringAt(model, 'name');
  const provider = stringAt(model, 'provider');
  const routes = routesOf(model);
  // The catalog's own values for what its routes accept: only their defaults.
  const capabilityDefaults = ROUTE_CAPABILITY_KEYS.some((key) => key in model);
  const explicitRouter = stringAt(model, 'router');
  const router = effectiveRouter(model, defaultRouter);
  const cloudTtft = nimbusCloudTtft(model);
  const cloudMaxInputTokens = nimbusCloudMaxInputTokens(model);
  const issues = [...problems, ...fieldErrors];
  const flagged = issues.length > 0 || refused;
  const set = (key: string, value: JsonValue | undefined) => onChange(withKey(model, key, value));
  /** A text field: blank removes the key, so the gateway's default applies. */
  const setText = (key: string, value: string) => set(key, value === '' ? undefined : value);
  const fid = (field: string) => `${baseId}-${field}`;
  const bufferKey = (field: string) => `${generation}-${uid}-${field}`;

  return (
    <li
      data-model-card={id}
      className={`rounded-lg border bg-white ${flagged ? 'border-red-300' : 'border-gray-200'}`}
    >
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1 px-3 py-2">
        <button
          type="button"
          onClick={onToggle}
          aria-expanded={open}
          aria-controls={`${baseId}-body`}
          className="flex min-h-8 min-w-0 flex-1 basis-full items-center gap-2 text-left sm:basis-0"
        >
          <span
            aria-hidden
            className={`inline-block text-[10px] text-gray-500 transition-transform ${open ? 'rotate-90' : ''}`}
          >
            ▶
          </span>
          <span
            className="min-w-0 truncate font-mono text-[13px] font-semibold text-gray-900"
            title={id || undefined}
          >
            {id || <span className="italic text-red-600">no id</span>}
          </span>
          {name && name !== id ? (
            <span className="hidden min-w-0 truncate text-[12px] text-gray-500 sm:inline">
              {name}
            </span>
          ) : null}
        </button>
        <div className="flex flex-wrap items-center gap-1.5">
          {provider ? <span className={CHIP}>{adapterLabel(provider)}</span> : null}
          <span className={CHIP}>
            {routes ? `${routes.length} ${routes.length === 1 ? 'route' : 'routes'}` : '1 endpoint'}
          </span>
          {router ? <span className={CHIP}>{router}</span> : null}
          {stringAt(model, 'model_type') === 'embedding' ? (
            <span className={CHIP}>embedding</span>
          ) : null}
          {flagged ? (
            <span className="rounded bg-red-100 px-1.5 py-0.5 text-[11px] font-medium text-red-700">
              {issues.length > 0 ? `${issues.length} to fix` : 'refused'}
            </span>
          ) : null}
        </div>
      </div>

      {open ? (
        <div id={`${baseId}-body`} className="space-y-5 border-t border-gray-100 px-3 py-4 sm:px-4">
          {issues.length > 0 ? (
            <ul className="list-disc space-y-0.5 rounded-md bg-red-50 py-2 pl-7 pr-3 text-[12px] text-red-700">
              {issues.map((issue) => (
                <li key={issue}>{issue}</li>
              ))}
            </ul>
          ) : null}

          <section>
            <h4 className={SECTION_TITLE}>Identity</h4>
            <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-3">
              <TextInput
                id={fid('id')}
                label="Model id"
                required
                mono
                value={id}
                invalid={problems.some((problem) => problem.includes(' id'))}
                hint="What clients send as model."
                onChange={(value) => set('id', value)}
              />
              <TextInput
                id={fid('name')}
                label="Display name"
                value={name}
                placeholder={id || undefined}
                hint="Shown in the console; defaults to the id."
                onChange={(value) => setText('name', value)}
              />
              <TextInput
                id={fid('provider')}
                label="Default adapter"
                mono
                value={provider}
                list={kindsListId}
                hint="Adapter for routes that name no kind; stored as its ID."
                onChange={(value) => setText('provider', value)}
              />
              <TextInput
                id={fid('provider_model_id')}
                label="Upstream model name"
                mono
                value={stringAt(model, 'provider_model_id')}
                placeholder={id || undefined}
                hint="The name the provider knows it by, if different."
                onChange={(value) => setText('provider_model_id', value)}
              />
              <BufferedInput
                key={bufferKey('aliases')}
                id={fid('aliases')}
                label="Aliases"
                mono
                value={model.aliases}
                format={() => listAt(model, 'aliases')}
                parse={(text) => ({ value: parseList(text) })}
                hint="Other names clients may use, comma-separated."
                onValue={(value) => set('aliases', value)}
                onError={(error) => onFieldError('aliases', error)}
              />
              <SelectInput
                id={fid('model_type')}
                label="Type"
                value={stringAt(model, 'model_type')}
                options={MODEL_TYPES}
                defaultLabel="chat (default)"
                onChange={(value) => setText('model_type', value)}
              />
            </div>
          </section>

          <section>
            <h4 className={SECTION_TITLE}>Capabilities</h4>
            <p className="mb-3 max-w-3xl text-[12px] leading-5 text-gray-600">
              Context length, max output, image input and tool calling are set on each of the
              model&apos;s routes in Routing → Routes, where a change applies without a restart.
              {capabilityDefaults
                ? ' Values for them under Advanced are the defaults its routes start from, and return to with Restore defaults.'
                : null}
              {linkToRoutes && id.trim() ? (
                <>
                  {' '}
                  <Link href={routingModelPath(id.trim())} prefetch={false} className={LINK}>
                    Open {id.trim()} on Routes
                  </Link>
                </>
              ) : null}
            </p>
            <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-3">
              <BufferedInput
                key={bufferKey('reasoning_efforts')}
                id={fid('reasoning_efforts')}
                label="Reasoning efforts"
                mono
                value={model.reasoning_efforts}
                format={() => listAt(model, 'reasoning_efforts')}
                parse={(text) => ({ value: parseList(text) })}
                placeholder="low, medium, high"
                hint={`Levels clients may ask for, if any. Standard names: ${STANDARD_EFFORT_LEVELS.join(', ')}.`}
                onValue={(value) => set('reasoning_efforts', value)}
                onError={(error) => onFieldError('reasoning_efforts', error)}
              />
              <div className="flex flex-col gap-2 sm:col-span-1 sm:pt-5 lg:col-span-2">
                <Checkbox
                  id={fid('supports_structured_output')}
                  label="Supports structured output (JSON schema)"
                  checked={model.supports_structured_output === true}
                  onChange={(on) => set('supports_structured_output', on ? true : undefined)}
                />
                <Checkbox
                  id={fid('on_demand')}
                  label="On demand: started when first requested"
                  checked={model.on_demand === true}
                  onChange={(on) => set('on_demand', on ? true : undefined)}
                />
              </div>
            </div>
          </section>

          <section>
            <h4 className={SECTION_TITLE}>Routing</h4>
            <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-4">
              <SelectInput
                id={fid('router')}
                label="Router"
                value={explicitRouter}
                options={ROUTERS}
                defaultLabel={`Gateway default (${defaultRouter})`}
                hint={
                  router === 'nimbus'
                    ? 'Nimbus decides which requests the local engine accepts.'
                    : 'Extra router parameters (router_params), if any, are under Advanced.'
                }
                onChange={(value) => {
                  const nextEffective = value || defaultRouter;
                  onChange(
                    withRouter(model, value, defaultRouter),
                    nextEffective === 'nimbus' ? undefined : ['nimbus-'],
                  );
                }}
              />
              {router === 'nimbus' ? (
                <>
                  <SelectInput
                    id={fid('nimbus-remote-router')}
                    label="Remote router"
                    options={NIMBUS_REMOTE_ROUTERS}
                    value={nimbusRemoteRouter(model)}
                    hint="Fixed splits on-demand traffic by weight. RouteWise also supports quota and concurrency. Switching to fixed removes RouteWise settings from Advanced."
                    onChange={(value) =>
                      onChange(withNimbusRemoteRouter(model, value as NimbusRemoteRouter), [
                        'advanced',
                      ])
                    }
                  />
                  <BufferedInput
                    key={bufferKey('nimbus-cloud-ttft-fixed')}
                    id={fid('nimbus-cloud-ttft-fixed')}
                    label="Cloud TTFT fixed (ms)"
                    numeric
                    value={cloudTtft.fixed_ms}
                    format={(value) => (value === undefined || value === null ? '' : String(value))}
                    parse={(text) => parseNumberField(text, { integer: false, min: 0 })}
                    placeholder="250"
                    hint="Fixed cloud first-token time in ms."
                    onValue={(value) =>
                      onChange(withNimbusCloudTtftField(model, 'fixed_ms', value))
                    }
                    onError={(error) =>
                      onFieldError(
                        'nimbus-cloud-ttft-fixed',
                        error && `Cloud TTFT fixed (ms): ${error}`,
                      )
                    }
                  />
                  <BufferedInput
                    key={bufferKey('nimbus-cloud-ttft-per-token')}
                    id={fid('nimbus-cloud-ttft-per-token')}
                    label="Cloud TTFT per token (ms)"
                    numeric
                    value={cloudTtft.per_input_token_ms}
                    format={(value) => (value === undefined || value === null ? '' : String(value))}
                    parse={(text) => parseNumberField(text, { integer: false, min: 0 })}
                    placeholder="0.04"
                    hint="Added cloud first-token time per input token."
                    onValue={(value) =>
                      onChange(withNimbusCloudTtftField(model, 'per_input_token_ms', value))
                    }
                    onError={(error) =>
                      onFieldError(
                        'nimbus-cloud-ttft-per-token',
                        error && `Cloud TTFT per token (ms): ${error}`,
                      )
                    }
                  />
                  <BufferedInput
                    key={bufferKey('nimbus-cloud-max-input')}
                    id={fid('nimbus-cloud-max-input')}
                    label="Cloud max input tokens"
                    numeric
                    value={cloudMaxInputTokens}
                    format={(value) => (value === undefined || value === null ? '' : String(value))}
                    parse={(text) => parseNumberField(text, { integer: true, min: 1 })}
                    placeholder="No limit"
                    hint="Optional. Longer prompts never offload to cloud."
                    onValue={(value) => onChange(withNimbusCloudMaxInputTokens(model, value))}
                    onError={(error) =>
                      onFieldError(
                        'nimbus-cloud-max-input',
                        error && `Cloud max input tokens: ${error}`,
                      )
                    }
                  />
                </>
              ) : null}
            </div>
          </section>

          <RoutesSection
            model={model}
            baseId={baseId}
            bufferKey={bufferKey}
            kindsListId={kindsListId}
            onChange={onChange}
            onFieldError={onFieldError}
          />

          <AdvancedSection
            key={bufferKey('advanced')}
            id={fid('advanced')}
            model={model}
            onChange={onChange}
            onError={(error) => onFieldError('advanced', error && `Advanced JSON: ${error}`)}
          />

          <div className="flex flex-wrap items-center gap-2 border-t border-gray-100 pt-3">
            <button
              type="button"
              className={BUTTON_GHOST}
              disabled={index === 0}
              onClick={() => onMove(-1)}
              aria-label={`Move ${id || 'model'} up`}
            >
              ↑ Up
            </button>
            <button
              type="button"
              className={BUTTON_GHOST}
              disabled={index === count - 1}
              onClick={() => onMove(1)}
              aria-label={`Move ${id || 'model'} down`}
            >
              ↓ Down
            </button>
            <button type="button" className={BUTTON_GHOST} onClick={onDuplicate}>
              Duplicate
            </button>
            <div className="ml-auto flex items-center gap-2">
              {confirmingRemove ? (
                <>
                  <span className="text-[12px] text-gray-600">Remove {id || 'this model'}?</span>
                  <button type="button" className={BUTTON_GHOST} onClick={onCancelRemove}>
                    Cancel
                  </button>
                  <button type="button" className={BUTTON_DANGER} onClick={onRemove}>
                    Remove
                  </button>
                </>
              ) : (
                <button type="button" className={BUTTON_DANGER} onClick={onAskRemove}>
                  Remove model
                </button>
              )}
            </div>
          </div>
        </div>
      ) : null}
    </li>
  );
}

function RoutesSection({
  model,
  baseId,
  bufferKey,
  kindsListId,
  onChange,
  onFieldError,
}: {
  model: JsonObject;
  baseId: string;
  bufferKey: (field: string) => string;
  kindsListId: string;
  onChange: (model: JsonObject) => void;
  onFieldError: (field: string, error: string | null) => void;
}) {
  const routes = routesOf(model);
  const provider = stringAt(model, 'provider');
  const nimbus = useQuery({
    ...nimbusInstancesQuery,
    enabled: routes?.some((route) => route.admission === 'nimbus') ?? false,
  });
  const instances = nimbus.data?.instances ?? [];

  if (routes === null) {
    // A shorthand model: its one endpoint is on the model itself.
    const set = (key: string, value: string) =>
      onChange(withKey(model, key, value === '' ? undefined : value));
    return (
      <section>
        <div className="mb-2 flex items-center justify-between gap-2">
          <h4 className={SECTION_TITLE}>Endpoint</h4>
          <button
            type="button"
            className={BUTTON_GHOST}
            onClick={() => {
              const explicit = withExplicitRoutes(model);
              onChange(withKey(explicit, 'route', [...(routesOf(explicit) ?? []), newRoute()]));
            }}
          >
            + Add a second route
          </button>
        </div>
        <p className="mb-2 text-[11px] text-gray-500">
          One endpoint, served by the {provider ? <code>{provider}</code> : 'provider'} adapter. Add
          a route to split traffic or add a fallback.
        </p>
        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
          <TextInput
            id={`${baseId}-base_url`}
            label="Base URL"
            mono
            value={stringAt(model, 'base_url')}
            placeholder="https://api.example.com/v1"
            onChange={(value) => set('base_url', value)}
          />
          <TextInput
            id={`${baseId}-api_key`}
            label="API key"
            mono
            value={stringAt(model, 'api_key')}
            placeholder="${PROVIDER_API_KEY}"
            hint="Reference a secret setting as ${NAME}."
            onChange={(value) => set('api_key', value)}
          />
        </div>
      </section>
    );
  }

  // Without routes, the model is a shorthand again: one endpoint, on the model.
  const setRoutes = (next: JsonObject[]) =>
    onChange(withKey(model, 'route', next.length > 0 ? next : undefined));
  const setRoute = (index: number, route: JsonObject) =>
    setRoutes(routes.map((item, i) => (i === index ? route : item)));
  const totalWeight = routes.reduce((sum, route) => {
    const weight = route.weight === undefined ? 1 : route.weight;
    return sum + (typeof weight === 'number' && weight > 0 ? weight : 0);
  }, 0);

  return (
    <section>
      <div className="mb-2 flex items-center justify-between gap-2">
        <h4 className={SECTION_TITLE}>Routes</h4>
        <button
          type="button"
          className={BUTTON_GHOST}
          onClick={() => setRoutes([...routes, newRoute()])}
        >
          + Add route
        </button>
      </div>
      <ol className="space-y-2">
        {routes.map((route, index) => {
          const rid = `${baseId}-r${index}`;
          const weight = route.weight === undefined ? 1 : route.weight;
          const share =
            typeof weight === 'number' && totalWeight > 0
              ? Math.round((weight / totalWeight) * 100)
              : null;
          const set = (key: string, value: JsonValue | undefined) =>
            setRoute(index, withKey(route, key, value));
          const others = otherRouteKeys(route);
          const socket = stringAt(route, 'admission_lease_socket');
          const binding = instances.find((instance) => instance.lease_socket === socket);
          const managed =
            route.admission === 'nimbus' &&
            (!!binding || isManagedSocket(socket, nimbus.data?.runtime_dir));
          const setSocket = (path: string) => {
            const instance = instances.find((item) => item.lease_socket === path);
            const next = withKey(route, 'admission_lease_socket', path || undefined);
            // Save a managed binding as one edit, including the engine the lease covers.
            if (instance) next.base_url = `${instance.engine_url}/v1`;
            setRoute(index, next);
          };
          return (
            <li key={index} className="rounded-md border border-gray-200 bg-gray-50/60 p-3">
              <div className="mb-2 flex flex-wrap items-center gap-2">
                <span className="text-[12px] font-semibold text-gray-800">Route {index + 1}</span>
                {share !== null && routes.length > 1 ? (
                  <span className={CHIP}>{share}% of traffic</span>
                ) : null}
                {route.admission === 'nimbus' ? (
                  <span className={CHIP}>nimbus admission</span>
                ) : null}
                {route.optional === true ? <span className={CHIP}>optional</span> : null}
                <button
                  type="button"
                  className={`${BUTTON_GHOST} ml-auto text-red-600 hover:text-red-700`}
                  onClick={() => setRoutes(routes.filter((_, i) => i !== index))}
                  aria-label={`Remove route ${index + 1}`}
                >
                  Remove
                </button>
              </div>
              <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-4">
                <TextInput
                  id={`${rid}-kind`}
                  label="Adapter kind"
                  mono
                  value={stringAt(route, 'kind')}
                  list={kindsListId}
                  placeholder={provider || 'openai_compat'}
                  onChange={(value) => set('kind', value === '' ? undefined : value)}
                />
                <div className="sm:col-span-1 lg:col-span-2">
                  <TextInput
                    id={`${rid}-base_url`}
                    label="Base URL"
                    mono
                    value={stringAt(route, 'base_url')}
                    readOnly={managed}
                    placeholder="https://api.example.com/v1"
                    onChange={(value) => set('base_url', value === '' ? undefined : value)}
                  />
                </div>
                <BufferedInput
                  key={bufferKey(`route${index}-weight`)}
                  id={`${rid}-weight`}
                  label="Weight"
                  numeric
                  value={route.weight}
                  format={(value) => (value === undefined || value === null ? '' : String(value))}
                  parse={(text) => parseNumberField(text, { integer: false, min: 0 })}
                  placeholder="1"
                  onValue={(value) => set('weight', value)}
                  onError={(error) =>
                    onFieldError(
                      `route${index}-weight`,
                      error && `Route ${index + 1} weight: ${error}`,
                    )
                  }
                />
                <TextInput
                  id={`${rid}-api_key`}
                  label="API key"
                  mono
                  value={stringAt(route, 'api_key')}
                  placeholder="${PROVIDER_API_KEY}"
                  onChange={(value) => set('api_key', value === '' ? undefined : value)}
                />
                <TextInput
                  id={`${rid}-provider_model_id`}
                  label="Upstream model name"
                  mono
                  value={stringAt(route, 'provider_model_id')}
                  placeholder={
                    stringAt(model, 'provider_model_id') || stringAt(model, 'id') || undefined
                  }
                  onChange={(value) => set('provider_model_id', value === '' ? undefined : value)}
                />
                <SelectInput
                  id={`${rid}-deployment_type`}
                  label="Deployment"
                  value={stringAt(route, 'deployment_type')}
                  options={DEPLOYMENT_TYPES}
                  defaultLabel="Infer from host at boot"
                  onChange={(value) => set('deployment_type', value === '' ? undefined : value)}
                />
                <SelectInput
                  id={`${rid}-admission`}
                  label="Admission"
                  value={stringAt(route, 'admission')}
                  options={ADMISSIONS}
                  defaultLabel="None"
                  onChange={(value) => {
                    const next = withKey(route, 'admission', value || undefined);
                    if (!value) {
                      delete next.admission_lease_socket;
                      delete next.admission_json_formats;
                    }
                    setRoute(index, next);
                  }}
                />
                {route.admission === 'nimbus' ? (
                  <>
                    <div>
                      <label className={LABEL} htmlFor={`${rid}-instance`}>
                        Managed instance
                      </label>
                      <Select
                        id={`${rid}-instance`}
                        value={managed ? socket : ''}
                        onValueChange={setSocket}
                        className="w-full"
                        options={[
                          { value: '', label: 'External socket' },
                          ...(managed && !binding
                            ? [
                                {
                                  value: socket,
                                  label: nimbus.isLoading ? 'Loading…' : 'Instance unavailable',
                                  disabled: true,
                                },
                              ]
                            : []),
                          ...instances.map((item) => ({
                            value: item.lease_socket,
                            label: item.label || item.instance_id,
                            description: `${item.instance_id} · ${item.engine_url}`,
                          })),
                        ]}
                      />
                      {nimbus.isError ? (
                        <p className={HINT}>Could not load managed instances.</p>
                      ) : null}
                    </div>
                    <div className="lg:col-span-2">
                      <TextInput
                        id={`${rid}-admission_lease_socket`}
                        label="Lease socket"
                        required
                        mono
                        readOnly={managed}
                        value={socket}
                        invalid={!validLeaseSocket(socket)}
                        placeholder="/run/external/lease.sock"
                        hint={
                          managed
                            ? binding
                              ? 'The instance sets both Base URL and Lease socket.'
                              : 'Choose External socket to replace this binding.'
                            : 'Use the Nimbus socket for the SGLang engine at Base URL.'
                        }
                        onChange={setSocket}
                      />
                    </div>
                  </>
                ) : null}
              </div>
              <div className="mt-2.5">
                <Checkbox
                  id={`${rid}-optional`}
                  label="Optional: skip if its key is unset"
                  checked={route.optional === true}
                  onChange={(on) => set('optional', on ? true : undefined)}
                />
              </div>
              {others.length > 0 ? (
                <p className={HINT}>
                  Also set on this route, kept as is: <code>{others.join(', ')}</code>. Edit them in
                  JSON.
                </p>
              ) : null}
            </li>
          );
        })}
      </ol>
    </section>
  );
}

/** The model's keys the form does not cover, as one JSON object. */
function AdvancedSection({
  id,
  model,
  onChange,
  onError,
}: {
  id: string;
  model: JsonObject;
  onChange: (model: JsonObject) => void;
  onError: (error: string | null) => void;
}) {
  const extra = advancedKeys(model);
  const keys = Object.keys(extra);
  const [open, setOpen] = useState(false);
  return (
    <section>
      <button
        type="button"
        onClick={() => setOpen(!open)}
        aria-expanded={open}
        className="flex items-center gap-2 text-left"
      >
        <span
          aria-hidden
          className={`inline-block text-[10px] text-gray-500 transition-transform ${open ? 'rotate-90' : ''}`}
        >
          ▶
        </span>
        <span className={`${SECTION_TITLE} mb-0`}>Advanced</span>
        <span className="text-[11px] text-gray-500">
          {keys.length > 0 ? keys.join(', ') : 'pricing, router_params, extra_body…'}
        </span>
      </button>
      <div hidden={!open} className="mt-2">
        <BufferedInput
          id={id}
          label="Other model settings as JSON"
          mono
          multiline
          value={extra}
          format={(value) =>
            isJsonObject(value as JsonValue) && Object.keys(value as JsonObject).length > 0
              ? JSON.stringify(value, null, 2)
              : ''
          }
          parse={(text) => {
            if (!text.trim()) return { value: {} };
            try {
              const value: unknown = JSON.parse(text);
              return isJsonObject(value) ? { value } : { error: 'Enter a JSON object.' };
            } catch {
              return { error: 'This is not valid JSON yet.' };
            }
          }}
          placeholder={'{\n  "pricing": { "input": "0.5", "output": "1.5" }\n}'}
          hint="Any key the form above does not show: pricing, router_params, extra_body, processor…"
          onValue={(value) => onChange(withAdvancedKeys(model, (value ?? {}) as JsonObject))}
          onError={onError}
        />
      </div>
    </section>
  );
}

function TextInput({
  id,
  label,
  value,
  onChange,
  hint,
  placeholder,
  mono = false,
  required = false,
  invalid = false,
  readOnly = false,
  list,
}: {
  id: string;
  label: string;
  value: string;
  onChange: (value: string) => void;
  hint?: string;
  placeholder?: string;
  mono?: boolean;
  required?: boolean;
  invalid?: boolean;
  readOnly?: boolean;
  list?: string;
}) {
  return (
    <div className="min-w-0">
      <label htmlFor={id} className={LABEL}>
        {label}
        {required ? <span className="text-red-500"> *</span> : null}
      </label>
      <input
        id={id}
        type="text"
        value={value}
        list={list}
        readOnly={readOnly}
        placeholder={placeholder}
        spellCheck={false}
        autoComplete="off"
        {...NOT_A_LOGIN_FIELD}
        aria-invalid={invalid || undefined}
        aria-describedby={hint ? `${id}-hint` : undefined}
        onChange={(event) => onChange(event.target.value)}
        className={`${TEXT_FIELD} ${mono ? 'font-mono' : ''} ${invalid ? FIELD_INVALID : ''}`}
      />
      {hint ? (
        <p id={`${id}-hint`} className={HINT}>
          {hint}
        </p>
      ) : null}
    </div>
  );
}

/**
 * A field whose text is kept as typed -- a number half written, a list being
 * extended -- and reported once it reads as a value. Text that does not is
 * said beside the field and reported as an error, which holds the save back.
 */
function BufferedInput({
  id,
  label,
  value,
  format,
  parse,
  onValue,
  onError,
  hint,
  placeholder,
  mono = false,
  numeric = false,
  multiline = false,
}: {
  id: string;
  label: string;
  value: JsonValue | undefined;
  format: (value: JsonValue | undefined) => string;
  parse: (text: string) => { value: JsonValue | undefined } | { error: string };
  onValue: (value: JsonValue | undefined) => void;
  onError: (error: string | null) => void;
  hint?: string;
  placeholder?: string;
  mono?: boolean;
  numeric?: boolean;
  multiline?: boolean;
}) {
  const [text, setText] = useState(() => format(value));
  const [error, setError] = useState<string | null>(null);
  const [seen, setSeen] = useState(() => JSON.stringify(value ?? null));
  // The value changed from outside this field (another control, an undo):
  // show it, unless what is typed already stands for it.
  const now = JSON.stringify(value ?? null);
  if (now !== seen) {
    setSeen(now);
    const typed = parse(text);
    if ('error' in typed || JSON.stringify(typed.value ?? null) !== now) {
      setText(format(value));
      setError(null);
    }
  }

  const change = (next: string) => {
    setText(next);
    const result = parse(next);
    if ('error' in result) {
      setError(result.error);
      onError(result.error);
      return;
    }
    if (error !== null) {
      setError(null);
      onError(null);
    }
    if (JSON.stringify(result.value ?? null) !== now) {
      setSeen(JSON.stringify(result.value ?? null));
      onValue(result.value);
    }
  };

  const describedBy = [hint ? `${id}-hint` : null, error ? `${id}-error` : null]
    .filter(Boolean)
    .join(' ');
  const shared = {
    id,
    value: text,
    placeholder,
    spellCheck: false,
    autoComplete: 'off',
    ...NOT_A_LOGIN_FIELD,
    'aria-invalid': error ? true : undefined,
    'aria-describedby': describedBy || undefined,
    className: `${TEXT_FIELD} ${mono || multiline ? 'font-mono' : ''} ${error ? FIELD_INVALID : ''}`,
  };
  return (
    <div className="min-w-0">
      <label htmlFor={id} className={LABEL}>
        {label}
      </label>
      {multiline ? (
        <textarea
          {...shared}
          rows={Math.max(4, Math.min(16, text.split('\n').length + 1))}
          onChange={(event) => change(event.target.value)}
        />
      ) : (
        <input
          {...shared}
          type="text"
          inputMode={numeric ? 'decimal' : undefined}
          onChange={(event) => change(event.target.value)}
        />
      )}
      {error ? (
        <p id={`${id}-error`} className="mt-1 text-[11px] text-red-600">
          {error}
        </p>
      ) : hint ? (
        <p id={`${id}-hint`} className={HINT}>
          {hint}
        </p>
      ) : null}
    </div>
  );
}

function SelectInput({
  id,
  label,
  value,
  options,
  defaultLabel,
  hint,
  onChange,
}: {
  id: string;
  label: string;
  value: string;
  options: readonly string[];
  defaultLabel?: string;
  hint?: string;
  onChange: (value: string) => void;
}) {
  // A value the list does not know is kept, and shown as itself.
  const all = value && !options.includes(value) ? [...options, value] : options;
  return (
    <div className="min-w-0">
      <label htmlFor={id} className={LABEL}>
        {label}
      </label>
      <Select
        id={id}
        value={value}
        options={[
          ...(defaultLabel !== undefined ? [{ value: '', label: defaultLabel }] : []),
          ...all.map((option) => ({ value: option, label: option })),
        ]}
        onValueChange={onChange}
        aria-describedby={hint ? `${id}-hint` : undefined}
        searchable={false}
        size="lg"
        className="w-full"
      />
      {hint ? (
        <p id={`${id}-hint`} className={HINT}>
          {hint}
        </p>
      ) : null}
    </div>
  );
}

function Checkbox({
  id,
  label,
  checked,
  onChange,
}: {
  id: string;
  label: string;
  checked: boolean;
  onChange: (checked: boolean) => void;
}) {
  return (
    <label htmlFor={id} className="flex items-center gap-2 text-[12px] text-gray-700">
      <input
        id={id}
        type="checkbox"
        checked={checked}
        onChange={(event) => onChange(event.target.checked)}
        className={CHECKBOX}
      />
      {label}
    </label>
  );
}
