import { describe, expect, it } from 'vitest';
import { placeLabels } from './globeLabels';

const BOUNDS = { width: 400, height: 300 };

describe('placeLabels', () => {
  it('never covers another mark', () => {
    const marks = [
      { x: 100, y: 100, r: 10 },
      { x: 150, y: 100, r: 12 },
    ];
    const [label] = placeLabels([{ key: 'GBR', x: 100, y: 100, r: 10, width: 80 }], BOUNDS, marks);
    expect(label.anchor).not.toBe('start');
  });

  it('keeps the first-come label and drops one with nowhere left to go', () => {
    const crowd = [
      { key: 'DEU', x: 200, y: 150, r: 4, width: 70 },
      { key: 'FRA', x: 200, y: 150, r: 4, width: 70 },
      { key: 'NLD', x: 200, y: 150, r: 4, width: 70 },
      { key: 'BEL', x: 200, y: 150, r: 4, width: 70 },
      { key: 'LUX', x: 200, y: 150, r: 4, width: 70 },
    ];
    const placed = placeLabels(crowd, BOUNDS);
    expect(placed.map((label) => label.key)).toEqual(['DEU', 'FRA', 'NLD', 'BEL']);
  });
});
