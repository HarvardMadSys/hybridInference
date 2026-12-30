/**
 * The site configuration (`SITE_CONFIGURATION`) as a form: what the backend's
 * `DistributionConfig` reads, each value as an administrator sets it.
 *
 * - `distribution.id`, `display_name` and `release`: the deployment's identity.
 *   A document with anything in it needs `schema_version: 1` and an id; the
 *   form writes both, and an id left blank is `neutral`, the id the backend
 *   gives a gateway with no document.
 * - `site.public_base_url` and `site.support_email`: what the public pages and
 *   backend-produced content show, unless the `SITE_*` settings override them.
 * - `features.*`: switches. `public_signup`, `join_codes`, `rag` and `organizations` are on
 *   unless set to `false`; `rag_public`, `public_stats`, `openinfra` and
 *   `experiments` default to off. A deployment can opt in to experiments.
 *   A switch at its default leaves
 *   the key out, or keeps the explicit default the document already had.
 * - `accounting.currency`: the ledger currency the gateway expects. The backend
 *   refuses a change the ledger has not been migrated for.
 * - `deployment.target`: an informational label.
 *
 * Every other key -- `features.routers`, `site.terms_document`, `paths` and
 * keys a section ignores -- is kept as it is, and edited as JSON. A document
 * the form cannot show exactly is edited as JSON too.
 */

import { isJsonObject, keepsItsValues, parseDocument, type JsonObject } from './documentFields';
import { withKey } from './modelCatalog';

/** The id the backend gives a gateway whose document is empty. */
export const DEFAULT_DISTRIBUTION_ID = 'neutral';

export const CURRENCIES = ['USD', 'CNY'] as const;
export type Currency = (typeof CURRENCIES)[number];

/** A feature switch: its key under `features`, and its state when the key is left out. */
export interface FeatureDefinition {
  key: FeatureKey;
  label: string;
  /** On when the document leaves the key out. */
  defaultOn: boolean;
  hint: string;
}

export type FeatureKey =
  | 'public_signup'
  | 'join_codes'
  | 'organizations'
  | 'rag'
  | 'rag_public'
  | 'public_stats'
  | 'openinfra'
  | 'experiments';

export const FEATURES: readonly FeatureDefinition[] = [
  {
    key: 'public_signup',
    label: 'Public sign-up',
    defaultOn: true,
    hint: 'Off closes sign-up in the API and the console, whatever the sign-up switch on Sign-up says. On leaves that switch in charge.',
  },
  {
    key: 'join_codes',
    label: 'Join codes',
    defaultOn: true,
    hint: 'Allow join codes at sign-up and manage them under Users. Turning this off keeps ordinary sign-up unchanged. Unexpired, unrevoked codes work again when you turn it back on.',
  },
  {
    key: 'organizations',
    label: 'Organizations',
    defaultOn: true,
    hint: 'Admin → Organizations, the organization console and their API routes. Off is refused while an organization exists: delete each one first.',
  },
  {
    key: 'rag',
    label: 'Documentation search (RAG)',
    defaultOn: true,
    hint: 'The RAG endpoints the documentation assistant uses. Off makes them answer 403.',
  },
  {
    key: 'rag_public',
    label: 'Docs assistant for visitors',
    defaultOn: false,
    hint: 'Lets people who are not signed in ask the documentation assistant, one question every 4 seconds per IP address. The RAG_API_KEY account pays, so its daily quota is the most they can spend together. Needs Documentation search on.',
  },
  {
    key: 'public_stats',
    label: 'Public usage statistics',
    defaultOn: false,
    hint: 'Publishes aggregate usage statistics at /stats. A scheduled job builds them; see the distribution guide.',
  },
  {
    key: 'openinfra',
    label: 'OpenInfra fleet page',
    defaultOn: false,
    hint: 'Publishes the GPU fleet and engine metrics OpenInfra reporters collect at /openinfra. Collecting needs only OPENINFRA_INGEST_TOKEN.',
  },
  {
    key: 'experiments',
    label: 'Experiments',
    defaultOn: false,
    hint: 'Admin → Experiments, the research experiment API and request shadow sampling. Off makes their routes answer 404 and stops sampling, whatever the experiments switch in Admin → Experiments says.',
  },
];

