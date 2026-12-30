import {
  fetchWithAuth,
  getAccessToken,
  jsonOrThrow,
  resumeBrowserSession,
  safeFetch,
  setAccessToken,
  withSessionLock,
} from './client';
import { config } from '@/config/env';
import { APIError, ERROR_MESSAGES } from '@/lib/utils/errors';
import type { SsoProviderRef } from './sso';

const API_BASE = config.apiBase;

interface SignupRequest {
  email: string;
  password: string;
  user_name: string;
  use_case?: string;
  accepted_tos: boolean;
  /**
   * Consent to research participation and research data sharing. Required
   * while the deployment asks for it (`features.researchConsent`): the gateway
   * refuses a sign-up without it, and records it with the account.
   */
  research_consent?: boolean;
  turnstileToken?: string;
  /** A class or workshop's code: the account needs no approval. */
  join_code?: string;
}

export interface SignupResponse {
  message: string;
  email: string | null;
  phone?: string | null;
  user_id: string;
  requires_approval: boolean;
}

interface LoginRequest {
  /**
   * An email address, or the login name of an account created without one
   * (the first-run administrator). The field keeps its name on the wire: the
   * backend reads a value containing `@` as an email and anything else as a
   * login name.
   */
  email: string;
  password: string;
}

export interface LoginResponse {
  access_token: string;
  token_type: string;
  expires_in: number;
  user: {
    id: string;
    /** `null` for an account that signs in with a login name instead. */
    email: string | null;
    login_name?: string | null;
    phone?: string | null;
    phone_verified?: boolean;
    role: string;
    is_admin: boolean;
  };
}

export type PhoneCodePurpose =
  | 'signup'
  | 'login'
  | 'bind'
  | 'delete_account'
  | 'bind_email'
  | 'set_password';

interface PhoneSignupRequest {
  phone: string;
  code: string;
  user_name: string;
  use_case?: string;
  accepted_tos: true;
  /** As for the email sign-up: required while the deployment asks for it. */
  research_consent?: boolean;
}

export async function sendPhoneCode(data: {
  phone: string;
  purpose: PhoneCodePurpose;
  turnstileToken?: string;
}): Promise<{ message: string; retry_after: number }> {
  const { turnstileToken, ...rest } = data;
  const options: RequestInit = {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      ...rest,
      ...(turnstileToken ? { turnstile_token: turnstileToken } : {}),
    }),
    credentials: 'include',
  };
  // Every purpose but signing up and in acts on the signed-in account, so it
  // carries the account's token.
  const resp =
    data.purpose !== 'signup' && data.purpose !== 'login'
      ? await fetchWithAuth(API_BASE, '/auth/phone/code', options)
      : await safeFetch(`${API_BASE}/auth/phone/code`, options);
  return jsonOrThrow(resp);
}

export async function signupPhone(data: PhoneSignupRequest): Promise<SignupResponse> {
  const resp = await safeFetch(`${API_BASE}/auth/phone/signup`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(data),
    credentials: 'include',
  });
  return jsonOrThrow(resp);
}

export async function loginPhone(data: { phone: string; code: string }): Promise<LoginResponse> {
  // A sign-in rotates the browser's cookie, like a refresh.
  const resp = await withSessionLock(() =>
    safeFetch(`${API_BASE}/auth/phone/login`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(data),
      credentials: 'include',
    }),
  );
  const result = await jsonOrThrow<LoginResponse>(resp);
  setAccessToken(result.access_token);
  return result;
}

interface BindEmailResponse {
  message: string;
  email: string;
  email_verified: boolean;
}

/**
 * Bind or change the signed-in account's email. Its owner confirms with the
 * account's password, or a `bind_email` code when it has none; the address is
 * then proven by a link sent to it, which the account confirms signed in
 * (`confirmEmailBind`).
 */
export async function bindEmail(data: {
  email: string;
  password?: string;
  phone_code?: string;
}): Promise<BindEmailResponse> {
  const resp = await fetchWithAuth(API_BASE, '/auth/email/bind', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(data),
  });
  return jsonOrThrow(resp);
}

/**
 * Add the address of a link `bindEmail` sent to the signed-in account. Only the
 * account that asked for it may: the gateway refuses any other (409), and
 * opening the link adds nothing by itself.
 */
export async function confirmEmailBind(token: string): Promise<BindEmailResponse> {
  const resp = await fetchWithAuth(API_BASE, '/auth/email/bind/confirm', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ token }),
  });
  return jsonOrThrow(resp);
}

/**
 * Bind a mobile number to the signed-in account with a code sent to it. The
 * owner confirms with the account's `password`; an account without one
 * confirms at its identity provider first (`bind_phone`) and sends none.
 */
export async function bindPhone(data: {
  phone: string;
  code: string;
  password?: string;
}): Promise<{ message: string }> {
  const resp = await fetchWithAuth(API_BASE, '/auth/phone/bind', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(data),
  });
  return jsonOrThrow(resp);
}

/**
 * Remove the signed-in account's mobile number, confirmed with its `password`,
 * or, for a member of an organization, at its identity provider first
 * (`unbind_phone`). Every other session of the account is signed out. Refused
 * with 409 while the number is the account's only way to sign in.
 */
