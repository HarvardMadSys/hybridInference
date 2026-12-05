// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('react-hot-toast', () => ({
  default: { success: vi.fn(), error: vi.fn() },
}));

vi.mock('@/lib/api/admin', () => ({
  cancelBroadcast: vi.fn(),
  createBroadcast: vi.fn(),
  getBroadcastDetail: vi.fn(),
  listBroadcasts: vi.fn(),
  previewBroadcast: vi.fn(),
  sendTestBroadcastEmail: vi.fn(),
}));

let adminEmail: string | null = 'ops@example.test';
vi.mock('@/components/providers', () => ({
  useAuth: () => ({
    state: {
      isAuthenticated: true,
      loading: false,
      user: { id: 'admin-1', email: adminEmail, role: 'admin', is_admin: true },
    },
  }),
}));

import toast from 'react-hot-toast';
import {
  cancelBroadcast,
  createBroadcast,
  getBroadcastDetail,
  listBroadcasts,
  previewBroadcast,
  sendTestBroadcastEmail,
  type BroadcastListItem,
  type BroadcastPreviewResponse,
  type CreateBroadcastResponse,
} from '@/lib/api/admin';
import { SiteConfigProvider } from '@/components/providers/SiteConfigProvider';
import { buildTimeSiteConfig } from '@/config/site-config';
import { chooseOption, openOptions } from '@/test-utils/select';
import { BroadcastsTab } from './BroadcastsTab';
import { escapingScreenReaderText, uncontainedGrids } from './__tests__/layoutContainment';

const BROADCAST: BroadcastListItem = {
  id: 'b1',
  subject: 'Maintenance tonight',
  status: 'sent',
  recipient_count: 2,
  scheduled_at: null,
  sent_at: '2026-10-22T10:00:00Z',
  created_by: 'admin',
  created_at: '2026-10-22T09:00:00Z',
};

const SCHEDULED: BroadcastListItem = {
  id: 'b1',
  subject: 'November maintenance',
  status: 'scheduled',
  recipient_count: 42,
  scheduled_at: '2026-11-01T09:30:00Z',
  sent_at: null,
  created_by: 'admin',
  created_at: '2026-10-20T00:00:00Z',
};

function previewOf(count: number, subject = 'Hello'): BroadcastPreviewResponse {
  return {
    recipient_count: count,
    rendered_subject: subject,
    rendered_body_html: '<p>Hi</p>',
    rendered_body_text: 'Hi',
  };
}

const CREATED: CreateBroadcastResponse = {
  id: 'b2',
  status: 'scheduled',
  recipient_count: 12,
  scheduled_at: null,
};

const BASE_REQUEST = {
  template_key: null,
  template_vars: {},
  subject: 'Hello',
  body_markdown: 'Hi there',
  body_text: '',
  target_roles: ['free', 'pro', 'internal', 'admin'],
  target_statuses: ['active'],
  // A native threshold in the runtime's accounting currency (USD by default).
  min_spend_today: null,
  currency: 'USD',
};

let nativeConfirm: ReturnType<typeof vi.fn>;

