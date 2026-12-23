// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type { ConfigEntry, ConfigResponse } from '@/lib/api/config';
import { APIError } from '@/lib/utils/errors';

const refreshMock = vi.fn();
const navigateToMock = vi.fn();

vi.mock('next/navigation', () => ({
  useRouter: () => ({ refresh: refreshMock, replace: vi.fn(), push: vi.fn() }),
  usePathname: () => '/dashboard/admin/settings',
}));

vi.mock('@/lib/api/config', () => ({
  getConfig: vi.fn(),
  patchConfig: vi.fn(),
  resetConfigKey: vi.fn(),
  exportConfigBackup: vi.fn(),
  previewConfigRestore: vi.fn(),
  restoreConfigBackup: vi.fn(),
  testAlertNotification: vi.fn(),
  testEmailDelivery: vi.fn(),
  restartBackend: vi.fn(),
  waitForBackendRestart: vi.fn(),
  getLiveConfigStatus: vi.fn(),
}));

vi.mock('@/lib/utils/navigation', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/utils/navigation')>()),
  navigateTo: (url: string) => navigateToMock(url),
}));

vi.mock('react-hot-toast', () => ({
  default: { success: vi.fn(), error: vi.fn() },
}));

/** The administrator's single sign-on confirmation; none unless a test sets one. */
const adminSso = vi.hoisted(() => ({
  current: null as null | {
    provider: { id: string; name: string };
    purpose: 'admin_action';
    confirmed: boolean;
    draft: string | null;
    settle: (error?: unknown) => void;
    returnTo: string;
    userId: string;
  },
}));
vi.mock('@/components/features/admin/confirm/adminSsoReauth', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/components/features/admin/confirm/adminSsoReauth')>()),
  useAdminSsoReauth: () => adminSso.current,
  useSpendAdminSso:
    () =>
    async <T,>(write: () => Promise<T>): Promise<T> => {
      try {
        const result = await write();
        adminSso.current?.settle();
        return result;
      } catch (error) {
        adminSso.current?.settle(error);
        throw error;
      }
    },
}));

import {
  exportConfigBackup,
  getConfig,
  getLiveConfigStatus,
  patchConfig,
  previewConfigRestore,
  resetConfigKey,
  restoreConfigBackup,
  testAlertNotification,
  testEmailDelivery,
  restartBackend,
  waitForBackendRestart,
} from '@/lib/api/config';
import toast from 'react-hot-toast';

import type { ConfigSectionSplit } from '@/components/features/configuration/configDrafts';

import {
  AddVariableControl,
  ConfigCategorySection,
  ConfigurationBackupSection,
  ConfigurationFilters,
  ConfigurationNotices,
  useConfigurationEditor,
} from './ConfigurationEditor';

/**
 * Every part of the editor, with every category one after another. Admin →
 * Settings spreads the same parts over its sub-tabs; how it places them is
 * tested with the page.
 */
function Editor({ initialMissingOnly }: { initialMissingOnly?: boolean }) {
  const editor = useConfigurationEditor({ initialMissingOnly });
  return (
    <>
      <ConfigurationNotices editor={editor} />
      {editor.config ? <ConfigurationFilters editor={editor} /> : null}
      <AddVariableControl editor={editor} />
      {editor.groups.map((group) => (
        <ConfigCategorySection key={group.id} editor={editor} categoryId={group.id} />
      ))}
      <ConfigurationBackupSection editor={editor} />
      {editor.backupConfirmation.dialog}
    </>
  );
}

/** Some settings of a category as a section of their own, the way Admin → Settings lists its tuning. */
function advancedSplit(category: string, keys: string[]): ConfigSectionSplit {
  return {
    id: `${category}:advanced`,
    category,
    keys: new Set(keys),
    label: (categoryLabel) => `${categoryLabel} (advanced)`,
  };
}

// Constants, as the editor takes them.
const NETWORK_SPLIT = [advancedSplit('network', ['CORS_ALLOWED_ORIGINS'])];
const ALERTS_SPLIT = [advancedSplit('alerts', ['FAILED_REQUEST_ALERT_THRESHOLD'])];

/** The editor's sections, with some settings split from their category. */
function SplitEditor({ sections }: { sections: readonly ConfigSectionSplit[] }) {
  const editor = useConfigurationEditor({ sections });
  return (
    <>
      {editor.config ? <ConfigurationFilters editor={editor} /> : null}
      {editor.groups.map((group) => (
        <ConfigCategorySection key={group.id} editor={editor} categoryId={group.id} />
      ))}
    </>
  );
}

/** What a misbehaving backend might leak; the page must never show it. */
const LEAKED_SECRET = 'sk-live-should-never-render';

/** When a stored row was written. */
const STORED_AT = '2026-10-01T12:00:00Z';

function entry(overrides: Partial<ConfigEntry>): ConfigEntry {
  const source = overrides.source ?? 'database';
  return {
    key: 'SETTING',
    category: 'general',
    description: '',
    type: 'str',
    secret: false,
    required: false,
    missing: false,
    is_set: true,
    value: '',
    default: null,
    source,
    restart_required: false,
    pending_restart: false,
    environment_ignored: false,
    immutable: false,
    setup: false,
    custom: false,
    invalid: null,
    used_by: [],
    // A value in force from the database is a row, written at some time.
    updated_at: source === 'database' ? STORED_AT : null,
    updated_by: null,
    locked: false,
    choices: [],
    case_sensitive: false,
    applies_when: null,
    one_time: false,
    origin: 'static',
    security_relevant: false,
    document: false,
    group: null,
    apply_mode: 'live',
    ...overrides,
  };
}

function makeConfig(overrides: Partial<ConfigResponse> = {}): ConfigResponse {
  return {
    categories: [
      { id: 'email', label: 'Email (SMTP)', description: 'Outgoing mail.' },
      { id: 'network', label: 'Network', description: 'Proxies and CORS.' },
      { id: 'providers', label: 'Providers', description: 'Model credentials.' },
      { id: 'security', label: 'Security', description: 'Secrets.' },
    ],
    entries: [
      entry({
        key: 'SMTP_PASSWORD',
        category: 'email',
        description: 'SMTP password.',
        secret: true,
        value: LEAKED_SECRET,
        environment_ignored: true,
      }),
      entry({ key: 'SMTP_PORT', category: 'email', type: 'int', value: 25, default: 587 }),
      entry({
        key: 'SMTP_HOST',
        category: 'email',
        required: true,
        missing: true,
        is_set: false,
        value: null,
        source: 'default',
      }),
      entry({ key: 'TRUST_PROXY_HEADERS', category: 'network', type: 'bool', value: false }),
      entry({
        key: 'CORS_ALLOWED_ORIGINS',
        category: 'network',
        type: 'list',
        value: 'https://a.test',
        restart_required: true,
        apply_mode: 'restart',
        pending_restart: true,
        invalid: 'not a valid origin: ftp://b.test',
      }),
      entry({
        key: 'ZAI_API_KEY',
        category: 'providers',
        secret: true,
        required: true,
        missing: true,
        is_set: false,
        value: null,
        source: 'default',
        used_by: ['glm-4.6'],
      }),
      entry({
        key: 'API_KEY_SECRET',
        category: 'security',
        secret: true,
        immutable: true,
        locked: true,
        // Locked, and leaked by the same misbehaving backend.
        value: LEAKED_SECRET,
        default: LEAKED_SECRET,
        source: 'database',
      }),
    ],
    missing: ['SMTP_HOST', 'ZAI_API_KEY'],
    pending_restart: ['CORS_ALLOWED_ORIGINS'],
    restart_supported: true,
    source_version: null,
    saved_version: null,
    groups: [],
    ...overrides,
  };
}

function section(name: string): HTMLElement {
  return screen.getByRole('region', { name });
}

async function renderTab(config = makeConfig(), props: { initialMissingOnly?: boolean } = {}) {
  vi.mocked(getConfig).mockResolvedValue(config);
  render(<Editor {...props} />);
  await screen.findByRole('region', { name: 'Email (SMTP)' });
}

beforeEach(() => {
  vi.mocked(testAlertNotification).mockResolvedValue({
    channel: 'slack',
    sent: true,
    test_id: 'test-123',
  });
  vi.mocked(patchConfig).mockImplementation(async () => makeConfig());
  vi.mocked(resetConfigKey).mockImplementation(async () => makeConfig());
  vi.mocked(restartBackend).mockResolvedValue({ restarting: true, instance: 'old-process' });
  vi.mocked(waitForBackendRestart).mockResolvedValue('restarted');
});

const SLACK_WEBHOOK = 'https://hooks.slack.com/services/test/example/token';
const WECOM_WEBHOOK = 'https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=test-example';

function alertConfig(setKeys: string[] = ['SLACK_ALERTS_WEBHOOK_URL']): ConfigResponse {
  const base = makeConfig();
  return {
    ...base,
    categories: [
      ...base.categories,
      { id: 'alerts', label: 'Alerts', description: 'Backend alerting.' },
    ],
    entries: [
      ...base.entries,
      ...['SLACK_ALERTS_WEBHOOK_URL', 'SLACK_WEBHOOK_URL', 'WECOM_ALERTS_WEBHOOK_URL'].map((key) =>
        entry({
          key,
          category: 'alerts',
          secret: true,
          value: LEAKED_SECRET,
          is_set: setKeys.includes(key),
          restart_required: true,
          apply_mode: 'restart',
        }),
      ),
      entry({ key: 'ALERTS_ENABLED', category: 'alerts', type: 'bool', value: true }),
    ],
  };
}

/** Save a category's unsaved changes: the click writes them. */
function save(name: string) {
  fireEvent.click(screen.getByRole('button', { name: `Save changes to ${name}` }));
}

/** The category's Save, while its bar is up. */
function saveButton(name: string) {
  return screen.queryByRole('button', { name: `Save changes to ${name}` });
}

function chooseAlertChannel(label: 'None' | 'Slack' | 'WeCom') {
  fireEvent.click(screen.getByRole('combobox', { name: 'Notification channel' }));
  fireEvent.click(screen.getByRole('option', { name: label }));
}