export async function unbindPhone(data: { password?: string }): Promise<{ message: string }> {
  const resp = await fetchWithAuth(API_BASE, '/auth/phone/unbind', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(data),
  });
  return jsonOrThrow(resp);
}

export async function signup(data: SignupRequest): Promise<SignupResponse> {
  const { turnstileToken, ...rest } = data;
  const body = {
    ...rest,
    ...(turnstileToken ? { turnstile_token: turnstileToken } : {}),
  };
  const resp = await safeFetch(`${API_BASE}/auth/signup`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
    credentials: 'include',
  });

  return jsonOrThrow<SignupResponse>(resp);
}

export async function login(data: LoginRequest): Promise<LoginResponse> {
  // A sign-in rotates the browser's cookie, like a refresh.
  const resp = await withSessionLock(() =>
    safeFetch(`${API_BASE}/auth/login`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(data),
      credentials: 'include',
    }),
  );

  const result = await jsonOrThrow<LoginResponse>(resp);
  setAccessToken(result.access_token);
  return result;
}

/**
 * Sign in with the session a redirect has already put in the browser's cookie:
 * the way back from an identity provider, which answers with a navigation and
 * so with no token. Resolves to the account's id, with its token installed.
 *
 * Throws when the browser holds no such session, or the gateway cannot say.
 */
export async function resumeSession(): Promise<string> {
  const userId = await resumeBrowserSession(API_BASE);
  if (!userId) throw new APIError('SESSION_NOT_FOUND', ERROR_MESSAGES.SESSION_NOT_FOUND);
  return userId;
}

/**
 * Sign the current account out of this browser.
 *
 * Done only on the server's word: an ok answer, or a 401 -- its session had
 * already ended, the way a refused token renewal says too. Anything else (a
 * 5xx while the gateway restarts, a 503 from a busy pool, a 429, no answer)
 * leaves the session and its 30-day cookie in place, so this throws and keeps
 * the token: the console goes on showing the account, and the caller says so
 * and lets the user try again.
 */
export async function logout(): Promise<void> {
  const token = getAccessToken();
  if (!token) return;

  let resp: Response;
  try {
    resp = await fetchWithAuth(API_BASE, '/auth/logout', {
      method: 'POST',
    });
  } catch (error) {
    // The session ended as its token was renewed; the client has let it go.
    if (error instanceof APIError && error.code === 'TOKEN_EXPIRED') return;
    throw error;
  }
  if (!resp.ok && resp.status !== 401) await jsonOrThrow(resp);
  setAccessToken(null);
}

/**
 * Delete the signed-in account. `confirm` is its sign-in identifier, typed by
 * its owner; an account with a password proves itself with it, a phone-only
 * account with a `delete_account` code. The response retires the browser's
 * cookie when no other account is signed in there.
 */
export async function deleteAccount(data: {
  confirm: string;
  password?: string;
  phone_code?: string;
}): Promise<{ message: string }> {
  // Like logout, not under the session lock: fetchWithAuth may refresh.
  const resp = await fetchWithAuth(API_BASE, '/auth/delete-account', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(data),
    credentials: 'include',
  });
  const result = await jsonOrThrow<{ message: string }>(resp);
  setAccessToken(null);
  return result;
}

/** One account signed in on this browser, as the account chooser shows it. */
export interface AccountSummary {
  id: string;
  email: string | null;
  login_name?: string | null;
  phone?: string | null;
  user_name?: string | null;
  role: string;
  /** The account the browser is using. */
  active: boolean;
  /** False once its session has ended: choosing it asks for its password again. */
  signed_in: boolean;
  /** Whether it may use the Cloud Agent; null when signed out or unknown. */
  agent_access?: boolean | null;
  /**
   * The identity provider an account without a password signs in through.
   * Signing it in again goes there, not to the password form.
   */
  sso_provider?: SsoProviderRef | null;
}

interface AccountsResponse {
  active_user_id: string | null;
  accounts: AccountSummary[];
  max_accounts: number;
}

/**
 * The accounts signed in on this browser. Needs only the cookie, no account.
 *
 * Under the session lock because the first answer to a cookie issued before
 * browser sessions existed replaces it.
 */
export async function listAccounts(): Promise<AccountsResponse> {
  const resp = await withSessionLock(() =>
    safeFetch(`${API_BASE}/auth/accounts`, { credentials: 'include' }),
  );
  return jsonOrThrow<AccountsResponse>(resp);
}

/**
 * Get a token for another account signed in on this browser, without a password.
 *
 * With `activate` (the default) it becomes the browser's account and this tab's
 * token. Without, the token is only returned — the consent page uses one to
 * sign the Cloud Agent in as an account the console is not showing.
 */
export async function switchAccount(
  userId: string,
  { activate = true }: { activate?: boolean } = {},
): Promise<LoginResponse> {
  const send = () =>
    safeFetch(`${API_BASE}/auth/switch`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ user_id: userId, activate }),
      credentials: 'include',
    });
  const resp = await (activate ? withSessionLock(send) : send());
  const result = await jsonOrThrow<LoginResponse>(resp);
  if (activate) setAccessToken(result.access_token);
  return result;
}

