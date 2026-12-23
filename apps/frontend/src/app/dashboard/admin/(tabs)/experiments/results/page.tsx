import { adminTitle } from '@/config/site-metadata.server';
import { ExperimentResultsTab } from '../../../ExperimentResultsTab';

export const generateMetadata = adminTitle('Results', 'Experiments');

/**
 * One experiment's results: `?experiment=<id>` names it (each experiment's
 * Results link), `window` the window and `version` the version whose samples
 * count.
 */
export default function ExperimentResultsAdminPage() {
  return <ExperimentResultsTab />;
}
