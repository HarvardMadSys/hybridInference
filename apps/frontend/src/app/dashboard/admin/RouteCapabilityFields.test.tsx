import '@testing-library/jest-dom/vitest';
import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';

import { STANDARD_EFFORT_LEVELS } from '@/lib/utils/reasoningEffort';

import {
  emptyCapabilityDraft,
  readCapabilityDraft,
  RouteCapabilityFields,
  type EffortRow,
  type RouteEffortContext,
} from './RouteCapabilityFields';

afterEach(cleanup);

function renderEffort(effortRows: EffortRow[], effort: RouteEffortContext) {
  const draft = {
    ...emptyCapabilityDraft,
    contextLength: '131072',
    maxOutputLength: '8192',
    imageInput: 'no' as const,
    toolCalling: 'yes' as const,
    effortRows,
  };
  return render(
    <RouteCapabilityFields
      idPrefix="t"
      draft={draft}
      reading={readCapabilityDraft(draft)}
      onChange={() => {}}
      help="help"
      effort={effort}
    />,
  );
}

describe('reasoning effort levels', () => {
  it('warns when the last route for the default would disappear', () => {
    renderEffort([{ publicLevel: 'low', upstreamLevel: 'low' }], {
      mappable: true,
      coverage: { default_effort: 'high', levels: [{ effort: 'high', local: 1, cloud: 0 }] },
      original: {
        reasoning_included: true,
        self_hosted: true,
        reasoning_efforts_published: ['high'],
      },
      draftLocal: false,
    });
    expect(screen.getByText('No route left for the default')).toBeVisible();
    expect(screen.getByText('1 cloud · Cloud only · Single route')).toBeVisible();
  });

  it('keeps an offline default visible when only other levels are published', () => {
    renderEffort([], {
      mappable: true,
      coverage: { default_effort: 'high', levels: [{ effort: 'low', local: 1, cloud: 0 }] },
      original: {
        reasoning_included: false,
        self_hosted: true,
        reasoning_efforts_published: ['high'],
      },
    });
    expect(screen.getByText('high (default)').parentElement).toHaveTextContent(
      'No route left for the default',
    );
  });

  it('leaves coverage unchanged for a disabled or batch-only route', () => {
    renderEffort([{ publicLevel: 'low', upstreamLevel: 'low' }], {
      mappable: true,
      coverage: { default_effort: null, levels: [{ effort: 'high', local: 1, cloud: 0 }] },
      original: {
        reasoning_included: false,
        self_hosted: true,
        reasoning_efforts_published: ['high'],
      },
      draftLocal: false,
    });
    expect(screen.getByText(/Coverage stays unchanged/)).toBeVisible();
    expect(screen.getByText('1 local · Single route')).toBeVisible();
    expect(screen.queryByText(/Cloud only/)).toBeNull();
  });

  it('shows the levels the model lists and offers the standard names when mapping', () => {
    const { container } = renderEffort([{ publicLevel: 'high', upstreamLevel: 'high' }], {
      mappable: true,
      published: ['low', 'high'],
      modelLevels: ['high'],
    });

    expect(
      screen.getByText('The model lists high in /v1/models, the levels all its routes take.'),
    ).toBeInTheDocument();
    expect(screen.getByText(/The standard names are none, minimal, low/)).toBeInTheDocument();
    const input = screen.getByRole('combobox', { name: 'Public level 1' });
    const list = container.querySelector(`datalist#${input.getAttribute('list')}`);
    expect(
      Array.from(list?.querySelectorAll('option') ?? []).map((option) => option.value),
    ).toEqual(STANDARD_EFFORT_LEVELS);
    expect(screen.queryByText(/which the model lists now/)).not.toBeInTheDocument();
    expect(screen.queryByText(/Not a standard name/)).not.toBeInTheDocument();
  });

  it('warns when the mapping leaves out a level the model lists now', () => {
    renderEffort([{ publicLevel: 'high', upstreamLevel: 'high' }], {
      mappable: true,
      published: ['high', 'max'],
      modelLevels: ['high', 'max'],
    });

    expect(
      screen.getByText(/This route does not take max, which the model lists now\./),
    ).toBeInTheDocument();
  });

  it('warns about a public level that is not a standard name', () => {
    renderEffort(
      [
        { publicLevel: 'thinking', upstreamLevel: 'high' },
        { publicLevel: 'low', upstreamLevel: 'low' },
      ],
      { mappable: true },
    );

    expect(screen.getByText(/Not a standard name: thinking\./)).toBeInTheDocument();
  });

  it('says when the model lists no levels because some route is unknown', () => {
    renderEffort([], { mappable: true, published: null, modelLevels: null });

    expect(
      screen.getByText(
        'The model lists no levels in /v1/models while any of its routes has unknown levels.',
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/would stop listing/)).not.toBeInTheDocument();
  });

  it('warns when this route would leave the model listing no levels', () => {
    renderEffort([], { mappable: true, published: null, modelLevels: ['high', 'max'] });

    expect(screen.getByText(/so the model would stop listing high and max/)).toBeInTheDocument();
  });

  it('does not guess about a new route, which may take the catalog levels', () => {
    renderEffort([], { mappable: true, modelLevels: ['high', 'max'] });

    expect(screen.queryByText(/would stop listing/)).not.toBeInTheDocument();
  });

  it('says nothing about the model for a model being created', () => {
    renderEffort([], { mappable: true });

    expect(screen.queryByText(/The model lists/)).not.toBeInTheDocument();
  });
});
