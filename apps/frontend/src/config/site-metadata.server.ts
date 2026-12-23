import type { Metadata } from 'next';

import { loadRuntimeSiteConfig } from '@/config/site-config.server';
import { pageTitle } from '@/config/site-metadata';
import { requestTranslator } from '@/lib/i18n/request.server';
import type { Translate } from '@/lib/i18n/translate';

/**
 * Tab titles of the signed-in console: the page's own name, any area it is in,
 * then the site's name.
 *
 * Each function makes a route's `generateMetadata`. A client component cannot
 * export one, so a page that is one gets it from a `layout.tsx` beside it.
 */

/** A page's name in the reader's language: `(t) => t('slot', 'English')`. */
type PageName = (t: Translate) => string;

/** A page of the user console: "Requests | <site name>". */
export function consoleTitle(name: PageName): () => Promise<Metadata> {
  return async () => {
    const [siteConfig, t] = await Promise.all([loadRuntimeSiteConfig(), requestTranslator()]);
    return { title: pageTitle(siteConfig, name(t)) };
  };
}

/** A page of the organization console: "Members | Organization | <site name>". */
export function organizationTitle(name: PageName): () => Promise<Metadata> {
  return consoleTitle((t) => `${name(t)} | ${t('console.nav.organization_group', 'Organization')}`);
}

/**
 * A page of the admin area, innermost name first: "Models | Routing | Admin |
 * <site name>". "Admin" sets it apart from the user console's page of the same
 * name. In English, as the area is in every language.
 */
export function adminTitle(...names: string[]): () => Promise<Metadata> {
  return consoleTitle(() => [...names, 'Admin'].join(' | '));
}
