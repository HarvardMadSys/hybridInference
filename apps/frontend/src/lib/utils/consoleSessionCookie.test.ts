import { afterEach, describe, expect, it, vi } from 'vitest';

import {
  consoleSessionCookieNames,
  scopeProxiedSetCookie,
  withoutConsoleSession,
} from './consoleSessionCookie';

afterEach(() => {
  vi.unstubAllEnvs();
});

// The gateway gives the session cookie the strongest prefix its own cookie
// settings allow (serving/auth/cookies.py), which the console cannot see.
describe('consoleSessionCookieNames', () => {
  it('lists the session cookie under every prefix the gateway may give it', () => {
    expect(consoleSessionCookieNames()).toEqual(
      new Set(['refresh_token', '__Host-refresh_token', '__Secure-refresh_token']),
    );
  });

  it("lists the configured name as written, and its stem's every spelling", () => {
    vi.stubEnv('REFRESH_TOKEN_COOKIE_NAME', '__secure-campus_session');

    expect(consoleSessionCookieNames()).toEqual(
      new Set([
        '__secure-campus_session',
        'campus_session',
        '__Host-campus_session',
        '__Secure-campus_session',
        'refresh_token',
        '__Host-refresh_token',
        '__Secure-refresh_token',
      ]),
    );
  });
});

describe('withoutConsoleSession', () => {
  it('drops the session cookie and keeps the rest', () => {
    expect(withoutConsoleSession('refresh_token=s; pga4_session=p')).toBe('pga4_session=p');
    expect(withoutConsoleSession('refresh_token=s')).toBeNull();
  });

  it('drops the session cookie under the prefix the gateway gave it', () => {
    expect(withoutConsoleSession('__Host-refresh_token=s; pga4_session=p')).toBe('pga4_session=p');
    expect(withoutConsoleSession('__Secure-refresh_token=s; agent=a')).toBe('agent=a');

    vi.stubEnv('REFRESH_TOKEN_COOKIE_NAME', 'campus_session');
    expect(withoutConsoleSession('__Host-campus_session=s; refresh_token=t; agent=a')).toBe(
      'agent=a',
    );
  });
});

