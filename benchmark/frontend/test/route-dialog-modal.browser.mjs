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
const weightInputSelector = `input[aria-label="Runtime weight for ${firstEndpoint}"]`;
const allWeightInputsSelector = `input[aria-label^="Runtime weight for "]`;

async function inspectFocusAndBackground(
  page,
  dialogSelector,
  backgroundSelector,
) {
  return page.evaluate(
    ({ dialogSelector, backgroundSelector }) => {
      const dialog = document.querySelector(dialogSelector);
      const active = document.activeElement;
      const bg = document.querySelector(backgroundSelector);
      let backgroundInert = false;
      for (let el = bg; el; el = el.parentElement) {
        if (el.inert || el.hasAttribute("inert")) {
          backgroundInert = true;
          break;
        }
      }
      return {
        dialogOpen: Boolean(dialog),
        activeInsideDialog: Boolean(
          dialog && active && dialog.contains(active),
        ),
        activeTag: active?.tagName ?? null,
        activeId: active?.id ?? null,
        activeText: (active?.textContent ?? "").trim().slice(0, 60),
        activeAriaLabel: active?.getAttribute?.("aria-label") ?? null,
        activeIsBackgroundWeight: Boolean(
          active &&
          active.matches?.('input[aria-label^="Runtime weight for "]'),
        ),
        backgroundInert,
      };
    },
    { dialogSelector, backgroundSelector },
  );
}

async function countDialogFocusables(page, dialogSelector) {
  return page.evaluate((selector) => {
    const dialog = document.querySelector(selector);
    if (!dialog) return 0;
    const candidates = dialog.querySelectorAll(
      'a[href], button:not([disabled]), input:not([disabled]):not([type="hidden"]), select:not([disabled]), textarea:not([disabled]), summary, [tabindex]:not([tabindex="-1"])',
    );
    return Array.from(candidates).filter((el) => {
      if (el.closest('[inert], [hidden], [aria-hidden="true"]')) return false;
      const style = window.getComputedStyle(el);
      if (style.display === "none" || style.visibility === "hidden")
        return false;
      const details = el.closest("details");
      if (details && !details.open && !el.closest("summary")) return false;
      return true;
    }).length;
  }, dialogSelector);
}

