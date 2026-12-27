// Centralized HTTP client with auth handling and token refresh.

import { APIError, ERROR_MESSAGES, httpStatusToErrorCode } from '@/lib/utils/errors';

let accessToken: string | null = null;
// The refresh in flight, for the session it was started for.
let refreshing: { generation: number; promise: Promise<boolean> } | null = null;
// Bumped whenever this tab's session is replaced or ended from outside a
// refresh -- a sign-in, an account switch, a sign-out, an account change.
// Work started for an earlier session (a refresh, a retry, an upload) checks it
// before it acts, so it can neither install its old token over the new session,
// nor end the new session on a late 401, nor run again as the new account --
// even when the new session is the same account again (A, then B, then A).
let sessionGeneration = 0;
// Set once a refresh proves the browser's session now belongs to another
// account; cleared only by a sign-in in this tab. See refreshAccessToken.
let accountChanged = false;
// Set for the life of a document that runs a script the console does not
// control -- the deployment's analytics counter, on the public pages (see
// src/components/analytics/PublicAnalytics.tsx). That script can read whatever
// the page holds, so the document holds no session at all. See
// keepDocumentSignedOut.
let keptSignedOut = false;
// Set once this document has asked to be replaced. See reloadDocument.
let reloading = false;
// The generation notifyAuthExpired left behind. While it is still the current
// one, this tab's session ended on its own -- refused at a refresh -- rather
// than giving way to another; see sessionGoneError.
let expiredGeneration = -1;

// These events are ephemeral within one loaded console bundle, not persisted
// distribution state. Keeping a stable neutral name lets storageKeyPrefix be
// supplied entirely by runtime branding without coupling the API client to a
// build-time value.
export const AUTH_EXPIRED_EVENT = 'hybridinference:auth-expired';
export const ACCOUNT_CHANGED_EVENT = 'hybridinference:account-changed';

/** Web Lock every tab of this origin takes around a request that rotates the session cookie. */
const SESSION_LOCK = 'hybridinference:auth-refresh';
/** A refresh holds that lock for every tab, so a hung one must not hold it forever. */
const REFRESH_TIMEOUT_MS = 20_000;

// Wrap fetch so a genuine connectivity failure (DNS, offline, connection
// refused/reset) — which rejects with a TypeError before any response exists —
// surfaces as a NETWORK_ERROR APIError instead of a raw, unmapped TypeError.
// This is the ONLY path that should produce NETWORK_ERROR; once a response is
// received the connection is fine and errors are classified by status instead.
export async function safeFetch(input: string, init?: RequestInit): Promise<Response> {
  try {
    return await fetch(input, init);
  } catch (err) {
    if (err instanceof APIError) throw err;
    // An intentional abort (AbortController on unmount, debounced search, etc.)
    // isn't a connectivity failure — let it propagate so callers can ignore it
    // rather than surface "check your connection".
    if (err instanceof Error && err.name === 'AbortError') throw err;
    const message = err instanceof Error ? err.message : 'Network request failed';
    throw new APIError('NETWORK_ERROR', message);
  }
}

function notifyAuthExpired(): void {
  setAccessToken(null);
  expiredGeneration = sessionGeneration;
  if (typeof window !== 'undefined') {
    window.dispatchEvent(new Event(AUTH_EXPIRED_EVENT));
  }
}

/** Why a tab's account stopped being the browser's: another account, or none. */
export type AccountChangeReason = 'switched' | 'signed-out';

/**
 * Another tab moved the browser to a different account, or signed this one out.
 *
 * This tab still shows the previous account, so it sends nothing until it is
 * reloaded: a request made now would act as the new account on a page built
 * for the old one. The token is dropped so the reload starts from the cookie.
 * Dispatches `ACCOUNT_CHANGED_EVENT` with the reason as its `detail`.
 */
export function markAccountChanged(reason: AccountChangeReason): void {
  sessionGeneration += 1;
  accountChanged = true;
  accessToken = null;
  sessionStorage.removeItem('access_token');
  if (typeof window !== 'undefined') {
    window.dispatchEvent(new CustomEvent(ACCOUNT_CHANGED_EVENT, { detail: reason }));
  }
}

