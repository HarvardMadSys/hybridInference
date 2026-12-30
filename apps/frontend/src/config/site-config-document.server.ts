// The /site-config document as the gateway sends it: its schema, and the
// RuntimeSiteConfig it resolves to. Only the server-side loader imports this
// module: the provider on every page imports './site-config', and zod must not
// reach the browser with it.

import { z } from 'zod';
import { branding as buildTimeBranding, type Branding } from './branding';
import reportManifest from '@/report-ui/active/manifest.json';
import { buildTimeSiteConfig, type RuntimeSiteConfig } from './site-config';
import { SiteConfigLoadError } from './site-config-error';

function hasProtocol(value: string, protocols: readonly string[]): boolean {
  if (/\s/.test(value) || value.includes('\\')) return false;
  const absolute = /^([A-Za-z][A-Za-z0-9+.-]*):\/\//.exec(value);
  if (!absolute) return false;
  try {
    const parsed = new URL(value);
    return Boolean(parsed.host) && protocols.includes(parsed.protocol);
  } catch {
    return false;
  }
}

const publicLinkSchema = z
  .string()
  .refine((value) => value === '' || hasProtocol(value, ['https:']), 'must be empty or HTTPS');

const publicBaseLinkSchema = z.string().refine((value) => {
  if (value === '') return true;
  if (!hasProtocol(value, ['https:'])) return false;
  return !value.includes('?') && !value.includes('#');
}, 'must be empty or HTTPS without a query or fragment');

const apiBaseSchema = z.string().refine((value) => {
  if (value === '') return true;
  if (!hasProtocol(value, ['http:', 'https:'])) return false;
  return !value.includes('?') && !value.includes('#');
}, 'must be empty or HTTP(S) without a query or fragment');

const assetUrlSchema = z.string().refine((value) => {
  if (value === '') return true;
  if (value.startsWith('/site-assets/') && !value.includes('\\')) return true;
  return hasProtocol(value, ['https:']);
}, 'must be empty, a /site-assets path, or HTTPS');

// A listed nav link must have somewhere to go, so unlike the named links an
// empty url is rejected rather than read as "hidden".
const navLinkSchema = z
  .object({
    label: z.string().trim().min(1),
    url: z.string().refine((value) => hasProtocol(value, ['https:']), 'must be HTTPS'),
  })
  .strict();

// Runtime Tailwind classes must come from the finite set safelisted in
// tailwind.config.ts. Accepting arbitrary deployment strings would render
// classes the neutral build never compiled and widen the public contract.
const sponsorClassNameSchema = z
  .string()
  .regex(/^(?:h-(?:8|10|12|14|16))(?: sm:h-(?:8|10|12|14|16))?$/);

const teamMemberSchema = z
  .object({
    name: z.string().trim().min(1),
    affiliations: z.array(z.string().trim().min(1)),
    badge: z.string().trim().min(1).optional(),
    image: assetUrlSchema.optional(),
    website: publicLinkSchema.optional(),
  })
  .strict();

const sponsorSchema = z
  .object({
    name: z.string().trim().min(1),
    alt: z.string().trim().min(1),
    src: assetUrlSchema,
    class_name: sponsorClassNameSchema,
    width: z.number().int().positive(),
    height: z.number().int().positive(),
  })
  .strict();

