import { z } from 'zod';
import { translate, type Translate } from '@/lib/i18n/translate';

/**
 * A login name: the first-run administrator signs in with one instead of an
 * email address. The backend's rule, case-insensitive; a value containing `@`
 * is an email address instead.
 */
const LOGIN_NAME_PATTERN = /^[a-zA-Z0-9][a-zA-Z0-9_.-]{2,31}$/;

/**
 * A character no nickname may hold, as the backend refuses it
 * (`check_display_name` in `serving/schemas_auth.py`): a control character
 * (tab, line break, NUL and the rest of Unicode's Cc), the line and paragraph
 * separators, and the bidirectional embedding, override and isolate controls.
 * Spaces of every script and the zero-width joiners stay allowed.
 */
export const REFUSED_NAME_CHARACTER = /[\p{Cc}\u2028\u2029\u202a-\u202e\u2066-\u2069]/u;

export function normalizePhoneWithCountry(raw: string, countryCode = '+1'): string {
  const trimmed = raw.replace(/[\s()-]/g, '');
  if (!trimmed) return '';
  if (trimmed.startsWith('+')) return trimmed;
  return `${countryCode}${trimmed}`;
}

/**
 * Build the auth form schemas for one translator.
 *
 * Validation messages are interface copy like any other string, so they go
 * through the same slot resolver the pages use: the second argument is the
 * neutral English default, which is what a distribution that has not filled
 * the slot renders. Every call therefore spells its English fallback out in
 * full, and `createAuthSchemas(translator(undefined))` — the module-level
 * exports below — resolves every one of them.
 */