beforeEach(() => {
  vi.clearAllMocks();
  adminEmail = 'ops@example.test';
  vi.mocked(listBroadcasts).mockResolvedValue({ total: 0, broadcasts: [] });
  vi.mocked(previewBroadcast).mockResolvedValue(previewOf(12));
  vi.mocked(getBroadcastDetail).mockResolvedValue({
    broadcast: BROADCAST,
    total_recipients: 1,
    recipients: [
      { user_id: 'u1', email: 'a@example.com', status: 'sent', error: null, sent_at: null },
    ],
  });
  // No prompt in this tab is a native one: a call here is a regression.
  nativeConfirm = vi.fn(() => true);
  vi.stubGlobal('confirm', nativeConfirm);
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

function dialog() {
  return screen.getByRole('dialog');
}

function clickInDialog(name: string) {
  fireEvent.click(within(dialog()).getByRole('button', { name }));
}

function expectNoWrites() {
  expect(createBroadcast).not.toHaveBeenCalled();
  expect(sendTestBroadcastEmail).not.toHaveBeenCalled();
  expect(cancelBroadcast).not.toHaveBeenCalled();
}

const cnyConfig = { ...buildTimeSiteConfig, accounting: { currency: 'CNY' as const } };

/** Open the composer and write the subject and body of BASE_REQUEST. */
async function renderComposed(ui: React.ReactElement = <BroadcastsTab />) {
  render(ui);
  await waitFor(() => expect(listBroadcasts).toHaveBeenCalled());
  fireEvent.click(screen.getByRole('button', { name: 'Compose email' }));
  fireEvent.change(screen.getByPlaceholderText('Email subject'), { target: { value: 'Hello' } });
  fireEvent.change(screen.getByLabelText('Body (Markdown)'), { target: { value: 'Hi there' } });
}

describe('BroadcastsTab', () => {
  describe('composer and history', () => {
    beforeEach(() => {
      vi.mocked(listBroadcasts).mockResolvedValue({ total: 1, broadcasts: [BROADCAST] });
    });

    it('shows the history first and opens the composer on request', async () => {
      render(<BroadcastsTab />);
      await screen.findByText('Maintenance tonight');

      expect(screen.queryByLabelText('Template')).not.toBeInTheDocument();
      fireEvent.click(screen.getByRole('button', { name: 'Compose email' }));
      expect(screen.getByRole('group', { name: 'New broadcast' })).toBeInTheDocument();
      expect(screen.getByLabelText('Subject')).toHaveFocus();
    });

    it('keeps what was typed while the composer is hidden', async () => {
      render(<BroadcastsTab />);
      await screen.findByText('Maintenance tonight');
      fireEvent.click(screen.getByRole('button', { name: 'Compose email' }));
      fireEvent.change(screen.getByLabelText('Subject'), { target: { value: 'Heads up' } });

      fireEvent.click(screen.getByRole('button', { name: 'Hide' }));
      expect(screen.queryByLabelText('Subject')).not.toBeInTheDocument();
      expect(screen.getByRole('button', { name: 'Resume draft' })).toHaveFocus();

      fireEvent.click(screen.getByRole('button', { name: 'Resume draft' }));
      expect(screen.getByLabelText('Subject')).toHaveValue('Heads up');
      expect(screen.getByLabelText('Subject')).toHaveFocus();
      expectNoWrites();
    });

    it('labels the composer fields', async () => {
      render(<BroadcastsTab />);
      await screen.findByText('Maintenance tonight');
      fireEvent.click(screen.getByRole('button', { name: 'Compose email' }));

      expect(screen.getByRole('combobox', { name: 'Template' })).toHaveTextContent('Custom');
      expect(screen.getByLabelText('Subject')).toBeInTheDocument();
      expect(screen.getByLabelText('Body (Markdown)')).toBeInTheDocument();
      expect(screen.getByLabelText('Minimum spend today (USD)')).toBeInTheDocument();
      const roles = screen.getByRole('group', { name: 'Roles' });
      // Every role, pro included, receives the broadcast unless it is unticked.
      for (const role of ['Free', 'Pro', 'Internal', 'Admin']) {
        expect(within(roles).getByRole('checkbox', { name: role })).toBeChecked();
      }
      expect(screen.getByRole('group', { name: 'Statuses' })).toBeInTheDocument();
      expect(screen.getByRole('radio', { name: 'Send now' })).toBeChecked();
    });

    it('blocks sending while the spend threshold is not a number', async () => {
      render(<BroadcastsTab />);
      await screen.findByText('Maintenance tonight');
      fireEvent.click(screen.getByRole('button', { name: 'Compose email' }));

      const spend = screen.getByLabelText('Minimum spend today (USD)');
      fireEvent.change(spend, { target: { value: '-1' } });

      expect(spend).toHaveAttribute('aria-invalid', 'true');
      expect(screen.getByRole('button', { name: 'Send now' })).toBeDisabled();
      expect(screen.getByRole('button', { name: 'Preview and count' })).toBeDisabled();
      expect(screen.getByRole('button', { name: 'Send test to me' })).toBeDisabled();
    });

    it('opens a broadcast’s recipients from a button, not only a row click', async () => {
      render(<BroadcastsTab />);
      const history = await screen.findByRole('region', { name: 'Email broadcasts' });
      const toggle = within(history).getByRole('button', {
        name: 'Show recipients of Maintenance tonight',
      });
      expect(toggle).toHaveAttribute('aria-expanded', 'false');

      fireEvent.click(toggle);

      // Opens at once, with a loading line, then the list.
      expect(toggle).toHaveAttribute('aria-expanded', 'true');
      expect(await within(history).findByText('Recipients (1)')).toBeInTheDocument();
      expect(getBroadcastDetail).toHaveBeenCalledTimes(1);
      expect(getBroadcastDetail).toHaveBeenCalledWith('b1');
      expect(escapingScreenReaderText(history)).toEqual([]);

      fireEvent.click(
        within(history).getByRole('button', { name: 'Hide recipients of Maintenance tonight' }),
      );
      await waitFor(() => expect(within(history).queryByText('Recipients (1)')).toBeNull());
      expect(getBroadcastDetail).toHaveBeenCalledTimes(1);
    });

    it('shows a failed recipients load in place and retries it', async () => {
      vi.mocked(getBroadcastDetail).mockRejectedValueOnce(new Error('timeout'));
      render(<BroadcastsTab />);
      const history = await screen.findByRole('region', { name: 'Email broadcasts' });

      fireEvent.click(
        within(history).getByRole('button', { name: 'Show recipients of Maintenance tonight' }),
      );
      const alert = await within(history).findByRole('alert');
      expect(alert).toHaveTextContent('Recipients could not be loaded: timeout');

      fireEvent.click(within(alert).getByRole('button', { name: 'Retry' }));
      expect(await within(history).findByText('Recipients (1)')).toBeInTheDocument();
      expect(getBroadcastDetail).toHaveBeenCalledTimes(2);
    });

    it('keeps a wide Markdown preview inside the composer on a narrow screen', async () => {
      render(<BroadcastsTab />);
      await screen.findByText('Maintenance tonight');
      fireEvent.click(screen.getByRole('button', { name: 'Compose email' }));
      const cells = Array.from({ length: 6 }, () => 'X'.repeat(80));
      fireEvent.change(screen.getByLabelText('Body (Markdown)'), {
        target: {
          value: `| ${cells.join(' | ')} |\n|${'---|'.repeat(6)}\n| ${cells.join(' | ')} |`,
        },
      });

      const composer = screen.getByRole('group', { name: 'New broadcast' });
      const rendered = within(composer).getByRole('table');
      expect(uncontainedGrids(rendered, composer)).toEqual([]);
    });

    it('keeps the draft when the current template is chosen again', async () => {
      render(<BroadcastsTab />);
      await screen.findByText('Maintenance tonight');
      fireEvent.click(screen.getByRole('button', { name: 'Compose email' }));
      fireEvent.change(screen.getByLabelText('Subject'), { target: { value: 'Heads up' } });
      fireEvent.change(screen.getByLabelText('Body (Markdown)'), {
        target: { value: 'Draft body' },
      });

      chooseOption('Template', 'Custom');
      expect(screen.getByLabelText('Subject')).toHaveValue('Heads up');
      expect(screen.getByLabelText('Body (Markdown)')).toHaveValue('Draft body');

      // A different template still starts from a clean slate, as before.
      chooseOption('Template', 'Maintenance Notice');
      expect(screen.getByRole('combobox', { name: 'Template' })).toHaveTextContent(
        'Maintenance Notice',
      );
      chooseOption('Template', 'Custom');
      expect(screen.getByLabelText('Subject')).toHaveValue('');
    });

    it('browsing, dismissing or choosing a template sends nothing and asks nothing', async () => {
      render(<BroadcastsTab />);
      await screen.findByText('Maintenance tonight');
      fireEvent.click(screen.getByRole('button', { name: 'Compose email' }));
      const template = screen.getByRole('combobox', { name: 'Template' });
      openOptions(template);
      fireEvent.keyDown(template, { key: 'Escape' });
      chooseOption('Template', 'Announcement');
      chooseOption('Template', 'Announcement');

      expect(screen.queryByRole('dialog')).toBeNull();
      expect(previewBroadcast).not.toHaveBeenCalled();
      expectNoWrites();
    });

    it('sends nothing when Enter is pressed in a field', async () => {
      render(<BroadcastsTab />);
      await screen.findByText('Maintenance tonight');
      fireEvent.click(screen.getByRole('button', { name: 'Compose email' }));
      const subject = screen.getByLabelText('Subject');
      fireEvent.change(subject, { target: { value: 'Heads up' } });
      fireEvent.keyDown(subject, { key: 'Enter' });

      // The composer is no form, so Enter has nothing to submit.
      expect(subject.closest('form')).toBeNull();
      expect(screen.queryByRole('dialog')).toBeNull();
      expect(previewBroadcast).not.toHaveBeenCalled();
      expectNoWrites();
    });
  });

  it('runs Preview and count directly: no confirmation, nothing written', async () => {
    await renderComposed();
    fireEvent.click(screen.getByRole('button', { name: 'Preview and count' }));
    expect(await screen.findByText(/12 recipient/)).toHaveTextContent(
      '12 recipients match your filters',
    );
    expect(vi.mocked(previewBroadcast).mock.calls).toEqual([[BASE_REQUEST]]);
    expect(screen.queryByRole('dialog')).toBeNull();
    expectNoWrites();
  });

  describe('send now', () => {
    it('confirms with the previewed count and timing; Cancel writes nothing; Confirm sends once', async () => {
      vi.mocked(createBroadcast).mockResolvedValue(CREATED);
      await renderComposed();
      fireEvent.click(screen.getByRole('button', { name: 'Preview and count' }));
      await screen.findByText(/match your filters/);

      fireEvent.click(screen.getByRole('button', { name: 'Send now' }));
      const review = await screen.findByRole('dialog', {
        name: 'Send this broadcast to 12 recipients now?',
      });
      expect(review).toHaveTextContent('Recipients12 matching right now');
      expect(review).toHaveTextContent('SubjectHello');
      expect(review).toHaveTextContent('Rolesfree, pro, internal, admin');
      expect(review).toHaveTextContent('Statusesactive');
      expect(review).toHaveTextContent('DeliveryImmediately');
      expect(review).toHaveTextContent('cannot be recalled');
      // The fresh preview is reused rather than counted again.
      expect(previewBroadcast).toHaveBeenCalledTimes(1);
      expect(within(review).getByRole('button', { name: 'Cancel' })).toHaveFocus();
      expect(createBroadcast).not.toHaveBeenCalled();

      clickInDialog('Cancel');
      expect(screen.queryByRole('dialog')).toBeNull();
      expect(createBroadcast).not.toHaveBeenCalled();

      fireEvent.click(screen.getByRole('button', { name: 'Send now' }));
      clickInDialog('Send to 12 recipients');
      await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
      expect(vi.mocked(createBroadcast).mock.calls).toEqual([
        [{ ...BASE_REQUEST, scheduled_at: null }],
      ]);
      expect(toast.success).toHaveBeenCalledWith('Broadcast queued');
      expect(listBroadcasts).toHaveBeenCalledTimes(2);
      expect(nativeConfirm).not.toHaveBeenCalled();
    });

    it('counts the recipients first when there is no preview for the current content', async () => {
      vi.mocked(previewBroadcast)
        .mockResolvedValueOnce(previewOf(12))
        .mockResolvedValueOnce(previewOf(7));
      await renderComposed();
      fireEvent.click(screen.getByRole('button', { name: 'Preview and count' }));
      await screen.findByText(/match your filters/);

      // Changing the audience makes that count stale: it is hidden and recounted.
      fireEvent.click(screen.getByLabelText('Free'));
      expect(screen.queryByText(/match your filters/)).toBeNull();
      fireEvent.click(screen.getByRole('button', { name: 'Send now' }));

      const review = await screen.findByRole('dialog', {
        name: 'Send this broadcast to 7 recipients now?',
      });
      expect(review).toHaveTextContent('Rolespro, internal, admin');
      expect(vi.mocked(previewBroadcast).mock.calls[1]).toEqual([
        { ...BASE_REQUEST, target_roles: ['pro', 'internal', 'admin'] },
      ]);
      expect(createBroadcast).not.toHaveBeenCalled();
    });

    it('opens no confirmation when the recipient count cannot be computed', async () => {
      vi.mocked(previewBroadcast).mockRejectedValueOnce(new Error('subject is required'));
      await renderComposed();
      fireEvent.click(screen.getByRole('button', { name: 'Send now' }));
      await waitFor(() => expect(toast.error).toHaveBeenCalledWith('subject is required'));
      expect(screen.queryByRole('dialog')).toBeNull();
      expect(createBroadcast).not.toHaveBeenCalled();
    });

    it('blocks a second Confirm and closing while sending', async () => {
      let finish!: (value: CreateBroadcastResponse) => void;
      vi.mocked(createBroadcast).mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            finish = resolve;
          }),
      );
      await renderComposed();
      fireEvent.click(screen.getByRole('button', { name: 'Send now' }));
      await screen.findByRole('dialog');
      clickInDialog('Send to 12 recipients');

      expect(within(dialog()).getByRole('button', { name: 'Sending…' })).toBeDisabled();
      expect(within(dialog()).getByRole('button', { name: 'Cancel' })).toBeDisabled();
      expect(screen.getByRole('button', { name: 'Send now' })).toBeDisabled();
      expect(screen.getByRole('button', { name: 'Send test to me' })).toBeDisabled();
      fireEvent.click(within(dialog()).getByRole('button', { name: 'Sending…' }));
      fireEvent.keyDown(window, { key: 'Escape' });
      expect(screen.getByRole('dialog')).toBeInTheDocument();
      expect(createBroadcast).toHaveBeenCalledTimes(1);

      finish(CREATED);
      await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
      expect(createBroadcast).toHaveBeenCalledTimes(1);
    });

    it('keeps the dialog with the error after a failure, and retries the same send', async () => {
      vi.mocked(createBroadcast)
        .mockRejectedValueOnce(new Error('Failed to register broadcast with scheduler'))
        .mockResolvedValueOnce(CREATED);
      await renderComposed();
      fireEvent.click(screen.getByRole('button', { name: 'Send now' }));
      await screen.findByRole('dialog');
      clickInDialog('Send to 12 recipients');

      expect(await within(dialog()).findByRole('alert')).toHaveTextContent(
        'Failed to register broadcast with scheduler',
      );
      expect(screen.getByPlaceholderText('Email subject')).toHaveValue('Hello');
      clickInDialog('Send to 12 recipients');
      await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
      expect(vi.mocked(createBroadcast).mock.calls).toEqual([
        [{ ...BASE_REQUEST, scheduled_at: null }],
        [{ ...BASE_REQUEST, scheduled_at: null }],
      ]);
    });

    it('keeps the draft and a fresh count when the composer is hidden and resumed', async () => {
      vi.mocked(createBroadcast).mockResolvedValue(CREATED);
      await renderComposed();
      fireEvent.click(screen.getByRole('button', { name: 'Preview and count' }));
      await screen.findByText(/match your filters/);

      fireEvent.click(screen.getByRole('button', { name: 'Hide' }));
      fireEvent.click(screen.getByRole('button', { name: 'Resume draft' }));
      expect(screen.getByPlaceholderText('Email subject')).toHaveValue('Hello');
      fireEvent.click(screen.getByRole('button', { name: 'Send now' }));
      await screen.findByRole('dialog', { name: 'Send this broadcast to 12 recipients now?' });
      expect(previewBroadcast).toHaveBeenCalledTimes(1);
      clickInDialog('Send to 12 recipients');
      await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
      expect(vi.mocked(createBroadcast).mock.calls).toEqual([
        [{ ...BASE_REQUEST, scheduled_at: null }],
      ]);
    });
  });

  describe('schedule', () => {
    it('needs a time, then confirms the schedule and audience and sends its ISO time', async () => {
      vi.mocked(previewBroadcast).mockResolvedValue(previewOf(3));
      vi.mocked(createBroadcast).mockResolvedValue(CREATED);
      await renderComposed();
      fireEvent.click(screen.getByLabelText('Schedule for later'));
      expect(screen.getByRole('button', { name: 'Schedule' })).toBeDisabled();
      expect(screen.getByText('Choose a date and time to schedule the broadcast.')).toBeVisible();

      fireEvent.change(screen.getByLabelText('Scheduled send time'), {
        target: { value: '2026-11-01T09:30' },
      });
      fireEvent.change(screen.getByLabelText('Minimum spend today (USD)'), {
        target: { value: '5' },
      });
      fireEvent.click(screen.getByRole('button', { name: 'Schedule' }));

      const when = new Date('2026-11-01T09:30');
      const review = await screen.findByRole('dialog', {
        name: 'Schedule this broadcast for 3 recipients?',
      });
      expect(review).toHaveTextContent(`Delivery${when.toLocaleString('en-US')}`);
      expect(review).toHaveTextContent('Spend today (UTC)More than $5');
      expect(review).toHaveTextContent('can be cancelled from Send History');
      expect(createBroadcast).not.toHaveBeenCalled();

      clickInDialog('Schedule');
      await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
      expect(vi.mocked(createBroadcast).mock.calls).toEqual([
        [{ ...BASE_REQUEST, min_spend_today: 5, scheduled_at: when.toISOString() }],
      ]);
      expect(toast.success).toHaveBeenCalledWith('Broadcast scheduled');
    });
  });

  describe('in a CNY runtime', () => {
    it('labels, reviews and sends the spend threshold in CNY', async () => {
      vi.mocked(previewBroadcast).mockResolvedValue(previewOf(3));
      vi.mocked(createBroadcast).mockResolvedValue(CREATED);
      await renderComposed(
        <SiteConfigProvider initialConfig={cnyConfig}>
          <BroadcastsTab />
        </SiteConfigProvider>,
      );

      expect(screen.queryByLabelText('Minimum spend today (USD)')).toBeNull();
      fireEvent.change(screen.getByLabelText('Minimum spend today (CNY)'), {
        target: { value: '35' },
      });
      fireEvent.click(screen.getByRole('button', { name: 'Send now' }));

      const review = await screen.findByRole('dialog', {
        name: 'Send this broadcast to 3 recipients now?',
      });
      expect(review).toHaveTextContent('Spend today (UTC)More than ¥35');
      expect(review).not.toHaveTextContent('$');
      expect(vi.mocked(previewBroadcast).mock.calls).toEqual([
        [{ ...BASE_REQUEST, min_spend_today: 35, currency: 'CNY' }],
      ]);

      clickInDialog('Send to 3 recipients');
      await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
      expect(vi.mocked(createBroadcast).mock.calls).toEqual([
        [{ ...BASE_REQUEST, min_spend_today: 35, currency: 'CNY', scheduled_at: null }],
      ]);
    });
  });

  it('keeps the spend validation: an invalid threshold blocks preview, test and send', async () => {
    await renderComposed();
    fireEvent.change(screen.getByLabelText('Minimum spend today (USD)'), {
      target: { value: '-1' },
    });
    expect(screen.getByText('Please enter a valid non-negative number.')).toBeVisible();
    expect(screen.getByRole('button', { name: 'Preview and count' })).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Send test to me' })).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Send now' })).toBeDisabled();
  });

  describe('test send', () => {
    it('sends one test on the click, to the recipient the button names', async () => {
      vi.mocked(sendTestBroadcastEmail).mockResolvedValue(undefined);
      await renderComposed();
      const button = screen.getByRole('button', { name: 'Send test to me' });
      expect(button).toHaveAttribute(
        'title',
        'Only ops@example.test receives it, with [TEST] before the subject.',
      );

      fireEvent.click(button);
      expect(screen.queryByRole('dialog')).toBeNull();
      await waitFor(() =>
        expect(toast.success).toHaveBeenCalledWith('Test email sent to your address'),
      );
      expect(vi.mocked(sendTestBroadcastEmail).mock.calls).toEqual([[BASE_REQUEST]]);
      expect(createBroadcast).not.toHaveBeenCalled();
    });

    it('holds the sends while a test is sent, and a second click sends nothing', async () => {
      let finish!: () => void;
      vi.mocked(sendTestBroadcastEmail).mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            finish = () => resolve(undefined);
          }),
      );
      await renderComposed();
      fireEvent.click(screen.getByRole('button', { name: 'Send test to me' }));

      const sending = screen.getByRole('button', { name: 'Sending…' });
      expect(sending).toBeDisabled();
      expect(screen.getByRole('button', { name: 'Send now' })).toBeDisabled();
      fireEvent.click(sending);
      expect(sendTestBroadcastEmail).toHaveBeenCalledTimes(1);

      await act(async () => finish());
      expect(screen.getByRole('button', { name: 'Send test to me' })).toBeEnabled();
      expect(sendTestBroadcastEmail).toHaveBeenCalledTimes(1);
      expect(createBroadcast).not.toHaveBeenCalled();
    });

    it('opens no send review when a Send now count lands while a test is sent, and queues none', async () => {
      // Send now counts the recipients first; the count is still out when the
      // test is sent, and lands while the test send runs.
      let finishCount!: (value: BroadcastPreviewResponse) => void;
      vi.mocked(previewBroadcast).mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            finishCount = resolve;
          }),
      );
      let finishTest!: () => void;
      vi.mocked(sendTestBroadcastEmail).mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            finishTest = () => resolve(undefined);
          }),
      );
      await renderComposed();
      fireEvent.click(screen.getByRole('button', { name: 'Send now' }));
      fireEvent.click(screen.getByRole('button', { name: 'Send test to me' }));
      expect(sendTestBroadcastEmail).toHaveBeenCalledTimes(1);

      // The broadcast's review does not open over the running test send…
      await act(async () => finishCount(previewOf(1234)));
      expect(screen.queryByRole('dialog')).toBeNull();
      await act(async () => finishTest());
      expect(vi.mocked(sendTestBroadcastEmail).mock.calls).toEqual([[BASE_REQUEST]]);

      // …nor after it: the send needs Send now and its own review.
      expect(screen.queryByRole('dialog')).toBeNull();
      fireEvent.click(screen.getByRole('button', { name: 'Send now' }));
      expect(
        await screen.findByRole('dialog', { name: 'Send this broadcast to 1234 recipients now?' }),
      ).toBeInTheDocument();
      expect(createBroadcast).not.toHaveBeenCalled();
    });

    it('says so when the account has no email, and shows the server refusal', async () => {
      adminEmail = null;
      vi.mocked(sendTestBroadcastEmail).mockRejectedValueOnce(
        new Error('Your account has no email address'),
      );
      await renderComposed();
      const button = screen.getByRole('button', { name: 'Send test to me' });
      expect(button).toHaveAttribute(
        'title',
        'Your account has no email address, so the server has nowhere to send a test.',
      );

      fireEvent.click(button);
      await waitFor(() =>
        expect(toast.error).toHaveBeenCalledWith('Your account has no email address'),
      );
      expect(screen.queryByRole('dialog')).toBeNull();
      expect(toast.success).not.toHaveBeenCalled();
      expect(screen.getByRole('button', { name: 'Send test to me' })).toBeEnabled();
    });
  });

  describe('cancel scheduled delivery', () => {
    it('holds Cancel while a test is sent, then opens its confirmation', async () => {
      vi.mocked(listBroadcasts).mockResolvedValue({ total: 1, broadcasts: [SCHEDULED] });
      let finish!: () => void;
      vi.mocked(sendTestBroadcastEmail).mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            finish = () => resolve(undefined);
          }),
      );
      await renderComposed();
      const cancel = await screen.findByRole('button', {
        name: 'Cancel scheduled broadcast November maintenance',
      });
      fireEvent.click(screen.getByRole('button', { name: 'Send test to me' }));
      // The write flow would ignore a Cancel now, so it waits instead.
      expect(cancel).toBeDisabled();

      await act(async () => finish());
      expect(cancel).toBeEnabled();
      fireEvent.click(cancel);
      expect(
        screen.getByRole('dialog', {
          name: 'Cancel the scheduled broadcast “November maintenance”?',
        }),
      ).toBeInTheDocument();
      expect(cancelBroadcast).not.toHaveBeenCalled();
    });

    it('replaces window.confirm, names the broadcast, and cancels once on Confirm', async () => {
      vi.mocked(listBroadcasts).mockResolvedValue({ total: 1, broadcasts: [SCHEDULED] });
      vi.mocked(cancelBroadcast).mockResolvedValue(undefined);
      render(<BroadcastsTab />);
      const cancel = await screen.findByRole('button', {
        name: 'Cancel scheduled broadcast November maintenance',
      });
      fireEvent.click(cancel);

      const review = screen.getByRole('dialog', {
        name: 'Cancel the scheduled broadcast “November maintenance”?',
      });
      expect(review).toHaveTextContent('It will not be sent to its 42 recipients');
      expect(review).toHaveTextContent(new Date(SCHEDULED.scheduled_at!).toLocaleString('en-US'));
      expect(nativeConfirm).not.toHaveBeenCalled();
      expect(getBroadcastDetail).not.toHaveBeenCalled();

      clickInDialog('Keep scheduled');
      expect(screen.queryByRole('dialog')).toBeNull();
      expect(cancelBroadcast).not.toHaveBeenCalled();

      fireEvent.click(cancel);
      clickInDialog('Cancel broadcast');
      await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
      expect(vi.mocked(cancelBroadcast).mock.calls).toEqual([['b1']]);
      expect(toast.success).toHaveBeenCalledWith('Broadcast cancelled');
      expect(listBroadcasts).toHaveBeenCalledTimes(2);
    });

    it('keeps the dialog with the error when the cancel fails', async () => {
      vi.mocked(listBroadcasts).mockResolvedValue({ total: 1, broadcasts: [SCHEDULED] });
      vi.mocked(cancelBroadcast).mockRejectedValueOnce(new Error('already sending'));
      render(<BroadcastsTab />);
      fireEvent.click(
        await screen.findByRole('button', {
          name: 'Cancel scheduled broadcast November maintenance',
        }),
      );
      clickInDialog('Cancel broadcast');
      expect(await within(dialog()).findByRole('alert')).toHaveTextContent('already sending');
      expect(cancelBroadcast).toHaveBeenCalledTimes(1);
    });
  });
});
