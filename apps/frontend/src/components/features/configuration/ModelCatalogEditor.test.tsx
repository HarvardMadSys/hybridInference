import '@testing-library/jest-dom/vitest';
import { useState } from 'react';
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';

import type { ConfigEntry } from '@/lib/api/config';
import { chooseValue, openOptions } from '@/test-utils/select';

import { ConfigEntryField } from './ConfigEntryField';
import { buildPatch, type ConfigDraft } from './configDrafts';

const CATALOG = {
  models: [
    {
      id: 'chat-a',
      name: 'Chat A',
      provider: 'vllm',
      context_length: 32768,
      supports_tools: true,
      pricing: { input: '0.5' },
      route: [
        { kind: 'vllm', base_url: '${A_URL}', weight: 3, null_cache_details_means_miss: true },
        { kind: 'openrouter', base_url: 'https://openrouter.ai/api/v1', weight: 1 },
      ],
    },
    { id: 'embed-b', provider: 'openai_compat', base_url: '${B_URL}', model_type: 'embedding' },
  ],
};

function catalogEntry(value: unknown = CATALOG): ConfigEntry {
  return {
    key: 'MODEL_CATALOG',
    category: 'models',
    description: 'Model catalog as JSON.',
    type: 'text',
    secret: false,
    required: false,
    missing: false,
    is_set: true,
    value: typeof value === 'string' ? value : JSON.stringify(value),
    default: null,
    source: 'database',
    restart_required: true,
    pending_restart: false,
    environment_ignored: false,
    immutable: false,
    setup: true,
    one_time: true,
    custom: false,
    invalid: null,
    used_by: [],
    updated_at: null,
    updated_by: null,
    document: true,
    locked: false,
    choices: [],
    case_sensitive: false,
    applies_when: null,
    origin: 'static',
    security_relevant: false,
    group: null,
    apply_mode: 'restart',
  };
}

let latest: ConfigDraft | undefined;

function Harness({
  entry,
  serverError,
  defaultRouter,
  linkToRoutes,
}: {
  entry: ConfigEntry;
  serverError?: string;
  defaultRouter?: string;
  linkToRoutes?: boolean;
}) {
  const [draft, setDraft] = useState<ConfigDraft | undefined>();
  latest = draft;
  return (
    <>
      <ConfigEntryField
        entry={entry}
        draft={draft}
        onChange={(_key, next) => setDraft(next)}
        onReset={() => {}}
        serverError={serverError}
        defaultRouter={defaultRouter}
        linkToRoutes={linkToRoutes}
      />
      <button type="button" onClick={() => setDraft(undefined)}>
        Discard
      </button>
    </>
  );
}

function renderCatalog(
  entry = catalogEntry(),
  serverError?: string,
  defaultRouter?: string,
  linkToRoutes?: boolean,
) {
  latest = undefined;
  return render(
    <Harness
      entry={entry}
      serverError={serverError}
      defaultRouter={defaultRouter}
      linkToRoutes={linkToRoutes}
    />,
  );
}

const card = (id: string) => {
  const element = document.querySelector(`[data-model-card="${id}"]`);
  if (!element) throw new Error(`no card for ${id}`);
  return within(element as HTMLElement);
};
const draftDocument = () => JSON.parse(String(latest && latest.kind === 'value' && latest.value));
const type = (scope: ReturnType<typeof card>, label: string, value: string) =>
  fireEvent.change(scope.getByLabelText(label), { target: { value } });
/** The first route's weight: a number field every route row has. */
const firstWeight = (scope: ReturnType<typeof card>) => scope.getAllByLabelText('Weight')[0];

function enableNimbus(scope: ReturnType<typeof card>) {
  fireEvent.change(scope.getAllByLabelText('Adapter kind')[0], { target: { value: 'sglang' } });
  chooseValue(scope.getAllByLabelText('Deployment')[0], 'self_hosted');
  chooseValue(scope.getAllByLabelText('Admission')[0], 'nimbus');
}

afterEach(() => cleanup());

