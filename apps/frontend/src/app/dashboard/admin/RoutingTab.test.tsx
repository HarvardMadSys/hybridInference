import '@testing-library/jest-dom/vitest';
import { cleanup, render } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { ProviderRoutesTab } from './ProviderRoutesTab';
import { RoutingTab } from './RoutingTab';

vi.mock('./ProviderRoutesTab', () => ({
  ProviderRoutesTab: vi.fn(() => <div data-testid="provider-routes-tab">provider routes</div>),
}));

describe('RoutingTab', () => {
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it('opens Routes on the model it is given', () => {
    render(<RoutingTab initialModel="chat-a" />);

    expect(vi.mocked(ProviderRoutesTab).mock.calls[0][0]).toEqual({ initialModel: 'chat-a' });
  });
});
