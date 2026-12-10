'use client';

import { useEffect, useState } from 'react';
import { usePathname, useRouter } from 'next/navigation';

import { BroadcastsTab } from '@/components/features/admin/BroadcastsTab';
import { SiteUpdatesTab } from '@/components/features/admin/SiteUpdatesTab';

export type AnnouncementsSubtab = 'updates' | 'email';

const UPDATES_TAB_ID = 'admin-announcements-updates-tab';
const UPDATES_PANEL_ID = 'admin-announcements-updates-panel';
const EMAIL_TAB_ID = 'admin-announcements-email-tab';
const EMAIL_PANEL_ID = 'admin-announcements-email-panel';

const SUBTABS = [
  { key: 'updates', label: 'Updates', tabId: UPDATES_TAB_ID, panelId: UPDATES_PANEL_ID },
  { key: 'email', label: 'Email', tabId: EMAIL_TAB_ID, panelId: EMAIL_PANEL_ID },
] as const;

interface AnnouncementsTabProps {
  initialSubtab?: AnnouncementsSubtab;
}

export function AnnouncementsTab({ initialSubtab }: AnnouncementsTabProps = {}) {
  const router = useRouter();
  const pathname = usePathname();
  const [activeSubtab, setActiveSubtab] = useState<AnnouncementsSubtab>(initialSubtab ?? 'updates');

  useEffect(() => {
    setActiveSubtab(initialSubtab ?? 'updates');
  }, [initialSubtab]);

  const onSelectSubtab = (subtab: AnnouncementsSubtab) => {
    setActiveSubtab(subtab);
    router.replace(subtab === 'updates' ? pathname : `${pathname}?tab=${subtab}`, {
      scroll: false,
    });
  };

  return (
    <div className="mt-6 space-y-4">
      <div
        role="tablist"
        aria-label="Announcement channels"
        className="inline-flex w-max max-w-full overflow-hidden rounded-lg border border-gray-200 bg-white"
      >
        {SUBTABS.map((tab) => {
          const isActive = tab.key === activeSubtab;
          return (
            <button
              key={tab.key}
              type="button"
              id={tab.tabId}
              role="tab"
              aria-selected={isActive}
              aria-controls={tab.panelId}
              onClick={() => onSelectSubtab(tab.key)}
              className={`whitespace-nowrap px-3.5 py-1.5 text-[13px] font-medium transition focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-gray-400 ${
                isActive ? 'bg-gray-900 text-white' : 'text-gray-600 hover:bg-gray-50'
              }`}
            >
              {tab.label}
            </button>
          );
        })}
      </div>

      {activeSubtab === 'email' ? (
        <div id={EMAIL_PANEL_ID} role="tabpanel" aria-labelledby={EMAIL_TAB_ID}>
          <BroadcastsTab />
        </div>
      ) : (
        <div id={UPDATES_PANEL_ID} role="tabpanel" aria-labelledby={UPDATES_TAB_ID}>
          <SiteUpdatesTab />
        </div>
      )}
    </div>
  );
}
