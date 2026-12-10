// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { cleanup, render } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const nav = vi.hoisted(() => ({ pathname: '/' }));

vi.mock('next/navigation', () => ({ usePathname: () => nav.pathname }));

type Module = typeof import('./PublicAnalytics');
type Client = typeof import('@/lib/api/client');

const COUNTER_SRC = 'https://www.statcounter.com/counter/counter.js';

let PublicAnalytics: Module['PublicAnalytics'];
let isAnalyticsPath: Module['isAnalyticsPath'];
let client: Client;
let address: { pathname: string; reload: ReturnType<typeof vi.fn> };
let idle: (() => void)[];
// Each test is a fresh document, but jsdom keeps one window for them all: what
// a document listens for there goes when the test ends, as it would with the
// document.
const windowListeners = vi.spyOn(window, 'addEventListener');
// And what a test listens for itself.
let testListeners: AbortController;
// Every BroadcastChannel a document opens. Each test's are closed when it ends,
// as the browser closes a document's own.
const Channel = globalThis.BroadcastChannel;
let channels: BroadcastChannel[];
class RecordedChannel extends Channel {
  constructor(name: string) {
    super(name);
    channels.push(this);
  }
}

function analytics(signedOut = true) {
  return (
    <PublicAnalytics projectId="12345" securityKey="key" nonce="n0nce" signedOut={signedOut} />
  );
}

/** The browser goes idle after the page has loaded: what the counter waits for. */
async function settle(): Promise<void> {
  for (const callback of idle.splice(0)) callback();
  await new Promise((resolve) => setTimeout(resolve, 10));
}

/** Move to `path` as the console does: the address changes, then the page draws. */
function navigate(path: string, rerender: (ui: React.ReactElement) => void) {
  address.pathname = path;
  nav.pathname = path;
  rerender(analytics());
}

function counter(): HTMLScriptElement | null {
  return document.querySelector(`script[src="${COUNTER_SRC}"]`);
}

function token(sub: string): string {
  const encode = (value: object) => btoa(JSON.stringify(value)).replace(/=+$/, '');
  const exp = Math.floor(Date.now() / 1000) + 900;
  return `${encode({ alg: 'HS256' })}.${encode({ sub, exp })}.signature`;
}

/**
 * Fire `type` as a browser fires it at a page it shows after keeping it
 * hidden: `pageshow` and `pagereveal` at the window, the others at the
 * document, which reach the window's capturing listeners first. Of those only
 * `visibilitychange` bubbles on to the window.
 */
function fire(type: string): void {
  if (type === 'pageshow') {
    window.dispatchEvent(Object.assign(new Event(type), { persisted: true }));
  } else if (type === 'pagereveal') {
    window.dispatchEvent(new Event(type));
  } else {
    document.dispatchEvent(new Event(type, { bubbles: type === 'visibilitychange' }));
  }
}

/**
 * What Chrome fires at a page it shows again from its back-forward cache, in
 * its order. `pagereveal` comes when the page is next rendered.
 */
const RESTORE = ['resume', 'visibilitychange', 'pageshow', 'pagereveal'];

/** The same in Safari and Firefox, which fire no `resume`. */
const RESTORE_WITHOUT_RESUME = RESTORE.filter((type) => type !== 'resume');

function restoreFromCache(events: readonly string[] = RESTORE): void {
  for (const type of events) fire(type);
}

/** What Chrome fires at a page it prerendered when it activates it, in its order. */
const ACTIVATION = ['visibilitychange', 'prerenderingchange', 'pagereveal'];

/**
 * What Chrome does when it activates a page it prerendered: it fires
 * `visibilitychange`, then puts the tab's own sessionStorage, holding `kept`,
 * in place of the copy the page ran against and fires `prerenderingchange`.
 * `pagereveal` comes when the page is next rendered.
 */
function activatePrerender(kept: Record<string, string>): void {
  fire('visibilitychange');
  for (const [key, value] of Object.entries(kept)) sessionStorage.setItem(key, value);
  fire('prerenderingchange');
  fire('pagereveal');
}

/** For each event, every handler `listenFor` adds that `fire` runs, in the order it runs them. */
const HANDLERS: Readonly<Record<string, readonly string[]>> = {
  resume: ['resume on window, capturing', 'resume on document, capturing', 'resume on document'],
  visibilitychange: [
    'visibilitychange on window, capturing',
    'visibilitychange on document, capturing',
    'visibilitychange on document',
    'visibilitychange on window',
  ],
  pageshow: ['pageshow on window, capturing', 'pageshow on window'],
  prerenderingchange: [
    'prerenderingchange on window, capturing',
    'prerenderingchange on document, capturing',
    'prerenderingchange on document',
  ],
  pagereveal: ['pagereveal on window, capturing', 'pagereveal on window'],
};

