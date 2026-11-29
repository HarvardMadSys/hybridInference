import { memo } from 'react';
import ReactMarkdown, { type Components } from 'react-markdown';
import remarkGfm from 'remark-gfm';
import { rehypeImagesAsLinks } from '@/lib/utils/markdownImages';

// Render each element explicitly with Tailwind utilities: the
// @tailwindcss/typography (`prose`) plugin isn't installed, so element defaults
// would otherwise be stripped by the CSS reset (flat lists, unsized headings).
const COMPONENTS: Components = {
  p: ({ children }) => <p className="mb-2 leading-relaxed">{children}</p>,
  a: ({ href, children }) => (
    <a
      href={href}
      target="_blank"
      rel="noopener noreferrer"
      className="text-crimson underline underline-offset-2 hover:opacity-80"
    >
      {children}
    </a>
  ),
  ul: ({ children }) => <ul className="mb-2 list-disc space-y-1 pl-5">{children}</ul>,
  ol: ({ children }) => <ol className="mb-2 list-decimal space-y-1 pl-5">{children}</ol>,
  li: ({ children }) => <li className="leading-relaxed">{children}</li>,
  h1: ({ children }) => <h3 className="mb-2 mt-1 text-base font-semibold">{children}</h3>,
  h2: ({ children }) => <h3 className="mb-2 mt-1 text-base font-semibold">{children}</h3>,
  h3: ({ children }) => <h4 className="mb-1 mt-1 text-sm font-semibold">{children}</h4>,
  strong: ({ children }) => <strong className="font-semibold">{children}</strong>,
  blockquote: ({ children }) => (
    <blockquote className="mb-2 border-l-2 pl-3 italic border-gray-300 text-gray-600">
      {children}
    </blockquote>
  ),
  pre: ({ children }) => (
    <pre className="mb-2 overflow-x-auto rounded-lg p-3 text-xs bg-gray-900 text-gray-100">
      {children}
    </pre>
  ),
  code: ({ className, children }) =>
    /language-/.test(className || '') ? (
      <code className={className}>{children}</code>
    ) : (
      <code className="rounded px-1 py-0.5 text-[0.85em] bg-gray-100 text-crimson">{children}</code>
    ),
  table: ({ children }) => (
    <div className="mb-2 overflow-x-auto">
      <table className="w-full border-collapse text-xs">{children}</table>
    </div>
  ),
  th: ({ children }) => (
    <th className="border px-2 py-1 text-left font-semibold border-gray-200">{children}</th>
  ),
  td: ({ children }) => <td className="border px-2 py-1 border-gray-200">{children}</td>,
};

// Hoisted so the plugin arrays keep a stable identity across renders — this
// renders token-by-token on the playground's streaming path.
const REMARK_PLUGINS = [remarkGfm];
// What this renders is model output, so an image in it must not load: see
// rehypeImagesAsLinks. It reaches the `a` renderer above as a link.
const REHYPE_PLUGINS = [rehypeImagesAsLinks];

function MarkdownText({ text }: { text: string }) {
  return (
    <div className="break-words text-sm leading-relaxed [&>*:last-child]:mb-0">
      <ReactMarkdown
        remarkPlugins={REMARK_PLUGINS}
        rehypePlugins={REHYPE_PLUGINS}
        components={COMPONENTS}
      >
        {text}
      </ReactMarkdown>
    </div>
  );
}

/**
 * Render a Markdown string (GitHub-flavored) as styled HTML.
 *
 * Memoized on its text. A conversation draws again on every streamed frame and
 * every keystroke, and parsing each of its messages anew each time made a
 * stream's cost grow with the square of its length; a message whose text has
 * not changed is not parsed again.
 */
export const Markdown = memo(MarkdownText);