describe('the model catalog editor', () => {
  it('shows each model as a card with a summary, open when there are only a few', () => {
    renderCatalog();

    expect(screen.getByRole('button', { name: 'Models' })).toHaveAttribute('aria-pressed', 'true');
    const a = card('chat-a');
    expect(a.getByText('2 routes')).toBeInTheDocument();
    expect(a.getByLabelText(/Model id/)).toHaveValue('chat-a');
    expect(a.getByText('75% of traffic')).toBeInTheDocument();
    // A route key the rows do not edit is kept, and said to be.
    expect(a.getByText('null_cache_details_means_miss')).toBeInTheDocument();
    // A shorthand model shows its one endpoint.
    const b = card('embed-b');
    expect(b.getByText('1 endpoint')).toBeInTheDocument();
    expect(b.getByLabelText('Base URL')).toHaveValue('${B_URL}');
  });

  it('writes edits into the catalog and keeps every key it does not show', () => {
    renderCatalog();
    const a = card('chat-a');

    type(a, 'Reasoning efforts', 'low, high');
    fireEvent.click(a.getByLabelText('Supports structured output (JSON schema)'));
    type(a, 'Aliases', 'a, alpha');
    const doc = draftDocument();
    expect(doc.models[0]).toMatchObject({
      reasoning_efforts: ['low', 'high'],
      supports_structured_output: true,
      aliases: ['a', 'alpha'],
      context_length: 32768,
      supports_tools: true,
      pricing: { input: '0.5' },
    });
    expect(doc.models[0].route[0].null_cache_details_means_miss).toBe(true);
    expect(doc.models[1]).toEqual(CATALOG.models[1]);
    expect(buildPatch([catalogEntry()], { MODEL_CATALOG: latest! }).errors).toEqual({});
  });

  it('holds the save back for a number that is not one, and says why', () => {
    renderCatalog();
    const a = card('chat-a');

    fireEvent.change(firstWeight(a), { target: { value: '3x' } });
    expect(a.getByText('Enter a number.')).toBeInTheDocument();
    expect(latest).toMatchObject({
      kind: 'value',
      error: expect.stringContaining('Route 1 weight'),
    });
    fireEvent.change(firstWeight(a), { target: { value: '3' } });
    // Back where it started: no edit at all.
    expect(latest).toBeUndefined();
  });

  it('lets a corrected number be saved', () => {
    renderCatalog();
    const a = card('chat-a');

    fireEvent.change(firstWeight(a), { target: { value: '3x' } });
    fireEvent.change(firstWeight(a), { target: { value: '5' } });
    expect(draftDocument().models[0].route[0].weight).toBe(5);
    expect(buildPatch([catalogEntry()], { MODEL_CATALOG: latest! }).errors).toEqual({});
  });

  it('adds, duplicates and removes models, refusing a missing or repeated id', () => {
    renderCatalog();

    fireEvent.click(screen.getByRole('button', { name: '+ Add model' }));
    expect(draftDocument().models.map((m: { id: string }) => m.id)).toEqual([
      'chat-a',
      'embed-b',
      'new-model',
    ]);
    const added = card('new-model');
    type(added, 'Model id *', 'chat-a');
    expect(latest).toMatchObject({ error: expect.stringContaining('already has the id') });
    type(added, 'Model id *', 'chat-c');
    expect(latest).not.toHaveProperty('error');

    fireEvent.click(card('chat-a').getByRole('button', { name: 'Duplicate' }));
    expect(draftDocument().models[1].id).toBe('chat-a-copy');

    fireEvent.click(card('chat-a-copy').getByRole('button', { name: 'Remove model' }));
    fireEvent.click(card('chat-a-copy').getByRole('button', { name: 'Remove' }));
    expect(draftDocument().models.map((m: { id: string }) => m.id)).toEqual([
      'chat-a',
      'embed-b',
      'chat-c',
    ]);
  });

  it('adds and removes routes, and turns a shorthand into routes to add a second', () => {
    renderCatalog();

    fireEvent.click(card('embed-b').getByRole('button', { name: '+ Add a second route' }));
    const b = draftDocument().models[1];
    expect(b.base_url).toBeUndefined();
    expect(b.route).toEqual([
      { weight: 1, base_url: '${B_URL}' },
      expect.objectContaining({ weight: 1 }),
    ]);

    fireEvent.click(card('chat-a').getByRole('button', { name: 'Remove route 2' }));
    expect(draftDocument().models[0].route).toHaveLength(1);
  });

  it('edits the keys the form does not cover as the model’s own JSON', () => {
    renderCatalog();
    const a = card('chat-a');

    fireEvent.click(a.getByRole('button', { name: /Advanced/ }));
    const advanced = a.getByLabelText('Other model settings as JSON');
    // What a route accepts is among them: Routes edits it, route by route.
    expect(advanced).toHaveValue(
      JSON.stringify(
        { context_length: 32768, supports_tools: true, pricing: { input: '0.5' } },
        null,
        2,
      ),
    );
    fireEvent.change(advanced, { target: { value: '{"pricing": ' } });
    expect(latest).toMatchObject({ error: expect.stringContaining('Advanced JSON') });
    fireEvent.change(advanced, {
      target: { value: '{"context_length": 65536, "processor": "default"}' },
    });
    const model = draftDocument().models[0];
    expect(model.pricing).toBeUndefined();
    expect(model.supports_tools).toBeUndefined();
    expect(model.context_length).toBe(65536);
    expect(model.processor).toBe('default');
    expect(model.id).toBe('chat-a');
  });

  it('counts the saved catalog put back as no edit, even one with a problem already', () => {
    renderCatalog(catalogEntry({ models: [{ id: 'bare', name: 'Bare' }] }));
    const bare = card('bare');

    type(bare, 'Display name', 'Other');
    expect(latest).toMatchObject({ error: expect.stringContaining('Name a provider') });
    type(bare, 'Display name', 'Bare');
    expect(latest).toBeUndefined();
  });

  it('starts again from the saved catalog on Discard', () => {
    renderCatalog();
    fireEvent.change(firstWeight(card('chat-a')), { target: { value: 'oops' } });
    fireEvent.click(screen.getByRole('button', { name: 'Discard' }));

    expect(latest).toBeUndefined();
    expect(firstWeight(card('chat-a'))).toHaveValue('3');
    expect(card('chat-a').queryByText('Enter a number.')).not.toBeInTheDocument();
  });

  it('leaves what each route accepts to Routes, and links each model there', () => {
    renderCatalog(catalogEntry(), undefined, undefined, true);
    const a = card('chat-a');

    // No second editor for what Routes edits on each route.
    for (const label of ['Context length', 'Max output tokens', 'Input modalities']) {
      expect(a.queryByLabelText(label)).not.toBeInTheDocument();
    }
    expect(a.queryByRole('checkbox', { name: 'Supports tool calls' })).not.toBeInTheDocument();
    expect(
      a.getByText(
        /^Context length, max output, image input and tool calling are set on each of the model's routes in Routing → Routes/,
      ),
    ).toHaveTextContent(
      'Values for them under Advanced are the defaults its routes start from, and return to with Restore defaults.',
    );
    expect(a.getByRole('link', { name: 'Open chat-a on Routes' })).toHaveAttribute(
      'href',
      '/dashboard/admin/routing?model=chat-a',
    );
    // A model whose catalog sets none of them has no defaults to point at.
    expect(card('embed-b').getByText(/^Context length, max output/)).not.toHaveTextContent(
      'Values for them under Advanced',
    );
    // The setup wizard's catalog, which a link would leave, names Routes without one.
    cleanup();
    renderCatalog();
    expect(card('chat-a').getByText(/^Context length, max output/)).toBeInTheDocument();
    expect(card('chat-a').queryByRole('link')).not.toBeInTheDocument();
  });

  it('marks a completion or embedding model in its summary, and offers completion as a type', () => {
    const models = {
      models: [
        { id: 'chat-c', provider: 'vllm', base_url: '${C_URL}' },
        { id: 'base-d', provider: 'vllm', base_url: '${D_URL}', model_type: 'completion' },
        { id: 'embed-e', provider: 'openai_compat', base_url: '${E_URL}', model_type: 'embedding' },
      ],
    };
    renderCatalog(catalogEntry(models));

    // Three models start closed, so each card shows only its summary.
    expect(card('base-d').getByText('completion')).toBeInTheDocument();
    expect(card('embed-e').getByText('embedding')).toBeInTheDocument();
    expect(card('chat-c').queryByText(/^(chat|completion|embedding)$/)).not.toBeInTheDocument();

    fireEvent.click(card('chat-c').getByRole('button', { expanded: false }));
    const typeSelect = card('chat-c').getByLabelText('Type');
    expect(
      within(openOptions(typeSelect))
        .getAllByRole('option')
        .map((option) => option.getAttribute('data-value')),
    ).toEqual(['', 'chat', 'completion', 'embedding']);
    chooseValue(typeSelect, 'completion');
    expect(draftDocument().models[0].model_type).toBe('completion');
  });

  it('opens the model a refused save names', () => {
    const many = { models: ['m1', 'm2', 'm3', 'm4'].map((id) => ({ id, provider: 'vllm' })) };
    renderCatalog(catalogEntry(many), "weight must be a number, 0 or more (model 'm3', route 1)");

    expect(card('m3').getByLabelText(/Model id/)).toBeInTheDocument();
    expect(card('m1').queryByLabelText(/Model id/)).not.toBeInTheDocument();
  });

  it('falls back to JSON for a catalog it cannot keep exactly', () => {
    renderCatalog(catalogEntry('{"models": {"not": "a list"}}'));

    expect(screen.getByRole('button', { name: 'Models' })).toBeDisabled();
    expect(screen.getByRole('textbox', { name: 'MODEL_CATALOG' })).toBeInTheDocument();
  });

  it('shows Gateway default (<resolved>) for omitted routers, allows explicit fixed, and writes fixed on new models', () => {
    renderCatalog(catalogEntry(), undefined, 'routewise');
    const a = card('chat-a');
    const routerSelect = a.getByLabelText('Router');
    expect(routerSelect).toHaveTextContent('Gateway default (routewise)');
    expect(routerSelect).toHaveAttribute('data-value', '');
    expect(a.getByText('routewise')).toBeInTheDocument();
    expect(
      within(openOptions(routerSelect))
        .getAllByRole('option')
        .map((o) => o.textContent),
    ).toEqual(['Gateway default (routewise)', 'fixed', 'routewise', 'nimbus']);
    // Omitted router displays the resolved default without marking the catalog dirty.
    expect(latest).toBeUndefined();

    // Selecting fixed explicitly writes router: 'fixed', and choosing Gateway default removes it.
    chooseValue(routerSelect, 'fixed');
    expect(draftDocument().models[0].router).toBe('fixed');
    chooseValue(routerSelect, '');
    expect(latest).toBeUndefined();

    fireEvent.click(screen.getByRole('button', { name: '+ Add model' }));
    expect(draftDocument().models[2].router).toBe('fixed');
  });

  it('selects the Nimbus remote router without discarding the cloud timing fields', () => {
    renderCatalog();
    const a = card('chat-a');
    expect(a.queryByLabelText('Remote router')).not.toBeInTheDocument();
    chooseValue(a.getByLabelText('Router'), 'nimbus');
    type(a, 'Cloud TTFT fixed (ms)', '250');
    const remote = a.getByLabelText('Remote router');
    expect(remote).toHaveTextContent('fixed');
    chooseValue(remote, 'routewise');
    expect(draftDocument().models[0].router_params).toEqual({
      cloud_ttft: { fixed_ms: 250 },
      routewise: {},
    });
    chooseValue(remote, 'fixed');
    expect(draftDocument().models[0].router_params).toEqual({ cloud_ttft: { fixed_ms: 250 } });
    chooseValue(a.getByLabelText('Router'), 'fixed');
    expect(a.queryByLabelText('Remote router')).not.toBeInTheDocument();
  });

  it('clears invalid Advanced JSON when switching the Nimbus remote router so Save can proceed', () => {
    renderCatalog();
    const a = card('chat-a');
    chooseValue(a.getByLabelText('Router'), 'nimbus');
    type(a, 'Cloud TTFT fixed (ms)', '250');
    type(a, 'Cloud TTFT per token (ms)', '0.04');
    enableNimbus(a);
    type(a, 'Lease socket *', '/run/nimbus/lease.sock');
    fireEvent.click(a.getByRole('button', { name: /Advanced/ }));
    type(a, 'Other model settings as JSON', '{');
    expect(latest).toMatchObject({ error: expect.stringContaining('Advanced JSON') });

    chooseValue(a.getByLabelText('Remote router'), 'routewise');
    expect(buildPatch([catalogEntry()], { MODEL_CATALOG: latest! })).toEqual({
      values: { MODEL_CATALOG: expect.any(String) },
      errors: {},
    });
  });

  it('removes the socket and JSON format flag together when admission is disabled', () => {
    const route = { kind: 'sglang', deployment_type: 'self_hosted', weight: 1 };
    const local = {
      ...route,
      admission: 'nimbus',
      admission_lease_socket: '/run/nimbus/lease.sock',
      admission_json_formats: true,
    };
    renderCatalog(
      catalogEntry({ models: [{ id: 'm', supports_structured_output: true, route: [local] }] }),
    );
    const a = card('m');
    expect(a.getByLabelText('Lease socket *')).toHaveValue('/run/nimbus/lease.sock');
    chooseValue(a.getByLabelText('Admission'), '');
    expect(a.queryByLabelText(/Lease socket/)).not.toBeInTheDocument();
    expect(draftDocument().models[0].route).toEqual([route]);
    expect(latest).not.toHaveProperty('error');
  });

  it('edits Nimbus router fields, route admission, reshapes RouteWise params, and clears errors on switch', () => {
    const withRoutewiseParams = {
      models: [
        {
          ...CATALOG.models[0],
          router: 'routewise',
          router_params: { latency_slo_sec: 2.5 },
        },
        CATALOG.models[1],
      ],
    };
    renderCatalog(catalogEntry(withRoutewiseParams));
    const a = card('chat-a');

    // Switching routewise -> nimbus nests RouteWise params, reveals Nimbus inputs, and flags missing config.
    chooseValue(a.getByLabelText('Router'), 'nimbus');
    expect(a.getByLabelText('Remote router')).toHaveTextContent('routewise');
    expect(a.getByLabelText('Cloud TTFT fixed (ms)')).toBeInTheDocument();
    expect(a.getByLabelText('Cloud TTFT per token (ms)')).toBeInTheDocument();
    expect(a.getByLabelText('Cloud max input tokens')).toBeInTheDocument();
    expect(latest).toMatchObject({ error: expect.stringContaining('Nimbus router requires') });
    expect(draftDocument().models[0].router_params).toEqual({
      routewise: { latency_slo_sec: 2.5 },
    });

    // Fill Nimbus Cloud TTFT + max input tokens and set route 1 admission to nimbus.
    type(a, 'Cloud TTFT fixed (ms)', '250');
    type(a, 'Cloud TTFT per token (ms)', '0.04');
    type(a, 'Cloud max input tokens', '131072');
    expect(a.queryByLabelText(/Lease socket/)).not.toBeInTheDocument();
    enableNimbus(a);
    expect(latest).toMatchObject({ error: expect.stringContaining('Lease socket') });
    type(a, 'Lease socket *', '/run/nimbus/lease.sock');

    expect(latest).not.toHaveProperty('error');
    const nimbusModel = draftDocument().models[0];
    expect(nimbusModel.router).toBe('nimbus');
    expect(nimbusModel.router_params).toEqual({
      routewise: { latency_slo_sec: 2.5 },
      cloud_ttft: { fixed_ms: 250, per_input_token_ms: 0.04 },
      cloud_max_input_tokens: 131072,
    });
    expect(nimbusModel.route[0].admission).toBe('nimbus');
    expect(nimbusModel.route[0].admission_lease_socket).toBe('/run/nimbus/lease.sock');
    expect(nimbusModel.route[1].admission).toBeUndefined();
    expect(a.getByText('nimbus admission')).toBeInTheDocument();
    // admission is a form field, not shown under "kept as is".
    expect(a.getByText('null_cache_details_means_miss').parentElement).not.toHaveTextContent(
      'admission',
    );

    // Switching nimbus -> routewise hoists router_params.routewise back to top level and strips Nimbus keys.
    chooseValue(a.getByLabelText('Router'), 'routewise');
    expect(latest).not.toHaveProperty('error');
    expect(draftDocument().models[0].router).toBe('routewise');
    expect(draftDocument().models[0].router_params).toEqual({ latency_slo_sec: 2.5 });

    // An invalid Nimbus field error clears cleanly when switching Router away from nimbus to fixed.
    chooseValue(a.getByLabelText('Router'), 'nimbus');
    type(a, 'Cloud TTFT fixed (ms)', 'not-a-number');
    expect(latest).toMatchObject({ error: expect.stringContaining('Cloud TTFT fixed (ms)') });
    chooseValue(a.getByLabelText('Router'), 'fixed');
    expect(latest).not.toHaveProperty('error');
    expect(a.queryByLabelText('Cloud TTFT fixed (ms)')).not.toBeInTheDocument();
    expect(draftDocument().models[0].router).toBe('fixed');
    expect(draftDocument().models[0].router_params).toBeUndefined();
  });

  it('shows all stored models, expands the offending card, and lets an admin remove it when entry.invalid is set', () => {
    const threeModels = {
      models: [
        CATALOG.models[0],
        CATALOG.models[1],
        {
          id: 'glm-5.3-flash-l4',
          provider: 'vllm',
          processor: 'unknown-processor',
          base_url: 'http://127.0.0.1:30000/v1',
        },
      ],
    };
    renderCatalog({
      ...catalogEntry(threeModels),
      invalid: "processor must be one of: default (model 'glm-5.3-flash-l4')",
    });

    expect(screen.queryByText('No models yet')).not.toBeInTheDocument();
    expect(screen.getByRole('alert')).toHaveTextContent(
      "Invalid model entries are skipped at startup until fixed or removed: processor must be one of: default (model 'glm-5.3-flash-l4')",
    );
    // With 3 models, healthy cards start collapsed while the refused card starts open and flagged.
    expect(card('chat-a').queryByLabelText(/Model id/)).not.toBeInTheDocument();
    const broken = card('glm-5.3-flash-l4');
    expect(broken.getByText('refused')).toBeInTheDocument();
    expect(broken.getByLabelText(/Model id/)).toHaveValue('glm-5.3-flash-l4');

    fireEvent.click(broken.getByRole('button', { name: 'Remove model' }));
    fireEvent.click(broken.getByRole('button', { name: 'Remove' }));
    expect(draftDocument().models.map((m: { id: string }) => m.id)).toEqual(['chat-a', 'embed-b']);
    expect(latest).not.toHaveProperty('error');
  });

  it('locks a withheld catalog until replacement is explicitly requested', () => {
    const entry = {
      ...catalogEntry(''),
      is_set: false,
      source: 'default' as const,
      updated_at: '2026-12-22T00:00:00Z',
      invalid: '/models/0/api_key must reference a separate secret setting as ${NAME}',
    };
    renderCatalog(entry);

    expect(screen.queryByText('No models yet')).not.toBeInTheDocument();
    expect(screen.getByText('Stored catalog could not be loaded')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '+ Add model' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'JSON' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Reset MODEL_CATALOG' })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Replace stored catalog' }));
    expect(buildPatch([entry], { MODEL_CATALOG: latest! }).values).toEqual({});
    expect(screen.getByRole('button', { name: '+ Add model' })).toBeEnabled();
    fireEvent.click(screen.getByRole('button', { name: 'JSON' }));
    fireEvent.change(screen.getByRole('textbox'), { target: { value: JSON.stringify(CATALOG) } });
    expect(draftDocument()).toEqual(CATALOG);
    fireEvent.click(screen.getByRole('button', { name: 'Discard' }));
    expect(screen.queryByRole('button', { name: 'JSON' })).not.toBeInTheDocument();
    expect(
      screen.getByText(
        'The stored value could not be applied: /models/0/api_key must reference a separate secret setting as ${NAME}',
      ),
    ).toBeInTheDocument();
  });

  it('warns when a refused database row falls back to the environment catalog', () => {
    renderCatalog({
      ...catalogEntry(CATALOG),
      source: 'environment',
      updated_at: '2026-12-22T00:00:00Z',
      invalid: '/models/0/api_key must reference a separate secret setting as ${NAME}',
    });

    expect(screen.getByRole('alert')).toHaveTextContent('environment');
    expect(screen.queryByRole('button', { name: '+ Add model' })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Replace stored catalog' }));
    expect(card('chat-a')).toBeDefined();
    expect(screen.getByRole('alert')).toHaveTextContent('overwrite');
    expect(
      screen.getByText(
        'The stored value could not be applied: /models/0/api_key must reference a separate secret setting as ${NAME}',
      ),
    ).toBeInTheDocument();
  });

  it('opens in JSON view instead of dropping non-object route entries', () => {
    renderCatalog(
      catalogEntry({
        models: [{ id: 'mixed', provider: 'vllm', route: ['legacy', { kind: 'vllm' }] }],
      }),
    );

    expect(screen.getByRole('button', { name: 'JSON' })).toHaveAttribute('aria-pressed', 'true');
    expect(screen.getByRole('button', { name: 'Models' })).toBeDisabled();
  });
});
