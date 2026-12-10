// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { cleanup, fireEvent, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { EMPTY_CONFIG, openSettingsTab, renderSettings } from './settingsTabHarness';

const refreshMock = vi.fn();

vi.mock('next/navigation', () => ({
  usePathname: () => '/dashboard/admin/settings',
  useRouter: () => ({ replace: vi.fn(), refresh: refreshMock }),
}));

vi.mock('@/lib/api/admin', async () => {
  const actual = await vi.importActual<typeof import('@/lib/api/admin')>('@/lib/api/admin');
  return {
    ...actual,
    // SettingsTab's other sections read these on mount; unmocked they would
    // reach the real gateway (see vitest.setup.ts).
    listModelVisibility: vi.fn(async () => ({ models: [] })),
    listModelConcurrency: vi.fn(async () => ({ models: [] })),
    listProviderRoutes: vi.fn(async () => ({ provider_options: [], routes: [] })),
    listBatchModelLimits: vi.fn(async () => ({ default_concurrency: 4, models: [] })),
    listRoutewiseSettings: vi.fn(async () => ({ settings: [] })),
    listRouteWeights: vi.fn(async () => []),
    getAlertSnooze: vi.fn(async () => ({
      snoozed: false,
      snooze_until: null,
      seconds_remaining: 0,
    })),
    listAlertMutes: vi.fn(async () => ({ types: [] })),
    getUsageInsightsSettings: vi.fn(async () => ({
      configured: false,
      api_key_hint: null,
      model: 'gpt-4o-mini',
    })),
    listSignupAllowedDomains: vi.fn(async () => ({ domains: [] })),
    listRuntimeSettings: vi.fn(async () => ({
      settings: [
        {
          key: 'signup_require_email_verification',
          value: true,
          value_type: 'bool',
          security_relevant: false,
          default_value: true,
          description: 'Require email verification for new signups',
        },
        {
          key: 'max_concurrent_requests_per_user',
          value: 3,
          value_type: 'int',
          security_relevant: false,
          default_value: 3,
          description: 'Concurrent requests per user',
          min: 1,
          max: null,
        },
      ],
    })),
    updateRuntimeSetting: vi.fn(),
    addSignupAllowedDomain: vi.fn(),
    removeSignupAllowedDomain: vi.fn(),
  };
});

vi.mock('@/lib/api/config', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/api/config')>()),
  // The page also holds the configuration; these tests need none of it.
  getConfig: vi.fn(async () => EMPTY_CONFIG),
}));

import {
  addSignupAllowedDomain,
  listSignupAllowedDomains,
  removeSignupAllowedDomain,
  updateRuntimeSetting,
} from '@/lib/api/admin';

/** Press a button of the open confirmation. */
function confirm(label: string) {
  fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: label }));
}

const PASSWORD = 'admin-password';

/** Type the administrator's password into the open confirmation. */
function typePassword(value = PASSWORD) {
  fireEvent.change(within(screen.getByRole('dialog')).getByLabelText('Your password'), {
    target: { value },
  });
}