/** What the handlers `listenFor` adds record as `events` are fired, each finding `held`. */
function recorded(events: readonly string[], held: string): string[] {
  return events.flatMap((type) => HANDLERS[type]).map((handler) => `${handler}: ${held}`);
}

/**
 * Listen, as a script added after the page mounted could, for each of
 * `events`: on the window and on the document, capturing and not. Each handler
 * records whether the tab's sessionStorage held a token and the history
 * password when it ran.
 */
function listenFor(events: readonly string[]): string[] {
  const seen: string[] = [];
  for (const type of events) {
    for (const [name, target] of [
      ['window', window],
      ['document', document],
    ] as const) {
      for (const capture of [true, false]) {
        target.addEventListener(
          type,
          () => {
            const held = [
              sessionStorage.getItem('access_token') ? 'token' : 'no token',
              sessionStorage.getItem('openinfra.history_password') ? 'password' : 'no password',
            ];
            seen.push(`${type} on ${name}${capture ? ', capturing' : ''}: ${held.join(', ')}`);
          },
          { capture, signal: testListeners.signal },
        );
      }
    }
  }
  return seen;
}

/**
 * What Chrome delivers to a page it restores once `pageshow` has run: a
 * `storage` event, fired at the window, for each change the tab's
 * sessionStorage saw while the page was cached, carrying the value the later
 * page wrote. And here one for localStorage: another tab's choice of theme.
 */
function storageChanges(): [Storage, string, string][] {
  return [
    [sessionStorage, 'access_token', 'token-from-a-later-page'],
    [sessionStorage, 'openinfra.history_password', 'shared-secret'],
    [localStorage, 'hybridinference-theme', 'dark'],
  ];
}

function deliverStorageEvents(): void {
  for (const [storageArea, key, newValue] of storageChanges()) {
    window.dispatchEvent(new StorageEvent('storage', { storageArea, key, newValue }));
  }
}

/** Every handler `listenForStorage` adds that a `storage` event runs, in the order it runs them. */
const STORAGE_HANDLERS = ['window, capturing', 'onstorage', 'window'];

/** What each of those handlers records of the change `[storageArea, key, newValue]`. */
function heard([storageArea, key, newValue]: [Storage, string, string]): string[] {
  const area = storageArea === sessionStorage ? 'session' : 'local';
  return STORAGE_HANDLERS.map((handler) => `${handler}: ${area} ${key}=${newValue}`);
}

/**
 * Listen, as a script added after the page mounted could, for `storage`
 * events: as the window's `onstorage`, on the window, capturing and not, and on
 * the document, which never hears one -- they are fired at the window. Each
 * handler records the event's storage area, key and new value.
 */
function listenForStorage(): string[] {
  const seen: string[] = [];
  const record = (handler: string) => (event: Event) => {
    const { storageArea, key, newValue } = event as StorageEvent;
    const area = storageArea === sessionStorage ? 'session' : 'local';
    seen.push(`${handler}: ${area} ${key}=${newValue}`);
  };
  // The body's `onstorage` is the window's, as in a browser; this environment
  // wires only the body's to the window. Set first: jsdom keeps the listener
  // behind it where the first test put it, so it runs before those below.
  (document.body as HTMLBodyElement).onstorage = record('onstorage');
  const { signal } = testListeners;
  window.addEventListener('storage', record('window, capturing'), { capture: true, signal });
  window.addEventListener('storage', record('window'), { signal });
  document.addEventListener('storage', record('document, capturing'), { capture: true, signal });
  document.addEventListener('storage', record('document'), { signal });
  return seen;
}

beforeEach(async () => {
  // What a document decides, and the session it holds, are module state: a
  // fresh pair of modules is a fresh document.
  vi.resetModules();
  ({ PublicAnalytics, isAnalyticsPath } = await import('./PublicAnalytics'));
  client = await import('@/lib/api/client');
  sessionStorage.clear();
  nav.pathname = '/';
  idle = [];
  address = { ...window.location, pathname: '/', reload: vi.fn() };
  vi.stubGlobal('location', address);
  vi.stubGlobal('requestIdleCallback', (callback: () => void) => idle.push(callback));
  vi.stubGlobal('cancelIdleCallback', (handle: number) => {
    idle[handle - 1] = () => undefined;
  });
  channels = [];
  vi.stubGlobal('BroadcastChannel', RecordedChannel);
  testListeners = new AbortController();
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  for (const script of document.querySelectorAll('script')) script.remove();
  testListeners.abort();
  for (const channel of channels) channel.close();
  (document.body as HTMLBodyElement).onstorage = null;
  for (const [type, listener, options] of windowListeners.mock.calls) {
    window.removeEventListener(type, listener, options);
  }
  windowListeners.mockClear();
});

