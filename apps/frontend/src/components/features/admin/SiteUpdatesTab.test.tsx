// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('react-hot-toast', () => ({
  default: { success: vi.fn(), error: vi.fn() },
}));

vi.mock('@/lib/api/admin', () => ({
  createSiteUpdate: vi.fn(),
  deleteSiteUpdate: vi.fn(),
  listSiteUpdates: vi.fn(),
  updateSiteUpdate: vi.fn(),
}));

import toast from 'react-hot-toast';
import {
  createSiteUpdate,
  deleteSiteUpdate,
  listSiteUpdates,
  updateSiteUpdate,
  type SiteUpdateItem,
} from '@/lib/api/admin';
import { chooseOption } from '@/test-utils/select';
import { SiteUpdatesTab } from './SiteUpdatesTab';
import { uncontainedGrids } from './__tests__/layoutContainment';

/** An unpublished feed entry, alone in the list. */
const PRICING_NOTE: SiteUpdateItem = {
  id: 'u1',
  title: 'Pricing note',
  body: 'Input tokens unchanged',
  placement: 'feed',
  published: false,
  link_url: null,
  link_label: null,
  created_by: 'admin',
  created_at: '2026-10-22T10:00:00Z',
  updated_at: '2026-10-22T10:00:00Z',
};

const PUBLISHED: SiteUpdateItem = {
  id: 'u1',
  title: 'Llama 4 available',
  body: 'Try it **now**.',
  placement: 'feed',
  published: true,
  link_url: null,
  link_label: null,
  created_by: 'admin',
  created_at: '2026-10-01T00:00:00Z',
  updated_at: '2026-10-01T00:00:00Z',
};

const DRAFT: SiteUpdateItem = {
  ...PUBLISHED,
  id: 'u2',
  title: 'Maintenance window',
  body: '',
  placement: 'banner',
  published: false,
};

let nativeConfirm: ReturnType<typeof vi.fn>;

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(listSiteUpdates).mockResolvedValue({ total: 2, updates: [PUBLISHED, DRAFT] });
  vi.mocked(createSiteUpdate).mockResolvedValue(PUBLISHED);
  vi.mocked(updateSiteUpdate).mockResolvedValue(PUBLISHED);
  // No prompt in this tab is a native one: a call here is a regression.
  nativeConfirm = vi.fn(() => true);
  vi.stubGlobal('confirm', nativeConfirm);
  vi.stubGlobal('scrollTo', vi.fn());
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
  expect(createSiteUpdate).not.toHaveBeenCalled();
  expect(updateSiteUpdate).not.toHaveBeenCalled();
  expect(deleteSiteUpdate).not.toHaveBeenCalled();
}

/** The list holding only PRICING_NOTE (or `updates`). */
async function renderPricingNote(updates: SiteUpdateItem[] = [PRICING_NOTE]) {
  vi.mocked(listSiteUpdates).mockResolvedValue({ total: updates.length, updates });
  render(<SiteUpdatesTab />);
  await screen.findByText(updates[0].title);
}

async function renderTab() {
  render(<SiteUpdatesTab />);
  await screen.findByText('Llama 4 available');
}

async function openEditor(title = 'Llama 4 available') {
  await renderTab();
  fireEvent.click(screen.getByRole('button', { name: `Edit ${title}` }));
}

function saveEdit(title = 'Llama 4 available') {
  fireEvent.click(screen.getByRole('button', { name: `Save changes to ${title}` }));
}

