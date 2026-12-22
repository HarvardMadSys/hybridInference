/**
 * The reasoning-effort names clients know, from least to most effort: the
 * values OpenAI's `reasoning_effort` takes (none, minimal, low, medium, high,
 * xhigh) and Anthropic's effort levels (low, medium, high, xhigh, max).
 *
 * The gateway takes any short token as a public level. These are the names
 * client libraries offer, and the Anthropic-shaped model list shows only low
 * to max (`ANTHROPIC_EFFORT_LEVELS` in `serving.model_effort_capabilities`).
 */
export const STANDARD_EFFORT_LEVELS: readonly string[] = [
  'none',
  'minimal',
  'low',
  'medium',
  'high',
  'xhigh',
  'max',
];

/** The levels in `levels` that are not standard names, in their order. */
export function nonStandardEffortLevels(levels: readonly string[]): string[] {
  return levels.filter((level) => !STANDARD_EFFORT_LEVELS.includes(level));
}