/**
 * Where /openinfra keeps, for the tab, the password to its fine history
 * (src/app/openinfra/GrainControl.tsx). The other credential, besides the
 * access token, that the console keeps in a tab's sessionStorage.
 */
export const OPENINFRA_HISTORY_PASSWORD_KEY = 'openinfra.history_password';

/**
 * Keep this document signed out until it is replaced.
 *
 * For a page that runs a third-party script. A token the tab still holds from
 * an earlier page is dropped, and so is the OpenInfra history password -- the
 * tab's sessionStorage outlives the page that wrote it. From now on the client
 * mints no token -- it never refreshes, so a request that needs a session is
 * refused unsent -- and installs none: a sign-in answered anyway reloads the
 * page, and its session starts in the new document. Nothing clears it; the
 * document ends instead.
 */
export function keepDocumentSignedOut(): void {
  keptSignedOut = true;
  sessionGeneration += 1;
  accessToken = null;
  sessionStorage.removeItem('access_token');
  sessionStorage.removeItem(OPENINFRA_HISTORY_PASSWORD_KEY);
}

export function isDocumentKeptSignedOut(): boolean {
  return keptSignedOut;
}

/**
 * Replace this document with a fresh load of its address, once however often
 * it is asked. The way a document kept signed out takes up a session: the new
 * document is rendered for it, and loads no third-party script.
 */
export function reloadDocument(): void {
  if (reloading) return;
  reloading = true;
  window.location.reload();
}

/** True once `reloadDocument` has been asked: this document is on its way out. */
export function isDocumentReloading(): boolean {
  return reloading;
}

function signedOutDocumentError(): APIError {
  return new APIError('SESSION_NOT_FOUND', ERROR_MESSAGES.SESSION_NOT_FOUND);
}

export function setAccessToken(token: string | null): void {
  if (token && keptSignedOut) {
    // The server has issued the session; this document must not hold it.
    reloadDocument();
    return;
  }
  // Only sign-in, account switch, setup and sign-out hand a session in or end
  // it here; a refresh of the same session installs its token itself.
  sessionGeneration += 1;
  accessToken = token;
  if (token) {
    // Only a sign-in in this tab hands a token in from outside; the account
    // this tab now shows is the one it chose.
    accountChanged = false;
    sessionStorage.setItem('access_token', token);
  } else {
    sessionStorage.removeItem('access_token');
  }
}

export function getAccessToken(): string | null {
  if (accessToken) return accessToken;
  const cached = sessionStorage.getItem('access_token');
  accessToken = cached;
  return accessToken;
}

function tokenPayload(token: string | null): Record<string, unknown> | null {
  if (!token) return null;
  try {
    const parts = token.split('.');
    if (parts.length !== 3) return null;
    const payload = JSON.parse(atob(parts[1].replace(/-/g, '+').replace(/_/g, '/')));
    return payload && typeof payload === 'object' ? payload : null;
  } catch {
    return null;
  }
}

function isAccessTokenExpired(token: string | null): boolean {
  const exp = tokenPayload(token)?.exp;
  if (typeof exp !== 'number') return true;
  // 30s skew to avoid races with server clock
  return exp * 1000 < Date.now() + 30_000;
}

/** The account a token was issued to, or null when it names none. */
function tokenSubject(token: string | null): string | null {
  const sub = tokenPayload(token)?.sub;
  return typeof sub === 'string' && sub ? sub : null;
}

/** The account this tab's token names -- expired or not -- or null without one. */
export function tokenAccount(): string | null {
  return tokenSubject(getAccessToken());
}

/**
 * Whether `error`, from a request that needed this tab's session, says the
 * session is gone -- refused (401, 403), ended or replaced -- rather than only
 * that the request failed: a 5xx, a 429, no answer at all.
 */
export function isSessionGone(error: unknown): boolean {
  if (!(error instanceof APIError)) return false;
  if (error.statusCode === 401 || error.statusCode === 403) return true;
  return ['ACCOUNT_CHANGED', 'TOKEN_EXPIRED', 'SESSION_NOT_FOUND'].includes(error.code);
}

