import { consentTerms } from '@/test-utils/consent';
import { describe, expect, it, vi } from 'vitest';
import { buildTimeSiteConfig, withDefaultAssets } from './site-config';
import { resolveRuntimeSiteConfig } from './site-config-document.server';
import { SiteConfigLoadError } from './site-config-error';

const runtimeBranding = {
  app_description: 'Runtime description',
  site_host: 'runtime.example.test',
  organization: {
    name: 'Runtime Org',
    url: 'https://org.example.test',
    tagline: 'Runtime tagline',
  },
  links: {
    docs_url: 'https://docs.example.test',
    status_url: 'https://status.example.test',
    github_url: 'https://github.com/example/runtime/',
    nav: [{ label: 'Runtime Project', url: 'https://project.example.test/' }],
  },
  example: {
    api_base: 'https://api.example.test/',
    api_key_env_var: 'RUNTIME_API_KEY',
    model: 'runtime-model',
  },
  analytics: {
    statcounter_project_id: '12345',
    statcounter_security_key: 'safe_key',
  },
  signup: {
    turnstile_site_key: 'turnstile-site-key',
    fast_track_domain: 'example.edu',
    fast_track_org: 'Example University',
  },
  storage_key_prefix: 'runtime-example',
  data_policy_notice: 'Runtime data policy.',
  assets: {
    logo_url: '/site-assets/logo.svg',
    favicon_url: 'https://assets.example.test/favicon.ico',
  },
  team: [
    {
      name: 'Ada Example',
      affiliations: ['Example University'],
      badge: 'Lead',
      image: '/site-assets/team/ada.webp',
      website: 'https://ada.example.test',
    },
  ],
  sponsors: [
    {
      name: 'Example Labs',
      alt: 'Example Labs logo',
      src: 'https://assets.example.test/sponsor.svg',
      class_name: 'h-10',
      width: 200,
      height: 50,
    },
  ],
};

const runtimeDocument = {
  schema_version: 1,
  distribution: {
    id: 'example',
    display_name: 'Example Inference',
    release: '2026.07',
  },
  site: {
    public_base_url: 'https://inference.example.test/',
    support_email: 'support@example.test',
  },
  features: {
    routers: ['fixed'],
    public_signup: false,
    rag: false,
  },
  branding: runtimeBranding,
  setup: { required: false },
  configuration: { incomplete: false },
  accounting: { currency: 'USD' },
};

