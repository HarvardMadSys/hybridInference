import assert from "node:assert/strict";
import { after, before, describe, test } from "node:test";
import { chromium } from "playwright";
import { buildFrontend, serveFrontend } from "../common/build-and-serve.mjs";
import { startMockGateway } from "../common/mock-gateway.mjs";
import { routing } from "../fixtures/admin-routing.mjs";

const controller = new AbortController();
for (const signal of ["SIGINT", "SIGTERM"]) {
  process.once(signal, () =>
    controller.abort(new Error(`Interrupted by ${signal}`)),
  );
}

const firstEndpoint = `${routing.firstModel}:local`;
const weightSel = `input[aria-label="Runtime weight for ${firstEndpoint}"]`;
const allWeightsSel = 'input[aria-label^="Runtime weight for "]';
const editDialogSel =
  '[role="dialog"][aria-labelledby="edit-provider-route-title"]';
const createDialogSel =
  '[role="dialog"][aria-labelledby="create-provider-route-title"]';

function inspectModal(page, dialogSel, bgSel) {
  return page.evaluate(
    ({ dialogSel, bgSel }) => {
      const dialog = document.querySelector(dialogSel);
      const active = document.activeElement;
      const bg = document.querySelector(bgSel);
      let bgInert = false;
      for (let el = bg; el; el = el.parentElement) {
        if (el.inert || el.hasAttribute("inert")) {
          bgInert = true;
          break;
        }
      }
      return {
        inside: Boolean(dialog && active && dialog.contains(active)),
        bgInert,
        tag: active?.tagName ?? null,
        id: active?.id ?? null,
        text: (active?.textContent ?? "").trim().slice(0, 50),
        ariaLabel: active?.getAttribute?.("aria-label") ?? null,
        isWeight: Boolean(
          active?.matches?.('input[aria-label^="Runtime weight for "]'),
        ),
      };
    },
    { dialogSel, bgSel },
  );
}

function isNodeInert(locator) {
  return locator.evaluate((el) => {
    for (let node = el; node; node = node.parentElement) {
      if (node.inert || node.hasAttribute("inert")) return true;
    }
    return false;
  });
}

function strayWrites(gateway, since) {
  return gateway.requests
    .slice(since)
    .filter(
      (r) =>
        r.method === "PATCH" ||
        (r.method === "PUT" && r.path.startsWith("/admin/routing/weights/")),
    );
}

async function assertTabCycleInside(
  page,
  dialogSel,
  bgSel,
  steps,
  failures,
  label,
) {
  const visited = new Set();
  for (const key of ["Tab", "Shift+Tab"]) {
    for (let i = 1; i <= steps; i += 1) {
      await page.keyboard.press(key);
      const s = await inspectModal(page, dialogSel, bgSel);
      if (!s.inside || s.isWeight) {
        failures.push(
          `${label} ${key} #${i} escaped to <${s.tag}> id=${s.id} text=${JSON.stringify(s.text)} aria-label=${JSON.stringify(s.ariaLabel)}`,
        );
        return visited.size;
      }
      if (key === "Tab") visited.add(`${s.tag}#${s.id}:${s.text}`);
    }
  }
  return visited.size;
}

async function openRouting(browser, origin) {
  const context = await browser.newContext({
    locale: "en-US",
    viewport: { width: 1440, height: 900 },
  });
  const page = await context.newPage();
  page.setDefaultTimeout(10_000);
  await page.goto(origin + "/dashboard/admin/routing");
  await page.waitForFunction(
    ({ firstModel, routesPerModel }) =>
      document.querySelector("#provider-route-model:enabled")?.dataset.value ===
        firstModel &&
      Boolean(document.querySelector("#provider-route-strategy:enabled")) &&
      document.querySelectorAll(
        `input[aria-label^="Runtime weight for ${firstModel}:"]:enabled`,
      ).length === routesPerModel,
    routing,
  );
  return { context, page };
}

