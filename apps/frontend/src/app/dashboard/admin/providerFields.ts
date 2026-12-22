/**
 * The provider fields that Add provider and Connect GPU server both ask for,
 * checked the way the gateway checks them.
 */

/**
 * What the gateway accepts as a provider slug (`PROVIDER_SLUG_RE` in
 * `provider_definitions.py`), as an HTML `pattern`. Browsers compile `pattern`
 * with the `v` flag, where a bare `-` in a character class is invalid and
 * drops the whole check, so it is escaped.
 */
export const PROVIDER_SLUG_PATTERN = '[a-z0-9][a-z0-9_\\-]{0,63}';

/**
 * A provider slug made from a display name: lower case, other characters as
 * `_`, at most 64, and no `_` or `-` at either end.
 */
export function slugify(value: string): string {
  return value
    .toLowerCase()
    .replace(/[^a-z0-9_-]+/g, '_')
    .replace(/^[_-]+/, '')
    .slice(0, 64)
    .replace(/[_-]+$/, '');
}

/**
 * What a slug field keeps of what the administrator types: lower case, other
 * characters as `_`, at most 64. Unlike {@link slugify} it keeps a trailing
 * `_` or `-`, which the next keystroke continues (`lab_` becomes `lab_gpu`).
 */
export function typedSlug(value: string): string {
  return value
    .toLowerCase()
    .replace(/[^a-z0-9_-]+/g, '_')
    .replace(/^[_-]+/, '')
    .slice(0, 64);
}

/**
 * A Base URL reduced to what decides where requests go, to tell whether two
 * name the same server: `https://` when it has no scheme (as the gateway reads
 * it), scheme and host in lower case, no trailing `/`. `null` when it is not a
 * URL.
 */
export function canonicalBaseUrl(value: string): string | null {
  const trimmed = value.trim();
  if (!trimmed) return null;
  const withScheme = trimmed.includes('://') ? trimmed : `https://${trimmed.replace(/^\/+/, '')}`;
  try {
    const url = new URL(withScheme);
    return `${url.protocol}//${url.host}${url.pathname.replace(/\/+$/, '')}`;
  } catch {
    return null;
  }
}