describe('resolveRuntimeSiteConfig', () => {
  it('accepts known report labels and drops malformed or unknown report options', () => {
    expect(resolveRuntimeSiteConfig(runtimeDocument).reportPanels).toBeUndefined();
    expect(
      resolveRuntimeSiteConfig({
        ...runtimeDocument,
        report_panels: { user_portraits: 'History', unknown_panel: 'Ignore' },
      }).reportPanels,
    ).toEqual({ user_portraits: 'History' });
    expect(
      resolveRuntimeSiteConfig({
        ...runtimeDocument,
        report_panels: { automation_score: { enabled: true } },
      }).reportPanels,
    ).toBeUndefined();
  });

  it('reads a phone-input policy only while the gateway publishes one', () => {
    expect(resolveRuntimeSiteConfig(runtimeDocument).phoneAuthPolicy).toBeUndefined();
    expect(
      resolveRuntimeSiteConfig({
        ...runtimeDocument,
        phone_auth_policy: { default_country_code: '86' },
      }).phoneAuthPolicy,
    ).toEqual({ defaultCountryCode: '86' });
    expect(() =>
      resolveRuntimeSiteConfig({
        ...runtimeDocument,
        phone_auth_policy: { default_country_code: '+86' },
      }),
    ).toThrow();
  });

  it('defaults to join codes for older gateways and reads the opt-out outside features', () => {
    expect(buildTimeSiteConfig.joinCodesEnabled).toBe(true);
    const legacy = resolveRuntimeSiteConfig(runtimeDocument);
    expect(legacy.joinCodesEnabled).toBe(true);
    for (const enabled of [true, false]) {
      const config = resolveRuntimeSiteConfig({ ...runtimeDocument, join_codes_enabled: enabled });
      expect(config.joinCodesEnabled).toBe(enabled);
      expect(config.features).toEqual(legacy.features);
    }
    expect(() =>
      resolveRuntimeSiteConfig({
        ...runtimeDocument,
        features: { ...runtimeDocument.features, join_codes_enabled: false },
      }),
    ).toThrow(SiteConfigLoadError);
  });

  it.each(['false', 0, null])('refuses a non-boolean join-code flag: %j', (value) => {
    expect(() =>
      resolveRuntimeSiteConfig({ ...runtimeDocument, join_codes_enabled: value }),
    ).toThrow(SiteConfigLoadError);
  });

  it('offers single sign-on only when the gateway publishes the block', () => {
    // A gateway with no provider enabled sends no key at all.
    expect(resolveRuntimeSiteConfig(runtimeDocument).sso).toEqual({ enabled: false });
    expect(resolveRuntimeSiteConfig({ ...runtimeDocument, sso: null }).sso).toEqual({
      enabled: false,
    });
    expect(resolveRuntimeSiteConfig({ ...runtimeDocument, sso: { enabled: true } }).sso).toEqual({
      enabled: true,
    });
    expect(resolveRuntimeSiteConfig({ ...runtimeDocument, sso: { enabled: false } }).sso).toEqual({
      enabled: false,
    });
    expect(buildTimeSiteConfig.sso).toEqual({ enabled: false });

    // A sibling of `features`, never a member of it: that object stays strict.
    const resolved = resolveRuntimeSiteConfig({ ...runtimeDocument, sso: { enabled: true } });
    expect(resolved.features).not.toHaveProperty('sso');
    expect(() =>
      resolveRuntimeSiteConfig({
        ...runtimeDocument,
        features: { ...runtimeDocument.features, sso: true },
      }),
    ).toThrow(SiteConfigLoadError);
  });

  it('ignores what a later gateway adds to the single sign-on block', () => {
    expect(
      resolveRuntimeSiteConfig({
        ...runtimeDocument,
        sso: { enabled: true, providers: [{ id: 'example-univ' }] },
      }).sso,
    ).toEqual({ enabled: true });
  });

  it.each([{ sso: { enabled: 'yes' } }, { sso: {} }])(
    'refuses a malformed single sign-on block rather than guessing: %j',
    (state) => {
      expect(() => resolveRuntimeSiteConfig({ ...runtimeDocument, ...state })).toThrow(
        SiteConfigLoadError,
      );
    },
  );

  it('only enables phone authentication when the server advertises it', () => {
    expect(resolveRuntimeSiteConfig(runtimeDocument).features.phoneAuth).toBe(false);
    expect(
      resolveRuntimeSiteConfig({
        ...runtimeDocument,
        features: { ...runtimeDocument.features, phone_auth: true },
      }).features.phoneAuth,
    ).toBe(true);
    expect(() =>
      resolveRuntimeSiteConfig({
        ...runtimeDocument,
        features: { ...runtimeDocument.features, phone_auth: 'true' },
      }),
    ).toThrow();
  });

  it('requires distinct confirmations in each translation and only displays active terms', () => {
    const document = {
      ...runtimeDocument,
      consent_terms: consentTerms,
      identity_clients: { example: 'Example' },
      identity_email_clients: ['example'],
    };
    expect(resolveRuntimeSiteConfig(document).consentTerms).toBeUndefined();
    const enabled = { ...document, features: { ...document.features, research_consent: true } };
    expect(resolveRuntimeSiteConfig(enabled).consentTerms).toEqual(consentTerms);
    expect(resolveRuntimeSiteConfig(enabled).identityClients).toEqual({ example: 'Example' });
    expect(resolveRuntimeSiteConfig(enabled).identityEmailClients).toEqual(['example']);
    for (const [surface, confirmations] of [
      ['signup', ['terms', 'study', 'publication']],
      ['sign_in', ['terms', 'study']],
      ['sign_in', ['terms', 'study', 'study']],
      ['sign_in', ['terms', 'study', 'undeclared']],
    ] as const) {
      const copy = consentTerms.en;
      const changed = { ...copy, [surface]: { ...copy[surface], confirmations } };
      expect(() =>
        resolveRuntimeSiteConfig({
          ...enabled,
          consent_terms: { en: changed },
        }),
      ).toThrow(SiteConfigLoadError);
    }
    const reordered = {
      ...consentTerms.en.sign_in,
      confirmations: ['terms', 'study', 'publication'],
    };
    expect(() =>
      resolveRuntimeSiteConfig({
        ...enabled,
        consent_terms: { ...consentTerms, 'zh-CN': { ...consentTerms.en, sign_in: reordered } },
      }),
    ).toThrow(SiteConfigLoadError);
    const item = consentTerms.en.items[0];
    for (const items of [[], [item, item], [{ ...item, id: 'terms' }]]) {
      expect(() =>
        resolveRuntimeSiteConfig({
          ...enabled,
          consent_terms: { en: { ...consentTerms.en, items } },
        }),
      ).toThrow(SiteConfigLoadError);
    }
    expect(() =>
      resolveRuntimeSiteConfig({
        ...enabled,
        consent_terms: { ...consentTerms, 'zh-CN': { ...consentTerms.en, items: [item] } },
      }),
    ).toThrow(SiteConfigLoadError);
  });

  it('reads research consent as opt-in: only an explicit true turns it on', () => {
    const withFeature = (research_consent: unknown) =>
      resolveRuntimeSiteConfig({
        ...runtimeDocument,
        features: { ...runtimeDocument.features, research_consent },
      }).features.researchConsent;
    expect(withFeature(true)).toBe(true);
    expect(withFeature(false)).toBe(false);
    expect(withFeature(null)).toBe(false);
    expect(resolveRuntimeSiteConfig(runtimeDocument).features.researchConsent).toBe(false);
  });

  it('keeps experiments available with an older gateway and respects the current gateway policy', () => {
    vi.stubEnv('HI_EXPERIMENTS_DEFAULT_ON', '1');
    try {
      expect(resolveRuntimeSiteConfig(runtimeDocument).features.experiments).toBe(true);
      for (const default_on of [false, true]) {
        const site = resolveRuntimeSiteConfig({
          ...runtimeDocument,
          experiments_policy: { default_on, enabled: false },
        });
        expect(site.features.experiments).toBe(false);
        expect(site.experimentsDefaultOn).toBe(default_on);
      }
    } finally {
      vi.unstubAllEnvs();
    }
    expect(
      resolveRuntimeSiteConfig({
        ...runtimeDocument,
        experiments_policy: { default_on: true, enabled: true },
      }).features.experiments,
    ).toBe(true);
  });

  it('reads experiments as opt-in: only an explicit true turns them on', () => {
    const withFeature = (experiments: unknown) =>
      resolveRuntimeSiteConfig({
        ...runtimeDocument,
        features: { ...runtimeDocument.features, experiments },
      }).features.experiments;
    expect(withFeature(true)).toBe(true);
    expect(withFeature(false)).toBe(false);
    expect(withFeature(null)).toBe(false);
    expect(resolveRuntimeSiteConfig(runtimeDocument).features.experiments).toBe(false);
    expect(buildTimeSiteConfig.features.experiments).toBe(false);
    expect(() => withFeature('true')).toThrow(SiteConfigLoadError);
    // Strict /site-config features parsing keeps rejecting unknown sibling flags.
    expect(() =>
      resolveRuntimeSiteConfig({
        ...runtimeDocument,
        features: { ...runtimeDocument.features, unknown_feature: true },
      }),
    ).toThrow(SiteConfigLoadError);
  });

  it('preserves build-time branding exactly when v1 branding is null', () => {
    const resolved = resolveRuntimeSiteConfig({ ...runtimeDocument, branding: null });

    expect(resolved.branding).toBe(buildTimeSiteConfig.branding);
    expect(resolved.distribution.id).toBe('example');
    expect(resolved.features.publicSignup).toBe(false);
  });

  it('keeps valid runtime branding when the distribution display name is empty', () => {
    const resolved = resolveRuntimeSiteConfig({
      ...runtimeDocument,
      distribution: { ...runtimeDocument.distribution, display_name: '' },
    });

    expect(resolved.branding.appName).toBe(buildTimeSiteConfig.branding.appName);
    expect(resolved.branding.appDescription).toBe('Runtime description');
    expect(resolved.branding.logoUrl).toBe('/site-assets/logo.svg');
    expect(resolved.branding.docsUrl).toBe('https://docs.example.test');
    expect(resolved.branding.team).toEqual(runtimeBranding.team);
  });

  it('rejects unsafe or malformed branding without silently replacing operator settings', () => {
    expect(() =>
      resolveRuntimeSiteConfig({
        ...runtimeDocument,
        branding: {
          ...runtimeBranding,
          assets: { ...runtimeBranding.assets, logo_url: 'javascript:alert(1)' },
        },
      }),
    ).toThrow(SiteConfigLoadError);

    // A key the console does not declare is refused, not dropped. This document
    // is served to every visitor, so an undeclared field is either a typo or
    // something that should not be public, and the gateway's own model forbids
    // both — a console that quietly ignored it would only ever hide a
    // deployment misconfiguration.
    expect(() =>
      resolveRuntimeSiteConfig({
        ...runtimeDocument,
        branding: { ...runtimeBranding, internal_service_url: 'http://private.service' },
      }),
    ).toThrow(SiteConfigLoadError);

    expect(() =>
      resolveRuntimeSiteConfig({
        ...runtimeDocument,
        branding: {
          ...runtimeBranding,
          sponsors: [
            {
              ...runtimeBranding.sponsors[0],
              class_name: 'absolute bg-[url(javascript:alert(1))]',
            },
          ],
        },
      }),
    ).toThrow(SiteConfigLoadError);

    for (const apiBase of [
      'https://api.example.test?tenant=example',
      'https://api.example.test?',
      'https://api.example.test#completion',
    ]) {
      expect(() =>
        resolveRuntimeSiteConfig({
          ...runtimeDocument,
          branding: {
            ...runtimeBranding,
            example: { ...runtimeBranding.example, api_base: apiBase },
          },
        }),
      ).toThrow(SiteConfigLoadError);
    }

    for (const [key, value] of [
      ['docs_url', 'https://docs.example.test?language=en'],
      ['docs_url', 'https://docs.example.test#'],
      ['github_url', 'https://github.com/example/runtime?tab=readme'],
      ['github_url', 'https://github.com/example/runtime#readme'],
    ] as const) {
      expect(() =>
        resolveRuntimeSiteConfig({
          ...runtimeDocument,
          branding: {
            ...runtimeBranding,
            links: { ...runtimeBranding.links, [key]: value },
          },
        }),
      ).toThrow(SiteConfigLoadError);
    }
  });

  it('resolves footer links, and none when an older gateway omits them', () => {
    const footer = [{ label: 'Runtime Program', url: 'https://program.example.test/' }];
    expect(
      resolveRuntimeSiteConfig({
        ...runtimeDocument,
        branding: { ...runtimeBranding, links: { ...runtimeBranding.links, footer } },
      }).branding.footerLinks,
    ).toEqual(footer);
    expect(resolveRuntimeSiteConfig(runtimeDocument).branding.footerLinks).toEqual([]);
  });

  it('resolves the translated data-policy notices, and none when the gateway omits them', () => {
    const translations = { 'zh-CN': '运行时数据政策。' };
    expect(
      resolveRuntimeSiteConfig({
        ...runtimeDocument,
        branding: { ...runtimeBranding, data_policy_notice_translations: translations },
      }).branding.dataPolicyNoticeTranslations,
    ).toEqual(translations);
    expect(resolveRuntimeSiteConfig(runtimeDocument).branding.dataPolicyNoticeTranslations).toEqual(
      {},
    );
  });

  it('rejects unusable footer links', () => {
    for (const footer of [
      [{ label: 'Runtime Program', url: 'http://program.example.test/' }],
      [{ label: '', url: 'https://program.example.test/' }],
      [{ label: 'Runtime Program', url: 'https://program.example.test/', target: '_self' }],
    ]) {
      expect(() =>
        resolveRuntimeSiteConfig({
          ...runtimeDocument,
          branding: { ...runtimeBranding, links: { ...runtimeBranding.links, footer } },
        }),
      ).toThrow(SiteConfigLoadError);
    }
  });

  it('rejects unusable nav links', () => {
    for (const nav of [
      [{ label: 'Runtime Project', url: 'javascript:alert(1)' }],
      [{ label: 'Runtime Project', url: 'http://project.example.test/' }],
      [{ label: 'Runtime Project', url: '' }],
      [{ label: '', url: 'https://project.example.test/' }],
      [{ label: 'Runtime Project', url: 'https://project.example.test/', target: '_self' }],
    ]) {
      expect(() =>
        resolveRuntimeSiteConfig({
          ...runtimeDocument,
          branding: { ...runtimeBranding, links: { ...runtimeBranding.links, nav } },
        }),
      ).toThrow(SiteConfigLoadError);
    }
  });

  it.each([
    {},
    { ...runtimeDocument, schema_version: 2 },
    { ...runtimeDocument, features: {} },
    { ...runtimeDocument, features: { routers: [], public_signup: 'false', rag: false } },
  ])('rejects malformed or unsupported-version documents: %j', (document) => {
    expect(() => resolveRuntimeSiteConfig(document)).toThrow(SiteConfigLoadError);
  });
});

