import { adminTitle } from '@/config/site-metadata.server';

export const generateMetadata = adminTitle('Request log', 'Batches');

export default function BatchRequestsLayout({ children }: { children: React.ReactNode }) {
  return <>{children}</>;
}
