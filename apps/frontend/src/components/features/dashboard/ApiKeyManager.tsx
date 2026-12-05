'use client';

import Link from 'next/link';
import { useRouter } from 'next/navigation';
import { useRef, useState } from 'react';
import type { ApiKeyListItem, Project } from '@/lib/api/user';
import { useAccountToast } from '@/lib/hooks/useAccountToast';
import {
  useApiKeys,
  useCreateApiKey,
  useDeleteApiKey,
  useProjects,
  useRegenerateApiKey,
  useRenameApiKey,
  useRevealApiKey,
} from '@/lib/hooks';
import { Select } from '@/components/ui/Select';
import { getErrorMessage } from '@/lib/utils/errors';
import { Button } from '@/components/ui/Button';
import { InputField } from '@/components/ui/InputField';
import { KeyActionsMenu } from './KeyActionsMenu';
import { ConfirmDialog } from '@/components/features/configuration/ConfirmDialog';
import { useT } from '@/components/providers/useT';
import { useFormatter } from '@/lib/i18n/useFormatter';
import { fill } from '@/lib/utils/interpolate';
import { useMoney } from '@/lib/hooks/useMoney';
import { keyDetailHref, limitsSummary } from './keyLimits';
import { ProjectDialogs, projectHasLimits, projectSummary } from './ProjectDialogs';
import type { ProjectDialog } from './ProjectDialogs';

function EyeIcon(): JSX.Element {
  return (
    <svg
      className="h-4 w-4"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth={1.8}
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
    >
      <path d="M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7-10-7-10-7Z" />
      <circle cx="12" cy="12" r="3" />
    </svg>
  );
}

function EyeOffIcon(): JSX.Element {
  return (
    <svg
      className="h-4 w-4"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth={1.8}
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
    >
      <path d="M10.6 5.1A9.9 9.9 0 0 1 12 5c6.5 0 10 7 10 7a17.6 17.6 0 0 1-3.3 4.2M6.6 6.6A17.6 17.6 0 0 0 2 12s3.5 7 10 7a9.9 9.9 0 0 0 4.2-.9" />
      <path d="M9.9 9.9a3 3 0 0 0 4.2 4.2" />
      <path d="m2 2 20 20" />
    </svg>
  );
}

function CopyIcon(): JSX.Element {
  return (
    <svg
      className="h-4 w-4"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth={1.8}
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
    >
      <rect x="9" y="9" width="11" height="11" rx="2" />
      <path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1" />
    </svg>
  );
}

function statusClassName(status: string): string {
  if (status === 'active') {
    return 'bg-green-50 text-green-700 ring-green-200';
  }
  if (status === 'revoked') {
    return 'bg-gray-50 text-gray-600 ring-gray-200';
  }
  return 'bg-yellow-50 text-yellow-700 ring-yellow-200';
}

/** A typed key label as the server stores it: trimmed, blank meaning none. */
function cleanName(value: string): string | null {
  const trimmed = value.trim();
  return trimmed ? trimmed : null;
}

const GRID_COLUMNS =
  'lg:grid lg:grid-cols-[minmax(0,2.6fr)_auto_minmax(0,1fr)_minmax(0,1fr)_minmax(0,1.4fr)_auto]';

type KeyAction =
  | { type: 'create'; projectId?: string }
  | { type: 'rename' | 'regenerate' | 'delete'; key: ApiKeyListItem };

/** Live keys first, then revoked ones, each in the order the server listed them. */
function liveFirst(keys: ApiKeyListItem[]): ApiKeyListItem[] {
  return [
    ...keys.filter((key) => key.status !== 'revoked'),
    ...keys.filter((key) => key.status === 'revoked'),
  ];
}