/**
 * Run a request that rotates the session cookie with every other tab's held off.
 *
 * A refresh, a sign-in and an account switch each replace the shared cookie
 * and retire the value they were sent with. Two tabs doing so at once both send
 * the same value, and the one that lands second is refused and signed out.
 * Taking a lock across the origin makes the second wait until the first
 * response has replaced the cookie, so it sends the new one. Without Web Locks
 * the request runs as before. Not reentrant: `run` must not refresh.
 */
export async function withSessionLock<T>(run: () => Promise<T>): Promise<T> {
  if (typeof navigator === 'undefined' || !navigator.locks) return run();
  return await navigator.locks.request(SESSION_LOCK, run);
}

async function refreshAccessToken(apiBase: string): Promise<boolean> {
  if (accountChanged || keptSignedOut) return false;
  const generation = sessionGeneration;
  // A refresh already in flight for this same session answers this one too.
  if (refreshing && refreshing.generation === generation) return refreshing.promise;

  const entry = { generation, promise: Promise.resolve(false) };
  entry.promise = (async () => {
    try {
      return await withSessionLock(async () => {
        // Another session was installed meanwhile: this refresh is not for it.
        // Without Web Locks a sign-in or switch is not held off by the lock,
        // so this is checked again after every wait below.
        if (generation !== sessionGeneration) return false;
        // The account this tab is showing, read before the refresh can replace it.
        const shownSubject = tokenSubject(getAccessToken());
        const resp = await safeFetch(`${apiBase}/auth/refresh`, {
          method: 'POST',
          credentials: 'include',
          signal: AbortSignal.timeout(REFRESH_TIMEOUT_MS),
        });
        if (generation !== sessionGeneration) return false;
        if (resp.status === 401 || resp.status === 403) {
          // The server refused the session: it has ended.
          notifyAuthExpired();
          return false;
        }
        if (!resp.ok) {
          // Anything else says nothing about the session -- the gateway
          // restarting, its pool busy, a rate limit -- so the tab keeps it, and
          // the request that needed a token fails with an error it can retry.
          throw new APIError(
            httpStatusToErrorCode(resp.status),
            `HTTP ${resp.status}: ${resp.statusText}`,
            resp.status,
          );
        }
        const data = await resp.json();
        if (generation !== sessionGeneration) return false;
        const token = data?.access_token as string | undefined;
        if (!token) {
          notifyAuthExpired();
          return false;
        }
        // The refresh cookie is the browser's, not this tab's: after a sign-in
        // elsewhere it belongs to another account, and installing its token
        // would quietly turn this page into that account's.
        const refreshedSubject = tokenSubject(token);
        if (shownSubject && refreshedSubject && shownSubject !== refreshedSubject) {
          markAccountChanged('switched');
          return false;
        }
        accessToken = token;
        sessionStorage.setItem('access_token', token);
        return true;
      });
    } finally {
      // Clear the promise so future refreshes can proceed
      if (refreshing === entry) refreshing = null;
    }
  })();
  refreshing = entry;
  return entry.promise;
}

/**
 * Take up the session a redirect left in the browser's cookie.
 *
 * A sign-in that ends at an identity provider comes back by navigation: the
 * gateway sets the session cookie on a redirect, and no response ever hands
 * this tab a token. This asks for one the way a refresh does, but as the
 * sign-in it is: whatever token the tab still holds -- the account it showed
 * before it left for the provider -- is dropped first, so the answer is
 * installed for the account the cookie now names instead of being refused as
 * another tab's account change. A refresh already under way for the session
 * this replaces installs nothing, and one that starts meanwhile shares this
 * request.
 *
 * Resolves to the account the new token names, or to `null` when the browser
 * holds no session to take up. Throws when the gateway could not answer, and
 * then the tab holds the token it held before: with none, its next refresh
 * would install the cookie's account under a page that still shows the other.
 */
export async function resumeBrowserSession(apiBase: string): Promise<string | null> {
  if (keptSignedOut) {
    // As for a sign-in answered here: its session starts in a new document.
    reloadDocument();
    return null;
  }
  const held = getAccessToken();
  sessionGeneration += 1;
  const generation = sessionGeneration;
  accountChanged = false;
  accessToken = null;
  sessionStorage.removeItem('access_token');
  try {
    if (!(await refreshAccessToken(apiBase))) return null;
  } catch (error) {
    // Nothing was said about the session, so the tab is still the account it
    // showed. With its token back, a later refresh that names another account
    // is refused as an account change instead of being installed unnoticed.
    if (held && generation === sessionGeneration && !getAccessToken()) {
      accessToken = held;
      sessionStorage.setItem('access_token', held);
    }
    throw error;
  }
  return tokenSubject(getAccessToken());
}

