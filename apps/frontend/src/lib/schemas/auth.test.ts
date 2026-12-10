import { describe, expect, it } from 'vitest';

import { catalogTranslator, translate } from '@/lib/i18n/translate';
import zhCN from '@/lib/i18n/messages/zh-CN.json';
import {
  createAuthSchemas,
  createSignupSchema,
  loginSchema,
  passwordSchema,
  profileUpdateSchema,
  signupSchema,
} from './auth';

describe('auth schemas', () => {
  it('accepts a strong password', () => {
    expect(passwordSchema.safeParse('SecurePass123').success).toBe(true);
  });

  it('rejects weak passwords', () => {
    expect(passwordSchema.safeParse('weakpass').success).toBe(false);
    expect(passwordSchema.safeParse('NoNumberHere').success).toBe(false);
    expect(passwordSchema.safeParse('nouppercase1').success).toBe(false);
  });

  it('requires signup password confirmation to match', () => {
    const result = signupSchema.safeParse({
      email: 'user@example.com',
      password: 'SecurePass123',
      confirmPassword: 'DifferentPass123',
      userName: 'Example User',
    });

    expect(result.success).toBe(false);
    if (!result.success) {
      expect(result.error.flatten().fieldErrors.confirmPassword).toContain(
        'Passwords do not match',
      );
    }
  });

  it('does not carry a ToS flag; consent is collected before the form', () => {
    const result = signupSchema.safeParse({
      email: 'user@example.org',
      password: 'SecurePass123',
      confirmPassword: 'SecurePass123',
      userName: 'Example User',
      acceptTerms: false,
    });

    expect(result.success).toBe(true);
  });

  it('accepts minimal signup input', () => {
    const result = signupSchema.safeParse({
      email: 'user@example.org',
      password: 'SecurePass123',
      confirmPassword: 'SecurePass123',
      userName: 'Example User',
    });

    expect(result.success).toBe(true);
  });

  it('rejects signup when combined use case and discovery exceed 2000 chars', () => {
    const result = signupSchema.safeParse({
      email: 'user@example.org',
      password: 'SecurePass123',
      confirmPassword: 'SecurePass123',
      userName: 'Example User',
      useCase: 'a'.repeat(1900),
      discoverySource: 'b'.repeat(400),
    });

    expect(result.success).toBe(false);
    if (!result.success) {
      expect(result.error.flatten().fieldErrors.discoverySource).toContain(
        'Combined use case and discovery response is too long (max 2000 characters)',
      );
    }
  });

  it('accepts signup when combined use case and discovery stay within 2000 chars', () => {
    const result = signupSchema.safeParse({
      email: 'user@example.org',
      password: 'SecurePass123',
      confirmPassword: 'SecurePass123',
      userName: 'Example User',
      useCase: 'a'.repeat(1500),
      discoverySource: 'b'.repeat(400),
    });

    expect(result.success).toBe(true);
  });

  it('measures the combined signup text with the runtime site host', () => {
    const input = {
      email: 'user@example.org',
      password: 'SecurePass123',
      confirmPassword: 'SecurePass123',
      userName: 'Example User',
      useCase: 'a'.repeat(1900),
      discoverySource: 'b'.repeat(50),
    };
    const runtimeSchema = createSignupSchema('x'.repeat(100));
    const result = runtimeSchema.safeParse(input);

    expect(signupSchema.safeParse(input).success).toBe(true);
    expect(result.success).toBe(false);
    if (!result.success) {
      expect(result.error.flatten().fieldErrors.discoverySource).toContain(
        'Combined use case and discovery response is too long (max 2000 characters)',
      );
    }
  });

  it('accepts valid login input', () => {
    expect(
      loginSchema.safeParse({
        email: 'user@example.com',
        password: 'anything-present',
      }).success,
    ).toBe(true);
  });

  it('accepts a login name where the email goes, and holds each to its own rule', () => {
    const parse = (email: string) => loginSchema.safeParse({ email, password: 'pw' });

    // The first-run administrator signs in with a login name.
    expect(parse('admin').success).toBe(true);
    expect(parse('Ops.Team_1-x').success).toBe(true);
    expect(parse(' admin ').data?.email).toBe('admin');
    // 3–32 characters, starting with a letter or digit.
    expect(parse('ab').success).toBe(false);
    expect(parse('_admin').success).toBe(false);
    expect(parse('a'.repeat(33)).success).toBe(false);
    expect(parse('王哲').success).toBe(false);
    // With an `@`, it is an email address and must be a valid one.
    expect(parse('admin@').error?.issues[0]?.message).toBe('Please enter a valid email address');
    expect(parse('').error?.issues[0]?.message).toBe('Please enter your email or login name');
  });
});

