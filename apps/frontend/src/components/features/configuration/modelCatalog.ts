// The model catalog (`MODEL_CATALOG`) as the structured editor sees it: a
// list of models, each with the fields an administrator usually sets laid out
// as a form, its routes as rows, and every other key kept exactly as it was.
//
// Everything here is pure: it reads a catalog's text and returns new
// documents, so the editor only decides what to show. The gateway still
// validates the whole catalog on save (`check_models_document`); the checks
// here catch what a form can catch before a round trip -- a missing or
// repeated id, a number that is not one.

import {
  documentText,
  isJsonObject,
  keepsItsValues,
  parseDocument,
  type JsonObject,
  type JsonValue,
} from './documentFields';

/** The adapter kinds the gateway ships with, offered as suggestions. */
export const ADAPTER_KINDS = [
  'openai_compat',
  'vllm',
  'sglang',
  'ollama',
  'anthropic',
  'claude',
  'gemini',
  'openrouter',
  'deepseek',
  'zai',
  'kimi',
  'minimax',
  'chutes',
  'featherless',
  'cliproxy',
] as const;

/** What an adapter is called in the console, while its ID stays the stored value. */
export const ADAPTER_LABELS: Record<string, string> = {
  openai_compat: 'OpenAI-compatible',
  vllm: 'vLLM',
  sglang: 'SGLang',
  ollama: 'Ollama',
  anthropic: 'Anthropic',
  claude: 'Claude',
  gemini: 'Gemini',
  openrouter: 'OpenRouter',
  deepseek: 'DeepSeek',
  zai: 'Z.ai',
  kimi: 'Kimi',
  minimax: 'MiniMax',
  chutes: 'Chutes',
  featherless: 'Featherless',
  cliproxy: 'CLIProxy',
};

export function adapterLabel(kind: string): string {
  return ADAPTER_LABELS[kind] ?? kind;
}

export const DEPLOYMENT_TYPES = ['self_hosted', 'provider_api'] as const;
export const ADMISSIONS = ['nimbus'] as const;
export const ROUTERS = ['fixed', 'routewise', 'nimbus'] as const;
export const NIMBUS_REMOTE_ROUTERS = ['fixed', 'routewise'] as const;
export type NimbusRemoteRouter = (typeof NIMBUS_REMOTE_ROUTERS)[number];
export const MODEL_TYPES = ['chat', 'embedding'] as const;

const FIXED_PARAM_KEYS = new Set<string>(['local_fraction', 'hybrid_composition']);
const NIMBUS_PARAM_KEYS = new Set<string>(['cloud_ttft', 'cloud_max_input_tokens', 'routewise']);

/** Model keys the form edits. Any other key is the model's "advanced" JSON. */
export const FORM_MODEL_KEYS = [
  'id',
  'name',
  'provider',
  'provider_model_id',
  'aliases',
  'model_type',
  'supports_structured_output',
  'reasoning_efforts',
  'on_demand',
  'router',
  'base_url',
  'api_key',
  'route',
] as const;

/**
 * Model keys for what a route accepts, which Admin → Routing → Routes edits
 * on each route without a restart. The catalog's values are only the
 * defaults its routes start from and return to with Restore defaults, so the
 * form leaves them to the model's advanced JSON rather than offer a second
 * editor.
 */
export const ROUTE_CAPABILITY_KEYS = [
  'context_length',
  'max_output_length',
  'input_modalities',
  'supports_tools',
] as const;

/** Route keys the route rows edit. Any other key is kept, and shown as kept. */
export const FORM_ROUTE_KEYS = [
  'kind',
  'base_url',
  'provider_model_id',
  'api_key',
  'weight',
  'deployment_type',
  'admission',
  'admission_lease_socket',
  'optional',
] as const;

const FORM_MODEL_KEY_SET = new Set<string>(FORM_MODEL_KEYS);
const FORM_ROUTE_KEY_SET = new Set<string>(FORM_ROUTE_KEYS);

