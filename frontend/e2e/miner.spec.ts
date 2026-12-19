import { test, expect, type Page } from "@playwright/test";
import axe from "axe-core";
import {
  project as projection,
  decodeTile,
  hit,
  HOME,
} from "../src/components/features/miner/geometry";
import { mockMiner, population, url } from "./miner-fixture";

test.use({
  actionTimeout: 12000,
  viewport: { width: 1440, height: 950 },
  launchOptions: {
    args: process.env.MINER_METAL
      ? ["--use-angle=metal", "--enable-gpu"]
      : process.env.MINER_CPU
        ? ["--disable-gpu", "--disable-webgl"]
        : process.env.MINER_SOFTWARE
          ? ["--enable-unsafe-swiftshader", "--use-angle=swiftshader"]
          : ["--enable-unsafe-swiftshader"],
  },
});
test.setTimeout(60000);
const dir = process.env.MINER_SCREENSHOTS;
const gallery = Number(process.env.MINER_TEST_GALLERY || 0);
async function capture(page: Page, file: string) {
  if (!dir) return;
  await page.screenshot({
    path: dir + "/" + file + ".png",
    fullPage: true,
    animations: "disabled",
  });
}
async function visit(page: Page, options?: Parameters<typeof mockMiner>[1]) {
  const calls = await mockMiner(page, options);
  page.on("pageerror", (error) => console.warn("Page error", error));
  if (dir)
    page.on("console", (message) => {
      if (["error", "warning"].includes(message.type()))
        console.log(message.text().slice(0, 400));
    });
  await page.goto(url, { waitUntil: "domcontentloaded" });
  return calls;
}
test.afterEach(async ({ page }, info) => {
  if (info.status !== "passed")
    await capture(page, "failure-" + info.title.split(" ")[0]);
});

test("Overview loads the project and shows individual records", async ({
  page,
}) => {
  await visit(page);
  const canvas = page.locator(".mn-map canvas");
  await expect(canvas).toHaveAttribute("data-ready", "true", {
    timeout: 12000,
  });
  await expect(canvas).toHaveAttribute("data-records", "12840");
  await expect(canvas).toHaveAttribute("data-density", "false");
  await expect(page.locator(".mn-map-label").first()).toBeVisible();
  await page.waitForTimeout(500);
  await capture(page, "map");
  await page.getByRole("button", { name: "Use light mode" }).click();
  await page.waitForTimeout(300);
  await capture(page, "light");
});

test("Browsers without WebGL can pan, identify a node and inspect its evidence", async ({
  page,
}) => {
  await page.addInitScript(() => {
    const proto = HTMLCanvasElement.prototype;
    proto.getContext = new Proxy(proto.getContext, {
      apply(target, receiver, args) {
        return String(args[0]).includes("webgl")
          ? null
          : Reflect.apply(target, receiver, args);
      },
    });
  });
  await page.emulateMedia({ reducedMotion: "reduce" });
  await visit(page, { total: 400 });
  const canvas = await ready(page, 400);
  await expect(canvas).toHaveAttribute("data-renderer", "canvas2d");
  const map = page.getByRole("region", { name: "Issue map" });
  await map.press("+");
  await expect(page.locator(".mn-map-caption")).toContainText("1.7×");
  await map.press("0");
  await expect(page.locator(".mn-map-caption")).toContainText("1.0×");
  await map.press("ArrowRight");
  await map.press("ArrowLeft");
  const box = (await canvas.boundingBox())!;
  const target = population(400)[1];
  const [x, y] = projection(HOME, box).pixel([target.x, target.y]);
  await page.getByRole("button", { name: "Show labels" }).click();
  await page.mouse.move(box.x + x, box.y + y);
  await expect(page.locator(".mn-point-tip")).toContainText("#2");
  await page.mouse.click(box.x + x, box.y + y);
  await expect(page.getByRole("dialog")).toHaveAccessibleName("Trace #2");
});

test("Activation presents an explicit project authorization", async ({
  page,
}) => {
  await visit(page, { active: false });
  await expect(page.getByText("Projected activity")).toBeVisible();
  const activate = page.getByRole("button", { name: "Activate Miner" });
  await expect(activate).toBeDisabled();
  await capture(page, "onboard");
  const explanation = page.getByText("How we estimated usage");
  await explanation.click();
  await expect(page.getByText("Likely reopens in sample")).toBeVisible();
  await expect(page.getByText(/Repeating the quietest/)).toContainText(
    "10,488–17,850",
  );
  await explanation.click();
  await expect(page.getByRole("button", { name: /Automatic/ })).toHaveAttribute(
    "aria-pressed",
    "true",
  );
  await page.getByRole("button", { name: /Custom/ }).click();
  await page.getByLabel("Task Completion threshold").fill("0.74");
  await page.getByLabel("Tool calls and results").uncheck();
  const explicitClose = page.getByRole("checkbox", {
    name: /Trust explicit session closure/,
  });
  await expect(explicitClose).not.toBeChecked();
  await explicitClose.check();
  await expect(
    page.getByLabel("Argument Correctness threshold"),
  ).toBeDisabled();
  await page.getByLabel("Events per billing period").fill("3500");
  await expect(
    page.getByRole("checkbox", {
      name: /I approve sharing.*3,500 Miner events/,
    }),
  ).toBeVisible();
  await page.getByRole("checkbox", { name: /I approve sharing/ }).check();
  await expect(activate).toBeEnabled();
  await page.getByRole("checkbox", { name: /No project cap/ }).check();
  await expect(activate).toBeDisabled();
  await expect(page.getByLabel("Events per billing period")).toBeDisabled();
  await page
    .getByRole("checkbox", { name: /I approve sharing.*uncapped/ })
    .check();
  const start = page.waitForRequest((req) =>
    req.url().endsWith("/v1/miner/start"),
  );
  await activate.click();
  const req = await start;
  expect(req.headers()["idempotency-key"]).toMatch(/^[a-f0-9]{32}$/);
  expect(req.postDataJSON()).toMatchObject({
    expected_version: 0,
    policy: {
      mode: "custom",
      cap: null,
      uncapped: true,
      thresholds: { task_completion: 0.74 },
      trust_session_close: true,
      share_tools: false,
    },
    estimate_id: "c".repeat(64),
    consent: { allow_egress: true, accept_overage: true },
  });
  await expect(page.locator(".mn-state")).toHaveText("Running");
  await page.getByRole("button", { name: "Pause", exact: true }).click();
  await expect(page.locator(".mn-state")).toHaveText("Paused");
  await page.getByRole("button", { name: "Resume", exact: true }).click();
  await expect(page.locator(".mn-state")).toHaveText("Running");
  await page.getByRole("button", { name: "Miner settings" }).click();
  await expect(page.getByLabel("Task Completion threshold")).toHaveValue(
    "0.74",
  );
  await page.getByRole("button", { name: "Stop Miner" }).click();
  await page
    .getByRole("dialog")
    .getByRole("button", { name: "Stop Miner" })
    .click();
  await expect(page.getByText(/Miner is stopped/)).toBeVisible();
});

test("Example volumes remain editable through recalculation and require fresh consent", async ({
  page,
}) => {
  const calls = await visit(page, { active: false, example: true });
  const traces = page.getByLabel("Example traces");
  const approval = page.getByRole("checkbox", { name: /I approve sharing/ });
  await approval.check();
  await traces.fill("");
  await expect(traces).toBeFocused();
  await expect(approval).toBeDisabled();
  await page.keyboard.type("21873");
  await expect(traces).toHaveValue("21873");
  await expect(page.getByText("21,873", { exact: true }).first()).toBeVisible();
  await expect(approval).not.toBeChecked();
  await traces.fill("1.5");
  await expect(page.getByText(/Enter whole example volumes/)).toBeVisible();
  await expect(approval).toBeDisabled();
  await traces.fill("22000");
  await expect(approval).toBeEnabled();
  expect(calls).not.toContain("POST /v1/miner/start");
});

