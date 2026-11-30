/**
 * The landing page's shared styles, so every section draws its cards, icons,
 * type and links the same way. Change one here and every section follows.
 */

/** Every section's vertical rhythm. */
export const LANDING_SECTION = 'w-full py-12 sm:py-16';

/** The gap between a section's heading and its content. */
export const LANDING_SECTION_BODY = 'mt-10';

/** A static card: a hairline border, no hover, because it is not a control. */
export const LANDING_CARD = 'rounded-xl border border-gray-200 bg-white p-6';

/** A compact card, for a figure or a one-line link. */
export const LANDING_CARD_COMPACT = 'rounded-xl border border-gray-200 bg-white px-5 py-4';

/** A compact card that is itself a link: the only cards that respond to hover. */
export const LANDING_LINK_CARD = `${LANDING_CARD_COMPACT} group flex items-center gap-4 transition-colors duration-200 hover:border-crimson/30 focus:outline-none focus-visible:ring-2 focus-visible:ring-crimson focus-visible:ring-offset-2`;

/** The tinted square an icon sits in. It sizes its icon, so callers pass a bare SVG. */
export const LANDING_ICON_TILE =
  'inline-flex h-9 w-9 shrink-0 items-center justify-center rounded-lg bg-crimson/10 text-crimson [&>svg]:h-5 [&>svg]:w-5';

export const LANDING_CARD_TITLE = 'text-base font-semibold text-gray-900';

export const LANDING_CARD_BODY = 'text-sm leading-relaxed text-gray-600';

/** A small label: an app name, a date. */
export const LANDING_CHIP = 'inline-flex items-center rounded-md px-2 py-0.5 text-xs font-medium';

/** A text link in the accent, as "See the usage stats →" and "Read more →". */
export const LANDING_TEXT_LINK =
  'text-sm font-medium text-crimson hover:underline focus:outline-none focus-visible:underline';
