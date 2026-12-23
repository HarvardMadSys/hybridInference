// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type { ApiKeyListItem, Project } from '@/lib/api/user';
import { ApiKeyManager } from './ApiKeyManager';

vi.mock('@/lib/hooks', () => ({
  useApiKeys: vi.fn(),
  useProjects: vi.fn(() => ({ data: [] })),
  useCreateApiKey: vi.fn(),
  useDeleteApiKey: vi.fn(),
  useRegenerateApiKey: vi.fn(),
  useRenameApiKey: vi.fn(),
  useRevealApiKey: vi.fn(),
  useModels: vi.fn(() => ({ data: { object: 'list', data: [] }, isLoading: false })),
  useCreateProject: vi.fn(() => ({ mutateAsync: vi.fn(), isPending: false })),
  useUpdateProject: vi.fn(() => ({ mutateAsync: vi.fn(), isPending: false })),
  useArchiveProject: vi.fn(() => ({ mutateAsync: vi.fn(), isPending: false })),
}));

const push = vi.fn();
vi.mock('next/navigation', () => ({
  useRouter: () => ({ push }),
}));

vi.mock('@/components/providers/SiteConfigProvider', () => ({
  useBranding: () => ({ appName: 'Test App' }),
  // No accounting section: the console's USD default.
  useSiteConfig: () => ({}),
}));

vi.mock('react-hot-toast', () => ({
  default: { success: vi.fn(), error: vi.fn() },
}));

import toast from 'react-hot-toast';
import {
  useApiKeys,
  useProjects,
  useCreateApiKey,
  useDeleteApiKey,
  useRegenerateApiKey,
  useRenameApiKey,
  useRevealApiKey,
} from '@/lib/hooks';

type Mutation = { mutateAsync: ReturnType<typeof vi.fn>; isPending: boolean };

function idle(): Mutation {
  return { mutateAsync: vi.fn().mockResolvedValue({ api_key: 'hyi-new' }), isPending: false };
}

let mutations: {
  create: Mutation;
  remove: Mutation;
  regenerate: Mutation;
  rename: Mutation;
  reveal: Mutation;
};

function mockKeys(items: ApiKeyListItem[]): void {
  vi.mocked(useApiKeys).mockReturnValue({
    data: { keys: items },
    isLoading: false,
    error: null,
  } as ReturnType<typeof useApiKeys>);
  mutations = {
    create: idle(),
    remove: idle(),
    regenerate: idle(),
    rename: idle(),
    reveal: {
      mutateAsync: vi.fn().mockResolvedValue({ key_prefix: 'hyi-testkey01', api_key: FULL_KEY }),
      isPending: false,
    },
  };
  vi.mocked(useCreateApiKey).mockReturnValue(
    mutations.create as unknown as ReturnType<typeof useCreateApiKey>,
  );
  vi.mocked(useDeleteApiKey).mockReturnValue(
    mutations.remove as unknown as ReturnType<typeof useDeleteApiKey>,
  );
  vi.mocked(useRegenerateApiKey).mockReturnValue(
    mutations.regenerate as unknown as ReturnType<typeof useRegenerateApiKey>,
  );
  vi.mocked(useRenameApiKey).mockReturnValue(
    mutations.rename as unknown as ReturnType<typeof useRenameApiKey>,
  );
  vi.mocked(useRevealApiKey).mockReturnValue(
    mutations.reveal as unknown as ReturnType<typeof useRevealApiKey>,
  );
}

function mockList(item: ApiKeyListItem): void {
  mockKeys([item]);
}

const FULL_KEY = 'hyi-testkey01-FULL-SECRET-VALUE';
const MASKED = 'hyi-testkey01********************';

function makeItem(overrides: Partial<ApiKeyListItem> = {}): ApiKeyListItem {
  return {
    revealable: true,
    key_prefix: 'hyi-testkey01',
    key_masked: MASKED,
    created_at: '2026-05-06T12:00:00.000Z',
    last_used_at: null,
    status: 'active',
    ...overrides,
  };
}