beforeEach(() => {
  // No answer queued by an earlier test.
  vi.mocked(updateRuntimeSetting).mockReset();
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

function saveSection(name: string) {
  fireEvent.click(screen.getByRole('button', { name: `Save changes to ${name}` }));
}

// The "required settings are missing" banner reads the server-rendered site
// configuration, and email verification decides whether SMTP is required.
describe('SettingsTab and the site configuration', () => {
  it('re-reads it after a flag changes', async () => {
    vi.mocked(updateRuntimeSetting).mockResolvedValueOnce({
      key: 'signup_require_email_verification',
      value: false,
      value_type: 'bool',
      security_relevant: false,
      default_value: true,
      description: 'Require email verification for new signups',
    });
    await renderSettings('Sign-up');

    fireEvent.click(
      await screen.findByRole('switch', { name: 'Toggle signup require email verification' }),
    );
    saveSection('Sign-up Controls');
    expect(screen.queryByRole('dialog')).toBeNull();

    await waitFor(() =>
      expect(updateRuntimeSetting).toHaveBeenCalledWith('signup_require_email_verification', false),
    );
    await waitFor(() => expect(refreshMock).toHaveBeenCalledTimes(1));
    expect(updateRuntimeSetting).toHaveBeenCalledTimes(1);
  });

  it('re-reads it after a number is saved', async () => {
    vi.mocked(updateRuntimeSetting).mockResolvedValueOnce({
      key: 'max_concurrent_requests_per_user',
      value: 5,
      value_type: 'int',
      security_relevant: false,
      default_value: 3,
      description: 'Concurrent requests per user',
      min: 1,
      max: null,
    });
    await renderSettings('Other');

    const input = await screen.findByLabelText('max_concurrent_requests_per_user value');
    fireEvent.change(input, { target: { value: '5' } });
    saveSection('Other Runtime Settings');

    await waitFor(() =>
      expect(updateRuntimeSetting).toHaveBeenCalledWith('max_concurrent_requests_per_user', 5),
    );
    await waitFor(() => expect(refreshMock).toHaveBeenCalledTimes(1));
  });

  it('edits saved values in place, and changes nothing until Save', async () => {
    await renderSettings('Sign-up');

    // Editable in place: no Edit step, and no save bar until something changes.
    const flag = await screen.findByRole('switch', {
      name: 'Toggle signup require email verification',
    });
    expect(flag).toHaveAttribute('aria-checked', 'true');
    expect(screen.queryByRole('button', { name: /^Edit / })).toBeNull();
    expect(screen.queryByRole('button', { name: /^Save changes/ })).toBeNull();

    // A switch is a draft; Discard drops it.
    fireEvent.click(flag);
    expect(flag).toHaveAttribute('aria-checked', 'false');
    expect(screen.getByRole('button', { name: 'Save changes to Sign-up Controls' })).toBeEnabled();
    fireEvent.click(screen.getByRole('button', { name: 'Discard changes to Sign-up Controls' }));
    expect(flag).toHaveAttribute('aria-checked', 'true');
    expect(screen.queryByRole('button', { name: 'Save changes to Sign-up Controls' })).toBeNull();

    const input = screen.getByLabelText('max_concurrent_requests_per_user value');
    expect(input).toHaveValue(3);
    fireEvent.change(input, { target: { value: '5' } });
    expect(screen.getByLabelText('max_concurrent_requests_per_user value')).toHaveValue(5);

    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(updateRuntimeSetting).not.toHaveBeenCalled();
  });

  it('saves a number on Enter, once, and holds the section while it saves', async () => {
    let finish!: (value: Awaited<ReturnType<typeof updateRuntimeSetting>>) => void;
    vi.mocked(updateRuntimeSetting).mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          finish = resolve;
        }),
    );
    await renderSettings('Other');

    const input = await screen.findByLabelText('max_concurrent_requests_per_user value');
    fireEvent.change(input, { target: { value: '5' } });
    fireEvent.keyDown(input, { key: 'Enter' });
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(updateRuntimeSetting).toHaveBeenCalledWith('max_concurrent_requests_per_user', 5);

    const save = screen.getByRole('button', { name: 'Save changes to Other Runtime Settings' });
    expect(save).toHaveTextContent('Saving…');
    expect(save).toBeDisabled();
    expect(input).toBeDisabled();
    fireEvent.keyDown(input, { key: 'Enter' });
    fireEvent.click(save);
    expect(updateRuntimeSetting).toHaveBeenCalledTimes(1);

    finish({
      key: 'max_concurrent_requests_per_user',
      value: 5,
      value_type: 'int',
      security_relevant: false,
      default_value: 3,
      description: 'Concurrent requests per user',
      min: 1,
      max: null,
    });
    await waitFor(() =>
      expect(
        screen.queryByRole('button', { name: 'Save changes to Other Runtime Settings' }),
      ).toBeNull(),
    );
    expect(screen.getByLabelText('max_concurrent_requests_per_user value')).toHaveValue(5);
  });

  it('refuses an out-of-range number without writing', async () => {
    await renderSettings('Other');
    const input = await screen.findByLabelText('max_concurrent_requests_per_user value');
    fireEvent.change(input, { target: { value: '0' } });
    // The bar shows for the invalid draft, with Save held back and the reason.
    expect(
      screen.getByRole('button', { name: 'Save changes to Other Runtime Settings' }),
    ).toBeDisabled();
    expect(
      screen.getByText('Correct max_concurrent_requests_per_user before saving.'),
    ).toBeVisible();
    fireEvent.keyDown(input, { key: 'Enter' });
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(updateRuntimeSetting).not.toHaveBeenCalled();
  });

  it('hides the save bar again once a change is undone by hand', async () => {
    await renderSettings('Sign-up');
    const flag = await screen.findByRole('switch', {
      name: 'Toggle signup require email verification',
    });
    fireEvent.click(flag);
    expect(screen.getByRole('button', { name: 'Save changes to Sign-up Controls' })).toBeEnabled();
    fireEvent.click(flag);
    expect(screen.queryByRole('button', { name: 'Save changes to Sign-up Controls' })).toBeNull();

    await openSettingsTab('Other');
    const input = screen.getByLabelText('max_concurrent_requests_per_user value');
    fireEvent.change(input, { target: { value: '5' } });
    expect(screen.getByText('1 unsaved change')).toBeVisible();
    fireEvent.change(input, { target: { value: '3' } });
    expect(
      screen.queryByRole('button', { name: 'Save changes to Other Runtime Settings' }),
    ).toBeNull();
    expect(updateRuntimeSetting).not.toHaveBeenCalled();
  });

  it('leaves it alone when the change is refused, keeping the draft and saying why', async () => {
    vi.mocked(updateRuntimeSetting).mockRejectedValueOnce(new Error('forbidden'));
    await renderSettings('Sign-up');

    fireEvent.click(
      await screen.findByRole('switch', { name: 'Toggle signup require email verification' }),
    );
    saveSection('Sign-up Controls');

    expect(await screen.findByRole('alert')).toHaveTextContent(
      'signup_require_email_verification could not be saved: forbidden',
    );
    expect(screen.getByRole('button', { name: 'Save changes to Sign-up Controls' })).toBeEnabled();
    expect(refreshMock).not.toHaveBeenCalled();
    expect(
      screen.getByRole('switch', { name: 'Toggle signup require email verification' }),
    ).toHaveAttribute('aria-checked', 'false');
  });
});

