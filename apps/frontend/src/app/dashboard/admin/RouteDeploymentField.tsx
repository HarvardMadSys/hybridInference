import { useT } from '@/components/providers/useT';
import type { RouteDeploymentType } from '@/lib/api/admin';
import { Select } from '@/components/ui/Select';

const LOCAL_HOSTS = new Set(['localhost', '127.0.0.1', '0.0.0.0', 'host.docker.internal']);
const ENGINE_PROVIDERS = new Set(['vllm', 'sglang']);

/**
 * Prefill a route's explicit deployment classification from its provider and base URL host.
 * Used only as an initial form default; `'auto'` is never persisted.
 */
export function inferDeploymentType(
  baseUrl: string | null | undefined,
  provider?: string | null,
): RouteDeploymentType {
  if (provider && ENGINE_PROVIDERS.has(provider.trim().toLowerCase())) {
    return 'self_hosted';
  }
  const trimmed = baseUrl?.trim();
  if (!trimmed) return 'provider_api';
  try {
    const parsed = new URL(trimmed.includes('://') ? trimmed : `https://${trimmed}`);
    return LOCAL_HOSTS.has(parsed.hostname.toLowerCase()) ? 'self_hosted' : 'provider_api';
  } catch {
    return 'provider_api';
  }
}

export function RouteDeploymentField({
  id,
  value,
  onChange,
  disabled = false,
}: {
  id: string;
  value: RouteDeploymentType;
  onChange: (value: RouteDeploymentType) => void;
  disabled?: boolean;
}) {
  const t = useT();
  return (
    <div className="mt-3">
      <label className="text-[12px] font-medium text-gray-500" htmlFor={id}>
        {t('admin.routing.deployment_type', 'Deployment type')}
      </label>
      <Select<RouteDeploymentType>
        id={id}
        value={value}
        aria-describedby={`${id}-help`}
        onValueChange={onChange}
        disabled={disabled}
        options={[
          {
            value: 'self_hosted',
            label: t('admin.routing.deployment_self_hosted', 'Self-hosted engine'),
          },
          {
            value: 'provider_api',
            label: t('admin.routing.deployment_provider_api', 'Provider API'),
          },
        ]}
        size="lg"
        className="mt-1 w-full"
      />
      <p id={`${id}-help`} className="mt-1 text-[12px] text-gray-500">
        {t(
          'admin.routing.deployment_help',
          'Choose Self-hosted engine for your own inference server, including a LAN or cluster address, to use the engine queue limit. Provider API uses provider/key concurrency limits. This does not change the URL.',
        )}
      </p>
    </div>
  );
}
