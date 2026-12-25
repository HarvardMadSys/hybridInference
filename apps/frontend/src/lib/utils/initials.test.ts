import { describe, expect, it, vi } from 'vitest';

import { initialsOf } from './initials';

describe('initialsOf', () => {
  it.each([
    ['Ada Lovelace', 'AL'],
    ['ada.lovelace@example.test', 'AL'],
    ['admin', 'AD'],
    ['  ', ''],
    ['😀 Bob', '😀B'],
    ['𠮷田 太郎', '𠮷太'],
    ['𠮷田', '𠮷田'],
    ['👩‍🔬 Ana', '👩‍🔬A'],
    ['🇫🇷🇯🇵 team', '🇫🇷T'],
  ])('keeps the characters of %j whole: %s', (name, expected) => {
    expect(initialsOf(name)).toBe(expected);
  });

  it('splits on the separator it is given', () => {
    expect(initialsOf('Jean-Luc Picard')).toBe('JL');
    expect(initialsOf('Jean-Luc Picard', /\s+/)).toBe('JP');
  });

  it('never cuts a character in half in a browser without Intl.Segmenter', () => {
    vi.stubGlobal('Intl', { ...Intl, Segmenter: undefined });
    try {
      expect(initialsOf('😀 Bob')).toBe('😀B');
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it('reuses a single Intl.Segmenter instance across calls', () => {
    const Segmenter = Intl.Segmenter;
    function construct(locales?: Intl.LocalesArgument, options?: Intl.SegmenterOptions) {
      return new Segmenter(locales, options);
    }
    const build = vi.spyOn(Intl, 'Segmenter').mockImplementation(construct);
    try {
      for (let i = 0; i < 25; i++) {
        expect(initialsOf('Ada Lovelace')).toBe('AL');
        expect(initialsOf('👩‍🔬 Ana')).toBe('👩‍🔬A');
      }
      expect(build).toHaveBeenCalledTimes(1);
    } finally {
      build.mockRestore();
    }
  });
});
