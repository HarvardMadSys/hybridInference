/** Addresses of the admin Experiments tab's pages, shared by its section control and links into it. */
export const EXPERIMENTS_TAB_PATH = '/dashboard/admin/experiments';
/**
 * One experiment's results. `?experiment=<id>` names the experiment,
 * `window=<1h|6h|24h|7d|30d>` the window and `version=<n>` the version whose
 * samples count; each is optional.
 */
export const EXPERIMENT_RESULTS_PATH = `${EXPERIMENTS_TAB_PATH}/results`;

/** The address of an experiment's results. */
export function experimentResultsHref(experimentId: string): string {
  return `${EXPERIMENT_RESULTS_PATH}?${new URLSearchParams({ experiment: experimentId })}`;
}
