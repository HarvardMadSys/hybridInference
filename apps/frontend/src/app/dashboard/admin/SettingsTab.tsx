'use client';

import { useCallback, useEffect, useLayoutEffect, useRef, useState, type ReactNode } from 'react';
import { usePathname, useRouter } from 'next/navigation';
import {
  listRuntimeSettings,
  RuntimeSettingItem,
  applyRoleQuota,
  previewRoleQuotaApply,
  Role,
  RoleQuotaApplyResult,
  RoleQuotaPreview,
} from '@/lib/api/admin';
import {
  AdminEmptyState,
  AdminLoading,
  AdminNotice,
} from '@/components/features/admin/AdminPrimitives';
import { BUTTON_GHOST, BUTTON_SECONDARY } from '@/components/features/admin/adminStyles';
import {
  AddVariableControl,
  ConfigCategorySection,
  ConfigurationBackupSection,
  ConfigurationFilters,
  ConfigurationNotices,
  matchingSettingCount,
  useConfigurationEditor,
} from '@/components/features/admin/ConfigurationEditor';
import { useConfirmAction } from '@/components/features/admin/confirm/useConfirmAction';
import { categoryOf } from '@/components/features/configuration/configDrafts';
import { useMoney } from '@/lib/hooks/useMoney';
import { getErrorMessage } from '@/lib/utils/errors';
import { moneyCurrency } from '@/lib/utils/money';

import { AlertMutesSection } from './AlertMutesSection';
import { AlertSnoozeSection } from './AlertSnoozeSection';
import { useReports } from '@/report-ui/useReports';
import { BatchConcurrencySection } from './BatchConcurrencySection';
import { RoutewiseSettingsSection } from './RoutewiseSettingsSection';
import { RuntimeSettingsSection } from './RuntimeSettingsSection';
import { SettingsNav } from './SettingsNav';
import { SettingsOverview } from './SettingsOverviewPanel';
import { SignupPolicySection } from './SignupPolicySection';
import { configLabel } from './configLabels';
import { overviewItems } from './settingsOverview';
import { useLeaveGuard } from './useLeaveGuard';
import {
  CATEGORIES_ELSEWHERE,
  DEFAULT_SETTINGS_TAB,
  RUNTIME_GROUPS,
  SECTION_DESCRIPTIONS,
  SETTINGS_GROUPS,
  SETTINGS_SECTIONS,
  SETTINGS_TABS,
  blocksOf,
  isNamedCategory,
  panelMatchesQuery,
  runtimeGroupOf,
  sectionOfBlock,
  tabOfSection,
  type RuntimeGroupKey,
  type SettingsBlock,
  type SettingsPanelKey,
  type SettingsTabDefinition,
  type SettingsTabKey,
} from './settingsLayout';

const QUOTA_KEY_PREFIX = 'user_daily_quota_';

const tabId = (key: SettingsTabKey) => `admin-settings-${key}-tab`;
const panelId = (key: SettingsTabKey) => `admin-settings-${key}-panel`;
/** The sections under a tab's Advanced, which its toggle opens. */
const advancedId = (key: SettingsTabKey) => `admin-settings-${key}-advanced`;

/** The label of each heading of the navigation. */
const GROUP_LABELS: ReadonlyMap<string, string> = new Map(
  SETTINGS_GROUPS.map((group) => [group.key, group.label]),
);

/** The key of a section, unique on the page. */
function blockKey(block: SettingsBlock): string {
  switch (block.kind) {
    case 'config':
      return `config-${sectionOfBlock(block)}`;
    case 'unnamed-categories':
      return 'unnamed-categories';
    case 'runtime':
      return `runtime-${block.group}`;
    case 'panel':
      return `panel-${block.panel}`;
  }
}

/** A role quota's amount as the reader sees it, in the currency it was given in. */
function quotaAmount(source: RoleQuotaPreview | RoleQuotaApplyResult): number | null {
  return source.amount ?? (moneyCurrency(source) === 'USD' ? source.quota : null);
}

/** Sections that edit the configuration, and so have nothing to show without it. */
function needsConfiguration(block: SettingsBlock): boolean {
  return (
    block.kind === 'config' ||
    block.kind === 'unnamed-categories' ||
    (block.kind === 'panel' && (block.panel === 'add-variable' || block.panel === 'backup'))
  );
}

/** The element a link's `#hash` names: a section by its anchor, or a setting by its key. */
function anchorTarget(hash: string): HTMLElement | null {
  if (!hash) return null;
  return (
    document.getElementById(hash) ??
    Array.from(
      document.querySelectorAll<HTMLElement>('[data-config-key], [data-runtime-key]'),
    ).find(
      (element) => element.dataset.configKey === hash || element.dataset.runtimeKey === hash,
    ) ??
    null
  );
}

