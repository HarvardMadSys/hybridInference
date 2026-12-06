// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

const config = vi.hoisted(() => ({ buildSha: 'abcdef1234567890', buildTimestamp: '' }));

vi.mock('@/config/env', () => ({ config }));

vi.mock('@/components/providers/SiteConfigProvider', () => ({
  useBranding: () => ({ commitUrlBase: 'https://github.com/example/runtime/commit' }),
}));

import { BuildInfo } from './BuildInfo';

describe('BuildInfo', () => {
  afterEach(() => {
    cleanup();
    config.buildSha = 'abcdef1234567890';
    config.buildTimestamp = '';
  });

  it('links build identity through the runtime repository URL', () => {
    render(<BuildInfo />);

    expect(screen.getByRole('link', { name: 'abcdef1' })).toHaveAttribute(
      'href',
      'https://github.com/example/runtime/commit/abcdef1234567890',
    );
  });

  it('shows the deployment time in US Eastern standard time', () => {
    config.buildTimestamp = '2026-11-29T18:23:00Z';
    render(<BuildInfo />);

    expect(screen.getByText('deployed 2026-11-29 13:23 EST')).toHaveAttribute(
      'dateTime',
      '2026-11-29T18:23:00Z',
    );
  });

  it('labels a summer deployment EDT', () => {
    config.buildTimestamp = '2026-07-04T03:05:00Z';
    render(<BuildInfo />);

    expect(screen.getByText('deployed 2026-07-03 23:05 EDT')).toBeInTheDocument();
  });

  it('says local build when no deployment time is set', () => {
    render(<BuildInfo />);

    expect(screen.getByText(/local build/)).toBeInTheDocument();
  });

  it('renders nothing for a local checkout with no build identity', () => {
    config.buildSha = '';
    render(<BuildInfo />);

    expect(screen.queryByText(/build/)).not.toBeInTheDocument();
  });
});
