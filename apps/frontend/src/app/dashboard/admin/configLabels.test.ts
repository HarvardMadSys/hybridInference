import { describe, expect, it } from 'vitest';

import { configLabel } from './configLabels';

describe('configLabel', () => {
  it('names a provider key or base URL after its provider', () => {
    expect(configLabel({ key: 'ZAI_API_KEY', category: 'providers', origin: 'static' })).toBe(
      'Z.ai API key',
    );
    expect(configLabel({ key: 'MOONSHOT_API_KEY', category: 'providers', origin: 'static' })).toBe(
      'Moonshot (Kimi) API key',
    );
    expect(configLabel({ key: 'CHUTES_BASE_URL', category: 'providers', origin: 'static' })).toBe(
      'Chutes base URL',
    );
    // A provider an extension registers is named from its variable.
    expect(
      configLabel({ key: 'ACME_CLOUD_API_KEY', category: 'providers', origin: 'static' }),
    ).toBe('Acme Cloud API key');
    // Only in Providers: elsewhere such a name is not a provider's.
    expect(
      configLabel({ key: 'ACME_API_KEY', category: 'integrations', origin: 'static' }),
    ).toBeUndefined();
  });

  it('uses the email card’s names for the email settings', () => {
    expect(configLabel({ key: 'SMTP_HOST', category: 'email', origin: 'static' })).toBe(
      'SMTP host',
    );
    expect(configLabel({ key: 'EMAIL_PROVIDER', category: 'email', origin: 'static' })).toBe(
      'Delivery service',
    );
  });

  it('keeps the name of a variable that is known by it', () => {
    // A route's ${NAME}, a numbered provider key and one an administrator added.
    for (const origin of ['discovered', 'numbered', 'custom'] as const) {
      expect(
        configLabel({ key: 'EXAMPLE_UPSTREAM_API_KEY', category: 'providers', origin }),
        origin,
      ).toBeUndefined();
      expect(
        configLabel({ key: 'ZAI_API_KEY', category: 'providers', origin }),
        origin,
      ).toBeUndefined();
    }
    // A setting a later backend adds keeps its name until it is given one.
    expect(
      configLabel({ key: 'ROUTING_ADDED_LATER', category: 'routing', origin: 'static' }),
    ).toBeUndefined();
  });
});
