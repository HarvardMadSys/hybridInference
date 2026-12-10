'use client';

import { usePathname } from 'next/navigation';
import { useEffect, useState } from 'react';
import {
  getAccessToken,
  isDocumentReloading,
  keepDocumentSignedOut,
  reloadDocument,
} from '@/lib/api/client';
import { holdCredentialChannel } from '@/lib/auth/tabCredentials';

/**
 * The public pages a visitor may be counted on: ones that hold no credential
 * and carry no token. The sign-in, sign-up and password pages are left out --
 * a form for a password, and a reset or verification token in the URL, which
 * the counter would report -- and so is everything behind a sign-in. So is
 * /openinfra, which asks for the password to its fine history and keeps it for
 * the tab: a counted page drops one kept earlier (`keepDocumentSignedOut`).
 */
const ANALYTICS_PATHS: ReadonlySet<string> = new Set(['/', '/terms', '/stats', '/team']);

export function isAnalyticsPath(pathname: string | null): boolean {
  if (!pathname) return false;
  return ANALYTICS_PATHS.has(pathname === '/' ? '/' : pathname.replace(/\/+$/, ''));
}

const COUNTER_SRC = 'https://www.statcounter.com/counter/counter.js';

// Whether this document runs the counter, decided by the first page it draws
// and kept until it is replaced: a remount -- every account change remounts
// the pages -- must not decide again on whatever page it lands. Browser only;
// on the server a module outlives the request it rendered.
let analyticsDocument: boolean | undefined;
// Once per document: the counter counts the page view it loads on.
let counterStarted = false;

/**
 * What a browser fires at a page it shows in the tab after keeping it hidden:
 * one it restores from its back-forward cache gets `resume` (Chromium browsers
 * only), `visibilitychange` and `pageshow`, in this order; one Chrome
 * prerendered gets `visibilitychange` and then `prerenderingchange` when it is
 * activated. `pagereveal` follows either, when the page is next rendered.
 */
const SHOWN_EVENTS = ['resume', 'visibilitychange', 'pageshow', 'prerenderingchange'] as const;

/**
 * Keep the token and the history password from the counter's handlers when
 * the browser shows this document after keeping it hidden, the counter perhaps
 * in it already:
 *
 * - from its back-forward cache. The pages the tab showed meanwhile shared its
 *   sessionStorage, and one may have signed in or been given the password.
 * - once Chrome activates it after prerendering it. Until then the page ran
 *   against a copy of the tab's sessionStorage, which its first render emptied
 *   of both; just before `prerenderingchange` Chrome puts the tab's own in that
 *   copy's place, with whatever the tab kept there.
 *
 * Both values are dropped again, on each of SHOWN_EVENTS. Waiting for
 * `pageshow` would be too late: Chrome fires `resume` and `visibilitychange`
 * first, and a handler the counter added for either would read both. On
 * activation both arrive after `visibilitychange`, just before
 * `prerenderingchange`. These listeners are added on window in the capture
 * phase, before the counter can be added: an event fired at the document
 * reaches them before any listener on it, and any listener the counter adds on
 * window comes after them, as does `pagereveal`. They drop both values on every
 * such event -- a counted document never keeps either itself, so a needless
 * drop costs nothing.
 *
 * Dropping them is not enough. After `pageshow` Chrome delivers the `storage`
 * events the tab's sessionStorage raised while the page was cached, and each
 * carries the value a later page wrote, whatever the storage holds by then. A
 * `storage` event is fired at the window and goes no further, and a capturing
 * listener there, added before the counter can be, stops every one for
 * sessionStorage before any listener the counter adds on window, or as
 * `onstorage`, sees it. A counted document has no use for them. Those for
 * localStorage, which carry the theme between tabs, pass.
 *
 * All of these last as long as the document, as the counter does once added.
 * They reach listeners on this window and its document only: a same-origin
 * frame the counter creates gets its own copy of every `storage` event, which
 * this page cannot stop. A timer or other task the counter scheduled before
 * the page was cached or activated runs when the browser chooses -- Chrome runs
 * one set as the page was hidden or frozen only after `resume`,
 * `visibilitychange` and `pageshow`, but that order is the browser's, not this
 * page's. So this is a backstop against handlers the counter adds, not against
 * a counter that tampers with the page, which can undo all of it. By default
 * Chrome restores no page served `no-store`, as the console's are, and it
 * evicts a cached page that a BroadcastChannel message reaches: every sign-in
 * sends one on the accounts channel (src/lib/auth/accountSync.ts), and keeping
 * the history password one on a channel this document holds open for the
 * purpose (src/lib/auth/tabCredentials.ts).
 */
function keepSignedOutWhenShown(): void {
  for (const type of SHOWN_EVENTS) {
    window.addEventListener(type, () => keepDocumentSignedOut(), { capture: true });
  }
  const tabStorage = window.sessionStorage;
  window.addEventListener(
    'storage',
    (event) => {
      if (event.storageArea === tabStorage) event.stopImmediatePropagation();
    },
    { capture: true },
  );
}

