// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';

vi.mock('@/lib/api/admin', () => ({
  getUsageInsightsSettings: vi.fn(),
  updateUsageInsightsSettings: vi.fn(),
  getUsageInsightsAgents: vi.fn(),
  testUsageInsightsAgents: vi.fn(),
}));

import {
  getUsageInsightsAgents,
  getUsageInsightsSettings,
  testUsageInsightsAgents,
  updateUsageInsightsSettings,
  type UsageInsightsSettings,
} from '@/lib/api/admin';

import { UsageInsightsSettingsSection } from './UsageInsightsSettingsSection';

const GATEWAY: UsageInsightsSettings = {
  configured: true,
  api_key_hint: 'sk-…abcd',
  model: 'glm-5.1',
  engine: 'gateway',
  agent: null,
  agent_model: null,
  agents_configured: true,
  effective: 'glm-5.1',
  problem: null,
};

const AGENTS = {
  configured: true,
  checked_at: '2026-12-04T03:00:00Z',
  agents: [
    {
      id: 'claude',
      label: 'Claude (claude-p)',
      installed: true,
      signed_in: true,
      version: '2.1.336 (Claude Code)',
      models: ['claude-sonnet-5-5', 'claude-haiku-5-5'],
      default_model: 'claude-sonnet-5-5',
      detail: null,
    },
    {
      id: 'agy',
      label: 'Antigravity (agy)',
      installed: true,
      signed_in: true,
      version: null,
      models: ['gemini-4-hydrogen-high', 'gemini-4-neon-low'],
      default_model: 'gemini-4-hydrogen-high',
      detail: null,
    },
    {
      id: 'grok',
      label: 'Grok',
      installed: true,
      signed_in: false,
      version: '1.0.92',
      models: ['grok-4.7'],
      default_model: 'grok-4.7',
      detail: 'You are not authenticated.',
    },
  ],
};

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

async function renderSection(settings: UsageInsightsSettings = GATEWAY) {
  vi.mocked(getUsageInsightsSettings).mockResolvedValue(settings);
  vi.mocked(getUsageInsightsAgents).mockResolvedValue(AGENTS);
  render(<UsageInsightsSettingsSection onToast={vi.fn()} />);
  await screen.findByRole('radio', { name: "This gateway's API" });
}

it('without an agent bridge, only this gateway can run Usage Insights', async () => {
  await renderSection({ ...GATEWAY, agents_configured: false });
  expect(screen.getByRole('radio', { name: "This gateway's API" })).toBeChecked();
  expect(screen.getByRole('radio', { name: 'External agent on this host' })).toBeDisabled();
  expect(screen.getByText(/No agent bridge/)).toBeInTheDocument();
  expect(screen.queryByRole('list', { name: 'Agents on this host' })).not.toBeInTheDocument();
  expect(getUsageInsightsAgents).not.toHaveBeenCalled();
});

it('lists the agents the host has, and whether each is signed in', async () => {
  await renderSection();
  const list = await screen.findByRole('list', { name: 'Agents on this host' });
  const items = within(list).getAllByRole('listitem');
  expect(items).toHaveLength(3);
  expect(items[0]).toHaveTextContent('Claude (claude-p)');
  expect(items[0]).toHaveTextContent('Signed in');
  expect(items[2]).toHaveTextContent('Not signed in');
  expect(items[2]).toHaveTextContent('You are not authenticated.');
  expect(screen.getByText('glm-5.1', { selector: 'span.font-mono' })).toBeInTheDocument();
});

it('switches Usage Insights to an agent and its model', async () => {
  vi.mocked(updateUsageInsightsSettings).mockResolvedValue({
    ...GATEWAY,
    engine: 'agent',
    agent: 'agy',
    agent_model: 'gemini-4-neon-low',
    effective: 'agy:gemini-4-neon-low',
  });
  await renderSection();
  await screen.findByRole('list', { name: 'Agents on this host' });
  fireEvent.click(screen.getByRole('radio', { name: 'External agent on this host' }));
  // The gateway key and model stay saved, out of the way.
  expect(screen.queryByLabelText('Gateway API key')).not.toBeInTheDocument();
  expect(screen.getByText('Choose the agent to run Usage Insights with.')).toBeInTheDocument();

  const agent = screen.getByLabelText('Agent');
  expect(within(agent).getByRole('option', { name: /Grok — not signed in/ })).toBeInTheDocument();
  fireEvent.change(agent, { target: { value: 'agy' } });
  const model = screen.getByLabelText('Agent model');
  expect(
    within(model).getByRole('option', { name: 'Default (gemini-4-hydrogen-high)' }),
  ).toBeInTheDocument();
  fireEvent.change(model, { target: { value: 'gemini-4-neon-low' } });
  expect(screen.getByText('3 unsaved changes')).toBeVisible();

  fireEvent.click(screen.getByRole('button', { name: 'Save changes to Usage Insights' }));
  await waitFor(() =>
    expect(updateUsageInsightsSettings).toHaveBeenCalledWith({
      engine: 'agent',
      agent: 'agy',
      agent_model: 'gemini-4-neon-low',
    }),
  );
  expect(
    await screen.findByText('agy:gemini-4-neon-low', { selector: 'span.font-mono' }),
  ).toBeInTheDocument();
});

it('says why a saved agent cannot run', async () => {
  await renderSection({
    ...GATEWAY,
    engine: 'agent',
    agent: 'claude',
    effective: 'claude',
    agents_configured: false,
    problem:
      'Usage Insights is set to run through an external agent, but this deployment has no agent bridge.',
  });
  expect(screen.getByText(/but this deployment has no agent bridge/)).toBeInTheDocument();
  // Still selected, so it can be switched back.
  expect(screen.getByRole('radio', { name: 'External agent on this host' })).toBeChecked();
});

it('tests every detected agent and shows each answer', async () => {
  vi.mocked(testUsageInsightsAgents).mockResolvedValue([
    {
      agent: 'claude',
      model: 'claude-sonnet-5-5',
      ok: true,
      latency_ms: 8400,
      reply: 'OK',
      error: null,
    },
    {
      agent: 'agy',
      model: 'gemini-4-hydrogen-high',
      ok: false,
      latency_ms: 2000,
      reply: null,
      error: 'Agent agy: out of quota',
    },
    {
      agent: 'grok',
      model: 'grok-4.7',
      ok: false,
      latency_ms: null,
      reply: null,
      error: 'You are not authenticated.',
    },
  ]);
  await renderSection();
  await screen.findByRole('list', { name: 'Agents on this host' });
  fireEvent.click(screen.getByRole('button', { name: 'Test all agents' }));
  expect(await screen.findByText('✓ claude-sonnet-5-5 answered in 8.4 s')).toBeInTheDocument();
  expect(screen.getByText('✗ Agent agy: out of quota')).toBeInTheDocument();
  expect(screen.getByText('✗ You are not authenticated.')).toBeInTheDocument();
  expect(testUsageInsightsAgents).toHaveBeenCalledWith();
});

it('re-detects the agents on request', async () => {
  await renderSection();
  await screen.findByRole('list', { name: 'Agents on this host' });
  expect(getUsageInsightsAgents).toHaveBeenLastCalledWith(false);
  fireEvent.click(screen.getByRole('button', { name: 'Re-detect' }));
  await waitFor(() => expect(getUsageInsightsAgents).toHaveBeenLastCalledWith(true));
});
