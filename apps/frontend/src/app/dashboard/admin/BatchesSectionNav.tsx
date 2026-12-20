'use client';

import {
  BATCHES_PATH,
  BATCH_MODELS_PATH,
  BATCH_REQUESTS_PATH,
  LAB_MACHINES_PATH,
} from '@/components/features/admin/batchRoutes';
import { AdminSectionNav } from './AdminSectionNav';

/**
 * The Batches tab's pages: where each batch stands, whether each model's
 * batch work moves, the lab machines, and every attempt sent. Each has its
 * own address, so a link opens it.
 */
const SECTIONS = [
  { href: BATCHES_PATH, label: 'Batches' },
  { href: BATCH_MODELS_PATH, label: 'Models' },
  { href: LAB_MACHINES_PATH, label: 'Lab machines' },
  { href: BATCH_REQUESTS_PATH, label: 'Request log' },
] as const;

/** The segmented control above every Batches page. */
export function BatchesSectionNav() {
  return (
    <AdminSectionNav ariaLabel="Batches sections" rootPath={BATCHES_PATH} sections={SECTIONS} />
  );
}