export interface Catalog {
  /** The whole document: `models`, and any other top-level key, kept as is. */
  document: JsonObject;
  models: JsonObject[];
}

/**
 * The catalog `text` holds, or `null` when the structured editor cannot show
 * it without losing something: not a JSON object, `models` not a list of
 * objects, or an integer JavaScript would round.
 */
export function parseCatalog(text: string): Catalog | null {
  const document = parseDocument(text);
  if (document === null || !keepsItsValues(text)) return null;
  const models = document.models ?? [];
  if (!Array.isArray(models) || !models.every(isJsonObject)) return null;
  return { document, models: models as JsonObject[] };
}

/** The document with `models` replaced; blank when the catalog had no `models` and still has none. */
export function catalogWithModels(catalog: Catalog, models: JsonObject[]): JsonObject {
  return { ...catalog.document, models };
}

export function catalogText(document: JsonObject): string {
  return documentText(document);
}

/** A copy of `object` with `key` set, or removed when `value` is `undefined`. Key order is kept. */
export function withKey(object: JsonObject, key: string, value: JsonValue | undefined): JsonObject {
  const next: JsonObject = {};
  let placed = false;
  for (const [existing, item] of Object.entries(object)) {
    if (existing === key) {
      placed = true;
      if (value !== undefined) define(next, key, value);
    } else {
      define(next, existing, item);
    }
  }
  if (!placed && value !== undefined) define(next, key, value);
  return next;
}

/** Defined rather than assigned: a key named `__proto__` stays a key. */
function define(object: JsonObject, key: string, value: JsonValue) {
  Object.defineProperty(object, key, {
    value,
    writable: true,
    enumerable: true,
    configurable: true,
  });
}

export function stringAt(object: JsonObject, key: string): string {
  const value = object[key];
  if (value === undefined || value === null) return '';
  return typeof value === 'string' ? value : JSON.stringify(value);
}

/** A list of strings as one comma-separated text; anything else as its JSON. */
export function listAt(object: JsonObject, key: string): string {
  const value = object[key];
  if (value === undefined || value === null) return '';
  if (Array.isArray(value) && value.every((item) => typeof item === 'string')) {
    return value.join(', ');
  }
  return JSON.stringify(value);
}

export function parseList(text: string): string[] | undefined {
  const items = text
    .split(',')
    .map((item) => item.trim())
    .filter(Boolean);
  return items.length > 0 ? items : undefined;
}

/**
 * What a number field's text stands for: `undefined` for blank (the key is
 * removed, so the gateway's default applies), the number, or why it is not one.
 */
export function parseNumberField(
  text: string,
  { integer, min }: { integer: boolean; min: number },
): { value: number | undefined } | { error: string } {
  const trimmed = text.trim();
  if (trimmed === '') return { value: undefined };
  const pattern = integer ? /^-?\d+$/ : /^-?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?$/;
  const value = Number(trimmed.replace(/_/g, ''));
  if (!pattern.test(trimmed.replace(/_/g, '')) || !Number.isFinite(value)) {
    return { error: integer ? 'Enter a whole number.' : 'Enter a number.' };
  }
  if (value < min) return { error: `Enter ${min} or more.` };
  return { value };
}

/** The model's keys the form does not edit, as their own object. */
export function advancedKeys(model: JsonObject): JsonObject {
  const extra: JsonObject = {};
  for (const [key, value] of Object.entries(model)) {
    if (!FORM_MODEL_KEY_SET.has(key)) define(extra, key, value);
  }
  return extra;
}

/** The model with its advanced keys replaced by `extra`; form keys come first, as they were. */
export function withAdvancedKeys(model: JsonObject, extra: JsonObject): JsonObject {
  const next: JsonObject = {};
  for (const [key, value] of Object.entries(model)) {
    if (FORM_MODEL_KEY_SET.has(key)) define(next, key, value);
  }
  for (const [key, value] of Object.entries(extra)) {
    // A form key typed into the advanced JSON belongs to the form; it is set there.
    define(next, key, value);
  }
  return next;
}

