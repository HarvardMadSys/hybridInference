'use client';

import { useMoney } from '@/lib/hooks/useMoney';
import toast from 'react-hot-toast';
import { useModels } from '@/lib/hooks';
import type { ModelCatalogItem } from '@/lib/api/user';
import { useT } from '@/components/providers/useT';
import { useFormatter } from '@/lib/i18n/useFormatter';
import { fill } from '@/lib/utils/interpolate';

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

function formatTokenLimit(value: number): string {
  if (value >= 1_000_000) return `${(value / 1_000_000).toFixed(1)}M`;
  if (value >= 1_000) return `${Math.round(value / 1_000)}K`;
  return value.toLocaleString();
}

function ModelPricing({ model }: { model: ModelCatalogItem }): JSX.Element {
  const money = useMoney();
  const pricing = model.prices ?? (model.currency !== 'CNY' ? model.pricing : {});
  const currency = money.sourceCurrency(model);
  const t = useT();
  const rates = [
    [t('dashboard.models.price_input', 'Input'), pricing.prompt],
    [t('dashboard.models.price_output', 'Output'), pricing.completion],
    [t('dashboard.models.price_cache_hit', 'Cache hit'), pricing.input_cache_reads],
    [t('dashboard.models.price_cache_write', 'Cache write'), pricing.input_cache_writes],
  ] as const;
  const hasPrice = (value: string | undefined): value is string =>
    value !== undefined && value.trim() !== '';

  if (!rates.some(([, value]) => hasPrice(value))) return <>—</>;

  return (
    <dl className="space-y-0.5 whitespace-nowrap tabular-nums">
      {rates.map(([label, value], index) => {
        if (index >= 2 && !hasPrice(value)) return null;
        // Zero cache rates use the ordinary input rate in gateway billing.
        const effectiveValue = index >= 2 && Number(value) === 0 ? pricing.prompt : value;
        return (
          <div key={label} className="flex justify-end gap-2">
            <dt className="text-gray-500">{label}</dt>
            <dd>
              {hasPrice(effectiveValue)
                ? money.format(
                    Number(effectiveValue),
                    {
                      minimumFractionDigits: Math.min(
                        Math.max(2, effectiveValue.split('.')[1]?.length ?? 0),
                        20,
                      ),
                      maximumFractionDigits: 20,
                    },
                    currency,
                  )
                : '—'}
            </dd>
          </div>
        );
      })}
    </dl>
  );
}

export function isDashboardModelVisible(_model: ModelCatalogItem): boolean {
  return true;
}

export function ModelsSection(): JSX.Element {
  const money = useMoney();
  const { data, isLoading, error } = useModels();
  const models = (data?.data ?? []).filter(isDashboardModelVisible);
  // The heading names the currency the listed prices are in -- each response's
  // own, never the site's alone -- or none when they differ.
  const priceCurrencies = new Set(models.map((model) => money.sourceCurrency(model)));
  const priceCurrency = priceCurrencies.size === 1 ? [...priceCurrencies][0] : null;
  const t = useT();
  const fmt = useFormatter();

  const copyModelId = (modelId: string): void => {
    void navigator.clipboard.writeText(modelId);
    toast.success(t('dashboard.models.copied_toast', 'Model ID copied to clipboard'));
  };

  return (
    <div className="rounded-xl bg-white p-4 shadow-sm ring-1 ring-gray-200 sm:p-6">
      {models.length > 0 && (
        <div className="mb-2 flex justify-end">
          <span className="text-xs text-gray-500">
            {fill(
              models.length === 1
                ? t('dashboard.models.count_one', '{count} model')
                : t('dashboard.models.count_other', '{count} models'),
              { count: fmt.number(models.length) },
            )}
          </span>
        </div>
      )}

      {error && (
        <div className="rounded-md bg-red-50 px-3 py-2 text-xs text-red-700 ring-1 ring-inset ring-red-200">
          {t('dashboard.models.load_failed', 'Failed to load models. Please try again later.')}
        </div>
      )}

      {isLoading && (
        <div className="flex justify-center py-4">
          <div className="h-6 w-6 animate-spin rounded-full border-2 border-gray-300 border-t-blue-600" />
        </div>
      )}

      {!isLoading && !error && models.length === 0 && (
        <div className="rounded-lg bg-gray-50 px-3 py-3 text-xs text-gray-600 ring-1 ring-inset ring-gray-200">
          {t('dashboard.models.empty', 'No models are currently available for your account.')}
        </div>
      )}

      {!isLoading && !error && models.length > 0 && (
        // Below `sm` the context and output limits go under the model's name,
        // so the prices keep a column of their own and nothing scrolls off.
        <div className="overflow-x-auto -mx-1">
          <table className="w-full border-collapse text-left text-xs sm:min-w-[22rem]">
            <thead>
              <tr className="border-b border-gray-200 text-[11px] font-medium uppercase tracking-wide text-gray-500">
                <th className="py-1.5 pr-2">{t('dashboard.models.col_model', 'Model')}</th>
                <th className="hidden py-1.5 pr-2 whitespace-nowrap sm:table-cell">
                  {t('dashboard.models.col_limits', 'Ctx / out')}
                </th>
                <th className="py-1.5 text-right sm:whitespace-nowrap">
                  {priceCurrency
                    ? fill(t('dashboard.models.col_price', '{currency} / 1M tokens'), {
                        currency: priceCurrency,
                      })
                    : t('dashboard.models.col_price_any', 'Price / 1M tokens')}
                </th>
              </tr>
            </thead>
            <tbody className="text-gray-800">
              {models.map((model) => (
                <tr key={model.id} className="border-b border-gray-100 last:border-0">
                  <td className="py-2 pr-2 align-top sm:max-w-[14rem]">
                    <span className="flex min-w-0 items-center gap-1">
                      <span className="min-w-0 truncate font-mono text-xs text-gray-800">
                        {model.id}
                      </span>
                      <button
                        type="button"
                        onClick={() => copyModelId(model.id)}
                        aria-label={t('dashboard.models.copy', 'Copy model ID')}
                        title={t('dashboard.models.copy', 'Copy model ID')}
                        className="-my-1.5 inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-md text-gray-500 transition hover:bg-gray-100 hover:text-gray-700 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-gray-400"
                      >
                        <CopyIcon />
                      </button>
                    </span>
                    <div className="text-xs text-gray-500 sm:truncate">{model.name}</div>
                    <div className="text-xs tabular-nums text-gray-700 sm:hidden">
                      {t('dashboard.models.col_limits', 'Ctx / out')}{' '}
                      {formatTokenLimit(model.context_length)} /{' '}
                      {formatTokenLimit(model.max_output_length)}
                    </div>
                  </td>
                  <td className="hidden whitespace-nowrap py-2 pr-2 align-top tabular-nums text-gray-700 sm:table-cell">
                    {formatTokenLimit(model.context_length)} /{' '}
                    {formatTokenLimit(model.max_output_length)}
                  </td>
                  <td className="py-2 align-top text-right text-xs text-gray-600">
                    <ModelPricing model={model} />
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}
