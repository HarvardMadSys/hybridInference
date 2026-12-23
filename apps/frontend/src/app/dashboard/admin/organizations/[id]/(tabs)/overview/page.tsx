import { adminTitle } from '@/config/site-metadata.server';
import { OverviewView } from '@/components/features/organization/OverviewView';

export const generateMetadata = adminTitle('Overview', 'Organizations');

/** The same page as in the organization console, for the organization of the path. */
export default function Page() {
  return <OverviewView />;
}