/** A route's keys the row does not edit, by name. */
export function otherRouteKeys(route: JsonObject): string[] {
  return Object.keys(route).filter((key) => !FORM_ROUTE_KEY_SET.has(key));
}

export function routesOf(model: JsonObject): JsonObject[] | null {
  const routes = model.route;
  if (!Array.isArray(routes) || routes.length === 0) return null;
  return routes.filter(isJsonObject) as JsonObject[];
}

/**
 * A model written as a shorthand -- no route list, its endpoint on the model --
 * turned into one with routes: the endpoint becomes route 1, served by the
 * adapter the model's provider names, which is what the gateway synthesizes.
 */
export function withExplicitRoutes(model: JsonObject): JsonObject {
  if (routesOf(model) !== null) return model;
  let first: JsonObject = { weight: 1 };
  for (const key of ['base_url', 'api_key'] as const) {
    if (model[key] !== undefined && model[key] !== null) first = withKey(first, key, model[key]);
  }
  let next = withKey(withKey(model, 'base_url', undefined), 'api_key', undefined);
  next = withKey(next, 'route', [first]);
  return next;
}

export function newRoute(): JsonObject {
  return { kind: 'openai_compat', base_url: '', weight: 1 };
}

/** The router that applies to `model`: its explicit `router`, or the gateway default. */
export function effectiveRouter(model: JsonObject, defaultRouter = 'fixed'): string {
  return stringAt(model, 'router') || defaultRouter;
}

/** An empty RouteWise object opts in to defaults. Omission and null select Fixed. */
export function nimbusRemoteRouter(model: JsonObject): NimbusRemoteRouter {
  return isJsonObject(model.router_params) && isJsonObject(model.router_params.routewise)
    ? 'routewise'
    : 'fixed';
}

export function withNimbusRemoteRouter(model: JsonObject, remote: NimbusRemoteRouter): JsonObject {
  const params = isJsonObject(model.router_params) ? model.router_params : {};
  const routewise = isJsonObject(params.routewise) ? params.routewise : {};
  const nextParams = withKey(params, 'routewise', remote === 'routewise' ? routewise : undefined);
  return withKey(
    model,
    'router_params',
    Object.keys(nextParams).length > 0 ? nextParams : undefined,
  );
}

/** Nimbus `router_params.cloud_ttft` fields when present as an object. */
export function nimbusCloudTtft(model: JsonObject): {
  fixed_ms: JsonValue | undefined;
  per_input_token_ms: JsonValue | undefined;
} {
  const params = isJsonObject(model.router_params) ? model.router_params : null;
  const ttft = params && isJsonObject(params.cloud_ttft) ? params.cloud_ttft : null;
  return {
    fixed_ms: ttft?.fixed_ms,
    per_input_token_ms: ttft?.per_input_token_ms,
  };
}

/** Nimbus `router_params.cloud_max_input_tokens` when present. */
export function nimbusCloudMaxInputTokens(model: JsonObject): JsonValue | undefined {
  const params = isJsonObject(model.router_params) ? model.router_params : null;
  return params?.cloud_max_input_tokens;
}

/** Update or remove one `router_params.cloud_ttft` field, pruning empty wrappers. */
export function withNimbusCloudTtftField(
  model: JsonObject,
  field: 'fixed_ms' | 'per_input_token_ms',
  value: JsonValue | undefined,
): JsonObject {
  const params: JsonObject = isJsonObject(model.router_params) ? model.router_params : {};
  const ttft: JsonObject = isJsonObject(params.cloud_ttft) ? params.cloud_ttft : {};
  const nextTtft = withKey(ttft, field, value);
  const nextParams = withKey(
    params,
    'cloud_ttft',
    Object.keys(nextTtft).length > 0 ? nextTtft : undefined,
  );
  return withKey(
    model,
    'router_params',
    Object.keys(nextParams).length > 0 ? nextParams : undefined,
  );
}