describe('nicknames', () => {
  const CHARACTERS_MESSAGE =
    'Nickname cannot contain control characters, line breaks or text-direction controls';
  const signup = (userName: string) =>
    signupSchema.safeParse({
      email: 'user@example.org',
      password: 'SecurePass123',
      confirmPassword: 'SecurePass123',
      userName,
    });

  // The characters the backend refuses (`check_display_name`): checked here
  // first, so the form says why instead of a bare 422.
  it.each([
    ['a line feed', 'Mallory\nUser ID: 01TRUSTED'],
    ['a carriage return', 'ev\ril'],
    ['a tab', 'Mallory\tadmin'],
    ['NUL', 'ev\u0000il'],
    ['ESC', 'ev\u001b[31mil'],
    ['DEL', 'ev\u007fil'],
    ['a C1 control', 'ev\u0085il'],
    ['a line separator', 'ev\u2028il'],
    ['a paragraph separator', 'ev\u2029il'],
    ['a right-to-left override', 'ev\u202eil'],
    ['a right-to-left isolate', 'ev\u2067il'],
  ])('refuses one with %s, as the backend does', (_label, userName) => {
    expect(signup(userName).error?.flatten().fieldErrors.userName).toEqual([CHARACTERS_MESSAGE]);
    expect(profileUpdateSchema.safeParse({ userName }).error?.issues[0]?.message).toBe(
      CHARACTERS_MESSAGE,
    );
  });

  it.each([
    ['Latin letters', 'Ada Lovelace'],
    ['Chinese', '王哲'],
    ['a full-width space', '山田\u3000太郎'],
    ['a no-break space', 'Jean\xa0Dupont'],
    ['a zero-width non-joiner', 'می\u200cخواهم'],
    ['an emoji sequence with zero-width joiners', 'Ann \u{1f468}\u200d\u{1f469}\u200d\u{1f467}'],
  ])('keeps a name with %s as written', (_label, userName) => {
    expect(signup(userName).data?.userName).toBe(userName);
    expect(profileUpdateSchema.safeParse({ userName }).data?.userName).toBe(userName);
  });

  it('says why in the reader’s language', () => {
    const { profileUpdateSchema: zhProfile } = createAuthSchemas(catalogTranslator(zhCN));

    expect(zhProfile.safeParse({ userName: 'ev\til' }).error?.issues[0]?.message).toBe(
      '昵称不能包含控制字符、换行符或文字方向控制符',
    );
  });
});

describe('auth schema distribution messages', () => {
  it('keeps Chinese nicknames valid and describes them separately from login identifiers', () => {
    const {
      createSignupSchema: signup,
      profileUpdateSchema,
      loginSchema: login,
    } = createAuthSchemas(catalogTranslator(zhCN));
    expect(
      signup().safeParse({
        email: 'user@example.org',
        password: 'SecurePass123',
        confirmPassword: 'SecurePass123',
        userName: '王哲',
      }).success,
    ).toBe(true);
    expect(profileUpdateSchema.safeParse({ userName: '王' }).error?.issues[0]?.message).toBe(
      '昵称至少 2 个字符',
    );
    expect(login.safeParse({ email: '王哲', password: 'pw' }).error?.issues[0]?.message).toBe(
      '请输入有效的邮箱地址或登录名，昵称不能用于登录',
    );
  });

  it('resolves validation messages through the supplied translator', () => {
    // Validation messages are interface copy: a distribution translates them
    // through the same slots as the page around them.
    const {
      createSignupSchema: runtimeSignup,
      emailSchema,
      passwordSchema,
    } = createAuthSchemas((slot, fallback) =>
      slot.startsWith('auth.validation.') ? `<${slot}>` : fallback,
    );

    expect(emailSchema.safeParse('not-an-email').error?.issues[0]?.message).toBe(
      '<auth.validation.email_invalid>',
    );
    expect(passwordSchema.safeParse('short').error?.issues[0]?.message).toBe(
      '<auth.validation.password_min>',
    );
    expect(
      runtimeSignup()
        .safeParse({
          email: 'user@example.org',
          password: 'SecurePass123',
          confirmPassword: 'DifferentPass123',
          userName: 'Example User',
        })
        .error?.flatten().fieldErrors.confirmPassword,
    ).toEqual(['<auth.validation.passwords_differ>']);
  });

  it('resolves the login field\u2019s messages through the translator too', () => {
    const { loginSchema: runtimeLogin } = createAuthSchemas((slot, fallback) =>
      slot.startsWith('auth.validation.') ? `<${slot}>` : fallback,
    );

    expect(runtimeLogin.safeParse({ email: '', password: 'pw' }).error?.issues[0]?.message).toBe(
      '<auth.validation.identifier_required>',
    );
    expect(runtimeLogin.safeParse({ email: 'x', password: 'pw' }).error?.issues[0]?.message).toBe(
      '<auth.validation.login_name_invalid>',
    );
  });

  it('keeps today’s English for a deployment that fills no slot', () => {
    // The module-level exports are exactly this call, so a regression in the
    // default path would silently reword every deployment's form errors.
    const { emailSchema } = createAuthSchemas(translate);

    expect(emailSchema.safeParse('not-an-email').error?.issues[0]?.message).toBe(
      'Please enter a valid email address',
    );
  });
});
