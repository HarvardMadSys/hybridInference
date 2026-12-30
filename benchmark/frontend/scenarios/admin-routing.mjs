import assert from 'node:assert/strict';
import { attachCdpSession } from '../common/cdp-metrics.mjs';
import { routing } from '../fixtures/admin-routing.mjs';

export function assertSaveCoverageRefresh(
  requests,
  { model = routing.model, strictSingleModelRefresh = false } = {},
) {
  const allPath = '/admin/routing/provider-routes';
  const singlePath = `${allPath}/${encodeURIComponent(model)}`;
  const saveGets = requests.filter((r) => r.phase === 'save' && r.method === 'GET');
  if (strictSingleModelRefresh) {
    const fullCatalog = saveGets.filter((r) => r.path === allPath);
    assert.equal(
      fullCatalog.length,
      0,
      `Weight save regressed to full-catalog refresh (${allPath})`,
    );
    const singleModel = saveGets.filter((r) => r.path === singlePath);
    assert.equal(
      singleModel.length,
      1,
      `Expected exactly 1 single-model coverage refresh (${singlePath}), saw ${singleModel.length}`,
    );
    return;
  }
  assert.ok(
    saveGets.some((r) => r.path === allPath || r.path === singlePath),
    'Weight save did not refresh reasoning coverage',
  );
}

// Record both ends on the page clock. Playwright's actionability checks, polling
// and round trips must not enter the timings. These measure DOM readiness, not paint.
function observeRouting({ firstModel, model, routesPerModel, targetEndpoint }) {
  const find = (selector) => document.querySelector(selector);
  const ready = (id) =>
    find('#provider-route-model:enabled')?.dataset.value === id &&
    find('#provider-route-strategy:enabled') &&
    document.querySelectorAll(`input[aria-label^="Runtime weight for ${id}:"]:enabled`).length ===
      routesPerModel;

  function measure(name, start, complete) {
    if (performance.getEntriesByName(name, 'measure').length) return;
    const observer = new MutationObserver(() => {
      if (!complete()) return;
      observer.disconnect();
      performance.measure(name, { start });
    });
    observer.observe(document, { childList: true, attributes: true, subtree: true });
  }

  measure('initialMs', 0, () => ready(firstModel));
  const saveLabel = `Save changes to ${model} weights`;
  document.addEventListener(
    'click',
    ({ target, timeStamp }) => {
      const control = target.closest('button, [role="option"]');
      if (control?.matches('[role="option"]') && control.dataset.value === model) {
        measure('switchMs', timeStamp, () => ready(model));
      } else if (control?.textContent.trim() === 'Edit') {
        measure(
          'editorMs',
          timeStamp,
          () =>
            find('[role="dialog"] #route-edit-context-length:enabled')?.value &&
            find('#route-edit-max-output-length:enabled')?.value &&
            find('[role="dialog"]').textContent.includes('Reasoning coverage'),
        );
      } else if (control?.getAttribute('aria-label') === saveLabel) {
        // A typed 0 is only a draft. Reset becomes available after the server
        // accepts the override and the shared write lock has been released.
        measure(
          'saveMs',
          timeStamp,
          () =>
            find(`input[aria-label="Runtime weight for ${targetEndpoint}"]:enabled`)?.value ===
              '0' &&
            find(`button[aria-label="Clear ${targetEndpoint} weight override"]:enabled`) &&
            !find(`button[aria-label="${saveLabel}"]`),
        );
      }
    },
    true,
  );
}

// The controls may unlock before an asynchronous read finishes. Wait for both,
// using the browser's original timestamps even if the driver polls much later.
function readTiming({ name, coveragePaths }) {
  const dom = performance.getEntriesByName(name, 'measure')[0];
  if (!dom || name !== 'saveMs') return dom?.toJSON();
  const refresh = performance.getEntriesByType('resource').find((entry) => {
    if (entry.startTime < dom.startTime || !entry.responseEnd) return false;
    const url = new URL(entry.name);
    return url.origin === location.origin && coveragePaths.includes(url.pathname);
  });
  if (refresh) return { duration: Math.max(dom.duration, refresh.responseEnd - dom.startTime) };
}

