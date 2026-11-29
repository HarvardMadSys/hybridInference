'use client';

import { useState } from 'react';

import { EXPORT_DAYS, exportOpenInfra, type ExportDays } from '@/lib/api/openinfra';
import { getErrorMessage } from '@/lib/utils/errors';
import { saveFile } from './download';
import type { InfraFormat } from './format';
import { grainLabel } from './GrainControl';
import { InfraDialog, smallButton } from './InfraDialog';
import { exportAllows, GRAINS } from './model';

/** The most days, up to `wanted`, that may be exported a point per `grain` seconds. */
function daysFor(grain: number | null, wanted: ExportDays): ExportDays {
  const allowed = EXPORT_DAYS.filter((d) => d <= wanted && exportAllows(d, grain));
  return allowed.length ? allowed[allowed.length - 1] : EXPORT_DAYS[0];
}

/**
 * Export, for an administrator: up to 30 days of history, the identities and
 * the served totals as one JSON file, through the admin API as this tab's
 * session. The history's spacing starts as the charts' (`grain`, null for
 * Auto); a spacing too fine for the days chosen shortens them.
 */
export function ExportControl({ f, grain }: { f: InfraFormat; grain: number | null }) {
  const { t } = f;
  const [open, setOpen] = useState(false);
  const [days, setDays] = useState<ExportDays>(30);
  const [spacing, setSpacing] = useState<number | null>(grain);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const show = () => {
    setSpacing(grain);
    setDays(daysFor(grain, 30));
    setOpen(true);
  };

  const close = () => {
    if (busy) return;
    setOpen(false);
    setError(null);
  };

  const chooseSpacing = (g: number | null) => {
    setSpacing(g);
    if (!exportAllows(days, g)) setDays(daysFor(g, days));
  };

  const download = async () => {
    setBusy(true);
    setError(null);
    try {
      const { filename, blob } = await exportOpenInfra(days, spacing);
      saveFile(filename, blob, 'application/json');
      setOpen(false);
    } catch (err) {
      setError(getErrorMessage(err));
    } finally {
      setBusy(false);
    }
  };

  return (
    <>
      <button type="button" className={smallButton} onClick={show}>
        {t('openinfra.export.open', 'Export')}
      </button>
      {open ? (
        <InfraDialog
          title={t('openinfra.export.title', 'Export data')}
          onClose={close}
          actions={
            <button type="button" className={smallButton} onClick={close} disabled={busy}>
              {t('openinfra.export.cancel', 'Cancel')}
            </button>
          }
          description={
            <p>
              {t(
                'openinfra.export.desc',
                'Download up to 30 days of history at the granularity chosen, with the identities and the served totals, as JSON. At most 86,400 points a line (one-second points over a day). Administrators only.',
              )}
            </p>
          }
        >
          <form
            className="space-y-3"
            onSubmit={(event) => {
              event.preventDefault();
              void download();
            }}
          >
            <label className="block text-sm font-medium text-gray-700" htmlFor="openinfra-grain">
              {t('openinfra.grain.label', 'Granularity')}
            </label>
            <select
              id="openinfra-grain"
              value={spacing === null ? 'auto' : String(spacing)}
              onChange={(event) =>
                chooseSpacing(event.target.value === 'auto' ? null : Number(event.target.value))
              }
              className="w-full rounded-md border border-gray-300 bg-white px-3 py-2 text-sm text-gray-900"
            >
              <option value="auto">{t('openinfra.export.auto', 'Auto (1h)')}</option>
              {GRAINS.map((seconds) => (
                <option key={seconds} value={seconds}>
                  {grainLabel(seconds, f)}
                </option>
              ))}
            </select>
            <label className="block text-sm font-medium text-gray-700" htmlFor="openinfra-days">
              {t('openinfra.export.days', 'Days')}
            </label>
            <select
              id="openinfra-days"
              value={days}
              onChange={(event) => setDays(Number(event.target.value) as ExportDays)}
              className="w-full rounded-md border border-gray-300 bg-white px-3 py-2 text-sm text-gray-900"
            >
              {EXPORT_DAYS.map((d) => (
                <option key={d} value={d} disabled={!exportAllows(d, spacing)}>
                  {d}
                </option>
              ))}
            </select>
            {error ? (
              <p role="alert" className="text-sm text-red-600">
                {error}
              </p>
            ) : null}
            <button
              type="submit"
              disabled={busy}
              className="w-full rounded-md bg-gray-900 px-3 py-2 text-sm font-medium text-white hover:bg-gray-700 disabled:opacity-60"
            >
              {busy
                ? t('openinfra.export.downloading', 'Exporting…')
                : t('openinfra.export.download', 'Download JSON')}
            </button>
          </form>
        </InfraDialog>
      ) : null}
    </>
  );
}