/** Unsaved changes and missing settings on a tab. */
interface TabCounts {
  dirty: number;
  missing: number;
}

/** What a tab shows beside its name, for the eye: an unsaved-changes dot, and how many settings are missing. */
function TabMeta({ dirty, missing }: TabCounts) {
  if (dirty === 0 && missing === 0) return null;
  return (
    <span className="flex shrink-0 items-center gap-1.5">
      {dirty > 0 ? <span className="h-1.5 w-1.5 rounded-full bg-amber-500" /> : null}
      {missing > 0 ? (
        <span className="rounded bg-red-50 px-1 text-[11px] font-medium tabular-nums text-red-700">
          {missing}
        </span>
      ) : null}
    </span>
  );
}

/** The same in words, after the tab's name: "Sign-up, unsaved changes, 1 missing". */
function tabStatus({ dirty, missing }: TabCounts): string {
  return `${dirty > 0 ? ', unsaved changes' : ''}${missing > 0 ? `, ${missing} missing` : ''}`;
}

/**
 * Where a section under Advanced stands: on screen, concealed while Advanced
 * is collapsed, or hidden because it has nothing to show (or a filter leaves
 * nothing of it).
 */
type AdvancedBlockState = 'shown' | 'concealed' | 'hidden';

/**
 * One section under a tab's Advanced. Concealed, it is `hidden="until-found"`:
 * the browser's find in page still looks in it, and a match opens Advanced
 * (`beforematch`). React 18 writes `hidden` only as a boolean, so the attribute
 * is set here, before the browser paints. The section stays mounted whatever
 * its state, and with it anything typed in it.
 */
function AdvancedBlock({
  state,
  tabKey,
  onFound,
  children,
}: {
  state: AdvancedBlockState;
  tabKey: SettingsTabKey;
  /** Opens the tab's Advanced. */
  onFound: (key: SettingsTabKey) => void;
  children: ReactNode;
}) {
  const ref = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    const element = ref.current;
    if (!element) return;
    if (state === 'shown') element.removeAttribute('hidden');
    else element.setAttribute('hidden', state === 'concealed' ? 'until-found' : '');
  }, [state]);
  useEffect(() => {
    const element = ref.current;
    if (!element) return undefined;
    const found = () => onFound(tabKey);
    element.addEventListener('beforematch', found);
    return () => element.removeEventListener('beforematch', found);
  }, [onFound, tabKey]);
  return <div ref={ref}>{children}</div>;
}

/** Whether a runtime setting matches a search, by key, label, description or group title. */
function runtimeMatchesQuery(setting: RuntimeSettingItem, query: string): boolean {
  const haystack =
    `${setting.key.replace(/_/g, ' ')} ${setting.description} ${RUNTIME_GROUPS[runtimeGroupOf(setting.key)].title}`.toLowerCase();
  return haystack.includes(query);
}

/**
 * Admin → Settings: every setting an administrator changes in the console but
 * the model configuration, which is on Admin → Routing → Models. An Overview
 * leads one tab per topic (see `settingsLayout`), listed beside them under the
 * headings Access, Inference, Monitoring and Deployment. Each tab holds its
 * whole topic together — the database-backed configuration, the runtime
 * settings, and the sections with an API of their own — so one change never
 * needs two tabs. It opens on what is commonly changed; its tuning waits under
 * Advanced, at its bottom, collapsed until it is opened, a search finds
 * something in it, or a link names a section or setting in it. A built-in
 * setting is shown under a plain name, with its variable's name beside it.
 *
 * Every tab stays mounted while another is shown, so a change waits
 * unsaved, wherever it was made, until it is saved or discarded. So does every
 * section under a collapsed Advanced, and one that needs attention — an
 * unsaved change, an error, a required value missing — stays on screen there.
 * Search looks through the configuration and the runtime settings on every
 * tab at once, Advanced included; Missing only lists the configuration that
 * still needs a value. Sections with an API of their own stay mounted but
 * hidden while a filter is on, so a change unsaved in one is not lost.
 */