let writeText: ReturnType<typeof vi.fn>;

beforeEach(() => {
  vi.spyOn(window, 'prompt').mockImplementation(() => {
    throw new Error('prompt() is not supported.');
  });
  vi.spyOn(window, 'confirm').mockImplementation(() => {
    throw new Error('confirm() is not supported.');
  });
  writeText = vi.fn().mockResolvedValue(undefined);
  Object.defineProperty(navigator, 'clipboard', {
    value: { writeText },
    configurable: true,
  });
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  // window.prompt / window.confirm spies must not leak into the next test.
  vi.restoreAllMocks();
});

describe('ApiKeyManager reveal + copy', () => {
  it.each(['active', 'revoked'])(
    'shows a masked %s key without asking anything',
    async (status) => {
      mockList(makeItem({ status }));
      render(<ApiKeyManager />);

      expect(screen.getByText(MASKED)).toBeInTheDocument();
      expect(screen.queryByText(FULL_KEY)).not.toBeInTheDocument();

      fireEvent.click(screen.getByRole('button', { name: 'Show key' }));

      expect(await screen.findByText(FULL_KEY)).toBeInTheDocument();
      expect(mutations.reveal.mutateAsync).toHaveBeenCalledWith('hyi-testkey01');
      expect(screen.queryByRole('dialog')).not.toBeInTheDocument();

      // Hidden and shown again on this page without fetching it again.
      fireEvent.click(screen.getByRole('button', { name: 'Hide key' }));
      expect(screen.getByText(MASKED)).toBeInTheDocument();
      fireEvent.click(screen.getByRole('button', { name: 'Show key' }));
      expect(screen.getByText(FULL_KEY)).toBeInTheDocument();
      expect(mutations.reveal.mutateAsync).toHaveBeenCalledTimes(1);
    },
  );

  it('copies a saved key in one click, and then without fetching it again', async () => {
    mockList(makeItem());
    render(<ApiKeyManager />);

    fireEvent.click(screen.getByRole('button', { name: 'Copy key' }));

    await waitFor(() => expect(writeText).toHaveBeenCalledWith(FULL_KEY));
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    // Copying does not put the key on the screen.
    expect(screen.queryByText(FULL_KEY)).not.toBeInTheDocument();
    await waitFor(() => expect(toast.success).toHaveBeenCalled());

    fireEvent.click(screen.getByRole('button', { name: 'Copy key' }));
    expect(writeText).toHaveBeenCalledTimes(2);
    expect(mutations.reveal.mutateAsync).toHaveBeenCalledTimes(1);
  });

  it('keeps the key hidden and says why when it cannot be fetched', async () => {
    mockList(makeItem());
    mutations.reveal.mutateAsync.mockRejectedValueOnce(new Error('API key not found'));
    render(<ApiKeyManager />);

    fireEvent.click(screen.getByRole('button', { name: 'Show key' }));

    await waitFor(() => expect(toast.error).toHaveBeenCalledWith('API key not found'));
    expect(screen.queryByText(FULL_KEY)).not.toBeInTheDocument();
    expect(screen.getByText(MASKED)).toBeInTheDocument();
  });

  it('says so when the clipboard refuses the key', async () => {
    mockList(makeItem());
    writeText.mockRejectedValueOnce(new Error('denied'));
    render(<ApiKeyManager />);

    fireEvent.click(screen.getByRole('button', { name: 'Copy key' }));

    await waitFor(() => expect(toast.error).toHaveBeenCalled());
    expect(toast.success).not.toHaveBeenCalled();
  });

  it('copies a saved key and a new one on a plain-http console, which has no clipboard', async () => {
    Object.defineProperty(navigator, 'clipboard', { value: undefined, configurable: true });
    const copied: string[] = [];
    document.execCommand = vi.fn(() => {
      copied.push(document.querySelector<HTMLTextAreaElement>('textarea[readonly]')!.value);
      return true;
    });
    mockList(makeItem());
    render(<ApiKeyManager />);
    fireEvent.click(screen.getByRole('button', { name: 'Copy key' }));
    await waitFor(() => expect(toast.success).toHaveBeenCalledTimes(1));

    fireEvent.click(screen.getByRole('button', { name: 'Create API key' }));
    fireEvent.click(
      within(screen.getByRole('dialog')).getByRole('button', { name: 'Create API key' }),
    );
    await screen.findByText('hyi-new');
    vi.mocked(toast.success).mockClear();
    // The new key's banner comes before the list.
    fireEvent.click(screen.getAllByRole('button', { name: 'Copy key' })[0]);
    await waitFor(() => expect(toast.success).toHaveBeenCalledTimes(1));
    expect(copied).toEqual([FULL_KEY, 'hyi-new']);
    expect(toast.error).not.toHaveBeenCalled();
  });

  it('does not render reveal/copy controls for a legacy key without a saved value', () => {
    mockList(makeItem({ revealable: false }));
    render(<ApiKeyManager />);

    expect(screen.getByText(MASKED)).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Show key' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Copy key' })).not.toBeInTheDocument();
    expect(
      screen.getByText(/Full key is only shown immediately after creation or regeneration/),
    ).toBeInTheDocument();
  });
});

