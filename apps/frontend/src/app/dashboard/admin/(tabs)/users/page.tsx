import { adminTitle } from '@/config/site-metadata.server';
import UsersTab from '../../users';

export const generateMetadata = adminTitle('Users');

export default function Page() {
  return <UsersTab />;
}
