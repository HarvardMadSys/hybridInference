import { afterEach, describe, expect, it, vi } from 'vitest';
import { prepareAtlas } from './atlas';

afterEach(() => {
  vi.unstubAllGlobals();
});

describe('prepareAtlas', () => {
  it('refuses a file that is not a world atlas', () => {
    expect(() => prepareAtlas(null)).toThrow('The bundled world atlas is invalid');
    expect(() => prepareAtlas({ type: 'Topology', objects: {} })).toThrow(
      'The bundled world atlas has no countries',
    );
  });
});