export async function runAdminRouting({
  browser,
  origin,
  gateway,
  cpuThrottle = 1,
  netProfile = 'loopback',
  strictSingleModelRefresh = false,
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
    page.setDefaultTimeout(10_000);
    cdpSession = await attachCdpSession(page, { cpuThrottle, netProfile });
    await page.addInitScript(observeRouting, routing);
    const { model, siblingEndpoint, targetEndpoint } = routing;
    const requests = [];
    const timings = {};
    const nimbus = '/admin/nimbus/instances';
    const offload = '/admin/routing/offload-routes';
    const all = '/admin/routing/provider-routes';
    const coveragePaths = [all, `${all}/${encodeURIComponent(model)}`];
    const waitFor = (path) =>
      page.waitForResponse((response) => new URL(response.url()).pathname === path);
    let captured = 0;

    function record(phase) {
      for (const { method, path, status, bytes, modelId } of gateway.requests.slice(captured)) {
        if (!path.startsWith('/admin/')) continue;
        assert.equal(status, 200, `${phase}: ${method} ${path} returned ${status}`);
        // Attribute the query for a newly selected model to that operation.
        // Other Nimbus requests are independent of the row being edited.
        const selected =
          phase === 'initial' ? routing.firstModel : phase === 'switch' ? model : null;
        const poll = path === nimbus && modelId !== selected;
        requests.push({ phase: poll ? 'background' : phase, method, path, status, bytes });
      }
      captured = gateway.requests.length;
    }

    // Drain the known side requests before moving the counter to the next
    // action. Save starts its offload refresh without waiting for it.
    async function measure(phase, action, sideRequests) {
      stage = phase;
      record('background');
      await Promise.all([...sideRequests.map(waitFor), action()]);
      const name = phase + 'Ms';
      const entry = await page.waitForFunction(readTiming, { name, coveragePaths });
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

    // Inspect a specific sibling of the route we disable. Its coverage must
    // change even though its own weight does not.
    const sibling = page.getByLabel(`Runtime weight for ${siblingEndpoint}`, { exact: true });
    const edit = sibling
      .locator('xpath=ancestor::div[.//button[normalize-space()="Edit"]][1]')
      .getByRole('button', { name: 'Edit', exact: true });
    const dialog = page.getByRole('dialog', { name: 'Edit provider route' });
    const high = dialog.getByRole('listitem').filter({ hasText: 'high (default)' });
    await measure('editor', () => edit.click(), ['/admin/provider-keys']);
    await high.getByText('1 local · 1 cloud', { exact: true }).waitFor();
    await dialog.getByRole('button', { name: 'Close', exact: true }).click();

    const weight = page.getByLabel(`Runtime weight for ${targetEndpoint}`, { exact: true });
    assert.equal(await weight.inputValue(), '1');
    await weight.fill('0');
    const save = page.getByRole('button', {
      name: `Save changes to ${model} weights`,
      exact: true,
    });
    await measure('save', () => save.click(), [offload]);

    // A successful weight write can still be followed by a failed coverage
    // read. Validate the response and the changed UI outside the measurement.
    stage = 'coverage check';
    assertSaveCoverageRefresh(requests, { model, strictSingleModelRefresh });
    assert.equal(await page.getByText(/Could not refresh reasoning coverage/).count(), 0);
    await edit.click();
    await high.getByText('1 local · Single route', { exact: true }).waitFor();
    return { timings, requests };
  } catch (error) {
    const page = context.pages()[0];
    const body = await page
      ?.locator('body')
      .innerText({ timeout: 500 })
      .catch(() => '');
    const calls = gateway.requests.map((r) => `${r.method} ${r.path} ${r.status}`);
    throw new Error(
      `Admin Routing ${stage} failed: ${error.message}\n${body?.slice(0, 400)}\n${calls.join('\n')}`,
      { cause: error },
    );
  } finally {
    await cdpSession?.detach();
    await context.close();
  }
}