describe('alert notification channel', () => {
  it('infers Slack and shows only its friendly, write-only webhook field', async () => {
    await renderTab(alertConfig());
    const alerts = within(section('Alerts'));
    // Editable in place: the channel is offered, and the saved webhook says only that it is set.
    expect(alerts.getByRole('combobox', { name: 'Notification channel' })).toHaveTextContent(
      'Slack',
    );
    expect(alerts.getByLabelText('Slack webhook URL')).toHaveTextContent('Set');
    expect(alerts.getByRole('button', { name: 'Replace Slack webhook URL' })).toBeEnabled();
    expect(alerts.queryByRole('button', { name: /changes to Alerts$/ })).not.toBeInTheDocument();
    expect(alerts.queryByLabelText('WeCom webhook URL')).not.toBeInTheDocument();
    expect(alerts.queryByText('SLACK_WEBHOOK_URL')).not.toBeInTheDocument();
    expect(alerts.queryByText('WECOM_ALERTS_WEBHOOK_URL')).not.toBeInTheDocument();
    expect(document.body.innerHTML).not.toContain(LEAKED_SECRET);
  });

  it('does not clear the current channel when the chosen replacement is empty', async () => {
    await renderTab(alertConfig());
    chooseAlertChannel('WeCom');
    save('Alerts');
    expect(patchConfig).not.toHaveBeenCalled();
    expect(screen.getByText('Enter a webhook URL before saving this channel.')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Send test notification' })).toBeDisabled();
  });

  it('keeps environment, invalid and lock notices in the compact webhook field', async () => {
    const config = alertConfig();
    config.entries = config.entries.map((item) =>
      item.key === 'SLACK_ALERTS_WEBHOOK_URL'
        ? {
            ...item,
            environment_ignored: true,
            invalid: 'The saved webhook was rejected.',
            locked: true,
          }
        : item,
    );
    await renderTab(config);
    const alerts = within(section('Alerts'));
    expect(alerts.getByText(/The environment also sets this variable/)).toBeInTheDocument();
    expect(alerts.getByText(/The stored value could not be applied/)).toBeInTheDocument();
    expect(alerts.getByText(/cannot be changed once set/)).toBeInTheDocument();
    expect(
      alerts.queryByRole('button', { name: 'Replace Slack webhook URL' }),
    ).not.toBeInTheDocument();
    expect(document.body.innerHTML).not.toContain(LEAKED_SECRET);
  });

  it('turns notifications off by clearing every URL including the legacy fallback', async () => {
    await renderTab(alertConfig(['SLACK_WEBHOOK_URL']));
    chooseAlertChannel('None');
    expect(screen.queryByLabelText('Slack webhook URL')).not.toBeInTheDocument();
    expect(
      screen.queryByRole('button', { name: 'Send test notification' }),
    ).not.toBeInTheDocument();
    save('Alerts');
    await waitFor(() =>
      expect(patchConfig).toHaveBeenCalledWith({
        values: {
          SLACK_ALERTS_WEBHOOK_URL: '',
          SLACK_WEBHOOK_URL: '',
          WECOM_ALERTS_WEBHOOK_URL: '',
        },
      }),
    );
  });

  it('discards hidden credential drafts when switching and restores saved selection on Discard', async () => {
    await renderTab(alertConfig());
    chooseAlertChannel('WeCom');
    fireEvent.change(screen.getByLabelText('WeCom webhook URL'), {
      target: { value: WECOM_WEBHOOK },
    });
    chooseAlertChannel('Slack');
    chooseAlertChannel('WeCom');
    expect(screen.getByLabelText('WeCom webhook URL')).toHaveValue('');
    fireEvent.click(
      within(section('Alerts')).getByRole('button', { name: 'Discard changes to Alerts' }),
    );
    expect(screen.getByRole('combobox', { name: 'Notification channel' })).toHaveTextContent(
      'Slack',
    );
    expect(screen.getByLabelText('Slack webhook URL')).toHaveTextContent('Set');
    expect(
      screen.queryByRole('button', { name: 'Save changes to Alerts' }),
    ).not.toBeInTheDocument();
    expect(patchConfig).not.toHaveBeenCalled();
  });

  it('preserves channel drafts through filtering and saves hidden category changes together', async () => {
    await renderTab(alertConfig());
    fireEvent.click(screen.getByRole('switch', { name: 'ALERTS_ENABLED' }));
    chooseAlertChannel('WeCom');
    fireEvent.change(screen.getByLabelText('WeCom webhook URL'), {
      target: { value: WECOM_WEBHOOK },
    });
    fireEvent.change(screen.getByLabelText('Search settings'), { target: { value: 'webhook' } });
    expect(screen.queryByRole('switch', { name: 'ALERTS_ENABLED' })).not.toBeInTheDocument();
    save('Alerts');
    await waitFor(() =>
      expect(patchConfig).toHaveBeenCalledWith({
        values: {
          ALERTS_ENABLED: false,
          SLACK_ALERTS_WEBHOOK_URL: '',
          SLACK_WEBHOOK_URL: '',
          WECOM_ALERTS_WEBHOOK_URL: WECOM_WEBHOOK,
        },
      }),
    );
  });

  it('tests a saved URL pending restart without fetching or returning the secret', async () => {
    const config = alertConfig(['WECOM_ALERTS_WEBHOOK_URL']);
    config.entries = config.entries.map((item) =>
      item.key === 'WECOM_ALERTS_WEBHOOK_URL' ? { ...item, pending_restart: true } : item,
    );
    config.pending_restart = ['WECOM_ALERTS_WEBHOOK_URL'];
    vi.mocked(testAlertNotification).mockResolvedValueOnce({
      channel: 'wecom',
      sent: true,
      test_id: 'test-wecom',
    });
    await renderTab(config);
    expect(within(section('Alerts')).getAllByText('Pending restart').length).toBeGreaterThan(0);
    fireEvent.click(screen.getByRole('button', { name: 'Send test notification' }));
    await waitFor(() => expect(testAlertNotification).toHaveBeenCalledWith({ channel: 'wecom' }));
    expect(
      await screen.findByText('Test sent. Check your WeCom channel for test-wecom.'),
    ).toBeInTheDocument();
    expect(patchConfig).not.toHaveBeenCalled();
    expect(document.body.innerHTML).not.toContain(LEAKED_SECRET);
  });

  it('uses the same trimmed webhook URL when testing and saving a replacement', async () => {
    await renderTab(alertConfig());
    fireEvent.click(screen.getByRole('button', { name: 'Replace Slack webhook URL' }));
    fireEvent.change(screen.getByLabelText('Slack webhook URL'), {
      target: { value: `  ${SLACK_WEBHOOK}  ` },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Send test notification' }));
    await screen.findByText('Test sent. Check your Slack channel for test-123.');
    expect(testAlertNotification).toHaveBeenCalledWith({
      channel: 'slack',
      webhook_url: SLACK_WEBHOOK,
    });
    save('Alerts');
    await waitFor(() =>
      expect(patchConfig).toHaveBeenCalledWith({
        values: {
          SLACK_ALERTS_WEBHOOK_URL: SLACK_WEBHOOK,
          WECOM_ALERTS_WEBHOOK_URL: '',
        },
      }),
    );
  });

  it('sends a test on the click, with no confirmation, and saves nothing', async () => {
    await renderTab(alertConfig());
    fireEvent.click(screen.getByRole('button', { name: 'Send test notification' }));
    expect(screen.queryByRole('dialog')).toBeNull();
    await screen.findByText('Test sent. Check your Slack channel for test-123.');
    expect(testAlertNotification).toHaveBeenCalledTimes(1);
    expect(testAlertNotification).toHaveBeenCalledWith({ channel: 'slack' });
    expect(patchConfig).not.toHaveBeenCalled();
  });

  it('explains test rate limiting without echoing the backend response', async () => {
    vi.mocked(testAlertNotification).mockRejectedValueOnce(
      new APIError('RATE_LIMIT_EXCEEDED', LEAKED_SECRET, 429),
    );
    await renderTab(alertConfig());
    fireEvent.click(screen.getByRole('button', { name: 'Send test notification' }));
    expect(
      await screen.findByText(
        'Test notifications are temporarily limited. Wait a few seconds and try again.',
      ),
    ).toBeInTheDocument();
    expect(document.body.innerHTML).not.toContain(LEAKED_SECRET);
  });

  it('shows a safe failure without echoing a rejected secret', async () => {
    vi.mocked(testAlertNotification).mockRejectedValueOnce(
      new APIError('DELIVERY_FAILED', `Failed: ${LEAKED_SECRET}`, 502),
    );
    await renderTab(alertConfig());
    fireEvent.click(screen.getByRole('button', { name: 'Send test notification' }));
    expect(
      await screen.findByText('The test could not be sent. Check the webhook URL and try again.'),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Test sent/)).not.toBeInTheDocument();
    expect(document.body.innerHTML).not.toContain(LEAKED_SECRET);
  });

  it('tells the administrator to retry a 503 instead of blaming the webhook', async () => {
    vi.mocked(testAlertNotification).mockRejectedValueOnce(
      new APIError('HTTP_503', 'Could not read the saved webhook; retry the test', 503),
    );
    await renderTab(alertConfig());
    fireEvent.click(screen.getByRole('button', { name: 'Send test notification' }));
    expect(
      await screen.findByText(
        'The saved webhook could not be read. This is a backend problem, not the address; try again in a moment.',
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Check the webhook URL/)).not.toBeInTheDocument();
  });

  it('repeats the backend reason for a rejected draft address without echoing it', async () => {
    vi.mocked(testAlertNotification).mockRejectedValueOnce(
      new APIError('HTTP_400', 'Enter a valid WeCom incoming webhook URL', 400),
    );
    await renderTab(alertConfig());
    fireEvent.click(screen.getByRole('button', { name: 'Send test notification' }));
    expect(await screen.findByText('Enter a valid WeCom incoming webhook URL')).toBeInTheDocument();
    expect(document.body.innerHTML).not.toContain(LEAKED_SECRET);
  });

  it('does not offer Reset for a channel that never had a stored row', async () => {
    // No row at all: the value comes from the environment or the default, so
    // there is nothing to remove. Only a database row earns a Reset.
    const config = alertConfig();
    config.entries = config.entries.map((item) =>
      item.key === 'WECOM_ALERTS_WEBHOOK_URL'
        ? { ...item, is_set: false, value: null, source: 'default', updated_at: null }
        : item,
    );
    await renderTab(config);
    const alerts = within(section('Alerts'));
    expect(alerts.queryByRole('button', { name: 'Reset WECOM_ALERTS_WEBHOOK_URL' })).toBeNull();
  });

  it('does not offer Reset before the save that empties a channel', async () => {
    await renderTab(alertConfig(['SLACK_ALERTS_WEBHOOK_URL']));
    chooseAlertChannel('None');
    const alerts = within(section('Alerts'));
    expect(alerts.queryByRole('button', { name: 'Reset SLACK_ALERTS_WEBHOOK_URL' })).toBeNull();
  });
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe('editing in place', () => {
  it('offers every category for editing at once, with no Edit step and no save bar until a change', async () => {
    await renderTab(
      makeConfig({
        entries: [
          entry({ key: 'SMTP_HOST', category: 'email', value: 'smtp.example.test' }),
          entry({ key: 'SMTP_PORT', category: 'email', type: 'int', value: 25 }),
          entry({ key: 'SMTP_USERNAME', category: 'email', value: 'mailer' }),
          entry({ key: 'SMTP_PASSWORD', category: 'email', secret: true, value: LEAKED_SECRET }),
          entry({ key: 'TRUST_PROXY_HEADERS', category: 'network', type: 'bool', value: true }),
          entry({ key: 'FEATHERLESS_BASE_URL', category: 'providers', value: 'https://a.test' }),
        ],
        missing: [],
        pending_restart: [],
      }),
    );

    expect(screen.getByLabelText('SMTP_HOST')).toHaveValue('smtp.example.test');
    expect(screen.getByLabelText('SMTP_PORT')).toHaveValue(25);
    expect(screen.getByLabelText('SMTP_USERNAME')).toHaveValue('mailer');
    expect(screen.getByLabelText('SMTP_PASSWORD')).toHaveTextContent('Set');
    expect(screen.getByRole('button', { name: 'Replace SMTP_PASSWORD' })).toBeEnabled();
    expect(screen.getByRole('switch', { name: 'TRUST_PROXY_HEADERS' })).toBeChecked();
    expect(screen.getByLabelText('FEATHERLESS_BASE_URL')).toHaveValue('https://a.test');
    expect(screen.queryByRole('button', { name: /^Edit / })).toBeNull();
    expect(screen.queryByText('Editing')).toBeNull();
    expect(screen.queryByRole('button', { name: /^(Discard|Save) changes to / })).toBeNull();
    expect(document.body.innerHTML).not.toContain(LEAKED_SECRET);

    fireEvent.change(screen.getByLabelText('SMTP_HOST'), { target: { value: 'smtp.new.test' } });
    // A bar for the changed category only, and nothing written yet.
    const email = within(section('Email (SMTP)'));
    expect(email.getByText('1 unsaved change')).toBeVisible();
    expect(email.getByRole('button', { name: 'Save changes to Email (SMTP)' })).toBeEnabled();
    expect(email.getByRole('button', { name: 'Discard changes to Email (SMTP)' })).toBeEnabled();
    expect(screen.getAllByRole('button', { name: /^Save changes to / })).toHaveLength(1);
    expect(patchConfig).not.toHaveBeenCalled();
  });

  it('holds drafts in several categories at once, and saves only the one asked', async () => {
    const saved = makeConfig();
    saved.entries = saved.entries.map((item) =>
      item.key === 'SMTP_PORT' ? { ...item, value: 587 } : item,
    );
    vi.mocked(patchConfig).mockResolvedValueOnce(saved);
    await renderTab();
    const email = within(section('Email (SMTP)'));
    const network = within(section('Network'));
    fireEvent.change(email.getByLabelText('SMTP_PORT'), { target: { value: '587' } });
    fireEvent.click(network.getByRole('switch', { name: 'TRUST_PROXY_HEADERS' }));
    fireEvent.change(network.getByLabelText('CORS_ALLOWED_ORIGINS'), {
      target: { value: 'https://b.test' },
    });
    expect(email.getByText('1 unsaved change')).toBeVisible();
    expect(network.getByText('2 unsaved changes')).toBeVisible();

    save('Email (SMTP)');
    // Its bar goes once the save is written.
    await waitFor(() => expect(saveButton('Email (SMTP)')).toBeNull());
    expect(patchConfig).toHaveBeenCalledTimes(1);
    expect(patchConfig).toHaveBeenCalledWith({ values: { SMTP_PORT: 587 } });
    expect(email.getByLabelText('SMTP_PORT')).toHaveValue(587);
    // Network's drafts outlive the other category's save, still unsaved.
    expect(network.getByRole('switch', { name: 'TRUST_PROXY_HEADERS' })).toBeChecked();
    expect(network.getByLabelText('CORS_ALLOWED_ORIGINS')).toHaveValue('https://b.test');
    expect(network.getByText('2 unsaved changes')).toBeVisible();

    save('Network');
    await waitFor(() => expect(patchConfig).toHaveBeenCalledTimes(2));
    expect(patchConfig).toHaveBeenLastCalledWith({
      values: { TRUST_PROXY_HEADERS: true, CORS_ALLOWED_ORIGINS: 'https://b.test' },
    });
  });

  it('writes once, on Save, and then shows the saved values', async () => {
    const saved = makeConfig();
    saved.entries = saved.entries.map((item) =>
      item.key === 'SMTP_PORT' ? { ...item, value: 587 } : item,
    );
    vi.mocked(patchConfig).mockResolvedValueOnce(saved);
    await renderTab();
    fireEvent.change(screen.getByLabelText('SMTP_PORT'), { target: { value: '587' } });
    expect(patchConfig).not.toHaveBeenCalled();

    const button = screen.getByRole('button', { name: 'Save changes to Email (SMTP)' });
    fireEvent.click(button);
    fireEvent.click(button);
    expect(screen.queryByRole('dialog')).toBeNull();

    await waitFor(() => expect(saveButton('Email (SMTP)')).toBeNull());
    expect(patchConfig).toHaveBeenCalledTimes(1);
    expect(patchConfig).toHaveBeenCalledWith({ values: { SMTP_PORT: 587 } });
    // The saved value, with nothing left unsaved.
    expect(screen.getByLabelText('SMTP_PORT')).toHaveValue(587);
    expect(screen.queryByRole('button', { name: 'Save changes to Email (SMTP)' })).toBeNull();
  });

  it('holds every save, its Discard and its fields while a save is in flight', async () => {
    let finish!: (value: ConfigResponse) => void;
    vi.mocked(patchConfig).mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          finish = resolve;
        }),
    );
    await renderTab();
    fireEvent.change(screen.getByLabelText('SMTP_PORT'), { target: { value: '587' } });
    fireEvent.click(screen.getByRole('switch', { name: 'TRUST_PROXY_HEADERS' }));
    save('Email (SMTP)');

    const saving = screen.getByRole('button', { name: 'Save changes to Email (SMTP)' });
    expect(saving).toHaveTextContent('Saving…');
    expect(saving).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Discard changes to Email (SMTP)' })).toBeDisabled();
    expect(screen.getByLabelText('SMTP_PORT')).toBeDisabled();
    fireEvent.click(saving);
    fireEvent.submit(saving.closest('form') as HTMLFormElement);
    // One save at a time: another category waits too, with its drafts kept.
    expect(screen.getByRole('button', { name: 'Save changes to Network' })).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Discard changes to Network' })).toBeDisabled();
    fireEvent.submit(
      screen
        .getByRole('switch', { name: 'TRUST_PROXY_HEADERS' })
        .closest('form') as HTMLFormElement,
    );
    expect(patchConfig).toHaveBeenCalledTimes(1);

    finish(makeConfig());
    await waitFor(() => expect(saveButton('Email (SMTP)')).toBeNull());
    expect(patchConfig).toHaveBeenCalledTimes(1);
    expect(screen.getByRole('button', { name: 'Save changes to Network' })).toBeEnabled();
    expect(screen.getByRole('switch', { name: 'TRUST_PROXY_HEADERS' })).toBeChecked();
  });

  it('saves a replaced and a cleared secret together, and shows neither value', async () => {
    const config = makeConfig();
    config.entries.push(
      entry({ key: 'SMTP_API_TOKEN', category: 'email', secret: true, value: LEAKED_SECRET }),
    );
    await renderTab(config);
    fireEvent.click(screen.getByRole('button', { name: 'Replace SMTP_PASSWORD' }));
    fireEvent.change(screen.getByLabelText('SMTP_PASSWORD'), {
      target: { value: 'typed-new-secret' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Clear SMTP_API_TOKEN' }));
    save('Email (SMTP)');

    await waitFor(() =>
      expect(patchConfig).toHaveBeenCalledWith({
        values: { SMTP_PASSWORD: 'typed-new-secret', SMTP_API_TOKEN: '' },
      }),
    );
    await waitFor(() => expect(saveButton('Email (SMTP)')).toBeNull());
    expect(screen.queryByDisplayValue('typed-new-secret')).not.toBeInTheDocument();
    expect(document.body.innerHTML).not.toContain('typed-new-secret');
    expect(document.body.innerHTML).not.toContain(LEAKED_SECRET);
  });

  it('masks a typed secret that a refused save echoes back', async () => {
    vi.mocked(patchConfig).mockRejectedValueOnce(
      new APIError('HTTP_400', 'SMTP_PASSWORD: typed-new-secret is not accepted', 400),
    );
    await renderTab();
    fireEvent.click(screen.getByRole('button', { name: 'Replace SMTP_PASSWORD' }));
    fireEvent.change(screen.getByLabelText('SMTP_PASSWORD'), {
      target: { value: 'typed-new-secret' },
    });
    save('Email (SMTP)');

    // Beside the save and on the setting it names, as the other reasons are.
    const email = within(section('Email (SMTP)'));
    expect(await email.findByText('SMTP_PASSWORD: •••• is not accepted')).toBeVisible();
    expect(email.getByText('•••• is not accepted')).toBeVisible();
    expect(document.body.textContent).not.toContain('typed-new-secret');
  });
});

describe('a section split from its category', () => {
  /** Render, and wait for the section split off, named `split`. */
  async function renderSplit(
    config: ConfigResponse,
    sections = NETWORK_SPLIT,
    split = 'Network (advanced)',
  ) {
    vi.mocked(getConfig).mockResolvedValue(config);
    render(<SplitEditor sections={sections} />);
    await screen.findByRole('region', { name: split });
  }

  it('discards only its own changes', async () => {
    await renderSplit(makeConfig());
    const network = within(section('Network'));
    const advanced = within(section('Network (advanced)'));
    fireEvent.change(advanced.getByLabelText('CORS_ALLOWED_ORIGINS'), {
      target: { value: 'https://b.test' },
    });
    fireEvent.click(network.getByRole('switch', { name: 'TRUST_PROXY_HEADERS' }));

    fireEvent.click(
      advanced.getByRole('button', { name: 'Discard changes to Network (advanced)' }),
    );

    expect(advanced.getByLabelText('CORS_ALLOWED_ORIGINS')).toHaveValue('https://a.test');
    expect(saveButton('Network (advanced)')).toBeNull();
    expect(network.getByRole('switch', { name: 'TRUST_PROXY_HEADERS' })).toBeChecked();
    expect(network.getByText('1 unsaved change')).toBeVisible();
    expect(patchConfig).not.toHaveBeenCalled();
  });

  it("shows a live group's status once, with the first section that holds its keys", async () => {
    const base = alertConfig();
    await renderSplit(
      {
        ...base,
        entries: [
          ...base.entries.map((item) =>
            item.category === 'alerts' && item.secret ? { ...item, group: 'alerts.runtime' } : item,
          ),
          entry({
            key: 'FAILED_REQUEST_ALERT_THRESHOLD',
            category: 'alerts',
            type: 'int',
            value: 200,
            group: 'alerts.runtime',
          }),
        ],
      },
      ALERTS_SPLIT,
      'Alerts (advanced)',
    );

    const statuses = screen.getAllByRole('region', { name: 'Applied configuration' });
    expect(statuses).toHaveLength(1);
    expect(section('Alerts')).toContainElement(statuses[0]);
    // The channel stays with the rest of the category; the threshold is the split's.
    expect(
      within(section('Alerts')).getByRole('combobox', { name: 'Notification channel' }),
    ).toBeInTheDocument();
    expect(
      within(section('Alerts (advanced)')).getByLabelText('FAILED_REQUEST_ALERT_THRESHOLD'),
    ).toHaveValue(200);
  });
});

describe('edit flow edge cases', () => {
  describe('a save that both changes and resets', () => {
    // TRUST_X_REAL_IP requires TRUST_PROXY_HEADERS, so turning the second off
    // is valid only once the first is reset; the backend checks each request alone.
    function trustConfig(): ConfigResponse {
      return makeConfig({
        entries: [
          entry({ key: 'SMTP_HOST', category: 'email', value: 'smtp.example.test' }),
          entry({ key: 'TRUST_PROXY_HEADERS', category: 'network', type: 'bool', value: true }),
          entry({ key: 'TRUST_X_REAL_IP', category: 'network', type: 'bool', value: true }),
        ],
        missing: [],
        pending_restart: [],
      });
    }

    async function saveTrustChange() {
      await renderTab(trustConfig());
      fireEvent.click(
        within(section('Network')).getByRole('switch', { name: 'TRUST_PROXY_HEADERS' }),
      );
      fireEvent.click(screen.getByRole('button', { name: 'Reset TRUST_X_REAL_IP' }));
      save('Network');
    }

    it('sends the value changes first, in one request, then each reset on its own', async () => {
      await saveTrustChange();

      await waitFor(() => expect(resetConfigKey).toHaveBeenCalledWith('TRUST_X_REAL_IP'));
      expect(patchConfig).toHaveBeenCalledTimes(1);
      expect(patchConfig).toHaveBeenCalledWith({ values: { TRUST_PROXY_HEADERS: false } });
      expect(vi.mocked(patchConfig).mock.invocationCallOrder[0]).toBeLessThan(
        vi.mocked(resetConfigKey).mock.invocationCallOrder[0],
      );
    });

    it('says the reset was not sent when the value change before it is refused', async () => {
      vi.mocked(patchConfig).mockRejectedValueOnce(
        new APIError(
          'HTTP_400',
          'TRUST_PROXY_HEADERS: TRUST_X_REAL_IP requires TRUST_PROXY_HEADERS; ' +
            'change TRUST_X_REAL_IP in the same save',
          400,
        ),
      );
      await saveTrustChange();

      // The category's own alert, beside its Save; the setting it names shows the reason too.
      const alerts = await within(section('Network')).findAllByRole('alert');
      const alert = alerts.find((candidate) =>
        candidate.textContent?.startsWith('TRUST_PROXY_HEADERS: '),
      );
      expect(alert).toHaveTextContent(
        'TRUST_X_REAL_IP requires TRUST_PROXY_HEADERS; change TRUST_X_REAL_IP in the same save. ' +
          'TRUST_X_REAL_IP was not reset: resets are sent after the value changes, one request ' +
          'each. If this change needs a reset, save the reset on its own first.',
      );
      expect(resetConfigKey).not.toHaveBeenCalled();
      expect(within(section('Network')).getByLabelText('TRUST_X_REAL_IP')).toHaveTextContent(
        'Reset when you save',
      );
    });
  });

  it('does not resend a channel switch that was written before a reset failed', async () => {
    const config = alertConfig(['SLACK_ALERTS_WEBHOOK_URL']);
    await renderTab(config);
    chooseAlertChannel('WeCom');
    fireEvent.change(screen.getByLabelText('WeCom webhook URL'), {
      target: { value: WECOM_WEBHOOK },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Reset ALERTS_ENABLED' }));
    vi.mocked(patchConfig).mockResolvedValueOnce(alertConfig(['WECOM_ALERTS_WEBHOOK_URL']));
    vi.mocked(resetConfigKey).mockRejectedValueOnce(
      new APIError('HTTP_503', 'The database is unavailable.', 503),
    );
    save('Alerts');
    await within(section('Alerts')).findByRole('alert');
    // Only the reset is left.
    expect(within(section('Alerts')).getByText('1 unsaved change')).toBeVisible();

    vi.mocked(resetConfigKey).mockResolvedValueOnce(alertConfig(['WECOM_ALERTS_WEBHOOK_URL']));
    save('Alerts');
    await waitFor(() => expect(resetConfigKey).toHaveBeenCalledTimes(2));
    expect(resetConfigKey).toHaveBeenLastCalledWith('ALERTS_ENABLED');
    expect(patchConfig).toHaveBeenCalledTimes(1);
  });

  it('drops a staged webhook reset when the channel changes, so the new URL is saved', async () => {
    // None is saved, and SLACK_WEBHOOK_URL keeps the empty row an earlier None wrote.
    const config = alertConfig([]);
    config.entries = config.entries.map((item) =>
      item.key === 'SLACK_WEBHOOK_URL'
        ? { ...item, is_set: false, value: null, updated_at: STORED_AT }
        : item,
    );
    await renderTab(config);
    fireEvent.click(screen.getByRole('button', { name: 'Reset SLACK_WEBHOOK_URL' }));
    chooseAlertChannel('Slack');

    const field = screen.getByLabelText('Slack webhook URL');
    expect(field.tagName).toBe('INPUT');
    fireEvent.change(field, { target: { value: SLACK_WEBHOOK } });
    save('Alerts');
    await waitFor(() =>
      expect(patchConfig).toHaveBeenCalledWith({
        values: { SLACK_WEBHOOK_URL: SLACK_WEBHOOK, WECOM_ALERTS_WEBHOOK_URL: '' },
      }),
    );
    expect(resetConfigKey).not.toHaveBeenCalled();
  });

  it('saves changes a filter hides with the rest of their category', async () => {
    await renderTab();
    fireEvent.change(screen.getByLabelText('SMTP_PORT'), { target: { value: '587' } });

    fireEvent.click(screen.getByRole('checkbox', { name: 'Missing only' }));
    expect(screen.queryByLabelText('SMTP_PORT')).toBeNull();
    expect(
      within(section('Email (SMTP)')).getByText(
        '2 settings in this category are hidden by the current filter. ' +
          'Unsaved changes to them are kept and saved with the rest.',
      ),
    ).toBeVisible();
    save('Email (SMTP)');
    await waitFor(() => expect(patchConfig).toHaveBeenCalledWith({ values: { SMTP_PORT: 587 } }));
  });

  it('counts a variable that is both edited and marked secret once', async () => {
    await renderTab(
      makeConfig({
        entries: [
          entry({ key: 'SMTP_HOST', category: 'email', value: 'smtp.example.test' }),
          entry({
            key: 'ROUTE_REGION',
            category: 'providers',
            origin: 'discovered',
            value: 'eu-west',
          }),
        ],
        missing: [],
        pending_restart: [],
      }),
    );
    fireEvent.change(screen.getByLabelText('ROUTE_REGION'), { target: { value: 'us-east' } });
    fireEvent.click(screen.getByRole('button', { name: 'Mark ROUTE_REGION as secret' }));

    expect(screen.getByText('1 unsaved change')).toBeVisible();
    // And saves both in one request.
    save('Providers');
    await waitFor(() =>
      expect(patchConfig).toHaveBeenCalledWith({
        values: { ROUTE_REGION: 'us-east' },
        secrets: { ROUTE_REGION: true },
      }),
    );
    expect(patchConfig).toHaveBeenCalledTimes(1);
  });
});

describe('secrets', () => {
  it('never renders a secret value, even one the backend sent by mistake', async () => {
    await renderTab();

    // Not as text, and not in an attribute (a value, a placeholder) either.
    expect(document.body.innerHTML).not.toContain(LEAKED_SECRET);
    expect(screen.queryByDisplayValue(LEAKED_SECRET)).not.toBeInTheDocument();
    const email = section('Email (SMTP)');
    expect(within(email).getByText('Set')).toBeInTheDocument();
    // A secret with no value is open for typing, with nothing to reveal.
    const unset = within(section('Providers')).getByLabelText('ZAI_API_KEY');
    expect(unset).toHaveAttribute('placeholder', 'Not set');
    expect(unset).toHaveValue('');
    expect(document.body.innerHTML).not.toContain(LEAKED_SECRET);
  });

  it('replaces a secret write-only: the typed value is sent once and not shown again', async () => {
    await renderTab();
    const email = section('Email (SMTP)');

    fireEvent.click(within(email).getByRole('button', { name: 'Replace SMTP_PASSWORD' }));
    const input = within(email).getByLabelText('SMTP_PASSWORD');
    expect(input).toHaveAttribute('type', 'password');
    expect(input).toHaveValue('');
    fireEvent.change(input, { target: { value: 'new-smtp-secret' } });
    fireEvent.click(within(email).getByRole('button', { name: 'Save changes to Email (SMTP)' }));

    await waitFor(() =>
      expect(patchConfig).toHaveBeenCalledWith({ values: { SMTP_PASSWORD: 'new-smtp-secret' } }),
    );
    await waitFor(() =>
      expect(screen.queryByDisplayValue('new-smtp-secret')).not.toBeInTheDocument(),
    );
    expect(refreshMock).toHaveBeenCalled();
  });

  it('clears a secret by sending the empty string', async () => {
    await renderTab();
    const email = section('Email (SMTP)');

    fireEvent.click(within(email).getByRole('button', { name: 'Clear SMTP_PASSWORD' }));
    expect(within(email).getByText('Cleared when you save')).toBeInTheDocument();
    fireEvent.click(within(email).getByRole('button', { name: 'Save changes to Email (SMTP)' }));

    await waitFor(() =>
      expect(patchConfig).toHaveBeenCalledWith({ values: { SMTP_PASSWORD: '' } }),
    );
  });

  it('offers no edit for an immutable secret that is set', async () => {
    await renderTab();
    const security = section('Security');

    expect(within(security).getByText(/cannot be changed once set/)).toBeInTheDocument();
    expect(within(security).queryByRole('button', { name: /API_KEY_SECRET/ })).toBeNull();
  });
});

describe('marking a variable secret', () => {
  const HEADER_VALUE = 'plain-header-value';

  /**
   * The usual configuration, built in, plus two stored variables: one an
   * administrator added, one found in models.yaml.
   */
  function withVariables(): ConfigResponse {
    const base = makeConfig();
    return {
      ...base,
      entries: [
        ...base.entries.map((builtIn) => ({ ...builtIn, origin: 'static' as const })),
        entry({
          key: 'MY_ROUTE_HEADER',
          category: 'providers',
          description: 'Added by an administrator for a reference in the model registry.',
          origin: 'custom',
          custom: true,
          value: HEADER_VALUE,
          restart_required: true,
          apply_mode: 'restart',
        }),
        entry({
          key: 'ROUTE_REGION',
          category: 'providers',
          description: 'Referenced by the model registry.',
          origin: 'discovered',
          value: 'eu-west',
          restart_required: true,
          apply_mode: 'restart',
          used_by: ['glm-4.6'],
        }),
      ],
    };
  }

  /** `config` once `key` is secret; `leak` keeps its value, as a buggy backend might. */
  function markedIn(config: ConfigResponse, key: string, leak = false): ConfigResponse {
    return {
      ...config,
      entries: config.entries.map((candidate) =>
        candidate.key === key
          ? { ...candidate, secret: true, value: leak ? candidate.value : null }
          : candidate,
      ),
    };
  }

  /** Stage the flag on `key` and save Providers with it. */
  function saveMarking(key: string) {
    fireEvent.click(screen.getByRole('button', { name: `Mark ${key} as secret` }));
    save('Providers');
  }

  it('is offered for stored variables, not for built-in settings or secrets', async () => {
    await renderTab(withVariables());

    expect(screen.getByRole('button', { name: 'Mark MY_ROUTE_HEADER as secret' })).toBeVisible();
    expect(screen.getByRole('button', { name: 'Mark ROUTE_REGION as secret' })).toBeVisible();
    // SMTP_PORT is stored too, but a built-in setting's secret flag is fixed.
    expect(screen.getAllByRole('button', { name: /^Mark .* as secret$/ })).toHaveLength(2);
  });

  it('is offered on a reset row, which keeps the flag but has nothing to Reset', async () => {
    await renderTab(
      makeConfig({
        entries: [
          entry({ key: 'SMTP_HOST', category: 'email', value: 'mx.test', origin: 'static' }),
          entry({
            key: 'ROUTE_ZONE',
            category: 'providers',
            description: 'Referenced by the model registry.',
            origin: 'discovered',
            // Reset: the environment's value applies, and the row remains.
            source: 'environment',
            value: 'zone-a',
            updated_at: STORED_AT,
          }),
        ],
        missing: [],
        pending_restart: [],
      }),
    );
    const providers = section('Providers');

    expect(
      within(providers).getByRole('button', { name: 'Mark ROUTE_ZONE as secret' }),
    ).toBeVisible();
    expect(within(providers).queryByRole('button', { name: 'Reset ROUTE_ZONE' })).toBeNull();
  });

  it('marks it with the save, after a warning, and never shows the plaintext again', async () => {
    const config = withVariables();
    vi.mocked(patchConfig).mockResolvedValueOnce(markedIn(config, 'MY_ROUTE_HEADER', true));
    await renderTab(config);
    const providers = section('Providers');
    const field = within(providers).getByLabelText('MY_ROUTE_HEADER');
    expect(field).toHaveValue(HEADER_VALUE);
    fireEvent.change(field, { target: { value: 'typed-value' } });

    fireEvent.click(
      within(providers).getByRole('button', { name: 'Mark MY_ROUTE_HEADER as secret' }),
    );
    // Staged: a warning and an undo, and nothing sent.
    expect(providers).toHaveTextContent(
      'Becomes secret when you save. This cannot be undone from the console.',
    );
    expect(
      within(providers).getByRole('button', { name: 'Keep MY_ROUTE_HEADER visible' }),
    ).toBeVisible();
    expect(patchConfig).not.toHaveBeenCalled();

    save('Providers');

    // One PATCH carries the value and the flag.
    await waitFor(() =>
      expect(patchConfig).toHaveBeenCalledWith({
        values: { MY_ROUTE_HEADER: 'typed-value' },
        secrets: { MY_ROUTE_HEADER: true },
      }),
    );
    expect(patchConfig).toHaveBeenCalledTimes(1);
    await waitFor(() => expect(saveButton('Providers')).toBeNull());
    // Neither the stored value (still in the buggy response) nor the edit.
    for (const plaintext of [HEADER_VALUE, 'typed-value']) {
      expect(screen.queryByDisplayValue(plaintext)).not.toBeInTheDocument();
      expect(document.body.innerHTML).not.toContain(plaintext);
    }
    const after = section('Providers');
    expect(within(after).getByLabelText('MY_ROUTE_HEADER')).toHaveTextContent('Set');
    expect(within(after).queryByRole('button', { name: 'Save changes to Providers' })).toBeNull();
    expect(refreshMock).toHaveBeenCalled();
  });

  // The backend's 400s for a flag-only change, shown as they are.
  it.each([
    'ROUTE_REGION has no stored value to protect yet: set a value and mark it secret in the same save.',
    "ROUTE_REGION: a built-in setting keeps the registry's secret flag.",
  ])('keeps the staged flag with the reason the backend gave: %s', async (message) => {
    vi.mocked(patchConfig).mockRejectedValueOnce(new APIError('HTTP_400', message, 400));
    await renderTab(withVariables());

    saveMarking('ROUTE_REGION');

    expect(
      (await within(section('Providers')).findByText(message, { exact: false })).textContent,
    ).toContain(message.replace(/^ROUTE_REGION: /, ''));
    // Nothing changed on the page, and the staged flag is still there to retry.
    expect(screen.getByLabelText('ROUTE_REGION')).toHaveValue('eu-west');
    expect(screen.getByRole('button', { name: 'Keep ROUTE_REGION visible' })).toBeVisible();
  });
});

describe('locked settings', () => {
  function securityOnly(entries: ConfigEntry[]): ConfigResponse {
    return makeConfig({ entries, missing: [], pending_restart: [] });
  }

  it('shows a locked setting without an editor or Reset, even an empty one', async () => {
    vi.mocked(getConfig).mockResolvedValue(
      securityOnly([
        // The erasure fence already runs on API_KEY_SECRET.
        entry({
          key: 'ERASURE_FENCE_SECRET',
          category: 'security',
          description: 'Empty uses API_KEY_SECRET.',
          secret: true,
          immutable: true,
          locked: true,
          is_set: false,
          value: null,
          source: 'default',
        }),
        entry({ key: 'PINNED', category: 'security', value: 'v1', locked: true }),
      ]),
    );
    render(<Editor />);
    const security = await screen.findByRole('region', { name: 'Security' });

    const fence = within(security).getByLabelText('ERASURE_FENCE_SECRET');
    expect(fence.tagName).toBe('OUTPUT');
    expect(fence).toHaveTextContent('Not set · can no longer be set');
    expect(within(security).getByLabelText('PINNED')).toHaveTextContent(
      'v1 · cannot be changed once set',
    );
    // No Replace, Clear, Reset or Mark as secret, nothing to type into, and so nothing to save.
    expect(within(security).queryAllByRole('button')).toEqual([]);
    expect(within(security).queryByRole('textbox')).toBeNull();
    expect(within(security).queryByText('Cannot be changed once it is set.')).toBeNull();
  });

  it('takes the backend at its word when an immutable setting is not locked yet', async () => {
    vi.mocked(getConfig).mockResolvedValue(
      securityOnly([
        entry({
          key: 'ERASURE_FENCE_SECRET',
          category: 'security',
          secret: true,
          immutable: true,
          locked: false,
          is_set: false,
          value: null,
          source: 'default',
        }),
      ]),
    );
    render(<Editor />);
    const security = await screen.findByRole('region', { name: 'Security' });

    expect(within(security).getByLabelText('ERASURE_FENCE_SECRET')).toHaveAttribute(
      'type',
      'password',
    );
    expect(within(security).getByText('Cannot be changed once it is set.')).toBeVisible();
  });
});

describe('forms', () => {
  it('keeps what is typed out of password managers', async () => {
    await renderTab();
    const email = section('Email (SMTP)');

    fireEvent.click(within(email).getByRole('button', { name: 'Replace SMTP_PASSWORD' }));
    const secret = within(email).getByLabelText('SMTP_PASSWORD');
    expect(secret.closest('form')).toHaveAttribute('autocomplete', 'off');
    expect(secret).toHaveAttribute('autocomplete', 'new-password');
    expect(secret).toHaveAttribute('data-1p-ignore', 'true');
    expect(secret).toHaveAttribute('data-lpignore', 'true');
    expect(secret).toHaveAttribute('data-bwignore', 'true');
    expect(secret).toHaveAttribute('data-form-type', 'other');
    // Nor is the field before it a username.
    expect(within(email).getByLabelText('SMTP_HOST')).toHaveAttribute('autocomplete', 'off');

    fireEvent.click(screen.getByRole('button', { name: 'Add variable' }));
    const form = screen.getByRole('form', { name: 'Add variable' });
    expect(form).toHaveAttribute('autocomplete', 'off');
    expect(within(form).getByLabelText('Name')).toHaveAttribute('autocomplete', 'off');
    fireEvent.change(within(form).getByLabelText('Name'), { target: { value: 'MY_API_KEY' } });
    const value = within(form).getByLabelText('Value');
    expect(value).toHaveAttribute('type', 'password');
    expect(value).toHaveAttribute('autocomplete', 'new-password');
    expect(value).toHaveAttribute('data-1p-ignore', 'true');
  });

  it('holds the fields of a new variable while it is added, and adds it once', async () => {
    let finish!: (value: Awaited<ReturnType<typeof patchConfig>>) => void;
    vi.mocked(patchConfig).mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          finish = resolve;
        }),
    );
    await renderTab();
    fireEvent.click(screen.getByRole('button', { name: 'Add variable' }));
    const form = screen.getByRole('form', { name: 'Add variable' });
    fireEvent.change(within(form).getByLabelText('Name'), { target: { value: 'MY_REGION' } });
    fireEvent.change(within(form).getByLabelText('Value'), { target: { value: 'eu' } });
    fireEvent.change(within(form).getByLabelText('Your password'), {
      target: { value: 'admin-password' },
    });
    fireEvent.submit(form);

    // What is being added stays what the form shows.
    expect(within(form).getByLabelText('Name')).toBeDisabled();
    expect(within(form).getByLabelText('Value')).toBeDisabled();
    expect(within(form).getByRole('checkbox')).toBeDisabled();
    expect(within(form).getByRole('button', { name: 'Adding…' })).toBeDisabled();
    fireEvent.submit(form);
    expect(patchConfig).toHaveBeenCalledTimes(1);

    finish(makeConfig());
    await waitFor(() => expect(screen.queryByRole('form', { name: 'Add variable' })).toBeNull());
    expect(patchConfig).toHaveBeenCalledTimes(1);
  });
});

describe('the email transport', () => {
  const ACCOUNT = '0123456789abcdef0123456789abcdef';

  function transports(provider: string): ConfigResponse {
    return makeConfig({
      entries: [
        entry({
          key: 'EMAIL_PROVIDER',
          category: 'email',
          value: provider,
          default: 'smtp',
          choices: ['smtp', 'cloudflare'],
        }),
        entry({
          key: 'SMTP_HOST',
          category: 'email',
          value: 'mx.test',
          applies_when: { key: 'EMAIL_PROVIDER', values: ['smtp'] },
        }),
        entry({
          key: 'CLOUDFLARE_ACCOUNT_ID',
          category: 'email',
          is_set: provider === 'cloudflare',
          value: provider === 'cloudflare' ? ACCOUNT : null,
          source: provider === 'cloudflare' ? 'database' : 'default',
          applies_when: { key: 'EMAIL_PROVIDER', values: ['cloudflare'] },
        }),
        entry({ key: 'SMTP_FROM_EMAIL', category: 'email', value: 'noreply@example.test' }),
      ],
      missing: [],
      pending_restart: [],
    });
  }

  it("shows only the chosen transport's settings, and saves only those", async () => {
    await renderTab(transports('smtp'));
    const email = within(section('Email (SMTP)'));
    expect(email.getByRole('radio', { name: /^SMTP server/ })).toBeChecked();
    expect(email.getByLabelText('SMTP host')).toHaveValue('mx.test');
    expect(email.queryByLabelText('Account ID')).toBeNull();

    fireEvent.change(email.getByLabelText('SMTP host'), { target: { value: 'smtp.new.test' } });
    fireEvent.click(email.getByRole('radio', { name: /^Cloudflare Email Sending/ }));
    expect(email.queryByLabelText('SMTP host')).toBeNull();
    fireEvent.change(email.getByLabelText('Account ID'), {
      target: { value: ACCOUNT },
    });
    // The hidden SMTP edit is neither counted nor sent.
    expect(email.getByText('2 unsaved changes')).toBeInTheDocument();

    vi.mocked(patchConfig).mockResolvedValueOnce(transports('cloudflare'));
    fireEvent.click(email.getByRole('button', { name: /^Save changes/ }));
    await waitFor(() =>
      expect(patchConfig).toHaveBeenCalledWith({
        values: { EMAIL_PROVIDER: 'cloudflare', CLOUDFLARE_ACCOUNT_ID: ACCOUNT },
      }),
    );
    await waitFor(() => expect(email.getByLabelText('Account ID')).toHaveValue(ACCOUNT));

    // The saved switch made that SMTP edit moot: back on SMTP, the saved host shows.
    fireEvent.click(email.getByRole('radio', { name: /^SMTP server/ }));
    expect(email.getByLabelText('SMTP host')).toHaveValue('mx.test');
    expect(email.getByText('1 unsaved change')).toBeInTheDocument();
  });

  it('discards the edits of every transport, shown or not', async () => {
    await renderTab(transports('smtp'));
    const email = within(section('Email (SMTP)'));

    fireEvent.change(email.getByLabelText('SMTP host'), { target: { value: 'smtp.new.test' } });
    fireEvent.click(email.getByRole('radio', { name: /^Cloudflare Email Sending/ }));
    fireEvent.click(email.getByRole('button', { name: /^Discard changes/ }));

    // Back on the saved transport, with nothing left of the hidden SMTP edit.
    expect(email.getByRole('radio', { name: /^SMTP server/ })).toBeChecked();
    expect(email.getByLabelText('SMTP host')).toHaveValue('mx.test');
    expect(email.queryByText(/unsaved change/)).toBeNull();
  });

  /** SMTP chosen, with nothing but the host saved, while sign-up needs email verification. */
  function unfinishedSmtp(): ConfigResponse {
    const smtp = { key: 'EMAIL_PROVIDER', values: ['smtp'] };
    const cloudflare = { key: 'EMAIL_PROVIDER', values: ['cloudflare'] };
    return makeConfig({
      entries: [
        entry({
          key: 'EMAIL_PROVIDER',
          category: 'email',
          value: 'smtp',
          source: 'default',
          default: 'smtp',
          choices: ['smtp', 'cloudflare'],
        }),
        entry({ key: 'SMTP_HOST', category: 'email', value: 'mx.test', applies_when: smtp }),
        entry({
          key: 'SMTP_USER',
          category: 'email',
          value: '',
          is_set: false,
          required: true,
          missing: true,
          applies_when: smtp,
        }),
        entry({
          key: 'SMTP_PASSWORD',
          category: 'email',
          secret: true,
          value: null,
          is_set: false,
          required: true,
          missing: true,
          applies_when: smtp,
        }),
        entry({
          key: 'CLOUDFLARE_ACCOUNT_ID',
          category: 'email',
          value: null,
          is_set: false,
          source: 'default',
          applies_when: cloudflare,
        }),
        entry({
          key: 'SMTP_FROM_EMAIL',
          category: 'email',
          value: 'noreply@localhost',
          source: 'default',
          default: 'noreply@localhost',
        }),
        entry({ key: 'LOG_LEVEL', category: 'general', value: 'INFO' }),
      ],
      missing: ['SMTP_USER', 'SMTP_PASSWORD'],
      pending_restart: [],
    });
  }

  it('says what email still needs, why, and how to do without it', async () => {
    await renderTab(unfinishedSmtp());
    const email = within(section('Email (SMTP)'));

    expect(
      email.getByText('Email is not set up yet: SMTP server still needs Username and Password.'),
    ).toBeInTheDocument();
    expect(email.getByText(/turn off Require email verification/)).toBeInTheDocument();
    // The built-in sender is refused by most servers; Cloudflare's wording names onboarding.
    expect(email.getByRole('note')).toHaveTextContent('Most mail servers refuse mail from');
    fireEvent.click(email.getByRole('radio', { name: /^Cloudflare Email Sending/ }));
    expect(email.getByRole('note')).toHaveTextContent(
      'Cloudflare will not send from noreply@localhost',
    );
  });

  it('finds the card by the names it shows', async () => {
    await renderTab(unfinishedSmtp());

    fireEvent.change(screen.getByRole('searchbox'), { target: { value: 'sender address' } });

    expect(within(section('Email (SMTP)')).getByLabelText('Sender address')).toBeInTheDocument();
  });

  it('sends a test through the saved settings, to the address typed or the admin', async () => {
    vi.mocked(testEmailDelivery).mockResolvedValue({
      sent: true,
      to: 'admin@example.test',
      provider: 'cloudflare',
    });
    await renderTab(transports('cloudflare'));
    const email = within(section('Email (SMTP)'));

    fireEvent.click(email.getByRole('button', { name: 'Send test email' }));
    await waitFor(() =>
      expect(
        email.getByText(/Test email sent to admin@example\.test through Cloudflare Email Sending/),
      ).toBeInTheDocument(),
    );
    expect(testEmailDelivery).toHaveBeenLastCalledWith({});

    fireEvent.change(email.getByLabelText('Send to'), { target: { value: 'ops@example.test' } });
    fireEvent.click(email.getByRole('button', { name: 'Send test email' }));
    await waitFor(() =>
      expect(testEmailDelivery).toHaveBeenLastCalledWith({ to: 'ops@example.test' }),
    );
  });

  it("shows the backend's reason when the test is not sent", async () => {
    vi.mocked(testEmailDelivery).mockRejectedValue(
      new APIError('HTTP_502', 'Cloudflare did not accept the API token.', 502),
    );
    await renderTab(transports('cloudflare'));
    const email = within(section('Email (SMTP)'));

    fireEvent.click(email.getByRole('button', { name: 'Send test email' }));

    expect(await email.findByRole('alert')).toHaveTextContent(
      'Cloudflare did not accept the API token.',
    );
  });

  it('refuses an address that is not one before asking the backend', async () => {
    await renderTab(transports('cloudflare'));
    const email = within(section('Email (SMTP)'));

    fireEvent.change(email.getByLabelText('Send to'), { target: { value: 'not-an-address' } });

    expect(email.getByRole('button', { name: 'Send test email' })).toBeDisabled();
    expect(email.getByLabelText('Send to')).toHaveAttribute('aria-invalid', 'true');
  });

  it('shows a value stored in another case as the choice the backend reads it as', async () => {
    await renderTab(
      makeConfig({
        entries: [
          entry({
            key: 'LOG_LEVEL',
            category: 'email',
            value: 'info',
            default: 'INFO',
            choices: ['DEBUG', 'INFO', 'WARNING', 'ERROR', 'CRITICAL'],
            case_sensitive: false,
          }),
        ],
        missing: [],
        pending_restart: [],
      }),
    );
    const email = within(section('Email (SMTP)'));
    const level = email.getByRole('combobox', { name: 'LOG_LEVEL' });
    expect(level).toHaveTextContent('INFO');

    fireEvent.click(level);
    // The five choices, and no refused-looking extra for the stored `info`.
    expect(screen.getAllByRole('option').map((option) => option.textContent)).toEqual([
      'DEBUG',
      'INFO',
      'WARNING',
      'ERROR',
      'CRITICAL',
    ]);
    fireEvent.click(screen.getByRole('option', { name: 'WARNING' }));
    fireEvent.click(email.getByRole('button', { name: /^Save changes/ }));
    await waitFor(() =>
      expect(patchConfig).toHaveBeenCalledWith({ values: { LOG_LEVEL: 'WARNING' } }),
    );
  });
});

describe('editors', () => {
  it('refuses a value that is not a whole number without calling the API', async () => {
    await renderTab();
    const email = section('Email (SMTP)');

    fireEvent.change(within(email).getByLabelText('SMTP_PORT'), { target: { value: '25.5' } });

    expect(within(email).getByText('Enter a whole number.')).toBeInTheDocument();
    fireEvent.click(within(email).getByRole('button', { name: 'Save changes to Email (SMTP)' }));
    expect(patchConfig).not.toHaveBeenCalled();
  });
});

describe('badges', () => {
  it('says a value comes from the environment only when there is one', async () => {
    await renderTab(
      makeConfig({
        entries: [
          entry({
            key: 'OPENROUTER_API_KEY',
            category: 'providers',
            secret: true,
            required: true,
            missing: true,
            is_set: false,
            value: null,
            // The variable exists but is empty.
            source: 'environment',
          }),
          entry({
            key: 'SMTP_HOST',
            category: 'email',
            value: 'smtp.example.org',
            source: 'environment',
          }),
        ],
        missing: ['OPENROUTER_API_KEY'],
        pending_restart: [],
      }),
    );

    const providers = section('Providers');
    expect(within(providers).getByText('Missing')).toBeInTheDocument();
    expect(within(providers).queryByText('From environment')).not.toBeInTheDocument();
    expect(within(section('Email (SMTP)')).getByText('From environment')).toBeInTheDocument();
  });
});

describe('reset and custom variables', () => {
  it('resets a setting with DELETE when the category is saved', async () => {
    await renderTab();

    fireEvent.click(screen.getByRole('button', { name: 'Reset SMTP_PORT' }));
    // Staged: the field says what the save will do, and Undo takes it back.
    expect(screen.getByLabelText('SMTP_PORT')).toHaveTextContent('Reset when you save');
    expect(resetConfigKey).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: 'Undo reset of SMTP_PORT' }));
    expect(screen.getByLabelText('SMTP_PORT')).toHaveValue(25);
    fireEvent.click(screen.getByRole('button', { name: 'Reset SMTP_PORT' }));

    save('Email (SMTP)');

    await waitFor(() => expect(resetConfigKey).toHaveBeenCalledWith('SMTP_PORT'));
    await waitFor(() => expect(saveButton('Email (SMTP)')).toBeNull());
    expect(patchConfig).not.toHaveBeenCalled();
    expect(refreshMock).toHaveBeenCalled();
  });

  it("adds a custom variable, always secret when its name looks like a credential's", async () => {
    await renderTab();

    fireEvent.click(screen.getByRole('button', { name: 'Add variable' }));
    const form = screen.getByRole('form', { name: 'Add variable' });
    fireEvent.change(within(form).getByLabelText('Name'), {
      target: { value: 'my_provider_api_key' },
    });
    expect(within(form).getByLabelText('Name')).toHaveValue('MY_PROVIDER_API_KEY');
    // The backend makes such a name secret whatever the request says.
    const box = within(form).getByRole('checkbox');
    expect(box).toBeChecked();
    expect(box).toBeDisabled();
    expect(box).toHaveAccessibleDescription('A name like this one is always secret.');
    fireEvent.change(within(form).getByLabelText('Value'), { target: { value: 'k-123' } });
    fireEvent.change(within(form).getByLabelText('Your password'), {
      target: { value: 'admin-password' },
    });
    fireEvent.click(within(form).getByRole('button', { name: 'Add variable' }));

    await waitFor(() =>
      expect(patchConfig).toHaveBeenCalledWith({
        values: { MY_PROVIDER_API_KEY: 'k-123' },
        secrets: { MY_PROVIDER_API_KEY: true },
        password: 'admin-password',
      }),
    );
  });

  it('masks the secret value of a refused new variable, and keeps the form to retry', async () => {
    vi.mocked(patchConfig).mockRejectedValueOnce(
      new APIError('HTTP_400', 'MY_PROVIDER_API_KEY: k-123-typed is not accepted', 400),
    );
    await renderTab();

    fireEvent.click(screen.getByRole('button', { name: 'Add variable' }));
    const form = screen.getByRole('form', { name: 'Add variable' });
    fireEvent.change(within(form).getByLabelText('Name'), {
      target: { value: 'my_provider_api_key' },
    });
    fireEvent.change(within(form).getByLabelText('Value'), { target: { value: 'k-123-typed' } });
    fireEvent.change(within(form).getByLabelText('Your password'), {
      target: { value: 'admin-password' },
    });
    fireEvent.click(within(form).getByRole('button', { name: 'Add variable' }));

    expect(await within(form).findByRole('alert')).toHaveTextContent(
      'MY_PROVIDER_API_KEY: •••• is not accepted',
    );
    expect(document.body.textContent).not.toContain('k-123-typed');
    expect(within(form).getByLabelText('Value')).toHaveValue('k-123-typed');

    fireEvent.click(within(form).getByRole('button', { name: 'Add variable' }));
    await waitFor(() => expect(screen.queryByRole('form', { name: 'Add variable' })).toBeNull());
    expect(patchConfig).toHaveBeenCalledTimes(2);
  });

  it.each(['sentry_dsn', 'vertex_sa_json', 'upstream_bearer', 'ftp_pass', 'basic_auth'])(
    "treats %s as secret, as the backend's word list does",
    async (name) => {
      await renderTab();

      fireEvent.click(screen.getByRole('button', { name: 'Add variable' }));
      const form = screen.getByRole('form', { name: 'Add variable' });
      fireEvent.change(within(form).getByLabelText('Name'), { target: { value: name } });

      expect(within(form).getByRole('checkbox')).toBeChecked();
      expect(within(form).getByRole('checkbox')).toBeDisabled();
      expect(within(form).getByLabelText('Value')).toHaveAttribute('type', 'password');
    },
  );

  it('lets the administrator make any other variable secret', async () => {
    await renderTab();

    fireEvent.click(screen.getByRole('button', { name: 'Add variable' }));
    const form = screen.getByRole('form', { name: 'Add variable' });
    fireEvent.change(within(form).getByLabelText('Name'), { target: { value: 'MY_REGION' } });
    const box = within(form).getByRole('checkbox');
    expect(box).not.toBeChecked();
    expect(box).toBeEnabled();
    expect(within(form).getByLabelText('Value')).toHaveAttribute('type', 'text');

    fireEvent.click(box);
    expect(within(form).getByLabelText('Value')).toHaveAttribute('type', 'password');
    fireEvent.change(within(form).getByLabelText('Value'), { target: { value: 'eu' } });
    fireEvent.change(within(form).getByLabelText('Your password'), {
      target: { value: 'admin-password' },
    });
    fireEvent.click(within(form).getByRole('button', { name: 'Add variable' }));

    await waitFor(() =>
      expect(patchConfig).toHaveBeenCalledWith({
        values: { MY_REGION: 'eu' },
        secrets: { MY_REGION: true },
        password: 'admin-password',
      }),
    );
  });

  it('rejects a name that is not an environment variable, or one already listed', async () => {
    await renderTab();

    fireEvent.click(screen.getByRole('button', { name: 'Add variable' }));
    const form = screen.getByRole('form', { name: 'Add variable' });
    fireEvent.change(within(form).getByLabelText('Name'), { target: { value: '1BAD' } });
    fireEvent.change(within(form).getByLabelText('Value'), { target: { value: 'x' } });
    fireEvent.change(within(form).getByLabelText('Your password'), {
      target: { value: 'admin-password' },
    });
    fireEvent.click(within(form).getByRole('button', { name: 'Add variable' }));
    expect(await within(form).findByRole('alert')).toHaveTextContent(/environment-variable name/);

    fireEvent.change(within(form).getByLabelText('Name'), { target: { value: 'SMTP_PORT' } });
    fireEvent.click(within(form).getByRole('button', { name: 'Add variable' }));
    expect(await within(form).findByRole('alert')).toHaveTextContent('already listed');
    expect(patchConfig).not.toHaveBeenCalled();
  });
});

