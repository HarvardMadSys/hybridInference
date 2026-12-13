import { describe, expect, it } from 'vitest';

import { withoutVersions } from './draftVersions';

const v = (revision: number, epoch = 'e1') => ({ epoch, revision });

describe('draft versions', () => {
  it('forgets a category once nothing of it is unsaved', () => {
    expect(withoutVersions({ email: v(41), general: v(41) }, ['email'])).toEqual({
      general: v(41),
    });
  });
});
