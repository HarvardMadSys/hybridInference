import '@testing-library/jest-dom/vitest';
import { useState } from 'react';
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';

import { SiteConfigProvider } from '@/components/providers/SiteConfigProvider';
import { buildTimeSiteConfig } from '@/config/site-config';
import type { ConfigEntry } from '@/lib/api/config';

import { ConfigEntryField } from './ConfigEntryField';
import type { ConfigDraft } from './configDrafts';

function siteEntry(value: string | null): ConfigEntry {
  return {
    key: 'SITE_CONFIGURATION',
    category: 'application',
    description: 'Public site identity and feature policy as JSON.',
    type: 'text',
    secret: false,
    required: false,
    missing: false,
    is_set: value !== null,
    value,
    default: null,
    source: value !== null ? 'database' : 'default',
    restart_required: false,
    pending_restart: false,
    environment_ignored: false,
    immutable: false,
    setup: true,
    one_time: false,
    custom: false,
    invalid: null,
    used_by: [],
    updated_at: null,
    updated_by: null,
    document: true,
    locked: false,
    choices: [],
    case_sensitive: false,
    applies_when: null,
    origin: 'static',
    security_relevant: false,
    group: null,
    apply_mode: 'live',
  };
}

let latest: ConfigDraft | undefined;

function Harness({ entry, serverError }: { entry: ConfigEntry; serverError?: string }) {
  const [draft, setDraft] = useState<ConfigDraft | undefined>();
  latest = draft;
  return (
    <>
      <ConfigEntryField
        entry={entry}
        draft={draft}
        onChange={(_key, next) => setDraft(next)}
        serverError={serverError}
      />
      <button type="button" onClick={() => setDraft(undefined)}>
        Discard
      </button>
    </>
  );
}

function renderSite(value: string | null, serverError?: string) {
  latest = undefined;
  render(<Harness entry={siteEntry(value)} serverError={serverError} />);
  return within(screen.getByRole('group', { name: 'SITE_CONFIGURATION' }));
}

const saved = () => JSON.parse((latest as { value: string }).value);

afterEach(cleanup);

describe('SiteConfigurationEditor', () => {
  it('keeps a deployment opt-in out of unrelated edits and saves an explicit off', () => {
    render(
      <SiteConfigProvider initialConfig={{ ...buildTimeSiteConfig, experimentsDefaultOn: true }}>
        <Harness entry={siteEntry('{"schema_version":1,"distribution":{"id":"demo"}}')} />
      </SiteConfigProvider>,
    );
    const toggle = screen.getByRole('switch', { name: /^Experiments/ });
    expect(toggle).toHaveAttribute('aria-checked', 'true');
    fireEvent.click(screen.getByRole('switch', { name: /Organizations/ }));
    expect(saved().features).toEqual({ organizations: false });
    fireEvent.click(toggle);
    expect(saved().features).toEqual({ organizations: false, experiments: false });
    fireEvent.click(toggle);
    expect(saved().features).toEqual({ organizations: false });
  });

  it('turns organizations off with a switch, writing a document the backend accepts', () => {
    const card = renderSite(null);
    fireEvent.click(card.getByRole('switch', { name: /Organizations/ }));
    expect(card.getByRole('switch', { name: /Organizations/ })).toHaveAttribute(
      'aria-checked',
      'false',
    );
    expect(saved()).toEqual({
      schema_version: 1,
      distribution: { id: 'neutral' },
      features: { organizations: false },
    });
    // Back on: nothing is left to save.
    fireEvent.click(card.getByRole('switch', { name: /Organizations/ }));
    expect(latest).toBeUndefined();
  });

  it('controls join codes independently of public sign-up and experiments', () => {
    const card = renderSite(
      '{"schema_version":1,"distribution":{"id":"demo"},"features":{"public_signup":false,"experiments":true}}',
    );
    const toggle = card.getByRole('switch', { name: /^Join codes/ });
    expect(toggle).toHaveAttribute('aria-checked', 'true');
    fireEvent.click(toggle);
    expect(saved().features).toEqual({
      public_signup: false,
      experiments: true,
      join_codes: false,
    });
    fireEvent.click(toggle);
    expect(latest).toBeUndefined();
  });

  it('turns experiments on with a switch, off by default', () => {
    const card = renderSite(null);
    expect(card.getByRole('switch', { name: /^Experiments/ })).toHaveAttribute(
      'aria-checked',
      'false',
    );
    fireEvent.click(card.getByRole('switch', { name: /^Experiments/ }));
    expect(saved()).toEqual({
      schema_version: 1,
      distribution: { id: 'neutral' },
      features: { experiments: true },
    });
    // Back off: nothing is left to save.
    fireEvent.click(card.getByRole('switch', { name: /^Experiments/ }));
    expect(latest).toBeUndefined();
  });

  it('keeps what the form does not edit', () => {
    const card = renderSite(
      JSON.stringify({
        schema_version: 1,
        distribution: { id: 'team' },
        features: { routers: ['fixed'], organizations: false },
      }),
    );
    fireEvent.click(card.getByRole('switch', { name: /Organizations/ }));
    expect(saved()).toEqual({
      schema_version: 1,
      distribution: { id: 'team' },
      features: { routers: ['fixed'] },
    });
  });

  it('holds the save back while an email is not one', () => {
    const card = renderSite(null);
    fireEvent.change(card.getByRole('textbox', { name: /Support email/ }), {
      target: { value: 'nobody' },
    });
    expect(card.getByText('Enter an email address.')).toBeInTheDocument();
    expect(latest).toMatchObject({
      kind: 'value',
      error: expect.stringContaining('support_email'),
    });
  });

  it('marks the Organizations switch when an organization keeps it on', () => {
    // The gateway's own words (refuse_turning_off), which name no JSON Pointer.
    const card = renderSite(
      '{"schema_version": 1, "distribution": {"id": "t"}}',
      'Organizations cannot be turned off while one exists. Delete each organization first (Example University), in Admin, Organizations.',
    );
    expect(card.getByRole('switch', { name: /Organizations/ })).toHaveAttribute(
      'aria-invalid',
      'true',
    );
    expect(card.getByRole('switch', { name: /Public sign-up/ })).not.toHaveAttribute(
      'aria-invalid',
    );
  });

  it('marks the field a refusal names by its pointer', () => {
    const card = renderSite(
      '{"schema_version": 1, "distribution": {"id": "t"}}',
      'SITE_CONFIGURATION: /accounting/currency must be USD until the ledger is migrated',
    );
    expect(card.getByRole('combobox', { name: /Ledger currency/ })).toHaveAttribute(
      'aria-invalid',
      'true',
    );
  });

  it('opens on JSON for a document the form cannot show', () => {
    render(<Harness entry={siteEntry('{"features": {"rag": "no"}}')} />);
    expect(screen.queryByRole('switch', { name: /Organizations/ })).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Form' })).toBeDisabled();
    expect(screen.getByRole('button', { name: 'JSON' })).toHaveAttribute('aria-pressed', 'true');
  });

  it('switches to the JSON view and back', () => {
    renderSite(null);
    fireEvent.click(screen.getByRole('button', { name: 'JSON' }));
    expect(screen.queryByRole('switch', { name: /Organizations/ })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Form' }));
    expect(screen.getByRole('switch', { name: /Organizations/ })).toBeInTheDocument();
  });
});