describe('restart', () => {
  it('says so when the backend does not come back', async () => {
    vi.mocked(waitForBackendRestart).mockResolvedValueOnce('timeout');
    await renderTab();

    fireEvent.click(screen.getByRole('button', { name: 'Restart backend' }));
    fireEvent.click(
      within(screen.getByRole('dialog')).getByRole('button', { name: 'Restart backend' }),
    );

    expect(await screen.findByText(/has not come back after two minutes/)).toBeInTheDocument();
    expect(navigateToMock).not.toHaveBeenCalled();
  });

  it('keeps waiting for the same restart after a timeout', async () => {
    // The backend went down during the first wait and was not back in time.
    vi.mocked(waitForBackendRestart).mockImplementationOnce(async (options) => {
      if (options?.progress) options.progress.sawDown = true;
      return 'timeout';
    });
    await renderTab();

    fireEvent.click(screen.getByRole('button', { name: 'Restart backend' }));
    fireEvent.click(
      within(screen.getByRole('dialog')).getByRole('button', { name: 'Restart backend' }),
    );
    fireEvent.click(await screen.findByRole('button', { name: 'Keep waiting' }));

    await waitFor(() => expect(navigateToMock).toHaveBeenCalledWith('/dashboard/admin/settings'));
    const [first, second] = vi.mocked(waitForBackendRestart).mock.calls;
    expect(second[0]?.progress).toBe(first[0]?.progress);
    // The process asked to restart, which only a different one ends.
    expect(second[0]?.progress).toEqual({ sawDown: true, from: 'old-process' });
    expect(restartBackend).toHaveBeenCalledTimes(1);
  });

  it('keeps the dialog open with the reason when the restart is refused', async () => {
    vi.mocked(restartBackend).mockRejectedValueOnce(
      new APIError('HTTP_409', 'Restart is not supported here', 409),
    );
    await renderTab();

    fireEvent.click(screen.getByRole('button', { name: 'Restart backend' }));
    const dialog = screen.getByRole('dialog');
    fireEvent.click(within(dialog).getByRole('button', { name: 'Restart backend' }));

    expect(await within(dialog).findByRole('alert')).toHaveTextContent(
      'Restart is not supported here',
    );
    expect(waitForBackendRestart).not.toHaveBeenCalled();
  });

  it('gives the manual command when the backend cannot restart itself', async () => {
    await renderTab(makeConfig({ restart_supported: false }));

    expect(screen.queryByRole('button', { name: 'Restart backend' })).not.toBeInTheDocument();
    expect(screen.getByText('docker restart hybridinference-backend')).toBeInTheDocument();
  });
});