export function SettingsTab({
  initialTab = DEFAULT_SETTINGS_TAB,
  initialMissingOnly = false,
}: {
  initialTab?: SettingsTabKey;
  initialMissingOnly?: boolean;
}) {
  const { insights } = useReports();
  const money = useMoney();
  const router = useRouter();
  const pathname = usePathname();
  // The model catalog is on Routing → Models: not listed here, nor found by a
  // search. A category's tuning settings are a section of their own, under
  // Advanced, and each document is on the tab it configures.
  const editor = useConfigurationEditor({
    initialMissingOnly,
    excludeCategories: CATEGORIES_ELSEWHERE,
    sections: SETTINGS_SECTIONS,
    labelOf: configLabel,
    onRestored: () => {
      setRestores((count) => count + 1);
      void loadRuntimeSettings();
    },
  });
  // A restored backup replaces what the other sections hold too: they start afresh.
  const [restores, setRestores] = useState(0);
  // One confirmation for the page's confirmed writes, so only one is ever asked for.
  const confirmation = useConfirmAction();
  const [activeTab, setActiveTab] = useState<SettingsTabKey>(initialTab);
  // The tabs whose Advanced is open. Each tab's is collapsed until it is opened.
  const [advancedOpen, setAdvancedOpen] = useState<ReadonlySet<SettingsTabKey>>(
    () => new Set<SettingsTabKey>(),
  );
  const [toast, setToast] = useState<string | null>(null);
  const toastTimeoutRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  // The tabs and their panels, whose top a tab chosen far down the page opens at.
  const contentRef = useRef<HTMLDivElement>(null);

  const [runtimeSettings, setRuntimeSettings] = useState<RuntimeSettingItem[]>([]);
  const [runtimeLoading, setRuntimeLoading] = useState(true);
  const [runtimeError, setRuntimeError] = useState<string | null>(null);
  const [quotaLoadingRole, setQuotaLoadingRole] = useState<Role | null>(null);
  const anchorHandled = useRef(false);
  // A section the page itself was asked to show (an Overview link), in place
  // of the address's `#hash`, until the link has been followed.
  const requestedAnchor = useRef<string | null>(null);
  // Bumped when the address's `#hash` changes on this page, or the page asks
  // for a section, to follow it too.
  const [anchorRequests, setAnchorRequests] = useState(0);

  const openAdvanced = useCallback(
    (key: SettingsTabKey) =>
      setAdvancedOpen((prev) => (prev.has(key) ? prev : new Set(prev).add(key))),
    [],
  );

  const toggleAdvanced = (key: SettingsTabKey) =>
    setAdvancedOpen((prev) => {
      const next = new Set(prev);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });

  useEffect(() => {
    const followHash = () => {
      anchorHandled.current = false;
      requestedAnchor.current = null;
      setAnchorRequests((count) => count + 1);
    };
    window.addEventListener('hashchange', followHash);
    return () => window.removeEventListener('hashchange', followHash);
  }, []);

  useEffect(() => {
    // Next's initial hash scroll can run before the sections exist. Wait for
    // both reads so the runtime sections above the target have their full height.
    if (!editor.settled || runtimeLoading || anchorHandled.current) return;
    const hash = requestedAnchor.current ?? window.location.hash.slice(1);
    const finish = () => {
      anchorHandled.current = true;
      requestedAnchor.current = null;
    };
    const target = anchorTarget(hash);
    if (!target) {
      finish();
      return;
    }
    if (target.closest('[hidden]')) {
      // A link to a section on another tab opens that tab first; this effect
      // runs again, and opens the tab's Advanced if the section is under it,
      // then scrolls once the section is shown. While a filter is on, a
      // hidden section stays hidden — there is nowhere to land.
      if (editor.filtering) {
        finish();
        return;
      }
      const key = target.closest<HTMLElement>('[data-settings-tab]')?.dataset.settingsTab;
      const owner = SETTINGS_TABS.find((tab) => tab.key === key);
      if (!owner) {
        finish();
        return;
      }
      if (owner.key !== activeTab) {
        setActiveTab(owner.key);
        router.replace(
          owner.key === DEFAULT_SETTINGS_TAB
            ? `${pathname}#${hash}`
            : `${pathname}?tab=${owner.key}#${hash}`,
          { scroll: false },
        );
        return;
      }
      if (target.closest('[data-advanced-of]') && !advancedOpen.has(owner.key)) {
        openAdvanced(owner.key);
        return;
      }
      finish();
      return;
    }
    finish();
    target.scrollIntoView({ block: 'start' });
  }, [
    editor.settled,
    editor.filtering,
    runtimeLoading,
    activeTab,
    advancedOpen,
    openAdvanced,
    anchorRequests,
    pathname,
    router,
  ]);

  // Unsaved changes in the sections that are not configuration, by section,
  // so a tab can say it has some while another is shown.
  const [unsavedBySection, setUnsavedBySection] = useState<Record<string, number>>({});
  const unsavedReporters = useRef(new Map<string, (count: number) => void>());

  // A tab keeps its changes while another is shown; another admin tab,
  // being a page of its own, would not, so leaving with any unsaved asks first.
  useLeaveGuard(
    editor.groups.reduce((total, group) => total + editor.dirtyCount(group), 0) +
      Object.values(unsavedBySection).reduce((total, count) => total + count, 0),
  );

  useEffect(() => {
    setActiveTab(initialTab);
  }, [initialTab]);

  /** The section's reporter: the same function every render, so reporting runs only on a change. */
  const reportUnsaved = (key: string) => {
    let report = unsavedReporters.current.get(key);
    if (!report) {
      report = (count: number) =>
        setUnsavedBySection((prev) =>
          (prev[key] ?? 0) === count ? prev : { ...prev, [key]: count },
        );
      unsavedReporters.current.set(key, report);
    }
    return report;
  };

  const loadRuntimeSettings = useCallback(async () => {
    setRuntimeLoading(true);
    setRuntimeError(null);
    try {
      const resp = await listRuntimeSettings();
      setRuntimeSettings(resp.settings);
    } catch (e) {
      setRuntimeError(getErrorMessage(e));
    } finally {
      setRuntimeLoading(false);
    }
  }, []);

  useEffect(() => {
    void loadRuntimeSettings();
  }, [loadRuntimeSettings]);

  useEffect(
    () => () => {
      if (toastTimeoutRef.current !== null) {
        clearTimeout(toastTimeoutRef.current);
        toastTimeoutRef.current = null;
      }
    },
    [],
  );

  const flashToast = (msg: string) => {
    if (toastTimeoutRef.current !== null) {
      clearTimeout(toastTimeoutRef.current);
    }
    setToast(msg);
    toastTimeoutRef.current = setTimeout(() => {
      setToast(null);
      toastTimeoutRef.current = null;
    }, 3000);
  };

  /**
   * Re-render the server components after a runtime setting changed. The site
   * configuration they read follows some of these settings: sign-up and email
   * verification decide whether the email transport's settings are required, and
   * user authentication whether the sign-in secrets are — so whether the
   * "required settings are missing" banner shows.
   */
  const refreshSiteConfig = () => router.refresh();

  const replaceSetting = (updated: RuntimeSettingItem) =>
    setRuntimeSettings((prev) => prev.map((s) => (s.key === updated.key ? updated : s)));

  // The preview is a read; applying is the write, confirmed with what the preview found.
  const onClickApply = async (role: Role) => {
    setQuotaLoadingRole(role);
    let preview: RoleQuotaPreview;
    try {
      preview = await previewRoleQuotaApply(role);
    } catch (e) {
      flashToast(`Preview failed: ${getErrorMessage(e)}`);
      return;
    } finally {
      setQuotaLoadingRole(null);
    }
    // The amount is the preview's own, in the currency the preview was given in.
    const currency = moneyCurrency(preview);
    confirmation.request({
      title: `Apply the ${preview.role} quota to existing keys?`,
      confirmLabel: 'Apply quota',
      busyLabel: 'Applying…',
      tone: 'danger',
      body: (
        <p>
          This sets the daily quota to{' '}
          <strong>{money.format(quotaAmount(preview), undefined, currency)}</strong> on{' '}
          <strong>{preview.keys_affected}</strong> active API keys belonging to{' '}
          <strong>{preview.users_affected}</strong> users with role <code>{preview.role}</code>.
          Custom per-key overrides will be lost.
        </p>
      ),
      run: async () => {
        // The native amount, applied in the currency the preview was given in.
        const res = await applyRoleQuota(preview.role, currency);
        const applied = money.format(quotaAmount(res), undefined, moneyCurrency(res));
        flashToast(`Updated ${res.keys_updated} keys for role ${preview.role} to ${applied}`);
      },
    });
  };

  const { filtering } = editor;

  // While searching, the runtime settings that match join the configuration
  // results; under Missing only they never match (nothing runtime is missing).
  const searchQuery = editor.query.trim().toLowerCase();
  const matchingRuntime =
    filtering && !editor.missingOnly && searchQuery
      ? runtimeSettings.filter((setting) => runtimeMatchesQuery(setting, searchQuery))
      : [];
  const runtimeForGroup = (group: RuntimeGroupKey) =>
    filtering
      ? matchingRuntime.filter((setting) => runtimeGroupOf(setting.key) === group)
      : runtimeSettings.filter((setting) => runtimeGroupOf(setting.key) === group);

  /** The configuration sections no tab names. */
  const unnamedGroups = (groups: typeof editor.groups) =>
    groups.filter((group) => !isNamedCategory(categoryOf(group)));

  /** Whether a section has anything to show on this gateway, filters aside. */
  const hasContent = (block: SettingsBlock): boolean => {
    switch (block.kind) {
      case 'config':
        return editor.groups.some((group) => group.id === sectionOfBlock(block));
      case 'unnamed-categories':
        return unnamedGroups(editor.groups).length > 0;
      case 'runtime':
        // The catch-all waits unseen while loading, as its section does.
        return (
          (runtimeLoading && block.group !== 'other') ||
          runtimeSettings.some((setting) => runtimeGroupOf(setting.key) === block.group)
        );
      case 'panel':
        if (block.panel === 'usage-insights' && !insights) return false;
        return editor.config !== null || !needsConfiguration(block);
    }
  };

  // A tab with nothing to show on this gateway is not listed: Other until a
  // later backend brings something for it, a configuration tab while the
  // configuration cannot be read. The tab the address names stays listed while
  // the runtime settings it may hold are on their way.
  const tabs = SETTINGS_TABS.filter(
    (tab) => blocksOf(tab).some(hasContent) || (runtimeLoading && tab.key === activeTab),
  );
  const currentTab = tabs.some((tab) => tab.key === activeTab) ? activeTab : tabs[0].key;

  // Once both reads have answered, a tab the address names that this gateway
  // does not list opens the Overview, and the address says so.
  const unlisted =
    editor.settled && !runtimeLoading && !filtering && !tabs.some((tab) => tab.key === activeTab);
  useEffect(() => {
    if (!unlisted) return;
    setActiveTab(DEFAULT_SETTINGS_TAB);
    router.replace(`${pathname}${window.location.hash}`, { scroll: false });
  }, [unlisted, pathname, router]);

  if (!editor.settled) {
    return (
      <div className="mt-6">
        <AdminLoading />
      </div>
    );
  }

  /** Show a tab, and say so in the address: with `hash`, at the section it names. */
  const selectTab = (key: SettingsTabKey, hash?: string) => {
    setActiveTab(key);
    const address = key === DEFAULT_SETTINGS_TAB ? pathname : `${pathname}?tab=${key}`;
    router.replace(hash ? `${address}#${hash}` : address, { scroll: false });
    // A tab chosen far down a long one opens at its top, not partway down it.
    const content = contentRef.current;
    if (!hash && content && content.getBoundingClientRect().top < 0) {
      content.scrollIntoView?.({ block: 'start' });
    }
  };

  /**
   * Open a tab, and the section `hash` names on it, as a link to it would: the
   * address keeps the hash, and the page's link handling opens the section's
   * Advanced, if it is under one, and scrolls to it.
   */
  const openTab = (key: SettingsTabKey, hash?: string) => {
    selectTab(key, hash);
    if (!hash) return;
    requestedAnchor.current = hash;
    anchorHandled.current = false;
    setAnchorRequests((count) => count + 1);
  };

  const clearFilters = () => {
    editor.setQuery('');
    editor.setMissingOnly(false);
    // Drops a `?missing=1` the page was opened with, so a reload does not filter again.
    selectTab(currentTab);
  };

  /** A tab's unsaved changes and missing settings, wherever on it they are. */
  const tabCounts = (tab: SettingsTabDefinition): TabCounts => {
    const groups = editor.groups.filter(
      (group) => tabOfSection(group.id, categoryOf(group)) === tab.key,
    );
    const unsavedElsewhere = blocksOf(tab).reduce(
      (total, block) =>
        block.kind === 'runtime' || block.kind === 'panel'
          ? total + (unsavedBySection[blockKey(block)] ?? 0)
          : total,
      0,
    );
    return {
      dirty:
        groups.reduce((total, group) => total + editor.dirtyCount(group), 0) + unsavedElsewhere,
      missing: groups.reduce(
        (total, group) => total + group.entries.filter((entry) => entry.missing).length,
        0,
      ),
    };
  };

  const renderQuotaApply = (setting: RuntimeSettingItem, unsaved: boolean) =>
    setting.key.startsWith(QUOTA_KEY_PREFIX) ? (
      <button
        type="button"
        onClick={() => void onClickApply(setting.key.slice(QUOTA_KEY_PREFIX.length) as Role)}
        // It applies the saved quota, not the one being typed.
        disabled={unsaved || quotaLoadingRole !== null || confirmation.busy}
        title={unsaved ? 'Save or discard the new quota first' : undefined}
        className={`${BUTTON_SECONDARY} min-w-[10.5rem] justify-center`}
      >
        {quotaLoadingRole === setting.key.slice(QUOTA_KEY_PREFIX.length)
          ? 'Loading…'
          : 'Apply to existing users'}
      </button>
    ) : null;

  /** Whether a filter leaves anything of a section. A section with its own API it hides. */
  const matchesFilter = (block: SettingsBlock): boolean => {
    switch (block.kind) {
      case 'config':
        return editor.visibleGroups.some((group) => group.id === sectionOfBlock(block));
      case 'unnamed-categories':
        return unnamedGroups(editor.visibleGroups).length > 0;
      case 'runtime':
        return runtimeForGroup(block.group).length > 0;
      case 'panel':
        // Found by its name or what it is for; nothing in one is ever missing.
        return (
          !editor.missingOnly && panelMatchesQuery(block.panel, searchQuery) && hasContent(block)
        );
    }
  };

  /**
   * Whether a configuration section needs the administrator: it holds unsaved
   * changes, a save is writing it or failed, or a value is missing or refused.
   */
  const configNeedsAttention = (id: string): boolean => {
    const group = editor.groups.find((candidate) => candidate.id === id);
    return Boolean(
      group &&
      (editor.dirtyCount(group) > 0 ||
        editor.savingGroup === id ||
        editor.groupErrors[id] ||
        group.entries.some((entry) => entry.missing || entry.invalid != null)),
    );
  };

  /**
   * Whether a section must stay on screen under a collapsed Advanced. A runtime
   * group or a section with its own API keeps a failed save as an unsaved change.
   */
  const needsAttention = (block: SettingsBlock): boolean => {
    switch (block.kind) {
      case 'config':
        return configNeedsAttention(sectionOfBlock(block));
      case 'unnamed-categories':
        return unnamedGroups(editor.groups).some((group) => configNeedsAttention(group.id));
      case 'runtime':
      case 'panel':
        return (unsavedBySection[blockKey(block)] ?? 0) > 0;
    }
  };

  const advancedState = (tab: SettingsTabDefinition, block: SettingsBlock): AdvancedBlockState => {
    if (filtering) return matchesFilter(block) ? 'shown' : 'hidden';
    if (!hasContent(block)) return 'hidden';
    return advancedOpen.has(tab.key) || needsAttention(block) ? 'shown' : 'concealed';
  };

  const runtimeSection = (group: RuntimeGroupKey, tag: ReactNode) => (
    <RuntimeSettingsSection
      id={`settings-${group}`}
      title={RUNTIME_GROUPS[group].title}
      description={RUNTIME_GROUPS[group].description}
      tag={tag}
      settings={runtimeSettings.filter((setting) => runtimeGroupOf(setting.key) === group)}
      visibleKeys={
        filtering ? new Set(runtimeForGroup(group).map((setting) => setting.key)) : undefined
      }
      // The catch-all is usually empty: it waits unseen rather than flash a spinner.
      loading={runtimeLoading && group !== 'other'}
      onSaved={replaceSetting}
      onAfterWrite={refreshSiteConfig}
      onToast={flashToast}
      renderExtra={group === 'quotas' ? renderQuotaApply : undefined}
      onUnsavedChange={reportUnsaved(`runtime-${group}`)}
    />
  );

  const panelSection = (panel: SettingsPanelKey, onScreen: boolean) => {
    const onUnsavedChange = reportUnsaved(`panel-${panel}`);
    switch (panel) {
      case 'overview':
        return (
          <SettingsOverview
            items={overviewItems(editor.config?.entries ?? null, runtimeSettings)}
            shortcuts={tabs
              .filter((tab) => tab.key !== 'overview')
              .map((tab) => ({ key: tab.key, label: tab.label, description: tab.description }))}
            onOpen={openTab}
          />
        );
      case 'usage-insights':
        if (!insights) return null;
        return <insights.Settings onToast={flashToast} onUnsavedChange={onUnsavedChange} />;
      case 'signup-policy':
        return (
          <SignupPolicySection
            id="settings-signup-policy"
            confirmation={confirmation}
            onToast={flashToast}
          />
        );
      case 'batch-concurrency':
        return <BatchConcurrencySection onToast={flashToast} onUnsavedChange={onUnsavedChange} />;
      case 'routewise':
        return <RoutewiseSettingsSection onUnsavedChange={onUnsavedChange} active={onScreen} />;
      case 'alert-snooze':
        return <AlertSnoozeSection onToast={flashToast} />;
      case 'alert-mutes':
        return <AlertMutesSection onToast={flashToast} />;
      case 'add-variable':
        return <AddVariableControl editor={editor} />;
      case 'backup':
        return <ConfigurationBackupSection editor={editor} />;
    }
  };

  /**
   * One section of a tab: at its top, or, with the `state` it has there, under
   * its Advanced. Configuration at the top hides itself when a filter leaves
   * nothing of it; everything else is wrapped, so it can be hidden and stay
   * mounted, and with it any change still unsaved in it.
   */
  const renderBlock = (
    tab: SettingsTabDefinition,
    block: SettingsBlock,
    state: AdvancedBlockState | null,
  ): ReactNode => {
    // While a filter lists every tab's sections, each says where it lives.
    const tag = filtering ? (state === null ? tab.label : `${tab.label} · Advanced`) : undefined;
    const key =
      block.kind === 'runtime' || block.kind === 'panel'
        ? `${blockKey(block)}:${restores}`
        : blockKey(block);
    let content: ReactNode;
    switch (block.kind) {
      case 'config':
        content = (
          <ConfigCategorySection
            key={key}
            editor={editor}
            categoryId={sectionOfBlock(block)}
            tag={tag}
            description={SECTION_DESCRIPTIONS[sectionOfBlock(block)]}
          />
        );
        break;
      case 'unnamed-categories':
        content = unnamedGroups(editor.groups).map((group) => (
          <ConfigCategorySection
            key={`config-${group.id}`}
            editor={editor}
            categoryId={group.id}
            tag={tag}
          />
        ));
        break;
      case 'runtime':
        content = runtimeSection(block.group, tag);
        break;
      case 'panel':
        content = panelSection(
          block.panel,
          filtering
            ? matchesFilter(block)
            : tab.key === currentTab && (state === null || state === 'shown'),
        );
        // A panel draws its own heading: where it lives is said above it.
        if (filtering && tag && matchesFilter(block)) {
          content = (
            <>
              <p className="mb-2">
                <span className="rounded bg-gray-100 px-1.5 py-0.5 text-[11px] font-medium text-gray-600">
                  {tag}
                </span>
              </p>
              {content}
            </>
          );
        }
        break;
    }
    if (state !== null) {
      return (
        <AdvancedBlock key={key} state={state} tabKey={tab.key} onFound={openAdvanced}>
          {content}
        </AdvancedBlock>
      );
    }
    if (block.kind === 'config' || block.kind === 'unnamed-categories') return content;
    // Not configuration: a filter hides a panel, and a runtime group with no
    // match, but both stay mounted, and with them any change still unsaved.
    return (
      <div key={key} hidden={filtering && !matchesFilter(block)}>
        {content}
      </div>
    );
  };

  /**
   * The bottom of a tab: its tuning and the sections seldom changed. While a
   * filter lists every tab, what matches here is listed with the rest.
   */
  const renderAdvanced = (tab: SettingsTabDefinition) => {
    if (!tab.advanced.some(hasContent)) return null;
    const open = advancedOpen.has(tab.key);
    const states = tab.advanced.map((block) => advancedState(tab, block));
    const anyShown = states.includes('shown');
    return (
      // No display class on an element that takes `hidden`: one would override it.
      <div key="advanced" data-advanced-of={tab.key} hidden={filtering && !anyShown}>
        {filtering ? null : (
          <div className="border-t border-gray-200 pt-6">
            <h2 className="text-[14px] font-semibold text-gray-900">
              <button
                type="button"
                aria-expanded={open}
                aria-controls={advancedId(tab.key)}
                onClick={() => toggleAdvanced(tab.key)}
                className="inline-flex min-h-8 items-center gap-2 rounded-md text-left hover:text-gray-700 focus:outline-none focus-visible:ring-2 focus-visible:ring-gray-400"
              >
                <span
                  aria-hidden
                  className={`inline-block text-[10px] text-gray-500 transition-transform ${open ? 'rotate-90' : ''}`}
                >
                  ▶
                </span>
                Advanced settings
              </button>
            </h2>
            <p className="mt-0.5 max-w-3xl text-[12px] leading-relaxed text-gray-500">
              {tab.advancedDescription}
              {/* Says why a section shows while Advanced is collapsed. */}
              {!open && anyShown
                ? ' A section with an unsaved change, an error or a missing value stays on screen.'
                : null}
            </p>
          </div>
        )}
        {/* Margins, not a flex gap: a concealed section still takes a (zero-height) box. */}
        <div
          id={advancedId(tab.key)}
          className={`space-y-8 [&>div:empty]:hidden ${!filtering && anyShown ? 'mt-6' : ''}`}
        >
          {tab.advanced.map((block, index) => renderBlock(tab, block, states[index]))}
        </div>
      </div>
    );
  };

  const matching = matchingSettingCount(editor) + matchingRuntime.length;
  // The sections with their own API a search finds by name, on every tab.
  const matchingPanels = filtering
    ? tabs.reduce(
        (total, tab) =>
          total +
          blocksOf(tab).filter((block) => block.kind === 'panel' && matchesFilter(block)).length,
        0,
      )
    : 0;
  const totalUnsaved =
    editor.groups.reduce((total, group) => total + editor.dirtyCount(group), 0) +
    Object.values(unsavedBySection).reduce((total, count) => total + count, 0);
  const missingCount = editor.config?.missing.length ?? 0;

  return (
    <div className="mt-6 space-y-4">
      <ConfigurationNotices editor={editor} />
      {runtimeError ? (
        <AdminNotice onDismiss={() => setRuntimeError(null)}>{runtimeError}</AdminNotice>
      ) : null}
      {editor.config ? <ConfigurationFilters editor={editor} /> : null}

      {/* One line that answers "is anything wrong, and did I leave a change
          unsaved anywhere?" without opening each tab to check. */}
      <div className="flex flex-wrap items-center gap-x-4 gap-y-1 rounded-lg border border-gray-200 px-3 py-2 text-[12px] text-gray-600">
        {editor.config ? (
          missingCount > 0 ? (
            <span>
              <strong className="font-medium text-red-700">
                {missingCount} required {missingCount === 1 ? 'setting' : 'settings'} missing
              </strong>
              {!editor.missingOnly ? (
                <button
                  type="button"
                  onClick={() => editor.setMissingOnly(true)}
                  className="ml-2 font-medium text-gray-900 underline underline-offset-2"
                >
                  Show only these
                </button>
              ) : null}
            </span>
          ) : (
            <span>All required settings are set</span>
          )
        ) : null}
        <span aria-live="polite">
          {totalUnsaved > 0
            ? `${totalUnsaved} unsaved ${totalUnsaved === 1 ? 'change' : 'changes'} across all tabs`
            : 'No unsaved changes'}
        </span>
      </div>

      {filtering &&
      !(
        editor.missingOnly &&
        (editor.config?.missing.length ?? 0) === 0 &&
        !editor.query.trim()
      ) ? (
        <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg bg-gray-50 px-3 py-2 text-[12px] text-gray-600">
          <span aria-live="polite">
            {matching === 1 ? '1 setting matches' : `${matching} settings match`}, from every tab
            {matchingPanels > 0
              ? `, and ${matchingPanels === 1 ? '1 section matches' : `${matchingPanels} sections match`} by name`
              : ''}
            . Other sections with their own controls are hidden until the filter is cleared.
          </span>
          <button type="button" onClick={clearFilters} className={BUTTON_GHOST}>
            Clear filters
          </button>
        </div>
      ) : null}

      {/* Feedback for the sections on every tab. The live region is
          always there (so a screen reader announces each message) and takes
          no height: a message floats at the top right of the sections,
          pinned to the top of the window while they scroll, without pushing
          them down, and lets clicks through to whatever is under it. */}
      <div className="pointer-events-none sticky top-4 z-20 h-0">
        <div role="status" className="flex justify-end">
          {toast && (
            <div
              key={toast}
              className="animate-admin-reveal max-w-md rounded-lg bg-gray-900 px-3 py-2 text-[12px] text-white shadow-lg"
            >
              {toast}
            </div>
          )}
        </div>
      </div>

      {filtering &&
      !(editor.missingOnly && (editor.config?.missing.length ?? 0) === 0 && !editor.query.trim()) &&
      editor.visibleGroups.length === 0 &&
      matchingRuntime.length === 0 &&
      matchingPanels === 0 ? (
        <AdminEmptyState
          title={
            editor.missingOnly && editor.config?.missing.length === 0 && !editor.query.trim()
              ? 'No required settings are missing.'
              : 'No settings match.'
          }
        />
      ) : null}

      {/* The tabs beside their panels on a wide screen, above them on a narrow
          one; while a filter lists every tab's sections, the panels alone. */}
      <div
        ref={contentRef}
        className={`scroll-mt-4 ${filtering ? '' : 'lg:grid lg:grid-cols-[12.5rem_minmax(0,1fr)] lg:gap-8'}`}
      >
        {filtering ? null : (
          <div className="mb-6 lg:sticky lg:top-4 lg:mb-0 lg:max-h-[calc(100vh-2rem)] lg:self-start lg:overflow-y-auto">
            <SettingsNav
              label="Settings sections"
              tabs={tabs.map((tab) => {
                const counts = tabCounts(tab);
                return {
                  key: tab.key,
                  label: tab.label,
                  group: tab.group ? GROUP_LABELS.get(tab.group) : undefined,
                  tabId: tabId(tab.key),
                  panelId: panelId(tab.key),
                  meta: counts.dirty || counts.missing ? <TabMeta {...counts} /> : undefined,
                  status: tabStatus(counts),
                };
              })}
              active={currentTab}
              onSelect={selectTab}
            />
          </div>
        )}

        {/* No display class on an element that takes `hidden`: one would override it. */}
        <div className="flex min-w-0 flex-col gap-8">
          {tabs.map((tab) => {
            const shown = filtering ? blocksOf(tab).some(matchesFilter) : tab.key === currentTab;
            return (
              <div
                key={tab.key}
                id={panelId(tab.key)}
                data-settings-tab={tab.key}
                role={filtering ? undefined : 'tabpanel'}
                aria-labelledby={filtering ? undefined : tabId(tab.key)}
                hidden={!shown}
              >
                {/* While a filter lists every tab's sections, each is tagged instead. */}
                {filtering ? null : (
                  <div className="mb-6">
                    <p className="text-[16px] font-semibold tracking-tight text-gray-900">
                      {tab.label}
                    </p>
                    <p className="mt-1 max-w-3xl text-[12px] leading-relaxed text-gray-500">
                      {tab.description}
                    </p>
                  </div>
                )}
                {/* A section with nothing to show leaves an empty wrapper: no gap for it. */}
                <div className="flex flex-col gap-8 [&>div:empty]:hidden">
                  {tab.blocks.map((block) => renderBlock(tab, block, null))}
                  {renderAdvanced(tab)}
                </div>
              </div>
            );
          })}
        </div>
      </div>

      {confirmation.dialog}
      {editor.backupConfirmation.dialog}
    </div>
  );
}