export function createAuthSchemas(t: Translate) {
  const emailSchema = z
    .string()
    .email(t('auth.validation.email_invalid', 'Please enter a valid email address'))
    .max(255, t('auth.validation.email_too_long', 'Email address is too long'));

  const passwordSchema = z
    .string()
    .min(8, t('auth.validation.password_min', 'Password must be at least 8 characters'))
    .regex(
      /[A-Z]/,
      t('auth.validation.password_upper', 'Password must contain at least one uppercase letter'),
    )
    .regex(
      /[a-z]/,
      t('auth.validation.password_lower', 'Password must contain at least one lowercase letter'),
    )
    .regex(
      /[0-9]/,
      t('auth.validation.password_number', 'Password must contain at least one number'),
    );

  const userNameSchema = z
    .string()
    .trim()
    .min(2, t('auth.validation.username_min', 'Nickname must be at least 2 characters'))
    .max(50, t('auth.validation.username_max', 'Nickname cannot exceed 50 characters'))
    .refine(
      (value) => !REFUSED_NAME_CHARACTER.test(value),
      t(
        'auth.validation.username_characters',
        'Nickname cannot contain control characters, line breaks or text-direction controls',
      ),
    );

  const signupFieldsSchema = z.object({
    email: emailSchema,
    password: passwordSchema,
    confirmPassword: z.string(),
    userName: userNameSchema,
    useCase: z
      .string()
      .trim()
      .max(2000, t('auth.validation.use_case_max', 'Use case cannot exceed 2000 characters'))
      .optional()
      .or(z.literal('')),
    discoverySource: z
      .string()
      .trim()
      .max(500, t('auth.validation.discovery_max', 'Response cannot exceed 500 characters'))
      .optional()
      .or(z.literal('')),
    joinCode: z
      .string()
      .trim()
      .max(64, t('auth.validation.join_code_max', 'That is too long to be a join code'))
      .optional()
      .or(z.literal('')),
  });

  const passwordMatchMessage = t('auth.validation.passwords_differ', 'Passwords do not match');
  const combinedMaxMessage = t(
    'auth.validation.combined_max',
    'Combined use case and discovery response is too long (max 2000 characters)',
  );

  const phoneCredentialsSchema = z.object({
    phone: z
      .string()
      .trim()
      .regex(
        /^\+?[1-9]\d{7,14}$/,
        t('auth.validation.phone_invalid', 'Enter a phone number with its country code.'),
      ),
    code: z
      .string()
      .regex(
        /^\d{6}$/,
        t('auth.validation.phone_code_invalid', 'Enter the six-digit verification code.'),
      ),
  });

  function createPhoneSignupSchema(siteHost = 'this service') {
    return signupFieldsSchema
      .omit({ email: true, password: true, confirmPassword: true })
      .extend(phoneCredentialsSchema.shape)
      .refine(
        (data) => buildCombinedUseCase(data.useCase, data.discoverySource, siteHost).length <= 2000,
        { message: combinedMaxMessage, path: ['discoverySource'] },
      );
  }

  /**
   * The signup schema names the site host in the text it measures, so the
   * factory stays a factory: each call mints fresh refinements over the
   * translator it was given.
   */
  function createSignupSchema(siteHost = 'this service') {
    return signupFieldsSchema
      .refine((data) => data.password === data.confirmPassword, {
        message: passwordMatchMessage,
        path: ['confirmPassword'],
      })
      .refine(
        (data) => buildCombinedUseCase(data.useCase, data.discoverySource, siteHost).length <= 2000,
        {
          message: combinedMaxMessage,
          path: ['discoverySource'],
        },
      );
  }

  const signupSchema = createSignupSchema();

  // "Email or login name". The field keeps the name `email` because that is the
  // request's field; a value with an `@` is held to the email rules, anything
  // else to the login-name rule.
  const loginIdentifierSchema = z
    .string()
    .trim()
    .min(1, t('auth.validation.identifier_required', 'Please enter your email or login name'))
    .superRefine((value, ctx) => {
      if (value.includes('@')) {
        const parsed = emailSchema.safeParse(value);
        if (!parsed.success) {
          ctx.addIssue({ code: z.ZodIssueCode.custom, message: parsed.error.issues[0].message });
        }
      } else if (!LOGIN_NAME_PATTERN.test(value)) {
        ctx.addIssue({
          code: z.ZodIssueCode.custom,
          message: t(
            'auth.validation.login_name_invalid',
            'Please enter a valid email address or login name',
          ),
        });
      }
    });

  const loginSchema = z.object({
    email: loginIdentifierSchema,
    password: z
      .string()
      .min(1, t('auth.validation.password_required', 'Please enter your password')),
  });

  const profileUpdateSchema = z.object({
    userName: userNameSchema.optional(),
  });

  const emailBindSchema = z.object({
    email: emailSchema,
  });

  return {
    emailSchema,
    passwordSchema,
    signupSchema,
    loginSchema,
    profileUpdateSchema,
    emailBindSchema,
    createSignupSchema,
    phoneCredentialsSchema,
    createPhoneSignupSchema,
  };
}

export function buildCombinedUseCase(
  useCase?: string,
  discoverySource?: string,
  siteHost = 'this service',
): string {
  const trimmedUseCase = useCase?.trim();
  const trimmedDiscovery = discoverySource?.trim();
  return [
    trimmedUseCase,
    trimmedDiscovery ? `How did you find ${siteHost}? ${trimmedDiscovery}` : undefined,
  ]
    .filter(Boolean)
    .join('\n\n');
}

/**
 * The console's instances: English, byte for byte what every call site passes.
 *
 * A distribution's module gets its own schema instances through
 * `createAuthSchemas` with its own resolver, which is why the factory exists —
 * the *messages* are interface copy, the rules are not, and only the messages
 * are translatable.
 */
const consoleSchemas = createAuthSchemas(translate);

export const passwordSchema = consoleSchemas.passwordSchema;
export const signupSchema = consoleSchemas.signupSchema;
export const loginSchema = consoleSchemas.loginSchema;
export const profileUpdateSchema = consoleSchemas.profileUpdateSchema;
export const createSignupSchema = consoleSchemas.createSignupSchema;

// Type exports
export type SignupFormData = z.infer<typeof signupSchema>;
export type LoginFormData = z.infer<typeof loginSchema>;
export type ProfileUpdateData = z.infer<typeof profileUpdateSchema>;
export type EmailBindFormData = z.infer<typeof consoleSchemas.emailBindSchema>;
export type PhoneSignupFormData = z.infer<
  ReturnType<typeof consoleSchemas.createPhoneSignupSchema>
>;
