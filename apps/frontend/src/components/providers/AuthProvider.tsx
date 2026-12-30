'use client';

import { useQueryClient } from '@tanstack/react-query';
import {
  Fragment,
  createContext,
  useCallback,
  useContext,
  useEffect,
  useRef,
  useState,
} from 'react';
import { AccountChangedNotice } from '@/components/features/auth/AccountChangedNotice';
import {
  agentSessionUser,
  deleteAccount as deleteAccountApi,
  endAgentSession,
  listAccounts,
  login as loginApi,
  loginPhone as loginPhoneApi,
  logout as logoutApi,
  logoutAll as logoutAllApi,
  removeAccount as removeAccountApi,
  resumeSession as resumeSessionApi,
  switchAccount as switchAccountApi,
  type AccountSummary,
} from '@/lib/api/auth';
import {
  ACCOUNT_CHANGED_EVENT,
  AUTH_EXPIRED_EVENT,
  isDocumentKeptSignedOut,
  isSessionGone,
  markAccountChanged,
  reloadDocument,
  setAccessToken,
  tokenAccount,
  type AccountChangeReason,
} from '@/lib/api/client';
import { announceAccounts, listenForAccounts } from '@/lib/auth/accountSync';
import type { OrganizationRef } from '@/lib/api/organization';
import type { SsoProviderRef } from '@/lib/api/sso';
import { getMe } from '@/lib/api/user';
import type { AccountLocaleChoice } from '@/lib/i18n/choice';
import { AccountToastContext, type AccountToastScope } from '@/lib/hooks/useAccountToast';
import { useSiteConfig } from './SiteConfigProvider';
import { clearToasts } from './ToastProvider';

/**
 * Exported because the host facade re-exports them: a distribution's UI reads
 * `useAuth().state` to choose between "Log in" and "Console", and a module
 * author should not have to redeclare the shape to type a prop.
 */
export interface AuthUser {
  id: string;
  /**
   * `null` for an account that signs in with a login name instead — the
   * first-run administrator. Display a user through `userDisplayName` /
   * `userAccountLabel` (`@/lib/utils/userLabel`) rather than this field.
   */
  email: string | null;
  /**
   * Whether the owner of `email` proved it, by a link mailed to it. An
   * account that signed up while the deployment did not require it can sign
   * in without; what trusts the address (such as ADMIN_EMAILS) waits for it.
   */
  email_verified?: boolean;
  login_name?: string | null;
  phone?: string | null;
  phone_verified?: boolean;
  has_password?: boolean;
  user_name?: string | null;
  avatar_url?: string | null;
  role: string;
  is_admin: boolean;
  /** The interface language this account last chose; `null` when it never chose. */
  locale?: AccountLocaleChoice | null;
  /**
   * The identity provider this account confirms sensitive actions through:
   * set only when it has no password and no verified phone to confirm with.
   */
  sso_reauth_provider?: SsoProviderRef | null;
  /**
   * The organization this account is a member of, and its role there. The
   * organization console is offered to its administrators (`role: 'admin'`);
   * the gateway decides who may read it.
   */
  organization?: OrganizationRef | null;
  /** The account signs in through single sign-on only, and has no password to set. */
  sso_only?: boolean;
  /**
   * The deployment asks for research consent and this account has not given
   * it: the console shows the research terms before its pages, Admin
   * excepted, until it agrees or signs out.
   */
  research_consent_required?: boolean;
  /**
   * Whether the gateway lets this account use the Playground (its
   * `playground_min_role` setting). Read it through `mayUsePlayground`.
   */
  playground_access?: boolean | null;
  /** When the account was created (ISO 8601), as `/user/me` says. */
  created_at?: string;
}

export interface AuthState {
  isAuthenticated: boolean;
  loading: boolean;
  user: AuthUser | null;
}

