export const ERROR_MESSAGES: Record<string, string> = {
  // Authentication errors
  USER_ALREADY_EXISTS: 'This email is already registered',
  WEAK_PASSWORD: 'Password must be at least 8 characters with uppercase, lowercase, and numbers',
  INVALID_CREDENTIALS: 'Invalid email or password',
  EMAIL_NOT_VERIFIED: 'Please verify your email first',
  ACCOUNT_SUSPENDED: 'Account has been suspended. Please contact support',
  TOKEN_EXPIRED: 'Session has expired. Please login again',
  INVALID_TOKEN: 'Invalid or expired token',
  TOKEN_ALREADY_USED: 'This verification link has already been used',
  RESET_TOKEN_EXPIRED: 'This password reset link has expired. Please request a new one',
  RESET_TOKEN_INVALID: 'This password reset link is invalid. Please request a new one',
  RESET_TOKEN_USED: 'This password reset link has already been used. Please request a new one',
  SESSION_NOT_FOUND: 'Session not found. Please login again',
  SESSION_REVOKED: 'Session has been revoked',
  ACCOUNT_CHANGED: 'You signed in to another account in a different tab. Reload to continue',

  // API Key errors
  DUPLICATE_API_KEY: 'You already have an active API key',
  API_KEY_NOT_FOUND: 'API key not found',

  // Quota errors
  QUOTA_EXCEEDED: 'Daily usage quota exceeded',

  // Rate limiting
  RATE_LIMIT_EXCEEDED: 'Too many requests. Please try again later',

  // A 409 that gives no reason of its own
  CONFLICT: 'This conflicts with the current state. Please reload and try again',

  // Network errors
  NETWORK_ERROR: 'Network error. Please check your connection',
  TIMEOUT_ERROR: 'Request timeout. Please try again',
  SERVICE_UNAVAILABLE: 'Service temporarily unavailable. Please try again shortly',
  SERVER_ERROR: 'Server error. Please try again in a moment',

  // Default
  UNKNOWN_ERROR: 'An unknown error occurred. Please try again',
};

// Map an HTTP status to a curated error code for responses whose body is not
// JSON (typically an edge proxy / load balancer HTML error page rather than a
// structured backend error). NETWORK_ERROR is deliberately NOT used here: a
// response arrived, so the connection is fine — that code is reserved for true
// fetch() rejections (see safeFetch in lib/api/client.ts).
const TIMEOUT_STATUSES = new Set([408, 504, 522, 524, 598]);
const UNAVAILABLE_STATUSES = new Set([502, 503, 521, 523]);

export function httpStatusToErrorCode(status: number): string {
  if (status === 429) return 'RATE_LIMIT_EXCEEDED';
  if (TIMEOUT_STATUSES.has(status)) return 'TIMEOUT_ERROR';
  if (UNAVAILABLE_STATUSES.has(status)) return 'SERVICE_UNAVAILABLE';
  if (status >= 500) return 'SERVER_ERROR';
  // Non-JSON 4xx (e.g. a 413/404 HTML page): keep the raw HTTP context.
  return 'UNKNOWN_ERROR';
}

export function getErrorMessage(error: unknown): string {
  if (error instanceof APIError) {
    if (error.code && error.code !== 'UNKNOWN_ERROR' && ERROR_MESSAGES[error.code]) {
      return ERROR_MESSAGES[error.code];
    }
    return error.message || ERROR_MESSAGES.UNKNOWN_ERROR;
  }

  if (error instanceof Error) {
    const errorWithCode = error as Error & { code?: string };
    if (
      errorWithCode.code &&
      errorWithCode.code !== 'UNKNOWN_ERROR' &&
      ERROR_MESSAGES[errorWithCode.code]
    ) {
      return ERROR_MESSAGES[errorWithCode.code];
    }
    return error.message || ERROR_MESSAGES.UNKNOWN_ERROR;
  }

  return ERROR_MESSAGES.UNKNOWN_ERROR;
}

export class APIError extends Error {
  constructor(
    public code: string,
    message: string,
    public statusCode?: number,
    public details?: Record<string, unknown>,
  ) {
    super(message);
    this.name = 'APIError';
  }
}

/**
 * The code of a refusal that the gateway sends beside its sentence
 * (`error.type` of a 409's body), or null. A sentence can change, or be
 * translated; the code stays.
 */
export function refusalCode(error: unknown): string | null {
  if (!(error instanceof APIError)) return null;
  const code = error.details?.refusal;
  return typeof code === 'string' ? code : null;
}

/**
 * The gateway's own sentence for a 409, or null. It says which rule refused
 * (a number already bound, the account's only way in), where the console's
 * text for sign-up's conflict reads "already registered".
 */
export function conflictMessage(error: unknown): string | null {
  return error instanceof APIError && error.statusCode === 409 && error.message
    ? error.message
    : null;
}
