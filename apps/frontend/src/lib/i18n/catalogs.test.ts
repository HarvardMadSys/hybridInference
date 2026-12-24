import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import zhCN from './messages/zh-CN.json';

type Catalogs = typeof import('./catalogs');

/** What a render gets once nothing it waits for is left. */
async function rendered({ readCatalog }: Catalogs, locale: 'en' | 'zh-CN') {
  for (;;) {
    try {
      return readCatalog(locale);
    } catch (pending) {
      await pending;
    }
  }
}

describe("a language's catalog", () => {
  let catalogs: Catalogs;
  beforeEach(async () => {
    // What is loaded stays loaded, so each test has a page of its own.
    vi.resetModules();
    catalogs = await import('./catalogs');
  });
  afterEach(() => vi.unstubAllGlobals());

  const browser = (answer: () => Promise<Response>) => {
    const fetch = vi.fn(answer);
    vi.stubGlobal('window', {});
    vi.stubGlobal('fetch', fetch);
    return fetch;
  };

  it('is none for English, whose texts are in the code', () => {
    expect(catalogs.catalogFile('en')).toBeUndefined();
    expect(catalogs.readCatalog('en')).toBeUndefined();
  });

  it('is the copy the server was built with on the server', async () => {
    vi.stubGlobal('fetch', vi.fn());
    expect(await rendered(catalogs, 'zh-CN')).toEqual(zhCN);
    expect(fetch).not.toHaveBeenCalled();
  });

  it('is loaded once in a browser, from the address the page preloads', async () => {
    const load = browser(async () => Response.json(zhCN));
    expect(await rendered(catalogs, 'zh-CN')).toEqual(zhCN);
    expect(catalogs.readCatalog('zh-CN')).toEqual(zhCN);
    expect(load.mock.calls).toEqual([[catalogs.catalogFile('zh-CN')]]);
  });

  it.each([
    ['is not there', async () => new Response('', { status: 404 })],
    ['cannot be reached', () => Promise.reject(new TypeError('Failed to fetch'))],
  ])('leaves the page in English when the file %s', async (_name, answer) => {
    browser(answer);
    expect(await rendered(catalogs, 'zh-CN')).toEqual({});
  });
});
