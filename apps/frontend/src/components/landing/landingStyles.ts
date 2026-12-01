/**
 * The landing page's shared styles, taken from the rest of the console's
 * public pages (/stats, /openinfra, /team) so the home page reads as part of
 * the same site. Change one here and every section follows.
 */

/** Every section's vertical rhythm: 48px between sections, as /stats spaces its own. */
export const LANDING_SECTION = 'w-full py-6';

/** The gap between a section's heading and its content, as on /stats. */
export const LANDING_SECTION_BODY = 'mt-4';

/** A card, as /stats and /openinfra draw theirs. Static: it does not react to hover. */
export const LANDING_CARD = 'rounded-2xl border border-gray-200 bg-white p-5 shadow-sm sm:p-6';

/** A compact card, for a figure or a one-line link: the /stats tile. */
export const LANDING_CARD_COMPACT =
  'min-w-0 rounded-2xl border border-gray-200 bg-white p-5 shadow-sm';

/** A compact card that is itself a link: the only cards that respond to hover. */
export const LANDING_LINK_CARD = `${LANDING_CARD_COMPACT} group flex items-center gap-4 transition-colors duration-200 hover:border-crimson/30 focus:outline-none focus-visible:ring-2 focus-visible:ring-crimson focus-visible:ring-offset-2`;

/** The tinted square an icon sits in. It sizes its icon, so callers pass a bare SVG. */
export const LANDING_ICON_TILE =
  'inline-flex h-9 w-9 shrink-0 items-center justify-center rounded-lg bg-crimson/10 text-crimson [&>svg]:h-5 [&>svg]:w-5';

/** A card's title, as /openinfra titles its cards. */
export const LANDING_CARD_TITLE = 'font-semibold text-gray-900';

export const LANDING_CARD_BODY = 'text-sm leading-relaxed text-gray-600';

/** A small pill label (an app name, a date), as /team and /openinfra draw their badges. */
export const LANDING_CHIP =
  'inline-flex items-center rounded-full px-2.5 py-0.5 text-xs font-medium';

/** A text link in the accent, as "See the usage stats →" and "Read more →". */
export const LANDING_TEXT_LINK =
  'text-sm font-medium text-crimson hover:underline focus:outline-none focus-visible:underline';
