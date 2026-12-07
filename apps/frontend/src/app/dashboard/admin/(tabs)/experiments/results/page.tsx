import { ExperimentResultsTab } from '../../../ExperimentResultsTab';

/**
 * One experiment's results: `?experiment=<id>` names it (each experiment's
 * Results link), `window` the window and `version` the version whose samples
 * count.
 */
export default function ExperimentResultsAdminPage() {
  return <ExperimentResultsTab />;
}
