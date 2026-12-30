import { onTestFinished, vi } from 'vitest';

function override(target: object, key: string, value: unknown): void {
  const own = Object.getOwnPropertyDescriptor(target, key);
  Object.defineProperty(target, key, { value, configurable: true, writable: true });
  onTestFinished(() => {
    if (own) Object.defineProperty(target, key, own);
    else Reflect.deleteProperty(target, key);
  });
}

/**
 * A console on plain http (a LAN address) for the current test: the browser has
 * no `navigator.clipboard` there, only the copy command. Returns what it copied.
 */
export function plainHttpClipboard(): { text: string | undefined } {
  const copied: { text: string | undefined } = { text: undefined };
  override(window, 'isSecureContext', false);
  override(navigator, 'clipboard', undefined);
  override(
    document,
    'execCommand',
    vi.fn(() => {
      copied.text = document.querySelector<HTMLTextAreaElement>('body > textarea')?.value;
      return true;
    }),
  );
  return copied;
}

/** An https console for the current test, whose clipboard writes with `writeText`. */
export function secureClipboard(writeText: (text: string) => Promise<void>): void {
  override(window, 'isSecureContext', true);
  override(navigator, 'clipboard', { writeText });
}
