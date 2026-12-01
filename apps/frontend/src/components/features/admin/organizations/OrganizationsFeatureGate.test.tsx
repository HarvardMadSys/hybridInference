// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';

import { SiteConfigProvider } from '@/components/providers/SiteConfigProvider';
import { buildTimeSiteConfig } from '@/config/site-config';
import { OrganizationsFeatureGate } from './OrganizationsFeatureGate';

function renderGate(organizations: boolean) {
  return render(
    <SiteConfigProvider
      initialConfig={{
        ...buildTimeSiteConfig,
        features: { ...buildTimeSiteConfig.features, organizations },
      }}
    >
      <OrganizationsFeatureGate>
        <p>The organizations</p>
      </OrganizationsFeatureGate>
    </SiteConfigProvider>,
  );
}

describe('OrganizationsFeatureGate', () => {
  afterEach(() => cleanup());

  it('shows the pages while the deployment offers organizations', () => {
    renderGate(true);

    expect(screen.getByText('The organizations')).toBeInTheDocument();
    expect(screen.queryByRole('status')).not.toBeInTheDocument();
  });

  it('says why in place of the pages while organizations are off', () => {
    renderGate(false);

    expect(screen.queryByText('The organizations')).not.toBeInTheDocument();
    expect(screen.getByRole('status')).toHaveTextContent(
      'Organizations are turned off on this deployment.',
    );
    expect(screen.getByRole('link', { name: /Site & features/ })).toHaveAttribute(
      'href',
      '/dashboard/admin/settings?tab=general#SITE_CONFIGURATION',
    );
  });
});
