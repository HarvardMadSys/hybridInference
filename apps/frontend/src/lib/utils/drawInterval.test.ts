import { expect, it } from 'vitest';

import { drawInterval } from './drawInterval';

it('draws a short reply every frame and a long one less often, up to a limit', () => {
  expect(drawInterval(1_999)).toBe(0);
  expect(drawInterval(5_000)).toBe(100);
  expect(drawInterval(100_000)).toBe(150);
});
