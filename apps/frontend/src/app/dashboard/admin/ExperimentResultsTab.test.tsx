// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

/** The address the page reads, and the replacements it asks for: set per test. */
const nav = vi.hoisted(() => ({ query: '', replace: vi.fn() }));
vi.mock('next/navigation', () => ({
  usePathname: () => '/dashboard/admin/experiments/results',
  useRouter: () => ({ replace: nav.replace }),
  useSearchParams: () => new URLSearchParams(nav.query),
}));

vi.mock('@/lib/api/admin', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/api/admin')>()),
  getExperimentPair: vi.fn(),
  getExperimentSummary: vi.fn(),
  listExperimentPairs: vi.fn(),
  listExperiments: vi.fn(),
}));

import {
  getExperimentSummary,
  listExperimentPairs,
  listExperiments,
  type ExperimentVersionCount,
} from '@/lib/api/admin';
import { APIError } from '@/lib/utils/errors';
import { chooseOption, openOptions } from '@/test-utils/select';
import { makeExperiment, makeExperimentList, makeSummary } from '@/test-utils/experiments';

import {
  ExperimentResultsTab,
  pickerOrder,
  versionFromParam,
  versionOptions,
  windowFromParam,
} from './ExperimentResultsTab';

const RESULTS_PATH = '/dashboard/admin/experiments/results';

function count(version: number, samples: number): ExperimentVersionCount {
  return { version, samples, first_at: '2026-12-04T13:00:00Z', last_at: '2026-12-05T11:50:00Z' };
}

/** A stopped route experiment, an expired one, and a running router experiment on Chat only. */
function experiments() {
  return [
    makeExperiment(),
    makeExperiment({
      experiment_id: 'older',
      name: 'Older experiment',
      expires_at: '2026-11-25T00:00:00Z',
      inactive_reason: 'expired',
      updated_at: '2026-11-20T10:00:00Z',
    }),
    makeExperiment({
      experiment_id: 'router-lab',
      name: 'Router lab',
      variant: { kind: 'engine', target: { mode: 'router', model: 'lab-router', route_id: null } },
      filters: { ...makeExperiment().filters, surfaces: ['chat'] },
      state: 'running',
      active: true,
      inactive_reason: null,
      updated_at: '2026-12-01T10:00:00Z',
    }),
  ];
}

function windowButton(label: string) {
  return within(screen.getByRole('group', { name: 'Results window' })).getByRole('button', {
    name: label,
  });
}

function optionValues(trigger: HTMLElement): (string | null)[] {
  return within(openOptions(trigger))
    .getAllByRole('option')
    .map((option) => option.getAttribute('data-value'));
}

describe('pickerOrder', () => {
  it('lists running experiments first, then the most recently saved', () => {
    const order = pickerOrder([
      makeExperiment({ experiment_id: 'a', updated_at: '2026-12-01T00:00:00Z' }),
      makeExperiment({ experiment_id: 'never-saved', updated_at: null }),
      makeExperiment({ experiment_id: 'b', updated_at: '2026-12-03T00:00:00Z' }),
      makeExperiment({
        experiment_id: 'running',
        updated_at: '2026-11-01T00:00:00Z',
        state: 'running',
      }),
      makeExperiment({ experiment_id: 'c', updated_at: '2026-12-01T00:00:00Z' }),
    ]);

    expect(order.map((experiment) => experiment.experiment_id)).toEqual([
      'running',
      'b',
      'a',
      'c',
      'never-saved',
    ]);
  });
});

describe('windowFromParam and versionFromParam', () => {
  it('reads the windows the window control names, and the default for anything else', () => {
    expect(windowFromParam('1h')).toBe(1);
    expect(windowFromParam('7d')).toBe(168);
    expect(windowFromParam('30d')).toBe(720);
    expect(windowFromParam(null)).toBe(24);
    expect(windowFromParam('168')).toBe(24);
    expect(windowFromParam('bogus')).toBe(24);
  });

  it('reads a positive whole version, and every version for anything else', () => {
    expect(versionFromParam('3')).toBe(3);
    for (const value of [null, '', '0', '-1', '2.5', 'abc', '9007199254740993']) {
      expect(versionFromParam(value)).toBeNull();
    }
  });
});

