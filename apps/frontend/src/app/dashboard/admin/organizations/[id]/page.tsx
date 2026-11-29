import { redirect } from 'next/navigation';

export default async function PlatformOrganizationIndexPage({
  params,
}: {
  params: Promise<{ id: string }>;
}) {
  const { id } = await params;
  redirect(`/dashboard/admin/organizations/${encodeURIComponent(id)}/overview`);
}
