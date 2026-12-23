// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';

import type { ConfirmAction } from '@/components/features/admin/confirm/useConfirmAction';
import { SignupPolicySection } from './SignupPolicySection';

vi.mock('@/lib/api/admin', () => ({
  addSignupAllowedDomain: vi.fn(),
  listSignupAllowedDomains: vi.fn(),
  removeSignupAllowedDomain: vi.fn(),
}));

import { listSignupAllowedDomains } from '@/lib/api/admin';

afterEach(cleanup);

it('claims nothing about the policy, and adds nothing to it, until the list was read', async () => {
  vi.mocked(listSignupAllowedDomains)
    .mockRejectedValueOnce(new Error('read timeout'))
    .mockResolvedValueOnce({ domains: [] });
  const confirmation = { busy: false, savingKey: null } as unknown as ConfirmAction;
  render(<SignupPolicySection confirmation={confirmation} onToast={vi.fn()} />);

  expect(await screen.findByRole('alert')).toHaveTextContent(
    'The signup allowlist could not be loaded: read timeout',
  );
  expect(screen.queryByText(/All signups auto-approve\.$/)).toBeNull();
  expect(screen.queryByRole('button', { name: 'Add domain' })).toBeNull();

  fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
  expect(
    await screen.findByText('No allowed domains. All signups auto-approve.'),
  ).toBeInTheDocument();
  expect(screen.getByRole('button', { name: 'Add domain' })).toBeInTheDocument();
});
