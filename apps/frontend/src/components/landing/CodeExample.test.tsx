import '@testing-library/jest-dom/vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { SiteConfigProvider } from '@/components/providers/SiteConfigProvider';
import { buildTimeSiteConfig } from '@/config/site-config';
import { plainHttpClipboard, secureClipboard } from '@/test-utils/clipboard';
import { CodeExample } from './CodeExample';

const config = {
  ...buildTimeSiteConfig,
  branding: {
    ...buildTimeSiteConfig.branding,
    exampleApiBase: 'https://staging.freeinference.org',
    exampleApiKeyEnvVar: 'FREEINFERENCE_API_KEY',
    exampleModel: 'glm-5.1',
  },
};

describe('CodeExample', () => {
  afterEach(cleanup);

  it('hides the quickstart when the distribution omits an API base', () => {
    render(
      <SiteConfigProvider initialConfig={buildTimeSiteConfig}>
        <CodeExample />
      </SiteConfigProvider>,
    );

    expect(screen.queryByRole('heading')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Copy' })).not.toBeInTheDocument();
  });

  it('copies the deployment-specific quickstart shown on the landing page', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    secureClipboard(writeText);
    render(
      <SiteConfigProvider initialConfig={config}>
        <CodeExample />
      </SiteConfigProvider>,
    );

    const command = screen.getByText(
      /curl 'https:\/\/staging.freeinference.org\/v1\/chat\/completions'/,
    );
    expect(command).toHaveTextContent('"model": "glm-5.1"');
    expect(command).toHaveTextContent('Bearer $FREEINFERENCE_API_KEY');
    fireEvent.click(screen.getByRole('button', { name: 'Copy' }));

    await waitFor(() => expect(writeText).toHaveBeenCalledWith(command.textContent));
    expect(screen.getByRole('button', { name: 'Copied!' })).toBeInTheDocument();
  });

  it('copies the quickstart on a plain-http console', async () => {
    const copied = plainHttpClipboard();
    render(
      <SiteConfigProvider initialConfig={config}>
        <CodeExample />
      </SiteConfigProvider>,
    );
    fireEvent.click(screen.getByRole('button', { name: 'Copy' }));

    expect(await screen.findByRole('button', { name: 'Copied!' })).toBeInTheDocument();
    expect(copied.text).toMatch(/^curl /);
  });
});