function decideDocument(signedOut: boolean, pathname: string | null): boolean {
  const eligible = signedOut && isAnalyticsPath(pathname);
  if (typeof window === 'undefined') return eligible;
  if (analyticsDocument === undefined) {
    analyticsDocument = eligible;
    // From the first render, which runs before any effect: before
    // AuthProvider's first look for a session, or anyone else's, and before
    // the counter can be added.
    if (eligible) {
      keepDocumentSignedOut();
      keepSignedOutWhenShown();
      holdCredentialChannel();
    }
  }
  return analyticsDocument;
}

/**
 * Run `start` once the page has loaded and the browser is idle, as
 * `next/script`'s `lazyOnload` does -- but cancellable, which that is not: a
 * lazy script it has scheduled is added whatever page the visitor is on by
 * then. Returns the cancel.
 */
function afterLoadWhenIdle(start: () => void): () => void {
  let cancelIdle: (() => void) | null = null;
  const schedule = () => {
    if (typeof window.requestIdleCallback === 'function') {
      const handle = window.requestIdleCallback(start);
      cancelIdle = () => window.cancelIdleCallback(handle);
    } else {
      const handle = window.setTimeout(start, 1);
      cancelIdle = () => window.clearTimeout(handle);
    }
  };
  if (document.readyState === 'complete') schedule();
  else window.addEventListener('load', schedule, { once: true });
  return () => {
    window.removeEventListener('load', schedule);
    cancelIdle?.();
  };
}

/**
 * Add StatCounter's script, with the settings it reads from the page. They are
 * set as values rather than written into an inline script, so nothing in them
 * can run.
 */
function startCounter(project: number, securityKey: string, nonce: string | undefined): void {
  if (counterStarted) return;
  counterStarted = true;
  Object.assign(window, { sc_project: project, sc_invisible: 1, sc_security: securityKey });
  const script = document.createElement('script');
  script.id = 'statcounter-loader';
  script.src = COUNTER_SRC;
  script.async = true;
  if (nonce) script.nonce = nonce;
  document.body.appendChild(script);
}

/**
 * The deployment's StatCounter, on the public pages only.
 *
 * A third-party script runs with everything the page can reach: the access
 * token in `sessionStorage`, and `/auth/refresh`, which mints a new one from the
 * session cookie. So it loads only in a document that began as a public page
 * for a visitor with no session (`signedOut`, from the request's cookies), and
 * that document never becomes a signed-in one (`keepDocumentSignedOut`):
 *
 * - it drops the token and the OpenInfra history password an earlier page in
 *   the tab may have left in `sessionStorage`. A later page in the tab may
 *   leave them there again while the browser keeps this document in its
 *   back-forward cache, and a document Chrome prerendered meets them only once
 *   it is activated, when the tab's sessionStorage takes the place of its copy.
 *   So when the browser shows it, the document drops them before any handler
 *   the counter added on its window or document for `resume`,
 *   `visibilitychange`, `pageshow` or `prerenderingchange` runs, and keeps from
 *   the counter's handlers on the window the `storage` events that carry them
 *   (keepSignedOutWhenShown). That is a backstop against handlers the counter
 *   adds, not against a counter that tampers with the page. A later page in
 *   the tab that keeps the password says so on a channel the document holds
 *   open (holdCredentialChannel), and Chrome then evicts the document from its
 *   cache rather than show it again;
 * - it mints no token and installs none: a sign-in answered anyway, or a
 *   session signed in from another tab, is taken up by reloading the page;
 * - leaving the public pages -- for the sign-in form, say -- reloads it too,
 *   whether or not the counter has arrived yet: the console moves between pages
 *   without reloading, and a script, once run, stays.
 *
 * The counter itself loads once the page has loaded and the browser is idle,
 * and only if the page is still a public one at that moment: a visitor quick to
 * click "Sign in" is on the sign-in form by then.
 */
export function PublicAnalytics({
  projectId,
  securityKey,
  nonce,
  signedOut,
}: {
  projectId: string;
  securityKey: string;
  nonce?: string;
  signedOut: boolean;
}) {
  const pathname = usePathname();
  // Decided once, for the page this document was served as.
  const [eligible] = useState(() => decideDocument(signedOut, pathname));

  useEffect(() => {
    if (eligible && !isAnalyticsPath(pathname)) reloadDocument();
  }, [eligible, pathname]);

  useEffect(() => {
    // A project id is a number; StatCounter counts nothing with anything else.
    const project = Number(projectId);
    if (!eligible || !Number.isSafeInteger(project) || project <= 0) return;
    return afterLoadWhenIdle(() => {
      // The document now, not the one this was scheduled in: by now it may be
      // on another page, on its way out, or -- against every rule above --
      // holding a token.
      if (isDocumentReloading() || !isAnalyticsPath(window.location.pathname)) return;
      if (getAccessToken()) return;
      startCounter(project, securityKey, nonce);
    });
  }, [eligible, projectId, securityKey, nonce]);

  if (!eligible || !isAnalyticsPath(pathname)) return null;

  return (
    <noscript>
      <div className="statcounter">
        <a title="Web Analytics" href="https://statcounter.com/" target="_blank" rel="noreferrer">
          {/* eslint-disable-next-line @next/next/no-img-element */}
          <img
            className="statcounter"
            src={`https://c.statcounter.com/${projectId}/0/${securityKey}/1/`}
            alt="Web Analytics"
            referrerPolicy="no-referrer-when-downgrade"
          />
        </a>
      </div>
    </noscript>
  );
}
