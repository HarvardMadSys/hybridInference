import assert from 'node:assert/strict';
import { setTimeout as delay } from 'node:timers/promises';
import {
  attachCdpSession,
  browserMetricsInitScript,
  summarizeTypingMetrics,
} from '../common/cdp-metrics.mjs';
import { routingStress } from '../fixtures/admin-routing.mjs';

const KEYSTROKE_INTERVAL_MS = 35;
const WEIGHT_KEYS = Array.from({ length: 8 }, (_, i) => ['Backspace', String(i + 2)]).flat();
const DIALOG_SUFFIX = '-v2-canary-012345678';

// Measure initial load, 80-row switch, and cold/warm editor open on the page
// clock. Editor readiness requires dialog inputs, reasoning coverage, AND React
// committing the fixture-specific /admin/provider-keys option label into an
// enabled #route-api-key control (not merely HTTP finish or pre-effect mount).
function observeStressRouting({
  firstModel,
  model,
  comparisonRoutesPerModel,
  targetRoutesPerModel,
  editApiKeyOptionText,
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

  const editorReady = (start) => {
    const dialog = find('[role="dialog"]');
    const keySelect = find('[role="dialog"] #route-api-key:enabled');
    return Boolean(
      dialog?.textContent?.includes('Reasoning coverage') &&
        find('[role="dialog"] #route-provider-model-id:enabled')?.value &&
        find('[role="dialog"] #route-edit-context-length:enabled')?.value &&
        find('[role="dialog"] #route-edit-max-output-length:enabled')?.value &&
        keySelect?.textContent?.includes(editApiKeyOptionText) &&
        providerKeysDoneSince(start),
    );
  };

  function measure(name, start, complete, watchResources = false) {
    if (performance.getEntriesByName(name, 'measure').length) return;
    let done = false;
    let mutations = null;
    let resources = null;
    const finish = () => {
      if (done || !complete()) return;
      done = true;
      mutations?.disconnect();
      resources?.disconnect();
      performance.measure(name, { start });
    };
    mutations = new MutationObserver(finish);
    mutations.observe(document, {
      childList: true,
      attributes: true,
      characterData: true,
      subtree: true,
    });
    if (watchResources && typeof PerformanceObserver !== 'undefined') {
      resources = new PerformanceObserver(finish);
      resources.observe({ type: 'resource', buffered: true });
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
        if (editClicks <= 2) {
          const name = editClicks === 1 ? 'editorColdMs' : 'editorWarmMs';
          measure(name, timeStamp, () => editorReady(timeStamp), true);
        }
      }
    },
    true,
  );
}

