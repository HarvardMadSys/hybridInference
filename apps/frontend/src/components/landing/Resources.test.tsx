// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { Resources } from './Resources';

let siteConfig = {
  branding: { docsUrl: '', statusUrl: '', githubUrl: '' },
  features: { publicStats: false, openinfra: false },
  openinfraUrl: '',
};

vi.mock('@/components/providers/SiteConfigProvider', () => ({
  useSiteConfig: () => siteConfig,
}));

describe('Resources', () => {
  afterEach(() => {
    cleanup();
  });

  beforeEach(() => {
    siteConfig = {
      branding: { docsUrl: '', statusUrl: '', githubUrl: '' },
      features: { publicStats: false, openinfra: false },
      openinfraUrl: '',
    };
  });

  it('renders nothing for a deployment with none of the links', () => {
    const { container } = render(<Resources />);

    expect(container).toBeEmptyDOMElement();
  });

  it('links only what the deployment configures', () => {
    siteConfig = {
      branding: {
        docsUrl: 'https://docs.example.test',
        statusUrl: '',
        githubUrl: 'https://github.com/example/gateway',
      },
      features: { publicStats: true, openinfra: false },
      openinfraUrl: '',
    };

    render(<Resources />);

    expect(screen.getByRole('heading', { name: 'Get involved' })).toBeInTheDocument();
    expect(screen.getByRole('link', { name: /documentation/i })).toHaveAttribute(
      'href',
      'https://docs.example.test',
    );
    expect(screen.getByRole('link', { name: /usage stats/i })).toHaveAttribute('href', '/stats');
    expect(screen.getByRole('link', { name: /github/i })).toHaveAttribute(
      'href',
      'https://github.com/example/gateway',
    );
    expect(screen.queryByRole('link', { name: /status/i })).not.toBeInTheDocument();
    expect(screen.queryByRole('link', { name: /openinfra/i })).not.toBeInTheDocument();
  });

  it("opens another deployment's OpenInfra page in a new tab", () => {
    siteConfig.features.openinfra = true;
    siteConfig.openinfraUrl = 'https://infra.example.test/openinfra';

    render(<Resources />);

    const link = screen.getByRole('link', { name: /openinfra/i });
    expect(link).toHaveAttribute('href', 'https://infra.example.test/openinfra');
    expect(link).toHaveAttribute('target', '_blank');
  });
});