describe('SiteUpdatesTab', () => {
  it('keeps a draft while the editor is hidden and clears it only on Cancel', async () => {
    await renderPricingNote();
    fireEvent.click(screen.getByRole('button', { name: 'New update' }));
    fireEvent.change(screen.getByLabelText('Title'), { target: { value: 'Half written' } });

    fireEvent.click(screen.getByRole('button', { name: 'Hide' }));
    expect(guarded()).toBe(true);
    expect(screen.queryByLabelText('Title')).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Resume draft' })).toHaveFocus();
    fireEvent.click(screen.getByRole('button', { name: 'Resume draft' }));
    expect(screen.getByLabelText('Title')).toHaveValue('Half written');
    expect(screen.getByLabelText('Title')).toHaveFocus();

    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
    expect(guarded()).toBe(false);
    expect(screen.queryByLabelText('Title')).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'New update' })).toHaveFocus();
    fireEvent.click(screen.getByRole('button', { name: 'New update' }));
    expect(screen.getByLabelText('Title')).toHaveValue('');
    expectNoWrites();
  });

  it('creates an update with the same payload on the click and closes the editor', async () => {
    await renderPricingNote();
    fireEvent.click(screen.getByRole('button', { name: 'New update' }));

    fireEvent.click(screen.getByRole('button', { name: 'Create and publish' }));
    expect(createSiteUpdate).not.toHaveBeenCalled();

    fireEvent.change(screen.getByLabelText('Title'), { target: { value: 'New model' } });
    fireEvent.click(screen.getByRole('button', { name: 'Create and publish' }));
    expect(screen.queryByRole('dialog')).toBeNull();

    await waitFor(() =>
      expect(createSiteUpdate).toHaveBeenCalledWith({
        title: 'New model',
        body: '',
        placement: 'feed',
        published: true,
        link_url: null,
        link_label: null,
      }),
    );
    await waitFor(() => expect(screen.queryByLabelText('Title')).not.toBeInTheDocument());
    expect(guarded()).toBe(false);
    expect(createSiteUpdate).toHaveBeenCalledTimes(1);
    expect(screen.getByRole('button', { name: 'New update' })).toHaveFocus();
  });

  describe('keyboard', () => {
    it('writes nothing when Enter submits an edit', async () => {
      await openEditor();
      fireEvent.change(screen.getByLabelText('Title'), { target: { value: 'Llama 4 is here' } });
      const composer = screen.getByRole('form', { name: 'Edit update' });

      fireEvent.keyDown(screen.getByLabelText('Title'), { key: 'Enter' });
      fireEvent.submit(composer);
      expect(screen.queryByRole('dialog')).toBeNull();
      expect(composer.querySelector('[type="submit"], button:not([type])')).toBeNull();
      expect(screen.getByLabelText('Title')).toHaveValue('Llama 4 is here');
      expectNoWrites();
    });
  });

  describe('drafts when another update is opened for editing', () => {
    it('asks before Edit replaces a hidden draft, and keeps the draft if told no', async () => {
      await renderPricingNote();
      fireEvent.click(screen.getByRole('button', { name: 'New update' }));
      fireEvent.change(screen.getByLabelText('Title'), { target: { value: 'Half written' } });
      fireEvent.click(screen.getByRole('button', { name: 'Hide' }));

      fireEvent.click(screen.getByRole('button', { name: 'Edit Pricing note' }));
      const prompt = screen.getByRole('dialog', { name: 'Edit “Pricing note”?' });
      expect(prompt).toHaveTextContent('Opening it discards your unsaved new update.');
      expect(nativeConfirm).not.toHaveBeenCalled();
      clickInDialog('Keep my changes');
      expect(screen.queryByRole('dialog')).toBeNull();
      expect(screen.queryByLabelText('Title')).not.toBeInTheDocument();
      fireEvent.click(screen.getByRole('button', { name: 'Resume draft' }));
      expect(screen.getByLabelText('Title')).toHaveValue('Half written');

      fireEvent.click(screen.getByRole('button', { name: 'Edit Pricing note' }));
      clickInDialog('Discard and edit');
      await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
      expect(screen.getByLabelText('Title')).toHaveValue('Pricing note');
      expect(screen.getByLabelText('Title')).toHaveFocus();
      expectNoWrites();
    });

    it('asks before Edit on another update replaces unsaved changes, not to resume', async () => {
      await renderPricingNote([PRICING_NOTE, { ...PRICING_NOTE, id: 'u2', title: 'Banner' }]);
      fireEvent.click(screen.getByRole('button', { name: 'Edit Pricing note' }));
      // Nothing changed yet: nothing to ask about.
      fireEvent.click(screen.getByRole('button', { name: 'Edit Banner' }));
      expect(screen.queryByRole('dialog')).toBeNull();
      expect(screen.getByLabelText('Title')).toHaveValue('Banner');

      fireEvent.change(screen.getByLabelText('Title'), { target: { value: 'Banner, revised' } });
      fireEvent.click(screen.getByRole('button', { name: 'Edit Pricing note' }));
      expect(screen.getByRole('dialog', { name: 'Edit “Pricing note”?' })).toHaveTextContent(
        'Opening it discards your unsaved changes to “Banner”.',
      );
      clickInDialog('Keep my changes');
      expect(screen.getByLabelText('Title')).toHaveValue('Banner, revised');

      // Edit on the update being edited picks its changes up again.
      fireEvent.click(screen.getByRole('button', { name: 'Hide' }));
      fireEvent.click(screen.getByRole('button', { name: 'Edit Banner' }));
      expect(screen.queryByRole('dialog')).toBeNull();
      expect(screen.getByLabelText('Title')).toHaveValue('Banner, revised');
      expect(nativeConfirm).not.toHaveBeenCalled();
      expectNoWrites();
    });
  });

  it('previews the body as plain text and shows the full Markdown on request', async () => {
    await renderPricingNote([
      {
        ...PRICING_NOTE,
        body: '- **Input** tokens unchanged\n- Output tokens [unchanged](https://x.test)',
        link_url: 'https://docs.example.com/pricing',
        link_label: 'Read more',
      },
    ]);

    expect(
      screen.getByText('Input tokens unchanged · Output tokens unchanged'),
    ).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'Read more (docs.example.com)' })).toHaveAttribute(
      'href',
      'https://docs.example.com/pricing',
    );
    // The list shows one row; the body's own list is not rendered yet.
    expect(screen.getAllByRole('listitem')).toHaveLength(1);

    const toggle = screen.getByRole('button', { name: 'Show full text of Pricing note' });
    expect(toggle).toHaveAttribute('aria-expanded', 'false');
    fireEvent.click(toggle);
    const body = document.getElementById(toggle.getAttribute('aria-controls')!)!;
    expect(within(body).getAllByRole('listitem')).toHaveLength(2);
    expect(within(body).getByRole('link', { name: 'unchanged' })).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'Hide full text of Pricing note' }));
    expect(screen.getAllByRole('listitem')).toHaveLength(1);
  });

  it('keeps a long title and a wide table as they are, inside the panel', async () => {
    const title = 'A'.repeat(180);
    const table = `| a | b |\n|---|---|\n| ${'x'.repeat(300)} | y |`;
    vi.mocked(listSiteUpdates).mockResolvedValue({
      total: 1,
      updates: [{ ...PRICING_NOTE, title, body: table }],
    });
    render(<SiteUpdatesTab />);

    const heading = await screen.findByRole('heading', { name: title });
    expect(heading.className).toContain('[overflow-wrap:anywhere]');
    fireEvent.click(screen.getByRole('button', { name: `Show full text of ${title}` }));
    const rendered = screen.getByRole('table');
    // Wide content scrolls inside the body box instead of widening the page.
    expect(rendered.closest('div')!.className).toContain('[&_table]:overflow-x-auto');
    expect(within(rendered).getByText('x'.repeat(300))).toBeInTheDocument();
  });

  describe('create', () => {
    it('creates what the form holds, once, on Create and publish', async () => {
      vi.mocked(createSiteUpdate).mockResolvedValue({ ...PUBLISHED, id: 'u3' });
      await renderTab();
      fireEvent.click(screen.getByRole('button', { name: 'New update' }));
      fireEvent.change(screen.getByLabelText('Title'), { target: { value: 'GPT-5 support' } });
      chooseOption('Placement', 'Banner (top notice)');
      fireEvent.change(screen.getByLabelText('Body (Markdown)'), {
        target: { value: 'Now live.' },
      });
      fireEvent.change(screen.getByLabelText('Link URL (optional)'), {
        target: { value: 'https://docs.example.com/gpt-5' },
      });
      expect(createSiteUpdate).not.toHaveBeenCalled();

      fireEvent.click(screen.getByRole('button', { name: 'Create and publish' }));
      expect(screen.queryByRole('dialog')).toBeNull();
      await waitFor(() => expect(screen.queryByLabelText('Title')).toBeNull());
      expect(vi.mocked(createSiteUpdate).mock.calls).toEqual([
        [
          {
            title: 'GPT-5 support',
            body: 'Now live.',
            placement: 'banner',
            published: true,
            link_url: 'https://docs.example.com/gpt-5',
            link_label: null,
          },
        ],
      ]);
      expect(toast.success).toHaveBeenCalledWith('Update created');
      expect(listSiteUpdates).toHaveBeenCalledTimes(2);
    });

    it('names the button after the Published choice, and creates an unchecked one as a draft', async () => {
      vi.mocked(createSiteUpdate).mockResolvedValue({ ...DRAFT, id: 'u3', title: 'Later' });
      await renderTab();
      fireEvent.click(screen.getByRole('button', { name: 'New update' }));
      fireEvent.change(screen.getByLabelText('Title'), { target: { value: 'Later' } });
      expect(screen.getByRole('button', { name: 'Create and publish' })).toBeVisible();

      fireEvent.click(screen.getByLabelText('Published (visible on homepage)'));
      expect(screen.queryByRole('button', { name: 'Create and publish' })).toBeNull();
      fireEvent.click(screen.getByRole('button', { name: 'Create draft' }));
      await waitFor(() => expect(createSiteUpdate).toHaveBeenCalledTimes(1));
      expect(vi.mocked(createSiteUpdate).mock.calls[0][0]).toMatchObject({
        title: 'Later',
        published: false,
      });
    });

    it('holds the composer, a second create and the row actions while the create is in flight', async () => {
      let finish!: (value: SiteUpdateItem) => void;
      vi.mocked(createSiteUpdate).mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            finish = resolve;
          }),
      );
      await renderTab();
      fireEvent.click(screen.getByRole('button', { name: 'New update' }));
      fireEvent.change(screen.getByLabelText('Title'), { target: { value: 'Busy' } });
      fireEvent.click(screen.getByRole('button', { name: 'Create and publish' }));

      const creating = screen.getByRole('button', { name: 'Creating…' });
      expect(creating).toBeDisabled();
      expect(screen.getByRole('button', { name: 'Cancel' })).toBeDisabled();
      expect(screen.getByRole('button', { name: 'Hide' })).toBeDisabled();
      expect(screen.getByLabelText('Title')).toBeDisabled();
      expect(screen.getByRole('button', { name: 'Publish Maintenance window' })).toBeDisabled();
      expect(screen.getByRole('button', { name: 'Delete Maintenance window' })).toBeDisabled();
      fireEvent.click(creating);
      expect(createSiteUpdate).toHaveBeenCalledTimes(1);

      finish({ ...PUBLISHED, id: 'u3', title: 'Busy' });
      await waitFor(() => expect(screen.queryByLabelText('Title')).toBeNull());
      expect(createSiteUpdate).toHaveBeenCalledTimes(1);
    });

    it('keeps the draft with the error when the create fails, and creates it on a retry', async () => {
      vi.mocked(createSiteUpdate)
        .mockRejectedValueOnce(new Error('link_url must be https'))
        .mockResolvedValueOnce({ ...PUBLISHED, id: 'u3' });
      await renderTab();
      fireEvent.click(screen.getByRole('button', { name: 'New update' }));
      fireEvent.change(screen.getByLabelText('Title'), { target: { value: 'Retry me' } });
      fireEvent.click(screen.getByRole('button', { name: 'Create and publish' }));

      expect(await screen.findByRole('alert')).toHaveTextContent('link_url must be https');
      expect(screen.queryByRole('dialog')).toBeNull();
      expect(screen.getByLabelText('Title')).toHaveValue('Retry me');
      expect(toast.success).not.toHaveBeenCalled();

      fireEvent.click(screen.getByRole('button', { name: 'Create and publish' }));
      await waitFor(() => expect(screen.queryByLabelText('Title')).toBeNull());
      expect(createSiteUpdate).toHaveBeenCalledTimes(2);
      expect(toast.success).toHaveBeenCalledWith('Update created');
    });
  });

  describe('a refused field', () => {
    async function composeWithLink(link: string) {
      await renderTab();
      fireEvent.click(screen.getByRole('button', { name: 'New update' }));
      fireEvent.change(screen.getByLabelText('Title'), { target: { value: 'New model' } });
      const field = screen.getByLabelText('Link URL (optional)');
      fireEvent.change(field, { target: { value: link } });
      return field;
    }

    it('says on the link what to fix, before sending, until the link is edited', async () => {
      const link = await composeWithLink('example');
      expect(link).not.toHaveAttribute('aria-invalid');
      fireEvent.click(screen.getByRole('button', { name: 'Create and publish' }));

      expect(screen.getByRole('alert')).toHaveTextContent(
        'Start the link with http:// or https://.',
      );
      expect(link).toBeInvalid();
      expect(link).toHaveAccessibleDescription('Start the link with http:// or https://.');
      expect(link).toHaveFocus();
      expectNoWrites();

      fireEvent.change(link, { target: { value: 'https://example.com' } });
      expect(screen.queryByRole('alert')).toBeNull();
      expect(link).toBeValid();
      fireEvent.click(screen.getByRole('button', { name: 'Create and publish' }));
      await waitFor(() => expect(createSiteUpdate).toHaveBeenCalledTimes(1));
    });

    // Every one of these passes the gateway's `_validate_link_url`, which strips
    // white space as Python does and ignores the scheme's case.
    it.each([
      'HTTPS://example.com',
      ' http://example.com',
      '\x1c\x85https://example.com',
      'http://',
    ])('sends %j as typed', async (url) => {
      await composeWithLink(url);
      fireEvent.click(screen.getByRole('button', { name: 'Create and publish' }));
      await waitFor(() => expect(createSiteUpdate).toHaveBeenCalledTimes(1));
      expect(vi.mocked(createSiteUpdate).mock.calls[0][0].link_url).toBe(url);
    });

    it('sends a link of white space, which the gateway takes as none', async () => {
      await composeWithLink('  ');
      fireEvent.click(screen.getByRole('button', { name: 'Create and publish' }));
      await waitFor(() => expect(createSiteUpdate).toHaveBeenCalledTimes(1));
    });

    it('puts each field the gateway names on its field, in words, and focuses the first', async () => {
      vi.mocked(createSiteUpdate).mockRejectedValueOnce(
        new Error('Invalid request: body.link_label, body.link_url'),
      );
      const link = await composeWithLink('https://example.com');
      fireEvent.click(screen.getByRole('button', { name: 'Create and publish' }));

      await waitFor(() => expect(link).toHaveFocus());
      expect(link).toHaveAccessibleDescription(
        'Enter a link that starts with http:// or https://, up to 2,000 characters.',
      );
      expect(screen.getByLabelText('Link label (optional)')).toHaveAccessibleDescription(
        'Enter a label of up to 80 characters.',
      );
      expect(screen.getAllByRole('alert')).toHaveLength(2);
      expect(screen.queryByText(/Invalid request/)).toBeNull();
    });

    it('keeps the gateway’s message when it names a field the form cannot mark', async () => {
      vi.mocked(createSiteUpdate).mockRejectedValueOnce(
        new Error('Invalid request: body.title, body.placement'),
      );
      await composeWithLink('');
      fireEvent.click(screen.getByRole('button', { name: 'Create and publish' }));

      expect(
        await screen.findByText('Invalid request: body.title, body.placement'),
      ).toBeInTheDocument();
      expect(screen.getByLabelText('Title')).toHaveAccessibleDescription(
        'Enter a title of up to 200 characters.',
      );
    });

    it('checks the link of an edit only when it is sent, and forgets the refusal on Cancel', async () => {
      // A link saved before the gateway checked the scheme.
      await renderPricingNote([{ ...PRICING_NOTE, link_url: 'example.com' }]);
      fireEvent.click(screen.getByRole('button', { name: 'Edit Pricing note' }));
      fireEvent.change(screen.getByLabelText('Link URL (optional)'), { target: { value: 'docs' } });
      saveEdit('Pricing note');
      expect(screen.getByLabelText('Link URL (optional)')).toBeInvalid();
      expectNoWrites();

      fireEvent.click(screen.getByRole('button', { name: 'Cancel editing Pricing note' }));
      fireEvent.click(screen.getByRole('button', { name: 'Edit Pricing note' }));
      expect(screen.getByLabelText('Link URL (optional)')).toBeValid();
      fireEvent.change(screen.getByLabelText('Title'), { target: { value: 'Prices' } });
      saveEdit('Pricing note');
      await waitFor(() => expect(updateSiteUpdate).toHaveBeenCalledWith('u1', { title: 'Prices' }));
    });
  });

  describe('edit', () => {
    it('Cancel discards drafts and writes nothing', async () => {
      await openEditor();
      fireEvent.change(screen.getByLabelText('Title'), { target: { value: 'Changed' } });
      fireEvent.click(screen.getByRole('button', { name: 'Cancel editing Llama 4 available' }));
      expect(screen.queryByLabelText('Title')).toBeNull();
      expect(screen.getByText('Llama 4 available')).toBeVisible();
      fireEvent.click(screen.getByRole('button', { name: 'Edit Llama 4 available' }));
      expect(screen.queryByRole('dialog')).toBeNull();
      expect(screen.getByLabelText('Title')).toHaveValue('Llama 4 available');
      expect(updateSiteUpdate).not.toHaveBeenCalled();
    });

    it('writes only the changed fields, once, on Save changes', async () => {
      vi.mocked(updateSiteUpdate).mockResolvedValue({ ...PUBLISHED, title: 'Llama 4 is here' });
      await openEditor();
      fireEvent.change(screen.getByLabelText('Title'), { target: { value: 'Llama 4 is here' } });
      fireEvent.change(screen.getByLabelText('Link URL (optional)'), {
        target: { value: 'https://docs.example.com/llama' },
      });
      expect(screen.getByText('2 unsaved changes')).toBeVisible();
      expect(updateSiteUpdate).not.toHaveBeenCalled();

      saveEdit();
      expect(screen.queryByRole('dialog')).toBeNull();
      await waitFor(() => expect(screen.queryByLabelText('Title')).toBeNull());
      expect(vi.mocked(updateSiteUpdate).mock.calls).toEqual([
        ['u1', { title: 'Llama 4 is here', link_url: 'https://docs.example.com/llama' }],
      ]);
      expect(toast.success).toHaveBeenCalledWith('Update saved');
    });

    it('holds the editor, a second save and the row actions while the save is in flight', async () => {
      let finish!: (value: SiteUpdateItem) => void;
      vi.mocked(updateSiteUpdate).mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            finish = resolve;
          }),
      );
      await openEditor();
      fireEvent.change(screen.getByLabelText('Title'), { target: { value: 'Busy' } });
      saveEdit();

      const saving = screen.getByRole('button', { name: 'Save changes to Llama 4 available' });
      expect(saving).toHaveTextContent('Saving…');
      expect(saving).toBeDisabled();
      expect(
        screen.getByRole('button', { name: 'Cancel editing Llama 4 available' }),
      ).toBeDisabled();
      expect(screen.getByRole('button', { name: 'Hide' })).toBeDisabled();
      expect(screen.getByLabelText('Title')).toBeDisabled();
      expect(screen.getByRole('combobox', { name: 'Placement' })).toBeDisabled();
      expect(screen.getByRole('button', { name: 'Edit Maintenance window' })).toBeDisabled();
      expect(screen.getByRole('button', { name: 'Publish Maintenance window' })).toBeDisabled();
      fireEvent.click(saving);
      expect(updateSiteUpdate).toHaveBeenCalledTimes(1);

      finish({ ...PUBLISHED, title: 'Busy' });
      await waitFor(() => expect(screen.queryByLabelText('Title')).toBeNull());
      expect(updateSiteUpdate).toHaveBeenCalledTimes(1);
    });
  });

  describe('publish / unpublish', () => {
    it('unpublishes on the click, once, with no confirmation', async () => {
      vi.mocked(updateSiteUpdate).mockResolvedValue({ ...PUBLISHED, published: false });
      await renderTab();
      fireEvent.click(screen.getByRole('button', { name: 'Unpublish Llama 4 available' }));
      expect(screen.queryByRole('dialog')).toBeNull();
      await waitFor(() => expect(listSiteUpdates).toHaveBeenCalledTimes(2));
      expect(vi.mocked(updateSiteUpdate).mock.calls).toEqual([['u1', { published: false }]]);
    });

    it('publishes on the click, once, with no confirmation', async () => {
      vi.mocked(updateSiteUpdate).mockResolvedValue({ ...DRAFT, published: true });
      await renderTab();
      fireEvent.click(screen.getByRole('button', { name: 'Publish Maintenance window' }));
      expect(screen.queryByRole('dialog')).toBeNull();
      await waitFor(() => expect(listSiteUpdates).toHaveBeenCalledTimes(2));
      expect(vi.mocked(updateSiteUpdate).mock.calls).toEqual([['u2', { published: true }]]);
    });

    it('holds every row action while a publish is in flight, so a second click writes nothing', async () => {
      let finish!: (value: SiteUpdateItem) => void;
      vi.mocked(updateSiteUpdate).mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            finish = resolve;
          }),
      );
      await renderTab();
      const publish = screen.getByRole('button', { name: 'Publish Maintenance window' });
      fireEvent.click(publish);

      expect(publish).toBeDisabled();
      expect(screen.getByRole('button', { name: 'Unpublish Llama 4 available' })).toBeDisabled();
      expect(screen.getByRole('button', { name: 'Delete Llama 4 available' })).toBeDisabled();
      expect(screen.getByRole('button', { name: 'Edit Llama 4 available' })).toBeDisabled();
      fireEvent.click(publish);
      expect(updateSiteUpdate).toHaveBeenCalledTimes(1);

      finish({ ...DRAFT, published: true });
      await waitFor(() => expect(publish).toBeEnabled());
      expect(updateSiteUpdate).toHaveBeenCalledTimes(1);
    });

    it('holds the editor bar while another update is published, then saves the edit', async () => {
      let finish!: (value: SiteUpdateItem) => void;
      vi.mocked(updateSiteUpdate)
        .mockImplementationOnce(
          () =>
            new Promise((resolve) => {
              finish = resolve;
            }),
        )
        .mockResolvedValueOnce({ ...PUBLISHED, title: 'Llama 4 is here' });
      await openEditor();
      fireEvent.change(screen.getByLabelText('Title'), { target: { value: 'Llama 4 is here' } });
      fireEvent.click(screen.getByRole('button', { name: 'Publish Maintenance window' }));

      // Not the editor's own write, so it does not say "Saving…"; it waits for the publish.
      const save = screen.getByRole('button', { name: 'Save changes to Llama 4 available' });
      expect(save).toHaveTextContent('Save changes');
      expect(save).toBeDisabled();
      expect(
        screen.getByRole('button', { name: 'Cancel editing Llama 4 available' }),
      ).toBeDisabled();
      fireEvent.click(save);
      expect(updateSiteUpdate).toHaveBeenCalledTimes(1);

      finish({ ...DRAFT, published: true });
      await waitFor(() => expect(save).toBeEnabled());
      saveEdit();
      await waitFor(() =>
        expect(updateSiteUpdate).toHaveBeenLastCalledWith('u1', { title: 'Llama 4 is here' }),
      );
      expect(updateSiteUpdate).toHaveBeenCalledTimes(2);
    });

    it('shows why a toggle failed, leaves the update as it was, and toggles on a retry', async () => {
      vi.mocked(updateSiteUpdate)
        .mockRejectedValueOnce(new Error('toggle failed'))
        .mockResolvedValueOnce({ ...DRAFT, published: true });
      await renderTab();
      fireEvent.click(screen.getByRole('button', { name: 'Publish Maintenance window' }));
      await waitFor(() => expect(toast.error).toHaveBeenCalledWith('toggle failed'));
      expect(screen.queryByRole('dialog')).toBeNull();
      expect(listSiteUpdates).toHaveBeenCalledTimes(1);

      fireEvent.click(screen.getByRole('button', { name: 'Publish Maintenance window' }));
      await waitFor(() => expect(listSiteUpdates).toHaveBeenCalledTimes(2));
      expect(vi.mocked(updateSiteUpdate).mock.calls).toEqual([
        ['u2', { published: true }],
        ['u2', { published: true }],
      ]);
    });
  });

  describe('delete', () => {
    it('uses the shared danger dialog instead of window.confirm', async () => {
      vi.mocked(deleteSiteUpdate).mockResolvedValue(undefined);
      await renderTab();
      fireEvent.click(screen.getByRole('button', { name: 'Delete Llama 4 available' }));
      const review = screen.getByRole('dialog', { name: 'Delete “Llama 4 available”?' });
      expect(review).toHaveTextContent('This cannot be undone.');
      expect(nativeConfirm).not.toHaveBeenCalled();
      expect(within(review).getByRole('button', { name: 'Cancel' })).toHaveFocus();

      clickInDialog('Cancel');
      expect(deleteSiteUpdate).not.toHaveBeenCalled();

      fireEvent.click(screen.getByRole('button', { name: 'Delete Llama 4 available' }));
      clickInDialog('Delete');
      await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
      expect(vi.mocked(deleteSiteUpdate).mock.calls).toEqual([['u1']]);
      expect(toast.success).toHaveBeenCalledWith('Update deleted');
    });

    it('keeps the dialog with the error when the delete fails, and retries', async () => {
      vi.mocked(deleteSiteUpdate)
        .mockRejectedValueOnce(new Error('delete failed'))
        .mockResolvedValueOnce(undefined);
      await renderTab();
      fireEvent.click(screen.getByRole('button', { name: 'Delete Maintenance window' }));
      clickInDialog('Delete');
      expect(await within(dialog()).findByRole('alert')).toHaveTextContent('delete failed');
      clickInDialog('Delete');
      await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
      expect(vi.mocked(deleteSiteUpdate).mock.calls).toEqual([['u2'], ['u2']]);
    });
  });
});

