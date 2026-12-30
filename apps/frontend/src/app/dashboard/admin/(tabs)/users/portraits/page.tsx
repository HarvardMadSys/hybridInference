import { adminTitle } from '@/config/site-metadata.server';
import { PortraitsPage } from '@/report-ui/ReportPages';

export const generateMetadata = adminTitle('Portraits', 'Users');

export default function UserPortraitsPage() {
  return <PortraitsPage />;
}
