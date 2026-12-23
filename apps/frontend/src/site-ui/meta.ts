import type { Metadata } from 'next';

import { loadRuntimeSiteConfig } from '@/config/site-config.server';
import { pageTitle } from '@/config/site-metadata';
import { localeForTag, SOURCE_LOCALE } from '@/lib/i18n/locales';
import { catalogFor, requestTranslator } from '@/lib/i18n/request.server';
import { catalogTranslator, type Translate } from '@/lib/i18n/translate';
import { fill } from '@/lib/utils/interpolate';
import { META_MESSAGE_KEYS, type MetaMessageKey, type MetaMessages } from '@/site-ui/contract';
import { locale as moduleLocale, metaMessages } from '@site-ui/server';

/**
 * Titles and descriptions of the public routes, in the compiled-in module's
 * wording when it has some.
 *
 * Server-side, because metadata is: `generateMetadata` runs in a server
 * component, which reads no client dictionary, so the wording comes from the
 * module's server entry through the generated bridge. Only the public routes
 * read it — the console's pages have the console's own titles
 * (`@/config/site-metadata.server`) whatever the module's dictionary holds.
 */

/** A public route with a title of its own, named as its keys are. */
export type MetaPage = 'home' | 'login' | 'signup' | 'forgot' | 'reset' | 'verify' | 'terms';

const DECLARED_META_KEYS: ReadonlySet<string> = new Set(META_MESSAGE_KEYS);

/**
 * The module's page wording, cut down to the keys `META_MESSAGE_KEYS` declares
 * and to string values — as `module.tsx` does for the client dictionary, and
 * for the same reason: a dictionary with one declared key type-checks with any
 * others beside it. No prototype, so a key named like an `Object` method finds
 * nothing.
 */
export function declaredMetaMessages(messages: unknown): MetaMessages {
  const declared: MetaMessages = Object.create(null);
  if (typeof messages !== 'object' || messages === null) return declared;
  for (const [key, value] of Object.entries(messages)) {
    if (DECLARED_META_KEYS.has(key) && typeof value === 'string') {
      declared[key as MetaMessageKey] = value;
    }
  }
  return declared;
}

const MODULE_WORDING = declaredMetaMessages(metaMessages);

/**
 * The console's own wording, where it has any. The home page has none: it uses
 * the site's title and description, which the root layout sets, as every page
 * without a description here does for that.
 */
function consoleWording(page: MetaPage, t: Translate): { title?: string; description?: string } {
  switch (page) {
    case 'login':
      return { title: t('auth.login.title', 'Log In') };
    case 'signup':
      return { title: t('auth.signup.title', 'Sign Up') };
    case 'forgot':
      return { title: t('auth.forgot.title', 'Forgot Password') };
    case 'reset':
      return { title: t('auth.reset.title', 'Reset Password') };
    case 'verify':
      return { title: t('meta.verify.title', 'Verify Email') };
    case 'terms':
      return { title: 'Terms of Service', description: 'Terms of Service for {app_name}.' };
    case 'home':
      return {};
  }
}

/**
 * The console's translator for a public page: the module's language when it has
 * a fixed one, as the pages it renders are in that, else the reader's. A
 * language the console has no catalog for gets English, as the page's own text
 * does where the module does not word it.
 */
async function publicPageTranslator(): Promise<Translate> {
  if (!moduleLocale) return requestTranslator();
  return catalogTranslator(catalogFor(localeForTag(moduleLocale) ?? SOURCE_LOCALE));
}

/**
 * A public page's `generateMetadata`.
 *
 * A page the module does not word — and every page, on a build without a
 * module — has the console's wording. What neither words is left out, and stays
 * the site's title or description from the root layout.
 */
export async function publicPageMetadata(page: MetaPage): Promise<Metadata> {
  const [siteConfig, t] = await Promise.all([loadRuntimeSiteConfig(), publicPageTranslator()]);
  const own = consoleWording(page, t);
  const values = { app_name: siteConfig.branding.appName };
  const title = MODULE_WORDING[`meta.${page}.title`] ?? own.title;
  const description = MODULE_WORDING[`meta.${page}.description`] ?? own.description;

  const metadata: Metadata = {};
  if (title !== undefined) {
    // The home page's title is the whole title, as the site's name alone is.
    const text = fill(title, values);
    metadata.title = page === 'home' ? text : pageTitle(siteConfig, text);
  }
  if (description !== undefined) metadata.description = fill(description, values);
  return metadata;
}
