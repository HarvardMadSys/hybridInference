import { describe, expect, it } from 'vitest';
import { getViewById } from '../lib/views';

describe('built-in views', () => {
  it('pending view sets status filter', () => {
    const view = getViewById('pending');
    expect(view?.filterState.status).toBe('pending_approval');
  });

  it('returns undefined for unknown id', () => {
    expect(getViewById('nope')).toBeUndefined();
  });
});
