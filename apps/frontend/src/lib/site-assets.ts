import { realpath, stat } from 'node:fs/promises';
import path from 'node:path';

/**
 * What `/site-assets/*` serves, shared by the route and by the branding
 * fallback below, so a URL the fallback picks is always one the route serves.
 */

export const SITE_ASSET_PREFIX = '/site-assets';
export const MAX_SITE_ASSET_BYTES = 20 * 1024 * 1024;

// This public route is intentionally limited to the branding image formats it
// needs. SITE_ASSETS_DIR must be a dedicated public-assets directory, but the
// allowlist also prevents a misplaced config, key, or HTML file being served.
export const SITE_ASSET_MIME_TYPES: Readonly<Record<string, string>> = {
  '.avif': 'image/avif',
  '.gif': 'image/gif',
  '.ico': 'image/x-icon',
  '.jpeg': 'image/jpeg',
  '.jpg': 'image/jpeg',
  '.png': 'image/png',
  '.svg': 'image/svg+xml',
  '.webp': 'image/webp',
};

export type SiteAssetFile = {
  path: string;
  size: number;
  mtime: Date;
  mtimeMs: number;
  contentType: string;
};

/** The MIME type `/site-assets` serves a file name as, or undefined when it serves none. */
export function siteAssetContentType(fileName: string): string | undefined {
  return SITE_ASSET_MIME_TYPES[path.extname(fileName).toLowerCase()];
}

/**
 * The deployment's own assets directory: `SITE_ASSETS_DIR` when it is an
 * absolute path, otherwise null. Read per call so a test or a restart that
 * changes it takes effect.
 */
export function deploymentAssetsDir(): string | null {
  const configured = process.env.SITE_ASSETS_DIR?.trim();
  return configured && path.isAbsolute(configured) ? configured : null;
}

function containedBy(root: string, candidate: string): boolean {
  const relative = path.relative(root, candidate);
  return (
    relative === '' ||
    (!relative.startsWith(`..${path.sep}`) && relative !== '..' && !path.isAbsolute(relative))
  );
}

/**
 * The file `/site-assets/<relativePath>` serves from `root`, or null.
 *
 * `relativePath` must already be a validated, slash-separated path whose
 * extension maps to `contentType`. The file counts only if its real path stays
 * inside the real root, its real extension still maps to `contentType` (a
 * symlink inside the directory could otherwise point at a file whose type the
 * URL does not claim), and it is a regular file of at most
 * `MAX_SITE_ASSET_BYTES`. A missing or unreadable root or file is null, never
 * an error.
 */
export async function siteAssetUnder(
  root: string,
  relativePath: string,
  contentType: string,
): Promise<SiteAssetFile | null> {
  try {
    const realRoot = await realpath(root);
    const candidate = await realpath(path.resolve(realRoot, relativePath));
    if (!containedBy(realRoot, candidate)) return null;
    if (siteAssetContentType(candidate) !== contentType) return null;

    const info = await stat(candidate);
    if (!info.isFile() || info.size > MAX_SITE_ASSET_BYTES) return null;
    return {
      path: candidate,
      size: info.size,
      mtime: info.mtime,
      mtimeMs: info.mtimeMs,
      contentType,
    };
  } catch {
    return null;
  }
}

/** Files a deployment's logo falls back to, in order, when `logo_url` is empty. */
export const DEFAULT_LOGO_FILES = ['logo.svg', 'logo.png', 'logo.webp'] as const;

/** Files a deployment's favicon falls back to, in order, when `favicon_url` is empty. */
export const DEFAULT_FAVICON_FILES = ['favicon.svg', 'favicon.ico', 'favicon.png'] as const;

export type DefaultBrandingAssets = { logoUrl: string; faviconUrl: string };

async function firstServed(root: string, fileNames: readonly string[]): Promise<string> {
  for (const fileName of fileNames) {
    const contentType = siteAssetContentType(fileName);
    if (contentType && (await siteAssetUnder(root, fileName, contentType))) {
      return `${SITE_ASSET_PREFIX}/${fileName}`;
    }
  }
  return '';
}

/**
 * The logo and favicon URLs a deployment gets by convention: the first of
 * `DEFAULT_LOGO_FILES` and of `DEFAULT_FAVICON_FILES` that `/site-assets`
 * serves from `SITE_ASSETS_DIR`, or '' for none.
 *
 * Only the deployment's own directory counts, not the image's packaged
 * UI-module assets: a deployment that mounts nothing keeps the neutral
 * console's text-only header and browser-default icon.
 */
export async function deploymentDefaultAssets(): Promise<DefaultBrandingAssets> {
  const root = deploymentAssetsDir();
  if (!root) return { logoUrl: '', faviconUrl: '' };
  const [logoUrl, faviconUrl] = await Promise.all([
    firstServed(root, DEFAULT_LOGO_FILES),
    firstServed(root, DEFAULT_FAVICON_FILES),
  ]);
  return { logoUrl, faviconUrl };
}