/** Update or remove `router_params.cloud_max_input_tokens`, pruning empty `router_params`. */
export function withNimbusCloudMaxInputTokens(
  model: JsonObject,
  value: JsonValue | undefined,
): JsonObject {
  const params: JsonObject = isJsonObject(model.router_params) ? model.router_params : {};
  const nextParams = withKey(params, 'cloud_max_input_tokens', value);
  return withKey(
    model,
    'router_params',
    Object.keys(nextParams).length > 0 ? nextParams : undefined,
  );
}

/**
 * Set a model's `router` (or remove it when `router` is `''` so the model
 * inherits the gateway default), reshaping `router_params` to match the target
 * strategy's strict `extra="forbid"` schema:
 *
 * - `routewise` → `nimbus`: moves top-level RouteWise keys under
 *   `router_params.routewise` and drops Fixed-only keys.
 * - `nimbus` → `routewise`: promotes `router_params.routewise` to top-level
 *   `router_params` and drops Nimbus-only / Fixed-only keys.
 * - `→ fixed`: keeps only Fixed parameters (`local_fraction`,
 *   `hybrid_composition`).
 * - `fixed → nimbus`: keeps only Nimbus parameters (drops Fixed-only keys).
 * - `fixed → routewise`: drops Fixed-only and Nimbus-only keys.
 */
export function withRouter(model: JsonObject, router: string, defaultRouter = 'fixed'): JsonObject {
  const previousRouter = effectiveRouter(model, defaultRouter);
  const nextRouter = router || defaultRouter;
  let next = withKey(model, 'router', router === '' ? undefined : router);
  if (previousRouter === nextRouter || !isJsonObject(next.router_params)) {
    return next;
  }
  const params = next.router_params;
  let reshaped: JsonObject;
  if (nextRouter === 'fixed') {
    reshaped = {};
    for (const [key, value] of Object.entries(params)) {
      if (FIXED_PARAM_KEYS.has(key)) define(reshaped, key, value);
    }
  } else if (nextRouter === 'routewise') {
    reshaped = {};
    const source =
      previousRouter === 'nimbus'
        ? isJsonObject(params.routewise)
          ? params.routewise
          : {}
        : params;
    for (const [key, value] of Object.entries(source)) {
      if (!NIMBUS_PARAM_KEYS.has(key) && !FIXED_PARAM_KEYS.has(key)) {
        define(reshaped, key, value);
      }
    }
  } else if (nextRouter === 'nimbus') {
    reshaped = {};
    if ('cloud_ttft' in params) define(reshaped, 'cloud_ttft', params.cloud_ttft);
    if ('cloud_max_input_tokens' in params) {
      define(reshaped, 'cloud_max_input_tokens', params.cloud_max_input_tokens);
    }
    const nested: JsonObject = {};
    if (isJsonObject(params.routewise)) {
      for (const [key, value] of Object.entries(params.routewise)) {
        if (!NIMBUS_PARAM_KEYS.has(key) && !FIXED_PARAM_KEYS.has(key)) {
          define(nested, key, value);
        }
      }
    }
    if (previousRouter === 'routewise') {
      for (const [key, value] of Object.entries(params)) {
        if (!NIMBUS_PARAM_KEYS.has(key) && !FIXED_PARAM_KEYS.has(key)) {
          define(nested, key, value);
        }
      }
    }
    if (isJsonObject(params.routewise) || Object.keys(nested).length > 0) {
      define(reshaped, 'routewise', nested);
    }
  } else {
    reshaped = params;
    if (previousRouter === 'nimbus') {
      if ('cloud_ttft' in reshaped) reshaped = withKey(reshaped, 'cloud_ttft', undefined);
      if ('cloud_max_input_tokens' in reshaped) {
        reshaped = withKey(reshaped, 'cloud_max_input_tokens', undefined);
      }
      if ('routewise' in reshaped) reshaped = withKey(reshaped, 'routewise', undefined);
    }
  }
  next = withKey(next, 'router_params', Object.keys(reshaped).length > 0 ? reshaped : undefined);
  return next;
}

