/**
 * Where the gateway serves the routes of one organization's console: below
 * `/user/organization` for the organization of the account that asks, and
 * below `/admin/organizations/{id}` for any organization, to the platform
 * administrator. The same handlers answer both.
 */

/** The routes of the organization of the account that asks. */
export const OWN_ORGANIZATION_ROOT = '/user/organization';

/** The same routes for one organization, for the platform administrator. */
export function organizationRootFor(id: string): string {
  return `/admin/organizations/${encodeURIComponent(id)}`;
}
