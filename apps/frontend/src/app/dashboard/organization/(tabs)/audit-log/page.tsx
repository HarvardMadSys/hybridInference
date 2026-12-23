import { organizationTitle } from '@/config/site-metadata.server';
import { AuditLogView } from '@/components/features/organization/AuditLogView';

export const generateMetadata = organizationTitle((t) => t('organization.tabs.audit', 'Audit log'));

export default function Page() {
  return <AuditLogView />;
}
