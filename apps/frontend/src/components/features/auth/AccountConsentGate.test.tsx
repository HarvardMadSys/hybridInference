// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { consentTerms } from '@/test-utils/consent';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { SiteConfigProvider } from '@/components/providers/SiteConfigProvider';
import { buildTimeSiteConfig } from '@/config/site-config';
import { APIError } from '@/lib/utils/errors';
import { ProtectedRoute } from './ProtectedRoute';

/**
 * The console asks a signed-in account for research consent before its pages
 * while the deployment asks for it and the account has not given it
 * (`research_consent_required` from `/user/me`). Agreeing records it; declining
 * signs the account out. Admin is outside the question.
 */

const push = vi.hoisted(() => vi.fn());
const refreshUser = vi.hoisted(() => vi.fn());
const logout = vi.hoisted(() => vi.fn());
const giveResearchConsent = vi.hoisted(() => vi.fn());

type TestUser = { id: string; is_admin: boolean; research_consent_required?: boolean };
let user: TestUser | null;

vi.mock('next/navigation', () => ({ useRouter: () => ({ push }) }));

vi.mock('@/components/providers', () => ({
  useAuth: () => ({
    state: { isAuthenticated: user !== null, loading: false, user },
    refreshUser,
    logout,
  }),
}));

vi.mock('@/lib/api/user', () => ({
  giveResearchConsent: (...args: unknown[]) => giveResearchConsent(...args),
}));

const RESEARCH_CONFIG = {
  consentTerms,
  ...buildTimeSiteConfig,
  features: { ...buildTimeSiteConfig.features, researchConsent: true },
};

// This site asks only for terms and extra items on return, in its own order.
const CONFIRMATIONS = [
  /i agree to the terms of service/i,
  /i agree to publication/i,
  /i agree to join the study/i,
];

function renderPage(askAccountConsent?: boolean): void {
  render(
    <SiteConfigProvider initialConfig={RESEARCH_CONFIG}>
      <ProtectedRoute askAccountConsent={askAccountConsent}>
        <p>The page</p>
      </ProtectedRoute>
    </SiteConfigProvider>,
  );
}

function confirmEverything(): void {
  const region = screen.getByRole('region', { name: 'Terms of Service' });
  Object.defineProperty(region, 'scrollHeight', { configurable: true, value: 1000 });
  Object.defineProperty(region, 'clientHeight', { configurable: true, value: 200 });
  Object.defineProperty(region, 'scrollTop', { configurable: true, value: 800 });
  fireEvent.scroll(region);
  for (const name of CONFIRMATIONS) fireEvent.click(screen.getByRole('checkbox', { name }));
}

beforeEach(() => {
  user = { id: 'u-1', is_admin: false, research_consent_required: true };
  refreshUser.mockResolvedValue(true);
  logout.mockResolvedValue(undefined);
  giveResearchConsent.mockResolvedValue({ research_consent_at: '2026-12-02T10:00:00Z' });
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe('the research consent question', () => {
  it('shows the page to an account the deployment does not need to ask', () => {
    user = { id: 'u-1', is_admin: false, research_consent_required: false };
    renderPage();

    expect(screen.getByText('The page')).toBeInTheDocument();
    expect(screen.queryByRole('heading', { name: 'Account terms' })).toBeNull();
  });

  it('allows a decline but never records acceptance without the policy', async () => {
    render(
      <SiteConfigProvider initialConfig={{ ...RESEARCH_CONFIG, consentTerms: undefined }}>
        <ProtectedRoute>
          <p>The page</p>
        </ProtectedRoute>
      </SiteConfigProvider>,
    );
    expect(screen.getByRole('button', { name: 'Agree and continue' })).toBeDisabled();
    fireEvent.click(screen.getByRole('button', { name: 'Decline and sign out' }));
    await waitFor(() => expect(logout).toHaveBeenCalledOnce());
    expect(giveResearchConsent).not.toHaveBeenCalled();
  });

  it('asks an account without consent before the page, with every research confirmation', () => {
    renderPage();

    expect(screen.queryByText('The page')).toBeNull();
    expect(screen.getByRole('heading', { name: 'Account terms' })).toBeInTheDocument();
    const boxes = screen.getAllByRole('checkbox');
    expect(boxes).toHaveLength(CONFIRMATIONS.length);
    CONFIRMATIONS.forEach((name, index) => {
      expect(boxes[index]).toHaveAccessibleName(name);
      expect(boxes[index]).not.toBeChecked();
    });
    expect(screen.getByRole('button', { name: 'Join the study' })).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Decline and sign out' })).toBeEnabled();
    // Only an administrator is offered a way around it.
    expect(screen.queryByRole('link', { name: 'Open Admin' })).toBeNull();
  });

  it('leaves out a page that does not ask: Admin', () => {
    renderPage(false);

    expect(screen.getByText('The page')).toBeInTheDocument();
  });

  it('records the consent once every item is confirmed, then reads the profile again', async () => {
    renderPage();

    confirmEverything();
    const agree = screen.getByRole('button', { name: 'Join the study' });
    expect(agree).toBeEnabled();
    fireEvent.click(agree);

    await waitFor(() => expect(refreshUser).toHaveBeenCalledOnce());
    expect(giveResearchConsent).toHaveBeenCalledOnce();
    expect(logout).not.toHaveBeenCalled();
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('signs the account out when it declines, recording nothing', async () => {
    renderPage();

    fireEvent.click(screen.getByRole('button', { name: 'Decline and sign out' }));

    await waitFor(() => expect(logout).toHaveBeenCalledOnce());
    expect(giveResearchConsent).not.toHaveBeenCalled();
  });

  it('shows a failure and keeps asking', async () => {
    giveResearchConsent.mockRejectedValueOnce(new Error('Database not available'));
    renderPage();

    confirmEverything();
    fireEvent.click(screen.getByRole('button', { name: 'Join the study' }));

    expect(await screen.findByRole('alert')).toHaveTextContent('Database not available');
    expect(refreshUser).not.toHaveBeenCalled();
    expect(screen.getByRole('heading', { name: 'Account terms' })).toBeInTheDocument();
  });

  it('reads the profile again when the deployment stopped asking meanwhile (409)', async () => {
    // Turned off in Admin while the question was open: the profile now says
    // no consent is asked, and reading it takes the question down.
    giveResearchConsent.mockRejectedValueOnce(
      new APIError('CONFLICT', 'This deployment does not ask for research consent.', 409),
    );
    renderPage();

    confirmEverything();
    fireEvent.click(screen.getByRole('button', { name: 'Join the study' }));

    await waitFor(() => expect(refreshUser).toHaveBeenCalledOnce());
  });

  it('tells an administrator that Admin stays open without agreeing', () => {
    user = { id: 'u-admin', is_admin: true, research_consent_required: true };
    renderPage();

    expect(screen.getByRole('link', { name: 'Open Admin' })).toHaveAttribute(
      'href',
      '/dashboard/admin',
    );
  });
});