const runtimeBrandingSchema = z
  .object({
    app_description: z.string(),
    site_host: z.string().trim().min(1),
    organization: z
      .object({
        name: z.string(),
        url: publicLinkSchema,
        tagline: z.string(),
      })
      .strict(),
    links: z
      .object({
        docs_url: publicBaseLinkSchema,
        status_url: publicLinkSchema,
        github_url: publicBaseLinkSchema,
        nav: z.array(navLinkSchema),
        // The gateway always sends footer; the default keeps a console built
        // with this field working against a gateway released before it.
        footer: z.array(navLinkSchema).default([]),
      })
      .strict(),
    example: z
      .object({
        api_base: apiBaseSchema,
        api_key_env_var: z.string().regex(/^[A-Za-z_][A-Za-z0-9_]*$/),
        model: z.string().trim().min(1),
      })
      .strict(),
    analytics: z
      .object({
        statcounter_project_id: z.string().regex(/^\d*$/),
        statcounter_security_key: z.string().regex(/^[A-Za-z0-9._-]*$/),
      })
      .strict(),
    signup: z
      .object({
        turnstile_site_key: z.string().regex(/^[A-Za-z0-9._-]*$/),
        fast_track_domain: z.string(),
        fast_track_org: z.string(),
      })
      .strict(),
    storage_key_prefix: z.string().regex(/^[A-Za-z0-9._:-]+$/),
    data_policy_notice: z.string(),
    // The gateway leaves this out when the operator gave no translation, and a
    // gateway released before the field never sends it.
    data_policy_notice_translations: z.record(z.string(), z.string()).default({}),
    assets: z
      .object({
        logo_url: assetUrlSchema,
        favicon_url: assetUrlSchema,
      })
      .strict(),
    team: z.array(teamMemberSchema),
    sponsors: z.array(sponsorSchema),
  })
  // Strict, like the gateway's own branding model: this object is handed around
  // the application and rendered, so a key nobody declared is a mistake worth
  // reporting. It is also the same rule on both sides of the wire — the
  // gateway refuses such a document before it is ever served, so a console that
  // quietly dropped the key would only ever hide a deployment misconfiguration.
  .strict();

const distributionSchema = z
  .object({
    id: z.string().trim(),
    display_name: z.string().trim(),
    release: z.string(),
  })
  .strict();

const siteSchema = z
  .object({
    public_base_url: z.string(),
    support_email: z.string(),
  })
  .strict();

const featuresSchema = z
  .object({
    routers: z.array(z.string()),
    public_signup: z.boolean().nullable(),
    phone_auth: z.boolean().optional().default(false),
    rag: z.boolean().nullable(),
    // The gateway only sends this key when the deployment enables public
    // stats, so a document without it means "off".
    public_stats: z.boolean().nullable().optional(),
    // Likewise for the public OpenInfra page (/openinfra).
    openinfra: z.boolean().nullable().optional(),
    // Likewise for the docs assistant without an account (`rag_public`).
    rag_public: z.boolean().nullable().optional(),
    // Likewise for research consent at sign-up (`signup_research_consent`).
    research_consent: z.boolean().nullable().optional(),
    // The other way round: organizations are on, and the gateway sends this
    // key only when the deployment turns them off.
    organizations: z.boolean().nullable().optional(),
    // Opt-in again: the gateway sends this key only when the deployment turns
    // experiments on (`features.experiments`).
    experiments: z.boolean().nullable().optional(),
  })
  .strict();

// First-run setup and configuration health. Top-level siblings of `features`
// rather than members of it: `features` is strict, so a key added there would
// make an older console refuse the whole document, while unknown top-level keys
// pass through. The inner objects are not strict, so a later field (a count,
// say) does not take this console down either.
const accountingSchema = z.object({
  currency: z.enum(['USD', 'CNY']),
  usd_to_currency_rate: z.string().optional(),
});

const setupStateSchema = z.object({ required: z.boolean() });
const configurationStateSchema = z.object({ incomplete: z.boolean() });
const phoneAuthPolicySchema = z.object({
  default_country_code: z.string().regex(/^(?:[1-9][0-9]{0,2})?$/),
});
// Single sign-on. The gateway sends the block only while a provider is
// enabled, and it names none of them: which organizations sign in here is not
// public. A top-level sibling of `features` for the reason given above.
const ssoStateSchema = z.object({ enabled: z.boolean() });

