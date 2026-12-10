// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

vi.mock('next/script', () => ({
  default: () => null,
}));

vi.mock('@/lib/api/auth', () => ({
  signup: vi.fn(),
  signupPhone: vi.fn(),
  sendPhoneCode: vi.fn(),
}));

import { signup, signupPhone, sendPhoneCode, type SignupResponse } from '@/lib/api/auth';
import { SiteConfigProvider } from '@/components/providers/SiteConfigProvider';
import { buildTimeSiteConfig } from '@/config/site-config';
import { APIError } from '@/lib/utils/errors';
import { NEUTRAL_AUTH_APPEARANCE } from '@/site-ui/appearance';
import SignupPage from './page';

const mockedSignup = vi.mocked(signup);

// The console's confirmations: age and the terms by default, and two more
// about research on a deployment that asks for research consent.
const CONSENT_CHECKBOXES = [
  /i confirm that i am at least 18 years old/i,
  /i agree to the terms of service/i,
] as const;
const RESEARCH_CONSENT_CHECKBOXES = [
  ...CONSENT_CHECKBOXES,
  /i consent to participate in this research/i,
  /i understand and consent to the sharing and possible public release/i,
] as const;

const RESEARCH_CONFIG = {
  ...buildTimeSiteConfig,
  features: { ...buildTimeSiteConfig.features, researchConsent: true },
};

function renderWithResearch(): void {
  render(
    <SiteConfigProvider initialConfig={RESEARCH_CONFIG}>
      <SignupPage />
    </SiteConfigProvider>,
  );
}

function scrollTermsTo(fraction: number): void {
  const region = screen.getByRole('region', { name: 'Terms of Service' });
  Object.defineProperty(region, 'scrollHeight', { configurable: true, value: 1000 });
  Object.defineProperty(region, 'clientHeight', { configurable: true, value: 200 });
  Object.defineProperty(region, 'scrollTop', { configurable: true, value: 800 * fraction });
  fireEvent.scroll(region);
}

function checkAllConsents(names: readonly RegExp[] = CONSENT_CHECKBOXES): void {
  scrollTermsTo(1);
  for (const name of names) {
    fireEvent.click(screen.getByRole('checkbox', { name }));
  }
}

function completeConsentStep(names: readonly RegExp[] = CONSENT_CHECKBOXES): void {
  checkAllConsents(names);
  fireEvent.click(screen.getByRole('button', { name: 'Continue' }));
}

function fillAccountForm(): void {
  fireEvent.change(screen.getByLabelText('Email'), {
    target: { value: 'admin@local.dev' },
  });
  fireEvent.change(screen.getByLabelText(/^Nickname/), {
    target: { value: 'Local Admin' },
  });
  fireEvent.change(screen.getByLabelText(/^Password/), {
    target: { value: 'LocalDemo1' },
  });
  fireEvent.change(screen.getByLabelText('Confirm Password'), {
    target: { value: 'LocalDemo1' },
  });
}

async function submitSignup(response: SignupResponse): Promise<void> {
  mockedSignup.mockResolvedValueOnce(response);
  render(<SignupPage />);

  completeConsentStep();
  fillAccountForm();
  fireEvent.click(screen.getByRole('button', { name: 'Sign Up' }));

  expect(await screen.findByText(response.message)).toBeInTheDocument();
}

