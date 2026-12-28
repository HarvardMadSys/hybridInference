import { ExperimentsFeatureGate } from '@/components/features/admin/ExperimentsFeatureGate';
import { ExperimentsSectionNav } from '../../ExperimentsSectionNav';

/**
 * The experiments and their results share one section control, both behind
 * the deployment's opt-in `features.experiments`.
 */
export default function ExperimentsLayout({ children }: { children: React.ReactNode }) {
  return (
    <ExperimentsFeatureGate>
      <div className="mt-6">
        <ExperimentsSectionNav />
        {children}
      </div>
    </ExperimentsFeatureGate>
  );
}
