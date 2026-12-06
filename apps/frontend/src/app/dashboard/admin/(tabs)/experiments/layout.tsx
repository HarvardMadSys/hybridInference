import { ExperimentsSectionNav } from '../../ExperimentsSectionNav';

/** The experiments and their results share one section control. */
export default function ExperimentsLayout({ children }: { children: React.ReactNode }) {
  return (
    <div className="mt-6">
      <ExperimentsSectionNav />
      {children}
    </div>
  );
}