export interface SiteForm {
  distributionId: string;
  displayName: string;
  release: string;
  publicBaseUrl: string;
  supportEmail: string;
  /** Whether each feature is on. */
  features: Record<FeatureKey, boolean>;
  currency: Currency;
  deploymentTarget: string;
}

/** A field's id in `SiteResult.errors`: its JSON Pointer without the leading slash. */
export const FIELD_IDS = {
  distributionId: 'distribution/id',
  displayName: 'distribution/display_name',
  release: 'distribution/release',
  publicBaseUrl: 'site/public_base_url',
  supportEmail: 'site/support_email',
  currency: 'accounting/currency',
  deploymentTarget: 'deployment/target',
} as const;

export function featureFieldId(key: FeatureKey): string {
  return `features/${key}`;
}

const SECTIONS = ['distribution', 'site', 'features', 'deployment', 'accounting'] as const;

function defaultOn(feature: FeatureDefinition, experimentsDefaultOn: boolean): boolean {
  return feature.key === 'experiments' ? experimentsDefaultOn : feature.defaultOn;
}

/** The string at `section.key`, '' when absent, or null when it is not a string. */
function stringAt(document: JsonObject, section: string, key: string): string | null {
  const block = document[section];
  const value = isJsonObject(block) ? block[key] : undefined;
  if (value === undefined) return '';
  return typeof value === 'string' ? value : null;
}

/**
 * The form for a document's text, or null when the form could not show it
 * exactly: text that is not a JSON object, an integer beyond 2^53, a section
 * that is not an object, or a value the form edits that is not of its type.
 * Blank text is an empty document.
 */
export function siteForm(text: string, experimentsDefaultOn = false): SiteForm | null {
  const document = parseDocument(text);
  if (document === null || !keepsItsValues(text)) return null;
  for (const section of SECTIONS) {
    if (document[section] !== undefined && !isJsonObject(document[section])) return null;
  }
  const strings = {
    distributionId: stringAt(document, 'distribution', 'id'),
    displayName: stringAt(document, 'distribution', 'display_name'),
    release: stringAt(document, 'distribution', 'release'),
    publicBaseUrl: stringAt(document, 'site', 'public_base_url'),
    supportEmail: stringAt(document, 'site', 'support_email'),
    deploymentTarget: stringAt(document, 'deployment', 'target'),
  };
  if (Object.values(strings).some((value) => value === null)) return null;

  const block = (document.features ?? {}) as JsonObject;
  const features = {} as Record<FeatureKey, boolean>;
  for (const feature of FEATURES) {
    const value = block[feature.key];
    if (value === undefined || value === null)
      features[feature.key] = defaultOn(feature, experimentsDefaultOn);
    else if (typeof value === 'boolean') features[feature.key] = value;
    else return null;
  }

  const currency = stringAt(document, 'accounting', 'currency');
  if (currency === null) return null;
  if (currency !== '' && !(CURRENCIES as readonly string[]).includes(currency)) return null;

  return {
    ...(strings as Record<keyof typeof strings, string>),
    features,
    currency: (currency || 'USD') as Currency,
  };
}

export interface SiteResult {
  document: JsonObject;
  /** Why a field's text is not a value the backend accepts, by field id. */
  errors: Record<string, string>;
}

/** `section` of `document` with `key` set to `value`; an empty section is left out. */
function withSectionKey(
  document: JsonObject,
  section: string,
  key: string,
  value: string | boolean | undefined,
): JsonObject {
  const block = isJsonObject(document[section]) ? (document[section] as JsonObject) : {};
  const next = withKey(block, key, value);
  return withKey(document, section, Object.keys(next).length > 0 ? next : undefined);
}

/** Whether `text` is a whole http(s) address: `https://a b` is not. */
function isWebAddress(text: string): boolean {
  if (/\s/.test(text)) return false;
  try {
    const url = new URL(text);
    return (url.protocol === 'http:' || url.protocol === 'https:') && url.hostname !== '';
  } catch {
    return false;
  }
}

/** A text field's value: trimmed, and left out when blank. */
const text = (value: string) => value.trim() || undefined;

/**
 * What a feature's key holds: `undefined` (left out) at the switch's default,
 * unless the document already said so explicitly, which it keeps.
 */
