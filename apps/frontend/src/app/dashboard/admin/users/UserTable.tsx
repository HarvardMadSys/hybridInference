'use client';

import {
  createContext,
  Fragment,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
} from 'react';
import { CHECKBOX } from '@/components/features/admin/adminStyles';
import {
  ReauthPassword,
  useConfirmsWithoutPassword,
} from '@/components/features/admin/confirm/ReauthPassword';
import { useSpendAdminSso } from '@/components/features/admin/confirm/adminSsoReauth';
import { useConfirmAction } from '@/components/features/admin/confirm/useConfirmAction';
import { hasRole } from '@/components/providers/AuthProvider';
import type { RowScore, RowLabels } from '@/report-ui/contract';
import { useReports } from '@/report-ui/useReports';
import { useMoney } from '@/lib/hooks/useMoney';
import type {
  AdminModelVisibilityItem,
  AdminUser,
  UpdateUserData,
  UserAskQuestionFraction,
  UserDetail,
  UserTurnAverages,
} from '@/lib/api/admin';
import { getUserDetail, listModelVisibility, unlinkUserSsoIdentity } from '@/lib/api/admin';
import { useAccountToast } from '@/lib/hooks/useAccountToast';
import { APIError, getErrorMessage } from '@/lib/utils/errors';
import { userAccountLabel, userAccountLabelKind } from '@/lib/utils/userLabel';
import type { CostHistoryPoint, Density, FilterState, UserRow as UserRowType } from './types';
import { UserRow } from './UserRow';
import { COLUMN_GROUPS, type ColumnId } from './lib/columns';
import { UserDetailPanel } from './UserDetailPanel';

interface UserTableProps {
  users: UserRowType[];
  costHistories: Record<string, CostHistoryPoint[]>;
  turnAverages: Record<string, UserTurnAverages>;
  askQuestionFractions: Record<string, UserAskQuestionFraction>;
  automationScores: Record<string, RowScore>;
  /** Each account's model-written labels (Users → Portraits); not tags. */
  userLabels?: Record<string, RowLabels>;
  scoreState: 'idle' | 'loading' | 'loaded';
  scoreSortDir: 'desc' | 'asc' | null;
  onScoreHeader: () => void;
  density: Density;
  /** Optional metric columns the admin has hidden from the Columns menu. */
  hiddenColumns?: ColumnId[];
  filterState: FilterState;
  onSortChange: (sortBy: FilterState['sortBy']) => void;
  /**
   * The table has an Organization column: the deployment has organizations.
   * Without it the table is the one of a deployment that has none.
   */
  showOrganization?: boolean;
  /**
   * An account a link asked to open (`?open=<id>`, from Recent Requests): its
   * details open once the list shows it.
   */
  openUserId?: string | null;
  /** Called once the account `openUserId` names has been opened. */
  onOpenedFromLink?: () => void;
  // Write handlers. Each throws on failure: a confirmation the table opens
  // stays open with the error, and a direct write shows it where it was made.
  // `password` confirms the write: the signed-in administrator's password, or
  // '' when a code or a fresh single sign-on confirms. It is passed (in
  // `onUpdate`, in the patch) for an action that takes an administrator away,
  // for one that makes an account with a role above free active again, and
  // once the gateway asks for it; never otherwise.
  onApprove: (userId: string, password?: string) => Promise<void>;
  /** Approves the selected pending users in one request; never one that gets a role. */
  onApproveMany: (userIds: string[]) => Promise<void>;
  onReject: (userId: string, reason: string, password?: string) => Promise<void>;
  onUpdate: (userId: string, patch: UpdateUserData) => Promise<void>;
  onSuspend: (
    userId: string,
    suspensionMessage?: string | null,
    password?: string,
  ) => Promise<void>;
  onResume: (userId: string, password?: string) => Promise<void>;
  onDelete: (userId: string, reason: string, password?: string) => Promise<void>;
  onHardDelete: (userId: string, reason: string, password?: string) => Promise<void>;
}

/** Whether the open confirmation is writing; fields inside it lock meanwhile. */
const ConfirmBusy = createContext(false);

/**
 * A free-text field inside a confirmation (a reason, a message). It keeps its
 * own text and reports it through `onChange`, because the confirmation body is
 * fixed when the dialog opens.
 */