interface AuthContextValue {
  state: AuthState;
  /**
   * `identifier` is an email address or a login name; see `LoginRequest`.
   *
   * `keepPage` is for a page that signs in partway through its own work and
   * holds nothing of the account it takes over from: while the browser is still
   * on it, it keeps its state through the change of account.
   */
  login: (identifier: string, password: string, options?: { keepPage?: boolean }) => Promise<void>;
  /**
   * Take over a session the backend issued outside `login()`: first-run setup
   * answers with the same body and refresh cookie as a login, so the new
   * administrator is signed in by the request that created the account.
   */
  adoptSession: (accessToken: string) => Promise<void>;
  /**
   * Finish a sign-in whose session a redirect set: the way back from an
   * identity provider. The cookie is already the new account's; this gets its
   * token and starts the session as `login()` does. Throws, and signs nobody
   * in, when the browser holds no such session.
   */
  completeExternalSignIn: () => Promise<void>;
  loginPhone: (phone: string, code: string) => Promise<void>;
  /** Sign the current account out of this browser; its other accounts stay. */
  logout: () => Promise<void>;
  /** Reads the profile again. Resolves to whether it was read: `false` leaves the profile as it was. */
  refreshUser: () => Promise<boolean>;
  /** The accounts signed in on this browser, for the account chooser and menu. */
  accounts: AccountSummary[];
  /** How many accounts one browser may hold. */
  maxAccounts: number;
  /** False until the first account listing has answered, or failed. */
  accountsReady: boolean;
  refreshAccounts: () => Promise<void>;
  /** Make another signed-in account this browser's, without a password. */
  switchAccount: (userId: string) => Promise<void>;
  /** Sign one account out of this browser, the current one included. */
  removeAccount: (userId: string) => Promise<void>;
  logoutAll: () => Promise<void>;
  /**
   * Delete the current account, then leave it signed out like `logout`. A
   * refused request (wrong password, wrong confirmation) throws and changes
   * nothing.
   */
  deleteAccount: (data: {
    confirm: string;
    password?: string;
    phoneCode?: string;
  }) => Promise<void>;
}

const ROLE_RANK: Record<string, number> = {
  free: 0,
  pro: 1,
  internal: 2,
  admin: 3,
};

export function hasRole(userRole: string | undefined, required: string): boolean {
  if (!(required in ROLE_RANK)) return false;
  return (ROLE_RANK[userRole ?? 'free'] ?? 0) >= ROLE_RANK[required];
}

/**
 * Whether to offer the Playground to `user`: what the gateway says, or the
 * internal role for a gateway that does not say (an older one).
 */
export function mayUsePlayground(user: AuthUser | null | undefined): boolean {
  return user?.playground_access ?? hasRole(user?.role, 'internal');
}

const AuthContext = createContext<AuthContextValue | null>(null);