describe('versionOptions', () => {
  it('offers every version, then each version newest first with its samples in the window', () => {
    expect(versionOptions([count(3, 100), count(2, 1)], 4, null)).toEqual([
      { value: 'all', label: 'Every version' },
      { value: '4', label: 'Version 4 (current)', description: 'No samples in this window' },
      { value: '3', label: 'Version 3', description: '100 samples in this window' },
      { value: '2', label: 'Version 2', description: '1 sample in this window' },
    ]);
  });

  it('keeps the version the address names, though the window holds none of its samples', () => {
    expect(versionOptions([], 4, 1).map((option) => option.value)).toEqual(['all', '4', '1']);
  });
});

describe('ExperimentResultsTab', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    nav.query = '';
    vi.mocked(listExperiments).mockResolvedValue(
      makeExperimentList({ experiments: experiments() }),
    );
    vi.mocked(getExperimentSummary).mockImplementation(async (experimentId, options) =>
      makeSummary({
        experiment_id: experimentId,
        hours: options?.hours ?? 24,
        version: options?.version ?? null,
      }),
    );
    vi.mocked(listExperimentPairs).mockImplementation(async (experimentId) => ({
      experiment_id: experimentId,
      samples: [],
      next_cursor: null,
    }));
  });

  afterEach(() => {
    cleanup();
  });

  it('shows the running experiment when the address names none', async () => {
    render(<ExperimentResultsTab />);

    expect(await screen.findByRole('heading', { name: 'Results: Router lab' })).toBeInTheDocument();
    expect(screen.getByRole('combobox', { name: 'Experiment' })).toHaveTextContent('Router lab');
    expect(screen.getByText(/The user's request against its shadow/)).toHaveTextContent(
      "The user's request against its shadow, sent to lab-router (its router), for 5% of the requests to glm-4.7 from Chat completions.",
    );
    expect(screen.getByText('Engine')).toBeInTheDocument();
    expect(windowButton('24h')).toHaveAttribute('aria-pressed', 'true');
    expect(await screen.findByRole('region', { name: 'Comparison' })).toBeInTheDocument();
    expect(getExperimentSummary).toHaveBeenCalledWith('router-lab', {
      hours: 24,
      version: null,
      refresh: false,
    });
    await waitFor(() =>
      expect(listExperimentPairs).toHaveBeenCalledWith(
        'router-lab',
        expect.objectContaining({ hours: 24, version: null, outcome: 'all' }),
      ),
    );
    // Showing the default changes nothing in the address.
    expect(nav.replace).not.toHaveBeenCalled();
  });

  it('lists every stored experiment, stopped and expired ones included', async () => {
    render(<ExperimentResultsTab />);
    await screen.findByRole('heading', { name: 'Results: Router lab' });

    const picker = screen.getByRole('combobox', { name: 'Experiment' });
    expect(optionValues(picker)).toEqual(['router-lab', 'glm-candidate', 'older']);
    expect(screen.getByText('router-lab · running')).toBeInTheDocument();
    expect(screen.getByText('glm-candidate · stopped')).toBeInTheDocument();
    expect(screen.getByText('older · expired')).toBeInTheDocument();
  });

  it('opens the experiment, window and version the address names, and says when that version is not the current one', async () => {
    nav.query = 'experiment=glm-candidate&window=7d&version=2';
    vi.mocked(getExperimentSummary).mockResolvedValue(
      makeSummary({ hours: 168, version: 2, versions: [count(3, 60), count(2, 40)] }),
    );
    render(<ExperimentResultsTab />);

    expect(
      await screen.findByRole('heading', { name: 'Results: GLM candidate engine' }),
    ).toBeInTheDocument();
    expect(getExperimentSummary).toHaveBeenCalledWith('glm-candidate', {
      hours: 168,
      version: 2,
      refresh: false,
    });
    await waitFor(() =>
      expect(listExperimentPairs).toHaveBeenCalledWith(
        'glm-candidate',
        expect.objectContaining({ hours: 168, version: 2 }),
      ),
    );
    expect(windowButton('7d')).toHaveAttribute('aria-pressed', 'true');
    expect(screen.getByRole('combobox', { name: 'Version' })).toHaveTextContent('Version 2');
    const notice = screen.getByText(/These are the samples of version 2/);
    expect(notice).toHaveTextContent(
      'These are the samples of version 2. The experiment is now at version 3',
    );
    expect(notice).toHaveTextContent(
      'by admin@example.com, so what it runs may have changed since.',
    );
  });

  it('lists the versions the window holds, and writes the one chosen into the address', async () => {
    nav.query = 'experiment=glm-candidate';
    vi.mocked(getExperimentSummary).mockResolvedValue(
      makeSummary({ versions: [count(3, 60), count(2, 40)] }),
    );
    render(<ExperimentResultsTab />);

    expect(
      await screen.findByText(
        'This window holds the samples of versions 2, 3. Choose a version to read only the samples taken since an edit.',
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/These are the samples of version/)).not.toBeInTheDocument();
    const version = screen.getByRole('combobox', { name: 'Version' });
    expect(optionValues(version)).toEqual(['all', '3', '2']);
    fireEvent.click(screen.getByRole('option', { name: /^Version 2/ }));

    expect(nav.replace).toHaveBeenCalledWith(`${RESULTS_PATH}?experiment=glm-candidate&version=2`, {
      scroll: false,
    });
  });

  it('writes the window chosen into the address, leaving the default out', async () => {
    nav.query = 'experiment=glm-candidate&version=2';
    const { rerender } = render(<ExperimentResultsTab />);
    await screen.findByRole('heading', { name: 'Results: GLM candidate engine' });

    fireEvent.click(windowButton('7d'));
    expect(nav.replace).toHaveBeenLastCalledWith(
      `${RESULTS_PATH}?experiment=glm-candidate&version=2&window=7d`,
      { scroll: false },
    );

    nav.query = 'experiment=glm-candidate&window=7d';
    rerender(<ExperimentResultsTab />);
    await waitFor(() => expect(windowButton('7d')).toHaveAttribute('aria-pressed', 'true'));
    fireEvent.click(windowButton('24h'));
    expect(nav.replace).toHaveBeenLastCalledWith(`${RESULTS_PATH}?experiment=glm-candidate`, {
      scroll: false,
    });
  });

  it('opens another experiment from the picker over every version, keeping the window', async () => {
    nav.query = 'experiment=glm-candidate&version=2&window=7d';
    render(<ExperimentResultsTab />);
    await screen.findByRole('heading', { name: 'Results: GLM candidate engine' });

    chooseOption('Experiment', /^Router lab/);

    expect(nav.replace).toHaveBeenCalledWith(`${RESULTS_PATH}?experiment=router-lab&window=7d`, {
      scroll: false,
    });
  });

  it('says when the experiment the address names is not stored', async () => {
    nav.query = 'experiment=gone';
    render(<ExperimentResultsTab />);

    expect(await screen.findByText(/There is no experiment/)).toHaveTextContent(
      'There is no experiment gone: it may have been deleted, and its results with it. Choose another above.',
    );
    expect(screen.getByRole('combobox', { name: 'Experiment' })).toHaveTextContent('gone');
    expect(getExperimentSummary).not.toHaveBeenCalled();
    expect(listExperimentPairs).not.toHaveBeenCalled();
  });

  it('points to Experiments when no experiment is stored', async () => {
    vi.mocked(listExperiments).mockResolvedValue(makeExperimentList({ experiments: [] }));
    render(<ExperimentResultsTab />);

    expect(await screen.findByText('No experiments yet.')).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'Experiments' })).toHaveAttribute(
      'href',
      '/dashboard/admin/experiments',
    );
    expect(getExperimentSummary).not.toHaveBeenCalled();
  });

  it('says why the experiments could not be loaded, and retries', async () => {
    vi.mocked(listExperiments)
      .mockRejectedValueOnce(new APIError('UNKNOWN_ERROR', 'Experiments are unavailable', 503))
      .mockResolvedValueOnce(makeExperimentList({ experiments: experiments() }));
    render(<ExperimentResultsTab />);

    expect(
      await screen.findByText('Could not load the experiments: Experiments are unavailable'),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));

    expect(await screen.findByRole('heading', { name: 'Results: Router lab' })).toBeInTheDocument();
  });
});
