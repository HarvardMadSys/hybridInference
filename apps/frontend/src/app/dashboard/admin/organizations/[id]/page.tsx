import { redirect } from 'next/navigation';
import { organizationPagesHref } from '@/components/features/admin/organizations/organizationStatus';

export default async function PlatformOrganizationIndexPage({
  params,
}: {
  params: Promise<{ id: string }>;
}) {
  const { id } = await params;
  redirect(organizationPagesHref(id));
}
