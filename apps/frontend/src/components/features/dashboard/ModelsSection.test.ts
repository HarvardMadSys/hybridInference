// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { createElement } from 'react';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import toast from 'react-hot-toast';
import type { ModelCatalogItem } from '@/lib/api/user';
import { useModels } from '@/lib/hooks';
import { isDashboardModelVisible, ModelsSection } from './ModelsSection';

vi.mock('@/lib/hooks', () => ({ useModels: vi.fn() }));
vi.mock('react-hot-toast', () => ({
  default: { success: vi.fn(), error: vi.fn() },
}));

function makeModel(overrides: Partial<ModelCatalogItem> = {}): ModelCatalogItem {
  return {
    id: 'test-model',
    name: 'Test Model',
    object: 'model',
    created: 0,
    owned_by: 'mistral',
    input_modalities: [],
    output_modalities: [],
    quantization: '',
    context_length: 0,
    max_output_length: 0,
    pricing: {},
    supported_sampling_parameters: [],
    supported_features: [],
    ...overrides,
  };
}

describe('isDashboardModelVisible', () => {
  it('shows an OpenAI-owned model returned by the user models API to free users', () => {
    expect(isDashboardModelVisible(makeModel({ id: 'gpt-5.3-spark', owned_by: 'openai' }))).toBe(
      true,
    );
  });
});

describe('ModelsSection pricing', () => {
  afterEach(() => cleanup());

  function renderPricing(pricing: Record<string, string>) {
    vi.mocked(useModels).mockReturnValue({
      data: { data: [makeModel({ pricing })] },
      isLoading: false,
      error: null,
    } as ReturnType<typeof useModels>);
    render(createElement(ModelsSection));
    return within(screen.getAllByRole('row')[1]).getAllByRole('cell')[2];
  }

  it('shows input, output and cache-hit prices with their labels and full precision', () => {
    const cell = renderPricing({ prompt: '0.15', completion: '0.60', input_cache_reads: '0.003' });
    expect(screen.getByRole('columnheader', { name: 'USD / 1M tokens' })).toBeInTheDocument();
    for (const text of ['Input', '$0.15', 'Output', '$0.60', 'Cache hit', '$0.003']) {
      expect(within(cell).getByText(text)).toBeInTheDocument();
    }
    expect(within(cell).queryByText('Cache write')).not.toBeInTheDocument();
  });

  it('does not turn an unknown price into a free rate', () => {
    const cell = renderPricing({ prompt: '0.15' });
    expect(within(cell).getByText('Output').parentElement).toHaveTextContent('Output—');
    expect(cell).not.toHaveTextContent('$0 /');
  });

  it('does not call zero cache rates free when the input rate is unknown', () => {
    const cell = renderPricing({
      completion: '0.60',
      input_cache_reads: '0',
      input_cache_writes: '0.00',
    });
    expect(within(cell).getByText('Cache hit').parentElement).toHaveTextContent('Cache hit—');
    expect(within(cell).getByText('Cache write').parentElement).toHaveTextContent('Cache write—');
    expect(within(cell).queryByText(/^\$0(?:\.00)?$/)).not.toBeInTheDocument();
  });

  it('shows a dash for an empty price table', () => {
    expect(renderPricing({})).toHaveTextContent(/^—$/);
  });
});

describe('ModelsSection copy', () => {
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it.each([
    ['success', () => Promise.resolve()],
    ['error', () => Promise.reject(new Error('denied'))],
  ] as const)('reports %s once the clipboard has answered', async (outcome, answer) => {
    const writeText = vi.fn().mockImplementation(answer);
    Object.defineProperty(navigator, 'clipboard', { value: { writeText }, configurable: true });
    Object.defineProperty(window, 'isSecureContext', { value: true, configurable: true });
    vi.mocked(useModels).mockReturnValue({
      data: { data: [makeModel()] },
      isLoading: false,
      error: null,
    } as ReturnType<typeof useModels>);
    render(createElement(ModelsSection));

    fireEvent.click(screen.getByRole('button', { name: 'Copy model ID' }));

    await waitFor(() => expect(toast[outcome]).toHaveBeenCalledTimes(1));
    expect(toast[outcome === 'success' ? 'error' : 'success']).not.toHaveBeenCalled();
    expect(writeText).toHaveBeenCalledWith('test-model');
  });
});

describe('ModelsSection on a phone', () => {
  afterEach(() => cleanup());

  it('repeats the limits under the model, for the column that is hidden there', () => {
    vi.mocked(useModels).mockReturnValue({
      data: {
        data: [
          makeModel({
            id: 'qwen3-coder-480b-a35b-instruct',
            context_length: 262_144,
            max_output_length: 32_768,
            pricing: { prompt: '2.8', completion: '8.8' },
          }),
        ],
      },
      isLoading: false,
      error: null,
    } as ReturnType<typeof useModels>);

    render(createElement(ModelsSection));

    const [modelCell, limitsCell, priceCell] = within(screen.getAllByRole('row')[1]).getAllByRole(
      'cell',
    );
    expect(within(modelCell).getByText('Ctx / out 262K / 33K')).toHaveClass('sm:hidden');
    expect(limitsCell).toHaveClass('hidden', 'sm:table-cell');
    expect(limitsCell).toHaveTextContent('262K / 33K');
    expect(within(priceCell).getByText('$8.80')).toBeInTheDocument();
    expect(screen.getByRole('columnheader', { name: 'Ctx / out' })).toHaveClass(
      'hidden',
      'sm:table-cell',
    );
  });
});