describe('SettingsTab signup allowlist', () => {
  it('adds a domain from the form opened by Add domain, once the administrator confirms', async () => {
    vi.mocked(addSignupAllowedDomain).mockResolvedValue(undefined as never);
    await renderSettings(/^Sign-up/);

    // No input until Add domain is chosen.
    expect(screen.queryByLabelText('Domain to add')).toBeNull();
    fireEvent.click(await screen.findByRole('button', { name: 'Add domain' }));
    fireEvent.change(screen.getByLabelText('Domain to add'), {
      target: { value: '*.partner.example' },
    });
    expect(addSignupAllowedDomain).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: 'Add domain' }));

    // The domain decides who is approved without review: it is confirmed first.
    const dialog = screen.getByRole('dialog', {
      name: 'Add *.partner.example to the signup allowlist?',
    });
    expect(dialog).toHaveTextContent('It is the first allowed domain');
    confirm('Add');
    expect(await within(dialog).findByText('Enter your password to add the domain.')).toBeVisible();
    expect(addSignupAllowedDomain).not.toHaveBeenCalled();

    typePassword();
    confirm('Add');
    await waitFor(() =>
      expect(addSignupAllowedDomain).toHaveBeenCalledWith('*.partner.example', PASSWORD),
    );
    expect(addSignupAllowedDomain).toHaveBeenCalledTimes(1);
    await waitFor(() => expect(screen.queryByLabelText('Domain to add')).toBeNull());
    expect(await screen.findByText('Added wildcard *.partner.example.')).toBeInTheDocument();
  });

  it('keeps the typed domain and says why when adding it fails, and adds it on a retry', async () => {
    vi.mocked(addSignupAllowedDomain)
      .mockRejectedValueOnce(new Error('Domain already listed'))
      .mockResolvedValueOnce(undefined as never);
    await renderSettings(/^Sign-up/);

    fireEvent.click(await screen.findByRole('button', { name: 'Add domain' }));
    fireEvent.change(screen.getByLabelText('Domain to add'), {
      target: { value: 'partner.example' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Add domain' }));
    typePassword();
    confirm('Add');

    // The confirmation stays open with the reason, and the domain stays typed.
    expect(await within(screen.getByRole('dialog')).findByRole('alert')).toHaveTextContent(
      'Domain already listed',
    );
    expect(screen.getByLabelText('Domain to add')).toHaveValue('partner.example');

    confirm('Add');
    await waitFor(() => expect(screen.queryByLabelText('Domain to add')).toBeNull());
    expect(addSignupAllowedDomain).toHaveBeenCalledTimes(2);
    expect(screen.queryByRole('dialog')).toBeNull();
  });

  it('removes a domain only after a confirmation naming it', async () => {
    vi.mocked(listSignupAllowedDomains).mockResolvedValue({
      domains: [
        { domain: 'acme.example', is_wildcard: false, created_at: null },
        { domain: 'partner.example', is_wildcard: true, created_at: null },
      ],
    } as never);
    vi.mocked(removeSignupAllowedDomain).mockResolvedValue(undefined as never);
    await renderSettings(/^Sign-up/);

    fireEvent.click(await screen.findByRole('button', { name: 'Remove acme.example' }));
    const dialog = screen.getByRole('dialog', {
      name: 'Remove acme.example from the signup allowlist?',
    });
    expect(dialog).toHaveTextContent(
      'Future signups from acme.example will require admin approval.',
    );
    fireEvent.click(within(dialog).getByRole('button', { name: 'Cancel' }));
    expect(removeSignupAllowedDomain).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole('button', { name: 'Remove acme.example' }));
    confirm('Remove');
    expect(
      await within(screen.getByRole('dialog')).findByText(
        'Enter your password to remove the domain.',
      ),
    ).toBeVisible();
    expect(removeSignupAllowedDomain).not.toHaveBeenCalled();

    typePassword();
    confirm('Remove');
    await waitFor(() =>
      expect(removeSignupAllowedDomain).toHaveBeenCalledWith('acme.example', false, PASSWORD),
    );
    expect(removeSignupAllowedDomain).toHaveBeenCalledTimes(1);
  });

  it('says that removing the last domain approves every signup', async () => {
    vi.mocked(listSignupAllowedDomains).mockResolvedValue({
      domains: [{ domain: 'acme.example', is_wildcard: false, created_at: null }],
    } as never);
    await renderSettings(/^Sign-up/);

    fireEvent.click(await screen.findByRole('button', { name: 'Remove acme.example' }));
    const dialog = screen.getByRole('dialog', {
      name: 'Remove acme.example from the signup allowlist?',
    });
    expect(dialog).toHaveTextContent(
      'With the list empty, every signup is approved automatically.',
    );
    expect(dialog).not.toHaveTextContent('will require admin approval');
    fireEvent.click(within(dialog).getByRole('button', { name: 'Cancel' }));
    expect(removeSignupAllowedDomain).not.toHaveBeenCalled();
  });
});

