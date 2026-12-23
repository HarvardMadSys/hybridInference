import { adminTitle } from '@/config/site-metadata.server';
import { UsageView } from '@/components/features/organization/UsageView';

export const generateMetadata = adminTitle('Usage', 'Organizations');

/** The same page as in the organization console, for the organization of the path. */
export default function Page() {
  return <UsageView />;
}
