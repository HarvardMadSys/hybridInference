// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { RoutewiseSettingsSection } from './RoutewiseSettingsSection';

vi.mock('@/lib/api/admin', () => ({
  listProviderRoutes: vi.fn(),
  listRoutewiseProbeSamples: vi.fn(),
  listRoutewiseSettings: vi.fn(),
  resetRoutewiseSetting: vi.fn(),
  runRoutewiseProbe: vi.fn(),
  updateRoutewiseSetting: vi.fn(),
}));

vi.mock('react-hot-toast', () => ({
  default: {
    error: vi.fn(),
    success: vi.fn(),
  },
}));

import {
  listProviderRoutes,
  listRoutewiseProbeSamples,
  listRoutewiseSettings,
} from '@/lib/api/admin';
import type { ProviderRoute, RoutewiseSettingItem } from '@/lib/api/admin';
import { chooseValue } from '@/test-utils/select';

function route(overrides: Partial<ProviderRoute>): ProviderRoute {
  return {
    model_id: 'model-a',
    strategy: 'routewise',
    route_id: 'model-a:featherless-api',
    route_type: 'concurrency',
    provider: 'featherless',
    upstream_provider: 'featherless',
    key_provider: 'featherless',
    base_url: 'https://api.featherless.ai/v1',
    api_key_id: null,
    api_key: {
      id: null,
      provider: 'featherless',
      label: 'Provider default',
      key_prefix: null,
      source: 'default',
    },
    provider_model_id: 'provider/model-a',
    quota_limit: null,
    concurrency_limit: 1,
    endpoint_id: 'model-a:featherless-api',
    yaml_weight: 1,
    effective_weight: 1,
    source: 'yaml',
    updated_at: null,
    updated_by: null,
    ...overrides,
  } as ProviderRoute;
}

const setting: RoutewiseSettingItem = {
  key: 'routewise_budget_alpha',
  value: 0.55,
  value_type: 'float',
  default_value: 0.55,
  source: 'global_default',
  overridden: false,
  description: 'RouteWise LP cost budget interpolation',
  min: 0,
  max: 1,
};