export function ApiKeyManager(): JSX.Element {
  const money = useMoney();
  const toast = useAccountToast();
  const router = useRouter();
  const t = useT();
  const fmt = useFormatter();
  const formatDate = (value?: string | null): string =>
    value
      ? fmt.date(value, { year: 'numeric', month: 'short', day: 'numeric' })
      : t('dashboard.keys.never', 'Never');
  const statusLabel = (status: string): string =>
    status === 'active'
      ? t('dashboard.keys.status_active', 'active')
      : status === 'revoked'
        ? t('dashboard.keys.status_revoked', 'revoked')
        : status;
  const [newApiKey, setNewApiKey] = useState<string | null>(null);
  const [showKey, setShowKey] = useState(false);
  const [revealedKeys, setRevealedKeys] = useState<Set<string>>(new Set());
  // Saved keys revealed on this page, by prefix; never stored anywhere else.
  const [keyValues, setKeyValues] = useState<Record<string, string>>({});
  const [action, setAction] = useState<KeyAction | null>(null);
  const [keyName, setKeyName] = useState('');

  const [projectId, setProjectId] = useState('');
  const [projectDialog, setProjectDialog] = useState<ProjectDialog | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const nameInputRef = useRef<HTMLInputElement>(null);
  const submittingRef = useRef(false);

  const { data: apiKeysResponse, isLoading: isLoadingKeys, error: apiKeysError } = useApiKeys();
  const { data: projects, error: projectsError } = useProjects();
  const createMutation = useCreateApiKey();
  const deleteMutation = useDeleteApiKey();
  const regenerateMutation = useRegenerateApiKey();
  const renameMutation = useRenameApiKey();
  const revealMutation = useRevealApiKey();

  const isLoading =
    createMutation.isPending ||
    deleteMutation.isPending ||
    regenerateMutation.isPending ||
    renameMutation.isPending;

  const apiKeys = apiKeysResponse?.keys ?? [];
  const revokedKeys = apiKeys.filter((key) => key.status === 'revoked');
  const projectList = projects ?? [];
  // Until the projects have loaded, nothing is known about them: show the keys
  // as a plain list and do not take an absent list for "no projects".
  const projectsKnown = projects !== undefined && !projectsError;
  const projectIds = new Set(projectList.map((project) => project.id));
  // Keys of an archived project, which are revoked and kept for their history.
  const orphanKeys = projectsKnown
    ? apiKeys.filter((key) => !key.project_id || !projectIds.has(key.project_id))
    : [];
  const defaultProject = projectList.find((project) => project.is_default);
  // Projects stay out of sight until the account uses them: with only an
  // unlimited Default project and no keys of an archived one, the page is a
  // plain list of keys.
  const grouped =
    projectsKnown &&
    (projectList.length > 1 || projectList.some(projectHasLimits) || orphanKeys.length > 0);

  function showNewKey(value: string): void {
    setNewApiKey(value);
    setShowKey(true);
  }

  function openAction(next: KeyAction): void {
    setKeyName(next.type === 'rename' ? (next.key.name ?? '') : '');

    if (next.type === 'create') {
      setProjectId(next.projectId ?? projects?.find((project) => project.is_default)?.id ?? '');
    }
    setActionError(null);
    setAction(next);
  }

  function closeAction(): void {
    if (submittingRef.current) return;
    setAction(null);
  }

  async function confirmAction(): Promise<void> {
    if (!action || submittingRef.current) return;
    const name = cleanName(keyName);
    if (action.type === 'rename' && name === (action.key.name ?? null)) {
      setAction(null);
      return;
    }
    submittingRef.current = true;
    setActionError(null);
    try {
      if (action.type === 'create') {
        const response = await createMutation.mutateAsync({ name, projectId: projectId || null });
        showNewKey(response.api_key);
        toast.success(
          t('dashboard.keys.created_toast', 'API Key created successfully! Please save it now.'),
        );
      } else if (action.type === 'rename') {
        await renameMutation.mutateAsync({ keyPrefix: action.key.key_prefix, name });
        toast.success(t('dashboard.keys.renamed_toast', 'API key renamed.'));
      } else if (action.type === 'regenerate') {
        const response = await regenerateMutation.mutateAsync(action.key.key_prefix);
        showNewKey(response.api_key);
        toast.success(
          t(
            'dashboard.keys.regenerated_toast',
            'API Key regenerated successfully! Please save it now.',
          ),
        );
      } else {
        await deleteMutation.mutateAsync(action.key.key_prefix);
        setNewApiKey(null);
        setShowKey(false);
        toast.success(
          action.key.status === 'active'
            ? t('dashboard.keys.revoked_toast', 'API key revoked. It can no longer be used.')
            : t('dashboard.keys.removed_toast', 'API Key removed.'),
        );
      }
      setAction(null);
    } catch (err) {
      setActionError(getErrorMessage(err));
    } finally {
      submittingRef.current = false;
    }
  }

  const editingName = action?.type === 'create' || action?.type === 'rename';
  const actionLabel =
    action?.type === 'create'
      ? t('dashboard.keys.create', 'Create API key')
      : action?.type === 'rename'
        ? t('dashboard.keys.rename', 'Rename')
        : action?.type === 'regenerate'
          ? t('dashboard.keys.regenerate', 'Regenerate')
          : action?.type === 'delete' && action.key.status === 'active'
            ? t('dashboard.keys.revoke', 'Revoke')
            : t('dashboard.keys.remove', 'Remove');
  const actionDescription =
    action?.type === 'create'
      ? t(
          'dashboard.keys.name_prompt',
          'Name this key (optional), for example "laptop" or "CI". All of your keys share your account\'s quota; each can also have limits of its own.',
        )
      : action?.type === 'rename'
        ? t('dashboard.keys.rename_prompt', 'Rename this key. Leave it blank to remove the name.')
        : action?.type === 'regenerate'
          ? t(
              'dashboard.keys.confirm_regenerate',
              'Regenerate API Key? The old key will be immediately invalidated. The key keeps its name, limits and spend.',
            )
          : action?.type === 'delete' && action.key.status === 'active'
            ? t(
                'dashboard.keys.confirm_revoke',
                'This key will stop working immediately. Its usage history will remain available.',
              )
            : t('dashboard.keys.confirm_remove', 'Remove this revoked API Key from the dashboard?');

  /** The key's full value when this page holds it: revealed here, or from an older gateway. */
  function keyValue(apiKey: ApiKeyListItem): string | null {
    return keyValues[apiKey.key_prefix] ?? apiKey.api_key ?? null;
  }

  /** Fetch a saved key's full value, then show or copy it. */
  async function reveal(apiKey: ApiKeyListItem, then: 'show' | 'copy'): Promise<void> {
    if (revealMutation.isPending) return;
    const prefix = apiKey.key_prefix;
    try {
      const response = await revealMutation.mutateAsync(prefix);
      setKeyValues((prev) => ({ ...prev, [prefix]: response.api_key }));
      if (then === 'copy') handleCopyKey(response.api_key);
      else setRevealedKeys((prev) => new Set(prev).add(prefix));
    } catch (err) {
      toast.error(getErrorMessage(err));
    }
  }

  function toggleReveal(apiKey: ApiKeyListItem): void {
    const prefix = apiKey.key_prefix;
    if (!keyValue(apiKey)) {
      void reveal(apiKey, 'show');
      return;
    }
    setRevealedKeys((prev) => {
      const next = new Set(prev);
      if (next.has(prefix)) next.delete(prefix);
      else next.add(prefix);
      return next;
    });
  }

  function copyKey(apiKey: ApiKeyListItem): void {
    const value = keyValue(apiKey);
    if (value) handleCopyKey(value);
    else void reveal(apiKey, 'copy');
  }

  function handleCopyKey(value: string): void {
    navigator.clipboard.writeText(value).then(
      () => toast.success(t('dashboard.keys.copied_toast', 'API key copied to clipboard')),
      () =>
        toast.error(
          t('dashboard.keys.copy_failed', 'Could not copy the key. Show it and copy it instead.'),
        ),
    );
  }

  function renderRow(apiKey: ApiKeyListItem): JSX.Element {
    const value = keyValue(apiKey);
    const canReveal = Boolean(value) || Boolean(apiKey.revealable);
    const revealed = revealedKeys.has(apiKey.key_prefix);
    const shownValue = value && revealed ? value : apiKey.key_masked;
    return (
      <div
        key={apiKey.key_prefix}
        className="grid grid-cols-[minmax(0,1fr)_auto] gap-x-4 gap-y-3 px-4 py-4 lg:col-span-full lg:grid-cols-subgrid lg:items-center"
      >
        <div className="col-span-full min-w-0 lg:col-span-1">
          <p className="mb-1.5 flex min-w-0 flex-wrap items-baseline gap-x-2 text-sm">
            <Link
              href={keyDetailHref(apiKey.key_prefix)}
              title={apiKey.name ?? undefined}
              className={`truncate hover:underline ${
                apiKey.name ? 'font-medium text-gray-900' : 'italic text-gray-500'
              }`}
            >
              {apiKey.name ?? t('dashboard.keys.unnamed', 'Unnamed key')}
            </Link>
            <svg
              aria-hidden="true"
              className="h-3 w-3 shrink-0 self-center text-gray-400"
              fill="none"
              viewBox="0 0 24 24"
              stroke="currentColor"
            >
              <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M9 5l7 7-7 7" />
            </svg>
            {grouped && !projectIds.has(apiKey.project_id ?? '') && apiKey.project_name && (
              <span className="rounded bg-gray-100 px-1.5 py-0.5 text-xs text-gray-600">
                {apiKey.project_name}
              </span>
            )}
            {apiKey.status === 'active' && (
              <span className="text-xs text-gray-500">{limitsSummary(apiKey, t, money.value)}</span>
            )}
          </p>
          <div className="grid grid-cols-[minmax(0,1fr)_2rem_2rem] items-center gap-2">
            <code
              className={`min-w-0 flex-1 rounded-md bg-gray-50 px-3 py-2 text-sm text-gray-800 ring-1 ring-inset ring-gray-200 ${revealed ? 'break-all' : 'truncate'}`}
            >
              {shownValue}
            </code>
            {canReveal && (
              <>
                <button
                  type="button"
                  onClick={() => toggleReveal(apiKey)}
                  title={
                    revealed
                      ? t('dashboard.keys.hide', 'Hide key')
                      : t('dashboard.keys.show', 'Show key')
                  }
                  aria-label={
                    revealed
                      ? t('dashboard.keys.hide', 'Hide key')
                      : t('dashboard.keys.show', 'Show key')
                  }
                  className="inline-flex h-8 w-8 items-center justify-center rounded-md text-gray-500 hover:bg-gray-100 hover:text-gray-700 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-gray-400"
                >
                  {revealed ? <EyeOffIcon /> : <EyeIcon />}
                </button>
                <button
                  type="button"
                  onClick={() => copyKey(apiKey)}
                  title={t('dashboard.keys.copy', 'Copy key')}
                  aria-label={t('dashboard.keys.copy', 'Copy key')}
                  className="inline-flex h-8 w-8 items-center justify-center rounded-md text-gray-500 hover:bg-gray-100 hover:text-gray-700 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-gray-400"
                >
                  <CopyIcon />
                </button>
              </>
            )}
          </div>
          {!canReveal && apiKey.status === 'active' && (
            <p className="mt-1 text-xs text-gray-500">
              {t(
                'dashboard.keys.full_key_once',
                'Full key is only shown immediately after creation or regeneration.',
              )}
            </p>
          )}
        </div>
        <span
          className={`col-start-1 row-start-2 inline-flex h-6 w-fit items-center self-center whitespace-nowrap rounded-full lg:col-start-auto lg:row-start-auto px-2.5 text-xs font-medium capitalize ring-1 ring-inset ${statusClassName(
            apiKey.status,
          )}`}
        >
          {statusLabel(apiKey.status)}
        </span>
        <div
          className="col-span-full whitespace-nowrap text-sm text-gray-600 lg:col-span-1"
          title={apiKey.created_at ? fmt.dateTime(apiKey.created_at) : undefined}
        >
          <span className="lg:hidden font-medium text-gray-500">
            {t('dashboard.keys.created_inline', 'Created: ')}
          </span>
          {formatDate(apiKey.created_at)}
        </div>
        <div
          className="col-span-full whitespace-nowrap text-sm text-gray-600 lg:col-span-1"
          title={apiKey.last_used_at ? fmt.dateTime(apiKey.last_used_at) : undefined}
        >
          <span className="lg:hidden font-medium text-gray-500">
            {t('dashboard.keys.last_used_inline', 'Last used: ')}
          </span>
          {formatDate(apiKey.last_used_at)}
        </div>
        <div className="col-span-full text-sm text-gray-600 lg:col-span-1">
          <span className="lg:hidden font-medium text-gray-500">
            {t('dashboard.keys.spend_inline', 'Spend: ')}
          </span>
          <span className="whitespace-nowrap">
            {fill(t('dashboard.keys.spent_today', '{amount} today'), {
              amount: money.format(
                money.amount(apiKey, 'spent_today') ?? 0,
                undefined,
                money.sourceCurrency(apiKey),
              ),
            })}
          </span>{' '}
          <span aria-hidden="true" className="text-gray-400 lg:hidden">
            ·
          </span>{' '}
          <span className="whitespace-nowrap text-gray-500 lg:block">
            {fill(t('dashboard.keys.spent_month', '{amount} this month'), {
              amount: money.format(
                money.amount(apiKey, 'spent_month') ?? 0,
                undefined,
                money.sourceCurrency(apiKey),
              ),
            })}
          </span>
        </div>
        <div className="col-start-2 row-start-2 flex justify-end lg:col-start-auto lg:row-start-auto">
          {apiKey.status === 'active' || apiKey.status === 'revoked' ? (
            <KeyActionsMenu
              label={fill(t('dashboard.keys.more_actions', 'Actions for {name}'), {
                name: apiKey.name ?? apiKey.key_prefix,
              })}
              disabled={isLoading}
              items={
                apiKey.status === 'active'
                  ? [
                      {
                        label: t('dashboard.keys.limits', 'Limits'),
                        onSelect: () => router.push(keyDetailHref(apiKey.key_prefix)),
                      },
                      {
                        label: t('dashboard.keys.rename', 'Rename'),
                        onSelect: () => openAction({ type: 'rename', key: apiKey }),
                      },
                      {
                        label: t('dashboard.keys.regenerate', 'Regenerate'),
                        onSelect: () => openAction({ type: 'regenerate', key: apiKey }),
                      },
                      {
                        label: t('dashboard.keys.revoke', 'Revoke'),
                        danger: true,
                        onSelect: () => openAction({ type: 'delete', key: apiKey }),
                      },
                    ]
                  : [
                      {
                        label: t('dashboard.keys.remove', 'Remove'),
                        danger: true,
                        onSelect: () => openAction({ type: 'delete', key: apiKey }),
                      },
                    ]
              }
            />
          ) : (
            <span className="text-sm text-gray-500">
              {t('dashboard.keys.no_actions', 'No actions')}
            </span>
          )}
        </div>
      </div>
    );
  }

  function renderTable(keys: ApiKeyListItem[]): JSX.Element {
    return (
      <div className={`rounded-lg ring-1 ring-gray-200 ${GRID_COLUMNS}`}>
        <div className="hidden gap-4 whitespace-nowrap rounded-t-lg bg-gray-50 px-4 py-3 text-xs font-medium uppercase tracking-wide text-gray-500 lg:col-span-full lg:grid lg:grid-cols-subgrid lg:items-center">
          <span>{t('dashboard.keys.col_key', 'API Key')}</span>
          <span>{t('dashboard.keys.col_status', 'Status')}</span>
          <span>{t('dashboard.keys.col_created', 'Created')}</span>
          <span>{t('dashboard.keys.col_last_used', 'Last Used')}</span>
          <span>{t('dashboard.keys.col_spend', 'Spend (UTC)')}</span>
          <span className="text-right">{t('dashboard.keys.col_actions', 'Actions')}</span>
        </div>
        <div className="divide-y divide-gray-200 lg:contents">{keys.map(renderRow)}</div>
      </div>
    );
  }

  function renderProject(project: Project): JSX.Element {
    const keys = apiKeys.filter((key) => key.project_id === project.id);
    return (
      <section key={project.id} aria-label={project.name} className="space-y-3">
        <div className="flex flex-col gap-2 sm:flex-row sm:items-start sm:justify-between">
          <div className="min-w-0">
            <h3 className="flex flex-wrap items-baseline gap-x-2 text-sm">
              <span className="font-medium text-gray-900">{project.name}</span>
              {/* Default needs its badge only once it has been renamed. */}
              {project.is_default && project.name !== 'Default' && (
                <span className="rounded bg-blue-50 px-1.5 py-0.5 text-xs text-blue-700">
                  {t('dashboard.projects.default_badge', 'Default')}
                </span>
              )}
            </h3>
            <p className="mt-1 text-xs text-gray-500">{projectSummary(project, t, money)}</p>
          </div>
          <div className="flex shrink-0 items-center gap-2">
            <Button
              variant="secondary"
              size="sm"
              onClick={() => openAction({ type: 'create', projectId: project.id })}
              disabled={isLoading}
            >
              {t('dashboard.keys.add_key', 'Add key')}
            </Button>
            <KeyActionsMenu
              label={fill(t('dashboard.keys.project_actions', 'Actions for {name}'), {
                name: project.name,
              })}
              disabled={isLoading}
              items={[
                {
                  label: t('dashboard.projects.edit_limits', 'Edit limits'),
                  onSelect: () => setProjectDialog({ mode: 'edit', project }),
                },
                ...(project.is_default
                  ? []
                  : [
                      {
                        label: t('dashboard.projects.archive', 'Archive'),
                        danger: true,
                        onSelect: () => setProjectDialog({ mode: 'archive', project }),
                      },
                    ]),
              ]}
            />
          </div>
        </div>
        {keys.length > 0 ? (
          renderTable(liveFirst(keys))
        ) : (
          <div className="rounded-lg bg-gray-50 px-4 py-4 text-sm text-gray-600 ring-1 ring-inset ring-gray-200">
            {t('dashboard.keys.project_empty', 'No keys in this project yet.')}
          </div>
        )}
      </section>
    );
  }

  return (
    <div className="rounded-xl bg-white p-4 shadow-sm ring-1 ring-gray-200 sm:p-6">
      <div className="mb-4 flex flex-wrap justify-end gap-2">
        {!isLoadingKeys && (
          <div className="flex shrink-0 gap-2">
            <Button
              variant="secondary"
              onClick={() => setProjectDialog({ mode: 'create' })}
              disabled={isLoading}
            >
              {t('dashboard.keys.new_project', 'New project')}
            </Button>
            <Button
              onClick={() => openAction({ type: 'create' })}
              disabled={isLoading}
              isLoading={createMutation.isPending}
            >
              {t('dashboard.keys.create', 'Create API key')}
            </Button>
          </div>
        )}
      </div>

      {showKey && newApiKey && (
        <div className="mb-6 rounded-lg bg-yellow-50 p-4 ring-1 ring-inset ring-yellow-200">
          <p className="text-sm font-medium text-yellow-800 mb-2">
            {t('dashboard.keys.save_now', 'Save this key securely.')}
          </p>
          <div className="flex items-center gap-2">
            <code className="min-w-0 flex-1 break-all rounded-md bg-gray-50 px-3 py-2 text-sm text-gray-800 ring-1 ring-inset ring-gray-200">
              {newApiKey}
            </code>
            <button
              type="button"
              onClick={() => handleCopyKey(newApiKey)}
              title={t('dashboard.keys.copy', 'Copy key')}
              aria-label={t('dashboard.keys.copy', 'Copy key')}
              className="rounded-md p-1.5 text-gray-500 hover:bg-gray-100 hover:text-gray-700"
            >
              <CopyIcon />
            </button>
          </div>
        </div>
      )}

      {apiKeysError && (
        <div className="mb-4 rounded-md bg-red-50 px-4 py-3 text-sm text-red-700 ring-1 ring-inset ring-red-200">
          {t('dashboard.keys.load_failed', 'Failed to load API keys. Please try again later.')}
        </div>
      )}

      {isLoadingKeys && (
        <div className="mb-4 text-sm text-gray-500">{t('common.loading', 'Loading...')}</div>
      )}

      {!isLoadingKeys && !apiKeysError && !grouped && apiKeys.length === 0 && (
        <div className="rounded-lg bg-gray-50 px-4 py-5 text-sm text-gray-600 ring-1 ring-inset ring-gray-200">
          {t('dashboard.keys.empty', 'No API keys yet. Create one to start using the API.')}
        </div>
      )}

      {projectsError && (
        <div className="mb-4 rounded-md bg-red-50 px-4 py-3 text-sm text-red-700 ring-1 ring-inset ring-red-200">
          {t('dashboard.projects.load_failed', 'Failed to load projects. Please try again later.')}
        </div>
      )}

      {!grouped && apiKeys.length > 0 && renderTable(liveFirst(apiKeys))}

      {!grouped && projectsKnown && defaultProject && (
        <p className="mt-3 text-sm text-gray-500">
          {t(
            'dashboard.keys.default_project_hint',
            'Your keys share the Default project, which has no limits of its own.',
          )}{' '}
          <button
            type="button"
            className="font-medium text-gray-700 underline hover:text-gray-900"
            onClick={() => setProjectDialog({ mode: 'edit', project: defaultProject })}
            disabled={isLoading}
          >
            {t('dashboard.keys.default_project_limits', 'Set limits for Default')}
          </button>
        </p>
      )}

      {grouped && (
        <div className="space-y-4">
          {projectList.map(renderProject)}
          {orphanKeys.length > 0 && (
            <section
              aria-label={t('dashboard.keys.archived_projects', 'Archived projects')}
              className="space-y-3"
            >
              <h3 className="text-sm font-medium text-gray-900">
                {t('dashboard.keys.archived_projects', 'Archived projects')}
              </h3>
              {renderTable(liveFirst(orphanKeys))}
            </section>
          )}
        </div>
      )}

      {revokedKeys.length > 0 && (
        <p className="mt-3 text-sm text-gray-500">
          {t(
            'dashboard.keys.revoked_hint',
            'Revoked keys can no longer call the API. They are kept here so you can review their usage history.',
          )}
        </p>
      )}
      {action && (
        <ConfirmDialog
          title={actionLabel}
          confirmLabel={actionLabel}
          cancelLabel={t('common.cancel', 'Cancel')}
          busyLabel={t('common.loading', 'Loading...')}
          busy={isLoading}
          tone={editingName ? 'default' : 'danger'}
          error={actionError}
          initialFocusRef={editingName ? nameInputRef : undefined}
          onConfirm={() => void confirmAction()}
          onCancel={closeAction}
        >
          <p>{actionDescription}</p>
          {action.type !== 'create' && (
            <p className="rounded-md bg-gray-50 p-2 font-medium text-gray-700">
              {action.key.name ? `${action.key.name} · ` : ''}
              {action.key.key_masked}
            </p>
          )}
          {editingName && (
            <form
              onSubmit={(event) => {
                event.preventDefault();
                void confirmAction();
              }}
            >
              <InputField
                ref={nameInputRef}
                label={t('dashboard.keys.name_label', 'Name (optional)')}
                value={keyName}
                onChange={(event) => setKeyName(event.target.value)}
                maxLength={64}
                disabled={isLoading}
                autoComplete="off"
              />
              <button type="submit" className="hidden" tabIndex={-1} disabled={isLoading} />
            </form>
          )}
          {action.type === 'create' && grouped && (
            <label className="block">
              <span className="text-sm font-medium text-gray-700">
                {t('dashboard.keys.project_label', 'Project')}
              </span>
              <Select
                value={projectId}
                onValueChange={setProjectId}
                options={(projects ?? []).map((project) => ({
                  value: project.id,
                  label: project.name,
                  description: project.is_default
                    ? t('dashboard.keys.project_default', 'Default')
                    : undefined,
                }))}
                placeholder={t('dashboard.keys.project_placeholder', 'Account default')}
                aria-label={t('dashboard.keys.project_label', 'Project')}
                disabled={isLoading}
                size="lg"
                className="mt-1.5 h-[42px] w-full"
              />
            </label>
          )}
        </ConfirmDialog>
      )}
      <ProjectDialogs dialog={projectDialog} onClose={() => setProjectDialog(null)} />
    </div>
  );
}