describe('loading', () => {
  it('says why the configuration cannot be read', async () => {
    vi.mocked(getConfig).mockRejectedValueOnce(
      new APIError('HTTP_500', 'Configuration unavailable', 500),
    );
    render(<Editor />);

    expect(await screen.findByRole('alert')).toHaveTextContent('Configuration unavailable');
  });
});

describe('backup and restore', () => {
  it('downloads a backup without secret values on the click', async () => {
    vi.mocked(exportConfigBackup).mockResolvedValueOnce({
      schema_version: 1,
      exported_at: '2026-10-25T15:00:00Z',
      secrets_included: false,
      app_config: [{ key: 'SMTP_PASSWORD', value: null, secret: true, is_set: true }],
    });
    await renderTab();

    const backup = screen.getByRole('button', { name: 'Backup' });
    expect(backup.title).toContain('Secret values are left out');
    fireEvent.click(backup);
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();

    await waitFor(() =>
      expect(toast.success).toHaveBeenCalledWith(
        "Downloaded configuration backup. Secret values are left out: restoring it keeps this deployment's.",
      ),
    );
    expect(exportConfigBackup).toHaveBeenCalledTimes(1);
    expect(exportConfigBackup).toHaveBeenCalledWith();
  });

  it('downloads secret values only after the password, which stays asked until right', async () => {
    vi.mocked(exportConfigBackup)
      .mockRejectedValueOnce(new APIError('HTTP_400', 'Current password is incorrect.', 400))
      .mockResolvedValueOnce({ schema_version: 1, secrets_included: true });
    await renderTab();

    fireEvent.click(screen.getByRole('button', { name: 'Backup with secrets' }));
    const dialog = await screen.findByRole('dialog', {
      name: 'Download backup with secret values?',
    });
    expect(dialog).toHaveTextContent('every secret in plain text');

    // No password: refused here, nothing asked of the server.
    fireEvent.click(within(dialog).getByRole('button', { name: 'Download' }));
    expect(
      await within(dialog).findByText('Enter your password to include secret values.'),
    ).toBeInTheDocument();
    expect(exportConfigBackup).not.toHaveBeenCalled();

    const password = within(dialog).getByLabelText('Your password');
    fireEvent.change(password, { target: { value: 'wrong' } });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Download' }));
    expect(await within(dialog).findByText('Current password is incorrect.')).toBeInTheDocument();
    expect(toast.success).not.toHaveBeenCalled();

    fireEvent.change(password, { target: { value: 'right' } });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Download' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
    expect(exportConfigBackup).toHaveBeenLastCalledWith({
      includeSecrets: true,
      password: 'right',
    });
    expect(toast.success).toHaveBeenCalledWith(
      'Downloaded configuration backup with secret values. It holds API keys and secrets in plain text: store it securely.',
    );
  });

  it('says why a backup could not be downloaded, and allows another try', async () => {
    vi.mocked(exportConfigBackup).mockRejectedValueOnce(
      new APIError('HTTP_500', 'The database is unavailable.', 500),
    );
    await renderTab();

    fireEvent.click(screen.getByRole('button', { name: 'Backup' }));
    await waitFor(() =>
      expect(toast.error).toHaveBeenCalledWith(
        'The backup could not be downloaded: The database is unavailable.',
      ),
    );
    expect(toast.success).not.toHaveBeenCalled();
    expect(screen.getByRole('button', { name: 'Backup' })).toBeEnabled();
    expect(screen.getByRole('button', { name: 'Restore' })).toBeEnabled();
  });

  it('validates a selected backup JSON, confirms summary, and restores state', async () => {
    const restoredConfig = makeConfig({
      entries: [
        entry({ key: 'SMTP_PORT', category: 'email', type: 'int', value: 2525, default: 587 }),
      ],
      missing: [],
      pending_restart: [],
    });
    vi.mocked(restoreConfigBackup).mockResolvedValueOnce({
      config: restoredConfig,
      immutable_keys_preserved: ['API_KEY_SECRET'],
      security_changes: [],
    });
    await renderTab();
    // Unsaved drafts in two categories, which the restored values replace.
    fireEvent.change(screen.getByLabelText('SMTP_PORT'), { target: { value: '587' } });
    fireEvent.click(screen.getByRole('switch', { name: 'TRUST_PROXY_HEADERS' }));

    const payload = {
      schema_version: 1,
      exported_at: '2026-10-25T16:00:00Z',
      app_config: [{ key: 'SMTP_PORT', value: '2525', secret: false, source: 'admin' }],
      site_settings: [{ key: 'signup_enabled', value: 'true', value_type: 'bool' }],
      provider_definitions: [
        { provider: 'acme', display_name: 'Acme', default_base_url: 'https://api.acme/v1' },
      ],
      provider_keys: [{ id: 'k1', provider: 'acme', api_key: 'sk-1234' }],
      provider_route_candidates: [],
      provider_route_configs: [],
    };
    const file = new File([JSON.stringify(payload)], 'backup.json', { type: 'application/json' });
    Object.defineProperty(file, 'text', {
      value: async () => JSON.stringify(payload),
    });

    vi.mocked(previewConfigRestore).mockResolvedValueOnce({
      security_changes: [],
      secrets_not_restored: [],
    });
    const fileInput = screen.getByLabelText('Select configuration backup file');
    fireEvent.change(fileInput, { target: { files: [file] } });

    const dialog = await screen.findByRole('dialog', {
      name: 'Restore configuration from backup?',
    });
    expect(previewConfigRestore).toHaveBeenCalledWith(payload);
    expect(dialog).toHaveTextContent('backup.json');
    expect(dialog).toHaveTextContent('1 stored row');
    expect(dialog).toHaveTextContent('1 provider, 1 API key');
    expect(within(dialog).queryByLabelText('Your password')).toBeNull();
    expect(restoreConfigBackup).not.toHaveBeenCalled();

    fireEvent.click(within(dialog).getByRole('button', { name: 'Restore configuration' }));

    await waitFor(() => expect(restoreConfigBackup).toHaveBeenCalledWith(payload, undefined));
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
    expect(screen.getByLabelText('SMTP_PORT')).toHaveValue(2525);
    expect(screen.queryByRole('button', { name: /^(Discard|Save) changes to / })).toBeNull();
    expect(refreshMock).toHaveBeenCalled();
    expect(toast.success).toHaveBeenCalledWith(
      'Restored configuration (preserved existing API_KEY_SECRET).',
    );
  });

  it('lists security changes and restores them only with the password', async () => {
    vi.mocked(restoreConfigBackup).mockResolvedValueOnce({
      config: makeConfig(),
      immutable_keys_preserved: [],
      security_changes: ['app_config:ADMIN_EMAILS'],
      secrets_not_restored: ['provider_keys:acme/k1'],
    });
    vi.mocked(previewConfigRestore).mockResolvedValueOnce({
      security_changes: ['app_config:ADMIN_EMAILS', 'signup_allowed_domains'],
      secrets_not_restored: ['provider_keys:acme/k1'],
    });
    await renderTab();
    const payload = {
      schema_version: 1,
      secrets_included: false,
      app_config: [{ key: 'ADMIN_EMAILS', value: 'mallory@example.com', source: 'admin' }],
      provider_keys: [{ id: 'k1', provider: 'acme', api_key: null }],
    };
    const file = new File([JSON.stringify(payload)], 'backup.json', { type: 'application/json' });
    Object.defineProperty(file, 'text', { value: async () => JSON.stringify(payload) });

    fireEvent.change(screen.getByLabelText('Select configuration backup file'), {
      target: { files: [file] },
    });

    const dialog = await screen.findByRole('dialog', {
      name: 'Restore configuration from backup?',
    });
    expect(dialog).toHaveTextContent('no secret values');
    expect(dialog).toHaveTextContent('ADMIN_EMAILS (app config)');
    expect(dialog).toHaveTextContent('signup_allowed_domains');
    expect(dialog).toHaveTextContent('acme/k1 (provider keys)');

    fireEvent.click(within(dialog).getByRole('button', { name: 'Restore configuration' }));
    expect(
      await within(dialog).findByText('Enter your password to restore security settings.'),
    ).toBeInTheDocument();
    expect(restoreConfigBackup).not.toHaveBeenCalled();

    fireEvent.change(within(dialog).getByLabelText('Your password'), {
      target: { value: 'my-password' },
    });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Restore configuration' }));

    await waitFor(() =>
      expect(restoreConfigBackup).toHaveBeenCalledWith(payload, {
        securityChanges: ['app_config:ADMIN_EMAILS', 'signup_allowed_domains'],
        password: 'my-password',
      }),
    );
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
    expect(toast.error).toHaveBeenCalledWith(
      'The backup had no value for acme/k1 (provider keys): set them again.',
    );
  });

  it('says why a backup cannot be restored when the preview refuses it', async () => {
    vi.mocked(previewConfigRestore).mockRejectedValueOnce(
      new APIError('HTTP_400', 'SMTP_PORT: must be an integer.', 400),
    );
    await renderTab();
    const payload = { schema_version: 1, app_config: [{ key: 'SMTP_PORT', value: 'x' }] };
    const file = new File([JSON.stringify(payload)], 'backup.json', { type: 'application/json' });
    Object.defineProperty(file, 'text', { value: async () => JSON.stringify(payload) });

    fireEvent.change(screen.getByLabelText('Select configuration backup file'), {
      target: { files: [file] },
    });

    await waitFor(() =>
      expect(toast.error).toHaveBeenCalledWith(
        'The backup cannot be restored: SMTP_PORT: must be an integer.',
      ),
    );
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(restoreConfigBackup).not.toHaveBeenCalled();
  });

  it('rejects a malformed backup file before opening the confirmation dialog', async () => {
    await renderTab();

    const badFile = new File(['not-json'], 'broken.json', { type: 'application/json' });
    Object.defineProperty(badFile, 'text', {
      value: async () => 'not-json',
    });

    const fileInput = screen.getByLabelText('Select configuration backup file');
    fireEvent.change(fileInput, { target: { files: [badFile] } });

    await waitFor(() =>
      expect(toast.error).toHaveBeenCalledWith(
        'The selected file is not a valid configuration backup JSON.',
      ),
    );
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  });

  it('shows how each process applied a live group beside its settings', async () => {
    vi.mocked(getLiveConfigStatus).mockResolvedValue({
      database: true,
      source: 'app_config',
      version: { epoch: 'e1', revision: 7 },
      this_instance: 'p1',
      stale_after_seconds: 60,
      read_ok: true,
      unknown_groups: [],
      groups: [
        {
          name: 'alerts.runtime',
          keys: ['SLACK_ALERTS_WEBHOOK_URL'],
          schema_version: 1,
          contract: { active: true, schema_version: 1 },
          coverage: {
            registered: 1,
            live: 1,
            converged: 1,
            applying: 0,
            failed: 0,
            unsupported: 0,
            dormant: 0,
            unknown: 0,
            stopped: 0,
            verified: false,
          },
          instances: [
            {
              instance_id: 'p1',
              this_process: true,
              build: 'b',
              host: 'h',
              lifecycle: 'running',
              started_at: null,
              heartbeat_age_seconds: 2,
              stale: false,
              supports: true,
              status: { state: 'applied', epoch: 'e1', reconciled_revision: 7 },
            },
          ],
          local: null,
        },
      ],
    });
    const config = alertConfig();
    config.entries = config.entries.map((item) =>
      item.category === 'alerts' && item.key !== 'ALERTS_ENABLED'
        ? { ...item, group: 'alerts.runtime', apply_mode: 'managed' as const }
        : item,
    );
    config.source_version = { epoch: 'e1', revision: 7 };
    await renderTab(config);
    const alerts = section('Alerts');
    expect(
      await within(alerts).findByText('1 of 1 registered process has applied revision 7', {
        exact: false,
      }),
    ).toBeInTheDocument();
    expect(document.body.innerHTML).not.toContain(LEAKED_SECRET);
  });
});

