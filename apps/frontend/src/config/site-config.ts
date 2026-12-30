import { branding as buildTimeBranding, type Branding } from './branding';

import type { ConsentCopy } from './site-config-document.server';

export interface RuntimeSiteConfig {
  /** The default used when the administrator leaves the site key unset. */
  experimentsDefaultOn?: boolean;
  consentTerms?: { en: ConsentCopy; 'zh-CN'?: ConsentCopy };
  reportPanels?: Partial<
    Record<
      | 'usage_insights'
      | 'user_portraits'
      | 'automation_score'
      | 'duplicate_accounts'
      | 'content_export'
      | 'research_export',
      string
    >
  >;
  identityClients?: Readonly<Record<string, string>>;
  /** The identity clients whose tokens carry the account's verified email. */
  identityEmailClients?: readonly string[];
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
    /** Visitors who are not signed in may use the docs assistant too. */
    ragPublic: boolean;
    agents: boolean;
    publicStats: boolean;
    /** The public OpenInfra page: live metrics of the deployment's own servers. */
    openinfra: boolean;
    /**
     * Organizations: Admin's Organizations tab and the organization console.
     * On unless the deployment turns them off.
     */
    organizations: boolean;
    /** The deployment requires additional confirmations before registration. */
    researchConsent: boolean;
    /**
     * Experiments: Admin's Experiments tab, the research experiment API and
     * request shadow sampling. Off unless the deployment turns them on.
     */
    experiments: boolean;
  };
  /** First-run setup: while required, every route but `/setup` redirects there. */
  setup: {
    required: boolean;
  };
  /** Join codes are available unless the gateway opts out, independently of public signup. */
  joinCodesEnabled: boolean;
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
    ragPublic: false,
    agents: false,
    publicStats: false,
    openinfra: false,
    organizations: true,
    researchConsent: false,
    experiments: false,
  },
  setup: { required: false },
  joinCodesEnabled: true,
  configuration: { incomplete: false },
  sso: { enabled: false },
};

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