describe('SignupPage', () => {
  it('keeps the login link after consent in classic mode', () => {
    render(<SignupPage />);
    completeConsentStep();
    expect(screen.getByRole('link', { name: 'Log In' })).toHaveAttribute('href', '/login');
  });

  afterEach(() => {
    cleanup();
    mockedSignup.mockReset();
    vi.mocked(signupPhone).mockReset();
    vi.mocked(sendPhoneCode).mockReset();
    vi.useRealTimers();
  });

  describe('consent step', () => {
    it('shows the age and terms confirmations before any account fields', () => {
      render(<SignupPage />);

      for (const name of CONSENT_CHECKBOXES) {
        expect(screen.getByRole('checkbox', { name })).not.toBeChecked();
      }
      expect(screen.getAllByRole('checkbox')).toHaveLength(2);
      expect(screen.queryByLabelText('Email')).not.toBeInTheDocument();
      expect(screen.queryByRole('button', { name: 'Sign Up' })).not.toBeInTheDocument();
    });

    it('makes no research claims unless the deployment asks for research consent', () => {
      render(<SignupPage />);

      expect(screen.queryByText(/experimental research service/i)).not.toBeInTheDocument();
      expect(screen.queryByRole('heading', { name: /research/i })).not.toBeInTheDocument();
      const terms = screen.getByRole('region', { name: 'Terms of Service' });
      expect(terms).not.toHaveTextContent(/research/i);
      expect(terms).not.toHaveTextContent(/open-sourced/i);
      expect(terms).toHaveTextContent(/request metadata may be logged/i);
    });

    it('with research consent, shows the research terms and four confirmations', () => {
      renderWithResearch();

      for (const name of RESEARCH_CONSENT_CHECKBOXES) {
        expect(screen.getByRole('checkbox', { name })).not.toBeChecked();
      }
      expect(
        screen.getByText(/is an experimental research service\. please read and confirm/i),
      ).toBeInTheDocument();
      const terms = screen.getByRole('region', { name: 'Terms of Service' });
      expect(terms).toHaveTextContent(/is an experimental research service that provides/i);
      expect(terms).toHaveTextContent(/may be published or open-sourced/i);
    });

    it('links back to sign-in exactly once', () => {
      // The step hands the cross-link to its frame, and the default card places
      // it after the confirmations. A second copy in the step's own body is
      // what made the card show two.
      render(<SignupPage />);

      const links = screen.getAllByRole('link', { name: 'Log In' });
      expect(links).toHaveLength(1);
      expect(links[0]).toHaveAttribute('href', '/login');
    });

    it('links to the full /terms page in a new tab', () => {
      render(<SignupPage />);

      const link = screen.getByRole('link', { name: /terms of service/i });
      expect(link).toHaveAttribute('href', '/terms');
      expect(link).toHaveAttribute('target', '_blank');
    });

    it('embeds the Terms of Service text in a scrollable region', () => {
      render(<SignupPage />);

      const region = screen.getByRole('region', { name: 'Terms of Service' });
      expect(region).toBeInTheDocument();
      expect(screen.getByRole('heading', { name: /logging and data use/i })).toBeInTheDocument();
      expect(screen.getByText(/you must be at least 18 years old/i)).toBeInTheDocument();
    });

    it('disables the Terms checkbox until the terms are scrolled to the bottom', () => {
      render(<SignupPage />);
      const checkbox = screen.getByRole('checkbox', { name: /i agree to the terms of service/i });

      expect(checkbox).toBeDisabled();
      expect(screen.getByText(/scroll to the end of the terms/i)).toBeInTheDocument();

      scrollTermsTo(0.5);
      expect(checkbox).toBeDisabled();

      scrollTermsTo(1);
      expect(checkbox).toBeEnabled();
      expect(screen.queryByText(/scroll to the end of the terms/i)).not.toBeInTheDocument();
    });

    it('keeps the Terms checkbox enabled after scrolling back up', () => {
      render(<SignupPage />);
      const checkbox = screen.getByRole('checkbox', { name: /i agree to the terms of service/i });

      scrollTermsTo(1);
      scrollTermsTo(0);

      expect(checkbox).toBeEnabled();
    });

    it('states that the service is for adults only', () => {
      render(<SignupPage />);

      expect(screen.getByText(/only to adults age 18 or older/i)).toBeInTheDocument();
    });

    it('describes what is logged for research and warns against sensitive data', () => {
      renderWithResearch();

      expect(screen.getByText(/prompts sent through/i)).toBeInTheDocument();
      expect(screen.getByText(/model responses/i)).toBeInTheDocument();
      expect(screen.getByText(/tool calls and tool outputs/i)).toBeInTheDocument();
      expect(
        screen.getByText(/do not submit passwords, credentials, confidential information/i),
      ).toBeInTheDocument();
    });

    it('says all data will be anonymized, in the data-sharing consent and in the terms', () => {
      renderWithResearch();

      expect(
        screen.getByText(
          /^all data will be anonymized before they are used for research or released: we remove or redact direct identifiers/i,
        ),
      ).toBeInTheDocument();
      expect(
        screen.getByText(
          /^all data will be anonymized before they are used for research or released: we sanitize all text/i,
        ),
      ).toBeInTheDocument();
    });

    it('explains public release, sanitization limits, and irreversibility', () => {
      renderWithResearch();

      expect(screen.getByText(/released as a research dataset/i)).toBeInTheDocument();
      expect(
        screen.getByText(/sanitization cannot guarantee removal of every sensitive/i),
      ).toBeInTheDocument();
      expect(
        screen.getByText(/may no longer be possible to withdraw or delete those copies/i),
      ).toBeInTheDocument();
    });

    it('keeps Continue disabled until every consent is checked', () => {
      render(<SignupPage />);
      const continueButton = screen.getByRole('button', { name: 'Continue' });

      expect(continueButton).toBeDisabled();

      // All but the last one.
      scrollTermsTo(1);
      for (const name of CONSENT_CHECKBOXES.slice(0, -1)) {
        fireEvent.click(screen.getByRole('checkbox', { name }));
      }
      expect(continueButton).toBeDisabled();

      fireEvent.click(
        screen.getByRole('checkbox', { name: CONSENT_CHECKBOXES[CONSENT_CHECKBOXES.length - 1] }),
      );
      expect(continueButton).toBeEnabled();
    });

    it('re-disables Continue when a consent is unchecked', () => {
      render(<SignupPage />);
      checkAllConsents();
      const continueButton = screen.getByRole('button', { name: 'Continue' });
      expect(continueButton).toBeEnabled();

      fireEvent.click(screen.getByRole('checkbox', { name: CONSENT_CHECKBOXES[0] }));

      expect(continueButton).toBeDisabled();
    });

    it('counts the confirmations as they are checked', () => {
      render(<SignupPage />);
      expect(screen.getByText('0 of 2 confirmed')).toBeInTheDocument();

      fireEvent.click(screen.getByRole('checkbox', { name: CONSENT_CHECKBOXES[0] }));
      scrollTermsTo(1);
      fireEvent.click(screen.getByRole('checkbox', { name: CONSENT_CHECKBOXES[1] }));

      expect(screen.getByText('2 of 2 confirmed')).toBeInTheDocument();
    });

    it('with research consent, counts four and waits for all of them', () => {
      renderWithResearch();
      expect(screen.getByText('0 of 4 confirmed')).toBeInTheDocument();

      checkAllConsents(CONSENT_CHECKBOXES);
      expect(screen.getByText('2 of 4 confirmed')).toBeInTheDocument();
      expect(screen.getByRole('button', { name: 'Continue' })).toBeDisabled();

      checkAllConsents(RESEARCH_CONSENT_CHECKBOXES.slice(2));
      expect(screen.getByRole('button', { name: 'Continue' })).toBeEnabled();
    });

    it('reveals the account form after Continue', () => {
      render(<SignupPage />);

      completeConsentStep();

      expect(screen.getByLabelText('Email')).toBeInTheDocument();
      expect(screen.getByRole('button', { name: 'Sign Up' })).toBeInTheDocument();
      expect(
        screen.queryByRole('checkbox', { name: CONSENT_CHECKBOXES[0] }),
      ).not.toBeInTheDocument();
    });
  });

  describe('account step', () => {
    it('goes back to the confirmations with every box and field as it was left', () => {
      render(<SignupPage />);
      completeConsentStep();
      fillAccountForm();

      fireEvent.click(screen.getByRole('button', { name: 'Review agreements' }));

      // Checked, and the terms still count as read: nothing has to be redone.
      for (const name of CONSENT_CHECKBOXES) {
        expect(screen.getByRole('checkbox', { name })).toBeChecked();
        expect(screen.getByRole('checkbox', { name })).toBeEnabled();
      }
      fireEvent.click(screen.getByRole('button', { name: 'Continue' }));

      expect(screen.getByLabelText('Email')).toHaveValue('admin@local.dev');
      expect(screen.getByLabelText(/^Nickname/)).toHaveValue('Local Admin');
      expect(screen.getByLabelText(/^Password/)).toHaveValue('LocalDemo1');
    });

    it('shows and hides the password on request', () => {
      render(<SignupPage />);
      completeConsentStep();
      const password = screen.getByLabelText(/^Password/);
      const [toggle] = screen.getAllByRole('button', { name: 'Show password' });

      expect(password).toHaveAttribute('type', 'password');
      fireEvent.click(toggle);
      expect(password).toHaveAttribute('type', 'text');
      expect(toggle).toHaveAttribute('aria-pressed', 'true');
      fireEvent.click(toggle);
      expect(password).toHaveAttribute('type', 'password');
    });

    it('ticks each password rule as it is met, keeping the hint sentence for screen readers', () => {
      render(<SignupPage />);
      completeConsentStep();
      const password = screen.getByLabelText(/^Password/);
      const rule = (label: string) => screen.getByText(label).closest('span');

      fireEvent.change(password, { target: { value: 'abc1' } });
      expect(rule('Lowercase')).toHaveClass('text-emerald-700');
      expect(rule('Number')).toHaveClass('text-emerald-700');
      expect(rule('Uppercase')).not.toHaveClass('text-emerald-700');
      expect(rule('8+ characters')).not.toHaveClass('text-emerald-700');

      expect(password).toHaveAccessibleDescription(
        'At least 8 characters with uppercase, lowercase, and numbers.',
      );
    });

    it('keeps phone signup hidden by default', () => {
      render(<SignupPage />);
      completeConsentStep();
      expect(
        screen.queryByRole('button', { name: 'Phone verification code' }),
      ).not.toBeInTheDocument();
    });

    it('requires consent before phone signup and preserves the account approval result', async () => {
      vi.mocked(signupPhone).mockResolvedValueOnce({
        message: 'Pending approval.',
        email: null,
        phone: '+8613812345678',
        user_id: 'phone-user',
        requires_approval: true,
      });
      render(
        <SiteConfigProvider
          initialConfig={{
            ...buildTimeSiteConfig,
            features: { ...buildTimeSiteConfig.features, phoneAuth: true },
          }}
        >
          <SignupPage />
        </SiteConfigProvider>,
      );
      expect(
        screen.queryByRole('button', { name: 'Phone verification code' }),
      ).not.toBeInTheDocument();
      expect(screen.queryByLabelText('Mobile number')).not.toBeInTheDocument();
      completeConsentStep();
      fireEvent.click(screen.getByRole('button', { name: 'Phone verification code' }));
      fireEvent.change(screen.getByLabelText('Mobile number'), {
        target: { value: '+8613812345678' },
      });
      fireEvent.change(screen.getByLabelText('Verification code'), { target: { value: '123456' } });
      fireEvent.change(screen.getByLabelText('Nickname'), { target: { value: 'Phone User' } });
      fireEvent.click(screen.getByRole('button', { name: 'Sign Up' }));
      expect(await screen.findByText('Pending approval.')).toBeInTheDocument();
      expect(screen.getByRole('heading', { name: 'Registration Submitted' })).toBeInTheDocument();
      expect(signupPhone).toHaveBeenCalledWith({
        phone: '+8613812345678',
        code: '123456',
        user_name: 'Phone User',
        use_case: undefined,
        accepted_tos: true,
        // The deployment asks for no research consent, so none was given.
        research_consent: false,
      });
      expect(signup).not.toHaveBeenCalled();
    });

    it('preserves the phone draft and elapsed resend cooldown when reviewing agreements', async () => {
      vi.useFakeTimers();
      vi.mocked(sendPhoneCode).mockResolvedValue({ message: 'Code sent.', retry_after: 60 });
      render(
        <SiteConfigProvider
          initialConfig={{
            ...buildTimeSiteConfig,
            features: { ...buildTimeSiteConfig.features, phoneAuth: true },
          }}
        >
          <SignupPage />
        </SiteConfigProvider>,
      );
      completeConsentStep();
      fireEvent.click(screen.getByRole('button', { name: 'Phone verification code' }));
      fireEvent.change(screen.getByLabelText('Mobile number'), {
        target: { value: '+8613812345678' },
      });
      await act(async () => {
        fireEvent.click(screen.getByRole('button', { name: 'Send verification code' }));
      });
      expect(screen.getByRole('button', { name: 'Send again in 60s' })).toBeDisabled();
      for (const [label, value] of [
        ['Verification code', '123456'],
        ['Nickname', 'Phone User'],
        ['How did you find us?', 'A colleague'],
        ['Use case', 'Testing an inference gateway'],
      ]) {
        fireEvent.change(screen.getByLabelText(label), { target: { value } });
      }

      fireEvent.click(screen.getByRole('button', { name: 'Review agreements' }));
      expect(screen.queryByRole('textbox', { name: 'Mobile number' })).not.toBeInTheDocument();
      expect(screen.queryByRole('button', { name: 'Sign Up' })).not.toBeInTheDocument();
      // Reopening the agreements must still require every confirmation.
      fireEvent.click(screen.getByRole('checkbox', { name: CONSENT_CHECKBOXES[0] }));
      expect(screen.getByRole('button', { name: 'Continue' })).toBeDisabled();
      act(() => vi.advanceTimersByTime(20_000));
      fireEvent.click(screen.getByRole('checkbox', { name: CONSENT_CHECKBOXES[0] }));
      fireEvent.click(screen.getByRole('button', { name: 'Continue' }));

      expect(screen.getByRole('button', { name: 'Phone verification code' })).toHaveAttribute(
        'aria-pressed',
        'true',
      );
      expect(screen.getByLabelText('Mobile number')).toHaveValue('13812345678');
      expect(screen.getByRole('button', { name: 'Country code' })).toHaveAccessibleDescription(
        'China +86',
      );
      expect(screen.getByLabelText('Verification code')).toHaveValue('123456');
      expect(screen.getByLabelText('Nickname')).toHaveValue('Phone User');
      expect(screen.getByLabelText('How did you find us?')).toHaveValue('A colleague');
      expect(screen.getByLabelText('Use case')).toHaveValue('Testing an inference gateway');
      expect(screen.getByRole('button', { name: 'Send again in 40s' })).toBeDisabled();
      expect(sendPhoneCode).toHaveBeenCalledTimes(1);

      fireEvent.click(screen.getByRole('button', { name: 'Review agreements' }));
      act(() => vi.advanceTimersByTime(40_000));
      fireEvent.click(screen.getByRole('button', { name: 'Continue' }));
      expect(screen.getByRole('button', { name: 'Send verification code' })).toBeEnabled();
      expect(screen.getByLabelText('Verification code')).toHaveValue('123456');
      await act(async () => {
        fireEvent.click(screen.getByRole('button', { name: 'Send verification code' }));
      });
      expect(sendPhoneCode).toHaveBeenCalledTimes(2);
      expect(sendPhoneCode).toHaveBeenLastCalledWith(
        expect.objectContaining({ phone: '+8613812345678', purpose: 'signup' }),
      );
    });

    it('keeps an in-flight phone-code request and its resulting cooldown across agreements', async () => {
      vi.useFakeTimers();
      let finishSend!: (result: { message: string; retry_after: number }) => void;
      vi.mocked(sendPhoneCode).mockReturnValueOnce(
        new Promise((resolve) => {
          finishSend = resolve;
        }),
      );
      render(
        <SiteConfigProvider
          initialConfig={{
            ...buildTimeSiteConfig,
            features: { ...buildTimeSiteConfig.features, phoneAuth: true },
          }}
        >
          <SignupPage />
        </SiteConfigProvider>,
      );
      completeConsentStep();
      fireEvent.click(screen.getByRole('button', { name: 'Phone verification code' }));
      fireEvent.change(screen.getByLabelText('Mobile number'), {
        target: { value: '+8613812345678' },
      });
      await act(async () => {
        fireEvent.click(screen.getByRole('button', { name: 'Send verification code' }));
      });
      expect(screen.getByRole('button', { name: 'Sending…' })).toBeDisabled();
      fireEvent.click(screen.getByRole('button', { name: 'Review agreements' }));
      fireEvent.click(screen.getByRole('button', { name: 'Continue' }));
      expect(screen.getByRole('button', { name: 'Sending…' })).toBeDisabled();
      expect(sendPhoneCode).toHaveBeenCalledTimes(1);

      fireEvent.click(screen.getByRole('button', { name: 'Review agreements' }));
      await act(async () => finishSend({ message: 'Code sent.', retry_after: 60 }));
      act(() => vi.advanceTimersByTime(15_000));
      fireEvent.click(screen.getByRole('button', { name: 'Continue' }));
      expect(screen.getByRole('button', { name: 'Send again in 45s' })).toBeDisabled();
      expect(screen.getByText('Code sent.')).toBeVisible();
      expect(screen.getByLabelText('Mobile number')).toHaveValue('13812345678');
      expect(sendPhoneCode).toHaveBeenCalledTimes(1);
    });

    it('closes both signup methods when public registration is disabled', () => {
      render(
        <SiteConfigProvider
          initialConfig={{
            ...buildTimeSiteConfig,
            features: { ...buildTimeSiteConfig.features, publicSignup: false, phoneAuth: true },
          }}
        >
          <SignupPage />
        </SiteConfigProvider>,
      );
      expect(
        screen.getByRole('heading', { name: 'Public signup is unavailable' }),
      ).toBeInTheDocument();
      expect(
        screen.queryByRole('button', { name: 'Phone verification code' }),
      ).not.toBeInTheDocument();
      expect(screen.queryByRole('button', { name: 'Continue' })).not.toBeInTheDocument();
    });
    it('renders Turnstile from the runtime branding value', () => {
      const runtimeConfig = {
        ...buildTimeSiteConfig,
        branding: {
          ...buildTimeSiteConfig.branding,
          turnstileSiteKey: 'runtime-turnstile-key',
        },
      };

      const { container } = render(
        <SiteConfigProvider initialConfig={runtimeConfig}>
          <SignupPage />
        </SiteConfigProvider>,
      );
      completeConsentStep();

      expect(container.querySelector('.cf-turnstile')).toHaveAttribute(
        'data-sitekey',
        'runtime-turnstile-key',
      );
    });

    it('styles and marks an invalid textarea the way it does an invalid input', async () => {
      render(<SignupPage />);
      completeConsentStep();
      // Past the textarea's `maxLength`, which limits typing but not the schema.
      fireEvent.change(screen.getByLabelText('How did you find us?'), {
        target: { value: 'x'.repeat(501) },
      });
      fireEvent.click(screen.getByRole('button', { name: 'Sign Up' }));

      const discovery = screen.getByLabelText('How did you find us?');
      await waitFor(() =>
        expect(discovery).toHaveClass(...NEUTRAL_AUTH_APPEARANCE.inputError.split(' ')),
      );
      expect(discovery).toHaveAttribute('data-auth', 'control');

      // The other textarea is valid and keeps the ordinary look, and the same
      // hook a stylesheet selects every other control by.
      const useCase = screen.getByLabelText('Use case');
      expect(useCase).toHaveClass(...NEUTRAL_AUTH_APPEARANCE.input.split(' '));
      expect(useCase).not.toHaveClass('border-red-300');
      expect(useCase).toHaveAttribute('data-auth', 'control');
    });

    it('sends accepted_tos: true once the consent step has been completed', async () => {
      await submitSignup({
        message: 'Account created successfully. You can now log in.',
        email: 'admin@local.dev',
        user_id: '01LOCALADMIN',
        requires_approval: false,
      });

      expect(mockedSignup).toHaveBeenCalledWith(
        expect.objectContaining({ email: 'admin@local.dev', accepted_tos: true }),
      );
    });

    it('sends no research consent where the deployment does not ask for it', async () => {
      await submitSignup({
        message: 'Account created successfully. You can now log in.',
        email: 'admin@local.dev',
        user_id: '01LOCALADMIN',
        requires_approval: false,
      });

      expect(mockedSignup).toHaveBeenCalledWith(
        expect.objectContaining({ accepted_tos: true, research_consent: false }),
      );
    });

    it('sends research consent once the four research confirmations were given', async () => {
      // The gateway requires it while the deployment asks, and records it.
      mockedSignup.mockResolvedValueOnce({
        message: 'Account created successfully. You can now log in.',
        email: 'admin@local.dev',
        user_id: '01LOCALADMIN',
        requires_approval: false,
      });
      renderWithResearch();

      completeConsentStep(RESEARCH_CONSENT_CHECKBOXES);
      fillAccountForm();
      fireEvent.click(screen.getByRole('button', { name: 'Sign Up' }));

      await waitFor(() =>
        expect(mockedSignup).toHaveBeenCalledWith(
          expect.objectContaining({ accepted_tos: true, research_consent: true }),
        ),
      );
    });

    it.each([
      [
        'active',
        'Account created successfully. You can now log in.',
        false,
        'Registration Successful!',
      ],
      [
        'pending approval',
        'Account created successfully. Your registration is pending admin approval.',
        true,
        'Registration Submitted',
      ],
      [
        'email verification',
        'Account created successfully. Please check your email to verify your account.',
        false,
        'Registration Successful!',
      ],
    ] as const)(
      'renders the backend message for a %s signup',
      async (_state, message, requiresApproval, heading) => {
        await submitSignup({
          message,
          email: 'admin@local.dev',
          user_id: '01LOCALADMIN',
          requires_approval: requiresApproval,
        });

        expect(screen.getByRole('heading', { name: heading })).toBeInTheDocument();
        expect(mockedSignup).toHaveBeenCalledTimes(1);
      },
    );

    async function submitRefused(error: Error): Promise<void> {
      mockedSignup.mockRejectedValueOnce(error);
      render(<SignupPage />);
      completeConsentStep();
      fillAccountForm();
      fireEvent.click(screen.getByRole('button', { name: 'Sign Up' }));
      await waitFor(() => expect(mockedSignup).toHaveBeenCalledTimes(1));
    }

    it('puts an email the server refuses on the email field, not the raw request error', async () => {
      // The gateway's 422 names the field and no reason: a reserved domain such
      // as .test passes the form's check but not the server's.
      await submitRefused(new APIError('VALIDATION_ERROR', 'Invalid request: body.email', 422));

      expect(
        await screen.findByText(
          'This email address cannot be used. Enter one that can receive mail.',
        ),
      ).toBeInTheDocument();
      expect(screen.getByLabelText('Email')).toHaveAttribute('aria-invalid', 'true');
      expect(screen.queryByText(/Invalid request/)).not.toBeInTheDocument();
    });

    it('marks every refused field it knows', async () => {
      await submitRefused(
        new APIError('VALIDATION_ERROR', 'Invalid request: body.email, body.user_name', 422),
      );

      expect(await screen.findByText('Check this field and try again.')).toBeInTheDocument();
      expect(screen.getByLabelText(/^Nickname/)).toHaveAttribute('aria-invalid', 'true');
      expect(screen.getByLabelText('Email')).toHaveAttribute('aria-invalid', 'true');
    });

    it('keeps any other refusal as the form error', async () => {
      await submitRefused(new APIError('UNKNOWN_ERROR', 'This email domain is not allowed', 400));

      expect(await screen.findByText('This email domain is not allowed')).toBeInTheDocument();
      expect(screen.getByLabelText('Email')).not.toHaveAttribute('aria-invalid', 'true');
    });
  });
});