async function openAdminRouting(browser, origin) {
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
      await Promise.all([server?.close(), gateway?.close()]);
    }
  });

  test("Scenario 1: Edit provider route traps focus, inerts background, keeps Select interactive, and restores focus", async () => {
    gateway.reset();
    const { context, page } = await openAdminRouting(browser, server.origin);
    try {
      const weightInput = page.locator(weightInputSelector);
      const editButton = weightInput
        .locator('xpath=ancestor::div[.//button[normalize-space()="Edit"]][1]')
        .getByRole("button", { name: "Edit", exact: true });
      const dialogSelector =
        '[role="dialog"][aria-labelledby="edit-provider-route-title"]';
      const dialog = page.locator(dialogSelector);

      const keysLoaded = page.waitForResponse(
        (response) =>
          new URL(response.url()).pathname === "/admin/provider-keys",
      );
      await editButton.click();
      await dialog.waitFor({ state: "visible" });
      await keysLoaded;
      await dialog.locator("#route-api-key:enabled").waitFor();

      const requestsAfterOpen = gateway.requests.length;
      const initial = await inspectFocusAndBackground(
        page,
        dialogSelector,
        weightInputSelector,
      );
      const failures = [];
      if (!initial.activeInsideDialog) {
        failures.push(
          `Initial focus was outside Edit dialog: <${initial.activeTag}> id=${initial.activeId} text=${JSON.stringify(initial.activeText)}`,
        );
      }
      if (!initial.backgroundInert) {
        failures.push(
          "Background route table was not inert while Edit dialog was open",
        );
      }

      // Reproduce Scenario 1: Tab twice then Enter must never escape to background Disable button.
      for (let step = 1; step <= 2; step += 1) {
        await page.keyboard.press("Tab");
        const state = await inspectFocusAndBackground(
          page,
          dialogSelector,
          weightInputSelector,
        );
        if (!state.activeInsideDialog) {
          failures.push(
            `Tab #${step} escaped Edit dialog to <${state.activeTag}> text=${JSON.stringify(state.activeText)} aria-label=${JSON.stringify(state.activeAriaLabel)}`,
          );
        }
      }
      await page.keyboard.press("Enter");
      await page.waitForTimeout(150);

      const strayWrites = gateway.requests
        .slice(requestsAfterOpen)
        .filter(
          (req) =>
            req.method === "PATCH" ||
            (req.method === "PUT" &&
              req.path.startsWith("/admin/routing/weights/")),
        );
      if (strayWrites.length > 0) {
        failures.push(
          `Stray background write(s) fired while Edit dialog open: ${strayWrites.map((r) => `${r.method} ${r.path}`).join(", ")}`,
        );
      }

      // Full forward Tab and reverse Shift+Tab cycle must stay strictly inside Edit dialog.
      const focusableCount = await countDialogFocusables(page, dialogSelector);
      assert.ok(
        focusableCount >= 5,
        `Expected at least 5 focusables in Edit dialog, got ${focusableCount}`,
      );
      const cycleSteps = focusableCount + 4;
      const visitedForward = new Set();
      for (let step = 1; step <= cycleSteps; step += 1) {
        await page.keyboard.press("Tab");
        const state = await inspectFocusAndBackground(
          page,
          dialogSelector,
          weightInputSelector,
        );
        if (!state.activeInsideDialog) {
          failures.push(
            `Forward Tab cycle step ${step} escaped Edit dialog to <${state.activeTag}> id=${state.activeId} text=${JSON.stringify(state.activeText)}`,
          );
          break;
        }
        visitedForward.add(
          `${state.activeTag}#${state.activeId}:${state.activeText}`,
        );
      }
      for (let step = 1; step <= cycleSteps; step += 1) {
        await page.keyboard.press("Shift+Tab");
        const state = await inspectFocusAndBackground(
          page,
          dialogSelector,
          weightInputSelector,
        );
        if (!state.activeInsideDialog) {
          failures.push(
            `Reverse Shift+Tab cycle step ${step} escaped Edit dialog to <${state.activeTag}> id=${state.activeId} text=${JSON.stringify(state.activeText)}`,
          );
          break;
        }
      }

      assert.equal(
        failures.length,
        0,
        `Scenario 1 failures:\n- ${failures.join("\n- ")}`,
      );
      assert.ok(
        visitedForward.size >= 4,
        `Expected forward Tab cycle to traverse controls inside Edit dialog, visited ${visitedForward.size}`,
      );

      // Verify <Select> inside Edit dialog remains keyboard-interactive (portaled inside dialog, not inert).
      const deploymentSelect = dialog.locator("#route-deployment-type");
      const beforeDeployment =
        await deploymentSelect.getAttribute("data-value");
      await deploymentSelect.focus();
      await page.keyboard.press("Enter");
      const listbox = dialog.getByRole("listbox");
      await listbox.waitFor({ state: "visible" });
      const listboxInert = await listbox.evaluate((el) => {
        for (let node = el; node; node = node.parentElement) {
          if (node.inert || node.hasAttribute("inert")) return true;
        }
        return false;
      });
      assert.equal(
        listboxInert,
        false,
        "Select listbox inside Edit dialog must not be inert",
      );
      await page.keyboard.press("ArrowDown");
      await page.keyboard.press("Enter");
      await listbox.waitFor({ state: "hidden" });
      const afterDeployment = await deploymentSelect.getAttribute("data-value");
      assert.notEqual(
        afterDeployment,
        beforeDeployment,
        "Keyboard selection inside Edit dialog Select must update the value",
      );

      // Escape while Select is open closes only the Select, leaving the dialog open.
      await page.keyboard.press("Enter");
      await listbox.waitFor({ state: "visible" });
      await page.keyboard.press("Escape");
      await listbox.waitFor({ state: "hidden" });
      assert.equal(
        await dialog.isVisible(),
        true,
        "Escape on open Select must not close Edit dialog",
      );

      // Confirm zero PATCH or background weight PUT requests occurred throughout.
      const totalStrayWrites = gateway.requests
        .slice(requestsAfterOpen)
        .filter(
          (req) =>
            req.method === "PATCH" ||
            (req.method === "PUT" &&
              req.path.startsWith("/admin/routing/weights/")),
        );
      assert.deepEqual(totalStrayWrites, []);

      // Escape closes the Edit dialog, clears background inert, and restores focus to the Edit button.
      await page.keyboard.press("Escape");
      await dialog.waitFor({ state: "hidden" });
      const afterClose = await inspectFocusAndBackground(
        page,
        dialogSelector,
        weightInputSelector,
      );
      assert.equal(
        afterClose.backgroundInert,
        false,
        "Background inert must be cleared on close",
      );
      const focusRestored = await editButton.evaluate(
        (el) => document.activeElement === el,
      );
      assert.equal(
        focusRestored,
        true,
        "Focus must return to the Edit button when dialog closes",
      );
    } finally {
      await context.close();
    }
  });

  test("Scenario 2: Create model traps focus, blocks Tab into background weights, and restores focus", async () => {
    gateway.reset();
    const { context, page } = await openAdminRouting(browser, server.origin);
    try {
      const createModelButton = page.getByRole("button", {
        name: "Create model",
        exact: true,
      });
      const weightInput = page.locator(weightInputSelector);
      assert.equal(await weightInput.inputValue(), "1");

      const dialogSelector =
        '[role="dialog"][aria-labelledby="create-provider-route-title"]';
      const dialog = page.locator(dialogSelector);

      await createModelButton.click();
      await dialog.waitFor({ state: "visible" });

      const requestsAfterOpen = gateway.requests.length;
      const initial = await inspectFocusAndBackground(
        page,
        dialogSelector,
        weightInputSelector,
      );
      const failures = [];
      if (!initial.activeInsideDialog) {
        failures.push(
          `Initial focus was outside Create model dialog: <${initial.activeTag}> id=${initial.activeId} text=${JSON.stringify(initial.activeText)}`,
        );
      }
      if (!initial.backgroundInert) {
        failures.push(
          "Background route table was not inert while Create model dialog was open",
        );
      }

      const focusableCount = await countDialogFocusables(page, dialogSelector);
      assert.ok(
        focusableCount >= 5,
        `Expected at least 5 focusables in Create model dialog, got ${focusableCount}`,
      );
      const cycleSteps = focusableCount + 4;
      let escapedToWeight = false;
      for (let step = 1; step <= cycleSteps; step += 1) {
        await page.keyboard.press("Tab");
        const state = await inspectFocusAndBackground(
          page,
          dialogSelector,
          weightInputSelector,
        );
        if (state.activeIsBackgroundWeight) {
          escapedToWeight = true;
          failures.push(
            `Forward Tab step ${step} landed on background weight input: ${state.activeAriaLabel}`,
          );
          break;
        }
        if (!state.activeInsideDialog) {
          failures.push(
            `Forward Tab step ${step} escaped Create model dialog to <${state.activeTag}> id=${state.activeId} text=${JSON.stringify(state.activeText)} aria-label=${JSON.stringify(state.activeAriaLabel)}`,
          );
          break;
        }
      }
      if (!escapedToWeight) {
        for (let step = 1; step <= cycleSteps; step += 1) {
          await page.keyboard.press("Shift+Tab");
          const state = await inspectFocusAndBackground(
            page,
            dialogSelector,
            weightInputSelector,
          );
          if (state.activeIsBackgroundWeight || !state.activeInsideDialog) {
            failures.push(
              `Reverse Shift+Tab step ${step} escaped Create model dialog to <${state.activeTag}> id=${state.activeId} text=${JSON.stringify(state.activeText)} aria-label=${JSON.stringify(state.activeAriaLabel)}`,
            );
            break;
          }
        }
      }

      assert.equal(
        failures.length,
        0,
        `Scenario 2 failures:\n- ${failures.join("\n- ")}`,
      );

      // Verify <Select> inside Create model dialog remains keyboard-interactive.
      const strategySelect = dialog.locator("#new-model-strategy");
      await strategySelect.focus();
      await page.keyboard.press("Enter");
      const listbox = dialog.getByRole("listbox");
      await listbox.waitFor({ state: "visible" });
      await page.keyboard.press("Escape");
      await listbox.waitFor({ state: "hidden" });
      assert.equal(
        await dialog.isVisible(),
        true,
        "Escape on open Select must not close Create model dialog",
      );

      // Confirm all background weight inputs are untouched ('1') and no background writes occurred.
      const weightValues = await page
        .locator(allWeightInputsSelector)
        .evaluateAll((inputs) => inputs.map((el) => el.value));
      assert.ok(
        weightValues.length > 0 && weightValues.every((value) => value === "1"),
        `Expected all background weights to remain "1", got: ${weightValues.join(", ")}`,
      );
      const strayWrites = gateway.requests
        .slice(requestsAfterOpen)
        .filter(
          (req) =>
            req.method === "PATCH" ||
            (req.method === "PUT" &&
              req.path.startsWith("/admin/routing/weights/")),
        );
      assert.deepEqual(strayWrites, []);

      // Escape closes Create model dialog, clears background inert, and restores focus to Create model button.
      await page.keyboard.press("Escape");
      await dialog.waitFor({ state: "hidden" });
      const afterClose = await inspectFocusAndBackground(
        page,
        dialogSelector,
        weightInputSelector,
      );
      assert.equal(
        afterClose.backgroundInert,
        false,
        "Background inert must be cleared on close",
      );
      const focusRestored = await createModelButton.evaluate(
        (el) => document.activeElement === el,
      );
      assert.equal(
        focusRestored,
        true,
        "Focus must return to the Create model button when dialog closes",
      );
    } finally {
      await context.close();
    }
  });
});