const readMeasure = (name) => performance.getEntriesByName(name, 'measure')[0]?.toJSON();
const waitTwoFrames = (page) =>
  page.evaluate(
    () => new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve))),
  );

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

    const {
      firstModel,
      model,
      firstEndpoint,
      editEndpoint,
      editProviderModelId,
      editApiKeyOptionText,
    } = routingStress;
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
      const entry = await page.waitForFunction(readMeasure, phase + 'Ms');
      timings[phase + 'Ms'] = (await entry.jsonValue()).duration;
      record(phase);
    }

    async function typeBurst(keys) {
      await waitTwoFrames(page);
      const start = await page.evaluate(() => window.__benchCdpMetrics.startWindow());
      for (let i = 0; i < keys.length; i += 1) {
        await page.keyboard.press(keys[i]);
        if (i + 1 < keys.length) await delay(KEYSTROKE_INTERVAL_MS);
      }
      return start;
    }

    await measure('initial', () => page.goto(origin + '/dashboard/admin/routing'), [
      nimbus,
      offload,
    ]);
    await page.locator('#provider-route-model').click();
    await measure('switch', () => page.getByRole('option', { name: model, exact: true }).click(), [
      nimbus,
    ]);
    assert.equal(
      await page.locator(`input[aria-label^="Runtime weight for ${model}:"]:enabled`).count(),
      routingStress.targetRoutesPerModel,
    );

    const editButton = page
      .getByLabel(`Runtime weight for ${editEndpoint}`, { exact: true })
      .locator('xpath=ancestor::div[.//button[normalize-space()="Edit"]][1]')
      .getByRole('button', { name: 'Edit', exact: true });
    const dialog = page.getByRole('dialog', { name: 'Edit provider route' });
    const keyTrigger = dialog.locator('#route-api-key');

    await measure('editorCold', () => editButton.click(), [providerKeys]);
    assert.ok((await keyTrigger.innerText()).includes(editApiKeyOptionText));
    // Outside timing: verify the fetched fixture key option is selectable in the listbox.
    await keyTrigger.click();
    const fetchedOption = page.getByRole('option', { name: editApiKeyOptionText, exact: true });
    await fetchedOption.waitFor({ state: 'visible' });
    await fetchedOption.click();
    await dialog.getByRole('button', { name: 'Close', exact: true }).click();
    await dialog.waitFor({ state: 'hidden' });
    record('editorCold');

    await measure('editorWarm', () => editButton.click(), [providerKeys]);
    assert.ok((await keyTrigger.innerText()).includes(editApiKeyOptionText));
    await dialog.getByRole('button', { name: 'Close', exact: true }).click();
    await dialog.waitFor({ state: 'hidden' });
    record('editorWarm');

    // Phase: weightTyping — 16 alternating Backspace/digit keystrokes on the
    // first route's pre-modified weight input of the 80-row model.
    stage = 'weightTyping';
    record('background');
    const weightInput = page.getByLabel(`Runtime weight for ${firstEndpoint}`, { exact: true });
    assert.equal(await weightInput.inputValue(), '1');
    await weightInput.fill('20');
    await weightInput.focus();
    await page.keyboard.press('End');
    const weightStart = await typeBurst(WEIGHT_KEYS);
    await waitTwoFrames(page);
    await delay(50);
    const rawWeight = await page.evaluate(
      (start) => window.__benchCdpMetrics.collectWindow(start, performance.now()),
      weightStart,
    );
    assert.equal(await weightInput.inputValue(), '29', 'weightTyping final input value mismatch');
    assert.ok(rawWeight.eventTimingSupported, 'Browser does not support Event Timing');
    assert.ok(rawWeight.loafSupported, 'Browser does not support Long Animation Frames');
    assert.equal(rawWeight.inputRafSamples.length, WEIGHT_KEYS.length);
    typing.weightTyping = summarizeTypingMetrics({ totalKeys: WEIGHT_KEYS.length, ...rawWeight });
    record('weightTyping');

    // Phase: dialogTyping — 20 keystrokes into Provider model ID, checking
    // typed value and debounced preview/discovery HTTP 200 statuses.
    stage = 'dialogTyping';
    record('background');
    await Promise.all([waitForPath(providerKeys), editButton.click()]);
    const modelIdInput = dialog.locator('#route-provider-model-id');
    await modelIdInput.waitFor({ state: 'visible' });
    await page.waitForFunction(
      (expected) =>
        Boolean(
          document
            .querySelector('[role="dialog"] #route-api-key:enabled')
            ?.textContent?.includes(expected),
        ),
      editApiKeyOptionText,
    );
    assert.equal(await modelIdInput.inputValue(), editProviderModelId);
    await modelIdInput.focus();
    await page.keyboard.press('End');

    const expectedTyped = editProviderModelId + DIALOG_SUFFIX;
    const dialogStart = await typeBurst([...DIALOG_SUFFIX]);
    const previewResp = page.waitForResponse(
      (res) =>
        res.request().method() === 'POST' &&
        new URL(res.url()).pathname === presetPath &&
        res.request().postDataJSON()?.provider_model_id === expectedTyped,
    );
    const openRouterResp = page.waitForResponse((res) => {
      if (res.request().method() !== 'GET') return false;
      const u = new URL(res.url());
      return u.pathname === openRouterPath && u.searchParams.get('provider_model_id') === expectedTyped;
    });
    await waitTwoFrames(page);
    await delay(50);
    const rawDialog = await page.evaluate(
      (start) => window.__benchCdpMetrics.collectWindow(start, performance.now()),
      dialogStart,
    );
    assert.equal(await modelIdInput.inputValue(), expectedTyped);
    assert.equal(rawDialog.inputRafSamples.length, DIALOG_SUFFIX.length);
    typing.dialogTyping = summarizeTypingMetrics({ totalKeys: DIALOG_SUFFIX.length, ...rawDialog });

    for (const res of await Promise.all([previewResp, openRouterResp])) {
      assert.equal(res.status(), 200, `Expected 200 for ${res.url()}`);
    }
    assert.equal(await modelIdInput.inputValue(), expectedTyped);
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
    const body = await page?.locator('body').innerText({ timeout: 500 }).catch(() => '');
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
