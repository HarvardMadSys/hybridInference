// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type { AdminModelVisibilityItem, ListAdminModelVisibilityResponse } from '@/lib/api/admin';
import { ModelReservationSection } from './ModelReservationSection';

const api = vi.hoisted(() => ({
  listModelVisibility: vi.fn(),
  updateModelReservation: vi.fn(),
}));
vi.mock('@/lib/api/admin', async () => {
  const actual = await vi.importActual<typeof import('@/lib/api/admin')>('@/lib/api/admin');
  return { ...actual, ...api };
});

/** How the signed-in administrator confirms: switched per test. */
const confirm = vi.hoisted(() => ({ twoFactor: false, sso: null as unknown }));
vi.mock('@/components/providers/TwoFactorProvider', () => ({
  useTwoFactor: () => ({
    status: { enabled: confirm.twoFactor },
    isPending: false,
    refresh: vi.fn(),
  }),
}));
vi.mock('@/components/features/admin/confirm/adminSsoReauth', () => ({
  ADMIN_REAUTH_PURPOSE: 'admin_action',
  useAdminSsoReauth: () => confirm.sso,
  useSpendAdminSso:
    () =>
    <T,>(write: () => Promise<T>): Promise<T> =>
      write(),
  AdminSsoReauthScope: ({ children }: { children: unknown }) => children,
}));

const AGENT = 'agent.example.org';
const OTHER = 'other.example.org';

function model(model_id: string, reserved_for: string[] = []): AdminModelVisibilityItem {
  return {
    model_id,
    baseline_required_role: 'internal',
    override_required_role: 'free',
    effective_required_role: 'free',
    reserved_for,
  };
}

function listing(fields: Partial<ListAdminModelVisibilityResponse> = {}) {
  return {
    models: [model('glm-5.3'), model('kimi-k3', [AGENT])],
    applications: [
      { application: AGENT, secret_configured: true, listed: true },
      { application: OTHER, secret_configured: true, listed: true },
    ],
    ...fields,
  };
}

function renderSection() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const onToast = vi.fn();
  render(
    <QueryClientProvider client={client}>
      <ModelReservationSection onToast={onToast} />
    </QueryClientProvider>,
  );
  return onToast;
}

const box = (modelId: string, app: string) =>
  screen.getByRole('checkbox', { name: `Reserve ${modelId} for ${app}` });
const save = () => fireEvent.click(screen.getByRole('button', { name: /^Save/ }));