function accountChangedError(): APIError {
  return new APIError('ACCOUNT_CHANGED', ERROR_MESSAGES.ACCOUNT_CHANGED);
}

/**
 * Why a request's session is gone: it ended on its own (a refresh was refused,
 * and nothing replaced it since), or another account or session took its place.
 */
function sessionGoneError(): APIError {
  if (!accountChanged && sessionGeneration === expiredGeneration && !getAccessToken()) {
    return new APIError('TOKEN_EXPIRED', ERROR_MESSAGES.TOKEN_EXPIRED, 401);
  }
  return accountChangedError();
}

/**
 * A request the gateway refused until this session gives a code from the
 * account's authenticator app (403 `TWO_FACTOR_REQUIRED`).
 */
export interface TwoFactorChallenge {
  /** Why a code is owed: `unverified`, `environment_changed` or `stale`. */
  reason: string;
}

/** Asks the person for a code and resolves to whether the session is now verified. */
type TwoFactorChallenger = (challenge: TwoFactorChallenge) => Promise<boolean>;

let twoFactorChallenger: TwoFactorChallenger | null = null;

/**
 * Install what answers a `TWO_FACTOR_REQUIRED` refusal -- the console's code
 * prompt -- or remove it with `null`. With none installed the refusal reaches
 * the caller as any other error.
 */
export function setTwoFactorChallenger(challenger: TwoFactorChallenger | null): void {
  twoFactorChallenger = challenger;
}

/** The path that gives the code: a refusal there is the answer, not another question. */
const TWO_FACTOR_VERIFY_PATH = '/auth/two-factor/verify';

async function twoFactorChallenge(
  resp: Response,
  input: string,
): Promise<TwoFactorChallenge | null> {
  if (resp.status !== 403 || input.startsWith(TWO_FACTOR_VERIFY_PATH)) return null;
  if (!(resp.headers.get('content-type') ?? '').includes('json')) return null;
  try {
    const data: unknown = await resp.clone().json();
    if (!data || typeof data !== 'object') return null;
    const { error_code: code, reason } = data as Record<string, unknown>;
    if (code !== 'TWO_FACTOR_REQUIRED') return null;
    return { reason: typeof reason === 'string' ? reason : 'unverified' };
  } catch {
    return null;
  }
}

/**
 * A request as this tab's session. One refused for want of an authenticator
 * code is sent once more after the person gives one; if they do not, the
 * refusal is returned as it came.
 */
export async function fetchWithAuth(
  apiBase: string,
  input: string,
  init: RequestInit = {},
): Promise<Response> {
  const generation = sessionGeneration;
  const resp = await sendWithSession(apiBase, input, init);
  if (!twoFactorChallenger) return resp;
  const challenge = await twoFactorChallenge(resp, input);
  if (!challenge) return resp;
  const verified = await twoFactorChallenger(challenge);
  if (!verified) return resp;
  // The code was given by whoever holds the session now; a request made for
  // an earlier one must not run again as them.
  if (accountChanged || generation !== sessionGeneration) throw sessionGoneError();
  return sendWithSession(apiBase, input, init);
}

async function sendWithSession(
  apiBase: string,
  input: string,
  init: RequestInit = {},
): Promise<Response> {
  if (accountChanged) throw accountChangedError();
  if (keptSignedOut) throw signedOutDocumentError();
  const generation = sessionGeneration;
  let token = getAccessToken();
  if (isAccessTokenExpired(token)) {
    await refreshAccessToken(apiBase);
    // Sending without a token now would earn a 401 whose retry runs as the
    // other account, the very switch the refresh just refused.
    if (accountChanged || generation !== sessionGeneration) throw sessionGoneError();
    token = getAccessToken();
  }

  const headers = new Headers(init.headers || {});
  if (token) headers.set('Authorization', `Bearer ${token}`);

  const resp = await safeFetch(`${apiBase}${input}`, {
    ...init,
    headers,
    credentials: 'include',
  });

  if (resp.status !== 401) return resp;
  // A 401 for a session that has since been replaced: refreshing now would
  // refresh the new session and send this request again as it.
  if (generation !== sessionGeneration) throw sessionGoneError();

  const refreshed = await refreshAccessToken(apiBase);
  if (accountChanged || generation !== sessionGeneration) throw sessionGoneError();
  if (!refreshed) {
    notifyAuthExpired();
    return resp;
  }

  const headersRetry = new Headers(init.headers || {});
  const newToken = getAccessToken();
  if (newToken) headersRetry.set('Authorization', `Bearer ${newToken}`);

  return safeFetch(`${apiBase}${input}`, {
    ...init,
    headers: headersRetry,
    credentials: 'include',
  });
}