function DialogTextField({
  label,
  placeholder,
  rows = 3,
  maxLength,
  onChange,
}: {
  label: string;
  placeholder?: string;
  rows?: number;
  maxLength?: number;
  onChange: (value: string) => void;
}) {
  const busy = useContext(ConfirmBusy);
  const [value, setValue] = useState('');
  return (
    <label className="block text-[12px] font-medium text-gray-700">
      {label}
      <textarea
        value={value}
        onChange={(event) => {
          setValue(event.target.value);
          onChange(event.target.value);
        }}
        disabled={busy}
        rows={rows}
        maxLength={maxLength}
        placeholder={placeholder}
        className="mt-1 w-full rounded-md border border-gray-300 bg-white px-2.5 py-1.5 text-[13px] font-normal text-gray-900 placeholder:text-gray-500 focus:border-gray-500 focus:outline-none disabled:opacity-60"
      />
    </label>
  );
}

const IDENTIFIER_NAME = {
  email: 'email address',
  login_name: 'username',
  phone: 'phone number',
  id: 'user ID',
} as const;

function median(nums: number[]): number {
  if (nums.length === 0) return 0;
  const sorted = [...nums].sort((a, b) => a - b);
  const mid = Math.floor(sorted.length / 2);
  return sorted.length % 2 === 0 ? (sorted[mid - 1] + sorted[mid]) / 2 : sorted[mid];
}

