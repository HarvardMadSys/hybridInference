import type { AdminRecentRequestItem, AdminRouteWiseDecision } from '@/lib/api/admin';
import type { RecentRequestItem } from '@/lib/api/user';

export function formatRouteWiseDecision(
  req: AdminRecentRequestItem | RecentRequestItem,
): string | null {
  // A user's own row carries only the provider type and `backup_won`; the
  // other fields read here are an operator's row's.
  const rw: AdminRouteWiseDecision | null | undefined = req.routewise;
  if (!rw) return null;

  const providerType = rw.selected_provider_type ?? 'routewise';
  const provider = rw.selected_provider ?? req.provider;
  let hedge = '';
  if (rw.hedging_triggered === true) {
    hedge = `; hedge -> ${rw.hedge_backup_provider ?? rw.hedge_backup_endpoint_id ?? 'backup'}`;
  } else if (rw.hedging_triggered === false) {
    hedge = '; no hedge';
  }

  const backupWon = rw.backup_won ? '; backup won' : '';
  return `${providerType}: ${provider}${hedge}${backupWon}`;
}
