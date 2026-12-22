import { describe, expect, it } from 'vitest';
import { compareModelIds } from './modelOrder';

describe('sortModelsById', () => {
  it('gives ids that differ only by case one fixed order', () => {
    expect(compareModelIds('Model', 'model')).toBe(-compareModelIds('model', 'Model'));
    expect(compareModelIds('Model', 'model')).not.toBe(0);
  });
});
