import { adminTitle } from '@/config/site-metadata.server';
import { MembersView } from '@/components/features/organization/MembersView';

export const generateMetadata = adminTitle('Members', 'Organizations');

/** The same page as in the organization console, for the organization of the path. */
export default function Page() {
  return <MembersView />;
}