beforeEach(() => {
  vi.mocked(listRoutewiseSettings).mockResolvedValue({ model_id: 'model-a', settings: [setting] });
  vi.mocked(listRoutewiseProbeSamples).mockResolvedValue({ samples: [] });
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe('RoutewiseSettingsSection', () => {
  it('opens on the first eligible model and offers only active cloud probes for Nimbus', async () => {
    const nimbus = {
      model_id: 'model-b',
      strategy: 'nimbus',
      remote_strategy: 'routewise' as const,
    };
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: [],
      routes: [
        route({ ...nimbus, route_id: 'api', endpoint_id: 'api' }),
        route({
          ...nimbus,
          route_type: 'quota',
          route_id: 'disabled-api',
          endpoint_id: 'disabled-api',
          disabled: true,
        }),
        route({
          ...nimbus,
          route_type: 'on_demand',
          route_id: 'removed-api',
          endpoint_id: 'removed-api',
          removed: true,
        }),
        route({
          ...nimbus,
          admission: 'nimbus',
          route_type: 'on_demand',
          route_id: 'engine',
          endpoint_id: 'engine',
        }),
        route({ model_id: 'model-a' }),
        route({
          model_id: 'fixed-model',
          strategy: 'fixed',
          route_id: 'fixed-model:api',
          endpoint_id: 'fixed-model:api',
        }),
      ],
    });

    const onUnsavedChange = vi.fn();
    render(<RoutewiseSettingsSection onUnsavedChange={onUnsavedChange} />);

    const picker = await screen.findByLabelText('Selected model');
    expect(picker).toHaveTextContent('model-a');
    expect(await screen.findByLabelText('Cost budget alpha value')).toBeInTheDocument();
    expect(listRoutewiseSettings).toHaveBeenLastCalledWith('model-a');

    // A fixed model is not offered.
    fireEvent.click(picker);
    expect(screen.queryByRole('option', { name: 'fixed-model' })).not.toBeInTheDocument();
    fireEvent.keyDown(document, { key: 'Escape' });

    chooseValue(picker, 'model-b');
    await waitFor(() => expect(listRoutewiseSettings).toHaveBeenLastCalledWith('model-b'));
    fireEvent.click(await screen.findByRole('combobox', { name: 'Endpoint' }));
    expect(screen.getByRole('option', { name: /^concurrency/ })).toBeInTheDocument();
    expect(screen.queryByRole('option', { name: /^quota/ })).not.toBeInTheDocument();
    expect(screen.queryByRole('option', { name: /^on_demand/ })).not.toBeInTheDocument();
  });

  it('only offers Nimbus models with a RouteWise remote pool for settings and probes', async () => {
    const nimbus = { strategy: 'nimbus', route_type: 'on_demand', concurrency_limit: null };
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: [],
      routes: [
        route({ ...nimbus, model_id: 'fixed-remote', remote_strategy: 'fixed' }),
        route({ ...nimbus, model_id: 'routewise-remote', remote_strategy: 'routewise' }),
      ],
    });
    render(<RoutewiseSettingsSection />);

    const picker = await screen.findByLabelText('Selected model');
    expect(picker).toHaveTextContent('routewise-remote');
    expect(listRoutewiseSettings).toHaveBeenCalledWith('routewise-remote');
    expect(listRoutewiseSettings).not.toHaveBeenCalledWith('fixed-remote');
    fireEvent.click(picker);
    expect(screen.getByRole('option', { name: 'routewise-remote' })).toBeInTheDocument();
    expect(screen.queryByRole('option', { name: 'fixed-remote' })).not.toBeInTheDocument();
  });

  it('holds the model picker while a parameter draft is unsaved and reports it', async () => {
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: [],
      routes: [route({ model_id: 'model-a' }), route({ model_id: 'model-b', endpoint_id: 'b' })],
    });
    const onUnsavedChange = vi.fn();
    render(<RoutewiseSettingsSection onUnsavedChange={onUnsavedChange} />);

    const input = await screen.findByLabelText('Cost budget alpha value');
    const picker = screen.getByLabelText('Selected model');
    expect(picker).toBeEnabled();
    expect(onUnsavedChange).toHaveBeenLastCalledWith(0);

    fireEvent.change(input, { target: { value: '0.4' } });
    expect(picker).toBeDisabled();
    expect(onUnsavedChange).toHaveBeenLastCalledWith(1);

    fireEvent.click(
      screen.getByRole('button', { name: 'Discard changes to RouteWise parameters' }),
    );
    expect(picker).toBeEnabled();
    expect(onUnsavedChange).toHaveBeenLastCalledWith(0);
  });

  it('shows the load error and retries', async () => {
    vi.mocked(listProviderRoutes)
      .mockRejectedValueOnce(new Error('routes unavailable'))
      .mockResolvedValue({ provider_options: [], routes: [route({ model_id: 'model-a' })] });

    render(<RoutewiseSettingsSection />);

    expect(await screen.findByText('routes unavailable')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));

    expect(await screen.findByLabelText('Cost budget alpha value')).toBeInTheDocument();
    expect(listProviderRoutes).toHaveBeenCalledTimes(2);
  });
  it('does not load until the sub-tab is first shown', async () => {
    vi.mocked(listProviderRoutes).mockResolvedValue({
      provider_options: [],
      routes: [route({ model_id: 'model-a' })],
    });

    const view = render(<RoutewiseSettingsSection active={false} />);
    expect(listProviderRoutes).not.toHaveBeenCalled();
    expect(screen.queryByLabelText('Selected model')).not.toBeInTheDocument();

    view.rerender(<RoutewiseSettingsSection active />);
    expect(await screen.findByLabelText('Cost budget alpha value')).toBeInTheDocument();
    expect(listProviderRoutes).toHaveBeenCalledTimes(1);

    // Shown again later: no reload.
    view.rerender(<RoutewiseSettingsSection active={false} />);
    view.rerender(<RoutewiseSettingsSection active />);
    expect(listProviderRoutes).toHaveBeenCalledTimes(1);
  });
});
