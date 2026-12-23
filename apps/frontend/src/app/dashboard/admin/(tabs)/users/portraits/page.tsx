import { adminTitle } from '@/config/site-metadata.server';
import { UserPortraitsTab } from '@/components/features/admin/UserPortraitsTab';

export const generateMetadata = adminTitle('Portraits', 'Users');

export default function UserPortraitsPage() {
  return <UserPortraitsTab />;
}