describe('scopeProxiedSetCookie', () => {
  // pgAdmin and the agent app share the console's origin, so a cookie they set
  // under one of the console's names replaces the console's own.
  it('drops a cookie named like one the console owns', () => {
    for (const cookie of [
      'refresh_token=attacker; Path=/; HttpOnly',
      'REFRESH_TOKEN=attacker; Path=/auth',
      'refresh_token_device=x; Path=/auth',
      'hi_locale=zh-CN; Path=/',
      'refresh_token=; Max-Age=0; Path=/',
      '__Host-refresh_token=attacker; Path=/; Secure',
      '__host-REFRESH_TOKEN=attacker; Path=/; Secure',
      '__Secure-refresh_token=attacker; Path=/; Secure',
    ]) {
      expect(scopeProxiedSetCookie(cookie, '/pgadmin'), cookie).toBeNull();
    }
  });

  it('drops the deployment-scoped session and device cookies too', () => {
    vi.stubEnv('REFRESH_TOKEN_COOKIE_NAME', 'hybridinference_example_refresh');

    expect(scopeProxiedSetCookie('hybridinference_example_refresh=x', '/agents')).toBeNull();
    expect(scopeProxiedSetCookie('hybridinference_example_refresh_device=x', '/agents')).toBeNull();
    expect(scopeProxiedSetCookie('refresh_token=x', '/agents')).toBeNull();
  });

  // The gateway leaves a prefix off the names it derives: a __Host- cookie must
  // keep `Path=/`, and the device cookie lives on /auth.
  it('drops the device cookie of a prefixed session cookie, named without the prefix', () => {
    vi.stubEnv('REFRESH_TOKEN_COOKIE_NAME', '__Host-campus_session');

    expect(scopeProxiedSetCookie('__Host-campus_session=x; Path=/; Secure', '/agents')).toBeNull();
    expect(scopeProxiedSetCookie('campus_session_device=x; Path=/auth', '/agents')).toBeNull();
    expect(scopeProxiedSetCookie('refresh_token_device=x; Path=/auth', '/agents')).toBeNull();
    expect(withoutConsoleSession('__Host-campus_session=s; refresh_token=t; agent=a')).toBe(
      'agent=a',
    );
  });

  // Single sign-on's cookies take __Host- or __Secure- as the gateway's
  // settings allow, which the console cannot see, and a __Host- one lies on `/`,
  // where every request to the relayed apps carries it.
  it("keeps single sign-on's cookies from the apps behind the console", () => {
    vi.stubEnv('REFRESH_TOKEN_COOKIE_NAME', '__Host-campus_session');

    for (const name of [
      '__Host-campus_session_sso_flow_login',
      '__Secure-campus_session_sso_flow_reauth',
      'campus_session_sso_flow_link',
      '__Host-campus_session_sso_link',
      '__Host-refresh_token_sso_flow_login',
    ]) {
      expect(scopeProxiedSetCookie(`${name}=x; Path=/; Secure`, '/agents'), name).toBeNull();
      expect(withoutConsoleSession(`${name}=b; agent=a`), name).toBe('agent=a');
    }
  });

  it('drops a nameless cookie', () => {
    expect(scopeProxiedSetCookie('justavalue; Path=/', '/pgadmin')).toBeNull();
    expect(scopeProxiedSetCookie('=value; Path=/', '/pgadmin')).toBeNull();
  });

  it("narrows a cookie's path to the proxy prefix", () => {
    expect(
      scopeProxiedSetCookie('pga4_session=abc; Path=/; HttpOnly; SameSite=Lax', '/pgadmin'),
    ).toBe('pga4_session=abc; Path=/pgadmin; HttpOnly; SameSite=Lax');
    expect(scopeProxiedSetCookie('PGADMIN_LANGUAGE=en', '/pgadmin')).toBe(
      'PGADMIN_LANGUAGE=en; Path=/pgadmin',
    );
    expect(scopeProxiedSetCookie('x=1; Path=/auth', '/pgadmin')).toBe('x=1; Path=/pgadmin');
    expect(scopeProxiedSetCookie('x=1; Path=/pgadminx', '/pgadmin')).toBe('x=1; Path=/pgadmin');
  });

  it('keeps a path that already lies inside the prefix', () => {
    expect(scopeProxiedSetCookie('agent_session=one; Path=/agents; HttpOnly', '/agents')).toBe(
      'agent_session=one; Path=/agents; HttpOnly',
    );
    expect(scopeProxiedSetCookie('x=1; Path=/agents/jobs', '/agents')).toBe(
      'x=1; Path=/agents/jobs',
    );
  });

  it('applies the last Path, as a browser does', () => {
    expect(scopeProxiedSetCookie('x=1; Path=/agents; Path=/', '/agents')).toBe('x=1; Path=/agents');
  });

  it('removes Domain, so the cookie stays on this host', () => {
    expect(
      scopeProxiedSetCookie('x=1; Domain=.freeinference.org; Path=/pgadmin; Secure', '/pgadmin'),
    ).toBe('x=1; Path=/pgadmin; Secure');
  });

  // A browser rejects a __Host- cookie whose path is not `/`, so narrowing it
  // would sign the agent's users out instead of confining the cookie.
  it('leaves the path of a __Host- cookie alone', () => {
    expect(
      scopeProxiedSetCookie(
        '__Host-cloud_agent_session=agent; Path=/; Secure; HttpOnly; SameSite=Lax',
        '/agents',
      ),
    ).toBe('__Host-cloud_agent_session=agent; Path=/; Secure; HttpOnly; SameSite=Lax');
  });

  it('keeps expiry and the other attributes as they were', () => {
    expect(
      scopeProxiedSetCookie(
        'x=1; Expires=Wed, 21 Oct 2026 07:28:00 GMT; Max-Age=60; Secure; Partitioned',
        '/agents',
      ),
    ).toBe(
      'x=1; Path=/agents; Expires=Wed, 21 Oct 2026 07:28:00 GMT; Max-Age=60; Secure; Partitioned',
    );
  });
});