/** Progress of an upload: bytes sent so far, of `total` (0 when unknown). */
export interface UploadProgress {
  loaded: number;
  total: number;
}

function xhrSend(
  url: string,
  body: XMLHttpRequestBodyInit,
  token: string | null,
  onProgress?: (progress: UploadProgress) => void,
  signal?: AbortSignal,
): Promise<Response> {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) {
      reject(new DOMException('The upload was cancelled.', 'AbortError'));
      return;
    }
    const xhr = new XMLHttpRequest();
    xhr.open('POST', url);
    xhr.withCredentials = true;
    if (token) xhr.setRequestHeader('Authorization', `Bearer ${token}`);
    xhr.upload.onprogress = (event) =>
      onProgress?.({ loaded: event.loaded, total: event.lengthComputable ? event.total : 0 });
    const abort = () => xhr.abort();
    signal?.addEventListener('abort', abort, { once: true });
    xhr.onload = () => {
      signal?.removeEventListener('abort', abort);
      resolve(
        new Response(xhr.responseText, {
          status: xhr.status,
          headers: { 'content-type': xhr.getResponseHeader('content-type') ?? 'application/json' },
        }),
      );
    };
    xhr.onerror = () => {
      signal?.removeEventListener('abort', abort);
      reject(new APIError('NETWORK_ERROR', 'Network request failed'));
    };
    xhr.onabort = () => {
      signal?.removeEventListener('abort', abort);
      reject(new DOMException('The upload was cancelled.', 'AbortError'));
    };
    xhr.send(body);
  });
}

/**
 * POST a body with upload progress, as `fetchWithAuth` sends any request.
 *
 * `fetch` reports no upload progress, so this sends through XHR; everything
 * about authentication is `fetchWithAuth`'s own: the same token, the same
 * refresh before an expired one and after a 401 (one retry, with the body sent
 * again), and the same refusal once this tab's account has changed -- so an
 * upload never lands in an account the page does not show. Cancelled through
 * `signal` (an `AbortError`).
 */
export async function uploadWithAuth(
  apiBase: string,
  input: string,
  body: XMLHttpRequestBodyInit,
  options: {
    /** The account the page that started the upload shows; nothing else may receive it. */
    expectedUserId: string;
    onProgress?: (progress: UploadProgress) => void;
    signal?: AbortSignal;
  },
): Promise<Response> {
  // The upload belongs to the account the page shows, not to whichever token
  // the tab holds now: a sign-in or switch installs the next account's token
  // before the page has moved to it. So the token must name that account
  // before anything is sent, after any refresh, before a retry and when the
  // answer arrives -- in the same session, with no session installed between.
  const expected = options.expectedUserId;
  const owns = () => !accountChanged && tokenSubject(getAccessToken()) === expected;
  if (accountChanged) throw accountChangedError();
  if (keptSignedOut) throw signedOutDocumentError();
  let token = getAccessToken();
  if (token && tokenSubject(token) !== expected) throw accountChangedError();
  if (isAccessTokenExpired(token)) {
    await refreshAccessToken(apiBase);
    token = getAccessToken();
  }
  if (!owns()) throw sessionGoneError();
  const generation = sessionGeneration;
  const same = () => owns() && generation === sessionGeneration;
  const url = `${apiBase}${input}`;
  const resp = await xhrSend(url, body, token, options.onProgress, options.signal);
  if (!same()) throw sessionGoneError();
  if (resp.status !== 401) return resp;
  const refreshed = await refreshAccessToken(apiBase);
  if (!same()) throw sessionGoneError();
  if (!refreshed) {
    notifyAuthExpired();
    return resp;
  }
  const retried = await xhrSend(url, body, getAccessToken(), options.onProgress, options.signal);
  if (!same()) throw sessionGoneError();
  return retried;
}