async function ready(page: Page, total = 12840) {
  const canvas = page.locator(".mn-map canvas");
  await expect(canvas).toHaveAttribute("data-ready", "true", {
    timeout: 15000,
  });
  await expect(canvas).toHaveAttribute("data-records", String(total));
  return canvas;
}
async function checkAccessibility(page: Page) {
  await page.addScriptTag({ content: axe.source });
  const problems = await page.evaluate(async () => {
    const result = await (window as unknown as { axe: typeof axe }).axe.run(
      ".miner",
      { runOnly: ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa"] },
    );
    return result.violations.map((v) => [
      v.id,
      v.nodes.slice(0, 5).map((n) => [n.target, n.failureSummary]),
    ]);
  });
  expect(problems).toEqual([]);
}

test("Inspect a recurring issue, check the trace and submit a split", async ({
  page,
}) => {
  const calls = await visit(page);
  await ready(page);
  await page.locator(".mn-issue-row").first().click();
  const pane = page.locator(".mn-issue-detail");
  await expect(pane.getByText("Release recurrence")).toBeVisible();
  await expect(page.locator(".mn-map-caption")).toContainText("4.4×");
  await capture(page, "issue");
  await page.getByRole("button", { name: "Isolate", exact: true }).click();
  await ready(page, 210);
  await pane.getByRole("button", { name: /Representative/ }).click();
  const dialog = page.getByRole("dialog");
  await expect(dialog).toHaveAccessibleName("Trace #1");
  await expect(dialog.getByText("Decision checks")).toBeVisible();
  await expect(
    dialog.getByText("Did the agent satisfy the requested outcome?"),
  ).toBeVisible();
  await expect(dialog.getByText("92.0%", { exact: true })).toBeVisible();
  await expect(dialog.getByText(/Provider confidence 92.0%/)).toBeVisible();
  await expect(
    dialog.getByRole("link", { name: /Open trace waterfall/ }),
  ).toHaveAttribute("href", /traces\/.*1001$/);
  await capture(page, "evidence");
  await checkAccessibility(page);
  await dialog.getByText("Provenance").scrollIntoViewIfNeeded();
  await capture(page, "provenance");
  await dialog.getByRole("button", { name: "Close inspection" }).click();
  await pane.getByRole("button", { name: /Matched pass/ }).click();
  await expect(dialog.getByText("Passed").first()).toBeVisible();
  await page.keyboard.press("Escape");
  await pane.getByRole("button", { name: "Review issue" }).click();
  await pane.getByRole("combobox", { name: "Decision" }).selectOption("split");
  await pane.getByLabel("Reason").fill("Different operation path.");
  const save = pane.getByRole("button", { name: "Save review" });
  await expect(save).toBeDisabled();
  await pane.getByRole("checkbox").first().check();
  const review = page.waitForRequest((req) => req.url().endsWith("/reviews"));
  await save.click();
  expect((await review).postDataJSON()).toMatchObject({
    action: "split",
    targets: [1],
    expected_revision: 1,
  });
  await expect
    .poll(() => calls.filter((c) => c.startsWith("POST")))
    .toHaveLength(1);
});

test("Sessions connect adjacent turns without extra events and GPU picking follows the pointer", async ({
  page,
}) => {
  const calls = await visit(page);
  const canvas = await ready(page);
  await expect(canvas).toHaveAttribute("data-segments", "0");
  const toggle = page.getByRole("switch", { name: "Show session connections" });
  await toggle.click();
  await expect(canvas).toHaveAttribute("data-segments", "5000");
  await expect(page.locator(".mn-links-status")).toContainText(
    "dense paths hidden",
  );
  const box = (await canvas.boundingBox())!;
  expect(box.y + box.height).toBeLessThanOrEqual(page.viewportSize()!.height);
  const pixel = projection(HOME, box).pixel;
  const target = population(12840)[1];
  const [x, y] = pixel([target.x, target.y]);
  await page.getByRole("button", { name: "Show labels" }).click();
  await page.mouse.move(box.x + x, box.y + y);
  const tip = page.locator(".mn-point-tip");
  await expect(tip).toBeVisible();
  const id = (await tip.textContent())?.match(/#(\d+)/)?.[1];
  expect(id).toBeTruthy();
  await expect(page.locator(".mn-turns")).toBeVisible();
  await capture(page, "paths");
  await page.mouse.click(box.x + x, box.y + y);
  const drawer = page.getByRole("dialog");
  await expect(drawer).toHaveAccessibleName("Trace #" + id);
  await expect(drawer.getByText(/Turn \d/).first()).toBeVisible();
  const next = drawer.getByRole("button", { name: "Next" });
  const forward = await next.isEnabled();
  await (
    forward ? next : drawer.getByRole("button", { name: "Previous" })
  ).click();
  await expect(drawer).toHaveAccessibleName(
    "Trace #" + (Number(id) + (forward ? 1 : -1)),
  );
  await page.keyboard.press("Escape");
  await page.getByRole("button", { name: "Sessions", exact: true }).click();
  await ready(page, 3210);
  await expect(toggle).toHaveCount(0);
  await expect(page.getByText("Session map", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "Table", exact: true }).click();
  await page.getByRole("grid").press("Enter");
  await expect(drawer).toHaveAccessibleName("Session #1");
  await expect(drawer.getByRole("link", { name: /Turn 2/ })).toBeVisible();
  expect(calls.filter((c) => !c.startsWith("GET"))).toEqual([]);
});

test("Step through a conversation without enabling all paths, then clear isolation", async ({
  page,
}) => {
  const calls = await visit(page);
  await ready(page);
  await page.locator(".mn-issue-row").first().click();
  await page
    .locator(".mn-issue-detail")
    .getByRole("button", { name: /Representative/ })
    .click();
  const drawer = page.getByRole("dialog");
  await drawer.getByRole("button", { name: "Show adjacent turns" }).click();
  await drawer.getByRole("button", { name: "Next" }).click();
  await expect(drawer).toHaveAccessibleName("Trace #2");
  await expect(drawer.getByText("Turn 2", { exact: true })).toBeVisible();
  await drawer.getByRole("button", { name: "Next" }).click();
  await expect(drawer).toHaveAccessibleName("Trace #3");
  await page.keyboard.press("Escape");
  await expect(
    page.getByRole("switch", { name: "Show session connections" }),
  ).not.toBeChecked();
  await page.getByRole("button", { name: "Isolate", exact: true }).click();
  await ready(page, 210);
  await page.getByRole("button", { name: "All issues", exact: true }).click();
  await ready(page);
  expect(calls.filter((c) => !c.startsWith("GET"))).toEqual([]);
});

async function drawArea(page: Page) {
  const map = page.locator(".mn-map");
  const box = (await map.boundingBox())!;
  await page.getByRole("button", { name: "Lasso selection" }).click();
  await page.mouse.move(box.x + 130, box.y + 90);
  await page.mouse.down();
  for (const [x, y] of [
    [270, 90],
    [270, 200],
    [130, 200],
    [130, 90],
  ])
    await page.mouse.move(box.x + x, box.y + y, { steps: 2 });
  await page.mouse.up();
}

test("Live area follows the chosen outline after a new trace invalidates the snapshot", async ({
  page,
}) => {
  await page.emulateMedia({ reducedMotion: "reduce" });
  const calls = await visit(page, { moving: true });
  await ready(page);
  await drawArea(page);
  const follow = page.getByRole("button", { name: "Follow this area live" });
  await expect(follow).toBeVisible();
  await expect(page.locator(".mn-breadcrumbs")).toContainText(
    "The map changed",
  );
  const req = page.waitForRequest(
    (r) =>
      r.method() === "POST" &&
      new URL(r.url()).pathname.endsWith("/selections") &&
      r.postDataJSON()?.follow_updates,
  );
  await follow.click();
  const request = await req;
  expect(new URL(request.url()).searchParams.has("snapshot")).toBe(false);
  expect(request.postDataJSON()).toMatchObject({
    layout: 1,
    follow_updates: true,
  });
  expect(request.postDataJSON()).not.toHaveProperty("snapshot");
  const clear = page.getByRole("button", { name: /Live area/ });
  await expect(clear).toBeVisible();
  const canvas = page.locator(".mn-map canvas");
  await expect(canvas).toHaveAttribute("data-ready", "true");
  await expect(canvas).not.toHaveAttribute("data-records", "12840");
  const n = Number(await canvas.getAttribute("data-records"));
  expect(n).toBeGreaterThan(50);
  await expect(page.locator(".mn-ribbon")).toContainText(
    n.toLocaleString("en-US"),
  );
  await expect(page.locator(".mn-map-caption")).not.toContainText("1.0×");
  await expect(page.locator(".mn-outline polygon")).toBeVisible();
  await capture(page, "live-area");
  await clear.click();
  await ready(page);
  await expect(page.locator(".mn-map-caption")).toContainText("1.0×");
  await expect(page.locator(".mn-outline")).toHaveCount(0);
  expect(calls.filter((c) => c === "POST /v1/miner/selections")).toHaveLength(
    2,
  );
});

test("Keyboard exploration, filtering and exact lasso totals", async ({
  page,
}) => {
  await visit(page);
  await ready(page);
  await drawArea(page);
  await expect(page.locator(".mn-breadcrumbs")).toContainText("selected");
  const count = Number(
    (await page.locator(".mn-breadcrumbs strong").innerText())
      .split(" ")[0]
      .replaceAll(",", ""),
  );
  expect(count).toBeGreaterThan(50);
  await page.getByRole("button", { name: "Isolate selection" }).click();
  await ready(page, count);
  await page.getByRole("button", { name: "Reset view" }).click();
  await ready(page);
  await page.getByRole("button", { name: "Filters" }).click();
  await page.getByRole("checkbox", { name: "Task Completion" }).check();
  await page.getByRole("checkbox", { name: "Argument Correctness" }).check();
  await page.getByRole("button", { name: "Done" }).click();
  const matches = population(12840).filter((p) => (p.mask & 6) === 6);
  await ready(page, matches.length);
  await page.getByRole("button", { name: "Table", exact: true }).click();
  const grid = page.getByRole("grid");
  await expect(grid).toHaveAttribute(
    "aria-rowcount",
    String(matches.length + 1),
  );
  await grid.press("ArrowDown");
  await grid.press("Enter");
  await expect(page.getByRole("dialog")).toHaveAccessibleName(
    "Trace #" + matches[1].id,
  );
  await page.keyboard.press("Escape");
  await page.getByRole("button", { name: "Reset view" }).click();
  await expect(grid).toHaveAttribute("aria-rowcount", "12841");
  await grid.press("End");
  await expect(page.locator(".mn-table-footer")).toContainText("200");
  await capture(page, "table");
  await checkAccessibility(page);
});

test("Compare synchronized release maps, replay time and recover without WebGL", async ({
  page,
}) => {
  await page.emulateMedia({ reducedMotion: "reduce" });
  await visit(page);
  await ready(page);
  await page.getByRole("button", { name: "Compare", exact: true }).click();
  await expect(page.locator(".mn-map canvas[data-ready=true]")).toHaveCount(2);
  await expect(page.locator(".mn-comparison").first()).toContainText(
    "2,568 eligible",
  );
  await capture(page, "compare");
  await page.getByRole("button", { name: "Zoom in" }).first().click();
  await expect(page.locator(".mn-map-caption")).toHaveText([/1.7×/, /1.7×/]);
  await page.getByRole("button", { name: "Map", exact: true }).click();
  await page.getByRole("button", { name: "Play timeline" }).click();
  await expect(
    page.getByRole("button", { name: "Pause playback" }),
  ).toBeVisible();
  await page.getByRole("button", { name: "Pause playback" }).click();
  await page.getByRole("button", { name: "Reset time" }).click();
  const canvas = await ready(page);
  await canvas.evaluate((c) => c.dispatchEvent(new Event("webglcontextlost")));
  await page.getByRole("button", { name: "Open table" }).click();
  await expect(page.getByRole("grid")).toBeVisible();
});

test("Limited usage, explicit billing breakdown and no history without approval", async ({
  page,
}) => {
  const calls = await visit(page, { limited: true });
  await expect(page.getByText(/Project cap reached/)).toBeVisible();
  await page.getByRole("button", { name: "Miner usage" }).click();
  await expect(
    page.getByText(/Each completed scan counts as one event/),
  ).toBeVisible();
  const subtotal = page.locator(".miner-subtotal");
  await expect(subtotal).toContainText("25,000 events");
  await subtotal.locator("summary").click();
  await expect(
    subtotal.getByText("Decision trace evaluations", { exact: true }),
  ).toBeVisible();
  await expect(subtotal.getByText("1,000")).toBeVisible();
  await capture(page, "usage");
  await page.getByRole("button", { name: "Estimate a history scan" }).click();
  await expect(
    page.getByText(/Resume Miner before authorizing history/),
  ).toBeVisible();
  expect(calls).not.toContain("POST /v1/miner/backfills");
  await page.getByRole("button", { name: "Change cap" }).last().click();
  await expect(page.getByLabel("Events per billing period")).toBeVisible();
});

test("Hobby blocks Miner and prevents requests for project data", async ({
  page,
}) => {
  const calls = await visit(page, { hobby: true });
  await expect(page.getByText("Unlock Miner")).toBeVisible();
  await expect(page.getByRole("link", { name: "View plans" })).toHaveAttribute(
    "href",
    /settings\/plans$/,
  );
  expect(calls.every((c) => c === "GET /v1/miner")).toBeTruthy();
  await expect(page.locator("canvas")).toHaveCount(0);
});

test("Accessibility in both themes, no flags and narrow layouts", async ({
  page,
}) => {
  await visit(page, { passing: true, total: 400 });
  await ready(page, 400);
  await expect(page.getByText("No flags in this view")).toBeVisible();
  await checkAccessibility(page);
  await page.getByRole("button", { name: "Use light mode" }).click();
  await checkAccessibility(page);
  for (const [width, height] of [
    [1194, 834],
    [820, 980],
    [390, 844],
  ]) {
    await page.setViewportSize({ width, height });
    const el = page.getByRole("main");
    await expect
      .poll(() => el.evaluate((n) => n.scrollWidth - n.clientWidth))
      .toBeLessThan(2);
    await capture(page, "narrow-" + width);
  }
});

test("Population beyond the point budget starts in aggregate mode and drills into detail", async ({
  page,
}) => {
  await page.emulateMedia({ reducedMotion: "reduce" });
  await visit(page, { total: 120000 });
  const canvas = await ready(page, 0);
  await expect(canvas).toHaveAttribute("data-density", "true");
  await expect(page.locator(".mn-map-caption")).toContainText("Density bins");
  await page.getByRole("switch", { name: "Show session connections" }).click();
  await expect(page.locator(".mn-links-status")).toContainText("Zoom in");
  await capture(page, "density");
  await page
    .getByRole("button", { name: /^Task Completion .*primary flags/ })
    .click();
  await expect(canvas).toHaveAttribute("data-density", "false");
  await expect(canvas).toHaveAttribute("data-records", /^[1-9]\d+$/);
  await expect(
    page.getByRole("button", { name: /Inventory rejected.*affected/ }),
  ).toBeVisible();
  await capture(page, "detail");
  await page.getByRole("button", { name: "Fit population" }).click();
  await expect(canvas).toHaveAttribute("data-density", "true");
});

async function trackDraws(page: Page, density: boolean) {
  // Count actual GPU point-buffer draws or Canvas 2D composites of the full
  // rendered population. Animation-frame callbacks alone include dropped frames.
  await page.addInitScript((bins) => {
    const painted = (
      canvas: HTMLCanvasElement | OffscreenCanvas,
      count: number,
    ) =>
      canvas instanceof HTMLCanvasElement &&
      (bins ? canvas.dataset.density === "true" && count > 0 : count === 50000);
    const cpu = CanvasRenderingContext2D.prototype;
    const paint = cpu.drawImage;
    cpu.drawImage = function (
      this: CanvasRenderingContext2D,
      ...args: Parameters<typeof paint>
    ) {
      Reflect.apply(paint, this, args);
      const image = args[0];
      if (
        image instanceof HTMLCanvasElement &&
        painted(this.canvas, bins ? 1 : Number(this.canvas.dataset.records)) &&
        this.canvas.dataset.renderer === "canvas2d"
      )
        performance.mark("population-draw");
    } as typeof paint;
    const gl = WebGL2RenderingContext.prototype;
    const draw = gl.drawArraysInstanced;
    const indexed = gl.drawElementsInstanced;
    gl.drawArraysInstanced = function (mode, first, count, instances) {
      draw.call(this, mode, first, count, instances);
      if (painted(this.canvas, instances)) performance.mark("population-draw");
    };
    gl.drawElementsInstanced = function (mode, count, type, offset, instances) {
      indexed.call(this, mode, count, type, offset, instances);
      if (painted(this.canvas, instances)) performance.mark("population-draw");
    };
  }, density);
}

test("Render fifty thousand individual records and measure redraws", async ({
  page,
}, info) => {
  await trackDraws(page, false);
  await visit(page, { total: 50000, localApi: gallery === 50000 });
  const canvas = await ready(page, 50000);
  await page.waitForFunction(
    () => performance.getEntriesByName("population-draw").length > 0,
  );
  const first = await page.evaluate(
    () => performance.getEntriesByName("population-draw")[0].startTime,
  );
  await capture(page, "fifty");
  const renderer = await canvas.evaluate((c) => {
    if ((c as HTMLCanvasElement).dataset.renderer === "canvas2d")
      return "Canvas 2D";
    const gl = (c as HTMLCanvasElement).getContext("webgl2")!;
    const ext = gl.getExtension("WEBGL_debug_renderer_info");
    return ext
      ? String(gl.getParameter(ext.UNMASKED_RENDERER_WEBGL))
      : "unknown";
  });
  if (process.env.MINER_METAL)
    await expect(canvas).toHaveAttribute("data-renderer", "webgl2");
  if (process.env.MINER_SOFTWARE || process.env.MINER_CPU)
    await expect(canvas).toHaveAttribute("data-renderer", "canvas2d");
  const profile = process.env.MINER_PROFILE
    ? await page.context().newCDPSession(page)
    : null;
  await profile?.send("Profiler.enable");
  await profile?.send("Profiler.start");
  const drawRates = [];
  for (const connected of [false, true]) {
    if (connected) {
      await page
        .getByRole("switch", { name: "Show session connections" })
        .click();
      await expect(canvas).toHaveAttribute("data-segments", "5000");
      await capture(page, "fifty-links");
    }
    const result = await page.locator(".mn-map").evaluate(async (el) => {
      const frame = () =>
        new Promise<number>((resolve) => requestAnimationFrame(resolve));
      const start = await frame();
      let n = 0;
      while (performance.now() - start < 1800) {
        el.dispatchEvent(
          new KeyboardEvent("keydown", {
            key: Math.floor(n++ / 4) % 2 ? "ArrowLeft" : "ArrowRight",
            bubbles: true,
          }),
        );
        await frame();
      }
      const end = performance.now();
      const times = performance
        .getEntriesByName("population-draw")
        .filter((e) => e.startTime >= start);
      return {
        frames: n,
        draws: times.length,
        ms: Math.round(end - start),
        fps: Math.round((times.length * 1000) / (end - start)),
      };
    });
    expect(result.draws).toBeGreaterThan(0);
    drawRates.push({ connected, ...result });
  }
  if (profile) {
    const { profile: result } = await profile.send("Profiler.stop");
    console.log(
      "CPU profile",
      result.nodes
        .sort((a, b) => (b.hitCount ?? 0) - (a.hitCount ?? 0))
        .slice(0, 15)
        .map(({ callFrame: f, hitCount: n }) => [
          f.functionName,
          f.url.split("/").at(-1)?.slice(-48),
          n,
        ]),
    );
  }
  const report = { renderer, firstDrawMs: Math.round(first), drawRates };
  await info.attach("Synthetic map timing", {
    body: JSON.stringify(report),
    contentType: "application/json",
  });
  if (dir) console.log("Miner synthetic timing", JSON.stringify(report));
});

test("Project switches clear issue selection, generation and permissions", async ({
  page,
}) => {
  await visit(page);
  await ready(page);
  await page.locator(".mn-issue-row").first().click();
  await expect(page.locator(".mn-issue-detail")).toBeVisible();
  await page
    .locator("aside")
    .getByRole("button", { name: "travel-assistant" })
    .click();
  await page.getByText("inventory-agent", { exact: true }).click();
  await expect(page.locator(".mn-project")).toHaveText("inventory-agent");
  await expect(page.getByText(/An organization admin or owner/)).toBeVisible();
  await expect(page.locator(".mn-issue-detail")).toHaveCount(0);
  await expect(page.locator(".mn-map")).toHaveCount(0);
  await expect(
    page.getByRole("button", { name: "Activate Miner" }),
  ).toHaveCount(0);
  await expect(page.getByText(/Inventory rejected/)).toHaveCount(0);
  await page.goBack();
  await ready(page);
  await expect(page.locator(".mn-issue-detail")).toHaveCount(0);
});

test("Revoking an active project clears cached points, receipts and header controls", async ({
  page,
}) => {
  await visit(page);
  await ready(page);
  await expect(page.locator(".mn-meter")).toContainText("14,518");
  const blocked = async (route: import("@playwright/test").Route) => {
    await route.fulfill({
      status: 403,
      json: { detail: "Subscription changed." },
      headers: { "Access-Control-Allow-Origin": "*" },
    });
  };
  await page.route("**/v1/miner", blocked);
  await page.route("**/v1/miner/session-links?*", blocked);
  await page.getByRole("switch", { name: "Show session connections" }).click();
  await expect(page.getByText("Unlock Miner")).toBeVisible();
  await expect(
    page.locator(".mn-meter, .mn-map, .mn-issue-row, .mn-state"),
  ).toHaveCount(0);
  await expect(
    page.getByRole("button", { name: "Miner settings" }),
  ).toHaveCount(0);
  await expect(page.getByText(/Inventory rejected/)).toHaveCount(0);
});

test("History requires renewed consent when volume or reanalysis changes", async ({
  page,
}) => {
  const calls = await visit(page);
  await page.getByRole("button", { name: "Miner usage" }).click();
  await page.getByRole("button", { name: "Estimate a history scan" }).click();
  const confirm = page.getByRole("checkbox", { name: /Approve up to/ });
  await confirm.check();
  const start = page.getByRole("button", { name: "Start history scan" });
  await expect(start).toBeEnabled();
  await page.getByRole("checkbox", { name: /Fresh analysis/ }).check();
  await expect(start).toBeDisabled();
  await page.getByLabel("Event limit").fill("120");
  await expect(page.getByText(/Estimated 120 events/)).toBeVisible();
  await confirm.check();
  expect(calls).not.toContain("POST /v1/miner/backfills");
  const req = page.waitForRequest(
    (r) => r.method() === "POST" && r.url().endsWith("/backfills"),
  );
  await start.click();
  expect((await req).postDataJSON()).toMatchObject({
    origin: "backfill",
    fresh: true,
    kind: "trace",
    accepted: true,
    estimate_id: "c".repeat(64),
    event_limit: 120,
  });
  await expect(page.getByText(/backfill · trace · queued/)).toBeVisible();
  await page.getByRole("button", { name: "Cancel", exact: true }).click();
  await expect(page.getByText(/backfill · trace · cancelled/)).toBeVisible();
});

test("Concurrent publication recovers one coherent map and inbox", async ({
  page,
}) => {
  const calls = await visit(page, { busy: true });
  await expect(page.locator(".mn-map canvas")).toHaveAttribute(
    "data-records",
    "12840",
    { timeout: 15000 },
  );
  await expect(page.locator(".mn-issue-row").first()).toBeVisible();
  await expect(
    page.getByText("This view changed.", { exact: false }),
  ).toHaveCount(0);
  expect(calls.filter((c) => c === "POST /v1/miner/viewport")).toHaveLength(1);
});

test("Timeline exposes model boundaries and filters to one scoring policy", async ({
  page,
}) => {
  await visit(page);
  const map = await ready(page);
  const marker = page.getByRole("button", { name: /Scoring changed/ }).first();
  await marker.focus();
  await expect(page.locator(".mn-time-tip")).toContainText("Policy 2");
  await capture(page, "timeline");
  await page.getByRole("button", { name: "Filters" }).click();
  const version = page.getByRole("combobox", { name: "Scoring version" });
  await version.selectOption("0");
  await expect(page.locator(".mn-filters")).toContainText(
    "decision-2-20261215",
  );
  await expect(map).not.toHaveAttribute("data-records", "12840");
  await capture(page, "versions");
  await checkAccessibility(page);
  await page.keyboard.press("Escape");
  await page
    .locator(".mn-breadcrumbs")
    .getByRole("button", { name: /Policy 2/ })
    .click();
  await ready(page);
});

if (process.env.MINER_TEST_API === "1") {
  test("Cross-stack worker results, session billing, activation and isolation", async ({
    page,
  }) => {
    const failed: string[] = [];
    page.on("response", (res) => {
      if (res.url().includes("/v1/miner") && res.status() >= 400)
        failed.push(res.status() + " " + new URL(res.url()).pathname);
    });
    const follow = process.env.MINER_TEST_FOLLOW === "1";
    if (follow) test.setTimeout(165000);
    await visit(page, { localApi: true });
    await ready(page, 20);
    const usage = page.getByRole("button", { name: "Miner usage" });
    await expect(usage).toContainText("22");
    const row = page.locator(".mn-issue-row").first();
    await expect(row).toContainText("Inventory rejected");
    await capture(page, "local-fixture");
    const secondary = page
      .locator(".mn-issue-row")
      .filter({ hasText: "Answer Relevancy" })
      .first();
    await secondary.hover();
    await expect(page.locator(".mn-map canvas")).toHaveAttribute(
      "data-highlighted",
      "2",
    );
    await row.click();
    const pane = page.locator(".mn-issue-detail");
    await expect(
      pane.getByRole("button", { name: /Matched pass/ }).first(),
    ).toBeVisible();
    await pane.getByRole("button", { name: /Representative/ }).click();
    const dialog = page.getByRole("dialog");
    await expect(dialog.getByText("Decision checks")).toBeVisible();
    await expect(dialog.getByText(/Provider confidence/).first()).toBeVisible();
    await expect(
      dialog.getByRole("link", { name: /Open trace waterfall/ }),
    ).toHaveAttribute("href", /traces\/[a-f0-9-]{36}$/);
    await capture(page, "local-failure");
    await page.keyboard.press("Escape");
    await page.getByRole("button", { name: "Sessions", exact: true }).click();
    await ready(page, 2);
    await page.getByRole("button", { name: "Table", exact: true }).click();
    await page.getByRole("grid").press("Enter");
    await expect(
      dialog.getByRole("link", { name: "Turn 10", exact: true }),
    ).toBeVisible();
    await page.keyboard.press("Escape");
    await usage.click();
    await expect(page.locator(".miner-subtotal")).toContainText("22 events");
    await page
      .locator("aside")
      .getByRole("button", { name: "travel-assistant" })
      .click();
    await page.getByText("inventory-agent", { exact: true }).click();
    await expect(page.locator(".mn-project")).toHaveText("inventory-agent");
    const activate = page.getByRole("button", { name: "Activate Miner" });
    await expect(activate.or(page.locator(".mn-state"))).toBeVisible();
    if (await activate.isVisible()) {
      await expect(page.getByText("Example volume")).toBeVisible();
      await page.getByLabel("Events per billing period").fill("3500");
      await expect(
        page.getByRole("checkbox", {
          name: /I approve sharing.*3,500 Miner events/,
        }),
      ).toBeVisible();
      await page.getByRole("checkbox", { name: /I approve sharing/ }).check();
      await activate.click();
    }
    await expect(page.locator(".mn-state")).toHaveText("Running");
    await expect(usage).toContainText("3,500");
    await expect(page.locator(".mn-issue-row")).toHaveCount(0);
    await page.getByRole("button", { name: "Pause", exact: true }).click();
    await expect(page.locator(".mn-state")).toHaveText("Paused");
    await page.getByRole("button", { name: "Resume", exact: true }).click();
    await expect(page.locator(".mn-state")).toHaveText("Running");
    if (follow) {
      // This idle screen must pick up real changes without a route refresh.
      await expect(page.locator(".mn-map canvas")).toHaveAttribute(
        "data-records",
        "1",
        { timeout: 30000 },
      );
      await expect(page.locator(".mn-issue-row").first()).toBeVisible({
        timeout: 100000,
      });
      await capture(page, "resumed-scan");
      await usage.click();
      await expect(page.locator(".miner-subtotal")).toContainText(/1 event/, {
        timeout: 65000,
      });
    }
    await page.goto(url, { waitUntil: "domcontentloaded" });
    await ready(page, 20);
    await expect(usage).toContainText("22");
    expect(failed).toEqual([]);
  });
}

test("Inbox filters preserve the trace population and distinguish silence from a pass", async ({
  page,
}) => {
  await visit(page, { total: 3200 });
  await ready(page, 3200);
  const lane = page.getByRole("combobox", { name: "Issue inbox filter" });
  await lane.selectOption("severe");
  await expect(page.locator(".mn-issue-row")).toHaveCount(1);
  await lane.selectOption("singletons");
  await expect(page.getByText("No matching issues")).toBeVisible();
  await expect(page.getByText("No flags in this view")).toHaveCount(0);
  await page.getByRole("button", { name: "Show all issues" }).click();
  await expect(page.locator(".mn-issue-row").nth(1)).toBeVisible();
  await ready(page, 3200);
});

test("Worker availability and shared contract limits are explicit", async ({
  page,
}) => {
  await visit(page, { active: false, rate: 720, dispatch: "egress_disabled" });
  await expect(page.getByText(/Provider requests are disabled/)).toBeVisible();
  await page.getByRole("button", { name: /Custom/ }).click();
  const rpm = page.getByLabel("Requests per minute");
  await expect(rpm).toHaveValue("720");
  await expect(rpm).toHaveAttribute("max", "720");
  await expect(page.getByText(/Projects share up to 720/)).toContainText(
    "1,000,000 input tokens",
  );
  await rpm.fill("721");
  await expect(
    page.getByRole("button", { name: "Activate Miner" }),
  ).toBeDisabled();
  await rpm.fill("425");
  await expect(page.getByText("Projected activity")).toBeVisible();
});

test("Follow evidence to the selected span and identify missing references", async ({
  page,
}) => {
  const calls = await visit(page);
  await ready(page);
  await page.locator(".mn-issue-row").first().click();
  await page
    .locator(".mn-issue-detail")
    .getByRole("button", { name: /Representative/ })
    .click();
  const dialog = page.getByRole("dialog");
  await expect(dialog.locator(".mn-diagnostic")).toContainText(
    "followed by a success claim",
  );
  await dialog.getByRole("button", { name: "Checks 1" }).click();
  await expect(
    dialog.getByRole("heading", { name: "Decision checks" }),
  ).toBeFocused();
  await dialog.getByRole("button", { name: "Versions" }).click();
  await expect(
    dialog.getByRole("heading", { name: "Provenance" }),
  ).toBeFocused();
  await dialog.getByRole("button", { name: "Sources 2" }).click();
  await expect(
    dialog.getByRole("heading", { name: "Evidence", exact: true }),
  ).toBeFocused();
  const link = dialog.locator("a.mn-ref").first();
  await expect(link).toHaveAttribute("href", /traces\/.*1001\?span=.*201$/);
  await link.click();
  await expect(
    page.getByRole("button", { name: /reserve_hotel TOOL/ }),
  ).toHaveAttribute("aria-pressed", "true");
  const details = page.getByRole("region", { name: "Selected span details" });
  await expect(
    details.getByRole("heading", { name: "reserve_hotel" }),
  ).toBeVisible();
  await expect(details).toContainText("inventory_rejected");
  await capture(page, "waterfall");
  const other = new URL(page.url());
  other.searchParams.set("span", "00000000-0000-4000-a000-000000009988");
  await page.goto(other.toString());
  await expect(
    page.getByText("The referenced span is unavailable in this trace."),
  ).toBeVisible();
  await expect(
    details.getByRole("heading", { name: "hotel_booking" }),
  ).toBeVisible();
  expect(calls.filter((c) => c.startsWith("POST"))).toEqual([]);
});

if (gallery) {
  test("Stored population links real worker evidence, controls and release cohorts", async ({
    page,
  }) => {
    const failed: string[] = [];
    page.on("response", (res) => {
      if (res.url().includes("/v1/miner") && res.status() >= 400)
        failed.push(res.status() + " " + new URL(res.url()).pathname);
    });
    await page.emulateMedia({ reducedMotion: "reduce" });
    const firstTile = page.waitForResponse((r) =>
      new URL(r.url()).pathname.endsWith("/miner/map/0/0/0"),
    );
    const calls = await visit(page, { localApi: true });
    const canvas = await ready(page, gallery > 50000 ? 0 : gallery);
    const response = await firstTile;
    await expect(canvas).toHaveAttribute(
      "data-density",
      String(gallery > 50000),
    );
    await expect(
      page.getByRole("button", { name: /Task Completion .*primary flags/ }),
    ).toBeVisible();
    await capture(page, "journeys");
    await checkAccessibility(page);
    await page.getByRole("button", { name: /Assessment coverage/ }).click();
    const coverage = page.getByRole("dialog", { name: "Assessment coverage" });
    await expect(
      coverage.getByText("Insufficient visible evidence"),
    ).toBeVisible();
    await expect(
      coverage.getByRole("row", { name: /Faithfulness/ }),
    ).toBeVisible();
    await capture(page, "journeys-coverage");
    await page.keyboard.press("Escape");
    if (gallery <= 50000) {
      const toggle = page.getByRole("switch", {
        name: "Show session connections",
      });
      await toggle.click();
      await expect(canvas).toHaveAttribute("data-segments", /[1-9]\d*/);
      const count = Number(await canvas.getAttribute("data-segments"));
      expect(count).toBeLessThanOrEqual(Math.min(5000, (gallery * 4) / 5));
      await expect(page.locator(".mn-links-status")).toContainText(
        "links shown",
      );
      await capture(page, "journeys-links");
      const tile = decodeTile(
        new Uint8Array(await response.body()).buffer,
        new URL(response.url()).searchParams.get("snapshot")!,
        "0/0/0",
      );
      const index = tile.flags.findIndex(
        (_, i) => hit(tile, i).metric === "tool_correctness",
      );
      expect(index).toBeGreaterThanOrEqual(0);
      const point = hit(tile, index);
      const box = (await canvas.boundingBox())!;
      const [x, y] = projection(HOME, box).pixel([point.x, point.y]);
      const labels = page.getByRole("button", { name: "Show labels" });
      await labels.click();
      await page.mouse.move(box.x + x, box.y + y);
      await expect(page.locator(".mn-turns g")).toHaveCount(4);
      await expect(page.locator(".mn-links-status")).toContainText(
        "4 highlighted",
      );
      await capture(page, "journeys-path");
      await labels.click();
      await toggle.click();
      await expect(canvas).toHaveAttribute("data-segments", "0");
    }
    await page.getByRole("button", { name: "Use light mode" }).click();
    await capture(page, "journeys-light");
    await page.getByRole("button", { name: "Use dark mode" }).click();
    const rows = page.locator(".mn-issue-row");
    const filter = page.getByRole("combobox", { name: "Issue inbox filter" });
    await filter.selectOption("singletons");
    await expect(rows.filter({ hasText: "Access denied" })).toHaveCount(1);
    await filter.selectOption("active");
    await rows.filter({ hasText: "Inventory rejected" }).first().click();
    const detail = page.locator(".mn-issue-detail");
    await expect(detail.getByText("Release recurrence")).toBeVisible();
    await expect(detail.getByText(/3\.4\.0/).first()).toBeVisible();
    await expect(detail.getByText(/3\.3\.2/).first()).toBeVisible();
    await capture(page, "journeys-issue");
    await detail
      .getByText("Release recurrence")
      .evaluate((node) => node.scrollIntoView({ block: "start" }));
    await expect(detail.locator(".mn-release")).toHaveCount(2);
    await capture(page, "journeys-recurrence");
    await detail.getByRole("button", { name: /Representative/ }).click();
    const drawer = page.getByRole("dialog");
    await expect(drawer.getByText("Decision checks")).toBeVisible();
    const failedCheck = drawer
      .locator("details[open]")
      .filter({ hasText: "Task Completion" });
    await expect(failedCheck.getByText("Flagged")).toBeVisible();
    await expect(
      failedCheck.getByText(/Provider confidence/).first(),
    ).toBeVisible();
    await expect(
      drawer.getByRole("link", { name: /Open trace waterfall/ }),
    ).toHaveAttribute("href", /traces\/[a-f0-9-]{36}$/);
    await capture(page, "journeys-drawer");
    await checkAccessibility(page);
    await page.keyboard.press("Escape");
    await detail
      .getByRole("button", { name: /Matched pass/ })
      .first()
      .click();
    await expect(drawer.getByText("Passed").first()).toBeVisible();
    await page.keyboard.press("Escape");
    await page.getByRole("button", { name: "Compare", exact: true }).click();
    await expect(page.locator(".mn-map canvas[data-ready=true]")).toHaveCount(
      2,
    );
    await expect(page.locator(".mn-comparison")).toHaveCount(2);
    await expect(page.locator(".mn-comparison").first()).toContainText(
      "eligible",
    );
    // A ready renderer can still be waiting for the initial point buffers.
    if (gallery <= 50000)
      await expect
        .poll(() =>
          page
            .locator(".mn-comparison canvas")
            .evaluateAll((items) =>
              items
                .map((el) => Number(el.getAttribute("data-records")))
                .reduce((a, b) => a + b, 0),
            ),
        )
        .toBe(gallery);
    await expect(page.getByText("Loading points…")).toHaveCount(0);
    await capture(page, "journeys-compare");
    await page.getByRole("button", { name: "Map", exact: true }).click();
    await page.getByRole("button", { name: "Sessions", exact: true }).click();
    await ready(page, gallery / 5 > 50000 ? 0 : gallery / 5);
    await expect(page.locator(".mn-issue-row").first()).toContainText(
      "Conversation Completeness",
    );
    await expect(
      page.locator(".mn-issue-row").filter({ hasText: "production" }).first(),
    ).toBeVisible();
    if (gallery === 50000)
      await expect(
        page.locator(".mn-issue-row").filter({ hasText: "preview" }).first(),
      ).toBeVisible();
    await capture(page, "journeys-sessions");
    await page.getByRole("button", { name: "Table", exact: true }).click();
    await page.getByRole("grid").press("Enter");
    await expect(
      drawer.getByRole("link", { name: "Turn 5", exact: true }),
    ).toBeVisible();
    await page.keyboard.press("Escape");
    await page.getByRole("button", { name: "Miner usage" }).click();
    await expect(page.locator(".miner-subtotal")).toContainText("events");
    await expect(
      page.getByText(/Adjust the full-period example below/),
    ).toHaveCount(0);
    await capture(page, "journeys-usage");
    expect(failed).toEqual([]);
    expect(
      calls.filter((c) => !c.startsWith("GET") && !c.endsWith("/viewport")),
    ).toEqual([]);
  });
}

test("Review a bounded sample of passed traces and external conflicts without dispatch", async ({
  page,
}) => {
  const calls = await visit(page);
  await ready(page);
  await page.getByRole("button", { name: "Table", exact: true }).click();
  const review = page.getByRole("combobox", { name: "Review sample" });
  await review.selectOption("passed");
  const grid = page.getByRole("grid");
  await expect(grid).toHaveAttribute("aria-rowcount", "26");
  const summary = page.locator(".mn-audit span");
  await expect(summary).toContainText("25 of");
  const sample = await summary.getAttribute("title");
  await page.getByRole("button", { name: "Resample" }).click();
  await expect(summary).toHaveAttribute("title", /seed /);
  await expect(summary).not.toHaveAttribute("title", sample!);
  await review.selectOption("outcome");
  await expect(page.locator(".mn-audit")).toContainText("miner.outcome");
  await expect(grid).toHaveAttribute("aria-rowcount", "26");
  await grid.press("ArrowDown");
  await capture(page, "audit");
  await checkAccessibility(page);
  await grid.press("Enter");
  await expect(page.getByRole("dialog")).toHaveAccessibleName(/Trace #/);
  await page.keyboard.press("Escape");
  await review.selectOption("diagnostics");
  await expect(page.getByText(/No matches in this view/)).toBeVisible();
  await review.selectOption("");
  await expect(grid).toHaveAttribute("aria-rowcount", "12841");
  expect(calls.filter((c) => !c.startsWith("GET"))).toEqual([]);
});

test("Changed terms require explicit review before a separate resume", async ({
  page,
}) => {
  const calls = await visit(page, { outdated: true });
  const resume = page.getByRole("button", { name: "Resume", exact: true });
  await expect(resume).toBeDisabled();
  await expect(page.getByText(/billing terms changed/)).toBeVisible();
  await page.getByRole("button", { name: "Review terms" }).click();
  const save = page.getByRole("button", { name: "Save settings" });
  await expect(save).toBeDisabled();
  await page.getByRole("checkbox", { name: /I approve sharing/ }).check();
  await expect(save).toBeEnabled();
  await save.click();
  await expect(resume).toBeEnabled();
  await expect(page.getByText(/billing terms changed/)).toHaveCount(0);
  expect(calls.filter((c) => c.startsWith("PATCH "))).toEqual([
    "PATCH /v1/miner",
  ]);
  expect(calls).not.toContain("POST /v1/miner/resume");
  await resume.click();
  await expect(
    page.getByRole("button", { name: "Pause", exact: true }),
  ).toBeVisible();
  expect(calls).toContain("POST /v1/miner/resume");
});

test("Compare equal UTC periods, keep exact workflow filters and drill into an earlier issue", async ({
  page,
}) => {
  const requests: URL[] = [];
  page.on("request", (r) => {
    const u = new URL(r.url());
    if (u.pathname.includes("/v1/miner/overview")) requests.push(u);
  });
  await page.emulateMedia({ reducedMotion: "reduce" });
  await visit(page);
  await ready(page);
  const range = page.getByRole("button", { name: /Time range/ });
  await range.click();
  await page.getByRole("button", { name: "Last 24 hours" }).click();
  await page.getByRole("button", { name: "Compare", exact: true }).click();
  await page.getByRole("combobox", { name: "Compare by" }).selectOption("time");
  const earlier = page.locator(".mn-comparison").first();
  await expect(earlier.getByText("Previous period").first()).toBeVisible();
  await expect(page.locator(".mn-map canvas[data-ready=true]")).toHaveCount(2);
  await expect(page.locator(".mn-cohort-summary b")).toHaveText([
    /\d+\.\d%/,
    /\d+\.\d%/,
  ]);
  const windows = requests
    .map((u) => u.searchParams)
    .filter((p) => p.get("start") && p.get("end") && !p.get("release"));
  const pair = windows.find((p) =>
    windows.some((other) => other.get("start") === p.get("end")),
  );
  expect(pair).toBeTruthy();
  expect(Date.parse(pair!.get("end")!) - Date.parse(pair!.get("start")!)).toBe(
    86400000,
  );
  await capture(page, "periods");
  await checkAccessibility(page);
  await earlier.getByRole("button", { name: "Zoom in" }).click();
  await earlier.getByRole("button", { name: "Zoom in" }).click();
  const label = earlier.getByRole("button", { name: /affected/ }).first();
  await label.click();
  await expect(page.locator(".mn-issue-detail")).toBeVisible();
  await expect(range).toHaveAccessibleName(/Custom range/);
  await page.getByRole("button", { name: "All issues", exact: true }).click();
  await range.click();
  const from = page.getByLabel("From (UTC)"),
    until = page.getByLabel("Until (UTC)");
  expect(await from.inputValue()).toEqual(pair!.get("start")!.slice(0, 16));
  expect(await until.inputValue()).toEqual(pair!.get("end")!.slice(0, 16));
  const original = await from.inputValue();
  await from.fill(await until.inputValue());
  await expect(
    page.getByRole("button", { name: "Apply range" }),
  ).toBeDisabled();
  await from.fill(original);
  await capture(page, "utc");
  await page.getByRole("button", { name: "Apply range" }).click();
  await page.getByRole("button", { name: "Filters" }).click();
  await page.getByRole("textbox", { name: "Workflow" }).fill("hotel_booking");
  await page.getByRole("button", { name: "Apply", exact: true }).click();
  await page.getByRole("button", { name: "Done" }).click();
  await expect(
    page.getByRole("button", { name: /Workflow · hotel_booking/ }),
  ).toBeVisible();
  await expect
    .poll(() => requests.at(-1)?.searchParams.get("workflow"))
    .toBe("hotel_booking");
  await page.getByRole("button", { name: /Workflow · hotel_booking/ }).click();
  await expect(
    page.getByRole("button", { name: /Workflow · hotel_booking/ }),
  ).toHaveCount(0);
});

test("Theme switching survives a blocked local preference store", async ({
  page,
}) => {
  await page.addInitScript(() => {
    const get = Storage.prototype.getItem,
      set = Storage.prototype.setItem;
    Storage.prototype.getItem = function (key) {
      if (key === "pp:miner:theme")
        throw new DOMException("Storage denied", "SecurityError");
      return get.call(this, key);
    };
    Storage.prototype.setItem = function (key, value) {
      if (key === "pp:miner:theme")
        throw new DOMException("Quota exceeded", "QuotaExceededError");
      return set.call(this, key, value);
    };
  });
  await visit(page);
  await ready(page);
  await page.getByRole("button", { name: "Use light mode" }).click();
  await page.getByRole("button", { name: "Use dark mode" }).click();
  await expect(
    page.getByRole("button", { name: "Use light mode" }),
  ).toBeVisible();
});

test("Coverage explains metric denominators and unassessed work without another request", async ({
  page,
}) => {
  const calls = await visit(page);
  await ready(page);
  const before = calls.length;
  const button = page.getByRole("button", { name: /Assessment coverage/ });
  await button.click();
  const panel = page.getByRole("dialog", { name: "Assessment coverage" });
  await expect(panel.getByText("Unassessed")).toBeVisible();
  await expect(panel.getByText("Awaiting scan")).toBeVisible();
  await expect(panel.getByText("Insufficient visible evidence")).toBeVisible();
  await expect(panel.getByRole("row", { name: /Faithfulness/ })).toContainText(
    "4,183",
  );
  await expect(
    panel.getByRole("row", { name: /Task Completion/ }),
  ).toContainText("12,551");
  await expect(
    panel.getByRole("row", { name: /Conversation Completeness/ }),
  ).toHaveCount(0);
  await capture(page, "coverage");
  await checkAccessibility(page);
  await page.keyboard.press("Escape");
  await expect(button).toBeFocused();
  expect(calls.slice(before).filter((c) => !c.startsWith("GET"))).toEqual([]);
  await page.getByRole("button", { name: "Sessions", exact: true }).click();
  await expect(
    page.getByRole("heading", { name: "Session map" }),
  ).toBeVisible();
  await button.click();
  await expect(
    panel.getByRole("row", { name: /Conversation Completeness/ }),
  ).toBeVisible();
  await expect(panel.getByRole("row", { name: /Task Completion/ })).toHaveCount(
    0,
  );
});

test("Rolling cohorts advance on a quiet project without moving the map or interrupting a lasso", async ({
  page,
}) => {
  const now = Math.floor(Date.now() / 60000) * 60000;
  await page.clock.setFixedTime(now);
  const calls = await visit(page);
  const canvas = await ready(page);
  const original = await canvas.elementHandle();
  await page.getByRole("button", { name: "Zoom in", exact: true }).click();
  await expect(page.locator(".mn-map-caption")).toContainText("1.7×");
  const foreground = () =>
    page.evaluate(async () => {
      // Wait for both the map and parent effects that pin/unpin the cohort.
      await new Promise<void>((resolve) =>
        requestAnimationFrame(() => requestAnimationFrame(() => resolve())),
      );
      document.dispatchEvent(new Event("visibilitychange"));
      return [document.hidden, Date.now()];
    });
  const lasso = page.getByRole("button", { name: "Lasso selection" });
  await lasso.click();
  await expect(lasso).toHaveAttribute("aria-pressed", "true");
  await page.clock.setFixedTime(now + 7200000);
  await foreground();
  expect(calls).not.toContain("POST /v1/miner/viewport");
  await lasso.click();
  await expect(lasso).toHaveAttribute("aria-pressed", "false");
  const advance = page.waitForRequest((req) =>
    new URL(req.url()).pathname.endsWith("/miner/viewport"),
  );
  expect(await foreground()).toEqual([false, now + 7200000]);
  const request = await advance;
  expect(new URL(request.url()).searchParams.get("start")).toBe(
    new Date(now + 7200000 - 7 * 86400000).toISOString(),
  );
  expect(request.postDataJSON().tiles).toContain("0/0/0");
  await request.response();
  await expect(page.locator(".mn-map-caption")).toContainText("1.7×");
  expect(await original!.evaluate((element) => element.isConnected)).toBe(true);
  await page.getByRole("button", { name: /Time range/ }).click();
  await page.getByRole("button", { name: "All time", exact: true }).click();
  await ready(page);
  await page.clock.setFixedTime(now + 86400000);
  await foreground();
  await expect(
    page.getByRole("button", { name: "Time range · All time" }),
  ).toBeVisible();
  expect(calls.filter((c) => c.endsWith("/viewport"))).toHaveLength(1);
});

test("A publication preloads one complete frame without replacing the camera or exposing a load error", async ({
  page,
}) => {
  await page.clock.install({ time: new Date("2026-12-15T11:10:00Z") });
  const calls = await visit(page, { moving: true });
  const canvas = await ready(page);
  const original = await canvas.elementHandle();
  await page.getByRole("button", { name: "Zoom in", exact: true }).click();
  await expect(page.locator(".mn-map-caption")).toContainText("1.7×");
  const initial = calls.slice();
  const update = page.waitForResponse((r) =>
    new URL(r.url()).pathname.endsWith("/miner/viewport"),
  );
  await page.clock.fastForward(16000);
  const frame = await update;
  expect(frame.ok()).toBe(true);
  expect(frame.request().postDataJSON().tiles).toEqual(["0/0/0"]);
  await expect(page.locator(".mn-issue-row").first()).toBeVisible();
  await ready(page);
  await expect(page.locator(".mn-map-caption")).toContainText("1.7×");
  expect(await original!.evaluate((element) => element.isConnected)).toBe(true);
  await page.clock.fastForward(17000);
  await expect
    .poll(() => calls.filter((c) => c.includes("/changes")).length)
    .toBeGreaterThanOrEqual(2);
  const rest = calls.slice(initial.length);
  expect(rest.filter((c) => c.endsWith("/viewport"))).toHaveLength(1);
  expect(
    rest.filter(
      (c) =>
        c.includes("/map/") || c.endsWith("/overview") || c.endsWith("/issues"),
    ),
  ).toHaveLength(0);
  await expect(
    page.getByText("This view changed.", { exact: false }),
  ).toHaveCount(0);
});

test("Expired lasso removes the selected data and returns to the previous map", async ({
  page,
}) => {
  await page.clock.install({ time: new Date("2026-12-15T11:10:00Z") });
  await visit(page);
  await ready(page);
  await drawArea(page);
  await page.getByRole("button", { name: "Isolate selection" }).click();
  await expect(page.locator(".mn-outline polygon")).toBeVisible();
  await page.clock.fastForward(121000);
  await expect(
    page.getByRole("heading", { name: "This selection expired" }),
  ).toBeVisible();
  await expect(page.locator(".mn-map canvas")).toHaveCount(0);
  await page.getByRole("button", { name: "Return to the map" }).click();
  await ready(page);
});

if (process.env.MINER_TEST_PROJECTION) {
  test("Million-target projection drills from exact world bins to a 40,000-trace issue", async ({
    page,
  }, info) => {
    await page.emulateMedia({ reducedMotion: "reduce" });
    await trackDraws(page, true);
    const failed: string[] = [];
    page.on("response", (res) => {
      if (res.url().includes("/v1/miner") && res.status() >= 400)
        failed.push(res.status() + " " + new URL(res.url()).pathname);
    });
    const world = page.waitForResponse((r) =>
      new URL(r.url()).pathname.endsWith("/miner/map/0/0/0"),
    );
    await visit(page, { localApi: true });
    const canvas = await ready(page, 0);
    await expect(canvas).toHaveAttribute("data-density", "true");
    const response = await world;
    const bytes = Uint8Array.from(await response.body());
    const tile = decodeTile(
      bytes.buffer,
      new URL(response.url()).searchParams.get("snapshot")!,
      "0/0/0",
    );
    expect(tile.header.total).toBe(1_000_000);
    expect(tile.header.records).toBeLessThan(50000);
    await page.waitForFunction(
      () => performance.getEntriesByName("population-draw").length > 0,
    );
    const firstDrawMs = await page.evaluate(() =>
      Math.round(performance.getEntriesByName("population-draw")[0].startTime),
    );
    const report = {
      firstDrawMs,
      renderer: await canvas.getAttribute("data-renderer"),
      bytes: bytes.length,
      bins: tile.header.records,
    };
    console.log("Miner stored projection", JSON.stringify(report));
    await info.attach("Stored population timing", {
      body: JSON.stringify(report),
      contentType: "application/json",
    });
    const family = page.getByRole("button", {
      name: /^Task Completion .*primary flags/,
    });
    await expect(family).toHaveAccessibleName(/80,000 primary flags/);
    await capture(page, "million");
    await checkAccessibility(page);
    const links = page.getByRole("switch", {
      name: "Show session connections",
    });
    await links.click();
    await expect(page.locator(".mn-links-status")).toContainText("Zoom in");
    await family.click();
    await expect(page.locator(".mn-map-caption")).toContainText("2.6×");
    await expect(page.locator(".mn-map-label").first()).toBeVisible();
    await page
      .locator(".mn-issue-row")
      .filter({ hasText: "Inventory unavailable 0" })
      .click();
    await expect(page.locator(".mn-map-caption")).toContainText("4.4×");
    await page.getByRole("button", { name: "Isolate", exact: true }).click();
    await ready(page, 40000);
    await expect(canvas).toHaveAttribute("data-density", "false");
    await expect(canvas).toHaveAttribute("data-segments", /^[1-9]\d*$/, {
      timeout: 15000,
    });
    await expect(page.locator(".mn-issue-detail h3")).toHaveText(
      "Inventory unavailable 0",
    );
    const caption = page.locator(".mn-map-caption");
    await expect(caption).toContainText("17.5×");
    await expect(canvas).toHaveAttribute("data-highlighted", "0");
    await expect(page.locator(".mn-links-status")).toContainText("links shown");
    await capture(page, "million-isolated");
    await links.click();
    await page.getByRole("button", { name: "Use light mode" }).click();
    await expect(canvas).toHaveAttribute("data-segments", "0");
    await capture(page, "million-isolated-light");
    await page.getByRole("button", { name: "Zoom in", exact: true }).click();
    await expect(caption).toContainText(/29\.\d×/);
    await capture(page, "million-detail");
    await page.getByRole("button", { name: "Fit population" }).click();
    await expect(caption).toContainText("17.5×");
    await checkAccessibility(page);
    expect(failed).toEqual([]);
  });
}

test("Assign a recurring issue to a teammate and return it to triage", async ({
  page,
}) => {
  await visit(page);
  await ready(page);
  await page.locator(".mn-issue-row").first().click();
  const pane = page.locator(".mn-issue-detail");
  const open = pane.getByRole("button", { name: "Review issue" });
  await open.click();
  await pane.getByRole("combobox", { name: "Decision" }).selectOption("assign");
  await pane.getByLabel("Reason").fill("Investigate inventory rejections.");
  const submit = pane.getByRole("button", { name: "Save review" });
  await expect(submit).toBeDisabled();
  const member = "00000000-0000-4000-a000-000000000772";
  await pane.getByRole("combobox", { name: "Assignee" }).selectOption(member);
  const assign = page.waitForRequest((req) => req.url().endsWith("/reviews"));
  await submit.click();
  expect((await assign).postDataJSON()).toMatchObject({
    action: "assign",
    expected_revision: 1,
    assignee_membership_id: member,
  });
  await expect(pane.getByText("Assigned to Mina Reyes")).toBeVisible();
  await capture(page, "assigned");
  await open.click();
  await pane
    .getByRole("combobox", { name: "Decision" })
    .selectOption("unassign");
  await pane.getByLabel("Reason").fill("Returned to triage.");
  const release = page.waitForRequest((req) => req.url().endsWith("/reviews"));
  await submit.click();
  expect((await release).postDataJSON()).toMatchObject({
    action: "unassign",
    expected_revision: 2,
  });
  await expect(pane.getByText("Assigned to Mina Reyes")).toHaveCount(0);
});