// Deployment-owned terms are structured text, never HTML or executable UI.
const text = z.string().trim().min(1);
const confirmation = z.object({
  id: text,
  title: text,
  body: z
    .array(z.union([text, z.array(text).min(1), z.object({ contact: text, fallback: text })]))
    .min(1),
  label: text,
});
const consentScreen = z.object({
  kicker: text,
  title: text,
  intro: text,
  confirmations: z.array(text).min(1),
  submit: text,
});
const consentCopy = z.object({
  header: text,
  overview: text,
  data_use: z.array(text).min(1),
  signup: consentScreen,
  sign_in: consentScreen.extend({ decline: text }),
  notice: text,
  items: z.array(confirmation).min(1),
});
export type ConsentCopy = z.infer<typeof consentCopy>;
const consentTerms = z
  .object({ en: consentCopy, 'zh-CN': consentCopy.optional() })
  .refine((terms) => {
    const ids = terms.en.items.map((item) => item.id);
    const all = new Set(['age', 'terms', ...ids]);
    if (all.size !== ids.length + 2) return false;
    const translation = terms['zh-CN'];
    if (
      translation &&
      (translation.items.length !== ids.length ||
        translation.items.some((item, index) => item.id !== ids[index]))
    )
      return false;
    return (['signup', 'sign_in'] as const).every((surface) => {
      const order = terms.en[surface].confirmations;
      const required =
        surface === 'sign_in' && !order.includes('age') ? ['terms', ...ids] : [...all];
      if (order.length !== required.length || required.some((id) => !order.includes(id)))
        return false;
      const translated = translation?.[surface].confirmations;
      return (
        !translated ||
        (translated.length === order.length && translated.every((id, index) => id === order[index]))
      );
    });
  });

const versionedSiteConfigDocumentSchema = z
  .object({
    schema_version: z.literal(1),
    distribution: distributionSchema,
    site: siteSchema,
    features: featuresSchema,
    experiments_policy: z.object({ default_on: z.boolean(), enabled: z.boolean() }).optional(),
    // Parse branding independently: a deployment without a branding document
    // sends null and keeps the build-time branding.
    branding: z.unknown().nullable(),
    setup: setupStateSchema,
    // Gateways predating the opt-out serve join codes and omit this key.
    join_codes_enabled: z.boolean().default(true),
    configuration: configurationStateSchema,
    // Public number-input policy; transport credentials remain server-only.
    phone_auth_policy: phoneAuthPolicySchema.nullish(),
    sso: ssoStateSchema.nullish(),
    accounting: accountingSchema,
    consent_terms: consentTerms.optional(),
    report_panels: z
      .object({
        usage_insights: text.optional(),
        user_portraits: text.optional(),
        automation_score: text.optional(),
        duplicate_accounts: text.optional(),
        content_export: text.optional(),
        research_export: text.optional(),
      })
      .optional()
      .catch(undefined),
    identity_clients: z.record(z.string(), text).optional(),
    identity_email_clients: z.array(text).optional(),
  })
  // Unknown *top-level* keys are ignored rather than refused, and the asymmetry
  // with the branding object below is deliberate. This envelope is what a
  // gateway serves, and a gateway one version ahead of the console is a normal
  // state during a rollout — refusing would take the deployment's identity and
  // feature gates down over a key this console does not read.
  .passthrough();

const siteConfigDocumentSchema = versionedSiteConfigDocumentSchema;

