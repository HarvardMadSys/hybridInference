import { AnalyticsSectionNav } from '../../AnalyticsSectionNav';

/** Overview, Request origins and User portraits share the Analytics section control. */
export default function AnalyticsLayout({ children }: { children: React.ReactNode }) {
  return (
    <div className="mt-6">
      <AnalyticsSectionNav />
      {children}
    </div>
  );
}