export async function jsonOrThrow<T>(resp: Response): Promise<T> {
  if (resp.ok) return resp.json() as Promise<T>;

  let errorData: unknown = null;
  try {
    errorData = await resp.json();
  } catch {
    // Body isn't JSON — typically an edge proxy / load balancer HTML error page,
    // not a connectivity failure (the response arrived). Classify by status so
    // the user sees a timeout / unavailable / server-error message instead of a
    // misleading "check your connection".
    throw new APIError(
      httpStatusToErrorCode(resp.status),
      `HTTP ${resp.status}: ${resp.statusText}`,
      resp.status,
    );
  }

  // Handle backend error format: { error: { type: "...", message: "...", code: 500 } }
  // or { detail: "..." } (FastAPI validation errors)
  let errorCode = 'UNKNOWN_ERROR';
  let errorMessage = '';
  let errorDetails: Record<string, unknown> | undefined;

  if (errorData && typeof errorData === 'object') {
    const data = errorData as Record<string, unknown>;

    if (data.error && typeof data.error === 'object') {
      // Backend error format: { error: { message: "...", type: "...", code: 400 } }
      const error = data.error as Record<string, unknown>;
      errorMessage = (error.message as string) || errorMessage;
      const lowerMessage = errorMessage.toLowerCase();

      // Extract error patterns from message
      if (
        lowerMessage.includes('reset link has already been used') ||
        (lowerMessage.includes('reset token') && lowerMessage.includes('used'))
      ) {
        errorCode = 'RESET_TOKEN_USED';
      } else if (lowerMessage.includes('reset link has expired')) {
        errorCode = 'RESET_TOKEN_EXPIRED';
      } else if (lowerMessage.includes('invalid or expired reset token')) {
        errorCode = 'RESET_TOKEN_INVALID';
      } else if (lowerMessage.includes('already been used')) {
        errorCode = 'TOKEN_ALREADY_USED';
      } else if (lowerMessage.includes('expired') && resp.status === 401) {
        // Only an expired session is a 401. A 400/503 about an expired SMS code
        // or verification link keeps its own message, which says what to do.
        errorCode = 'TOKEN_EXPIRED';
      } else if (lowerMessage.includes('invalid') && lowerMessage.includes('token')) {
        errorCode = 'INVALID_TOKEN';
      } else if (error.type === 'validation_error') {
        errorCode = 'VALIDATION_ERROR';
      } else if (resp.status === 409 && lowerMessage.includes('registration failed')) {
        // Sign-up's refusal of an address or number already taken, as the
        // gateway words it ("Registration failed. Please try again."). Any
        // other 409 keeps the gateway's sentence, which says which rule
        // refused: keys that expired, a name in use, a row that changed.
        errorCode = 'USER_ALREADY_EXISTS';
      } else if (resp.status === 409 && !errorMessage) {
        errorCode = 'CONFLICT';
      } else if (resp.status === 401) {
        errorCode = 'INVALID_CREDENTIALS';
      } else if (
        resp.status === 403 &&
        ((lowerMessage.includes('email') && lowerMessage.includes('not verified')) ||
          lowerMessage.includes('verify your email'))
      ) {
        // Only a genuine unverified-email 403 should drive the login page's
        // "resend verification" flow (mirrors the { detail } branch below).
        // Other typed 403s — suspended account, insufficient permissions,
        // plan/quota forbidden — must NOT be mislabeled as EMAIL_NOT_VERIFIED;
        // they fall through so their real message is surfaced verbatim.
        errorCode = 'EMAIL_NOT_VERIFIED';
      } else if (resp.status === 403 && lowerMessage.includes('suspend')) {
        errorCode = 'ACCOUNT_SUSPENDED';
      }
    } else if (data.detail) {
      // FastAPI validation error format: { detail: "..." }
      // or { detail: { message: "...", ... } }, as a spent quota's 429 is.
      const { message } = data.detail as { message?: unknown };
      const detail = typeof message === 'string' ? message : data.detail;
      errorMessage = typeof detail === 'string' ? detail : JSON.stringify(detail);
      const lowerMessage = errorMessage.toLowerCase();

      // Try to extract more specific error from detail message
      if (lowerMessage.includes('already registered')) {
        errorCode = 'USER_ALREADY_EXISTS';
      } else if (
        (lowerMessage.includes('email') && lowerMessage.includes('not verified')) ||
        lowerMessage.includes('verify your email')
      ) {
        // Login raises a plain HTTPException ({ detail: "Email not verified..." }),
        // not the typed { error: {...} } shape, so match on the message here so the
        // login page can offer a "resend verification email" action.
        errorCode = 'EMAIL_NOT_VERIFIED';
      } else if (
        lowerMessage.includes('reset link has already been used') ||
        (lowerMessage.includes('reset token') && lowerMessage.includes('used'))
      ) {
        errorCode = 'RESET_TOKEN_USED';
      } else if (lowerMessage.includes('reset link has expired')) {
        errorCode = 'RESET_TOKEN_EXPIRED';
      } else if (lowerMessage.includes('invalid or expired reset token')) {
        errorCode = 'RESET_TOKEN_INVALID';
      } else if (lowerMessage.includes('already been used')) {
        errorCode = 'TOKEN_ALREADY_USED';
      } else if (lowerMessage.includes('expired') && resp.status === 401) {
        errorCode = 'TOKEN_EXPIRED';
      } else if (lowerMessage.includes('invalid') && lowerMessage.includes('token')) {
        errorCode = 'INVALID_TOKEN';
      } else if (lowerMessage.includes('password') && lowerMessage.includes('characters')) {
        errorCode = 'WEAK_PASSWORD';
      } else if (lowerMessage.includes('invalid email or password')) {
        errorCode = 'INVALID_CREDENTIALS';
      }
      // If no specific pattern matched, use the detail message directly
      // Don't force it into a predefined error code -- unless the body names
      // its own (the two-factor refusals carry `detail` and `error_code`).
      if (errorCode === 'UNKNOWN_ERROR' && typeof data.error_code === 'string') {
        errorCode = data.error_code;
      }
    } else if (data.error_code && typeof data.error_code === 'string') {
      // Legacy format
      errorCode = data.error_code;
      errorMessage = (data.message as string) || errorMessage;
      // Carry the admin-authored suspension message (ACCOUNT_SUSPENDED) so the
      // login page can show it in place of the generic suspended text.
      if (typeof data.suspension_message === 'string' && data.suspension_message) {
        errorDetails = { suspension_message: data.suspension_message };
      }
    }
  }

  // A refused password sign-in for an address that an organization's single
  // sign-on answers for says where to sign in. It depends on the domain of the
  // address only, so it says nothing of an account.
  const ssoSignIn = ssoSignInOf(errorData);
  if (ssoSignIn) errorDetails = { ...errorDetails, sso_sign_in: ssoSignIn };
  // A refusal that the console tells apart by its code, not by its sentence.
  const refusal = resp.status === 409 ? conflictCodeOf(errorData) : null;
  if (refusal) errorDetails = { ...errorDetails, refusal };

  throw new APIError(errorCode, errorMessage, resp.status, errorDetails);
}

/**
 * The reason a 409 names in `error.type` of its body (`{ error: { type,
 * message, code } }`), as the single sign-on and organization refusals of the
 * gateway do: two refusals of one status are told apart by it, not by their
 * sentence, which may change.
 */
function conflictCodeOf(body: unknown): string | null {
  if (!body || typeof body !== 'object') return null;
  const error = (body as Record<string, unknown>).error;
  if (!error || typeof error !== 'object') return null;
  const type = (error as Record<string, unknown>).type;
  return typeof type === 'string' && type ? type : null;
}

/** The `sso_sign_in` of an error body: the name of the provider to sign in through. */
function ssoSignInOf(body: unknown): { provider_name: string } | null {
  if (!body || typeof body !== 'object') return null;
  const field = (body as Record<string, unknown>).sso_sign_in;
  if (!field || typeof field !== 'object') return null;
  const name = (field as Record<string, unknown>).provider_name;
  return typeof name === 'string' && name ? { provider_name: name } : null;
}
