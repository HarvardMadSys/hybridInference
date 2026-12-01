import { describe, expect, it } from 'vitest';

import { parseDocument } from './documentFields';
import {
  ORGANIZATIONS_REFUSAL,
  flaggedBy,
  siteForm,
  siteFromForm,
  siteSummary,
  type SiteForm,
} from './siteConfiguration';

function formOf(text: string): SiteForm {
  const form = siteForm(text);
  if (form === null) throw new Error('expected a form');
  return form;
}

function apply(text: string, change: (form: SiteForm) => SiteForm) {
  return siteFromForm(parseDocument(text) ?? {}, change(formOf(text)));
}

const withFeature = (key: keyof SiteForm['features'], on: boolean) => (form: SiteForm) => ({
  ...form,
  features: { ...form.features, [key]: on },
});

describe('siteForm', () => {
  it('reads an empty document as every feature at its default', () => {
    const form = formOf('');
    expect(form.features).toEqual({
      public_signup: true,
      organizations: true,
      rag: true,
      public_stats: false,
      openinfra: false,
    });
    expect(form.currency).toBe('USD');
    expect(form.distributionId).toBe('');
  });

  it('reads explicit switches and identity', () => {
    const form = formOf(
      JSON.stringify({
        schema_version: 1,
        distribution: { id: 'team', display_name: 'Team' },
        site: { support_email: 'help@example.test' },
        features: { organizations: false, openinfra: true, public_signup: null },
        accounting: { currency: 'CNY' },
      }),
    );
    expect(form.distributionId).toBe('team');
    expect(form.displayName).toBe('Team');
    expect(form.supportEmail).toBe('help@example.test');
    expect(form.features.organizations).toBe(false);
    expect(form.features.openinfra).toBe(true);
    expect(form.features.public_signup).toBe(true);
    expect(form.currency).toBe('CNY');
  });

  it.each([
    ['not an object', '[1]'],
    ['invalid JSON', '{'],
    ['a section that is not an object', '{"features": true}'],
    ['a switch that is not a boolean', '{"features": {"rag": "no"}}'],
    ['a name that is not text', '{"distribution": {"id": 3}}'],
    ['an unknown currency', '{"accounting": {"currency": "EUR"}}'],
  ])('cannot show %s', (_name, text) => {
    expect(siteForm(text)).toBeNull();
  });
});

describe('siteFromForm', () => {
  it('turns organizations off in an empty document, adding the header the backend needs', () => {
    const { document, errors } = apply('', withFeature('organizations', false));
    expect(errors).toEqual({});
    expect(document).toEqual({
      schema_version: 1,
      distribution: { id: 'neutral' },
      features: { organizations: false },
    });
    expect(Object.keys(document)).toEqual(['schema_version', 'distribution', 'features']);
  });

  it('leaves an empty document empty when a switch goes back to its default', () => {
    const { document } = siteFromForm({}, formOf(''));
    expect(document).toEqual({});
  });

  it('turns organizations on again by leaving the key out', () => {
    const text = JSON.stringify({
      schema_version: 1,
      distribution: { id: 'team' },
      features: { organizations: false, rag: false },
    });
    const { document } = apply(text, withFeature('organizations', true));
    expect(document).toEqual({
      schema_version: 1,
      distribution: { id: 'team' },
      features: { rag: false },
    });
  });

  it('keeps an explicit default the document already had', () => {
    const text = JSON.stringify({
      schema_version: 1,
      distribution: { id: 'team' },
      features: { organizations: true, public_stats: false },
    });
    expect(apply(text, (form) => form).document).toEqual(JSON.parse(text));
  });

  it('turns an opt-in feature on with true, and off by leaving it out', () => {
    const on = apply('', withFeature('public_stats', true)).document;
    expect(on.features).toEqual({ public_stats: true });
    const off = apply(JSON.stringify(on), withFeature('public_stats', false)).document;
    expect(off).toEqual({ schema_version: 1, distribution: { id: 'neutral' } });
  });

  it('keeps the keys the form does not edit', () => {
    const text = JSON.stringify({
      schema_version: 1,
      distribution: { id: 'team', extra: 'kept' },
      site: { terms_document: 'terms' },
      features: { routers: ['fixed'] },
      deployment: { target: 'production' },
    });
    const { document } = apply(text, withFeature('rag', false));
    expect(document).toEqual({
      schema_version: 1,
      distribution: { id: 'team', extra: 'kept' },
      site: { terms_document: 'terms' },
      features: { routers: ['fixed'], rag: false },
      deployment: { target: 'production' },
    });
  });

  it('writes the identity, trimmed, and leaves blank fields out', () => {
    const { document } = apply('', (form) => ({
      ...form,
      distributionId: ' team ',
      displayName: 'Team gateway',
      publicBaseUrl: 'https://gateway.example',
      supportEmail: '',
    }));
    expect(document).toEqual({
      schema_version: 1,
      distribution: { id: 'team', display_name: 'Team gateway' },
      site: { public_base_url: 'https://gateway.example' },
    });
  });

  it('writes CNY, and leaves USD out unless the document said it', () => {
    expect(apply('', (form) => ({ ...form, currency: 'CNY' })).document.accounting).toEqual({
      currency: 'CNY',
    });
    const explicit =
      '{"schema_version": 1, "distribution": {"id": "t"}, "accounting": {"currency": "USD"}}';
    expect(apply(explicit, (form) => form).document.accounting).toEqual({ currency: 'USD' });
  });

  it('names an address and an email the backend would not use', () => {
    const { errors } = apply('', (form) => ({
      ...form,
      publicBaseUrl: 'gateway.example',
      supportEmail: 'nobody',
    }));
    expect(errors).toEqual({
      'site/public_base_url': 'Enter an address that starts with http:// or https://.',
      'site/support_email': 'Enter an email address.',
    });
  });
});

describe('the public address check', () => {
  it.each(['https://gateway.example', 'http://localhost:13001', 'https://gateway.example/console'])(
    'accepts %s',
    (url) => {
      expect(apply('', (form) => ({ ...form, publicBaseUrl: url })).errors).toEqual({});
    },
  );

  it.each(['https://a b', 'https://exa mple.com', 'ftp://gateway.example', 'https://', 'gateway'])(
    'refuses %s',
    (url) => {
      expect(apply('', (form) => ({ ...form, publicBaseUrl: url })).errors).toHaveProperty(
        'site/public_base_url',
      );
    },
  );
});

describe('flaggedBy', () => {
  it('flags only the Organizations switch for the refusal that is about it', () => {
    const reason = `${ORGANIZATIONS_REFUSAL} Delete each organization first (A), in Admin, Organizations.`;
    expect(flaggedBy(reason, 'features/organizations')).toBe(true);
    expect(flaggedBy(reason, 'features/rag')).toBe(false);
  });
});

describe('siteSummary', () => {
  it('says which features are on and off', () => {
    expect(siteSummary(formOf('{"features": {"organizations": false}}'))).toEqual([
      'On: Public sign-up, Documentation search (RAG).',
      'Off: Organizations, Public usage statistics, OpenInfra fleet page.',
      'The ledger is kept in USD.',
    ]);
  });
});
