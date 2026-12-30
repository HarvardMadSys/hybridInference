// Whether a Markdown text nests too deeply to be parsed and rendered: the parser and the renderer
// recurse once per level.

/** No document nests lists, emphasis or brackets this far. */
const MAX_DEPTH = 50;
/** Quotes cost far less, and a row of `>` is also a separator that output draws. */
const MAX_QUOTES = 500;

const CONTAINER_MARKER = /[ \t]*(?:>|([-+*]|\d{1,9}[.)])(?=[ \t]|$)|(\[\^(?:\\\S|[^\]\s\\])+\]:))/y;
/** `- - -` draws a line across the page. */
const THEMATIC_BREAK = /^[ \t>]*([-*])(?:[ \t]*\1)*[ \t]*$/;

/**
 * Lists, footnotes and quotes. A list inside another starts on its line or, on a later line, at
 * least as far in as its text, so the lists a line is in are those whose text starts no further in
 * than its marker. A line that is four columns in is in every footnote still open.
 */
function containersTooDeep(text: string): boolean {
  // Where the text of each open list or footnote starts.
  const lists: number[] = [];
  // Four columns is a tab's most.
  for (const line of text.replaceAll('\t', '    ').split('\n')) {
    let quotes = 0;
    // How many lists and footnotes the line itself is in.
    let around: number | undefined;
    CONTAINER_MARKER.lastIndex = 0;
    for (;;) {
      const match = CONTAINER_MARKER.exec(line);
      if (match === null) break;
      const end = CONTAINER_MARKER.lastIndex;
      const marker = match[1] ?? match[2];
      if (marker === undefined) {
        quotes += 1;
        if (quotes > MAX_QUOTES) return true;
        continue;
      }
      while (lists.length > 0 && lists[lists.length - 1] > end - marker.length) lists.pop();
      around ??= lists.length;
      lists.push(match[2] ? 4 : end + 1);
      if (lists.length > MAX_DEPTH) {
        if (!THEMATIC_BREAK.test(line)) return true;
        lists.length = around;
        break;
      }
    }
  }
  return false;
}

const INLINE_MARK = /\*+|_+|~+|[[\]]|\n[ \t]*(?=\n)/g;

/**
 * Emphasis, strikethrough, links and images. Only marks that find their other half nest, and none
 * does across a blank line.
 */
function inlineTooDeep(text: string): boolean {
  // The marks still open, and how deeply what each holds so far nests.
  let open: { mark: string; depth: number }[] = [];
  let unmatched = new Map<string, number>();
  const count = (mark: string, by: number) => unmatched.set(mark, (unmatched.get(mark) ?? 0) + by);
  for (const { 0: run, index } of text.matchAll(INLINE_MARK)) {
    if (run[0] === '\n') {
      open = [];
      unmatched = new Map();
      continue;
    }
    const mark = run === ']' ? '[' : run[0];
    const bracket = mark === '[';
    const closes = bracket ? run === ']' : /\S/.test(text[index - 1] ?? ' ');
    const opens = bracket ? run === '[' : /\S/.test(text[index + run.length] ?? ' ');
    if (closes && unmatched.get(mark)) {
      let depth = 0;
      for (let last = open.pop(); last !== undefined; last = open.pop()) {
        count(last.mark, -1);
        depth = Math.max(depth, last.depth);
        if (last.mark === mark) break;
      }
      // `****text****` is one strong text inside another.
      depth += Math.ceil(run.length / 2);
      if (depth > MAX_DEPTH) return true;
      const parent = open.at(-1);
      if (parent) parent.depth = Math.max(parent.depth, depth);
    } else if (opens) {
      open.push({ mark, depth: 0 });
      count(mark, 1);
    }
  }
  return false;
}

/** Decided in one pass over the text, erring on the side of too deep only near the limits. */
export function nestsTooDeep(source: string): boolean {
  const text = source.replace(/\r\n?/g, '\n');
  return containersTooDeep(text) || inlineTooDeep(text);
}
