import '@testing-library/jest-dom/vitest';
import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';

import { SiteConfigProvider } from '@/components/providers/SiteConfigProvider';
import { buildTimeSiteConfig } from '@/config/site-config';
import { ExperimentsFeatureGate } from './ExperimentsFeatureGate';

function renderGate(experiments?: boolean) {
  const features =
    experiments === undefined
      ? buildTimeSiteConfig.features
      : { ...buildTimeSiteConfig.features, experiments };
  return render(
    <SiteConfigProvider initialConfig={{ ...buildTimeSiteConfig, features }}>
      <ExperimentsFeatureGate>
        <p>The experiments</p>
      </ExperimentsFeatureGate>
    </SiteConfigProvider>,
  );
}

describe('ExperimentsFeatureGate', () => {
  afterEach(() => cleanup());

  it('says why in place of the pages while experiments are off, as they are by default', () => {
    renderGate();

    expect(screen.queryByText('The experiments')).not.toBeInTheDocument();
    expect(screen.getByRole('status')).toHaveTextContent(
      'Experiments are not enabled on this deployment.',
    );
    expect(screen.getByRole('link', { name: /Site & features/ })).toHaveAttribute(
      'href',
      '/dashboard/admin/settings?tab=general#SITE_CONFIGURATION',
    );
  });

  it('shows the pages once the deployment turns experiments on', () => {
    renderGate(true);

    expect(screen.getByText('The experiments')).toBeInTheDocument();
    expect(screen.queryByRole('status')).not.toBeInTheDocument();
  });
});
