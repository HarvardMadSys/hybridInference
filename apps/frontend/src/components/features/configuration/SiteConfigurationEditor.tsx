'use client';

import { useId, useMemo, useState, type ReactNode } from 'react';

import { FIELD_INVALID, TEXT_FIELD } from '@/components/features/admin/adminStyles';
import type { ConfigEntry } from '@/lib/api/config';

import { currentInput, settleDraft, type ConfigDraft } from './configDrafts';
import { documentText, parseDocument, sameJson } from './documentFields';
import { NOT_A_LOGIN_FIELD } from './notALoginField';
import {
  CURRENCIES,
  DEFAULT_DISTRIBUTION_ID,
  FEATURES,
  FIELD_IDS,
  featureFieldId,
  flaggedBy,
  siteForm,
  siteFromForm,
  siteSummary,
  type Currency,
  type FeatureDefinition,
  type SiteForm,
} from './siteConfiguration';

type View = 'form' | 'json';

const LABEL = 'mb-1 block text-[12px] font-medium text-gray-700';
const HINT = 'mt-1 text-[11px] text-gray-500';
const ERROR = 'mt-0.5 text-[11px] text-red-600';
const SECTION_TITLE = 'mb-2 text-[11px] font-semibold uppercase tracking-wide text-gray-500';
const VARIABLE = 'ml-1.5 font-mono text-[11px] font-normal text-gray-400';

/**
 * The site configuration's editor: one card with the feature switches, the
 * deployment's identity and public site, and the ledger currency. Each value
 * has a readable label with its key beside it; a switch at its default and a
 * field left empty leave their key out. Keys the card does not edit are kept,
 * and the whole document is a click away as JSON. The draft is the document's
 * JSON text, so saving, discarding and conflicts work as they do for any
 * setting.
 */
export function SiteConfigurationEditor({
  entry,
  draft,
  onChange,
  json,
  labelId,
  describedBy,
  serverError,
  disabled = false,
}: {
  entry: ConfigEntry;
  draft: ConfigDraft | undefined;
  onChange: (key: string, draft: ConfigDraft | undefined) => void;
  /** The document's JSON view: the setting's own text editor. */
  json: ReactNode;
  labelId: string;
  describedBy?: string;
  serverError?: string;
  disabled?: boolean;
}) {
  const text = String(currentInput(entry, draft));
  const form = useMemo(() => siteForm(text), [text]);
  const [view, setView] = useState<View>(() => (form !== null ? 'form' : 'json'));
  const shown: View = view === 'form' && form !== null ? 'form' : 'json';

  const choose = (next: View) => {
    // A field that is not a value of its type stays behind in the card: the
    // JSON shows, and saves, the document the other fields made.
    if (next === 'json' && draft?.kind === 'value' && draft.error) {
      onChange(entry.key, settleDraft(entry, { kind: 'value', value: draft.value }));
    }
    setView(next);
  };

  let note = 'The whole document as JSON.';
  if (shown === 'form') note = 'Changes apply within seconds of Save. Other keys are kept.';
  else if (parseDocument(text) === null) {
    note = 'This text is not a JSON object; correct it to edit the site as a form.';
  } else if (form === null) {
    note = 'This document holds a value the form cannot show exactly; edit it as JSON.';
  }

  return (
    <div className="max-w-4xl">
      <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
        <p className="text-[11px] text-gray-500">{note}</p>
        <div
          role="group"
          aria-label={`Edit ${entry.key} as`}
          className="inline-flex shrink-0 rounded-md border border-gray-200 bg-gray-50 p-0.5 text-[12px]"
        >
          {(['form', 'json'] as const).map((option) => (
            <button
              key={option}
              type="button"
              aria-pressed={shown === option}
              disabled={option === 'form' && form === null}
              onClick={() => choose(option)}
              className={`rounded px-2.5 py-0.5 font-medium transition disabled:cursor-not-allowed disabled:opacity-40 ${
                shown === option
                  ? 'bg-white text-gray-900 shadow-sm'
                  : 'text-gray-500 hover:text-gray-900'
              }`}
            >
              {option === 'form' ? 'Form' : 'JSON'}
            </button>
          ))}
        </div>
      </div>
      {shown === 'form' ? (
        <SiteCard
          entry={entry}
          draft={draft}
          onChange={onChange}
          labelId={labelId}
          describedBy={describedBy}
          serverError={serverError}
          disabled={disabled}
        />
      ) : (
        json
      )}
    </div>
  );
}

/** What was set in the card, and the document it was set onto. */
interface Session {
  /** The draft this was set onto, or that the last edit here made. */
  draft: ConfigDraft | undefined;
  /** The saved document's text then, which a reload or another save can replace. */
  saved: string;
  /** The document's text when editing began. */
  base: string;
  form: SiteForm;
}

