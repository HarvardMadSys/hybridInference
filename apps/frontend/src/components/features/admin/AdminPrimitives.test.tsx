// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';

import { AdminSubTabs } from './AdminPrimitives';

afterEach(cleanup);

const TABS = [
  { key: 'updates', label: 'Updates', tabId: 'updates-tab', panelId: 'updates-panel' },
  { key: 'email', label: 'Email', tabId: 'email-tab', panelId: 'email-panel' },
] as const;

describe('AdminSubTabs', () => {
  it("shows a tab's note inside the tab, as part of its name", () => {
    render(
      <AdminSubTabs
        label="Channels"
        tabs={[TABS[0], { ...TABS[1], meta: <span>, 2 failed</span> }]}
        active="updates"
      />,
    );

    expect(screen.getByRole('tab', { name: 'Email, 2 failed' })).toHaveAttribute(
      'aria-controls',
      'email-panel',
    );
    expect(screen.getByRole('tab', { name: 'Updates' })).toBeInTheDocument();
  });
});
