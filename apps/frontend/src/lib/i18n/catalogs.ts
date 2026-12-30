import type { Locale } from './locales';
import type { Catalog } from './translate';

/**
 * Each language's catalog as a hashed static file: the browser keeps it for the
 * release, where a copy inside every document would be sent again with each.
 */
const FILES: Readonly<Partial<Record<Locale, string>>> = {
  'zh-CN': new URL('./messages/zh-CN.json', import.meta.url).href,
};

const loaded = new Map<Locale, Catalog>();
const loading = new Map<Locale, Promise<unknown>>();

/** The address of a language's catalog, for the page to preload; `undefined` for English. */
export function catalogFile(locale: Locale): string | undefined {
  return FILES[locale];
}

async function load(file: string): Promise<Catalog> {
  // The server renders from the copy it was built with.
  if (typeof window === 'undefined') {
    return (await import('./messages/zh-CN.json')).default as Catalog;
  }
  const response = await fetch(file);
  if (!response.ok) throw new Error(`HTTP ${response.status}`);
  return (await response.json()) as Catalog;
}

/**
 * A language's catalog, `undefined` for English. Suspends the render until it
 * is there; one that cannot be loaded leaves the page in English.
 */
export function readCatalog(locale: Locale): Catalog | undefined {
  const file = FILES[locale];
  if (!file) return undefined;
  const catalog = loaded.get(locale);
  if (catalog) return catalog;
  let pending = loading.get(locale);
  if (!pending) {
    pending = load(file).then(
      (read) => loaded.set(locale, read),
      () => loaded.set(locale, {}),
    );
    loading.set(locale, pending);
  }
  throw pending;
}
