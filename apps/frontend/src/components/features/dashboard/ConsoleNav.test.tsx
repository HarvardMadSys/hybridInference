import '@testing-library/jest-dom/vitest';
import { act, cleanup, render, screen, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

let pathname = '/dashboard';
let agentsEnabled = false;
let agentsUrl = '';
let organizationsEnabled = true;
let role = 'internal';
let playgroundAccess: boolean | undefined;
let organization: { id: string; name: string; role: 'member' | 'admin' } | null = null;

vi.mock('next/navigation', () => ({
  usePathname: () => pathname,
}));

vi.mock('@/components/providers', () => ({
  useAuth: () => ({
    state: {
      user: { id: 'internal-user', role, organization, playground_access: playgroundAccess },
    },
  }),
}));

vi.mock('@/components/providers/SiteConfigProvider', () => ({
  useSiteConfig: () => ({
    features: { agents: agentsEnabled, organizations: organizationsEnabled },
    agentsUrl,
  }),
}));

let batchEntry: boolean | null = false;
let batchError: string | null = null;
vi.mock('@/lib/hooks/queries/useBatchCapabilities', () => ({
  useBatchCapabilities: () => ({
    capabilities: batchEntry === null ? null : { show_entry: batchEntry },
    loading: false,
    error: batchError,
  }),
}));

vi.mock('@/components/ui/revealHorizontally', () => ({ revealHorizontally: vi.fn() }));
import { ConsoleNav, isCurrent } from './ConsoleNav';

function reset() {
  pathname = '/dashboard';
  agentsEnabled = false;
  agentsUrl = '';
  organizationsEnabled = true;
  role = 'internal';
  playgroundAccess = undefined;
  organization = null;
  batchEntry = false;
  batchError = null;
}

function adminLinks(): string[] {
  const list = screen.queryByRole('list', { name: 'Admin' });
  if (!list) return [];
  return within(list)
    .getAllByRole('link')
    .map((link) => link.textContent?.trim() ?? '');
}

function organizationLinks(): string[] {
  const list = screen.queryByRole('list', { name: 'Organization' });
  if (!list) return [];
  return within(list)
    .getAllByRole('link')
    .map((link) => link.textContent?.trim() ?? '');
}

describe('ConsoleNav pages', () => {
  afterEach(() => cleanup());
  beforeEach(reset);

  it('matches Home exactly and other pages by prefix', () => {
    expect(isCurrent('/dashboard', '/dashboard')).toBe(true);
    expect(isCurrent('/dashboard/keys', '/dashboard')).toBe(false);
    expect(isCurrent('/dashboard/batches/batch_1', '/dashboard/batches')).toBe(true);
    expect(isCurrent('/dashboard/batchesx', '/dashboard/batches')).toBe(false);
  });
});

describe('ConsoleNav administration and feature access', () => {
  afterEach(() => cleanup());
  beforeEach(() => {
    reset();
    agentsEnabled = true;
    agentsUrl = '/agents';
  });

  it.each([
    ['free', false, [], [], false],
    ['free', true, [], [], true],
    ['pro', true, [], [], true],
    ['internal', false, ['Chat', 'Agents'], [], false],
    ['internal', true, ['Chat', 'Agents'], [], true],
    ['admin', true, ['Chat', 'Agents'], ['Admin Console', 'pgAdmin'], true],
    ['admin', false, ['Chat', 'Agents'], ['Admin Console', 'pgAdmin'], false],
  ])(
    'a %s user with the Batches entry %s sees only the entries each permits',
    (userRole, entry, visibleFeatures, visibleAdmin, batches) => {
      role = userRole;
      batchEntry = entry;

      render(<ConsoleNav />);

      expect(adminLinks()).toEqual(visibleAdmin);
      for (const name of ['Chat', 'Agents']) {
        expect(screen.queryAllByRole('link', { name })).toHaveLength(
          visibleFeatures.includes(name) ? 1 : 0,
        );
      }
      expect(screen.queryAllByRole('link', { name: 'Batches' })).toHaveLength(batches ? 1 : 0);
    },
  );

  it.each([
    ['free', true, true],
    ['free', false, false],
    ['internal', true, true],
    ['internal', false, false],
  ])(
    'offers Chat to a %s user as the gateway says (%s), and Agents by role alone',
    (userRole, access, offered) => {
      role = userRole;
      playgroundAccess = access;

      render(<ConsoleNav />);

      expect(screen.queryAllByRole('link', { name: 'Chat' })).toHaveLength(offered ? 1 : 0);
      expect(screen.queryAllByRole('link', { name: 'Agents' })).toHaveLength(
        userRole === 'internal' ? 1 : 0,
      );
    },
  );

  it('fades an edge only while the row has entries beyond it', () => {
    render(<ConsoleNav />);
    const nav = screen.getByRole('navigation', { name: 'Console' });
    Object.defineProperty(nav, 'scrollWidth', { configurable: true, value: 700 });
    Object.defineProperty(nav, 'clientWidth', { configurable: true, value: 390 });
    Object.defineProperty(nav, 'scrollLeft', { configurable: true, value: 0, writable: true });
    const edge = (side: 'left' | 'right') =>
      nav.parentElement?.querySelector(`[data-nav-edge="${side}"]`);

    act(() => void nav.dispatchEvent(new Event('scroll')));
    expect(edge('right')).toBeInTheDocument();
    expect(edge('left')).not.toBeInTheDocument();

    // At the end of the row there is nothing more to the right.
    nav.scrollLeft = 310;
    act(() => void nav.dispatchEvent(new Event('scroll')));
    expect(edge('right')).not.toBeInTheDocument();
    expect(edge('left')).toBeInTheDocument();
  });

  it.each(['internal', 'admin'])(
    'keeps the legacy entry for %s when the first lookup fails',
    (userRole) => {
      role = userRole;
      batchEntry = null;
      batchError = 'offline';

      render(<ConsoleNav />);

      expect(screen.getByRole('link', { name: 'Batches' })).toBeInTheDocument();
    },
  );

  it('does not infer a free account has history when its first lookup fails', () => {
    role = 'free';
    batchEntry = null;
    batchError = 'offline';

    render(<ConsoleNav />);

    expect(screen.queryByRole('link', { name: 'Batches' })).not.toBeInTheDocument();
  });
});

describe('ConsoleNav organization console', () => {
  afterEach(() => cleanup());
  beforeEach(reset);

  it.each([
    [
      'a member that is not an administrator',
      { id: 'o-1', name: 'Example University', role: 'member' },
    ],
    ['an account in no organization', null],
  ] as const)('shows no entry to %s', (_who, membership) => {
    organization = membership;

    render(<ConsoleNav />);

    expect(organizationLinks()).toEqual([]);
    expect(screen.queryByText('Example University')).not.toBeInTheDocument();
  });

  it('keeps the two administrator groups apart for an account that has both roles', () => {
    role = 'admin';
    organization = { id: 'o-1', name: 'Example University', role: 'admin' };

    render(<ConsoleNav />);

    expect(organizationLinks()).toEqual(['Example University']);
    expect(adminLinks()).toEqual(['Admin Console', 'pgAdmin']);
  });
});
