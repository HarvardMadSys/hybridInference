import assert from 'node:assert/strict';
import { setTimeout as delay } from 'node:timers/promises';
import {
  attachCdpSession,
  browserMetricsInitScript,
  summarizeTypingMetrics,
} from '../common/cdp-metrics.mjs';
import { routingStress } from '../fixtures/admin-routing.mjs';

const KEYSTROKE_INTERVAL_MS = 35;
const WEIGHT_KEYS = [
  'Backspace',
  '2',
  'Backspace',
  '3',
  'Backspace',
  '4',
  'Backspace',
  '5',
  'Backspace',
  '6',
  'Backspace',
  '7',
  'Backspace',
  '8',
  'Backspace',
  '9',
];
const DIALOG_SUFFIX = '-v2-canary-012345678';

// Measure initial load, 80-row model switch, and cold/warm editor open on the
// browser clock. Editor readiness requires both dialog form inputs + reasoning
// coverage AND the completed /admin/provider-keys response with #route-api-key enabled.
function observeStressRouting({
  firstModel,
  model,
  comparisonRoutesPerModel,
  targetRoutesPerModel,
}) {
  const find = (selector) => document.querySelector(selector);
  const ready = (id, count) =>
    find('#provider-route-model:enabled')?.dataset.value === id &&
    find('#provider-route-strategy:enabled') &&
    document.querySelectorAll(`input[aria-label^="Runtime weight for ${id}:"]:enabled`).length ===
      count;

  const providerKeysDoneSince = (start) =>
    performance.getEntriesByType('resource').some((entry) => {
      if (!entry.responseEnd || entry.responseEnd < start || entry.startTime < start - 1) {
        return false;
      }
      const url = new URL(entry.name);
      return url.origin === location.origin && url.pathname === '/admin/provider-keys';
    });

  const editorReady = (start) =>
    Boolean(
      find('[role="dialog"] #route-provider-model-id:enabled')?.value &&
        find('[role="dialog"] #route-edit-context-length:enabled')?.value &&
        find('[role="dialog"] #route-edit-max-output-length:enabled')?.value &&
        find('[role="dialog"] #route-api-key:enabled') &&
        find('[role="dialog"]')?.textContent?.includes('Reasoning coverage') &&
        providerKeysDoneSince(start),
    );

  function measure(name, start, complete, watchResources = false) {
    if (performance.getEntriesByName(name, 'measure').length) return;
    let done = false;
    let mutationObserver = null;
    let resourceObserver = null;
    const finish = () => {
      if (done || !complete()) return;
      done = true;
      mutationObserver?.disconnect();
      resourceObserver?.disconnect();
      performance.measure(name, { start });
    };
    mutationObserver = new MutationObserver(finish);
    mutationObserver.observe(document, { childList: true, attributes: true, subtree: true });
    if (watchResources && typeof PerformanceObserver !== 'undefined') {
      resourceObserver = new PerformanceObserver(finish);
      resourceObserver.observe({ type: 'resource', buffered: true });
    }
    finish();
  }

  measure('initialMs', 0, () => ready(firstModel, comparisonRoutesPerModel));

  let editClicks = 0;
  document.addEventListener(
    'click',
    ({ target, timeStamp }) => {
      const control = target.closest('button, [role="option"]');
      if (control?.matches('[role="option"]') && control.dataset.value === model) {
        measure('switchMs', timeStamp, () => ready(model, targetRoutesPerModel));
      } else if (control?.textContent.trim() === 'Edit') {
        editClicks += 1;
        if (editClicks === 1) {
          measure('editorColdMs', timeStamp, () => editorReady(timeStamp), true);
        } else if (editClicks === 2) {
          measure('editorWarmMs', timeStamp, () => editorReady(timeStamp), true);
        }
      }
    },
    true,
  );
}

function readMeasure(name) {
  return performance.getEntriesByName(name, 'measure')[0]?.toJSON();
}

async function waitTwoFrames(page) {
  await page.evaluate(
    () =>
      new Promise((resolve) =>
        requestAnimationFrame(() => requestAnimationFrame(() => resolve())),
      ),
  );
}