function startSession(entry: ConfigEntry, draft: ConfigDraft | undefined): Session {
  const base = String(currentInput(entry, draft));
  // The card is only shown for a document it can show.
  return { draft, saved: String(currentInput(entry, undefined)), base, form: siteForm(base)! };
}

function problemSummary(errors: Record<string, string>): string {
  const ids = Object.keys(errors);
  if (ids.length === 1) return `${ids[0]}: ${errors[ids[0]]}`;
  return `${ids.length} fields are not valid: ${ids.join(', ')}.`;
}

function SiteCard({
  entry,
  draft,
  onChange,
  labelId,
  describedBy,
  serverError,
  disabled,
}: {
  entry: ConfigEntry;
  draft: ConfigDraft | undefined;
  onChange: (key: string, draft: ConfigDraft | undefined) => void;
  labelId: string;
  describedBy?: string;
  serverError?: string;
  disabled: boolean;
}) {
  const baseId = useId();
  const savedText = String(currentInput(entry, undefined));
  const [session, setSession] = useState<Session>(() => startSession(entry, draft));
  let current = session;
  // Changed somewhere else -- Discard, the JSON view, a save, a reload -- or,
  // with nothing unsaved here, a newer saved document: the card starts again
  // from the document as it is now.
  if (session.draft !== draft || (draft === undefined && session.saved !== savedText)) {
    current = startSession(entry, draft);
    setSession(current);
  }
  const { form } = current;
  const base = useMemo(() => parseDocument(current.base) ?? {}, [current.base]);
  const errors = useMemo(() => siteFromForm(base, form).errors, [base, form]);

  const update = (next: SiteForm) => {
    const result = siteFromForm(base, next);
    const saved = parseDocument(savedText);
    const invalid = Object.keys(result.errors).length > 0;
    let nextDraft: ConfigDraft | undefined;
    if (!invalid && saved !== null && sameJson(result.document, saved)) {
      nextDraft = undefined;
    } else {
      nextDraft = {
        kind: 'value',
        // A document whose values did not change keeps its own text.
        value: sameJson(result.document, base) ? current.base : documentText(result.document),
        ...(invalid ? { error: problemSummary(result.errors) } : {}),
      };
    }
    setSession({ draft: nextDraft, saved: savedText, base: current.base, form: next });
    onChange(entry.key, nextDraft);
  };
  const set = <K extends keyof SiteForm>(key: K, value: SiteForm[K]) =>
    update({ ...form, [key]: value });

  const fid = (id: string) => `${baseId}-${id.replace(/\//g, '-')}`;
  const textField = (
    key:
      | 'distributionId'
      | 'displayName'
      | 'release'
      | 'deploymentTarget'
      | 'publicBaseUrl'
      | 'supportEmail',
    label: string,
    hint: string,
    placeholder?: string,
  ) => (
    <TextField
      id={fid(FIELD_IDS[key])}
      label={label}
      variable={FIELD_IDS[key].replace('/', '.')}
      value={form[key]}
      placeholder={placeholder}
      error={errors[FIELD_IDS[key]]}
      flagged={flaggedBy(serverError, FIELD_IDS[key])}
      disabled={disabled}
      hint={hint}
      onChange={(value) => set(key, value)}
    />
  );
  const currencyFlagged = flaggedBy(serverError, FIELD_IDS.currency);

  return (
    <div
      role="group"
      aria-labelledby={labelId}
      aria-describedby={describedBy}
      className="space-y-5 rounded-md border border-gray-200 p-4"
    >
      <ul
        aria-label="What this configuration does"
        className="space-y-0.5 rounded-md bg-gray-50 px-3 py-2 text-[12px] text-gray-700"
      >
        {siteSummary(form).map((line) => (
          <li key={line}>{line}</li>
        ))}
      </ul>

      <section>
        <h4 className={SECTION_TITLE}>Features</h4>
        <ul className="divide-y divide-gray-100 rounded-md border border-gray-200">
          {FEATURES.map((feature) => (
            <FeatureSwitch
              key={feature.key}
              id={fid(featureFieldId(feature.key))}
              feature={feature}
              on={form.features[feature.key]}
              flagged={flaggedBy(serverError, featureFieldId(feature.key))}
              disabled={disabled}
              onChange={(on) => set('features', { ...form.features, [feature.key]: on })}
            />
          ))}
        </ul>
      </section>

      <section>
        <h4 className={SECTION_TITLE}>Identity</h4>
        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
          {textField(
            'displayName',
            'Site name',
            'The name the console and public pages show. Emails and other backend-produced content use SITE_NAME when it is set.',
          )}
          {textField(
            'distributionId',
            'Distribution ID',
            `A short name for this deployment. Left empty, it is ${DEFAULT_DISTRIBUTION_ID}.`,
            DEFAULT_DISTRIBUTION_ID,
          )}
          {textField('release', 'Release', 'A label for the deployed release. Informational.')}
          {textField(
            'deploymentTarget',
            'Deployment target',
            'A label such as production or staging. Informational.',
          )}
        </div>
      </section>

      <section>
        <h4 className={SECTION_TITLE}>Public site</h4>
        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
          {textField(
            'publicBaseUrl',
            'Public address',
            'The console’s public URL, unless SITE_PUBLIC_BASE_URL is set.',
            'https://gateway.example',
          )}
          {textField(
            'supportEmail',
            'Support email',
            'Where users are told to ask for help, unless SITE_SUPPORT_EMAIL is set.',
            'support@example.com',
          )}
        </div>
      </section>

      <section>
        <h4 className={SECTION_TITLE}>Accounting</h4>
        <div className="max-w-sm">
          <label htmlFor={fid(FIELD_IDS.currency)} className={LABEL}>
            Ledger currency
            <span className={VARIABLE}>accounting.currency</span>
          </label>
          <select
            id={fid(FIELD_IDS.currency)}
            value={form.currency}
            disabled={disabled}
            onChange={(event) => set('currency', event.target.value as Currency)}
            aria-invalid={currencyFlagged || undefined}
            aria-describedby={`${fid(FIELD_IDS.currency)}-hint`}
            className={`${TEXT_FIELD} max-w-[12rem] ${currencyFlagged ? FIELD_INVALID : ''}`}
          >
            {CURRENCIES.map((currency) => (
              <option key={currency} value={currency}>
                {currency}
              </option>
            ))}
          </select>
          <p id={`${fid(FIELD_IDS.currency)}-hint`} className={HINT}>
            Changing it needs an offline ledger migration first; Save is refused until the ledger
            matches.
          </p>
        </div>
      </section>
    </div>
  );
}

