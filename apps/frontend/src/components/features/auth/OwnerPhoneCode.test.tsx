// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';

import { LocaleProvider } from '@/components/providers/LocaleProvider';
import catalog from '@/lib/i18n/messages/zh-CN.json';
import { OwnerPhoneCode } from './OwnerPhoneCode';

vi.mock('@/components/providers/SiteConfigProvider', () => ({
  useSiteConfig: () => ({ branding: {} }),
}));
vi.mock('@/lib/api/auth', () => ({
  sendPhoneCode: vi.fn().mockResolvedValue({ message: 'sent', retry_after: 60 }),
}));

afterEach(cleanup);

it('says in Chinese which number the code went to', async () => {
  render(
    <LocaleProvider locale="zh-CN" catalog={catalog} moduleLocale="">
      <OwnerPhoneCode phone="+8613800138000" purpose="delete_account" value="" onChange={vi.fn()} />
    </LocaleProvider>,
  );

  fireEvent.click(screen.getByRole('button', { name: '发送验证码' }));

  expect(await screen.findByText('验证码已发送至 +8613800138000。')).toBeInTheDocument();
});