/** Sign one account out of this browser, whether or not its session is live. */
export async function removeAccount(userId: string): Promise<AccountsResponse> {
  const resp = await withSessionLock(() =>
    safeFetch(`${API_BASE}/auth/accounts/${encodeURIComponent(userId)}`, {
      method: 'DELETE',
      credentials: 'include',
    }),
  );
  return jsonOrThrow<AccountsResponse>(resp);
}

/**
 * Sign every account out of this browser. Like `logout`, only on the server's
 * word: a failure leaves the cookie, so it throws and keeps the token.
 */
export async function logoutAll(): Promise<void> {
  const resp = await withSessionLock(() =>
    safeFetch(`${API_BASE}/auth/logout-all`, { method: 'POST', credentials: 'include' }),
  );
  await jsonOrThrow(resp);
  setAccessToken(null);
}

/**
 * The account the Cloud Agent is signed in as in this browser.
 *
 * `null` when it has no session; `undefined` when that cannot be told — the
 * Agent served from another origin, or not answering — so a caller deciding
 * whether to end that session must assume it might be anyone's.
 */
export async function agentSessionUser(agentsUrl: string): Promise<string | null | undefined> {
  if (!agentsUrl) return null;
  try {
    const resp = await fetch(`${agentsUrl.replace(/\/+$/, '')}/api/v1/session/me`, {
      credentials: 'include',
      signal: AbortSignal.timeout(AGENT_LOGOUT_TIMEOUT_MS),
    });
    if (resp.status === 401) return null;
    if (!resp.ok) return undefined;
    const body = (await resp.json()) as { id?: unknown };
    return typeof body.id === 'string' ? body.id : undefined;
  } catch {
    return undefined;
  }
}

// Wait for 3s for request to complete
export const AGENT_LOGOUT_TIMEOUT_MS = 3_000;

export async function endAgentSession(agentsUrl: string): Promise<void> {
  if (!agentsUrl) return;
  try {
    await fetch(`${agentsUrl.replace(/\/+$/, '')}/api/v1/session/logout`, {
      method: 'POST',
      mode: 'no-cors',
      credentials: 'include',
      signal: AbortSignal.timeout(AGENT_LOGOUT_TIMEOUT_MS),
    });
  } catch {
    // Agent unreachable or timed out
  }
}

/**
 * The account that asked for an address, named by what it signs in with: its
 * email, else its login name, else the last four digits of its verified phone.
 */
export interface EmailBindAccount {
  kind: 'email' | 'login_name' | 'phone';
  value: string;
}

/** What a link `bindEmail` sent asks: to add `email` to `account`. */
export interface EmailBindLink {
  email: string;
  account?: EmailBindAccount | null;
}

export interface VerifyEmailResponse {
  message: string;
  email_verified?: boolean;
  /**
   * Set for a link that adds an address to an existing account: opening it
   * changed nothing, and that account confirms it with `confirmEmailBind`.
   */
  bind?: EmailBindLink | null;
  /**
   * The address a sign-up link verifies, when `describeVerificationLink` finds
   * it not yet followed: `verifyEmail` verifies it, once its owner asks.
   */
  email?: string | null;
}

/**
 * What a verification link does, changing nothing: what the page reads as it
 * loads, which a mail scanner may make it do.
 */
export async function describeVerificationLink(token: string): Promise<VerifyEmailResponse> {
  const resp = await safeFetch(`${API_BASE}/auth/verify-email/preview`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ token }),
    credentials: 'include',
  });

  return jsonOrThrow(resp);
}

/** Verify the address of a sign-up link: only when its owner asks for it. */
export async function verifyEmail(token: string): Promise<VerifyEmailResponse> {
  const resp = await safeFetch(`${API_BASE}/auth/verify-email`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ token }),
    credentials: 'include',
  });

  return jsonOrThrow(resp);
}

export async function forgotPassword(email: string): Promise<{ message: string }> {
  const resp = await safeFetch(`${API_BASE}/auth/forgot-password`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ email }),
    credentials: 'include',
  });

  return jsonOrThrow(resp);
}

export async function resetPassword(
  token: string,
  newPassword: string,
): Promise<{ message: string }> {
  const resp = await safeFetch(`${API_BASE}/auth/reset-password`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ token, new_password: newPassword }),
    credentials: 'include',
  });

  return jsonOrThrow(resp);
}

/** Give an account an application made its first password; the name it signs in with. */
export async function openAccount(token: string, password: string): Promise<string> {
  const resp = await safeFetch(`${API_BASE}/auth/open-account`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    // The page asks only after every confirmation about the terms was checked.
    body: JSON.stringify({ token, password, accepted_tos: true }),
    credentials: 'include',
  });
  return (await jsonOrThrow<{ login_name: string }>(resp)).login_name;
}

export async function resendVerification(email: string): Promise<{ message: string }> {
  const resp = await safeFetch(`${API_BASE}/auth/resend-verification`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ email }),
    credentials: 'include',
  });

  return jsonOrThrow(resp);
}
