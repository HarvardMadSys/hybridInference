import { Component, useRef, type ReactNode } from 'react';
import ReactMarkdown, { type Components } from 'react-markdown';
import remarkGfm from 'remark-gfm';
import { rehypeImagesAsLinks } from '@/lib/utils/markdownImages';
import { costsTooMuch } from './markdownCost';
import { nestsTooDeep } from './markdownNesting';

// Hoisted so the plugin arrays keep a stable identity across renders — this
// renders token-by-token on the playground's streaming path.
const REMARK_PLUGINS = [remarkGfm];
const REHYPE_PLUGINS = [rehypeImagesAsLinks];

function PlainText({ text }: { text: string }) {
  return <pre className="whitespace-pre-wrap break-words font-sans">{text}</pre>;
}

/** Shows `text` as written when what it holds cannot be rendered, until the text changes. */
class MarkdownBoundary extends Component<
  { text: string; children: ReactNode },
  { text: string; failed: boolean }
> {
  state = { text: this.props.text, failed: false };

  static getDerivedStateFromError() {
    return { failed: true };
  }

  static getDerivedStateFromProps({ text }: { text: string }, state: { text: string }) {
    return text === state.text ? null : { text, failed: false };
  }

  render() {
    return this.state.failed ? <PlainText text={this.props.text} /> : this.props.children;
  }
}

/**
 * Markdown that a model wrote. An image in it must not load, so it becomes a
 * link (see rehypeImagesAsLinks). Text that nests too deeply or holds too much
 * to render, or that fails to, is shown as written, so it cannot freeze or take
 * down the page around it.
 */
export function BoundedMarkdown({ text, components }: { text: string; components?: Components }) {
  // Once over a limit, a growing text stays over it, so it is not checked again for each piece.
  const refused = useRef<string | null>(null);
  if (refused.current === null || !text.startsWith(refused.current)) {
    refused.current = nestsTooDeep(text) || costsTooMuch(text) ? text : null;
  }
  if (refused.current !== null) return <PlainText text={text} />;
  return (
    <MarkdownBoundary text={text}>
      <ReactMarkdown
        remarkPlugins={REMARK_PLUGINS}
        rehypePlugins={REHYPE_PLUGINS}
        components={components}
      >
        {text}
      </ReactMarkdown>
    </MarkdownBoundary>
  );
}