describe('ModelReservationSection', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    confirm.twoFactor = false;
    confirm.sso = null;
  });
  afterEach(cleanup);

  it('shows which applications each model is reserved for', async () => {
    api.listModelVisibility.mockResolvedValue(listing());
    renderSection();

    expect(await screen.findByText('glm-5.3')).toBeInTheDocument();
    expect(box('kimi-k3', AGENT)).toBeChecked();
    expect(box('kimi-k3', OTHER)).not.toBeChecked();
    expect(box('glm-5.3', AGENT)).not.toBeChecked();
  });

  it('reserves a model once the administrator confirms with a password', async () => {
    api.listModelVisibility.mockResolvedValue(listing());
    api.updateModelReservation.mockResolvedValue(model('glm-5.3', [AGENT]));
    const onToast = renderSection();
    await screen.findByText('glm-5.3');

    fireEvent.click(box('glm-5.3', AGENT));
    save();
    const dialog = await screen.findByRole('dialog');

    // Nothing is sent without the password.
    fireEvent.click(within(dialog).getByRole('button', { name: 'Save changes' }));
    expect(await within(dialog).findByText('Enter your password to save.')).toBeInTheDocument();
    expect(api.updateModelReservation).not.toHaveBeenCalled();

    fireEvent.change(within(dialog).getByLabelText('Your password'), {
      target: { value: 'admin-password' },
    });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Save changes' }));

    await waitFor(() =>
      expect(api.updateModelReservation).toHaveBeenCalledWith('glm-5.3', [AGENT], 'admin-password'),
    );
    await waitFor(() =>
      expect(onToast).toHaveBeenCalledWith('Updated the reservation of glm-5.3.'),
    );
    expect(box('glm-5.3', AGENT)).toBeChecked();
  });

  it('removes a reservation by clearing every application', async () => {
    confirm.twoFactor = true;
    api.listModelVisibility.mockResolvedValue(listing());
    api.updateModelReservation.mockResolvedValue(model('kimi-k3'));
    renderSection();
    await screen.findByText('kimi-k3');

    fireEvent.click(box('kimi-k3', AGENT));
    save();
    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByText(/returns the model to its role/)).toBeInTheDocument();
    // An authenticator confirms it: no password is asked for or sent.
    fireEvent.click(within(dialog).getByRole('button', { name: 'Save changes' }));

    await waitFor(() =>
      expect(api.updateModelReservation).toHaveBeenCalledWith('kimi-k3', [], undefined),
    );
  });

  it('sends nothing when one single sign-on would have to confirm two models', async () => {
    confirm.sso = {
      provider: { id: 'okta', name: 'Okta' },
      purpose: 'admin_action',
      confirmed: true,
      draft: null,
      settle: vi.fn(),
      returnTo: '/',
      userId: 'u-admin',
    };
    api.listModelVisibility.mockResolvedValue(listing());
    renderSection();
    await screen.findByText('glm-5.3');
    fireEvent.click(box('glm-5.3', AGENT));
    fireEvent.click(box('kimi-k3', AGENT));
    save();

    expect(screen.queryByRole('dialog')).toBeNull();
    expect(screen.getByText(/confirms one change at a time/)).toBeVisible();
    expect(api.updateModelReservation).not.toHaveBeenCalled();
  });

  it('does not write a model again when the save is retried after a later one failed', async () => {
    confirm.twoFactor = true;
    api.listModelVisibility.mockResolvedValue(listing());
    api.updateModelReservation
      .mockResolvedValueOnce(model('glm-5.3', [AGENT]))
      .mockRejectedValueOnce(new Error('write failed'))
      .mockResolvedValueOnce(model('kimi-k3'));
    renderSection();
    await screen.findByText('glm-5.3');
    fireEvent.click(box('glm-5.3', AGENT));
    fireEvent.click(box('kimi-k3', AGENT));
    save();
    const confirmSave = () =>
      fireEvent.click(
        within(screen.getByRole('dialog')).getByRole('button', { name: 'Save changes' }),
      );
    confirmSave();
    expect(await screen.findByText(/kimi-k3 could not be saved: write failed/)).toBeVisible();
    confirmSave();

    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(api.updateModelReservation.mock.calls.map(([id]) => id)).toEqual([
      'glm-5.3',
      'kimi-k3',
      'kimi-k3',
    ]);
  });

  it('keeps no draft for a box put back as it was', async () => {
    api.listModelVisibility.mockResolvedValue(listing());
    renderSection();
    await screen.findByText('glm-5.3');

    fireEvent.click(box('glm-5.3', OTHER));
    expect(screen.getByRole('button', { name: /^Save/ })).toBeInTheDocument();
    fireEvent.click(box('glm-5.3', OTHER));
    expect(screen.queryByRole('button', { name: /^Save/ })).not.toBeInTheDocument();
  });

  it('warns about an application without a secret, which no reserved model answers', async () => {
    api.listModelVisibility.mockResolvedValue(
      listing({
        applications: [{ application: AGENT, secret_configured: false, listed: true }],
      }),
    );
    renderSection();

    expect(await screen.findByText(/has no secret/)).toBeInTheDocument();
  });

  it('lets an application no longer listed be removed but not added', async () => {
    api.listModelVisibility.mockResolvedValue(
      listing({
        applications: [{ application: AGENT, secret_configured: true, listed: false }],
      }),
    );
    renderSection();
    await screen.findByText('glm-5.3');

    expect(box('glm-5.3', AGENT)).toBeDisabled();
    expect(box('kimi-k3', AGENT)).toBeEnabled();
    expect(screen.getByText('no longer listed')).toBeInTheDocument();
  });
});