/**
 * A new model: an id not yet taken, explicit fixed router, and one route to
 * fill in. What its routes accept is set on Routes once it is served.
 */
export function newModel(taken: readonly string[]): JsonObject {
  let id = 'new-model';
  for (let n = 2; taken.includes(id); n += 1) id = `new-model-${n}`;
  return {
    id,
    name: '',
    provider: '',
    router: 'fixed',
    route: [newRoute()],
  };
}

/** A copy of `model` under an id not yet taken. */
export function duplicateModel(model: JsonObject, taken: readonly string[]): JsonObject {
  const base = `${stringAt(model, 'id') || 'model'}-copy`;
  let id = base;
  for (let n = 2; taken.includes(id); n += 1) id = `${base}-${n}`;
  const copy = JSON.parse(JSON.stringify(model)) as JsonObject;
  // An alias belongs to one model: the copy claiming it too is refused.
  return withKey(withKey(copy, 'id', id), 'aliases', undefined);
}

export function isManagedSocket(socket: string, runtimeDir?: string): boolean {
  // Until the server supplies its directory, keep potential bindings read-only.
  const suffix = /\/[a-zA-Z0-9][a-zA-Z0-9_-]{0,31}\/lease\.sock$/.exec(socket);
  return (
    !!suffix && (!runtimeDir || socket.slice(0, suffix.index) === runtimeDir.replace(/\/+$/, ''))
  );
}

export function validLeaseSocket(path: string): boolean {
  return (
    path.startsWith('/') &&
    !path.endsWith('/') &&
    !path.endsWith('/.') &&
    !path.endsWith('/..') &&
    !path.includes('://') &&
    !/[\x00-\x1f\x7f]/.test(path)
  );
}

