/**
 * No unit test may reach the network.
 *
 * A component that fetches on mount will do it for real if the test forgets to
 * mock the call — and the default API base was once a live gateway, so the
 * suite sent requests to it on every CI run, and would have done the same from
 * every contributor's machine. It is also how the suite acquired its one flake: a
 * real request can resolve after Vitest has torn the environment down, and the
 * setState that follows reaches for a `window` that no longer exists, throwing
 * where no test can catch it.
 *
 * Failing loudly here turns "someone forgot a mock" from an intermittent,
 * environment-dependent crash into a named error at the call site.
 */
import { afterEach, beforeEach, vi } from 'vitest';

// happy-dom does not define window.confirm; provide a stub matching jsdom so
// tests can spy on window.confirm without requiring the full jsdom environment.
if (typeof window !== 'undefined' && typeof window.confirm !== 'function') {
  window.confirm = () => false;
}

// happy-dom's HTMLInputElement.prototype.list getter uses `querySelector('datalist#' + id)`
// without CSS.escape, which throws a DOMException when React's useId() produces colons
// (e.g. `:r0:-kinds`). Override with spec-compliant getElementById lookup.
// Also fix happy-dom's History.{replaceState,pushState} firing an async `hashchange`
// event (the HTML Living Standard specifies pushState/replaceState never fire hashchange).
if (typeof window !== 'undefined' && 'happyDOM' in window) {
  if (typeof HTMLInputElement !== 'undefined') {
    Object.defineProperty(HTMLInputElement.prototype, 'list', {
      configurable: true,
      get(this: HTMLInputElement) {
        const id = this.getAttribute('list');
        if (!id) return null;
        const root = this.getRootNode() as Document | ShadowRoot;
        const target = 'getElementById' in root ? root.getElementById(id) : null;
        return target && target.tagName === 'DATALIST' ? target : null;
      },
    });
  }
  if (typeof History !== 'undefined') {
    const suppressed: Array<{ oldURL: string; newURL: string }> = [];
    for (const method of ['replaceState', 'pushState'] as const) {
      const original = History.prototype[method];
      History.prototype[method] = function (
        this: History,
        ...args: Parameters<History[typeof method]>
      ) {
        const oldURL = window.location.href;
        const oldHash = window.location.hash;
        const result = original.apply(this, args);
        const newURL = window.location.href;
        if (window.location.hash !== oldHash) {
          suppressed.push({ oldURL, newURL });
        }
        return result;
      };
    }
    window.addEventListener(
      'hashchange',
      (event) => {
        if (suppressed.length === 0) return;
        const hashEvent = event as HashChangeEvent;
        const idx = suppressed.findIndex(
          (entry) => entry.oldURL === hashEvent.oldURL && entry.newURL === hashEvent.newURL,
        );
        if (idx !== -1) {
          suppressed.splice(idx, 1);
          event.stopImmediatePropagation();
        }
      },
      { capture: true },
    );
  }
}

let blocked: string[] = [];

function blockedFetch(input: RequestInfo | URL): never {
  const url = typeof input === 'string' ? input : String((input as Request).url ?? input);
  blocked.push(url);
  throw new Error(
    `Unit tests must not reach the network, but something requested ${url}. ` +
      "Mock the API module for this test (vi.mock('@/lib/api/...')).",
  );
}

beforeEach(() => {
  blocked = [];
  vi.stubGlobal('fetch', vi.fn(blockedFetch));
});

// Components catch their own fetch errors and render an error state, so
// throwing above is not enough on its own — a forgotten mock would still pass
// silently. Fail the test that made the call.
afterEach(() => {
  const attempted = blocked;
  blocked = [];
  if (attempted.length > 0) {
    throw new Error(
      `This test reached the network for: ${[...new Set(attempted)].join(', ')}. ` +
        'Mock the API module it uses.',
    );
  }
});
