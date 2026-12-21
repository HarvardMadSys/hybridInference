import { describe, expect, it } from 'vitest';

import { buildCurlExample } from './curlExample';

describe('buildCurlExample', () => {
  it('serializes and shell-quotes model ids before rendering the command', () => {
    const singleQuote = String.fromCodePoint(39);
    const command = buildCurlExample({
      exampleApiBase: 'https://api.example.test',
      exampleApiKeyEnvVar: 'EXAMPLE_API_KEY',
      exampleModel: `router${singleQuote}; printf PWNED >&2; #`,
    });

    expect(command).toContain(
      `router${singleQuote}"${singleQuote}"${singleQuote}; printf PWNED >&2; #`,
    );
    expect(command).not.toContain(`router${singleQuote}; printf PWNED >&2; #`);
    expect(command).toContain(`-d ${singleQuote}{`);
    expect(command).toContain('"messages": [');
    expect(command).toContain(`curl ${singleQuote}https://api.example.test/v1/chat/completions`);
    expect(command).toContain('Bearer $EXAMPLE_API_KEY');
  });
});
