'use client';

import { useId, useState } from 'react';

import { isDocumentKeptSignedOut, OPENINFRA_HISTORY_PASSWORD_KEY } from '@/lib/api/client';
import { announceCredentialKept } from '@/lib/auth/tabCredentials';
import { fill } from '@/lib/utils/interpolate';
import type { InfraFormat } from './format';
import { InfraDialog, smallButton } from './InfraDialog';
import { GRAINS, grainAccess } from './model';

/**
 * The password this tab last gave for a fine history; '' for none. A document
 * that runs the analytics counter drops it (keepDocumentSignedOut) and reads
 * none, should one have been kept since.
 */
export function savedPassword(): string {
  if (isDocumentKeptSignedOut()) return '';
  try {
    return window.sessionStorage.getItem(OPENINFRA_HISTORY_PASSWORD_KEY) ?? '';
  } catch {
    return '';
  }
}

/**
 * Keep `password` for this tab, or forget the one kept when it is ''. A
 * document that runs the analytics counter keeps none. Keeping one tells the
 * documents that run the counter, so Chrome evicts any it has cached rather
 * than show it again with the password in the tab (tabCredentials.ts).
 */
export function savePassword(password: string): void {
  try {
    if (!password) window.sessionStorage.removeItem(OPENINFRA_HISTORY_PASSWORD_KEY);
    else if (!isDocumentKeptSignedOut()) {
      window.sessionStorage.setItem(OPENINFRA_HISTORY_PASSWORD_KEY, password);
      announceCredentialKept();
    }
  } catch {
    // Without storage the password lasts until the page is reloaded.
  }
}

/** A spacing in the reader's words: "5s", "20m", "1h". */
export function grainLabel(seconds: number, f: InfraFormat): string {
  const { t } = f;
  if (seconds < 60) {
    return fill(t('openinfra.grain.seconds', '{count}s'), { count: String(seconds) });
  }
  if (seconds < 3600) {
    return fill(t('openinfra.grain.minutes', '{count}m'), { count: String(seconds / 60) });
  }
  return fill(t('openinfra.grain.hours', '{count}h'), { count: String(seconds / 3600) });
}

/**
 * The spacing of the charts' points over the last `hours`: the range's own
 * (Auto) or one the reader picks, down to five seconds, or to a second for an
 * administrator (`admin`). A spacing that needs the password says so, one too
 * fine for the range to be served is disabled, and one only an administrator
 * may read is not offered to anyone else.
 */
export function GrainControl({
  hours,
  grain,
  admin,
  f,
  onChoose,
}: {
  hours: number;
  grain: number | null;
  admin: boolean;
  f: InfraFormat;
  onChoose: (grain: number | null) => void;
}) {
  const { t } = f;
  const id = useId();
  return (
    <div className="flex items-center gap-1.5">
      <label htmlFor={id} className="text-sm text-gray-600">
        {t('openinfra.grain.label', 'Granularity')}
      </label>
      <select
        id={id}
        value={grain === null ? 'auto' : String(grain)}
        onChange={(event) =>
          onChoose(event.target.value === 'auto' ? null : Number(event.target.value))
        }
        className="rounded-md border border-gray-200 bg-white px-2 py-1 text-sm font-medium tabular-nums text-gray-700"
      >
        <option value="auto">{t('openinfra.grain.auto', 'Auto')}</option>
        {GRAINS.map((seconds) => {
          const access = grainAccess(hours, seconds, admin);
          if (access === 'admin') return null;
          const label = grainLabel(seconds, f);
          return (
            <option key={seconds} value={seconds} disabled={access === 'refused'}>
              {access === 'password'
                ? fill(t('openinfra.grain.needs_password', '{grain} · password'), { grain: label })
                : label}
            </option>
          );
        })}
      </select>
    </div>
  );
}

/** Asks for the password a fine history needs; `wrong` says the last one was refused. */
export function GrainPasswordDialog({
  wrong,
  f,
  onSubmit,
  onClose,
}: {
  wrong: boolean;
  f: InfraFormat;
  onSubmit: (password: string) => void;
  onClose: () => void;
}) {
  const { t } = f;
  const id = useId();
  const [value, setValue] = useState('');
  return (
    <InfraDialog
      title={t('openinfra.grain.password_title', 'Password needed')}
      onClose={onClose}
      actions={
        <button type="button" className={smallButton} onClick={onClose}>
          {t('openinfra.grain.cancel', 'Cancel')}
        </button>
      }
      description={
        <p>
          {t(
            'openinfra.grain.password_desc',
            'This much detail, more than 7,200 points a line (five-second points over more than 10 hours, for example), needs the password.',
          )}
        </p>
      }
    >
      <form
        className="space-y-3"
        onSubmit={(event) => {
          event.preventDefault();
          if (value) onSubmit(value);
        }}
      >
        <label className="block text-sm font-medium text-gray-700" htmlFor={id}>
          {t('openinfra.grain.password', 'Password')}
        </label>
        <input
          id={id}
          type="password"
          data-autofocus
          autoComplete="off"
          value={value}
          onChange={(event) => setValue(event.target.value)}
          className="w-full rounded-md border border-gray-300 bg-white px-3 py-2 text-sm text-gray-900"
        />
        {wrong ? (
          <p role="alert" className="text-sm text-red-600">
            {t('openinfra.grain.password_wrong', 'That password is not right.')}
          </p>
        ) : null}
        <button
          type="submit"
          disabled={!value}
          className="w-full rounded-md bg-gray-900 px-3 py-2 text-sm font-medium text-white hover:bg-gray-700 disabled:opacity-60"
        >
          {t('openinfra.grain.password_submit', 'Show')}
        </button>
      </form>
    </InfraDialog>
  );
}
