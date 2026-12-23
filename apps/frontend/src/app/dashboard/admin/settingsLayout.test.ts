import { describe, expect, it } from 'vitest';

import { sectionOf } from '@/components/features/configuration/configDrafts';

import {
  ADVANCED_SETTINGS,
  DEFAULT_SETTINGS_TAB,
  SETTINGS_GROUPS,
  SETTINGS_SECTIONS,
  SETTINGS_TABS,
  TOPIC_SECTIONS,
  advancedSectionId,
  blocksOf,
  isNamedCategory,
  partSectionId,
  runtimeGroupOf,
  sectionOfBlock,
  tabOfSection,
  type SettingsTabDefinition,
} from './settingsLayout';

function tab(key: string): SettingsTabDefinition {
  const found = SETTINGS_TABS.find((candidate) => candidate.key === key);
  if (!found) throw new Error(`no tab ${key}`);
  return found;
}

/** Where a setting is edited: its category's section, or the part that takes it. */
const sectionOfKey = (key: string, category: string) =>
  sectionOf({ key, category }, SETTINGS_SECTIONS);

describe('settingsLayout', () => {
  it('leads with an Overview, then one tab per topic under four headings', () => {
    expect(SETTINGS_TABS.map((candidate) => [candidate.key, candidate.label])).toEqual([
      ['overview', 'Overview'],
      ['signup', 'Sign-up'],
      ['security', 'Sign-in & security'],
      ['limits', 'Usage limits'],
      ['providers', 'Providers'],
      ['routing', 'Routing'],
      ['batches', 'Batches'],
      ['alerts', 'Alerts'],
      ['logging', 'Logging & privacy'],
      ['analytics', 'Analytics'],
      ['general', 'General'],
      ['email', 'Email'],
      ['network', 'Network'],
      ['integrations', 'Integrations'],
      ['backup', 'Backup & restore'],
      ['other', 'Other'],
    ]);
    expect(DEFAULT_SETTINGS_TAB).toBe('overview');
    expect(SETTINGS_GROUPS.map((group) => group.label)).toEqual([
      'Access',
      'Inference',
      'Monitoring',
      'Deployment',
    ]);
    // Only the Overview has no heading, and each heading's tabs are listed
    // together, so the navigation names each heading once.
    expect(SETTINGS_TABS.filter((candidate) => !candidate.group).map((t) => t.key)).toEqual([
      'overview',
    ]);
    const order = SETTINGS_TABS.flatMap((candidate) => (candidate.group ? [candidate.group] : []));
    expect(order.filter((group, index) => group !== order[index - 1])).toEqual(
      SETTINGS_GROUPS.map((group) => group.key),
    );
    for (const candidate of SETTINGS_TABS) {
      expect(candidate.description, candidate.key).not.toBe('');
      // A tab says what its Advanced holds exactly when it has one.
      expect(candidate.advancedDescription === '', candidate.key).toBe(
        candidate.advanced.length === 0,
      );
    }
  });

  it('places every configuration section once, and every part its layout makes', () => {
    const placed = SETTINGS_TABS.flatMap((candidate) =>
      blocksOf(candidate).flatMap((block) =>
        block.kind === 'config' ? [sectionOfBlock(block)] : [],
      ),
    );
    expect(new Set(placed).size).toBe(placed.length);
    // Each part is placed, and so is the rest of its category, where a setting
    // a later backend adds to it is listed.
    for (const section of SETTINGS_SECTIONS) {
      expect(placed, section.id).toContain(section.id);
      expect(placed, section.id).toContain(section.category);
    }
    // A category's tuning sits under the Advanced of a tab.
    for (const category of Object.keys(ADVANCED_SETTINGS)) {
      const owner = tab(tabOfSection(advancedSectionId(category), category));
      expect(owner.advanced, category).toContainEqual({
        kind: 'config',
        category,
        part: 'advanced',
      });
    }
  });

  it('names each setting once, by its variable, in sections with ids no category has', () => {
    const keys = [
      ...Object.values(ADVANCED_SETTINGS).flat(),
      ...TOPIC_SECTIONS.flatMap((section) => section.keys),
    ];
    expect(new Set(keys).size).toBe(keys.length);
    for (const key of keys) expect(key).toMatch(/^[A-Z][A-Z0-9_]*$/);

    const ids = SETTINGS_SECTIONS.map((section) => section.id);
    expect(new Set(ids).size).toBe(ids.length);
    expect(ids).toEqual([
      ...Object.keys(ADVANCED_SETTINGS).map((category) => advancedSectionId(category)),
      ...TOPIC_SECTIONS.map((section) => partSectionId(section.category, section.part)),
    ]);
    for (const section of SETTINGS_SECTIONS) expect(section.id).not.toBe(section.category);
    // A category's tuning is named after it; a part of one after its topic.
    expect(SETTINGS_SECTIONS.find((s) => s.id === 'routing:advanced')?.label('Routing')).toBe(
      'Routing (advanced)',
    );
    const policy = SETTINGS_SECTIONS.find((s) => s.id === 'application:routing-policy');
    expect(policy?.label('Application')).toBe('Routing policy');
    expect(policy?.description).toMatch(/routing policy/);
  });

  it('shows at the top whatever it does not name', () => {
    // A setting a later backend adds to a split category, a provider key or a
    // single sign-on secret found in a document.
    expect(sectionOfKey('ROUTING_ADDED_LATER', 'routing')).toBe('routing');
    expect(sectionOfKey('ZAI_API_KEY', 'providers')).toBe('providers');
    expect(sectionOfKey('GOOGLE_SSO_SECRET', 'security')).toBe('security');
    // A category no tab names, and a runtime setting no group takes, on Other.
    expect(isNamedCategory('added-later')).toBe(false);
    expect(tabOfSection('added-later')).toBe('other');
    expect(runtimeGroupOf('added_later')).toBe('other');
    expect(blocksOf(tab('other'))).toContainEqual({ kind: 'runtime', group: 'other' });
  });
});
