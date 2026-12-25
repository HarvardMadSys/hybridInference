/**
 * No unit test may reach the network.
 *
 * A component that fetches on mount will do it for real if the test forgets to
 * mock the call — and the default API base was once a live gateway, so the
 * suite sent requests to it on every CI run, and would have done the same from
 * every contributor's machine. It is also how the suite acquired its one flake: a
 * real request can resolve after Vitest has torn the environment down, and the
 * setState that follows reaches for a `window` that no longer exists, throwing
 * where no test can catch it.
 *
 * Failing loudly here turns "someone forgot a mock" from an intermittent,
 * environment-dependent crash into a named error at the call site.
 */
import { BroadcastChannel as NodeBroadcastChannel } from 'node:worker_threads';
import { afterEach, beforeEach, vi } from 'vitest';

// VM-based Vitest pools (vmForks/vmThreads) do not expose Node's built-in
// BroadcastChannel inside happy-dom VM contexts. Expose it so multi-tab auth
// and analytics tests run identically in VM pools and forks.
if (typeof globalThis.BroadcastChannel === 'undefined') {
  globalThis.BroadcastChannel = NodeBroadcastChannel as unknown as typeof BroadcastChannel;
}

// happy-dom does not define window.confirm or window.prompt; provide stubs
// matching jsdom so tests can spy on them without requiring the full jsdom
// environment.
if (typeof window !== 'undefined' && typeof window.confirm !== 'function') {
  window.confirm = () => false;
}
if (typeof window !== 'undefined' && typeof window.prompt !== 'function') {
  window.prompt = () => null;
}

