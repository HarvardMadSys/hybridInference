import { consoleTitle } from '@/config/site-metadata.server';

export const generateMetadata = consoleTitle((t) => t('chat.title', 'Docs Assistant'));

export default function ChatLayout({ children }: { children: React.ReactNode }) {
  return <>{children}</>;
}