export function UserTable(props: UserTableProps) {
  const money = useMoney();
  const {
    users,
    costHistories,
    turnAverages,
    askQuestionFractions,
    automationScores,
    userLabels = {},
    scoreState,
    scoreSortDir,
    onScoreHeader,
    density,
    hiddenColumns = [],
    filterState,
    onSortChange,
    showOrganization = false,
    openUserId = null,
    onOpenedFromLink,
  } = props;
  const [expandedId, setExpandedId] = useState<string | null>(null);
  const [detail, setDetail] = useState<UserDetail | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [availableModels, setAvailableModels] = useState<AdminModelVisibilityItem[]>([]);
  const confirmation = useConfirmAction();
  const toast = useAccountToast();
  // Taking an administrator away, or giving one back, is confirmed by the
  // signed-in administrator, as raising a role is: the gateway asks for it,
  // and the admin token cannot give it.
  const password = useRef('');
  const withoutPassword = useConfirmsWithoutPassword();
  const spendSso = useSpendAdminSso();
  // The rows on screen now, for a confirmation opened before a refetch.
  const usersRef = useRef(users);
  useEffect(() => {
    usersRef.current = users;
  }, [users]);

  const pageMedianToday = useMemo(
    () => median(users.map((u) => money.amount(u, 'usage_today') ?? 0).filter((n) => n > 0)),
    [users, money],
  );

  // Pending rows ticked for a batch approval. Only rows on this page that are
  // still pending stay selected: a refetch, page or filter change drops the rest.
  const [selectedIds, setSelectedIds] = useState<ReadonlySet<string>>(() => new Set());
  const pendingIds = useMemo(
    () => users.filter((u) => u.status === 'pending_approval').map((u) => u.id),
    [users],
  );
  useEffect(() => {
    setSelectedIds((prev) => {
      const kept = pendingIds.filter((id) => prev.has(id));
      return kept.length === prev.size ? prev : new Set(kept);
    });
  }, [pendingIds]);
  const selectedCount = pendingIds.filter((id) => selectedIds.has(id)).length;
  const selectable = pendingIds.length > 0;
  const allSelected = selectable && selectedCount === pendingIds.length;
  const selectAllRef = useRef<HTMLInputElement>(null);
  useEffect(() => {
    if (selectAllRef.current) {
      selectAllRef.current.indeterminate = selectedCount > 0 && !allSelected;
    }
  }, [selectedCount, allSelected]);
  const setRowSelected = (userId: string, on: boolean) =>
    setSelectedIds((prev) => {
      const next = new Set(prev);
      if (on) next.add(userId);
      else next.delete(userId);
      return next;
    });

  const showSparkline = density === 'comfortable';
  // Metric columns actually rendered, in table order. The 7-day trend also
  // needs the comfortable density.
  const hidden = new Set(hiddenColumns);
  const { automation } = useReports();
  if (!automation) hidden.add('automation');
  const visibleGroups = COLUMN_GROUPS.map((g) => ({
    label: g.label === 'Spend (USD)' ? `Spend (${money.currency})` : g.label,
    ids: g.columns
      .map((c) => c.id)
      .filter((id) => !hidden.has(id) && (id !== 'trend' || showSparkline)),
  })).filter((g) => g.ids.length > 0);
  const visible = new Set<ColumnId>(visibleGroups.flatMap((g) => g.ids));
  const groupStarts = new Set<ColumnId>(visibleGroups.map((g) => g.ids[0]));
  // A left rule where a column group begins.
  const edge = (id: ColumnId) => (groupStarts.has(id) ? 'border-l border-gray-100' : '');
  const fixedColumns = showOrganization ? 3 : 2;
  const colSpan = fixedColumns + visible.size;

  const scoreIndicator =
    scoreState === 'loaded'
      ? scoreSortDir === 'desc'
        ? ' ↓'
        : scoreSortDir === 'asc'
          ? ' ↑'
          : ''
      : '';

  const sortIndicator = (col: FilterState['sortBy']) => (filterState.sortBy === col ? ' ↓' : '');
  const ariaSortFor = (col: FilterState['sortBy']): 'descending' | 'none' =>
    filterState.sortBy === col ? 'descending' : 'none';

  // A sortable column header. The server sorts descending only, so the
  // indicator is a single arrow on the active column.
  const sortHeader = ({
    col,
    label,
    title,
    className = '',
  }: {
    col: FilterState['sortBy'];
    label: string;
    title?: string;
    className?: string;
  }) => (
    <th
      className={`whitespace-nowrap px-2.5 py-2 text-right align-bottom ${className}`}
      aria-sort={ariaSortFor(col)}
    >
      <button
        type="button"
        className={`cursor-pointer uppercase tracking-wide transition hover:text-gray-900 ${
          filterState.sortBy === col ? 'text-gray-900' : ''
        }`}
        onClick={() => onSortChange(col)}
        title={title}
      >
        {label}
        {sortIndicator(col)}
      </button>
    </th>
  );

  // Bumped by every open and close. A response is shown only if nothing was
  // opened or closed after the open that asked for it: a slow one must not
  // land under the row open now, nor close it.
  const detailSeq = useRef(0);

  const openDetail = useCallback(
    async (userId: string) => {
      const seq = ++detailSeq.current;
      setExpandedId(userId);
      setDetailLoading(true);
      setDetail(null);
      try {
        const [d, visibility] = await Promise.all([getUserDetail(userId), listModelVisibility()]);
        if (seq !== detailSeq.current) return;
        setDetail(d);
        setAvailableModels(visibility.models);
      } catch (error) {
        if (seq !== detailSeq.current) return;
        setExpandedId(null);
        // Said for a click and for a link alike: a link that opens nothing
        // would otherwise look broken. Either request can be the one that
        // failed (the user's details or the model list), so the reason says which.
        toast.error(`Could not open this user: ${getErrorMessage(error)}`);
      } finally {
        if (seq === detailSeq.current) setDetailLoading(false);
      }
    },
    [toast],
  );

  const collapse = () => {
    detailSeq.current += 1;
    setExpandedId(null);
    setDetail(null);
    setDetailLoading(false);
  };

  const toggleDetail = async (userId: string) => {
    // A write in flight belongs to the open row: it stays open until the write ends.
    if (confirmation.busy) return;
    if (expandedId === userId) {
      collapse();
      return;
    }
    await openDetail(userId);
  };

  // The account a link named opens as soon as the list shows it, and only
  // once: a refetch must not reopen the row after the admin has closed it.
  // Like a click, it waits for a write in flight to end.
  const openedFromLink = useRef<string | null>(null);
  useEffect(() => {
    if (!openUserId || openedFromLink.current === openUserId) return;
    if (confirmation.busy || !users.some((u) => u.id === openUserId)) return;
    openedFromLink.current = openUserId;
    void openDetail(openUserId);
    onOpenedFromLink?.();
  }, [openUserId, users, openDetail, confirmation.busy, onOpenedFromLink]);

  // Re-read the open user's detail after a write made from its panel directly.
  const refreshDetail = async () => {
    if (!expandedId) return;
    const userId = expandedId;
    try {
      const refreshed = await getUserDetail(userId);
      setDetail((prev) => (prev && prev.id === userId ? refreshed : prev));
    } catch {
      // The write landed; the panel shows what it read before until reopened.
    }
  };

  // A confirmation can stay open while the list refetches (filters, paging).
  // Refuse to act on a row the admin can no longer see; nothing is written.
  const ensureListed = (userId: string, label: string) => {
    if (!usersRef.current.some((u) => u.id === userId)) {
      throw new Error(`${label} is no longer in the list. Cancel and find the user again.`);
    }
  };

  const labelOf = (user: AdminUser | UserRowType) => userAccountLabel(user) || user.id;

  /** Whether an action that takes `user` away is confirmed: it holds the admin role. */
  const isAdministrator = (user: AdminUser | UserRowType) => user.role === 'admin';

  /**
   * Whether making `user` active again is confirmed: it comes back with a role
   * above free, which is giving it that role.
   */
  const comesBackWithRole = (user: AdminUser | UserRowType) => hasRole(user.role, 'pro');

  /** Whether the gateway asks the signed-in administrator to confirm the write. */
  const asksForConfirmation = (err: unknown) =>
    err instanceof APIError && err.code === 'ADMIN_CONFIRMATION_REQUIRED';

  /** What a dialog about an administrator adds: why it asks, and the password. */
  const administratorConfirmation = (why: string) => (
    <div className="space-y-2">
      <p>
        {why}
        {withoutPassword ? null : ' Confirm with your password.'}
      </p>
      <ReauthPassword valueRef={password} label="Your password" />
    </div>
  );

  /**
   * Make a write the signed-in administrator confirms: with the password typed
   * in the dialog, or '' when a code or a fresh single sign-on confirms instead.
   */
  const confirmed = async (write: (given: string) => Promise<void>) => {
    const given = password.current;
    if (!given && !withoutPassword) throw new Error('Enter your password to confirm.');
    await spendSso(() => write(withoutPassword ? '' : given));
    password.current = '';
  };

  // An edit saved from the detail panel: one update, then show what was saved.
  const updateDetail = async (patch: UpdateUserData) => {
    if (!expandedId || !detail) return;
    const userId = expandedId;
    await props.onUpdate(userId, patch);
    try {
      const refreshed = await getUserDetail(userId);
      // Only onto the same user's detail, should another row be open by now.
      setDetail((prev) => (prev && prev.id === userId ? refreshed : prev));
    } catch {
      // Saved, but the refetch failed: show the values that were written.
      setDetail((prev) =>
        prev && prev.id === userId
          ? {
              ...prev,
              ...(patch.role !== undefined ? { role: patch.role } : {}),
              // The native amount is in the detail's own currency; the USD
              // field is only rewritten when that currency is USD.
              ...(patch.quota_daily_cost !== undefined
                ? {
                    quota_daily: patch.quota_daily_cost,
                    ...(patch.currency === 'USD'
                      ? { quota_daily_usd: patch.quota_daily_cost }
                      : {}),
                  }
                : {}),
              ...(patch.quota_daily_cost_usd !== undefined
                ? { quota_daily_usd: patch.quota_daily_cost_usd }
                : {}),
              ...(patch.disabled_models !== undefined
                ? { disabled_models: patch.disabled_models }
                : {}),
              ...(patch.max_concurrent_requests !== undefined
                ? { max_concurrent_requests: patch.max_concurrent_requests }
                : {}),
              ...(patch.admin_note !== undefined ? { admin_note: patch.admin_note } : {}),
              ...(patch.suspension_message !== undefined
                ? { suspension_message: patch.suspension_message }
                : {}),
            }
          : prev,
      );
    }
  };

  // Unlinking a single sign-on identity from the open row. It changes nothing
  // the list shows, so only the detail is read again.
  const unlinkSsoIdentity = async (identityId: string, password?: string) => {
    if (!expandedId || !detail) return;
    const userId = expandedId;
    ensureListed(userId, userAccountLabel(detail) || userId);
    await unlinkUserSsoIdentity(userId, identityId, password);
    try {
      const refreshed = await getUserDetail(userId);
      setDetail((prev) => (prev && prev.id === userId ? refreshed : prev));
    } catch {
      // Unlinked, but the refetch failed: show the identities that are left.
      setDetail((prev) =>
        prev && prev.id === userId
          ? {
              ...prev,
              sso_identities: prev.sso_identities.filter((identity) => identity.id !== identityId),
            }
          : prev,
      );
    }
    toast.success('Single sign-on identity unlinked.');
  };

  type RestoreVerb = 'Approve' | 'Reactivate' | 'Resume';

  // An account's role comes back with it, so making one with a role above
  // free active again asks first, and the administrator confirms, as giving
  // it that role does. `asked` is the gateway's sentence when it asked for a
  // role the list did not show: the admin role an address in ADMIN_EMAILS is
  // given, or a role changed since the list was read.
  const requestRestore = (
    user: AdminUser | UserRowType,
    verb: RestoreVerb,
    busyLabel: string,
    write: (given?: string) => Promise<void>,
    asked?: string,
  ) => {
    const label = labelOf(user);
    const administrator = isAdministrator(user);
    let title = `${verb} ${label}?`;
    let why = asked ?? '';
    if (asked === undefined && administrator) {
      title = `${verb} the administrator ${label}?`;
      why = 'The account has the admin role: it can change every setting and every account again.';
    } else if (asked === undefined) {
      title = `${verb} ${label} with the ${user.role} role?`;
      why = `The account has the ${user.role} role: it reaches that role's models and the provider keys reserved for it again.`;
    }
    password.current = '';
    confirmation.request({
      title,
      body: administratorConfirmation(why),
      confirmLabel: verb,
      busyLabel,
      tone: administrator || asked !== undefined ? 'danger' : 'default',
      run: async () => {
        ensureListed(user.id, label);
        await confirmed(write);
      },
    });
  };

  /**
   * Approve, reactivate or resume `user`. One that comes back free is written
   * on the click, a failure toasted as the handler toasts a success; one with
   * a role is asked first (`requestRestore`). When the gateway asks to confirm
   * a write sent without asking, the same confirmation opens and sends it
   * again with the answer.
   */
  const restore = async (
    user: AdminUser | UserRowType,
    verb: RestoreVerb,
    busyLabel: string,
    write: (given?: string) => Promise<void>,
  ) => {
    if (comesBackWithRole(user)) {
      requestRestore(user, verb, busyLabel, write);
      return;
    }
    const asked: { message?: string } = {};
    const failure = await confirmation.perform({
      run: async () => {
        try {
          await write();
        } catch (err) {
          if (!asksForConfirmation(err)) throw err;
          asked.message = getErrorMessage(err);
        }
      },
    });
    if (failure) toast.error(failure);
    else if (asked.message !== undefined) {
      requestRestore(user, verb, busyLabel, write, asked.message);
    }
  };

  const approve = (user: UserRowType) =>
    void restore(user, 'Approve', 'Approving…', (given) =>
      given === undefined ? props.onApprove(user.id) : props.onApprove(user.id, given),
    );

  // A batch approval names everyone it will approve before it does.
  const requestApproveSelected = () => {
    const chosen = users.filter((u) => u.status === 'pending_approval' && selectedIds.has(u.id));
    if (chosen.length === 0) return;
    const one = chosen.length === 1;
    confirmation.request({
      title: one ? `Approve ${labelOf(chosen[0])}?` : `Approve ${chosen.length} users?`,
      body: (
        <>
          <p>
            {one ? 'The account becomes' : 'Each account becomes'} active, and its owner is told by
            email when email delivery is set up.
          </p>
          {!one && (
            <ul
              aria-label="Users to approve"
              className="max-h-48 list-disc overflow-y-auto pl-5 text-[13px] text-gray-700"
            >
              {chosen.map((u) => (
                <li key={u.id} className="truncate">
                  {labelOf(u)}
                </li>
              ))}
            </ul>
          )}
        </>
      ),
      confirmLabel: one ? 'Approve' : `Approve ${chosen.length}`,
      busyLabel: 'Approving…',
      run: async () => {
        // The list may have been refetched since the dialog opened: approve
        // only rows still listed and still pending.
        const ids = chosen
          .map((u) => u.id)
          .filter((id) =>
            usersRef.current.some((u) => u.id === id && u.status === 'pending_approval'),
          );
        if (ids.length === 0) {
          throw new Error(
            'None of these users is still pending in the list. Cancel and select again.',
          );
        }
        await props.onApproveMany(ids);
        setSelectedIds(new Set());
      },
    });
  };

  const requestReject = (user: UserRowType) => {
    const label = labelOf(user);
    const reason = { value: '' };
    const administrator = isAdministrator(user);
    password.current = '';
    confirmation.request({
      title: `Reject ${label}?`,
      body: (
        <>
          <p>
            Their registration is rejected. The user will see this reason in their pending-approval
            state.
          </p>
          {administrator
            ? administratorConfirmation(
                'The account has the admin role: a rejected account is never approved.',
              )
            : null}
          <DialogTextField
            label="Reason for rejection (required)"
            placeholder="Reason for rejection..."
            onChange={(value) => {
              reason.value = value;
            }}
          />
        </>
      ),
      confirmLabel: 'Reject',
      busyLabel: 'Rejecting…',
      tone: 'danger',
      run: async () => {
        const text = reason.value.trim();
        if (!text) throw new Error('Enter a reason for the rejection.');
        ensureListed(user.id, label);
        if (administrator) await confirmed((given) => props.onReject(user.id, text, given));
        else await props.onReject(user.id, text);
      },
    });
  };

  const requestSuspend = (user: AdminUser) => {
    const label = labelOf(user);
    const message = { value: '' };
    const administrator = isAdministrator(user);
    password.current = '';
    confirmation.request({
      title: `Suspend ${label}?`,
      body: (
        <>
          <p>The user will be unable to authenticate or use their API key while suspended.</p>
          {administrator
            ? administratorConfirmation(
                'The account has the admin role: suspending it takes that access away.',
              )
            : null}
          <DialogTextField
            label="Message shown to the user at login (optional)"
            placeholder="e.g. Your account was suspended for a policy violation. Contact support to appeal."
            maxLength={2000}
            onChange={(value) => {
              message.value = value;
            }}
          />
        </>
      ),
      confirmLabel: 'Suspend',
      busyLabel: 'Suspending…',
      tone: 'danger',
      run: async () => {
        ensureListed(user.id, label);
        const text = message.value.trim() ? message.value.trim() : null;
        if (administrator) await confirmed((given) => props.onSuspend(user.id, text, given));
        else await props.onSuspend(user.id, text);
        collapse();
      },
    });
  };

  const reactivate = (user: AdminUser) =>
    void restore(user, 'Reactivate', 'Reactivating…', async (given) => {
      await props.onUpdate(
        user.id,
        given === undefined ? { status: 'active' } : { status: 'active', password: given },
      );
      collapse();
    });

  const resume = (user: AdminUser) =>
    void restore(user, 'Resume', 'Resuming…', async (given) => {
      await (given === undefined ? props.onResume(user.id) : props.onResume(user.id, given));
      collapse();
    });

  const requestDelete = (user: AdminUser) => {
    const label = labelOf(user);
    const administrator = isAdministrator(user);
    password.current = '';
    confirmation.request({
      title: `Delete ${label}?`,
      body: (
        <>
          <p>This will revoke API keys, purge sessions, and set the account to deleted.</p>
          {administrator
            ? administratorConfirmation(
                'The account has the admin role: deleting it takes that access away.',
              )
            : null}
        </>
      ),
      requireReason: {
        label: 'Reason for deletion (required)',
        placeholder: 'Reason for deletion...',
      },
      confirmLabel: 'Delete',
      busyLabel: 'Deleting…',
      tone: 'danger',
      run: async (reason) => {
        ensureListed(user.id, label);
        if (administrator) await confirmed((given) => props.onDelete(user.id, reason, given));
        else await props.onDelete(user.id, reason);
        collapse();
      },
    });
  };

  const requestHardDelete = (user: AdminUser) => {
    // What the admin types to confirm a permanent delete: the account's email,
    // or its login name when it has none (the first-run administrator), or as a
    // last resort its id. The backend does not see it; it is a typo guard.
    const identifier = userAccountLabel(user);
    if (!identifier) return;
    const reason = { value: '' };
    const administrator = isAdministrator(user);
    password.current = '';
    confirmation.request({
      title: `Permanently delete ${identifier}?`,
      body: (
        <>
          <p>
            This will <span className="font-semibold text-red-700">permanently wipe</span> the user
            row, all API keys, all api_logs, and prior audit-log entries for this user, but for who
            gave it the admin role or took it away. This action{' '}
            <span className="font-semibold">cannot be undone</span>.
          </p>
          {administrator ? administratorConfirmation('The account has the admin role.') : null}
          <p>
            Type the user&apos;s {IDENTIFIER_NAME[userAccountLabelKind(user)]} below to confirm.
          </p>
          <DialogTextField
            label="Reason (optional, audit trail)"
            placeholder="Reason (optional, audit trail)..."
            rows={2}
            onChange={(value) => {
              reason.value = value;
            }}
          />
        </>
      ),
      confirmLabel: 'Permanently delete',
      busyLabel: 'Deleting…',
      tone: 'danger',
      requireText: identifier,
      run: async () => {
        ensureListed(user.id, identifier);
        const text = reason.value.trim();
        if (administrator) await confirmed((given) => props.onHardDelete(user.id, text, given));
        else await props.onHardDelete(user.id, text);
        collapse();
      },
    });
  };

  return (
    <>
      {selectedCount > 0 && (
        <div className="flex flex-wrap items-center gap-2 border-b border-emerald-100 bg-emerald-50/60 px-3 py-2">
          <span className="text-[13px] font-medium text-gray-900" aria-live="polite">
            {selectedCount} pending {selectedCount === 1 ? 'user' : 'users'} selected
          </span>
          <button
            type="button"
            onClick={requestApproveSelected}
            disabled={confirmation.busy}
            className="rounded-md bg-emerald-600 px-2.5 py-1 text-[12px] font-semibold text-white transition hover:bg-emerald-700 disabled:cursor-not-allowed disabled:opacity-50"
          >
            Approve selected
          </button>
          <button
            type="button"
            onClick={() => setSelectedIds(new Set())}
            disabled={confirmation.busy}
            className="rounded-md px-2 py-1 text-[12px] font-medium text-gray-600 transition hover:bg-white hover:text-gray-900 disabled:cursor-not-allowed disabled:opacity-50"
          >
            Clear selection
          </button>
        </div>
      )}
      {/* `container-type` lets the expanded detail row size itself to the
          visible width (100cqw) instead of the full scrolled table width, so
          its controls never end up off-screen to the right. */}
      <div className="overflow-x-auto [container-type:inline-size]">
        <table className="min-w-full text-sm">
          <thead>
            {/* Column groups make the wide metric block scannable. */}
            <tr className="border-b border-gray-100 bg-gray-50/70 text-[10px] font-semibold uppercase tracking-wider text-gray-500">
              <th
                colSpan={fixedColumns}
                className="sticky left-0 z-10 bg-gray-50 px-3 pt-2 text-left"
              />
              {visibleGroups.map((g) => (
                <th
                  key={g.label}
                  colSpan={g.ids.length}
                  className="whitespace-nowrap border-l border-gray-100 px-3 pt-2 text-center"
                >
                  {g.label}
                </th>
              ))}
            </tr>
            <tr className="border-b border-gray-200 bg-gray-50/70 text-[11px] font-medium uppercase tracking-wide text-gray-500">
              <th
                className={`sticky left-0 z-10 bg-gray-50 py-2 pr-2.5 text-left align-bottom ${
                  selectable ? 'pl-3' : 'pl-9'
                }`}
              >
                {selectable ? (
                  <div className="flex items-center gap-2">
                    <input
                      ref={selectAllRef}
                      type="checkbox"
                      checked={allSelected}
                      disabled={confirmation.busy}
                      onChange={(e) => setSelectedIds(new Set(e.target.checked ? pendingIds : []))}
                      aria-label="Select all pending users on this page"
                      className={`${CHECKBOX} cursor-pointer disabled:cursor-not-allowed`}
                    />
                    {/* Where the rows' expand chevron sits. */}
                    <span className="w-3.5 shrink-0" aria-hidden="true" />
                    User
                  </div>
                ) : (
                  'User'
                )}
              </th>
              <th className="px-2.5 py-2 text-left align-bottom">Status</th>
              {showOrganization && (
                <th className="px-2.5 py-2 text-left align-bottom">Organization</th>
              )}
              {visible.has('today') &&
                sortHeader({ col: 'cost_today', label: 'Today', className: edge('today') })}
              {visible.has('trend') && (
                <th
                  className={`w-16 px-2 py-2 text-left align-bottom font-medium normal-case text-gray-500 ${edge('trend')}`}
                >
                  7d
                </th>
              )}
              {visible.has('month') &&
                sortHeader({ col: 'cost_month', label: 'Month', className: edge('month') })}
              {visible.has('alltime') &&
                sortHeader({ col: 'cost_alltime', label: 'All-time', className: edge('alltime') })}
              {visible.has('requests') &&
                sortHeader({
                  col: 'requests',
                  label: 'Requests',
                  title: 'All-time request count',
                  className: edge('requests'),
                })}
              {visible.has('tokens') &&
                sortHeader({
                  col: 'tokens',
                  label: 'Tokens',
                  title: 'All-time total tokens',
                  className: edge('tokens'),
                })}
              {visible.has('input') && (
                <th
                  className={`whitespace-nowrap px-2.5 py-2 text-right align-bottom ${edge('input')}`}
                  title="All-time input (prompt) tokens"
                >
                  Input
                </th>
              )}
              {visible.has('output') && (
                <th
                  className={`whitespace-nowrap px-2.5 py-2 text-right align-bottom ${edge('output')}`}
                  title="All-time output (completion) tokens"
                >
                  Output
                </th>
              )}
              {visible.has('cacheHit') && (
                <th
                  className={`whitespace-nowrap px-2.5 py-2 text-right align-bottom ${edge('cacheHit')}`}
                  title="Approximate prompt-cache hit ratio (all-time): input tokens read from a provider's prompt cache ÷ input tokens. A request whose provider reports no cache count counts as a miss, so it can read low."
                >
                  Cache hit
                </th>
              )}
              {visible.has('avgTurns') && (
                <th
                  className={`w-[4.5rem] px-2.5 py-2 text-right align-bottom leading-tight xl:w-auto xl:whitespace-nowrap ${edge('avgTurns')}`}
                  title="Average messages per chat request (all-time)"
                >
                  Avg turns
                </th>
              )}
              {visible.has('avgUserTurns') && (
                <th
                  className={`w-[4.5rem] px-2.5 py-2 text-right align-bottom leading-tight xl:w-auto xl:whitespace-nowrap ${edge('avgUserTurns')}`}
                  title="Average user messages per chat request (all-time)"
                >
                  Avg user turns
                </th>
              )}
              {visible.has('askQuestion') && (
                <th
                  className={`w-[4.5rem] px-2.5 py-2 text-right align-bottom leading-tight xl:w-auto xl:whitespace-nowrap ${edge('askQuestion')}`}
                  title="Share of this user's early-conversation requests (first 5 turns) whose available tools offer an ask-the-user question tool"
                >
                  Ask-question
                </th>
              )}
              {visible.has('automation') && (
                <th
                  className={`whitespace-nowrap px-2.5 py-2 pr-3 text-right align-bottom ${edge('automation')}`}
                >
                  <button
                    type="button"
                    onClick={onScoreHeader}
                    className={`inline-flex cursor-pointer items-center gap-1 rounded px-1.5 py-0.5 uppercase tracking-wide transition hover:bg-gray-200/70 hover:text-gray-900 ${
                      scoreState === 'idle' ? 'text-indigo-600' : ''
                    }`}
                    title="Automation score (human vs. script). Click to compute for this page, then click again to sort."
                  >
                    <span>{scoreState === 'idle' ? 'Score ▸' : `Automation${scoreIndicator}`}</span>
                    {scoreState === 'loading' && (
                      <span className="h-3 w-3 animate-spin rounded-full border-2 border-gray-200 border-t-gray-900" />
                    )}
                  </button>
                </th>
              )}
            </tr>
          </thead>
          <tbody>
            {users.length === 0 && (
              <tr>
                <td colSpan={colSpan} className="px-4 py-12 text-center text-[13px] text-gray-500">
                  No users match your filters.
                </td>
              </tr>
            )}
            {users.map((u) => {
              const asAdminUser: AdminUser = {
                currency: u.currency,
                usage_today: money.amount(u, 'usage_today') ?? undefined,
                usage_month: money.amount(u, 'usage_month') ?? undefined,
                usage_alltime: money.amount(u, 'usage_alltime') ?? undefined,
                id: u.id,
                email: u.email,
                login_name: u.login_name ?? null,
                phone: u.phone,
                user_name: u.user_name,
                role: u.role,
                status: u.status,
                email_verified: u.email_verified,
                is_service_account: u.is_service_account,
                approval_note: u.approval_note,
                reviewed_at: u.reviewed_at,
                reviewed_by: u.reviewed_by,
                signup_reason: u.signup_reason,
                admin_note: u.admin_note,
                created_at: u.created_at,
                last_login_at: u.last_login_at,
                has_key: u.has_key,
                key_prefix: u.key_prefix,
                key_status: u.key_status,
                usage_today_usd: Number(u.usage_today_usd),
                usage_month_usd: Number(u.usage_month_usd),
                usage_alltime_usd: Number(u.usage_alltime_usd),
                usage_alltime_requests: u.usage_alltime_requests,
                usage_alltime_tokens: u.usage_alltime_tokens,
                usage_alltime_prompt_tokens: u.usage_alltime_prompt_tokens,
                usage_alltime_completion_tokens: u.usage_alltime_completion_tokens,
                usage_alltime_cache_read_tokens: u.usage_alltime_cache_read_tokens,
                organization: u.organization,
                tags: u.tags,
              };
              const isExpanded = expandedId === u.id;
              return (
                <Fragment key={u.id}>
                  <UserRow
                    user={u}
                    history={costHistories[u.id]}
                    showOrganization={showOrganization}
                    turns={turnAverages[u.id]}
                    askQuestion={askQuestionFractions[u.id]}
                    automation={automationScores[u.id]}
                    labels={userLabels[u.id]?.labels}
                    scoreState={scoreState}
                    pageMedianToday={pageMedianToday}
                    density={density}
                    visible={visible}
                    groupStarts={groupStarts}
                    expanded={isExpanded}
                    onToggleExpanded={() => toggleDetail(u.id)}
                    busy={confirmation.busy}
                    onApprove={() => approve(u)}
                    onReject={() => requestReject(u)}
                    selectable={selectable}
                    selected={selectedIds.has(u.id)}
                    onSelectedChange={(on) => setRowSelected(u.id, on)}
                  />
                  {isExpanded && (
                    <tr className="border-b border-gray-200">
                      <td colSpan={colSpan} className="bg-gray-50 p-0">
                        <div className="sticky left-0 w-[100cqw] p-4">
                          {detailLoading ? (
                            <div className="flex justify-center py-6">
                              <span className="h-4 w-4 animate-spin rounded-full border-2 border-gray-200 border-t-gray-900" />
                            </div>
                          ) : detail ? (
                            <UserDetailPanel
                              user={asAdminUser}
                              detail={detail}
                              availableModels={availableModels}
                              confirmation={confirmation}
                              onUpdate={updateDetail}
                              onUnlinkSsoIdentity={unlinkSsoIdentity}
                              onSuspend={requestSuspend}
                              onReactivate={reactivate}
                              onResume={resume}
                              onRequestDelete={requestDelete}
                              onRequestHardDelete={requestHardDelete}
                              onTagsChanged={refreshDetail}
                              onKeyRotated={refreshDetail}
                              onPhoneRemoved={refreshDetail}
                            />
                          ) : null}
                        </div>
                      </td>
                    </tr>
                  )}
                </Fragment>
              );
            })}
          </tbody>
        </table>
      </div>

      <ConfirmBusy.Provider value={confirmation.busy}>{confirmation.dialog}</ConfirmBusy.Provider>
    </>
  );
}