function featureValue(
  base: JsonObject,
  feature: FeatureDefinition,
  on: boolean,
  experimentsDefaultOn: boolean,
) {
  const current = isJsonObject(base.features) ? base.features[feature.key] : undefined;
  if (on !== defaultOn(feature, experimentsDefaultOn)) return on;
  return current === on ? on : undefined;
}

/**
 * The document the form describes, written onto *base*: every key the form
 * does not edit stays where it was. Fields whose text the backend would refuse
 * are named in `errors`; the document holds what was typed regardless.
 */
export function siteFromForm(
  base: JsonObject,
  form: SiteForm,
  experimentsDefaultOn = false,
): SiteResult {
  const errors: Record<string, string> = {};
  let document = base;
  document = withSectionKey(document, 'distribution', 'display_name', text(form.displayName));
  document = withSectionKey(document, 'distribution', 'release', text(form.release));
  document = withSectionKey(document, 'site', 'public_base_url', text(form.publicBaseUrl));
  document = withSectionKey(document, 'site', 'support_email', text(form.supportEmail));
  document = withSectionKey(document, 'deployment', 'target', text(form.deploymentTarget));
  for (const feature of FEATURES) {
    document = withSectionKey(
      document,
      'features',
      feature.key,
      featureValue(base, feature, form.features[feature.key], experimentsDefaultOn),
    );
  }
  const baseCurrency = isJsonObject(base.accounting) ? base.accounting.currency : undefined;
  document = withSectionKey(
    document,
    'accounting',
    'currency',
    form.currency === 'USD' && baseCurrency !== 'USD' ? undefined : form.currency,
  );

  const url = form.publicBaseUrl.trim();
  if (url && !isWebAddress(url)) {
    errors[FIELD_IDS.publicBaseUrl] = 'Enter an address that starts with http:// or https://.';
  }
  const email = form.supportEmail.trim();
  if (email && !/^[^\s@]+@[^\s@]+$/.test(email)) {
    errors[FIELD_IDS.supportEmail] = 'Enter an email address.';
  }

  // Anything in the document needs its schema version and an id; a document
  // the form emptied stays empty, which the backend reads as no document.
  const id = text(form.distributionId);
  const holdsAnything = Object.keys(document).some(
    (key) => key !== 'schema_version' && key !== 'distribution',
  );
  const distribution = isJsonObject(document.distribution) ? document.distribution : {};
  const distributionHolds = Object.keys(distribution).some((key) => key !== 'id');
  if (holdsAnything || distributionHolds || id !== undefined || base.schema_version !== undefined) {
    if (document.schema_version === undefined) {
      // Put first, where the backend's own examples have it.
      document = { schema_version: 1, ...document };
    }
    if (document.distribution === undefined) {
      const { schema_version: version, ...rest } = document;
      document = { schema_version: version, distribution: {}, ...rest };
    }
    document = withSectionKey(document, 'distribution', 'id', id ?? DEFAULT_DISTRIBUTION_ID);
  } else {
    document = withKey(document, 'distribution', undefined);
  }
  return { document, errors };
}

/** One sentence per thing the document decides, for the top of the card. */
export function siteSummary(form: SiteForm): string[] {
  const on = FEATURES.filter((feature) => form.features[feature.key]).map((f) => f.label);
  const off = FEATURES.filter((feature) => !form.features[feature.key]).map((f) => f.label);
  const lines: string[] = [];
  if (on.length > 0) lines.push(`On: ${on.join(', ')}.`);
  if (off.length > 0) lines.push(`Off: ${off.join(', ')}.`);
  lines.push(`The ledger is kept in ${form.currency}.`);
  return lines;
}

/**
 * How the gateway's refusal to turn organizations off while one exists
 * begins (`TURN_OFF_REFUSED` in `apps/backend/serving/organizations.py`). It
 * names no JSON Pointer, so it is matched by its text.
 */
const ORGANIZATIONS_REFUSAL = 'Organizations cannot be turned off while one exists.';

/**
 * Whether the reason a save was refused names the field with this id, or a
 * value in it: by its JSON Pointer, or, for the Organizations switch, by the
 * refusal that is about it.
 */
export function flaggedBy(reason: string | undefined, fieldId: string): boolean {
  if (!reason) return false;
  if (fieldId === featureFieldId('organizations') && reason.includes(ORGANIZATIONS_REFUSAL)) {
    return true;
  }
  return reason.includes(`/${fieldId} `) || reason.includes(`/${fieldId}/`);
}
