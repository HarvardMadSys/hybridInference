// The research API, on the gateway: how the research platform (openEval)
// proposes stopped research experiments, stops and deletes them, and reads
// their metrics. Published whole, because every route under it requires the
// research platform's credential: see docs/developer/public-path-table.md.
import { gatewayRoute } from '@/lib/server/gatewayProxy';

export const dynamic = 'force-dynamic';
export const runtime = 'nodejs';

const relay = gatewayRoute('/internal/research');

export {
  relay as GET,
  relay as HEAD,
  relay as POST,
  relay as PUT,
  relay as PATCH,
  relay as DELETE,
  relay as OPTIONS,
};