// happy-dom's HTMLInputElement.prototype.list getter uses `querySelector('datalist#' + id)`
// without CSS.escape, which throws a DOMException when React's useId() produces colons
// (e.g. `:r0:-kinds`). Override once per worker with spec-compliant getElementById lookup.
// Also fix happy-dom's History.{replaceState,pushState} firing an async `hashchange`
// event (patched per window.history instance so VM contexts never stack wrappers or
// retain dead windows), WheelEvent dropping MouseEventInit fields, and
// ValidityState.stepMismatch float-modulo bugs.
if (typeof window !== 'undefined' && 'happyDOM' in window) {
  const LIST_PATCHED = Symbol.for('hybridinference.happyDomListPatched');
  if (
    typeof HTMLInputElement !== 'undefined' &&
    !(HTMLInputElement.prototype as unknown as Record<symbol, boolean>)[LIST_PATCHED]
  ) {
    Object.defineProperty(HTMLInputElement.prototype, 'list', {
      configurable: true,
      get(this: HTMLInputElement) {
        const id = this.getAttribute('list');
        if (!id) return null;
        const root = this.getRootNode() as Document | ShadowRoot;
        const target = 'getElementById' in root ? root.getElementById(id) : null;
        return target && target.tagName === 'DATALIST' ? target : null;
      },
    });
    (HTMLInputElement.prototype as unknown as Record<symbol, boolean>)[LIST_PATCHED] = true;
  }
  if (typeof window.history !== 'undefined') {
    const suppressed: Array<{ oldURL: string; newURL: string }> = [];
    for (const method of ['replaceState', 'pushState'] as const) {
      const original = window.history[method];
      window.history[method] = function (...args: Parameters<History[typeof method]>) {
        const oldURL = window.location.href;
        const oldHash = window.location.hash;
        const result = original.apply(window.history, args);
        const newURL = window.location.href;
        if (window.location.hash !== oldHash) {
          suppressed.push({ oldURL, newURL });
        }
        return result;
      };
    }
    window.addEventListener(
      'hashchange',
      (event) => {
        if (suppressed.length === 0) return;
        const hashEvent = event as HashChangeEvent;
        const idx = suppressed.findIndex(
          (entry) => entry.oldURL === hashEvent.oldURL && entry.newURL === hashEvent.newURL,
        );
        if (idx !== -1) {
          suppressed.splice(idx, 1);
          event.stopImmediatePropagation();
        }
      },
      { capture: true },
    );
  }
  // happy-dom's WheelEvent extends Event rather than MouseEvent, dropping
  // MouseEventInit fields (ctrlKey, metaKey, shiftKey, altKey, clientX/Y, etc.).
  // Wrap WheelEvent to attach standard MouseEventInit properties per UI Events spec.
  if (
    typeof window.WheelEvent === 'function' &&
    new window.WheelEvent('wheel', { ctrlKey: true }).ctrlKey === undefined
  ) {
    const NativeWheelEvent = window.WheelEvent;
    class SpecWheelEvent extends NativeWheelEvent {
      constructor(type: string, init?: WheelEventInit) {
        super(type, init);
        Object.defineProperties(this, {
          ctrlKey: { value: Boolean(init?.ctrlKey), enumerable: true, configurable: true },
          metaKey: { value: Boolean(init?.metaKey), enumerable: true, configurable: true },
          shiftKey: { value: Boolean(init?.shiftKey), enumerable: true, configurable: true },
          altKey: { value: Boolean(init?.altKey), enumerable: true, configurable: true },
          button: { value: init?.button ?? 0, enumerable: true, configurable: true },
          buttons: { value: init?.buttons ?? 0, enumerable: true, configurable: true },
          clientX: { value: init?.clientX ?? 0, enumerable: true, configurable: true },
          clientY: { value: init?.clientY ?? 0, enumerable: true, configurable: true },
          screenX: { value: init?.screenX ?? 0, enumerable: true, configurable: true },
          screenY: { value: init?.screenY ?? 0, enumerable: true, configurable: true },
        });
      }
    }
    window.WheelEvent = SpecWheelEvent as unknown as typeof WheelEvent;
    globalThis.WheelEvent = SpecWheelEvent as unknown as typeof WheelEvent;
  }
  // happy-dom's ValidityState.stepMismatch uses raw JS float modulo
  // (`Number(value) % Number(step) !== 0`), which rejects exact multiples of
  // decimal steps (e.g. `1 % 0.000001 !== 0`). Compute remainder with decimal
  // scaling per HTML constraint validation rules (patched once per worker).
  const STEP_PATCHED = Symbol.for('hybridinference.happyDomStepMismatchPatched');
  const sampleInput = document.createElement('input');
  const validityProto = Object.getPrototypeOf(sampleInput.validity) as
    | (ValidityState & { element?: HTMLInputElement } & Record<symbol, boolean>)
    | null;
  if (
    validityProto &&
    !validityProto[STEP_PATCHED] &&
    Object.getOwnPropertyDescriptor(validityProto, 'stepMismatch')
  ) {
    const decimalPlaces = (raw: string): number => {
      const normalized = raw.trim().toLowerCase();
      const [mantissa, expPart] = normalized.split('e');
      const frac = mantissa.includes('.') ? mantissa.split('.')[1].length : 0;
      const exp = expPart ? Number.parseInt(expPart, 10) : 0;
      return Math.max(0, frac - (Number.isFinite(exp) ? exp : 0));
    };
    Object.defineProperty(validityProto, 'stepMismatch', {
      configurable: true,
      get(this: { element?: HTMLInputElement }) {
        const el = this.element;
        if (!el || el.tagName !== 'INPUT') return false;
        if (el.type !== 'number' && el.type !== 'range') return false;
        const rawValue = el.value;
        if (rawValue.length === 0) return false;
        const stepAttr = el.getAttribute('step');
        if (stepAttr !== null && stepAttr.trim().toLowerCase() === 'any') return false;
        const step = stepAttr !== null ? Number(stepAttr) : 1;
        if (!Number.isFinite(step) || step <= 0) return false;
        const value = Number(rawValue);
        if (!Number.isFinite(value)) return false;
        const minAttr = el.getAttribute('min');
        const base =
          minAttr !== null && minAttr.trim() !== '' && Number.isFinite(Number(minAttr))
            ? Number(minAttr)
            : 0;
        const decimals = Math.max(
          decimalPlaces(rawValue),
          stepAttr !== null ? decimalPlaces(stepAttr) : 0,
          minAttr !== null ? decimalPlaces(minAttr) : 0,
        );
        const factor = 10 ** Math.min(decimals, 12);
        const scaledDiff = Math.round((value - base) * factor);
        const scaledStep = Math.round(step * factor);
        return scaledStep > 0 && scaledDiff % scaledStep !== 0;
      },
    });
    validityProto[STEP_PATCHED] = true;
  }
}

// `findBy…` and `waitFor` return only after React's effects have run. Tests
// without a page do not use the testing library and skip loading it.
if (typeof window !== 'undefined') {
  const { makeWaitsIncludeEffects } = await import('./src/test-utils/waitsIncludeEffects');
  makeWaitsIncludeEffects();
}

let blocked: string[] = [];

function blockedFetch(input: RequestInfo | URL): never {
  const url = typeof input === 'string' ? input : String((input as Request).url ?? input);
  blocked.push(url);
  throw new Error(
    `Unit tests must not reach the network, but something requested ${url}. ` +
      "Mock the API module for this test (vi.mock('@/lib/api/...')).",
  );
}

beforeEach(() => {
  blocked = [];
  vi.stubGlobal('fetch', vi.fn(blockedFetch));
});

// Components catch their own fetch errors and render an error state, so
// throwing above is not enough on its own — a forgotten mock would still pass
// silently. Fail the test that made the call.
afterEach(() => {
  const attempted = blocked;
  blocked = [];
  if (attempted.length > 0) {
    throw new Error(
      `This test reached the network for: ${[...new Set(attempted)].join(', ')}. ` +
        'Mock the API module it uses.',
    );
  }
});
