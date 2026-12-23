import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';

/**
 * An announcement's Markdown. Paragraphs render as fragments so the banner
 * stays inline: a <p> nested in its <span> is invalid HTML.
 */
export default function UpdatesBannerBody({ text }: { text: string }) {
  return (
    <ReactMarkdown
      remarkPlugins={[remarkGfm]}
      components={{ p: ({ children }) => <>{children}</> }}
    >
      {text}
    </ReactMarkdown>
  );
}
