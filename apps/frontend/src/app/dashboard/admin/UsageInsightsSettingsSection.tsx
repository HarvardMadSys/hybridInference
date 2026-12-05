'use client';

import { useCallback, useEffect, useId, useRef, useState } from 'react';

import { EditBar } from '@/components/features/admin/confirm/EditBar';
import { useConfirmAction } from '@/components/features/admin/confirm/useConfirmAction';
import { withoutSecret } from '@/components/features/admin/confirm/withoutSecret';
import {
  UsageInsightsAgent,
  UsageInsightsAgentTestResult,
  UsageInsightsEngine,
  UsageInsightsSettings,
  getUsageInsightsAgents,
  getUsageInsightsSettings,
  testUsageInsightsAgents,
  updateUsageInsightsSettings,
} from '@/lib/api/admin';
import { getErrorMessage } from '@/lib/utils/errors';
import {
  AdminLoading,
  AdminNotice,
  AdminSection,
} from '@/components/features/admin/AdminPrimitives';
import {
  BUTTON_SECONDARY,
  FORM_LABEL,
  PANEL,
  TEXT_FIELD,
} from '@/components/features/admin/adminStyles';

import { useReportUnsaved } from './useReportUnsaved';

interface UsageInsightsSettingsSectionProps {
  onToast: (msg: string) => void;
  /** Called with the number of unsaved changes whenever it changes. */
  onUnsavedChange?: (count: number) => void;
}

/**
 * Configures what runs every Usage Insights analysis (the on-demand report,
 * the daily user portraits and their month summaries): this gateway's API,
 * with one of its own keys (stored server-side, never returned in full) and a
 * model, or an agent CLI signed in on the host, reached through the
 * deployment's agent bridge. Everything is edited in place and saved together.
 * The agents the bridge detects are listed with their state and can be tested
 * with a one-word prompt. The Analyze action lives on each user's detail
 * panel; this section only manages the engine.
 */