export async function runAdminRoutingStress({
  browser,
  origin,
  gateway,
  cpuThrottle = 4,
  netProfile = 'loopback',
}) {
  gateway.reset();
  const context = await browser.newContext({
    locale: 'en-US',
    viewport: { width: 1440, height: 900 },
  });
  let stage = 'setup';
  let cdpSession;
  try {
    const page = await context.newPage();
    page.setDefaultTimeout(20_000);
    cdpSession = await attachCdpSession(page, { cpuThrottle, netProfile });
    await page.addInitScript(browserMetricsInitScript);
    await page.addInitScript(observeStressRouting, routingStress);

    const { firstModel, model, firstEndpoint, editEndpoint, editProviderModelId } = routingStress;
    const requests = [];
    const timings = {};
    const typing = {};
    const nimbus = '/admin/nimbus/instances';
    const offload = '/admin/routing/offload-routes';
    const providerKeys = '/admin/provider-keys';
    const presetPath = '/admin/routing/reasoning-effort-preset';
    const openRouterPath = '/admin/routing/openrouter-providers';

    const waitForPath = (path) =>
      page.waitForResponse((response) => new URL(response.url()).pathname === path);
    let captured = 0;

    function record(phase) {
      for (const { method, path, status, bytes, modelId } of gateway.requests.slice(captured)) {
        if (!path.startsWith('/admin/')) continue;
        assert.equal(status, 200, `${phase}: ${method} ${path} returned ${status}`);
        const selected = phase === 'initial' ? firstModel : phase === 'switch' ? model : null;
        const poll = path === nimbus && modelId !== selected;
        requests.push({ phase: poll ? 'background' : phase, method, path, status, bytes });
      }
      captured = gateway.requests.length;
    }

    async function measure(phase, action, sideRequests) {
      stage = phase;
      record('background');
      await Promise.all([...sideRequests.map(waitForPath), action()]);
      const name = phase + 'Ms';
      const entry = await page.waitForFunction(readMeasure, name);
      timings[name] = (await entry.jsonValue()).duration;
      record(phase);
    }

    await measure('initial', () => page.goto(origin + '/dashboard/admin/routing'), [
      nimbus,
      offload,
    ]);

    await page.locator('#provider-route-model').click();
    await measure('switch', () => page.getByRole('option', { name: model, exact: true }).click(), [
      nimbus,
    ]);

    const rowInputs = page.locator(`input[aria-label^="Runtime weight for ${model}:"]:enabled`);
    assert.equal(await rowInputs.count(), routingStress.targetRoutesPerModel);

    const editRowWeight = page.getByLabel(`Runtime weight for ${editEndpoint}`, { exact: true });
    const editButton = editRowWeight
      .locator('xpath=ancestor::div[.//button[normalize-space()="Edit"]][1]')
      .getByRole('button', { name: 'Edit', exact: true });
    const dialog = page.getByRole('dialog', { name: 'Edit provider route' });

    await measure('editorCold', () => editButton.click(), [providerKeys]);
    await dialog.getByRole('button', { name: 'Close', exact: true }).click();
    await dialog.waitFor({ state: 'hidden' });
    record('editorCold');

    await measure('editorWarm', () => editButton.click(), [providerKeys]);
    await dialog.getByRole('button', { name: 'Close', exact: true }).click();
    await dialog.waitFor({ state: 'hidden' });
    record('editorWarm');

    // Phase: weightTyping — 16 alternating Backspace/digit keystrokes on the
    // first route's already-modified weight input of the 80-row model.
    stage = 'weightTyping';
    record('background');
    const weightInput = page.getByLabel(`Runtime weight for ${firstEndpoint}`, { exact: true });
    assert.equal(await weightInput.inputValue(), '1');
    await weightInput.fill('20');
    await weightInput.focus();
    await page.keyboard.press('End');
    await waitTwoFrames(page);

    const weightStart = await page.evaluate(() => window.__benchCdpMetrics.startWindow());
    for (let i = 0; i < WEIGHT_KEYS.length; i += 1) {
      await page.keyboard.press(WEIGHT_KEYS[i]);
      if (i + 1 < WEIGHT_KEYS.length) await delay(KEYSTROKE_INTERVAL_MS);
    }
    await waitTwoFrames(page);
    await delay(50);
    const rawWeight = await page.evaluate(
      (start) => window.__benchCdpMetrics.collectWindow(start, performance.now()),
      weightStart,
    );
    assert.equal(await weightInput.inputValue(), '29', 'weightTyping final input value mismatch');
    assert.ok(rawWeight.eventTimingSupported, 'Browser does not support Event Timing');
    assert.ok(rawWeight.loafSupported, 'Browser does not support Long Animation Frames');
    assert.equal(
      rawWeight.inputRafSamples.length,
      WEIGHT_KEYS.length,
      `weightTyping expected ${WEIGHT_KEYS.length} input events, saw ${rawWeight.inputRafSamples.length}`,
    );
    typing.weightTyping = summarizeTypingMetrics({
      totalKeys: WEIGHT_KEYS.length,
      ...rawWeight,
    });
    record('weightTyping');

    // Phase: dialogTyping — 20 real keystrokes into Provider model ID inside
    // Edit dialog, then verify delayed preview & OpenRouter responses do not
    // clobber a newer draft.
    stage = 'dialogTyping';
    record('background');
    await Promise.all([waitForPath(providerKeys), editButton.click()]);
    const modelIdInput = dialog.locator('#route-provider-model-id');
    await modelIdInput.waitFor({ state: 'visible' });
    await dialog.locator('#route-api-key:enabled').waitFor();
    assert.equal(await modelIdInput.inputValue(), editProviderModelId);
    await modelIdInput.focus();
    await page.keyboard.press('End');
    await waitTwoFrames(page);

    const dialogStart = await page.evaluate(() => window.__benchCdpMetrics.startWindow());
    for (let i = 0; i < DIALOG_SUFFIX.length; i += 1) {
      await page.keyboard.press(DIALOG_SUFFIX[i]);
      if (i + 1 < DIALOG_SUFFIX.length) await delay(KEYSTROKE_INTERVAL_MS);
    }
    const expectedTyped = editProviderModelId + DIALOG_SUFFIX;

    // Register response listeners immediately after the last measured keystroke
    // so neither the 250ms preset preview nor the 350ms OpenRouter discovery is missed.
    const stalePreviewResp = page.waitForResponse((response) => {
      if (response.request().method() !== 'POST') return false;
      if (new URL(response.url()).pathname !== presetPath) return false;
      return response.request().postDataJSON()?.provider_model_id === expectedTyped;
    });
    const staleOpenRouterReq = page.waitForRequest((request) => {
      if (request.method() !== 'GET') return false;
      const url = new URL(request.url());
      return (
        url.pathname === openRouterPath &&
        url.searchParams.get('provider_model_id') === expectedTyped
      );
    });
    const staleOpenRouterResp = page.waitForResponse((response) => {
      if (response.request().method() !== 'GET') return false;
      const url = new URL(response.url());
      return (
        url.pathname === openRouterPath &&
        url.searchParams.get('provider_model_id') === expectedTyped
      );
    });

    await waitTwoFrames(page);
    await delay(50);
    const rawDialog = await page.evaluate(
      (start) => window.__benchCdpMetrics.collectWindow(start, performance.now()),
      dialogStart,
    );
    assert.equal(
      await modelIdInput.inputValue(),
      expectedTyped,
      'dialogTyping final input value mismatch',
    );
    assert.equal(
      rawDialog.inputRafSamples.length,
      DIALOG_SUFFIX.length,
      `dialogTyping expected ${DIALOG_SUFFIX.length} input events, saw ${rawDialog.inputRafSamples.length}`,
    );
    typing.dialogTyping = summarizeTypingMetrics({
      totalKeys: DIALOG_SUFFIX.length,
      ...rawDialog,
    });

    // Stale async response check (outside the measured 20-keystroke window):
    // once the stale preview and OpenRouter requests are in flight, advance the
    // draft by one more character and verify neither delayed response clobbers it.
    stage = 'dialogTyping stale-preview check';
    await staleOpenRouterReq;
    const finalExpected = expectedTyped + '9';
    const latestPreviewResp = page.waitForResponse((response) => {
      if (response.request().method() !== 'POST') return false;
      if (new URL(response.url()).pathname !== presetPath) return false;
      return response.request().postDataJSON()?.provider_model_id === finalExpected;
    });
    const latestOpenRouterResp = page.waitForResponse((response) => {
      if (response.request().method() !== 'GET') return false;
      const url = new URL(response.url());
      return (
        url.pathname === openRouterPath &&
        url.searchParams.get('provider_model_id') === finalExpected
      );
    });
    await page.keyboard.press('9');
    const asyncResponses = await Promise.all([
      stalePreviewResp,
      staleOpenRouterResp,
      latestPreviewResp,
      latestOpenRouterResp,
    ]);
    for (const response of asyncResponses) {
      assert.equal(response.status(), 200, `Expected 200 for ${response.url()}`);
    }
    await waitTwoFrames(page);
    assert.equal(
      await modelIdInput.inputValue(),
      finalExpected,
      'Stale async preview or OpenRouter response clobbered the latest draft',
    );
    await dialog.getByRole('button', { name: 'Close', exact: true }).click();
    await dialog.waitFor({ state: 'hidden' });
    record('dialogTyping');

    assert.ok(
      requests.some((r) => r.phase === 'dialogTyping' && r.method === 'POST' && r.path === presetPath),
      'dialogTyping did not trigger reasoning-effort-preset preview',
    );
    assert.ok(
      requests.some(
        (r) => r.phase === 'dialogTyping' && r.method === 'GET' && r.path === openRouterPath,
      ),
      'dialogTyping did not trigger OpenRouter provider discovery',
    );

    return { timings, typing, requests };
  } catch (error) {
    const page = context.pages()[0];
    const body = await page
      ?.locator('body')
      .innerText({ timeout: 500 })
      .catch(() => '');
    const calls = gateway.requests.map((r) => `${r.method} ${r.path} ${r.status}`);
    throw new Error(
      `Admin Routing Stress ${stage} failed: ${error.message}\n${body?.slice(0, 400)}\n${calls.join('\n')}`,
      { cause: error },
    );
  } finally {
    await cdpSession?.detach();
    await context.close();
  }
}