describe('PublicAnalytics', () => {
  it('loads the counter on a public page for a visitor with no session', async () => {
    render(analytics());
    await settle();

    expect(counter()).not.toBeNull();
    // The page's policy runs no script without the response's nonce.
    expect(counter()?.nonce).toBe('n0nce');
    expect(window).toMatchObject({ sc_project: 12345, sc_invisible: 1, sc_security: 'key' });
  });

  it('waits for the page to load and the browser to go idle', () => {
    render(analytics());

    expect(counter()).toBeNull();
  });

  // A third-party script can read the access token and call /auth/refresh.
  it('never loads for a visitor who has a session', async () => {
    const { container } = render(analytics(false));
    await settle();

    expect(counter()).toBeNull();
    expect(container.innerHTML).not.toContain('statcounter');
  });

  it('never loads on the console, the account forms or a page with a token in its URL', async () => {
    for (const path of [
      '/dashboard',
      '/dashboard/admin/users',
      '/login',
      '/signup',
      '/forgot-password',
      '/reset-password',
      '/verify-email',
      '/authorize',
      '/chat',
    ]) {
      nav.pathname = path;
      address.pathname = path;
      const { container } = render(analytics());
      await settle();
      expect(counter(), path).toBeNull();
      expect(container.innerHTML, path).not.toContain('statcounter');
      cleanup();
    }
  });

  // It asks for the password to its fine history, and keeps it for the tab.
  it('never loads on the OpenInfra page', async () => {
    nav.pathname = '/openinfra';
    address.pathname = '/openinfra';
    const { container } = render(analytics());
    await settle();

    expect(counter()).toBeNull();
    expect(container.innerHTML).not.toContain('statcounter');
    expect(client.isDocumentKeptSignedOut()).toBe(false);
  });

  // The new document does not run the counter, so the password is never typed
  // into one that does.
  it('reloads the page when the visitor moves on to the OpenInfra page', () => {
    const { rerender } = render(analytics());

    navigate('/openinfra', rerender);

    expect(address.reload).toHaveBeenCalledOnce();
  });

  it('does not start on a public page reached from one where it could not load', async () => {
    nav.pathname = '/login';
    address.pathname = '/login';
    const { rerender } = render(analytics());

    navigate('/', rerender);
    await settle();

    expect(counter()).toBeNull();
  });

  // The visitor clicked "Sign in" before the page finished loading: the
  // counter must not arrive on the sign-in form.
  it('does not load once the visitor has left the public pages', async () => {
    const { rerender } = render(analytics());

    navigate('/login', rerender);
    await settle();

    expect(counter()).toBeNull();
  });

  it('loads on another public page the visitor moved to meanwhile', async () => {
    const { rerender } = render(analytics());

    navigate('/team', rerender);
    await settle();

    expect(counter()).not.toBeNull();
  });

  it('adds the counter once, however often the page draws', async () => {
    const { rerender } = render(analytics());
    navigate('/stats', rerender);
    navigate('/', rerender);
    await settle();

    expect(document.querySelectorAll(`script[src="${COUNTER_SRC}"]`)).toHaveLength(1);
  });

  // The console moves between pages without reloading, and a loaded script stays.
  it('reloads the page when the visitor leaves the public pages after it has loaded', async () => {
    const { rerender } = render(analytics());
    await settle();
    counter()?.dispatchEvent(new Event('load'));

    navigate('/team', rerender);
    expect(address.reload).not.toHaveBeenCalled();

    navigate('/login', rerender);
    expect(address.reload).toHaveBeenCalledOnce();
  });

  // The counter added but not yet run is on its way all the same.
  it('reloads the page when the visitor leaves before the counter has arrived', async () => {
    const { rerender } = render(analytics());
    await settle();
    expect(counter()).not.toBeNull();

    navigate('/login', rerender);

    expect(address.reload).toHaveBeenCalledOnce();
  });

  it('reloads the page when the visitor leaves before the counter was even added', () => {
    const { rerender } = render(analytics());

    navigate('/login', rerender);

    expect(address.reload).toHaveBeenCalledOnce();
  });

  it('never reloads a document that does not run it', () => {
    nav.pathname = '/login';
    address.pathname = '/login';
    const { rerender } = render(analytics());

    navigate('/', rerender);
    navigate('/dashboard', rerender);

    expect(address.reload).not.toHaveBeenCalled();
  });
});

