/** The first `count` characters of `text` as a reader sees them: an emoji or a rare Han character is one. */
function firstCharacters(text: string, count: number): string {
  const characters =
    typeof Intl.Segmenter === 'function'
      ? Array.from(new Intl.Segmenter().segment(text), ({ segment }) => segment)
      : Array.from(text);
  return characters.slice(0, count).join('');
}

/**
 * Up to two initials to stand in for a portrait: of the first two words, or
 * the first two characters of a single one. Empty for a blank name.
 */
export function initialsOf(name: string, separator: RegExp = /[\s._-]+/): string {
  const words = name.trim().split(separator).filter(Boolean);
  const initials =
    words.length >= 2
      ? firstCharacters(words[0], 1) + firstCharacters(words[1], 1)
      : firstCharacters(name.trim(), 2);
  return initials.toUpperCase();
}