function resolveBranding(input: unknown, displayName: string, supportEmail: string): Branding {
  if (input === null) return buildTimeBranding;

  const parsed = runtimeBrandingSchema.safeParse(input);
  if (!parsed.success) {
    throw new SiteConfigLoadError('Runtime site configuration contains invalid branding.');
  }

  const document = parsed.data;
  const githubUrl = document.links.github_url.replace(/\/+$/, '');
  return {
    appName: displayName || buildTimeBranding.appName,
    appDescription: document.app_description,
    siteHost: document.site_host,
    orgName: document.organization.name,
    orgUrl: document.organization.url,
    orgTagline: document.organization.tagline,
    docsUrl: document.links.docs_url,
    statusUrl: document.links.status_url,
    githubUrl,
    navLinks: document.links.nav,
    footerLinks: document.links.footer,
    commitUrlBase: githubUrl ? `${githubUrl}/commit` : '',
    contactEmail: supportEmail.trim(),
    exampleApiBase: document.example.api_base.replace(/\/+$/, ''),
    // An explicitly empty api_base is the documented hidden example.
    exampleHidden: document.example.api_base === '',
    exampleApiKeyEnvVar: document.example.api_key_env_var,
    exampleModel: document.example.model,
    statcounterProjectId: document.analytics.statcounter_project_id,
    statcounterSecurityKey: document.analytics.statcounter_security_key,
    turnstileSiteKey: document.signup.turnstile_site_key,
    fastTrackDomain: document.signup.fast_track_domain,
    fastTrackOrg: document.signup.fast_track_org,
    dataPolicyNotice: document.data_policy_notice,
    dataPolicyNoticeTranslations: document.data_policy_notice_translations,
    storageKeyPrefix: document.storage_key_prefix,
    logoUrl: document.assets.logo_url,
    faviconUrl: document.assets.favicon_url,
    team: document.team,
    sponsors: document.sponsors.map((sponsor) => ({
      name: sponsor.name,
      alt: sponsor.alt,
      src: sponsor.src,
      className: sponsor.class_name,
      width: sponsor.width,
      height: sponsor.height,
    })),
  };
}

export function resolveRuntimeSiteConfig(input: unknown): RuntimeSiteConfig {
  const parsed = siteConfigDocumentSchema.safeParse(input);
  if (!parsed.success) {
    throw new SiteConfigLoadError(
      'Runtime site configuration is invalid or uses an unsupported schema.',
    );
  }

  const document = parsed.data;
  // During a rollback the new console can temporarily talk to an old gateway.
  // Once a gateway reports a policy, it wins over the console's environment.
  const experimentsDefaultOn =
    document.experiments_policy?.default_on ?? process.env.HI_EXPERIMENTS_DEFAULT_ON === '1';
  const branding = resolveBranding(
    document.branding,
    document.distribution.display_name,
    document.site.support_email,
  );
  const phoneAuthPolicy: RuntimeSiteConfig['phoneAuthPolicy'] = document.phone_auth_policy
    ? { defaultCountryCode: document.phone_auth_policy.default_country_code }
    : undefined;

  return {
    branding,
    experimentsDefaultOn,
    accounting: document.accounting,
    ...(document.features.research_consent && document.consent_terms
      ? { consentTerms: document.consent_terms }
      : {}),
    ...(document.report_panels ? { reportPanels: document.report_panels } : {}),
    ...(document.identity_clients ? { identityClients: document.identity_clients } : {}),
    ...(document.identity_email_clients
      ? { identityEmailClients: document.identity_email_clients }
      : {}),
    agentsUrl: '',
    openinfraUrl: '',
    distribution: {
      id: document.distribution.id,
      release: document.distribution.release,
    },
    features: {
      publicSignup: document.features.public_signup ?? buildTimeSiteConfig.features.publicSignup,
      phoneAuth: document.features.phone_auth,
      rag: document.features.rag ?? buildTimeSiteConfig.features.rag,
      // Opt-in only: visitors' questions are billed to the deployment.
      ragPublic: document.features.rag_public === true,
      // Only the server-side loader may enable the entry point, from an
      // explicit public URL or a configured local proxy.
      agents: false,
      // Opt-in only: publishing usage stats needs an explicit true.
      publicStats: reportManifest.publicStats && document.features.public_stats === true,
      // Opt-in only, the same way: publishing server metrics needs an explicit true.
      openinfra: document.features.openinfra === true,
      // Opt-out: only an explicit false turns organizations off.
      organizations: document.features.organizations !== false,
      // Opt-in: research terms need an explicit true.
      researchConsent: document.features.research_consent === true,
      // A previous gateway cannot advertise the new deployment policy.
      experiments:
        document.experiments_policy?.enabled ??
        document.features.experiments ??
        experimentsDefaultOn,
    },
    setup: { required: document.setup.required },
    joinCodesEnabled: document.join_codes_enabled,
    configuration: { incomplete: document.configuration.incomplete },
    ...(phoneAuthPolicy ? { phoneAuthPolicy } : {}),
    sso: { enabled: document.sso?.enabled === true },
  };
}