describe('configuration versions', () => {
  const v = (revision: number) => ({ epoch: 'e1', revision });

  /** Email and General, both editable, read at revision 41. */
  function versionedConfig(overrides: Partial<ConfigResponse> = {}): ConfigResponse {
    return makeConfig({
      categories: [
        { id: 'email', label: 'Email (SMTP)', description: 'Outgoing mail.' },
        { id: 'general', label: 'General', description: 'Site.' },
      ],
      entries: [
        entry({ key: 'SMTP_HOST', category: 'email', value: 'smtp.example.test' }),
        entry({ key: 'SMTP_PORT', category: 'email', type: 'int', value: 25, default: 587 }),
        entry({ key: 'SMTP_FROM_NAME', category: 'email', value: 'Ops' }),
        entry({ key: 'SITE_NAME', category: 'general', value: 'Gateway' }),
      ],
      missing: [],
      pending_restart: [],
      source_version: v(41),
      ...overrides,
    });
  }

  /** The same, with SMTP_HOST as another administrator saved it: shown once a read lands. */
  function savedElsewhere(host: string, overrides: Partial<ConfigResponse> = {}) {
    return versionedConfig({
      entries: versionedConfig().entries.map((item) =>
        item.key === 'SMTP_HOST' ? { ...item, value: host } : item,
      ),
      ...overrides,
    });
  }

  function conflict() {
    return new APIError(
      'CONFIG_VERSION_CONFLICT',
      'The configuration changed since it was loaded.',
      409,
    );
  }

  it('never moves an older draft onto a version a later read brought in', async () => {
    await renderTab(versionedConfig());
    fireEvent.change(screen.getByLabelText('SMTP_PORT'), { target: { value: '2525' } });
    fireEvent.change(screen.getByLabelText('SITE_NAME'), { target: { value: 'Renamed' } });
    // General's save conflicts, and the page reads revision 50 to show it.
    vi.mocked(patchConfig).mockRejectedValueOnce(conflict());
    vi.mocked(getConfig).mockClear();
    vi.mocked(getConfig).mockResolvedValueOnce(
      savedElsewhere('smtp.elsewhere.test', { source_version: v(50) }),
    );
    save('General');
    await screen.findByText(/changed elsewhere since this page loaded/);
    await waitFor(() => expect(getConfig).toHaveBeenCalledTimes(1));
    await waitFor(() =>
      expect(screen.getByLabelText('SMTP_HOST')).toHaveValue('smtp.elsewhere.test'),
    );
    expect(screen.getByLabelText('SITE_NAME')).toHaveValue('Renamed');

    // Email's draft was made on 41 and nobody showed its owner 50.
    vi.mocked(patchConfig).mockResolvedValueOnce(
      versionedConfig({ saved_version: v(51), source_version: v(51) }),
    );
    save('Email (SMTP)');
    await waitFor(() => expect(patchConfig).toHaveBeenCalledTimes(2));
    expect(vi.mocked(patchConfig).mock.calls[1][1]).toEqual({ expectedVersion: v(41) });
    await waitFor(() => expect(saveButton('Email (SMTP)')).not.toBeInTheDocument());

    // General's owner was shown 50 with the conflict, and saves on it.
    save('General');
    await waitFor(() => expect(patchConfig).toHaveBeenCalledTimes(3));
    expect(vi.mocked(patchConfig).mock.calls[2]).toEqual([
      { values: { SITE_NAME: 'Renamed' } },
      { expectedVersion: v(50) },
    ]);
  });

  it('pins a save’s version at the click, whatever a read lands while it is in flight', async () => {
    await renderTab(versionedConfig());
    fireEvent.change(screen.getByLabelText('SMTP_PORT'), { target: { value: '2525' } });
    fireEvent.click(screen.getByRole('button', { name: 'Reset SMTP_FROM_NAME' }));
    fireEvent.change(screen.getByLabelText('SITE_NAME'), { target: { value: 'Renamed' } });
    // General's conflict starts a reload that is slow to answer...
    let finishRead: (config: ConfigResponse) => void = () => undefined;
    vi.mocked(getConfig).mockClear();
    vi.mocked(getConfig).mockImplementationOnce(
      () => new Promise<ConfigResponse>((resolve) => (finishRead = resolve)),
    );
    vi.mocked(patchConfig).mockRejectedValueOnce(conflict());
    save('General');
    await screen.findByText(/changed elsewhere since this page loaded/);
    await waitFor(() => expect(getConfig).toHaveBeenCalledTimes(1));

    // ...and Email is saved before it does: the click writes at once, on the
    // version Email's changes were made on.
    let finishPatch: (config: ConfigResponse) => void = () => undefined;
    vi.mocked(patchConfig).mockImplementationOnce(
      () => new Promise<ConfigResponse>((resolve) => (finishPatch = resolve)),
    );
    await waitFor(() => expect(saveButton('Email (SMTP)')).toBeEnabled());
    save('Email (SMTP)');
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(vi.mocked(patchConfig).mock.calls[1]).toEqual([
      { values: { SMTP_PORT: 2525 } },
      { expectedVersion: v(41) },
    ]);
    // While it is in flight every Save bar is held, so a second click sends nothing.
    expect(saveButton('Email (SMTP)')).toBeDisabled();
    expect(saveButton('General')).toBeDisabled();

    // The slow read lands mid-save, with revision 44: saves made elsewhere.
    finishRead(savedElsewhere('smtp.read.test', { source_version: v(44) }));
    await waitFor(() => expect(screen.getByLabelText('SMTP_HOST')).toHaveValue('smtp.read.test'));

    // The PATCH committed 42, and its answer already reports 44. The reset that
    // follows is conditional on 42, the save's own write, never on 44; it is refused.
    vi.mocked(resetConfigKey).mockRejectedValueOnce(conflict());
    vi.mocked(getConfig).mockResolvedValueOnce(
      savedElsewhere('smtp.elsewhere.test', { source_version: v(44) }),
    );
    finishPatch(versionedConfig({ saved_version: v(42), source_version: v(44) }));
    await waitFor(() => expect(resetConfigKey).toHaveBeenCalledTimes(1));
    expect(resetConfigKey).toHaveBeenCalledWith('SMTP_FROM_NAME', { expectedVersion: v(42) });
    expect(
      await screen.findByText(
        /changed elsewhere since this page loaded.*1 change was saved before that/,
      ),
    ).toBeInTheDocument();
    // The port was written; the reset was not, and stays staged with the latest values shown.
    await waitFor(() =>
      expect(screen.getByLabelText('SMTP_HOST')).toHaveValue('smtp.elsewhere.test'),
    );
    expect(
      screen.getByRole('button', { name: 'Undo reset of SMTP_FROM_NAME' }),
    ).toBeInTheDocument();

    // Saved again: the reset alone, on the version the conflict showed.
    vi.mocked(resetConfigKey).mockResolvedValueOnce(
      versionedConfig({ saved_version: v(45), source_version: v(45) }),
    );
    save('Email (SMTP)');
    await waitFor(() => expect(resetConfigKey).toHaveBeenCalledTimes(2));
    expect(vi.mocked(resetConfigKey).mock.calls[1]).toEqual([
      'SMTP_FROM_NAME',
      { expectedVersion: v(44) },
    ]);
    expect(patchConfig).toHaveBeenCalledTimes(2);
    await waitFor(() => expect(saveButton('Email (SMTP)')).not.toBeInTheDocument());
  });
});