describe('SettingsTab feedback', () => {
  it('shows a change’s result above the cards, not inside one of them', async () => {
    vi.mocked(updateRuntimeSetting).mockResolvedValueOnce({
      key: 'signup_require_email_verification',
      value: false,
      value_type: 'bool',
      security_relevant: false,
      default_value: true,
      description: 'Require email verification for new signups',
    });
    await renderSettings('Sign-up');

    // A flag change is a draft; its result shows once it is saved.
    fireEvent.click(
      await screen.findByRole('switch', { name: 'Toggle signup require email verification' }),
    );
    saveSection('Sign-up Controls');

    const message = await screen.findByText('signup_require_email_verification disabled');
    const feedback = message.closest('[role="status"]') as HTMLElement;
    expect(feedback).not.toBeNull();
    // It floats over the sections, so it must not swallow clicks meant for them.
    expect(feedback.closest('.pointer-events-none')).not.toBeNull();
    expect(feedback.closest('section')).toBeNull();
    for (const name of ['Sign-up Controls']) {
      expect(feedback.compareDocumentPosition(screen.getByRole('region', { name }))).toBe(
        Node.DOCUMENT_POSITION_FOLLOWING,
      );
    }
    // The Other Runtime Settings section is on another tab; it is in the page too.
    expect(feedback.compareDocumentPosition(document.getElementById('settings-other')!)).toBe(
      Node.DOCUMENT_POSITION_FOLLOWING,
    );
  });
});
