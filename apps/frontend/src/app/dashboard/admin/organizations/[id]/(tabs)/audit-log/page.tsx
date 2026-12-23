import { adminTitle } from '@/config/site-metadata.server';
import { AuditLogView } from '@/components/features/organization/AuditLogView';

export const generateMetadata = adminTitle('Audit log', 'Organizations');

/** The same page as in the organization console, for the organization of the path. */
export default function Page() {
  return <AuditLogView />;
}