describe('ApiKeyManager with several keys', () => {
  it('offers Create while an account holds keys, and names each one', () => {
    mockKeys([
      makeItem({ key_prefix: 'hyi-aaaaaaaa', key_masked: 'hyi-aaaa****', name: 'laptop' }),
      makeItem({ key_prefix: 'hyi-bbbbbbbb', key_masked: 'hyi-bbbb****', name: null }),
    ]);
    render(<ApiKeyManager />);

    expect(screen.getByRole('button', { name: 'Create API key' })).toBeEnabled();
    expect(screen.getByText('laptop')).toBeInTheDocument();
    expect(screen.getByText('Unnamed key')).toBeInTheDocument();
    // No limit is presented: the server's ceiling is a safety net, not a quota.
    expect(screen.queryByText(/ of \d+ active/)).not.toBeInTheDocument();
  });

  it('shows what each key spent today and this month', () => {
    mockKeys([
      makeItem({
        key_prefix: 'hyi-aaaaaaaa',
        key_masked: 'hyi-aaaa****',
        spent_today_usd: 0.5,
        spent_month_usd: 12.25,
      }),
    ]);
    render(<ApiKeyManager />);

    expect(screen.getByText('$0.50 today')).toBeInTheDocument();
    expect(screen.getByText('$12.25 this month')).toBeInTheDocument();
  });

  it('creates a key with an in-page form when native prompts are unavailable', async () => {
    mockKeys([]);
    render(<ApiKeyManager />);

    fireEvent.click(screen.getByRole('button', { name: 'Create API key' }));

    const dialog = screen.getByRole('dialog', { name: 'Create API key' });
    const input = within(dialog).getByRole('textbox', { name: 'Name (optional)' });
    expect(input).toHaveFocus();
    fireEvent.change(input, { target: { value: '  ci  ' } });
    fireEvent.submit(input.closest('form')!);
    await waitFor(() =>
      expect(mutations.create.mutateAsync).toHaveBeenCalledWith({ name: 'ci', projectId: null }),
    );
    expect(window.prompt).not.toHaveBeenCalled();
    expect(await screen.findByText('hyi-new')).toBeInTheDocument();
  });

  it('cancels without creating a key and restores focus to the trigger', () => {
    mockKeys([]);
    render(<ApiKeyManager />);

    const trigger = screen.getByRole('button', { name: 'Create API key' });
    trigger.focus();
    fireEvent.click(trigger);

    fireEvent.keyDown(screen.getByRole('textbox'), { key: 'Escape' });
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Create API key' })).toHaveFocus();
    expect(mutations.create.mutateAsync).not.toHaveBeenCalled();
  });

  it('supports keyboard row actions and returns focus after cancelling a dialog', () => {
    mockKeys([makeItem({ name: 'laptop' })]);
    render(<ApiKeyManager />);
    const trigger = screen.getByRole('button', { name: 'Actions for laptop' });
    trigger.focus();
    fireEvent.keyDown(trigger, { key: 'ArrowDown' });
    expect(screen.getByRole('menuitem', { name: 'Limits' })).toHaveFocus();
    fireEvent.keyDown(screen.getByRole('menu'), { key: 'End' });
    expect(screen.getByRole('menuitem', { name: 'Revoke' })).toHaveFocus();
    fireEvent.keyDown(screen.getByRole('menu'), { key: 'Escape' });
    expect(screen.queryByRole('menu')).not.toBeInTheDocument();
    expect(trigger).toHaveFocus();
    fireEvent.click(trigger);
    fireEvent.click(screen.getByRole('menuitem', { name: 'Rename' }));
    expect(screen.queryByRole('menu')).not.toBeInTheDocument();
    expect(screen.getByRole('textbox')).toHaveFocus();
    fireEvent.keyDown(screen.getByRole('textbox'), { key: 'Escape' });
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(trigger).toHaveFocus();
    expect(mutations.rename.mutateAsync).not.toHaveBeenCalled();
  });

  it('regenerates the key on its own row', async () => {
    mockKeys([
      makeItem({ key_prefix: 'hyi-aaaaaaaa', key_masked: 'hyi-aaaa****' }),
      makeItem({ key_prefix: 'hyi-bbbbbbbb', key_masked: 'hyi-bbbb****' }),
    ]);
    render(<ApiKeyManager />);

    fireEvent.click(screen.getByRole('button', { name: 'Actions for hyi-bbbbbbbb' }));
    fireEvent.click(screen.getByRole('menuitem', { name: 'Regenerate' }));
    const dialog = screen.getByRole('dialog', { name: 'Regenerate' });
    expect(within(dialog).getByText('hyi-bbbb****')).toBeInTheDocument();
    expect(mutations.regenerate.mutateAsync).not.toHaveBeenCalled();
    fireEvent.click(within(dialog).getByRole('button', { name: 'Regenerate' }));

    await waitFor(() =>
      expect(mutations.regenerate.mutateAsync).toHaveBeenCalledWith('hyi-bbbbbbbb'),
    );
  });

  it('renames a key, clearing the name on a blank answer', async () => {
    mockKeys([makeItem({ key_prefix: 'hyi-aaaaaaaa', name: 'old' })]);
    render(<ApiKeyManager />);

    fireEvent.click(screen.getByRole('button', { name: 'Actions for old' }));
    fireEvent.click(screen.getByRole('menuitem', { name: 'Rename' }));
    const dialog = screen.getByRole('dialog', { name: 'Rename' });
    const input = within(dialog).getByRole('textbox');
    expect(input).toHaveValue('old');
    fireEvent.change(input, { target: { value: '   ' } });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Rename' }));

    await waitFor(() =>
      expect(mutations.rename.mutateAsync).toHaveBeenCalledWith({
        keyPrefix: 'hyi-aaaaaaaa',
        name: null,
      }),
    );
  });

  it('keeps a failed create open with its name so it can be retried', async () => {
    mockKeys([]);
    mutations.create.mutateAsync.mockRejectedValueOnce(new Error('Could not create this key'));
    render(<ApiKeyManager />);
    fireEvent.click(screen.getByRole('button', { name: 'Create API key' }));
    const dialog = screen.getByRole('dialog');
    const input = within(dialog).getByRole('textbox');
    fireEvent.change(input, { target: { value: 'my laptop' } });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Create API key' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('Could not create this key');
    expect(input).toHaveValue('my laptop');
    fireEvent.click(within(dialog).getByRole('button', { name: 'Create API key' }));
    expect(await screen.findByText('hyi-new')).toBeInTheDocument();
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  });

  it('keeps a new key on show until that key itself is revoked', async () => {
    mockKeys([
      makeItem({ name: 'old', key_prefix: 'hyi-old00001' }),
      makeItem({ name: 'new', key_prefix: 'hyi-new00001' }),
    ]);
    const full = 'hyi-new00001-FULL-SECRET-VALUE';
    mutations.create.mutateAsync.mockResolvedValue({ api_key: full });
    render(<ApiKeyManager />);
    fireEvent.click(screen.getByRole('button', { name: 'Create API key' }));
    fireEvent.click(
      within(screen.getByRole('dialog')).getByRole('button', { name: 'Create API key' }),
    );
    expect(await screen.findByText(full)).toBeInTheDocument();

    const revoke = async (name: string) => {
      fireEvent.click(screen.getByRole('button', { name: `Actions for ${name}` }));
      fireEvent.click(screen.getByRole('menuitem', { name: 'Revoke' }));
      fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Revoke' }));
      await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
    };
    await revoke('old');
    expect(screen.getByText(full)).toBeInTheDocument();
    await revoke('new');
    expect(screen.queryByText(full)).not.toBeInTheDocument();
  });

  it('explains revocation and waits for confirmation before invalidating a key', async () => {
    mockKeys([makeItem({ name: 'laptop' })]);
    render(<ApiKeyManager />);
    fireEvent.click(screen.getByRole('button', { name: 'Actions for laptop' }));
    fireEvent.click(screen.getByRole('menuitem', { name: 'Revoke' }));
    const dialog = screen.getByRole('dialog', { name: 'Revoke' });
    expect(within(dialog).getByText(/stop working immediately/)).toBeInTheDocument();
    expect(mutations.remove.mutateAsync).not.toHaveBeenCalled();
    fireEvent.click(within(dialog).getByRole('button', { name: 'Revoke' }));
    await waitFor(() => expect(mutations.remove.mutateAsync).toHaveBeenCalledWith('hyi-testkey01'));
    expect(window.confirm).not.toHaveBeenCalled();
  });

  it('shows revoked keys with their usage history directly after active keys', () => {
    mockKeys([
      makeItem({ key_prefix: 'hyi-aaaaaaaa', key_masked: 'hyi-live****' }),
      makeItem({
        key_prefix: 'hyi-dddddddd',
        key_masked: 'hyi-dead****',
        status: 'revoked',
      }),
    ]);
    render(<ApiKeyManager />);

    expect(screen.getByText('hyi-live****')).toBeInTheDocument();
    expect(screen.getByText('hyi-dead****')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Actions for hyi-dddddddd' }));
    expect(screen.getByRole('menuitem', { name: 'Remove' })).toBeInTheDocument();
    expect(screen.getByText('revoked')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /revoked keys/i })).not.toBeInTheDocument();
  });

  it('links each key to its own page and sums up its limits', () => {
    mockKeys([
      makeItem({
        key_prefix: 'hyi-aaaaaaaa',
        name: 'ci',
        budget_daily_usd: 5,
        allowed_models: ['m-a', 'm-b'],
      }),
      makeItem({ key_prefix: 'hyi-bbbbbbbb', name: 'laptop' }),
    ]);
    render(<ApiKeyManager />);

    expect(screen.getByRole('link', { name: 'ci' })).toHaveAttribute(
      'href',
      '/dashboard/keys/hyi-aaaaaaaa',
    );
    expect(screen.getByText('$5.00/day · 2 models')).toBeInTheDocument();
    expect(screen.getByText('No limits')).toBeInTheDocument();
  });

  it("opens a key's limits from its actions", () => {
    mockKeys([makeItem({ key_prefix: 'hyi-aaaaaaaa', name: 'ci' })]);
    render(<ApiKeyManager />);

    fireEvent.click(screen.getByRole('button', { name: 'Actions for ci' }));
    fireEvent.click(screen.getByRole('menuitem', { name: 'Limits' }));

    expect(push).toHaveBeenCalledWith('/dashboard/keys/hyi-aaaaaaaa');
  });

  it("says that regenerating keeps the key's name, limits and spend", () => {
    mockKeys([makeItem({ key_prefix: 'hyi-aaaaaaaa', name: 'ci' })]);
    render(<ApiKeyManager />);

    fireEvent.click(screen.getByRole('button', { name: 'Actions for ci' }));
    fireEvent.click(screen.getByRole('menuitem', { name: 'Regenerate' }));

    expect(
      within(screen.getByRole('dialog')).getByText(/keeps its name, limits and spend/),
    ).toBeInTheDocument();
  });
});