function FeatureSwitch({
  id,
  feature,
  on,
  flagged,
  disabled,
  onChange,
}: {
  id: string;
  feature: FeatureDefinition;
  on: boolean;
  flagged: boolean;
  disabled: boolean;
  onChange: (on: boolean) => void;
}) {
  return (
    <li className="flex items-start justify-between gap-4 px-3 py-2.5">
      <div className="min-w-0">
        <label htmlFor={id} className="text-[13px] font-medium text-gray-800">
          {feature.label}
          <span className={VARIABLE}>features.{feature.key}</span>
        </label>
        <p id={`${id}-hint`} className={`${HINT} ${flagged ? 'text-red-600' : ''}`}>
          {feature.hint}
        </p>
      </div>
      <div className="flex shrink-0 items-center gap-2 pt-0.5">
        <span className="text-[12px] text-gray-500" aria-hidden>
          {on ? 'On' : 'Off'}
        </span>
        <button
          id={id}
          type="button"
          role="switch"
          aria-checked={on}
          aria-describedby={`${id}-hint`}
          aria-invalid={flagged || undefined}
          disabled={disabled}
          onClick={() => onChange(!on)}
          className={`relative inline-flex h-6 w-11 shrink-0 cursor-pointer rounded-full border-2 border-transparent transition-colors duration-200 ease-in-out focus:outline-none focus:ring-2 focus:ring-gray-400 focus:ring-offset-2 disabled:cursor-not-allowed disabled:opacity-40 ${
            on ? 'bg-gray-900' : 'bg-gray-200'
          }`}
        >
          <span
            className={`pointer-events-none inline-block h-5 w-5 transform rounded-full bg-white shadow ring-0 transition duration-200 ease-in-out ${
              on ? 'translate-x-5' : 'translate-x-0'
            }`}
          />
        </button>
      </div>
    </li>
  );
}

function TextField({
  id,
  label,
  variable,
  value,
  placeholder,
  error,
  flagged,
  disabled,
  hint,
  onChange,
}: {
  id: string;
  label: string;
  variable: string;
  value: string;
  placeholder?: string;
  error?: string;
  flagged: boolean;
  disabled: boolean;
  hint: string;
  onChange: (value: string) => void;
}) {
  const invalid = Boolean(error) || flagged;
  return (
    <div className="min-w-0">
      <label htmlFor={id} className={LABEL}>
        {label}
        <span className={VARIABLE}>{variable}</span>
      </label>
      <input
        id={id}
        type="text"
        value={value}
        placeholder={placeholder}
        disabled={disabled}
        spellCheck={false}
        autoComplete="off"
        {...NOT_A_LOGIN_FIELD}
        aria-invalid={invalid || undefined}
        aria-describedby={`${id}-hint${error ? ` ${id}-error` : ''}`}
        onChange={(event) => onChange(event.target.value)}
        className={`${TEXT_FIELD} ${invalid ? FIELD_INVALID : ''}`}
      />
      {error ? (
        <p id={`${id}-error`} className={ERROR}>
          {error}
        </p>
      ) : null}
      <p id={`${id}-hint`} className={HINT}>
        {hint}
      </p>
    </div>
  );
}