describe('when a saved change applies', () => {
  /** The alert category with the detector threshold, its group in the given mode. */
  function groupConfig(applyMode: 'managed' | 'restart', pending: boolean = false): ConfigResponse {
    const config = alertConfig();
    config.entries = [
      ...config.entries,
      entry({
        key: 'FAILED_REQUEST_ALERT_THRESHOLD',
        category: 'alerts',
        type: 'int',
        value: 200,
        default: 200,
        restart_required: true,
        apply_mode: 'restart',
      }),
    ].map((item) =>
      item.category === 'alerts' && item.key !== 'ALERTS_ENABLED'
        ? {
            ...item,
            group: 'alerts.runtime',
            apply_mode: applyMode,
            pending_restart: pending && item.key === 'FAILED_REQUEST_ALERT_THRESHOLD',
          }
        : item,
    );
    config.pending_restart = pending ? ['FAILED_REQUEST_ALERT_THRESHOLD'] : [];
    return config;
  }

  beforeEach(() => {
    vi.mocked(getLiveConfigStatus).mockResolvedValue({
      database: true,
      source: 'app_config',
      version: null,
      this_instance: null,
      stale_after_seconds: 60,
      read_ok: true,
      unknown_groups: [],
      groups: [],
    });
  });

  it('labels an active group live: no restart badge, note or confirmation', async () => {
    await renderTab(groupConfig('managed'));
    const alerts = within(section('Alerts'));
    expect(alerts.getByText('Applies live')).toBeInTheDocument();
    expect(alerts.queryByText('Restart required')).toBeNull();
    expect(alerts.queryByText('Pending restart')).toBeNull();
    expect(alerts.getByText(/without a restart/)).toBeInTheDocument();
    expect(alerts.queryByText('Changes apply after saving and restarting the backend.')).toBeNull();

    fireEvent.change(alerts.getByLabelText('FAILED_REQUEST_ALERT_THRESHOLD'), {
      target: { value: '50' },
    });
    vi.mocked(patchConfig).mockResolvedValueOnce(groupConfig('managed'));
    save('Alerts');
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(patchConfig).toHaveBeenCalledWith({ values: { FAILED_REQUEST_ALERT_THRESHOLD: 50 } });
    await waitFor(() => expect(toast.success).toHaveBeenCalledWith('Saved Alerts.'));
    expect(screen.queryByRole('region', { name: 'Restart pending' })).not.toBeInTheDocument();
  });

  it('says beside Send test that it tests the saved webhook, not the channel in use', async () => {
    await renderTab(groupConfig('managed'));
    const button = screen.getByRole('button', { name: 'Send test notification' });
    expect(button).toHaveAccessibleDescription(
      /saved Slack webhook.*tests the saved setting, not necessarily the channel alerts go to now.*until it applies the save\.$/,
    );
    // The test goes on the click, with nothing to confirm, to the saved webhook.
    fireEvent.click(button);
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    await waitFor(() => expect(testAlertNotification).toHaveBeenCalledWith({ channel: 'slack' }));
    await screen.findByText('Test sent. Check your Slack channel for test-123.');
    expect(patchConfig).not.toHaveBeenCalled();
    expect(document.body.innerHTML).not.toContain(LEAKED_SECRET);
  });

  it('says a typed address is what is tested, without showing it', async () => {
    await renderTab(groupConfig('managed'));
    fireEvent.click(screen.getByRole('button', { name: 'Replace Slack webhook URL' }));
    fireEvent.change(screen.getByLabelText('Slack webhook URL'), {
      target: { value: SLACK_WEBHOOK },
    });
    const button = screen.getByRole('button', { name: 'Send test notification' });
    expect(button).toHaveAccessibleDescription(
      'Sends a test to the address you typed, without saving it.',
    );
    // Only the field holds the address; no text on the page repeats it.
    expect(within(section('Alerts')).queryByText(SLACK_WEBHOOK, { exact: false })).toBeNull();
    fireEvent.click(button);
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    await waitFor(() =>
      expect(testAlertNotification).toHaveBeenCalledWith({
        channel: 'slack',
        webhook_url: SLACK_WEBHOOK,
      }),
    );
    expect(patchConfig).not.toHaveBeenCalled();
  });
});

