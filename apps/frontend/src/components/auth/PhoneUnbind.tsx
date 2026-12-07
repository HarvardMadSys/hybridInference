'use client';

import { useState } from 'react';
import { unbindPhone } from '@/lib/api/auth';
import { conflictMessage, getErrorMessage } from '@/lib/utils/errors';
import { useT } from '@/components/providers/useT';
import { Button } from '@/components/ui/Button';
import { InputField } from '@/components/ui/InputField';
import {
  SsoReauthConfirm,
  ssoReauthRequired,
  type SsoReauth,
} from '@/components/features/auth/SsoReauth';
import { AuthNotice } from './AuthForm';

/**
 * Remove the signed-in account's mobile number.
 *
 * The owner confirms with the account's password, or, for a member of an
 * organization (`useSsoReauth('unbind_phone')`), at its identity provider. A
 * code sent to the number is no proof: it may be someone else's. An account
 * whose only proof is its phone sets a password first. The gateway signs out
 * every other session of the account.
 */
export function PhoneUnbind({
  hasPassword,
  reauth,
  onSuccess,
}: {
  hasPassword: boolean;
  reauth: SsoReauth | null;
  onSuccess: () => Promise<void>;
}) {
  const t = useT();
  // Back from the provider, the confirmation it gave is shown at once.
  const [open, setOpen] = useState(Boolean(reauth?.confirmed));
  const [password, setPassword] = useState('');
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  if (!reauth && !hasPassword) {
    return (
      <p className="text-xs text-gray-500">
        {t(
          'auth.phone.unbind_needs_password',
          'To remove this number, set a password for this account first.',
        )}
      </p>
    );
  }

  if (!open) {
    return (
      <div className="flex justify-end">
        <Button type="button" variant="subtle" size="sm" onClick={() => setOpen(true)}>
          {t('auth.phone.unbind', 'Remove number')}
        </Button>
      </div>
    );
  }

  const submit = async () => {
    if (loading) return;
    if (reauth) {
      if (!reauth.confirmed) {
        setError(ssoReauthRequired(t, reauth.provider));
        return;
      }
    } else if (!password) {
      setError(
        t(
          'auth.phone.unbind_password_required',
          'Enter your current password to remove this number.',
        ),
      );
      return;
    }
    setLoading(true);
    setError(null);
    try {
      // Confirmed at the identity provider: the request carries no password.
      await unbindPhone(reauth ? {} : { password });
      reauth?.settle();
      setPassword('');
      await onSuccess();
    } catch (err) {
      reauth?.settle(err);
      // The number is the account's only way in: the gateway's sentence says so.
      setError(conflictMessage(err) ?? getErrorMessage(err));
    } finally {
      setLoading(false);
    }
  };

  return (
    <div className="space-y-3 rounded-lg border border-gray-200 bg-white px-4 py-3">
      <p className="text-sm text-gray-700">
        {t(
          'auth.phone.unbind_description',
          'The number will no longer sign in to this account, and every other device signed in to it is signed out.',
        )}
      </p>
      {error && <AuthNotice tone="error">{error}</AuthNotice>}
      {reauth ? (
        <SsoReauthConfirm reauth={reauth} disabled={loading} />
      ) : (
        <InputField
          label={t('auth.phone.current_password', 'Current password')}
          type="password"
          autoComplete="current-password"
          value={password}
          onChange={(event) => {
            setPassword(event.target.value);
            setError(null);
          }}
          disabled={loading}
        />
      )}
      <div className="flex justify-end gap-2">
        <Button
          type="button"
          variant="subtle"
          size="sm"
          disabled={loading}
          onClick={() => {
            setOpen(false);
            setPassword('');
            setError(null);
          }}
        >
          {t('auth.phone.unbind_cancel', 'Cancel')}
        </Button>
        <Button type="button" variant="danger" size="sm" isLoading={loading} onClick={submit}>
          {t('auth.phone.unbind_submit', 'Remove number')}
        </Button>
      </div>
    </div>
  );
}