function project(overrides: Partial<Project> = {}): Project {
  return {
    id: 'proj_default',
    name: 'Default',
    is_default: true,
    budget_daily_usd: null,
    budget_monthly_usd: null,
    allowed_models: null,
    max_concurrent_requests: null,
    spent_today_usd: 0,
    spent_month_usd: 0,
    key_count: 0,
    created_at: '2026-11-01T00:00:00Z',
    ...overrides,
  };
}

function mockProjects(items: Project[]): void {
  vi.mocked(useProjects).mockReturnValue({ data: items } as ReturnType<typeof useProjects>);
}

const CI = project({
  id: 'proj_ci',
  name: 'CI',
  is_default: false,
  budget_daily_usd: 5,
  spent_today_usd: 1,
});

describe('ApiKeyManager and projects', () => {
  it('stays a plain list of keys while the account has only an unlimited Default', () => {
    mockProjects([project()]);
    mockKeys([makeItem({ name: 'laptop', project_id: 'proj_default', project_name: 'Default' })]);
    render(<ApiKeyManager />);

    expect(screen.queryByRole('region', { name: 'Default' })).not.toBeInTheDocument();
    expect(screen.queryByText('Default')).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'New project' })).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'Create API key' }));
    expect(within(screen.getByRole('dialog')).queryByText('Project')).not.toBeInTheDocument();
  });

  it('groups keys under their projects once there is more than one', () => {
    mockProjects([project({ key_count: 1 }), CI]);
    mockKeys([
      makeItem({ key_prefix: 'hyi-aaaaaaaa', name: 'laptop', project_id: 'proj_default' }),
      makeItem({ key_prefix: 'hyi-bbbbbbbb', name: 'runner', project_id: 'proj_ci' }),
    ]);
    render(<ApiKeyManager />);

    const ci = screen.getByRole('region', { name: 'CI' });
    expect(within(ci).getByRole('link', { name: 'runner' })).toBeInTheDocument();
    expect(within(ci).queryByRole('link', { name: 'laptop' })).not.toBeInTheDocument();
    expect(within(ci).getByText(/\$1\.00 of \$5\.00 today/)).toBeInTheDocument();
    const fallback = screen.getByRole('region', { name: 'Default' });
    expect(within(fallback).getByRole('link', { name: 'laptop' })).toBeInTheDocument();
  });

  it('shows Default as a group when its own limits apply', () => {
    mockProjects([project({ budget_daily_usd: 2 })]);
    mockKeys([makeItem({ name: 'laptop', project_id: 'proj_default' })]);
    render(<ApiKeyManager />);

    expect(screen.getByRole('region', { name: 'Default' })).toBeInTheDocument();
  });

  it('creates a key in the project whose Add key was used', async () => {
    mockProjects([project(), CI]);
    mockKeys([]);
    render(<ApiKeyManager />);

    const ci = screen.getByRole('region', { name: 'CI' });
    expect(within(ci).getByText('No keys in this project yet.')).toBeInTheDocument();
    fireEvent.click(within(ci).getByRole('button', { name: 'Add key' }));
    fireEvent.click(
      within(screen.getByRole('dialog')).getByRole('button', { name: 'Create API key' }),
    );

    await waitFor(() =>
      expect(mutations.create.mutateAsync).toHaveBeenCalledWith({
        name: null,
        projectId: 'proj_ci',
      }),
    );
  });

  it('offers archiving for a named project but never for Default', () => {
    mockProjects([project(), CI]);
    mockKeys([]);
    render(<ApiKeyManager />);

    fireEvent.click(screen.getByRole('button', { name: 'Actions for Default' }));
    expect(screen.queryByRole('menuitem', { name: 'Archive' })).not.toBeInTheDocument();
    fireEvent.keyDown(document.activeElement ?? document.body, { key: 'Escape' });

    fireEvent.click(screen.getByRole('button', { name: 'Actions for CI' }));
    fireEvent.click(screen.getByRole('menuitem', { name: 'Archive' }));
    expect(within(screen.getByRole('dialog')).getByText(/Archive "CI"\?/)).toBeInTheDocument();
  });

  it("reaches Default's limits from the plain list", () => {
    mockProjects([project()]);
    mockKeys([makeItem({ name: 'laptop', project_id: 'proj_default' })]);
    render(<ApiKeyManager />);

    fireEvent.click(screen.getByRole('button', { name: 'Set limits for Default' }));
    expect(within(screen.getByRole('dialog')).getByLabelText('Daily budget (USD)')).toHaveValue('');
  });

  it('keeps archived-project keys apart after the last named project is archived', () => {
    mockProjects([project()]);
    mockKeys([
      makeItem({ key_prefix: 'hyi-aaaaaaaa', name: 'laptop', project_id: 'proj_default' }),
      makeItem({
        key_prefix: 'hyi-cccccccc',
        name: 'old',
        status: 'revoked',
        project_id: 'proj_gone',
        project_name: 'Gone',
      }),
    ]);
    render(<ApiKeyManager />);

    const archived = screen.getByRole('region', { name: 'Archived projects' });
    expect(within(archived).getByText('Gone')).toBeInTheDocument();
    expect(
      within(screen.getByRole('region', { name: 'Default' })).getByRole('link', { name: 'laptop' }),
    ).toBeInTheDocument();
  });

  it('says so when the projects fail to load, instead of acting as if there were none', () => {
    vi.mocked(useProjects).mockReturnValue({
      data: undefined,
      error: new Error('boom'),
    } as unknown as ReturnType<typeof useProjects>);
    mockKeys([makeItem({ name: 'laptop', project_id: 'proj_ci', project_name: 'CI' })]);
    render(<ApiKeyManager />);

    expect(
      screen.getByText('Failed to load projects. Please try again later.'),
    ).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'laptop' })).toBeInTheDocument();
    expect(screen.queryByRole('region', { name: 'Archived projects' })).not.toBeInTheDocument();
    expect(
      screen.queryByRole('button', { name: 'Set limits for Default' }),
    ).not.toBeInTheDocument();
  });

  it('keeps the revoked keys of an archived project, under their old project name', () => {
    mockProjects([project(), CI]);
    mockKeys([
      makeItem({
        key_prefix: 'hyi-cccccccc',
        name: 'old',
        status: 'revoked',
        project_id: 'proj_gone',
        project_name: 'Gone',
      }),
    ]);
    render(<ApiKeyManager />);

    const archived = screen.getByRole('region', { name: 'Archived projects' });
    expect(within(archived).getByRole('link', { name: 'old' })).toBeInTheDocument();
    expect(within(archived).getByText('Gone')).toBeInTheDocument();
  });
});