describe('adding a variable after a save elsewhere', () => {
  const v = (revision: number) => ({ epoch: 'e1', revision });

  function addConfig(overrides: Partial<ConfigResponse> = {}): ConfigResponse {
    return makeConfig({ missing: [], pending_restart: [], source_version: v(1), ...overrides });
  }

  function conflict() {
    // The type the API client throws for a 409 on `If-Match`.
    return new APIError(
      'CONFIG_VERSION_CONFLICT',
      'The configuration changed since it was loaded.',
      409,
    );
  }

  function openForm(name: string, value: string): HTMLElement {
    fireEvent.click(screen.getByRole('button', { name: 'Add variable' }));
    const form = screen.getByRole('form', { name: 'Add variable' });
    fireEvent.change(within(form).getByLabelText('Name'), { target: { value: name } });
    fireEvent.change(within(form).getByLabelText('Value'), { target: { value } });
    fireEvent.change(within(form).getByLabelText('Your password'), {
      target: { value: 'admin-password' },
    });
    return form;
  }

  it.each([
    ['a plain', 'MY_REGION', 'eu-west', false],
    ['a secret', 'MY_PROVIDER_API_KEY', 'k-typed-secret', true],
  ])(
    'keeps %s draft through a conflict and adds it on the newer version only when asked',
    async (_label, name, value, secret) => {
      await renderTab(addConfig());
      const form = openForm(name, value);
      vi.mocked(patchConfig).mockRejectedValueOnce(conflict());
      vi.mocked(getConfig).mockClear();
      vi.mocked(getConfig).mockResolvedValueOnce(addConfig({ source_version: v(2) }));

      fireEvent.click(within(form).getByRole('button', { name: 'Add variable' }));

      expect(await within(form).findByRole('alert')).toHaveTextContent(
        /changed elsewhere since this form opened, so the variable was not added\. The latest configuration is shown now/,
      );
      expect(getConfig).toHaveBeenCalledTimes(1);
      expect(patchConfig).toHaveBeenCalledTimes(1);
      expect(patchConfig).toHaveBeenCalledWith(
        { values: { [name]: value }, secrets: { [name]: secret }, password: 'admin-password' },
        { expectedVersion: v(1) },
      );
      // Kept: the name, the value and the secrecy, and nothing retried for them.
      expect(within(form).getByLabelText('Name')).toHaveValue(name);
      expect(within(form).getByLabelText('Value')).toHaveValue(value);
      expect(within(form).getByRole('checkbox')).toHaveProperty('checked', secret);
      if (secret) {
        expect(within(form).getByLabelText('Value')).toHaveAttribute('type', 'password');
        expect(document.body.textContent).not.toContain(value);
      }

      vi.mocked(patchConfig).mockResolvedValueOnce(
        addConfig({ source_version: v(3), saved_version: v(3) }),
      );
      fireEvent.click(within(form).getByRole('button', { name: 'Add again' }));
      await waitFor(() => expect(screen.queryByRole('form', { name: 'Add variable' })).toBeNull());
      expect(vi.mocked(patchConfig).mock.calls[1]).toEqual([
        { values: { [name]: value }, secrets: { [name]: secret }, password: 'admin-password' },
        { expectedVersion: v(2) },
      ]);
      expect(toast.success).toHaveBeenCalledWith(`Added ${name}.`);
    },
  );

  it('blocks an add once the reload shows the same name added elsewhere', async () => {
    await renderTab(addConfig());
    const form = openForm('MY_REGION', 'eu-west');
    vi.mocked(patchConfig).mockRejectedValueOnce(conflict());
    const base = addConfig();
    vi.mocked(getConfig).mockResolvedValueOnce(
      addConfig({
        source_version: v(2),
        entries: [
          ...base.entries,
          entry({ key: 'MY_REGION', category: 'network', custom: true, value: 'us-east' }),
        ],
      }),
    );

    fireEvent.click(within(form).getByRole('button', { name: 'Add variable' }));

    expect(await within(form).findByRole('alert')).toHaveTextContent(
      'MY_REGION was added elsewhere in the meantime, so it was not added here. Edit it in its category (Network).',
    );
    // The page shows it where it is edited.
    expect(await within(section('Network')).findByLabelText('MY_REGION')).toHaveValue('us-east');
    fireEvent.click(within(form).getByRole('button', { name: 'Add again' }));
    expect(await within(form).findByRole('alert')).toHaveTextContent(
      'MY_REGION is already listed. Edit it in its category.',
    );
    expect(patchConfig).toHaveBeenCalledTimes(1);
  });

  it('keeps the version when the reload fails, so adding again conflicts again', async () => {
    await renderTab(addConfig());
    const form = openForm('MY_REGION', 'eu-west');
    vi.mocked(patchConfig).mockRejectedValueOnce(conflict());
    vi.mocked(getConfig).mockRejectedValueOnce(new Error('network down'));

    fireEvent.click(within(form).getByRole('button', { name: 'Add variable' }));

    expect(await within(form).findByRole('alert')).toHaveTextContent(
      /the latest configuration could not be loaded\. Your entry is kept; try adding it again\./,
    );
    expect(within(form).getByLabelText('Value')).toHaveValue('eu-west');

    vi.mocked(patchConfig).mockRejectedValueOnce(conflict());
    vi.mocked(getConfig).mockResolvedValueOnce(addConfig({ source_version: v(2) }));
    fireEvent.click(within(form).getByRole('button', { name: 'Add again' }));
    expect(await within(form).findByRole('alert')).toHaveTextContent(
      /The latest configuration is shown now/,
    );
    expect(vi.mocked(patchConfig).mock.calls.map((call) => call[1])).toEqual([
      { expectedVersion: v(1) },
      { expectedVersion: v(1) },
    ]);
  });

  it('waits for the reload before it can be added again', async () => {
    await renderTab(addConfig());
    const form = openForm('MY_REGION', 'eu-west');
    vi.mocked(patchConfig).mockRejectedValueOnce(conflict());
    let land: (config: ConfigResponse) => void = () => undefined;
    vi.mocked(getConfig).mockReturnValueOnce(
      new Promise((resolve) => {
        land = resolve;
      }),
    );

    fireEvent.click(within(form).getByRole('button', { name: 'Add variable' }));
    const pending = await within(form).findByRole('button', { name: 'Loading latest…' });
    expect(pending).toBeDisabled();
    fireEvent.submit(form);
    expect(patchConfig).toHaveBeenCalledTimes(1);

    land(addConfig({ source_version: v(2) }));
    await within(form).findByRole('button', { name: 'Add again' });
    expect(patchConfig).toHaveBeenCalledTimes(1);
  });

  it('does not move along with a save that only reports a newer version', async () => {
    await renderTab(addConfig());
    const form = openForm('MY_REGION', 'eu-west');
    const email = section('Email (SMTP)');
    fireEvent.change(within(email).getByLabelText('SMTP_PORT'), { target: { value: '2525' } });
    // Saved as revision 2; revision 3 is someone else's.
    vi.mocked(patchConfig).mockResolvedValueOnce(
      addConfig({ source_version: v(3), saved_version: v(2) }),
    );
    save('Email (SMTP)');
    await waitFor(() => expect(saveButton('Email (SMTP)')).toBeNull());

    fireEvent.click(within(form).getByRole('button', { name: 'Add variable' }));
    await waitFor(() => expect(patchConfig).toHaveBeenCalledTimes(2));
    expect(vi.mocked(patchConfig).mock.calls[1][1]).toEqual({ expectedVersion: v(2) });
  });

  it('opens on the version shown when it opens, after closing on another', async () => {
    await renderTab(addConfig());
    fireEvent.click(screen.getByRole('button', { name: 'Add variable' }));
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
    const email = section('Email (SMTP)');
    fireEvent.change(within(email).getByLabelText('SMTP_PORT'), { target: { value: '2525' } });
    vi.mocked(patchConfig).mockResolvedValueOnce(
      addConfig({ source_version: v(5), saved_version: v(2) }),
    );
    save('Email (SMTP)');
    await waitFor(() => expect(saveButton('Email (SMTP)')).toBeNull());

    const form = openForm('MY_REGION', 'eu-west');
    fireEvent.click(within(form).getByRole('button', { name: 'Add variable' }));
    await waitFor(() => expect(patchConfig).toHaveBeenCalledTimes(2));
    expect(vi.mocked(patchConfig).mock.calls[1][1]).toEqual({ expectedVersion: v(5) });
  });
});