export function UsageInsightsSettingsSection({
  onToast,
  onUnsavedChange,
}: UsageInsightsSettingsSectionProps) {
  const [settings, setSettings] = useState<UsageInsightsSettings | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [saveError, setSaveError] = useState<string | null>(null);
  const confirmation = useConfirmAction();
  const busy = confirmation.busy;
  const baseId = useId();

  // The key field is never filled in: empty means "leave the stored key unchanged".
  const [apiKey, setApiKey] = useState('');
  const [model, setModel] = useState('');
  const [engine, setEngine] = useState<UsageInsightsEngine>('gateway');
  const [agent, setAgent] = useState('');
  // '' is the agent's default model.
  const [agentModel, setAgentModel] = useState('');
  const [agents, setAgents] = useState<UsageInsightsAgent[] | null>(null);
  const [agentsError, setAgentsError] = useState<string | null>(null);
  const [detecting, setDetecting] = useState(false);
  const [testing, setTesting] = useState(false);
  const [tests, setTests] = useState<Record<string, UsageInsightsAgentTestResult>>({});

  // A reload in flight when this section goes away — a tab switch, or a test
  // environment tearing down — would otherwise land its setState on an
  // unmounted tree and throw where nothing can catch it.
  const mounted = useRef(true);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const s = await getUsageInsightsSettings();
      if (!mounted.current) return;
      setSettings(s);
      setModel(s.model);
      setEngine(s.engine ?? 'gateway');
      setAgent(s.agent ?? '');
      setAgentModel(s.agent_model ?? '');
    } catch (e) {
      if (!mounted.current) return;
      setError(getErrorMessage(e));
    } finally {
      if (mounted.current) setLoading(false);
    }
  }, []);

  useEffect(() => {
    mounted.current = true;
    load();
    return () => {
      mounted.current = false;
    };
  }, [load]);

  const agentsConfigured = !!settings?.agents_configured;
  const detect = useCallback(async (refresh: boolean) => {
    setDetecting(true);
    setAgentsError(null);
    try {
      const listing = await getUsageInsightsAgents(refresh);
      if (mounted.current) setAgents(listing.agents);
    } catch (e) {
      if (mounted.current) setAgentsError(getErrorMessage(e));
    } finally {
      if (mounted.current) setDetecting(false);
    }
  }, []);

  useEffect(() => {
    if (agentsConfigured) void detect(false);
  }, [agentsConfigured, detect]);

  const runTests = async () => {
    setTesting(true);
    setAgentsError(null);
    try {
      const results = await testUsageInsightsAgents();
      if (!mounted.current) return;
      setTests(Object.fromEntries(results.map((r) => [r.agent, r])));
      // A test re-detects too: show the agents as the bridge sees them now.
      void detect(false);
    } catch (e) {
      if (mounted.current) setAgentsError(getErrorMessage(e));
    } finally {
      if (mounted.current) setTesting(false);
    }
  };

  const trimmedModel = model.trim();
  const modelChanged = settings !== null && trimmedModel !== settings.model;
  const keyTyped = apiKey.trim() !== '';
  const savedEngine = settings?.engine ?? 'gateway';
  const engineChanged = settings !== null && engine !== savedEngine;
  const agentChanged = settings !== null && agent !== (settings.agent ?? '');
  const agentModelChanged = settings !== null && agentModel !== (settings.agent_model ?? '');

  // An emptied model is unsaved too: it keeps the bar up, with Save held back.
  const unsaved =
    Number(modelChanged) +
    Number(keyTyped) +
    Number(engineChanged) +
    Number(agentChanged) +
    Number(agentModelChanged);
  useReportUnsaved(unsaved, onUnsavedChange);
  const blocked =
    unsaved === 0
      ? null
      : !trimmedModel
        ? 'Model name cannot be empty.'
        : engine === 'agent' && !agent
          ? 'Choose the agent to run Usage Insights with.'
          : null;
  // Clear key shares the write flow, but runs only with nothing unsaved.
  const saving = busy && unsaved > 0;

  const cancel = () => {
    if (busy) return;
    setApiKey('');
    setModel(settings?.model ?? '');
    setEngine(settings?.engine ?? 'gateway');
    setAgent(settings?.agent ?? '');
    setAgentModel(settings?.agent_model ?? '');
    setSaveError(null);
  };

  const onSave = async () => {
    if (blocked || unsaved === 0) return;
    const patch: {
      api_key?: string;
      model?: string;
      engine?: UsageInsightsEngine;
      agent?: string;
      agent_model?: string;
    } = {};
    if (keyTyped) patch.api_key = apiKey.trim();
    if (modelChanged) patch.model = trimmedModel;
    if (engineChanged) patch.engine = engine;
    if (agentChanged) patch.agent = agent;
    if (agentModelChanged) patch.agent_model = agentModel;
    setSaveError(null);
    const failure = await confirmation.perform({
      run: async () => {
        // The key is write-only: a refusal that echoes it back shows it masked.
        const updated = await updateUsageInsightsSettings(patch).catch((err: unknown) => {
          throw new Error(withoutSecret(getErrorMessage(err), patch.api_key ?? ''));
        });
        if (!mounted.current) return;
        setSettings(updated);
        setModel(updated.model);
        setEngine(updated.engine ?? 'gateway');
        setAgent(updated.agent ?? '');
        setAgentModel(updated.agent_model ?? '');
        setApiKey('');
        onToast('Usage Insights provider saved');
      },
    });
    if (mounted.current) setSaveError(failure);
  };

  const onClearKey = () => {
    confirmation.request({
      title: 'Clear the Usage Insights API key?',
      confirmLabel: 'Clear key',
      busyLabel: 'Clearing…',
      tone: 'danger',
      body: (
        <p>
          The stored key is removed, and Usage Insights analysis stops working until a new key is
          saved.
        </p>
      ),
      run: async () => {
        const updated = await updateUsageInsightsSettings({ api_key: '' });
        setSettings(updated);
        setApiKey('');
        onToast('API key cleared');
      },
    });
  };

  const configured = !!settings?.configured;
  const chosen = agents?.find((a) => a.id === agent) ?? null;
  const agentLabel = (a: UsageInsightsAgent) => a.label || a.id;

  return (
    <AdminSection
      title="Usage Insights"
      description={
        <>
          What runs the LLM-powered Usage Insights: the analysis, the daily user portraits and their
          month summaries. Either this gateway&apos;s API, with one of its own keys (stored
          server-side and never shown again), or an agent CLI signed in on this host, which then
          reads the sampled prompts under that account. Run the analysis from a user&apos;s detail
          panel using the &ldquo;Analyze usage&rdquo; button.
        </>
      }
    >
      {error && (
        <div className="mb-3">
          <AdminNotice onDismiss={() => setError(null)}>{error}</AdminNotice>
        </div>
      )}

      {loading ? (
        <AdminLoading size="sm" />
      ) : settings ? (
        <div className={`${PANEL} max-w-3xl space-y-4 p-4`}>
          <fieldset className="space-y-1.5">
            <legend className={FORM_LABEL}>Runs on</legend>
            <div className="flex flex-wrap gap-4 text-[13px] text-gray-900">
              <label className="inline-flex items-center gap-2">
                <input
                  type="radio"
                  name={`${baseId}-engine`}
                  checked={engine === 'gateway'}
                  disabled={busy}
                  onChange={() => setEngine('gateway')}
                />
                This gateway&apos;s API
              </label>
              <label className="inline-flex items-center gap-2">
                <input
                  type="radio"
                  name={`${baseId}-engine`}
                  checked={engine === 'agent'}
                  disabled={busy || (!agentsConfigured && engine !== 'agent')}
                  onChange={() => setEngine('agent')}
                />
                External agent on this host
              </label>
            </div>
            {!agentsConfigured && (
              <p className="text-[11px] text-gray-500">
                No agent bridge found. Once the host&apos;s agent bridge runs, it leaves its address
                and token in <code>var/data/agent-bridge/</code>, and the agents it finds appear
                here.
              </p>
            )}
            <p className="text-[12px] text-gray-600">
              In use:{' '}
              <span className="font-mono text-gray-900">
                {settings.effective || settings.model}
              </span>
            </p>
            {settings.problem && savedEngine === 'agent' && (
              <p className="text-[12px] text-amber-700">{settings.problem}</p>
            )}
          </fieldset>

          {engine === 'gateway' ? (
            <>
              <div className="flex flex-wrap items-center gap-2">
                <span
                  className={`inline-block h-2.5 w-2.5 rounded-full ${
                    configured ? 'bg-emerald-500' : 'bg-gray-300'
                  }`}
                />
                <span className="text-[13px] text-gray-900">
                  {configured ? (
                    <>
                      Key configured{' '}
                      <span className="font-mono text-gray-500">{settings?.api_key_hint}</span>
                    </>
                  ) : (
                    'No API key configured'
                  )}
                </span>
                {configured ? (
                  // Its own confirmed action, not part of the save; it would drop a typed key.
                  <button
                    type="button"
                    disabled={busy || unsaved > 0}
                    title={unsaved > 0 ? 'Save or discard the changes first' : undefined}
                    onClick={onClearKey}
                    className={`ml-auto ${BUTTON_SECONDARY}`}
                  >
                    Clear key
                  </button>
                ) : null}
              </div>
              <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                <div className="sm:col-span-2">
                  <label htmlFor={`${baseId}-key`} className={FORM_LABEL}>
                    Gateway API key
                  </label>
                  <input
                    id={`${baseId}-key`}
                    type="password"
                    value={apiKey}
                    disabled={busy}
                    onChange={(e) => setApiKey(e.target.value)}
                    placeholder={
                      configured ? 'Enter a new key to replace the stored one' : 'sk-...'
                    }
                    autoComplete="new-password"
                    className={TEXT_FIELD}
                  />
                </div>
                <div>
                  <label htmlFor={`${baseId}-model`} className={FORM_LABEL}>
                    Model
                  </label>
                  <input
                    id={`${baseId}-model`}
                    type="text"
                    value={model}
                    disabled={busy}
                    onChange={(e) => setModel(e.target.value)}
                    placeholder="glm-5.1"
                    className={TEXT_FIELD}
                  />
                </div>
              </div>
            </>
          ) : (
            <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
              <div>
                <label htmlFor={`${baseId}-agent`} className={FORM_LABEL}>
                  Agent
                </label>
                <select
                  id={`${baseId}-agent`}
                  value={agent}
                  disabled={busy}
                  onChange={(e) => {
                    setAgent(e.target.value);
                    setAgentModel('');
                  }}
                  className={TEXT_FIELD}
                >
                  <option value="">Choose an agent…</option>
                  {(agents ?? []).map((a) => (
                    <option key={a.id} value={a.id} disabled={!a.installed}>
                      {agentLabel(a)}
                      {!a.installed ? ' — not installed' : !a.signed_in ? ' — not signed in' : ''}
                    </option>
                  ))}
                  {agent && !agents?.some((a) => a.id === agent) && (
                    <option value={agent}>{agent}</option>
                  )}
                </select>
              </div>
              <div>
                <label htmlFor={`${baseId}-agent-model`} className={FORM_LABEL}>
                  Agent model
                </label>
                <select
                  id={`${baseId}-agent-model`}
                  value={agentModel}
                  disabled={busy || !agent}
                  onChange={(e) => setAgentModel(e.target.value)}
                  className={TEXT_FIELD}
                >
                  <option value="">
                    {chosen?.default_model ? `Default (${chosen.default_model})` : 'Default'}
                  </option>
                  {(chosen?.models ?? []).map((m) => (
                    <option key={m} value={m}>
                      {m}
                    </option>
                  ))}
                  {agentModel && !chosen?.models.includes(agentModel) && (
                    <option value={agentModel}>{agentModel}</option>
                  )}
                </select>
              </div>
            </div>
          )}
          <EditBar
            target="Usage Insights"
            changeCount={unsaved}
            onCancel={cancel}
            onSave={() => void onSave()}
            busy={saving}
            error={saveError}
            blocked={blocked}
            inPlace
          />

          {agentsConfigured && (
            <div className="space-y-2 border-t border-gray-100 pt-3">
              <div className="flex flex-wrap items-center gap-2">
                <span className="text-[12px] font-medium text-gray-700">Agents on this host</span>
                <button
                  type="button"
                  onClick={() => void detect(true)}
                  disabled={detecting || testing}
                  className={`ml-auto ${BUTTON_SECONDARY}`}
                >
                  {detecting ? 'Detecting…' : 'Re-detect'}
                </button>
                <button
                  type="button"
                  onClick={() => void runTests()}
                  disabled={testing || detecting || !agents?.length}
                  className={BUTTON_SECONDARY}
                >
                  {testing ? 'Testing…' : 'Test all agents'}
                </button>
              </div>
              {agentsError && <p className="text-[12px] text-red-600">{agentsError}</p>}
              {agents === null && !agentsError && <AdminLoading size="sm" />}
              {agents && agents.length === 0 && (
                <p className="text-[12px] text-gray-500">The agent bridge detects no agents.</p>
              )}
              {agents && agents.length > 0 && (
                <ul
                  aria-label="Agents on this host"
                  className="divide-y divide-gray-100 rounded-md border border-gray-100"
                >
                  {agents.map((a) => {
                    const t = tests[a.id];
                    return (
                      <li
                        key={a.id}
                        className="flex flex-wrap items-center gap-x-2 gap-y-1 px-3 py-2 text-[12px]"
                      >
                        <span className="font-medium text-gray-900">{agentLabel(a)}</span>
                        {a.version && <span className="text-gray-500">{a.version}</span>}
                        <span
                          className={`rounded-full px-2 py-0.5 text-[11px] font-medium ${
                            a.installed && a.signed_in
                              ? 'bg-emerald-50 text-emerald-700'
                              : 'bg-gray-100 text-gray-500'
                          }`}
                        >
                          {!a.installed
                            ? 'Not installed'
                            : a.signed_in
                              ? 'Signed in'
                              : 'Not signed in'}
                        </span>
                        {t ? (
                          t.ok ? (
                            <span className="text-emerald-700">
                              ✓ {t.model ?? a.id} answered in{' '}
                              {((t.latency_ms ?? 0) / 1000).toFixed(1)} s
                            </span>
                          ) : (
                            <span className="text-red-600">✗ {t.error}</span>
                          )
                        ) : (
                          !a.signed_in &&
                          a.detail && <span className="text-gray-500">{a.detail}</span>
                        )}
                      </li>
                    );
                  })}
                </ul>
              )}
            </div>
          )}
        </div>
      ) : null}
      {confirmation.dialog}
    </AdminSection>
  );
}
