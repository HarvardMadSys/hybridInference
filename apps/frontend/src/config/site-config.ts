import { z } from 'zod';
import { branding as buildTimeBranding, sponsorClassNameSchema, type Branding } from './branding';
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
    // Likewise for research consent at sign-up (`signup_research_consent`).
    research_consent: z.boolean().nullable().optional(),
    // The other way round: organizations are on, and the gateway sends this
    // key only when the deployment turns them off.
    organizations: z.boolean().nullable().optional(),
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

const versionedSiteConfigDocumentSchema = z
  .object({
    schema_version: z.literal(1),
    distribution: distributionSchema,
    site: siteSchema,
    features: featuresSchema,
    // Parse branding independently: a deployment without a branding document
    // sends null and keeps the build-time branding.
    branding: z.unknown().nullable(),
    setup: setupStateSchema,
    configuration: configurationStateSchema,
    // Public number-input policy; transport credentials remain server-only.
    phone_auth_policy: phoneAuthPolicySchema.nullish(),
    sso: ssoStateSchema.nullish(),
    accounting: accountingSchema,
  })
  // Unknown *top-level* keys are ignored rather than refused, and the asymmetry
  // with the branding object below is deliberate. This envelope is what a
  // gateway serves, and a gateway one version ahead of the console is a normal
  // state during a rollout — refusing would take the deployment's identity and
  // feature gates down over a key this console does not read.
  .passthrough();

const siteConfigDocumentSchema = versionedSiteConfigDocumentSchema;

export interface RuntimeSiteConfig {
  accounting?: { currency: 'USD' | 'CNY'; usd_to_currency_rate?: string };
  branding: Branding;
  agentsUrl: string;
  /**
   * Another deployment's OpenInfra page, when this one links there instead of
   * publishing its own (a staging site pointing at production's fleet). Empty
   * means the local `/openinfra`. Only the server-side loader sets it.
   */
  openinfraUrl: string;
  distribution: {
    id: string;
    release: string;
  };
  features: {
    publicSignup: boolean;
    phoneAuth: boolean;
    rag: boolean;
    agents: boolean;
    publicStats: boolean;
    /** The public OpenInfra page: live metrics of the deployment's own servers. */
    openinfra: boolean;
    /**
     * Organizations: Admin's Organizations tab and the organization console.
     * On unless the deployment turns them off.
     */
    organizations: boolean;
    /**
     * The deployment asks new users to consent to research use of their
     * requests (`signup_research_consent`): the research version of the
     * console's terms and its four sign-up confirmations. Off: neutral terms
     * and two confirmations.
     */
    researchConsent: boolean;
  };
  /** First-run setup: while required, every route but `/setup` redirects there. */
  setup: {
    required: boolean;
  };
  /** A required setting has no value. No setting names are published. */
  configuration: {
    incomplete: boolean;
  };
  /** Absent while phone sign-in is off: the gateway publishes no policy then. */
  phoneAuthPolicy?: {
    defaultCountryCode: string;
  };
  /**
   * Single sign-on through an organization's identity provider. Off unless the
   * gateway says otherwise: it sends the block only while a provider is enabled.
   */
  sso: {
    enabled: boolean;
  };
}

export const buildTimeSiteConfig: RuntimeSiteConfig = {
  branding: buildTimeBranding,
  accounting: { currency: 'USD' },
  agentsUrl: '',
  openinfraUrl: '',
  distribution: { id: 'legacy', release: '' },
  features: {
    publicSignup: true,
    phoneAuth: false,
    rag: true,
    agents: false,
    publicStats: false,
    openinfra: false,
    organizations: true,
    researchConsent: false,
  },
  setup: { required: false },
  configuration: { incomplete: false },
  sso: { enabled: false },
};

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
    accounting: document.accounting,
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
      // Only the server-side loader may enable the entry point, from an
      // explicit public URL or a configured local proxy.
      agents: false,
      // Opt-in only: publishing usage stats needs an explicit true.
      publicStats: document.features.public_stats === true,
      // Opt-in only, the same way: publishing server metrics needs an explicit true.
      openinfra: document.features.openinfra === true,
      // Opt-out: only an explicit false turns organizations off.
      organizations: document.features.organizations !== false,
      // Opt-in: research terms need an explicit true.
      researchConsent: document.features.research_consent === true,
    },
    setup: { required: document.setup.required },
    configuration: { incomplete: document.configuration.incomplete },
    ...(phoneAuthPolicy ? { phoneAuthPolicy } : {}),
    sso: { enabled: document.sso?.enabled === true },
  };
}

export function withAgentsUrl(siteConfig: RuntimeSiteConfig, agentsUrl: string): RuntimeSiteConfig {
  return {
    ...siteConfig,
    agentsUrl,
    features: { ...siteConfig.features, agents: Boolean(agentsUrl) },
  };
}

/**
 * Fill an empty logo or favicon URL with the deployment's conventional file
 * (see `deploymentDefaultAssets` in `@/lib/site-assets`). A stored URL always
 * wins; an empty default changes nothing.
 */
export function withDefaultAssets(
  siteConfig: RuntimeSiteConfig,
  defaults: { logoUrl: string; faviconUrl: string },
): RuntimeSiteConfig {
  const logoUrl = siteConfig.branding.logoUrl || defaults.logoUrl;
  const faviconUrl = siteConfig.branding.faviconUrl || defaults.faviconUrl;
  if (logoUrl === siteConfig.branding.logoUrl && faviconUrl === siteConfig.branding.faviconUrl) {
    return siteConfig;
  }
  return { ...siteConfig, branding: { ...siteConfig.branding, logoUrl, faviconUrl } };
}

/**
 * Link OpenInfra to another deployment's page. A non-empty URL turns the header
 * and footer links on and sends `/openinfra` there, whatever this deployment's
 * own `features.openinfra` says.
 */
export function withOpenInfraUrl(
  siteConfig: RuntimeSiteConfig,
  openinfraUrl: string,
): RuntimeSiteConfig {
  if (!openinfraUrl) return siteConfig;
  return {
    ...siteConfig,
    openinfraUrl,
    features: { ...siteConfig.features, openinfra: true },
  };
}