describe('security-relevant settings', () => {
  /** The configuration of a backend that marks what needs the password. */
  function guardedConfig(): ConfigResponse {
    const base = makeConfig();
    return {
      ...base,
      entries: [
        ...base.entries.map((item) => ({
          ...item,
          security_relevant: item.category !== 'general',
        })),
        entry({
          key: 'SITE_NAME',
          category: 'general',
          value: 'Gateway',
          security_relevant: false,
        }),
      ],
      categories: [
        ...base.categories,
        { id: 'general', label: 'General', description: 'Site identity.' },
      ],
    };
  }

  it('asks for the password before it saves one, and sends it with the save', async () => {
    await renderTab(guardedConfig());
    fireEvent.change(screen.getByLabelText('SMTP_PORT'), { target: { value: '2525' } });
    save('Email (SMTP)');

    const dialog = await screen.findByRole('dialog');
    expect(dialog).toHaveTextContent('SMTP_PORT');
    expect(patchConfig).not.toHaveBeenCalled();
    fireEvent.click(within(dialog).getByRole('button', { name: 'Save changes' }));
    expect(await within(dialog).findByRole('alert')).toHaveTextContent(
      'Enter your password to save these settings.',
    );
    expect(patchConfig).not.toHaveBeenCalled();

    fireEvent.change(within(dialog).getByLabelText('Your password'), {
      target: { value: 'admin-password' },
    });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Save changes' }));

    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(patchConfig).toHaveBeenCalledTimes(1);
    expect(vi.mocked(patchConfig).mock.calls[0][0]).toEqual({
      values: { SMTP_PORT: 2525 },
      password: 'admin-password',
    });
  });

  it('sends the password with each reset it guards, and asks nothing for the others', async () => {
    vi.mocked(resetConfigKey).mockResolvedValue(guardedConfig());
    vi.mocked(patchConfig).mockResolvedValue(guardedConfig());
    await renderTab(guardedConfig());
    fireEvent.click(screen.getByRole('button', { name: 'Reset SMTP_PORT' }));
    save('Email (SMTP)');
    const dialog = await screen.findByRole('dialog');
    fireEvent.change(within(dialog).getByLabelText('Your password'), {
      target: { value: 'admin-password' },
    });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Save changes' }));
    await waitFor(() => expect(resetConfigKey).toHaveBeenCalledTimes(1));
    expect(vi.mocked(resetConfigKey).mock.calls[0]).toEqual([
      'SMTP_PORT',
      { password: 'admin-password' },
    ]);

    // A setting that is not security-relevant saves on the click.
    fireEvent.change(screen.getByLabelText('SITE_NAME'), { target: { value: 'Renamed' } });
    save('General');
    expect(screen.queryByRole('dialog')).toBeNull();
    await waitFor(() => expect(patchConfig).toHaveBeenCalledTimes(1));
    expect(vi.mocked(patchConfig).mock.calls[0][0]).toEqual({ values: { SITE_NAME: 'Renamed' } });
  });

  it('asks for the password to add a variable, which a configuration file reads', async () => {
    await renderTab(guardedConfig());
    fireEvent.click(screen.getByRole('button', { name: 'Add variable' }));
    const form = screen.getByRole('form', { name: 'Add variable' });
    fireEvent.change(within(form).getByLabelText('Name'), { target: { value: 'MY_REGION' } });
    fireEvent.change(within(form).getByLabelText('Value'), { target: { value: 'eu' } });
    fireEvent.click(within(form).getByRole('button', { name: 'Add variable' }));
    expect(await within(form).findByRole('alert')).toHaveTextContent('Enter your password');
    expect(patchConfig).not.toHaveBeenCalled();

    fireEvent.change(within(form).getByLabelText('Your password'), {
      target: { value: 'admin-password' },
    });
    fireEvent.click(within(form).getByRole('button', { name: 'Add variable' }));
    await waitFor(() => expect(patchConfig).toHaveBeenCalledTimes(1));
    expect(vi.mocked(patchConfig).mock.calls[0][0]).toEqual({
      values: { MY_REGION: 'eu' },
      secrets: { MY_REGION: false },
      password: 'admin-password',
    });
  });
});

describe('an administrator who confirms through single sign-on', () => {
  /** Back from the provider, confirmed: no password is asked for. */
  function confirmedSso() {
    const settle = vi.fn();
    adminSso.current = {
      provider: { id: 'okta', name: 'Okta' },
      purpose: 'admin_action',
      confirmed: true,
      draft: null,
      settle,
      returnTo: '/dashboard/admin/settings',
      userId: 'u-admin',
    };
    return settle;
  }

  function guardedConfig(): ConfigResponse {
    const base = makeConfig();
    return {
      ...base,
      entries: base.entries.map((item) => ({ ...item, security_relevant: true })),
    };
  }

  afterEach(() => {
    adminSso.current = null;
  });

  it('spends the confirmation on a guarded save, so the next one asks again', async () => {
    const settle = confirmedSso();
    await renderTab(guardedConfig());
    fireEvent.change(screen.getByLabelText('SMTP_PORT'), { target: { value: '2525' } });
    save('Email (SMTP)');

    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).queryByLabelText('Your password')).not.toBeInTheDocument();
    expect(within(dialog).getByText('Identity confirmed. You can continue.')).toBeInTheDocument();
    fireEvent.click(within(dialog).getByRole('button', { name: 'Save changes' }));

    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(patchConfig).toHaveBeenCalledTimes(1);
    expect(settle).toHaveBeenCalledTimes(1);
    expect(settle).toHaveBeenCalledWith();
  });

  it('adds a variable without a password, and spends the confirmation', async () => {
    const settle = confirmedSso();
    await renderTab();
    fireEvent.click(screen.getByRole('button', { name: 'Add variable' }));
    const form = screen.getByRole('form', { name: 'Add variable' });
    expect(within(form).queryByLabelText('Your password')).not.toBeInTheDocument();
    fireEvent.change(within(form).getByLabelText('Name'), { target: { value: 'MY_REGION' } });
    fireEvent.change(within(form).getByLabelText('Value'), { target: { value: 'eu' } });
    fireEvent.click(within(form).getByRole('button', { name: 'Add variable' }));

    await waitFor(() => expect(patchConfig).toHaveBeenCalledTimes(1));
    expect(settle).toHaveBeenCalledTimes(1);
    expect(settle).toHaveBeenCalledWith();
  });

  it('sends nothing when one save would need it twice: two resets, or a reset and a change', async () => {
    const settle = confirmedSso();
    await renderTab(guardedConfig());
    const email = within(section('Email (SMTP)'));
    fireEvent.click(email.getByRole('button', { name: 'Reset SMTP_PASSWORD' }));
    fireEvent.change(screen.getByLabelText('SMTP_PORT'), { target: { value: '2525' } });
    save('Email (SMTP)');

    expect(
      await screen.findByText(/confirms one change at a time\. Save the reset of SMTP_PASSWORD/),
    ).toBeInTheDocument();
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(patchConfig).not.toHaveBeenCalled();
    expect(resetConfigKey).not.toHaveBeenCalled();
    expect(settle).not.toHaveBeenCalled();
  });

  it('still saves a single guarded reset with it', async () => {
    const settle = confirmedSso();
    await renderTab(guardedConfig());
    const email = within(section('Email (SMTP)'));
    fireEvent.click(email.getByRole('button', { name: 'Reset SMTP_PORT' }));
    save('Email (SMTP)');
    const dialog = await screen.findByRole('dialog');
    fireEvent.click(within(dialog).getByRole('button', { name: 'Save changes' }));

    await waitFor(() => expect(resetConfigKey).toHaveBeenCalledTimes(1));
    expect(settle).toHaveBeenCalledWith();
  });

  it('spends it when the gateway refuses the save too', async () => {
    const settle = confirmedSso();
    const refusal = new APIError(
      'BAD_REQUEST',
      "Confirm your identity with your organization's sign-in first.",
      400,
    );
    vi.mocked(patchConfig).mockRejectedValueOnce(refusal);
    await renderTab(guardedConfig());
    fireEvent.change(screen.getByLabelText('SMTP_PORT'), { target: { value: '2525' } });
    save('Email (SMTP)');
    const dialog = await screen.findByRole('dialog');
    fireEvent.click(within(dialog).getByRole('button', { name: 'Save changes' }));

    await waitFor(() => expect(settle).toHaveBeenCalledWith(refusal));
  });

  it('spends it on a backup with secret values, accepted or refused', async () => {
    const settle = confirmedSso();
    const refusal = new APIError('BAD_REQUEST', 'Confirm your identity first.', 400);
    vi.mocked(exportConfigBackup)
      .mockRejectedValueOnce(refusal)
      .mockResolvedValueOnce({ schema_version: 1, secrets_included: true });
    await renderTab();

    fireEvent.click(screen.getByRole('button', { name: 'Backup with secrets' }));
    const dialog = await screen.findByRole('dialog', {
      name: 'Download backup with secret values?',
    });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Download' }));
    await waitFor(() => expect(settle).toHaveBeenCalledWith(refusal));

    fireEvent.click(within(dialog).getByRole('button', { name: 'Download' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
    expect(settle).toHaveBeenLastCalledWith();
    expect(settle).toHaveBeenCalledTimes(2);
  });

  it('spends it on a restore that changes security settings', async () => {
    const settle = confirmedSso();
    vi.mocked(restoreConfigBackup).mockResolvedValueOnce({
      config: makeConfig(),
      immutable_keys_preserved: [],
      security_changes: ['app_config:ADMIN_EMAILS'],
      secrets_not_restored: [],
    });
    vi.mocked(previewConfigRestore).mockResolvedValueOnce({
      security_changes: ['app_config:ADMIN_EMAILS'],
      secrets_not_restored: [],
    });
    await renderTab();
    const payload = {
      schema_version: 1,
      secrets_included: false,
      app_config: [{ key: 'ADMIN_EMAILS', value: 'mallory@example.com', source: 'admin' }],
    };
    const file = new File([JSON.stringify(payload)], 'backup.json', { type: 'application/json' });
    Object.defineProperty(file, 'text', { value: async () => JSON.stringify(payload) });
    fireEvent.change(screen.getByLabelText('Select configuration backup file'), {
      target: { files: [file] },
    });
    const dialog = await screen.findByRole('dialog', {
      name: 'Restore configuration from backup?',
    });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Restore configuration' }));

    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
    expect(restoreConfigBackup).toHaveBeenCalledTimes(1);
    expect(settle).toHaveBeenCalledWith();
  });
});
