import '@testing-library/jest-dom/vitest';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from 'vitest';

vi.mock('react-hot-toast', () => ({
  default: { success: vi.fn(), error: vi.fn() },
}));

vi.mock('@/lib/api/admin', () => ({
  cancelBroadcast: vi.fn(),
  createBroadcast: vi.fn(),
  getBroadcastDetail: vi.fn(),
  listBroadcasts: vi.fn(),
  previewBroadcast: vi.fn(),
  retryFailedBroadcast: vi.fn(),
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
  retryFailedBroadcast,
  sendTestBroadcastEmail,
  type BroadcastDetailResponse,
  type BroadcastListItem,
  type BroadcastPreviewResponse,
  type CreateBroadcastResponse,
} from '@/lib/api/admin';
import { chooseOption, openOptions } from '@/test-utils/select';
import { BroadcastsTab } from './BroadcastsTab';
import { escapingScreenReaderText } from './__tests__/layoutContainment';
import { typeInto } from '@/test-utils/typeInto';

const BROADCAST: BroadcastListItem = {
  id: 'b1',
  subject: 'Maintenance tonight',
  status: 'sent',
  recipient_count: 2,
  sent_count: 1,
  failed_count: 0,
  pending_count: 0,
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
  sent_count: 0,
  failed_count: 0,
  pending_count: 42,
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
    failure_reasons: [],
    retryable_count: 0,
  });
  // No prompt in this tab is a native one: a call here is a regression.
  nativeConfirm = vi.fn(() => true);
  vi.stubGlobal('confirm', nativeConfirm);
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

/** Whether the page asks before it is left. */
function guarded(): boolean {
  const event = new Event('beforeunload', { cancelable: true });
  window.dispatchEvent(event);
  return event.defaultPrevented;
}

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
  expect(retryFailedBroadcast).not.toHaveBeenCalled();
}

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

    it('keeps what was typed while the composer is hidden', async () => {
      render(<BroadcastsTab />);
      await screen.findByText('Maintenance tonight');
      fireEvent.click(screen.getByRole('button', { name: 'Compose email' }));
      fireEvent.change(screen.getByLabelText('Subject'), { target: { value: 'Heads up' } });

      fireEvent.click(screen.getByRole('button', { name: 'Hide' }));
      expect(screen.queryByLabelText('Subject')).not.toBeInTheDocument();
      expect(screen.getByRole('button', { name: 'Resume draft' })).toHaveFocus();
      expect(guarded()).toBe(true);

      fireEvent.click(screen.getByRole('button', { name: 'Resume draft' }));
      expect(screen.getByLabelText('Subject')).toHaveValue('Heads up');
      expect(screen.getByLabelText('Subject')).toHaveFocus();
      expectNoWrites();
    });

    it.each(['-1', '1o'])('blocks sending while the spend threshold is %s', async (value) => {
      render(<BroadcastsTab />);
      await screen.findByText('Maintenance tonight');
      fireEvent.click(screen.getByRole('button', { name: 'Compose email' }));

      const spend = screen.getByLabelText('Minimum spend today (USD)');
      typeInto(spend, value);

      expect(spend).toHaveAttribute('aria-invalid', 'true');
      expect(screen.getByRole('button', { name: 'Send now' })).toBeDisabled();
      expect(screen.getByRole('button', { name: 'Preview and count' })).toBeDisabled();
      expect(screen.getByRole('button', { name: 'Send test to me' })).toBeDisabled();
    });

    it('says that the history could not be loaded, and loads it on Retry', async () => {
      vi.mocked(listBroadcasts).mockRejectedValueOnce(new Error('timeout'));
      render(<BroadcastsTab />);
      expect(await screen.findByText(/Failed to load the send history: timeout/)).toBeVisible();
      expect(screen.queryByText('No broadcasts yet.')).toBeNull();

      fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
      expect(await screen.findByText('Maintenance tonight')).toBeVisible();
      expect(screen.queryByText(/Failed to load the send history/)).toBeNull();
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
      expect(await within(history).findByRole('button', { name: 'All (1)' })).toBeInTheDocument();
      expect(getBroadcastDetail).toHaveBeenCalledTimes(1);
      expect(getBroadcastDetail).toHaveBeenCalledWith('b1', 100, 0, null);
      expect(escapingScreenReaderText(history)).toEqual([]);

      fireEvent.click(
        within(history).getByRole('button', { name: 'Hide recipients of Maintenance tonight' }),
      );
      await waitFor(() =>
        expect(within(history).queryByRole('button', { name: 'All (1)' })).toBeNull(),
      );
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
      expect(await within(history).findByRole('button', { name: 'All (1)' })).toBeInTheDocument();
      expect(getBroadcastDetail).toHaveBeenCalledTimes(2);
    });

    describe('with more recipients than it opens with', () => {
      const recipients = (from: number, count: number) =>
        Array.from({ length: count }, (_, i) => ({
          user_id: `u${from + i}`,
          email: `r${from + i}@example.com`,
          status: 'sent',
          error: null,
          sent_at: null,
        }));
      const answer = (from: number, count: number, broadcast = BROADCAST) => ({
        broadcast,
        total_recipients: 103,
        recipients: recipients(from, count),
        failure_reasons: [],
        retryable_count: 0,
      });
      const open = (history: HTMLElement, subject = BROADCAST.subject) =>
        fireEvent.click(
          within(history).getByRole('button', { name: `Show recipients of ${subject}` }),
        );

      it('says how many it shows and loads the rest', async () => {
        vi.mocked(getBroadcastDetail).mockResolvedValueOnce(answer(1, 100));
        render(<BroadcastsTab />);
        const history = await screen.findByRole('region', { name: 'Email broadcasts' });
        open(history);
        expect(await within(history).findByText('Showing 100 of 103')).toBeInTheDocument();

        // A failure keeps the rows, and the button to try again.
        vi.mocked(getBroadcastDetail).mockRejectedValueOnce(new Error('timeout'));
        fireEvent.click(within(history).getByRole('button', { name: 'Load more' }));
        expect(await within(history).findByRole('alert')).toHaveTextContent(
          'More recipients could not be loaded: timeout',
        );
        expect(within(history).getByText('r100@example.com')).toBeInTheDocument();

        vi.mocked(getBroadcastDetail).mockResolvedValueOnce(answer(101, 3));
        fireEvent.click(within(history).getByRole('button', { name: 'Load more' }));
        expect(await within(history).findByText('Showing 103 of 103')).toBeInTheDocument();
        expect(getBroadcastDetail).toHaveBeenLastCalledWith('b1', 500, 100, null);
        expect(within(history).getByText('r1@example.com')).toBeInTheDocument();
        expect(within(history).getByText('r103@example.com')).toBeInTheDocument();
        expect(within(history).queryByRole('alert')).toBeNull();
        expect(within(history).queryByRole('button', { name: 'Load more' })).toBeNull();
      });

      it('drops more recipients that arrive after another broadcast is opened', async () => {
        const other = { ...BROADCAST, id: 'b3', subject: 'Other news' };
        vi.mocked(listBroadcasts).mockResolvedValue({ total: 2, broadcasts: [BROADCAST, other] });
        vi.mocked(getBroadcastDetail).mockResolvedValueOnce(answer(1, 100));
        render(<BroadcastsTab />);
        const history = await screen.findByRole('region', { name: 'Email broadcasts' });
        open(history);
        await within(history).findByText('Showing 100 of 103');

        let arrive!: (page: ReturnType<typeof answer>) => void;
        vi.mocked(getBroadcastDetail).mockImplementationOnce(
          () => new Promise((resolve) => (arrive = resolve)),
        );
        fireEvent.click(within(history).getByRole('button', { name: 'Load more' }));

        vi.mocked(getBroadcastDetail).mockResolvedValueOnce(answer(201, 100, other));
        open(history, 'Other news');
        expect(await within(history).findByText('r201@example.com')).toBeInTheDocument();
        await act(async () => arrive(answer(101, 3)));

        expect(within(history).getByText('Showing 100 of 103')).toBeInTheDocument();
        expect(within(history).queryByText('r101@example.com')).toBeNull();
        expect(within(history).getByRole('button', { name: 'Load more' })).toBeEnabled();
      });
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

  describe('an audience with an empty filter', () => {
    const untick = (...names: string[]) =>
      names.forEach((name) => fireEvent.click(screen.getByRole('checkbox', { name })));

    it.each(['Preview and count', 'Send test to me', 'Send now'])(
      'says on Roles to choose one, and sends nothing, on %s',
      async (button) => {
        await renderComposed();
        untick('Free', 'Pro', 'Internal', 'Admin');
        fireEvent.click(screen.getByRole('button', { name: button }));

        const roles = screen.getByRole('group', { name: 'Roles' });
        expect(within(roles).getByRole('alert')).toHaveTextContent('Choose at least one role.');
        expect(roles).toHaveAccessibleDescription('Choose at least one role.');
        expect(screen.getByRole('checkbox', { name: 'Free' })).toBeInvalid();
        expect(screen.getByRole('checkbox', { name: 'Free' })).toHaveFocus();
        expect(previewBroadcast).not.toHaveBeenCalled();
        expect(toast.error).not.toHaveBeenCalled();
        expectNoWrites();
      },
    );

    it('marks both empty filters, and clears each as it is changed', async () => {
      await renderComposed();
      untick('Free', 'Pro', 'Internal', 'Admin', 'Active');
      fireEvent.click(screen.getByRole('button', { name: 'Preview and count' }));
      expect(screen.getAllByRole('alert').map((alert) => alert.textContent)).toEqual([
        'Choose at least one role.',
        'Choose at least one status.',
      ]);

      const pro = screen.getByRole('checkbox', { name: 'Pro' });
      pro.focus();
      fireEvent.click(pro);
      expect(screen.getByRole('alert')).toHaveTextContent('Choose at least one status.');
      expect(screen.getByRole('group', { name: 'Statuses' })).toHaveAccessibleDescription(
        'Choose at least one status.',
      );
      // The other refusal is still there, but takes no focus from the choice being made.
      expect(pro).toHaveFocus();

      fireEvent.click(screen.getByRole('checkbox', { name: 'Active' }));
      fireEvent.click(screen.getByRole('button', { name: 'Preview and count' }));
      await screen.findByText(/match your filters/);
      expect(screen.queryByRole('alert')).toBeNull();
    });

    it('puts a filter the gateway refuses on that filter, and the rest in a notification', async () => {
      vi.mocked(previewBroadcast).mockRejectedValueOnce(
        new Error('Invalid request: body.target_statuses'),
      );
      vi.mocked(sendTestBroadcastEmail).mockRejectedValueOnce(
        new Error('Invalid request: body.target_roles, body.template_vars'),
      );
      await renderComposed();
      fireEvent.click(screen.getByRole('button', { name: 'Preview and count' }));
      expect(await screen.findByRole('alert')).toHaveTextContent('Choose at least one status.');
      expect(toast.error).not.toHaveBeenCalled();

      fireEvent.click(screen.getByRole('button', { name: 'Send test to me' }));
      await waitFor(() =>
        expect(toast.error).toHaveBeenCalledWith(
          'Invalid request: body.target_roles, body.template_vars',
        ),
      );
      expect(screen.getByRole('alert')).toHaveTextContent('Choose at least one role.');
    });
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
      // What was sent is no draft: the composer is empty and leaving asks nothing.
      expect(screen.getByLabelText('Subject')).toHaveValue('');
      await waitFor(() => expect(guarded()).toBe(false));
      expect(listBroadcasts).toHaveBeenCalledTimes(2);
      expect(nativeConfirm).not.toHaveBeenCalled();
    });

    it('keeps what was typed while the recipients were being counted', async () => {
      vi.mocked(createBroadcast).mockResolvedValue(CREATED);
      const counted = await previewBroadcast({ ...BASE_REQUEST, currency: 'USD' });
      let answer: (value: typeof counted) => void = () => {};
      vi.mocked(previewBroadcast).mockReturnValueOnce(new Promise((resolve) => (answer = resolve)));
      await renderComposed();
      fireEvent.click(screen.getByRole('button', { name: 'Send now' }));
      fireEvent.change(screen.getByLabelText('Subject'), { target: { value: 'Second mail' } });
      answer(counted);
      await screen.findByRole('dialog');

      clickInDialog('Send to 12 recipients');
      await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
      expect(vi.mocked(createBroadcast).mock.calls[0][0]).toMatchObject(BASE_REQUEST);
      expect(screen.getByLabelText('Subject')).toHaveValue('Second mail');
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
      // The gateway sends one scheduled in the past at once.
      fireEvent.change(screen.getByLabelText('Scheduled send time'), {
        target: { value: '2020-11-01T09:30' },
      });
      expect(screen.getByRole('button', { name: 'Schedule' })).toBeDisabled();
      expect(screen.getByText('This time has passed. Choose a later one.')).toBeVisible();

      fireEvent.change(screen.getByLabelText('Scheduled send time'), {
        target: { value: '2099-11-01T09:30' },
      });
      fireEvent.change(screen.getByLabelText('Minimum spend today (USD)'), {
        target: { value: '5' },
      });
      fireEvent.click(screen.getByRole('button', { name: 'Schedule' }));

      const when = new Date('2099-11-01T09:30');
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

    it('refuses a time that passed while the confirmation was open', async () => {
      vi.mocked(previewBroadcast).mockResolvedValue(previewOf(3));
      await renderComposed();
      fireEvent.click(screen.getByLabelText('Schedule for later'));
      fireEvent.change(screen.getByLabelText('Scheduled send time'), {
        target: { value: '2099-11-01T09:30' },
      });
      fireEvent.click(screen.getByRole('button', { name: 'Schedule' }));
      await screen.findByRole('dialog');
      const clock = vi.spyOn(Date, 'now').mockReturnValue(Date.parse('2100-01-01'));
      onTestFinished(() => clock.mockRestore());
      clickInDialog('Schedule');

      expect(await within(dialog()).findByText(/This time has passed/)).toBeInTheDocument();
      expect(createBroadcast).not.toHaveBeenCalled();
    });
  });

  describe('test send', () => {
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

  describe('failed deliveries', () => {
    const PARTLY: BroadcastListItem = {
      ...BROADCAST,
      recipient_count: 1123,
      sent_count: 1000,
      failed_count: 123,
    };
    const detailOf = (broadcast: BroadcastListItem): BroadcastDetailResponse => ({
      broadcast,
      total_recipients: 1123,
      recipients: [
        { user_id: 'u1', email: 'a@example.com', status: 'failed', error: 'limit', sent_at: null },
      ],
      failure_reasons: [
        { error: 'The daily limit is reached.', count: 120 },
        { error: 'The address bounced.', count: 3 },
      ],
      retryable_count: 120,
    });

    const openHistory = async (broadcast = PARTLY) => {
      vi.mocked(listBroadcasts).mockResolvedValue({ total: 1, broadcasts: [broadcast] });
      vi.mocked(getBroadcastDetail).mockResolvedValue(detailOf(broadcast));
      vi.mocked(retryFailedBroadcast).mockResolvedValue({ ...CREATED, id: 'b1' });
      render(<BroadcastsTab />);
      const history = await screen.findByRole('region', { name: 'Email broadcasts' });
      fireEvent.click(await within(history).findByRole('button', { name: /^Show recipients of/ }));
      await within(history).findByText('Why deliveries failed');
      return history;
    };

    it('counts them in the list, groups their reasons and filters the recipients', async () => {
      const history = await openHistory();
      expect(within(history).getByText('1,000 sent')).toBeInTheDocument();
      expect(within(history).getByText('123 failed')).toBeInTheDocument();
      expect(within(history).queryByText(/^0 /)).toBeNull();
      const reasons = within(history)
        .getAllByRole('listitem')
        .map((item) => item.textContent);
      expect(reasons).toEqual(['120 × The daily limit is reached.', '3 × The address bounced.']);
      expect(within(history).getByText(/A retry leaves out 3 of them/)).toBeInTheDocument();

      const failed = within(history).getByRole('button', { name: 'Failed (123)' });
      expect(failed).toHaveAttribute('aria-pressed', 'false');
      fireEvent.click(failed);
      expect(failed).toHaveAttribute('aria-pressed', 'true');
      await waitFor(() =>
        expect(getBroadcastDetail).toHaveBeenLastCalledWith('b1', 100, 0, 'failed'),
      );
      expectNoWrites();
    });

    it('drops the answer of a filter that is no longer chosen', async () => {
      const history = await openHistory();
      let arrive!: (page: BroadcastDetailResponse) => void;
      vi.mocked(getBroadcastDetail).mockImplementationOnce(
        () => new Promise((resolve) => (arrive = resolve)),
      );
      fireEvent.click(within(history).getByRole('button', { name: 'Sent (1,000)' }));
      fireEvent.click(within(history).getByRole('button', { name: 'Failed (123)' }));
      await act(async () => arrive({ ...detailOf(PARTLY), recipients: [] }));

      expect(within(history).getByText('a@example.com')).toBeInTheDocument();
    });

    it('retries them once, on Confirm, after warning of a possible second copy', async () => {
      const history = await openHistory();
      fireEvent.click(within(history).getByRole('button', { name: 'Retry failed (120)' }));

      expect(dialog()).toHaveTextContent('Retry 120 failed deliveries now?');
      expect(dialog()).toHaveTextContent('120 it failed to reach, nobody else');
      expect(dialog()).toHaveTextContent('can get this email twice');
      expectNoWrites();

      const queued = { ...PARTLY, status: 'retry_scheduled' };
      vi.mocked(getBroadcastDetail).mockResolvedValue(detailOf(queued));
      vi.mocked(listBroadcasts).mockResolvedValue({ total: 1, broadcasts: [queued] });
      clickInDialog('Retry 120 recipients');
      clickInDialog('Retrying…');
      await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());

      expect(retryFailedBroadcast).toHaveBeenCalledTimes(1);
      expect(retryFailedBroadcast).toHaveBeenCalledWith('b1', null);
      expect(toast.success).toHaveBeenCalledWith('Retry queued');
      // It is under way, so it is not offered again.
      expect(within(history).queryByRole('button', { name: /^Retry failed/ })).toBeNull();
    });

    it('needs a time to retry later, and sends it as ISO time', async () => {
      const history = await openHistory();
      fireEvent.click(within(history).getByRole('radio', { name: 'At a chosen time' }));
      const retry = within(history).getByRole('button', { name: 'Retry failed (120)' });
      expect(retry).toBeDisabled();
      // The gateway would retry at once.
      fireEvent.change(within(history).getByLabelText('Retry time'), {
        target: { value: '2020-11-02T09:30' },
      });
      expect(retry).toBeDisabled();
      expect(within(history).getByText('This time has passed. Choose a later one.')).toBeVisible();

      fireEvent.change(within(history).getByLabelText('Retry time'), {
        target: { value: '2099-11-02T09:30' },
      });
      fireEvent.click(retry);
      expect(dialog()).toHaveTextContent('Schedule a retry of 120 failed deliveries?');
      clickInDialog('Schedule retry');

      await waitFor(() =>
        expect(retryFailedBroadcast).toHaveBeenCalledWith(
          'b1',
          new Date('2099-11-02T09:30').toISOString(),
        ),
      );
    });

    it('refuses a retry time that passed while the confirmation was open', async () => {
      const history = await openHistory();
      fireEvent.click(within(history).getByRole('radio', { name: 'At a chosen time' }));
      fireEvent.change(within(history).getByLabelText('Retry time'), {
        target: { value: '2099-11-02T09:30' },
      });
      fireEvent.click(within(history).getByRole('button', { name: 'Retry failed (120)' }));
      const clock = vi.spyOn(Date, 'now').mockReturnValue(Date.parse('2100-01-01'));
      onTestFinished(() => clock.mockRestore());
      clickInDialog('Schedule retry');

      expect(await within(dialog()).findByText(/This time has passed/)).toBeInTheDocument();
      expect(retryFailedBroadcast).not.toHaveBeenCalled();
    });

    it('keeps a refused retry in its confirmation', async () => {
      const history = await openHistory();
      vi.mocked(retryFailedBroadcast).mockRejectedValue(new Error('already scheduled'));
      fireEvent.click(within(history).getByRole('button', { name: 'Retry failed (120)' }));
      clickInDialog('Retry 120 recipients');

      expect(await within(dialog()).findByText('already scheduled')).toBeInTheDocument();
    });

    it('shows when a scheduled retry is due, and says what cancelling it keeps', async () => {
      const at = '2026-11-02T09:30:00Z';
      const history = await openHistory({
        ...PARTLY,
        status: 'retry_scheduled',
        scheduled_at: at,
      });
      expect(
        within(history).getByText(`For ${new Date(at).toLocaleString('en-US')}`),
      ).toBeInTheDocument();

      fireEvent.click(within(history).getByRole('button', { name: /^Cancel retry scheduled/ }));
      expect(dialog()).toHaveTextContent('Cancel the scheduled retry of “Maintenance tonight”?');
      expect(dialog()).toHaveTextContent('can be retried later');
      clickInDialog('Cancel retry');
      await waitFor(() => expect(cancelBroadcast).toHaveBeenCalledWith('b1'));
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

    it('stops a broadcast that is being sent', async () => {
      const sending = { ...SCHEDULED, status: 'sending' } as typeof SCHEDULED;
      vi.mocked(listBroadcasts).mockResolvedValue({ total: 1, broadcasts: [sending] });
      vi.mocked(cancelBroadcast).mockResolvedValue(undefined);
      render(<BroadcastsTab />);
      fireEvent.click(
        await screen.findByRole('button', {
          name: 'Cancel sending broadcast November maintenance',
        }),
      );

      expect(
        screen.getByRole('dialog', { name: 'Stop sending the broadcast “November maintenance”?' }),
      ).toHaveTextContent('Recipients it has not reached yet will not get it.');
      expect(cancelBroadcast).not.toHaveBeenCalled();
      clickInDialog('Cancel broadcast');
      await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
      expect(vi.mocked(cancelBroadcast).mock.calls).toEqual([['b1']]);
    });
  });
});
