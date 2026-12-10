// Error bodies for the setup and configuration endpoints, read literally.
//
// `jsonOrThrow` classifies a failure by matching words in its message, which
// suits the login and reset flows it was written for and misreads these
// endpoints: a configuration error such as "SLACK_BOT_TOKEN: invalid value"
// contains "invalid" and "token", so it would come back as INVALID_TOKEN and
// be shown as "Invalid or expired token". Here the message is the server's
// `detail`, verbatim, and the status code carries the meaning.

import { APIError, httpStatusToErrorCode } from '@/lib/utils/errors';

/** One FastAPI/pydantic validation error. */
interface ValidationItem {
  loc?: unknown;
  msg?: unknown;
}

interface ApiErrorDetail {
  /** A sentence to show; empty when the body had none. */
  message: string;
  /**
   * Validation messages by request field. From FastAPI's 422 `detail` list,
   * each has its reason; the gateway's own 422 names the fields only, so their
   * reason is `''` and the page supplies one.
   */
  fields: Record<string, string>;
}

function cleanValidationMessage(message: string): string {
  // Pydantic prefixes a validator's own message with its error type.
  return message.replace(/^(Value error|Assertion failed),\s*/i, '');
}

/** Where a value was in the request: the first part of a validation `loc`. */
const REQUEST_LOCATIONS = new Set(['body', 'query', 'path', 'header', 'cookie']);

/**
 * The fields named by the gateway's 422, which replaces FastAPI's body so a
 * submitted password is never echoed back: `"Invalid request: body.password,
 * body.login_name"` — each a `loc` joined with dots, and no reasons. `null`
 * for any other message. A form whose request goes through `jsonOrThrow`
 * reads its error's message with this to put the refusal on the field.
 */
export function gatewayValidationFields(message: string): string[] | null {
  const match = /^Invalid request: (.+)$/.exec(message.trim());
  if (!match) return null;
  const fields: string[] = [];
  for (const path of match[1].split(', ')) {
    const [location, ...rest] = path.split('.');
    if (!REQUEST_LOCATIONS.has(location)) return null;
    // The innermost name, as for a `detail` list: list indices are not fields.
    const field = rest.reverse().find((part) => part !== '' && !/^\d+$/.test(part));
    if (field !== undefined && !fields.includes(field)) fields.push(field);
  }
  return fields;
}

/** Read the `detail` of an error body: a string, or a list of field errors. */
export function describeErrorBody(body: unknown): ApiErrorDetail {
  const fields: Record<string, string> = {};
  if (!body || typeof body !== 'object') return { message: '', fields };

  const record = body as Record<string, unknown>;
  const detail = record.detail;
  if (typeof detail === 'string') return { message: detail, fields };

  if (Array.isArray(detail)) {
    const messages: string[] = [];
    for (const item of detail as ValidationItem[]) {
      if (!item || typeof item.msg !== 'string') continue;
      const message = cleanValidationMessage(item.msg);
      const loc = Array.isArray(item.loc) ? item.loc : [];
      const field = [...loc].reverse().find((part) => typeof part === 'string' && part !== 'body');
      if (typeof field === 'string' && !(field in fields)) fields[field] = message;
      messages.push(typeof field === 'string' ? `${field}: ${message}` : message);
    }
    return { message: messages.join('; '), fields };
  }

  // The gateway's typed errors: { error: { message, type, code } }.
  const error = record.error;
  if (error && typeof error === 'object') {
    const message = (error as Record<string, unknown>).message;
    if (typeof message === 'string') {
      for (const field of gatewayValidationFields(message) ?? []) fields[field] = '';
      return { message, fields };
    }
  }
  return { message: '', fields };
}

/**
 * The gateway's codes that the console answers instead of only showing:
 * `ADMIN_CONFIRMATION_REQUIRED` asks the signed-in administrator to confirm,
 * and the request is sent again with the answer.
 */
const ANSWERED_CODES = new Set(['ADMIN_CONFIRMATION_REQUIRED']);

/** The `error_code` of an error body, when the console answers it; otherwise null. */
function answeredCodeOf(body: unknown): string | null {
  if (!body || typeof body !== 'object') return null;
  const code = (body as Record<string, unknown>).error_code;
  return typeof code === 'string' && ANSWERED_CODES.has(code) ? code : null;
}

/**
 * Build the error for a failed response without second-guessing its message.
 *
 * The code is a plain function of the status, so `getErrorMessage` shows the
 * server's own sentence for every 4xx that has one (none of these codes are in
 * its table) and the curated text for a rate limit or an edge proxy's HTML
 * error page. Only a code the console answers (`ANSWERED_CODES`) is kept as
 * the gateway sent it; it is not in the table either.
 */
export async function apiErrorFromResponse(resp: Response): Promise<APIError> {
  let body: unknown;
  try {
    body = await resp.json();
  } catch {
    return new APIError(
      httpStatusToErrorCode(resp.status),
      `HTTP ${resp.status}: ${resp.statusText}`,
      resp.status,
    );
  }

  const { message, fields } = describeErrorBody(body);
  if (resp.status === 429) {
    return new APIError('RATE_LIMIT_EXCEEDED', message, resp.status);
  }
  if (!message) {
    return new APIError(
      httpStatusToErrorCode(resp.status),
      `HTTP ${resp.status}: ${resp.statusText}`,
      resp.status,
    );
  }
  const code =
    resp.status === 422 ? 'VALIDATION_ERROR' : (answeredCodeOf(body) ?? `HTTP_${resp.status}`);
  return new APIError(
    code,
    message,
    resp.status,
    Object.keys(fields).length > 0 ? { fields } : undefined,
  );
}

/** `resp.json()` for a success, `apiErrorFromResponse` otherwise. */
export async function readJson<T>(resp: Response): Promise<T> {
  if (!resp.ok) throw await apiErrorFromResponse(resp);
  return resp.json() as Promise<T>;
}