describe('a document that runs the counter', () => {
  it('holds no session: the client mints and installs none', () => {
    render(analytics());

    expect(client.isDocumentKeptSignedOut()).toBe(true);
  });

  it('leaves the session alone in a document that does not run it', () => {
    client.setAccessToken(token('user-a'));

    render(analytics(false));

    expect(client.isDocumentKeptSignedOut()).toBe(false);
    expect(client.getAccessToken()).not.toBeNull();
  });

  // sessionStorage outlives the page that wrote it: a password given on
  // /openinfra earlier in this tab is still there when a counted page loads.
  it('holds no OpenInfra history password: it is gone before the counter is added', async () => {
    sessionStorage.setItem('openinfra.history_password', 'shared-secret');

    render(analytics());
    expect(sessionStorage.getItem('openinfra.history_password')).toBeNull();

    await settle();
    expect(counter()).not.toBeNull();
  });

  it('leaves the history password alone in a document that does not run it', async () => {
    sessionStorage.setItem('openinfra.history_password', 'shared-secret');
    nav.pathname = '/openinfra';
    address.pathname = '/openinfra';

    render(analytics());
    await settle();

    expect(sessionStorage.getItem('openinfra.history_password')).toBe('shared-secret');
  });

  // Back and forward can show a counted page again, its counter still in it,
  // from the browser's back-forward cache. The pages since then shared its
  // sessionStorage: one may have signed in, or been given the password.
  it('drops the token and the history password again when the browser shows it from its cache', async () => {
    render(analytics());
    await settle();
    sessionStorage.setItem('access_token', token('user-a'));
    sessionStorage.setItem('openinfra.history_password', 'shared-secret');

    window.dispatchEvent(Object.assign(new Event('pageshow'), { persisted: true }));

    expect(sessionStorage.getItem('access_token')).toBeNull();
    expect(sessionStorage.getItem('openinfra.history_password')).toBeNull();
    expect(client.getAccessToken()).toBeNull();
  });

  // Chrome fires resume and visibilitychange at a page it restores, before
  // pageshow, and pagereveal after. A handler the counter added for any of
  // them -- capturing or not, on the window or the document -- must find
  // neither value.
  it('drops them before any handler added after it mounted can read them', async () => {
    render(analytics());
    await settle();
    expect(counter()).not.toBeNull();
    const seen = listenFor(RESTORE);
    sessionStorage.setItem('access_token', token('user-a'));
    sessionStorage.setItem('openinfra.history_password', 'shared-secret');

    restoreFromCache();

    expect(seen).toEqual(recorded(RESTORE, 'no token, no password'));
    expect(client.getAccessToken()).toBeNull();
  });

  // Safari and Firefox fire no resume: visibilitychange is the first event a
  // page they restore hears, and a handler the counter added for it must find
  // neither value either.
  it('drops them before any handler can read them in a browser that fires no resume', async () => {
    render(analytics());
    await settle();
    expect(counter()).not.toBeNull();
    const seen = listenFor(RESTORE_WITHOUT_RESUME);
    sessionStorage.setItem('access_token', token('user-a'));
    sessionStorage.setItem('openinfra.history_password', 'shared-secret');

    restoreFromCache(RESTORE_WITHOUT_RESUME);

    expect(seen).toEqual(recorded(RESTORE_WITHOUT_RESUME, 'no token, no password'));
    expect(client.getAccessToken()).toBeNull();
  });

  // Chrome can prerender a counted page -- load and run it, hidden, before the
  // visitor asks for it -- against a copy of the tab's sessionStorage, which
  // its first render empties; the counter can be added meanwhile. Activating
  // the page puts the tab's own sessionStorage in that copy's place, with
  // whatever the tab kept there, after visibilitychange and just before
  // prerenderingchange. A handler the counter added for that, or for the
  // pagereveal that follows, must find neither value, and so must anything
  // that reads them later.
  it('drops them again when Chrome activates it after prerendering it', async () => {
    render(analytics());
    await settle();
    expect(counter()).not.toBeNull();
    const seen = listenFor(ACTIVATION);

    activatePrerender({
      access_token: token('user-a'),
      'openinfra.history_password': 'shared-secret',
    });

    expect(seen).toEqual(recorded(ACTIVATION, 'no token, no password'));
    expect(sessionStorage.getItem('access_token')).toBeNull();
    expect(sessionStorage.getItem('openinfra.history_password')).toBeNull();
    expect(client.getAccessToken()).toBeNull();
  });

  it.each([
    ['a visitor with a session', '/', false],
    ['the OpenInfra page', '/openinfra', true],
  ])(
    'leaves them alone when the browser shows a document that does not run it from its cache: %s',
    (_, path, signedOut) => {
      nav.pathname = path;
      address.pathname = path;
      render(analytics(signedOut));
      const seen = listenFor(RESTORE);
      sessionStorage.setItem('access_token', token('user-a'));
      sessionStorage.setItem('openinfra.history_password', 'shared-secret');

      restoreFromCache();

      expect(seen).toEqual(recorded(RESTORE, 'token, password'));
      expect(sessionStorage.getItem('access_token')).not.toBeNull();
      expect(sessionStorage.getItem('openinfra.history_password')).toBe('shared-secret');
      expect(client.getAccessToken()).not.toBeNull();
      expect(client.isDocumentKeptSignedOut()).toBe(false);
    },
  );

  // After pageshow Chrome delivers the storage events the tab's sessionStorage
  // raised while the page was cached, each with the value a later page wrote:
  // dropping the values does not take them off the events. A handler the
  // counter added must hear none of them; the theme's, in localStorage, it may.
  it('keeps the sessionStorage events a restore delivers from any handler added after it mounted', async () => {
    render(analytics());
    await settle();
    expect(counter()).not.toBeNull();
    const seen = listenForStorage();

    restoreFromCache();
    deliverStorageEvents();

    const [, , theme] = storageChanges();
    expect(seen).toEqual(heard(theme));
  });

  it.each([
    ['a visitor with a session', '/', false],
    ['the OpenInfra page', '/openinfra', true],
  ])(
    'leaves the storage events alone in a document that does not run it: %s',
    (_, path, signedOut) => {
      nav.pathname = path;
      address.pathname = path;
      render(analytics(signedOut));
      const seen = listenForStorage();

      restoreFromCache();
      deliverStorageEvents();

      expect(seen).toEqual(storageChanges().flatMap(heard));
    },
  );

  // Chrome evicts a page from its back-forward cache when a BroadcastChannel
  // message reaches it there, and the OpenInfra page sends one on this channel
  // when it keeps the history password for the tab: a counted page cached
  // meanwhile is loaded afresh, not shown again with the password in the tab.
  // The eviction is Chrome's own. What can be shown here is that the document
  // holds the channel open from its first render, before the counter is
  // added, and that such a message still reaches it once the counter is in.
  it('holds open, from its first render, the channel a kept password is announced on', async () => {
    render(analytics());
    expect(counter()).toBeNull();
    const held = channels.filter(({ name }) => name === 'hybridinference:tab-credentials');
    expect(held).toHaveLength(1);
    await settle();
    expect(counter()).not.toBeNull();
    const heard = new Promise<unknown>((resolve) => {
      held[0].addEventListener('message', (event) => resolve(event.data), { once: true });
    });

    // The OpenInfra page, keeping the password in another document.
    const openinfra = new Channel('hybridinference:tab-credentials');
    openinfra.postMessage(null);
    openinfra.close();

    await expect(heard).resolves.toBeNull();
  });

  // Every change of account remounts the pages, this component with them.
  it('is decided by the first page the document draws, not again on a remount', async () => {
    nav.pathname = '/login';
    address.pathname = '/login';
    render(analytics());
    cleanup();

    navigate('/', () => undefined);
    render(analytics());
    await settle();

    expect(counter()).toBeNull();
    expect(client.isDocumentKeptSignedOut()).toBe(false);
  });

  it('does not add the counter once the document is on its way out', async () => {
    render(analytics());

    // Signed in from another tab, say: the page reloads to take the session up.
    client.reloadDocument();
    await settle();

    expect(counter()).toBeNull();
    expect(address.reload).toHaveBeenCalledOnce();
  });
});

describe('isAnalyticsPath', () => {
  it('matches the public pages, with or without a trailing slash', () => {
    expect(isAnalyticsPath('/')).toBe(true);
    expect(isAnalyticsPath('/stats/')).toBe(true);
    // It asks for a password.
    expect(isAnalyticsPath('/openinfra')).toBe(false);
    expect(isAnalyticsPath('/openinfra/')).toBe(false);
    expect(isAnalyticsPath('/openinfra-old')).toBe(false);
    expect(isAnalyticsPath('/terms')).toBe(true);
    expect(isAnalyticsPath('/team')).toBe(true);
    expect(isAnalyticsPath('/teams')).toBe(false);
    expect(isAnalyticsPath(null)).toBe(false);
  });
});