describe('example quickstart base', () => {
  it('keeps a published runtime base and does not hide the example', () => {
    const resolved = resolveRuntimeSiteConfig(runtimeDocument);

    expect(resolved.branding.exampleApiBase).toBe('https://api.example.test');
    expect(resolved.branding.exampleHidden).toBe(false);
  });

  it('treats an explicitly empty runtime base as the hidden example', () => {
    const resolved = resolveRuntimeSiteConfig({
      ...runtimeDocument,
      branding: { ...runtimeBranding, example: { ...runtimeBranding.example, api_base: '' } },
    });

    expect(resolved.branding.exampleApiBase).toBe('');
    expect(resolved.branding.exampleHidden).toBe(true);
  });
});

// Every page's provider imports this module, so what it imports is downloaded by all.
it('loads no schema library with the browser half of the site configuration', async () => {
  vi.resetModules();
  const loaded = vi.fn();
  vi.doMock('zod', async (importOriginal) => {
    loaded();
    return importOriginal();
  });
  await import('@/components/providers/SiteConfigProvider');
  vi.doUnmock('zod');
  expect(loaded).not.toHaveBeenCalled();
});

describe('withDefaultAssets', () => {
  const defaults = { logoUrl: '/site-assets/logo.png', faviconUrl: '/site-assets/favicon.ico' };

  it('keeps stored URLs over the conventional files', () => {
    const resolved = resolveRuntimeSiteConfig(runtimeDocument);

    expect(withDefaultAssets(resolved, defaults)).toBe(resolved);
  });

  it('fills only the empty URL', () => {
    const resolved = resolveRuntimeSiteConfig({
      ...runtimeDocument,
      branding: { ...runtimeBranding, assets: { ...runtimeBranding.assets, logo_url: '' } },
    });

    const filled = withDefaultAssets(resolved, defaults);

    expect(filled.branding.logoUrl).toBe('/site-assets/logo.png');
    expect(filled.branding.faviconUrl).toBe('https://assets.example.test/favicon.ico');
    expect(resolved.branding.logoUrl).toBe('');
  });

  it('changes nothing without a conventional file', () => {
    expect(withDefaultAssets(buildTimeSiteConfig, { logoUrl: '', faviconUrl: '' })).toBe(
      buildTimeSiteConfig,
    );
  });
});