export function AuthProvider({ children }: { children: React.ReactNode }) {
  const { agentsUrl } = useSiteConfig();
  const queryClient = useQueryClient();
  const accountRevision = useRef(0);
  const toastScopeRef = useRef<AccountToastScope>({ userId: null, active: true });
  const [toastScope, setToastScope] = useState(toastScopeRef.current);
  const invalidateAccountToasts = useCallback(() => {
    accountRevision.current += 1;
    toastScopeRef.current.active = false;
    clearToasts();
  }, []);
  const activateAccountToasts = useCallback(
    (userId: string) => {
      const previous = toastScopeRef.current;
      if (previous.active && previous.userId === userId) return;
      invalidateAccountToasts();
      const next = { userId, active: true };
      toastScopeRef.current = next;
      setToastScope(next);
    },
    [invalidateAccountToasts],
  );
  const [state, setState] = useState<AuthState>({
    isAuthenticated: false,
    loading: true,
    user: null,
  });
  const [accountChanged, setAccountChanged] = useState<AccountChangeReason | null>(null);
  // The account the pages below were built for, and a count bumped whenever it
  // gives way to another account or to nobody. The pages are keyed on the
  // count: clearing the query cache drops what they fetched, but not what they
  // hold themselves — the key a form just created, a playground conversation.
  // Settled here, during render, so no page ever draws for the new account
  // with the previous one's state.
  const [pageOwner, setPageOwner] = useState<{ id: string | null; generation: number }>({
    id: null,
    generation: 0,
  });
  const shownId = state.user?.id ?? null;
  if (pageOwner.id !== shownId) {
    setPageOwner({
      id: shownId,
      // From nobody to someone keeps the page: a signed-out page holds nothing
      // of an account, and the sign-in form is still finishing its request.
      generation: pageOwner.id === null ? pageOwner.generation : pageOwner.generation + 1,
    });
  }
  const [accounts, setAccounts] = useState<AccountSummary[]>([]);
  const [maxAccounts, setMaxAccounts] = useState(5);
  const [accountsReady, setAccountsReady] = useState(false);
  // Read by the cross-tab listener, which is installed once.
  const userIdRef = useRef<string | null>(null);
  const accountsRef = useRef<AccountSummary[]>([]);
  userIdRef.current = state.user?.id ?? null;
  accountsRef.current = accounts;

  // `keptPath` is the page that asked `login()` to keep it, if one did.
  const readUser = useCallback(
    async (keptPath: string | null) => {
      const revision = accountRevision.current;
      const settlePage = (id: string | null) => {
        if (keptPath === null || keptPath !== window.location.pathname) return;
        setPageOwner((owner) => ({ ...owner, id }));
      };
      try {
        const me = await getMe();
        // An earlier profile request must not reactivate an account that left
        // while it was in flight (including an other-tab account-change notice).
        if (revision !== accountRevision.current) return false;
        activateAccountToasts(me.id);
        settlePage(me.id);
        setState({
          isAuthenticated: true,
          loading: false,
          user: {
            id: me.id,
            email: me.email ?? null,
            email_verified: me.email_verified,
            login_name: me.login_name ?? null,
            phone: me.phone,
            phone_verified: me.phone_verified,
            has_password: me.has_password,
            user_name: me.user_name,
            avatar_url: me.avatar_url ?? null,
            role: me.role || 'free',
            is_admin: me.is_admin,
            locale: me.locale ?? null,
            sso_reauth_provider: me.sso_reauth_provider ?? null,
            organization: me.organization,
            sso_only: me.sso_only,
            research_consent_required: me.research_consent_required,
            playground_access: me.playground_access,
            created_at: me.created_at,
          },
        });
        return true;
      } catch (error) {
        if (revision !== accountRevision.current) return false;
        // A failure that says nothing about the session -- the gateway down or
        // busy, a 429 -- keeps the account this tab shows, while its token still
        // names that account (a switch has already installed the next one's).
        const shown = userIdRef.current;
        if (shown && shown === tokenAccount() && !isSessionGone(error)) return false;
        invalidateAccountToasts();
        settlePage(null);
        setState({ isAuthenticated: false, loading: false, user: null });
        return false;
      }
    },
    [activateAccountToasts, invalidateAccountToasts],
  );
  const refreshUser = useCallback(() => readUser(null), [readUser]);

  // The listing as it was read, for a caller that decides on it at once; null
  // when it could not be read.
  const loadAccounts = useCallback(async () => {
    try {
      const listing = await listAccounts();
      setAccounts(listing.accounts);
      setMaxAccounts(listing.max_accounts);
      return listing;
    } catch {
      // The chooser is a convenience; signing in with a password still works.
      return null;
    } finally {
      setAccountsReady(true);
    }
  }, []);

  const refreshAccounts = useCallback(async () => {
    await loadAccounts();
  }, [loadAccounts]);

  useEffect(() => {
    // In turn, not at once: both can replace a cookie issued before browser
    // sessions existed, and each would replace it differently.
    refreshUser()
      .then(() => refreshAccounts())
      .catch((error) => {
        console.error('Failed to refresh user:', error);
      });
  }, [refreshUser, refreshAccounts]);

  useEffect(() => {
    const handleAuthExpired = () => {
      invalidateAccountToasts();
      setState({ isAuthenticated: false, loading: false, user: null });
    };
    window.addEventListener(AUTH_EXPIRED_EVENT, handleAuthExpired);
    return () => window.removeEventListener(AUTH_EXPIRED_EVENT, handleAuthExpired);
  }, [invalidateAccountToasts]);

  useEffect(() => {
    const handleAccountChanged = (event: Event) => {
      const reason = (event as CustomEvent<AccountChangeReason>).detail;
      // The page's toasts went with its account, and would sit above the notice.
      invalidateAccountToasts();
      setAccountChanged(reason === 'signed-out' ? 'signed-out' : 'switched');
    };
    window.addEventListener(ACCOUNT_CHANGED_EVENT, handleAccountChanged);
    return () => window.removeEventListener(ACCOUNT_CHANGED_EVENT, handleAccountChanged);
  }, [invalidateAccountToasts]);

  useEffect(
    () =>
      listenForAccounts((message) => {
        const shown = userIdRef.current;
        if (message.type === 'active' && shown && message.userId !== shown) {
          // The page under this tab belongs to an account the browser is no
          // longer using: stop here rather than at the next token refresh.
          markAccountChanged(message.userId ? 'switched' : 'signed-out');
          return;
        }
        if (message.type === 'active' && !shown && message.userId) {
          // Signed in elsewhere while this tab had no account: take it up --
          // in a new document when this one runs a third-party script, which
          // must never hold a session (see keepDocumentSignedOut).
          if (isDocumentKeptSignedOut()) {
            reloadDocument();
            return;
          }
          void refreshUser();
        }
        void refreshAccounts();
      }),
    [refreshAccounts, refreshUser],
  );

  /**
   * End the Agent's session when it belongs to one of `userIds`, or to anyone
   * when that cannot be told. Signing an account out of the console must not
   * leave the Agent signed in as it; signing another account out must not end
   * an Agent session that is still wanted.
   */
  const endAgentSessionOf = useCallback(
    async (userIds: string[]) => {
      if (!agentsUrl) return;
      const agentUser = await agentSessionUser(agentsUrl);
      if (agentUser === null) return;
      if (agentUser !== undefined && !userIds.includes(agentUser)) return;
      await endAgentSession(agentsUrl);
    },
    [agentsUrl],
  );

  // What the tab holds for the account it showed, outside any page: the query
  // cache, and the toasts that account's actions raised. Dropped whenever that
  // account changes — by every sign-in, switch and sign-out.
  const forgetPreviousAccount = useCallback(() => {
    queryClient.clear();
    invalidateAccountToasts();
  }, [invalidateAccountToasts, queryClient]);

  // What every sign-in does once its request has installed the new token.
  // Queries are cached under keys that name no account, so the previous
  // account's answers go first, and its toasts with them. The Agent session
  // stays when the account joins a browser that has others signed in — it is
  // one of theirs — and ends on a browser that had none, where it can only
  // belong to someone who left.
  const startSession = useCallback(
    async (userId: string, hadAccounts: boolean, keptPath: string | null = null) => {
      forgetPreviousAccount();
      if (!hadAccounts) await endAgentSession(agentsUrl);
      await readUser(keptPath);
      await refreshAccounts();
      announceAccounts({ type: 'active', userId });
    },
    [agentsUrl, forgetPreviousAccount, readUser, refreshAccounts],
  );

  const signedInHere = () => accountsRef.current.some((account) => account.signed_in);

  const login = useCallback(
    async (identifier: string, password: string, options?: { keepPage?: boolean }) => {
      const hadAccounts = signedInHere();
      const keptPath = options?.keepPage ? window.location.pathname : null;
      const result = await loginApi({ email: identifier, password });
      await startSession(result.user.id, hadAccounts, keptPath);
    },
    [startSession],
  );

  // A session the backend issued outside login(), started the same way.
  const adoptSession = useCallback(
    async (accessToken: string) => {
      const hadAccounts = signedInHere();
      setAccessToken(accessToken);
      forgetPreviousAccount();
      if (!hadAccounts) await endAgentSession(agentsUrl);
      await refreshUser();
      await refreshAccounts();
      announceAccounts({ type: 'active', userId: userIdRef.current });
    },
    [agentsUrl, forgetPreviousAccount, refreshAccounts, refreshUser],
  );

  // A sign-in the gateway finished on a redirect. Nothing here saw the browser
  // before it: the page was loaded by that redirect, and the cookie already
  // lists the new account. So whether the browser had accounts is read from
  // the listing -- anyone else signed in -- and when that cannot be read the
  // Agent session ends, as on a browser that had none.
  //
  // One at a time: the page that asks is drawn again when the account under it
  // changes, and asks again.
  const completing = useRef<Promise<void> | null>(null);
  const completeExternalSignIn = useCallback(() => {
    if (completing.current) return completing.current;
    const completion = (async () => {
      const userId = await resumeSessionApi();
      // The tab may have met the new cookie before this ran: its first look for
      // a user, still holding the token of the account it showed before the
      // round trip, reads the answer as another tab's switch and covers the
      // page. The switch is this tab's own sign-in, and the session is now its.
      setAccountChanged(null);
      forgetPreviousAccount();
      const listing = await loadAccounts();
      const hadAccounts =
        listing?.accounts.some((account) => account.signed_in && account.id !== userId) ?? false;
      if (!hadAccounts) await endAgentSession(agentsUrl);
      await refreshUser();
      announceAccounts({ type: 'active', userId });
    })().finally(() => {
      completing.current = null;
    });
    completing.current = completion;
    return completion;
  }, [agentsUrl, forgetPreviousAccount, loadAccounts, refreshUser]);

  const loginPhone = useCallback(
    async (phone: string, code: string) => {
      const hadAccounts = signedInHere();
      const result = await loginPhoneApi({ phone, code });
      await startSession(result.user.id, hadAccounts);
    },
    [startSession],
  );

  const switchAccount = useCallback(
    async (userId: string) => {
      await switchAccountApi(userId);
      forgetPreviousAccount();
      await refreshUser();
      await refreshAccounts();
      announceAccounts({ type: 'active', userId });
    },
    [forgetPreviousAccount, refreshAccounts, refreshUser],
  );

  const signedOut = useCallback(
    async (userIds: string[] | null) => {
      forgetPreviousAccount();
      if (userIds) await endAgentSessionOf(userIds);
      else await endAgentSession(agentsUrl);
      setState({ isAuthenticated: false, loading: false, user: null });
      await refreshAccounts();
      announceAccounts({ type: 'active', userId: null });
    },
    [agentsUrl, endAgentSessionOf, forgetPreviousAccount, refreshAccounts],
  );

  // Signed out once the server has signed the account out, and not before: a
  // refused request (the gateway restarting, a busy pool) leaves its session
  // and cookie in place, so the tab goes on showing the account -- its pages,
  // its Agent session, its toasts -- and the error reaches the caller, which
  // offers to try again.
  const logout = useCallback(async () => {
    const userId = userIdRef.current;
    await logoutApi();
    await signedOut(userId ? [userId] : null);
  }, [signedOut]);

  const logoutAll = useCallback(async () => {
    await logoutAllApi();
    await signedOut(null);
  }, [signedOut]);

  const deleteAccount = useCallback(
    async (data: { confirm: string; password?: string; phoneCode?: string }) => {
      const userId = userIdRef.current;
      await deleteAccountApi({
        confirm: data.confirm,
        ...(data.password !== undefined ? { password: data.password } : {}),
        ...(data.phoneCode !== undefined ? { phone_code: data.phoneCode } : {}),
      });
      await signedOut(userId ? [userId] : null);
    },
    [signedOut],
  );

  const removeAccount = useCallback(
    async (userId: string) => {
      if (userId === userIdRef.current) {
        await logout();
        return;
      }
      const listing = await removeAccountApi(userId);
      setAccounts(listing.accounts);
      await endAgentSessionOf([userId]);
      announceAccounts({ type: 'accounts' });
    },
    [endAgentSessionOf, logout],
  );

  const value: AuthContextValue = {
    state,
    login,
    adoptSession,
    completeExternalSignIn,
    loginPhone,
    logout,
    refreshUser,
    accounts,
    maxAccounts,
    accountsReady,
    refreshAccounts,
    switchAccount,
    removeAccount,
    logoutAll,
    deleteAccount,
  };

  return (
    <AuthContext.Provider value={value}>
      <AccountToastContext.Provider value={toastScope}>
        <Fragment key={pageOwner.generation}>{children}</Fragment>
      </AccountToastContext.Provider>
      {accountChanged ? <AccountChangedNotice reason={accountChanged} /> : null}
    </AuthContext.Provider>
  );
}

export function useAuth(): AuthContextValue {
  const context = useContext(AuthContext);
  if (!context) {
    throw new Error('useAuth must be used within AuthProvider');
  }
  return context;
}