describe("Admin Routing route dialogs modal focus isolation", () => {
  let gateway;
  let server;
  let browser;

  before(async () => {
    gateway = await startMockGateway();
    try {
      await buildFrontend(gateway.url, controller.signal);
      server = await serveFrontend(controller.signal);
      browser = await chromium.launch({
        headless: true,
        handleSIGINT: false,
        handleSIGTERM: false,
      });
    } catch (error) {
      await browser?.close();
      await Promise.all([server?.close(), gateway.close()]);
      throw error;
    }
  });

  after(async () => {
    try {
      await browser?.close();
    } finally {
      await Promise.all([server?.close(), gateway.close()]);
    }
  });

  test("Scenario 1: Edit dialog isolates Tab/Enter, keeps Select interactive, recovers focus from nested ConfirmDialog, and restores Edit trigger", async () => {
    gateway.reset();
    const { context, page } = await openRouting(browser, server.origin);
    try {
      const editBtn = page
        .locator(weightSel)
        .locator('xpath=ancestor::div[.//button[normalize-space()="Edit"]][1]')
        .getByRole("button", { name: "Edit", exact: true });
      const dialog = page.locator(editDialogSel);

      const keysLoaded = page.waitForResponse(
        (res) => new URL(res.url()).pathname === "/admin/provider-keys",
      );
      await editBtn.click();
      await dialog.waitFor({ state: "visible" });
      await keysLoaded;
      await dialog.locator("#route-api-key:enabled").waitFor();

      const since = gateway.requests.length;
      const failures = [];
      const init = await inspectModal(page, editDialogSel, weightSel);
      if (!init.inside)
        failures.push(
          `Initial focus outside Edit: <${init.tag}> "${init.text}"`,
        );
      if (!init.bgInert)
        failures.push("Background not inert while Edit dialog open");

      // Scenario 1 repro: Tab x2 then Enter must never hit background Disable.
      for (let i = 1; i <= 2; i += 1) {
        await page.keyboard.press("Tab");
        const s = await inspectModal(page, editDialogSel, weightSel);
        if (!s.inside)
          failures.push(`Tab #${i} escaped Edit to <${s.tag}> "${s.text}"`);
      }
      await page.keyboard.press("Enter");
      await page.waitForTimeout(150);
      const writes = strayWrites(gateway, since);
      if (writes.length > 0) {
        failures.push(
          `Stray writes: ${writes.map((w) => `${w.method} ${w.path}`).join(", ")}`,
        );
      }

      const visited = await assertTabCycleInside(
        page,
        editDialogSel,
        weightSel,
        22,
        failures,
        "Edit",
      );
      assert.equal(
        failures.length,
        0,
        `Scenario 1 failures:\n- ${failures.join("\n- ")}`,
      );
      assert.ok(
        visited >= 4,
        `Expected >=4 controls visited in Edit, got ${visited}`,
      );

      // <Select> inside Edit dialog stays non-inert, selects via keyboard, and consumes Escape.
      const deploySelect = dialog.locator("#route-deployment-type");
      const beforeVal = await deploySelect.getAttribute("data-value");
      await deploySelect.focus();
      await page.keyboard.press("Enter");
      const listbox = dialog.getByRole("listbox");
      await listbox.waitFor({ state: "visible" });
      assert.equal(await isNodeInert(listbox), false);
      await page.keyboard.press("ArrowDown");
      await page.keyboard.press("Enter");
      await listbox.waitFor({ state: "hidden" });
      assert.notEqual(await deploySelect.getAttribute("data-value"), beforeVal);
      await page.keyboard.press("Enter");
      await listbox.waitFor({ state: "visible" });
      await page.keyboard.press("Escape");
      await listbox.waitFor({ state: "hidden" });
      assert.equal(await dialog.isVisible(), true);

      // Nested ConfirmDialog: cancelling via Escape OR Cancel keeps focus inside Edit (not body).
      const saveRouteUrl = `**/admin/routing/provider-routes/${routing.firstModel}/*`;
      await page.route(saveRouteUrl, (route) => {
        if (route.request().method() !== "PUT") return route.continue();
        return route.fulfill({
          status: 403,
          contentType: "application/json",
          body: JSON.stringify({
            detail: "Confirm with your password.",
            error_code: "ADMIN_CONFIRMATION_REQUIRED",
          }),
        });
      });
      await dialog
        .locator("#route-base-url")
        .fill("https://new-host.example.test/v1");
      const saveBtn = dialog.getByRole("button", { name: /^Save changes to / });
      const confirmDialog = page.getByRole("dialog", {
        name: "Send the provider's keys to a new address?",
      });
      for (const method of ["Escape", "Cancel"]) {
        await saveBtn.click();
        await confirmDialog.waitFor({ state: "visible" });
        assert.equal(await isNodeInert(confirmDialog), false);
        if (method === "Escape") await page.keyboard.press("Escape");
        else
          await confirmDialog
            .getByRole("button", { name: "Cancel", exact: true })
            .click();
        await confirmDialog.waitFor({ state: "hidden" });
        const afterCancel = await inspectModal(page, editDialogSel, weightSel);
        assert.equal(
          afterCancel.bgInert,
          true,
          `Background must stay inert after ${method}`,
        );
        assert.equal(
          afterCancel.inside,
          true,
          `Focus must stay inside Edit after nested ConfirmDialog ${method}, got <${afterCancel.tag}>`,
        );
      }
      await page.unroute(saveRouteUrl);

      assert.deepEqual(strayWrites(gateway, since), []);
      await page.keyboard.press("Escape");
      await dialog.waitFor({ state: "hidden" });
      assert.equal(
        (await inspectModal(page, editDialogSel, weightSel)).bgInert,
        false,
      );
      assert.equal(
        await editBtn.evaluate((el) => document.activeElement === el),
        true,
      );
    } finally {
      await context.close();
    }
  });

  test("Scenario 2: Create model traps Tab/Shift+Tab, protects background weights, and restores Create model trigger", async () => {
    gateway.reset();
    const { context, page } = await openRouting(browser, server.origin);
    try {
      const createBtn = page.getByRole("button", {
        name: "Create model",
        exact: true,
      });
      assert.equal(await page.locator(weightSel).inputValue(), "1");
      const dialog = page.locator(createDialogSel);

      await createBtn.click();
      await dialog.waitFor({ state: "visible" });

      const since = gateway.requests.length;
      const failures = [];
      const init = await inspectModal(page, createDialogSel, weightSel);
      if (!init.inside)
        failures.push(
          `Initial focus outside Create: <${init.tag}> "${init.text}"`,
        );
      if (!init.bgInert)
        failures.push("Background not inert while Create model open");

      await assertTabCycleInside(
        page,
        createDialogSel,
        weightSel,
        24,
        failures,
        "Create",
      );
      assert.equal(
        failures.length,
        0,
        `Scenario 2 failures:\n- ${failures.join("\n- ")}`,
      );

      // <Select> inside Create model dialog consumes Escape without closing dialog.
      await dialog.locator("#new-model-strategy").focus();
      await page.keyboard.press("Enter");
      const listbox = dialog.getByRole("listbox");
      await listbox.waitFor({ state: "visible" });
      await page.keyboard.press("Escape");
      await listbox.waitFor({ state: "hidden" });
      assert.equal(await dialog.isVisible(), true);

      const weights = await page
        .locator(allWeightsSel)
        .evaluateAll((els) => els.map((e) => e.value));
      assert.ok(weights.length > 0 && weights.every((v) => v === "1"));
      assert.deepEqual(strayWrites(gateway, since), []);

      await page.keyboard.press("Escape");
      await dialog.waitFor({ state: "hidden" });
      assert.equal(
        (await inspectModal(page, createDialogSel, weightSel)).bgInert,
        false,
      );
      assert.equal(
        await createBtn.evaluate((el) => document.activeElement === el),
        true,
      );
    } finally {
      await context.close();
    }
  });
});