/** What is wrong with each model that the form can tell, by position. */
export function modelProblems(
  models: readonly JsonObject[],
  defaultRouter = 'fixed',
): Record<number, string[]> {
  const problems: Record<number, string[]> = {};
  const add = (index: number, problem: string) => {
    (problems[index] ??= []).push(problem);
  };
  const seen = new Map<string, number>();
  const names = new Map<string, string>();
  models.forEach((model, index) => {
    const id = typeof model.id === 'string' ? model.id.trim() : '';
    if (!id) {
      add(index, 'Give the model an id.');
    } else if (seen.has(id)) {
      add(index, `Another model already has the id "${id}".`);
    } else {
      seen.set(id, index);
    }
    const aliases = Array.isArray(model.aliases) ? model.aliases : [];
    for (const alias of aliases) {
      if (typeof alias !== 'string') continue;
      const owner = names.get(alias);
      if (owner !== undefined && owner !== id) {
        add(index, `The alias "${alias}" is already ${owner}'s.`);
      }
      names.set(alias, id);
    }
    const routes = routesOf(model);
    if (routes === null) {
      if (!stringAt(model, 'provider')) {
        add(index, 'Name a provider, or add a route with an adapter kind.');
      }
    } else {
      routes.forEach((route, number) => {
        const kind = stringAt(route, 'kind') || stringAt(model, 'provider');
        const label = `Route ${number + 1}`;
        if (!kind) {
          add(index, `${label} needs an adapter kind (or the model a provider).`);
        }
        if (route.admission !== 'nimbus') {
          if (route.admission_lease_socket != null) {
            add(index, `${label} requires Nimbus admission to use a lease socket.`);
          }
          return;
        }
        if (!validLeaseSocket(stringAt(route, 'admission_lease_socket'))) {
          add(index, `${label} needs an absolute Unix socket path in Lease socket.`);
        }
        if (route.deployment_type !== 'self_hosted') {
          add(index, `${label} with Nimbus admission must use self_hosted deployment.`);
        }
        if (kind && kind !== 'sglang' && kind !== 'openai_compat') {
          add(index, `${label} with Nimbus admission must use sglang or openai_compat.`);
        }
        if ((model.type || model.model_type || 'chat') !== 'chat') {
          add(index, `${label} with Nimbus admission requires a chat model.`);
        }
      });
    }
    const router = effectiveRouter(model, defaultRouter);
    if (isJsonObject(model.router_params)) {
      const paramKeys = Object.keys(model.router_params);
      if (router === 'fixed') {
        const invalid = paramKeys.filter((key) => !FIXED_PARAM_KEYS.has(key));
        if (invalid.length > 0) {
          add(index, `Fixed router does not accept router_params keys: ${invalid.join(', ')}.`);
        }
      } else if (router === 'routewise') {
        const invalid = paramKeys.filter(
          (key) => NIMBUS_PARAM_KEYS.has(key) || FIXED_PARAM_KEYS.has(key),
        );
        if (invalid.length > 0) {
          add(index, `RouteWise router does not accept router_params keys: ${invalid.join(', ')}.`);
        }
      } else if (router === 'nimbus') {
        const invalid = paramKeys.filter((key) => !NIMBUS_PARAM_KEYS.has(key));
        if (invalid.length > 0) {
          add(index, `Nimbus router does not accept router_params keys: ${invalid.join(', ')}.`);
        }
        const { routewise } = model.router_params;
        if (routewise != null && !isJsonObject(routewise)) {
          add(index, 'Nimbus router_params.routewise must be a JSON object.');
        }
      }
    }
    if (router === 'nimbus') {
      const ttft = nimbusCloudTtft(model);
      const validNonNeg = (value: JsonValue | undefined) =>
        typeof value === 'number' && Number.isFinite(value) && value >= 0;
      if (!validNonNeg(ttft.fixed_ms) || !validNonNeg(ttft.per_input_token_ms)) {
        add(index, 'Nimbus router requires Cloud TTFT fixed (ms) and per token (ms).');
      }
      const maxInput = nimbusCloudMaxInputTokens(model);
      if (
        maxInput !== undefined &&
        maxInput !== null &&
        !(typeof maxInput === 'number' && Number.isSafeInteger(maxInput) && maxInput >= 1)
      ) {
        add(index, 'Cloud max input tokens must be a whole number of 1 or more.');
      }
      if (routes === null) {
        add(
          index,
          'Nimbus router requires a local route with admission set to nimbus and a cloud route.',
        );
      } else {
        const hasAdmission = routes.some((route) => stringAt(route, 'admission') === 'nimbus');
        const hasCloud = routes.some((route) => stringAt(route, 'admission') !== 'nimbus');
        if (!hasAdmission) {
          add(index, 'Nimbus router requires at least one route with admission set to nimbus.');
        }
        if (!hasCloud) {
          add(index, 'Nimbus router requires at least one cloud route without Nimbus admission.');
        }
        const remoteRouter = nimbusRemoteRouter(model);
        routes.forEach((route, number) => {
          const admission = stringAt(route, 'admission') === 'nimbus';
          const providerType = stringAt(route, 'provider_type').trim().toLowerCase();
          if (providerType === 'quota' || providerType === 'concurrency') {
            if (admission) {
              add(
                index,
                `Route ${number + 1} with Nimbus admission cannot use ${providerType} provider_type.`,
              );
            } else if (remoteRouter !== 'routewise') {
              add(
                index,
                `Route ${number + 1} uses ${providerType} provider_type, which requires Remote router set to routewise.`,
              );
            }
          }
        });
      }
    }
  });
  return problems;
}

/** Whether a refusal from the gateway names this model: its messages say `(model 'id'…)`. */
export function namedInRefusal(reason: string | undefined, id: string): boolean {
  if (!reason || !id) return false;
  return reason.includes(`model '${id}'`) || reason.includes(`model "${id}"`);
}
