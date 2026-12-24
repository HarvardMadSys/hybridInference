import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';

/** An update's Markdown, in a chunk that only a page with an update to show loads. */
export default function UpdateBody({ text }: { text: string }) {
  return <ReactMarkdown remarkPlugins={[remarkGfm]}>{text}</ReactMarkdown>;
}
