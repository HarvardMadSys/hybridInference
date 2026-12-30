import { describe, expect, it } from 'vitest';

import { parseDocument } from './documentFields';
import { siteForm, siteFromForm, siteSummary, type SiteForm } from './siteConfiguration';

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

  it('turns experiments on only with an explicit true: they are off by default', () => {
    expect(formOf('').features.experiments).toBe(false);
    expect(formOf('{"features": {"experiments": null}}').features.experiments).toBe(false);
    expect(formOf('{"features": {"experiments": true}}').features.experiments).toBe(true);
    const on = apply('', withFeature('experiments', true)).document;
    expect(on.features).toEqual({ experiments: true });
    const off = apply(JSON.stringify(on), withFeature('experiments', false)).document;
    expect(off).toEqual({ schema_version: 1, distribution: { id: 'neutral' } });
    expect(off.features).toBeUndefined();
  });

  it('toggling experiments from true back to false omits the key alongside other features', () => {
    const text = JSON.stringify({
      schema_version: 1,
      distribution: { id: 'team' },
      features: { routers: ['fixed'], rag: false, experiments: true },
    });
    const { document } = apply(text, withFeature('experiments', false));
    expect(document).toEqual({
      schema_version: 1,
      distribution: { id: 'team' },
      features: { routers: ['fixed'], rag: false },
    });
    const features = document.features as Record<string, unknown>;
    expect('experiments' in features).toBe(false);
    expect(features.experiments).toBeUndefined();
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
  it.each(['http://localhost:13001', 'https://gateway.example/console'])('accepts %s', (url) => {
    expect(apply('', (form) => ({ ...form, publicBaseUrl: url })).errors).toEqual({});
  });

  it.each(['https://a b', 'ftp://gateway.example', 'https://'])('refuses %s', (url) => {
    expect(apply('', (form) => ({ ...form, publicBaseUrl: url })).errors).toHaveProperty(
      'site/public_base_url',
    );
  });
});

describe('siteSummary', () => {
  it('says which features are on and off', () => {
    expect(siteSummary(formOf('{"features": {"organizations": false}}'))).toEqual([
      'On: Public sign-up, Join codes, Documentation search (RAG).',
      'Off: Organizations, Docs assistant for visitors, Public usage statistics, OpenInfra fleet page, Experiments.',
      'The ledger is kept in USD.',
    ]);
  });
});