describe('SiteUpdatesTab composer on a narrow screen', () => {
  it('keeps a long title and a wide table in the preview inside the composer', async () => {
    await renderPricingNote();
    fireEvent.click(screen.getByRole('button', { name: 'New update' }));
    const title = 'LongTitle'.repeat(40);
    const cells = Array.from({ length: 6 }, () => 'X'.repeat(80));
    const table = `| ${cells.map((_, i) => `c${i}`).join(' | ')} |\n|${'---|'.repeat(6)}\n| ${cells.join(' | ')} |`;
    fireEvent.change(screen.getByLabelText('Title'), { target: { value: title } });
    fireEvent.change(screen.getByLabelText('Body (Markdown)'), { target: { value: table } });

    const composer = screen.getByRole('form', { name: 'New update' });
    const preview = within(composer).getByRole('region', { name: 'Preview' });
    const rendered = within(preview).getByRole('table');
    // The strings are untouched…
    expect(within(preview).getByText(title)).toBeInTheDocument();
    expect(within(rendered).getAllByText('X'.repeat(80))).toHaveLength(6);
    // …and nothing between them and the composer can grow past its width.
    expect(uncontainedGrids(rendered, composer)).toEqual([]);
    expect(uncontainedGrids(screen.getByLabelText('Title'), composer)).toEqual([]);
  });
});
