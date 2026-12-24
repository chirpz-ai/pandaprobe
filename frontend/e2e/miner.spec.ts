import { test, expect, type Page } from "@playwright/test";
import axe from "axe-core";
import {
  project as projection,
  decodeTile,
  hit,
  HOME,
} from "../src/components/features/miner/geometry";
import { isMinerApiPath, mockMiner, population, url } from "./miner-fixture";
import { metricBits } from "../src/lib/constants/minerMetrics";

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
async function chooseOption(page: Page, name: string, option: string | RegExp) {
  await page.getByRole("combobox", { name, exact: true }).click();
  await page.getByRole("option", { name: option, exact: true }).click();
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
function trackMinerErrors(page: Page) {
  const failed: string[] = [];
  page.on("response", (res) => {
    if (res.status() < 400) return;
    const { pathname } = new URL(res.url());
    if (isMinerApiPath(pathname)) failed.push(res.status() + " " + pathname);
  });
  return failed;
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
  const map = page.locator(".mn-map");
  const base = await page
    .locator(".miner")
    .evaluate((element) => getComputedStyle(element).backgroundColor);
  await expect(map).toHaveCSS("background-image", "none");
  await expect(map).toHaveCSS("background-color", base);
  await expect(page.locator(".mn-visual-head")).not.toContainText(/Layout v\d/);
  await expect(page.locator(".mn-map-label").first()).toBeVisible();
  for (const [label, token] of [
    ["Task Completion", "--color-brand-red"],
    ["Answer Relevancy", "--color-brand-blue"],
    ["Tool Correctness", "--color-brand-yellow"],
  ]) {
    const swatch = await page
      .locator(".mn-map-label")
      .filter({ hasText: label })
      .evaluate((element, name) => {
        const style = getComputedStyle(element);
        return [
          style.getPropertyValue("--tone").trim(),
          style.getPropertyValue(name).trim(),
        ];
      }, token);
    expect(swatch[0]).toBeTruthy();
    expect(swatch[0]).toBe(swatch[1]);
  }
  await page.waitForTimeout(500);
  await capture(page, "map");
  await expect(
    page.getByRole("button", { name: /Use (light|dark) mode/ }),
  ).toHaveCount(0);
});

test("Explorer counts stay aligned and expose exact totals above 10,000", async ({
  page,
}) => {
  const overview = page.waitForResponse(
    (res) => new URL(res.url()).pathname === "/miner/overview",
  );
  await visit(page);
  const initial = await (await overview).json();
  await ready(page);
  const figures = page.locator(".mn-ribbon .mn-figure");
  const positions = () =>
    figures.evaluateAll((items) =>
      items.map((item) => {
        const { x, width, height } = item.getBoundingClientRect();
        return { x, width, height };
      }),
    );
  const baseline = await positions();
  const eligible = figures.first();
  await expect(eligible).toContainText("12.8K");
  await eligible.hover();
  await expect(page.getByRole("tooltip")).toHaveText("12,840 eligible");
  // Stress the summary without generating a billion synthetic map points.
  await page.route(
    (url) => url.pathname === "/miner/overview",
    (route) =>
      route.fulfill({
        json: {
          ...initial,
          eligible: 1_234_567_890,
          assessed: 1_234_547_890,
          coverage: 1_234_547_890 / 1_234_567_890,
          counts: {
            ...initial.counts,
            flagged: 987_654_321,
            uncertain: 999_900,
            waiting: 10_000,
            unavailable: 9_999,
            stale: 1,
          },
          queued: 10_000,
        },
      }),
  );
  await page.reload({ waitUntil: "domcontentloaded" });
  await expect(eligible).toContainText("1.2B");
  await expect(figures.locator("strong")).toHaveText([
    /^1\.2B/,
    /^1\.2B/,
    /^987\.7M/,
    /^999\.9K/,
    /^10K/,
    /^9,999/,
    /^1/,
  ]);
  expect(await positions()).toEqual(baseline);
  const flagged = page.getByRole("button", { name: "Flagged 987,654,321" });
  await flagged.focus();
  await expect(page.getByRole("tooltip")).toHaveText("987,654,321 flagged");
  await capture(page, "large-counts");
});

test("Reset stays in the toolbar without shifting the map or scan status", async ({
  page,
}) => {
  await visit(page);
  const canvas = await ready(page);
  const toolbar = page.locator(".mn-toolbar");
  const reset = toolbar.getByRole("button", { name: "Reset", exact: true });
  const range = toolbar.getByRole("button", { name: /Time range/ });
  const target = toolbar.getByRole("group", { name: "Target" });
  const connections = toolbar.getByRole("switch");
  const filters = toolbar.getByRole("button", { name: /^Filters/ });
  const status = page.locator(".mn-recency > span");
  const initial = await canvas.boundingBox();
  await page.locator(".mn-issue-row").first().click();
  await expect(page.locator(".mn-visual-head .mn-breadcrumbs")).toBeVisible();
  await expect(reset).toHaveCSS("color", "rgb(239, 180, 38)");
  await expect(reset).toHaveCSS("border-top-width", "1px");
  await reset.hover();
  await expect(reset).toHaveCSS("text-decoration-line", "none");
  expect((await canvas.boundingBox())!.y).toBe(initial!.y);
  await reset.click();
  for (const width of [1512, 1280, 390, 320]) {
    await page.setViewportSize({ width, height: 746 });
    await expect(reset).toBeHidden();
    await expect(page.locator(".mn-figure").first()).toBeVisible();
    const before = await canvas.boundingBox();
    await range.click();
    await page.getByRole("button", { name: "Last 30 days" }).click();
    await ready(page);
    await expect(reset).toBeVisible();
    const action = (await reset.boundingBox())!;
    const toggle = (await connections.boundingBox())!;
    const tabs = (await target.boundingBox())!;
    expect(toggle.x - (tabs.x + tabs.width)).toBeGreaterThanOrEqual(0);
    expect(toggle.x - (tabs.x + tabs.width)).toBeLessThanOrEqual(12);
    expect(toggle.y).toBe(tabs.y);
    const menu = (await filters.boundingBox())!;
    expect(action.x).toBeGreaterThanOrEqual(menu.x + menu.width);
    expect(action.y).toBe(menu.y);
    expect((await canvas.boundingBox())!.y).toBe(before!.y);
    const scan = (await status.first().boundingBox())!;
    const lag = (await status.last().boundingBox())!;
    expect(lag.x).toBe(scan.x);
    expect(lag.y).toBeGreaterThan(scan.y);
    await capture(page, "reset-view-" + width);
    await reset.click();
    await expect(range).toHaveAccessibleName(/Last 7 days/);
    await ready(page);
    await expect(reset).toBeHidden();
    expect((await canvas.boundingBox())!.y).toBe(before!.y);
  }
});

test("Explorer menus filter together, restore keyboard focus and reset", async ({
  page,
}) => {
  await page.setViewportSize({ width: 1280, height: 720 });
  await visit(page);
  const canvas = await ready(page);
  const header = await page.locator(".mn-titlebar").boundingBox();
  const map = await canvas.boundingBox();
  expect(map!.y - header!.y).toBeLessThan(180);
  const environment = page.getByRole("combobox", { name: "Environment" });
  const release = page.getByRole("combobox", { name: "Release", exact: true });
  await expect(environment).toHaveText("All environments");
  await expect(release).toHaveText("All releases");
  await expect(environment.locator("svg").first()).toHaveClass(/lucide-layers/);
  await expect(release.locator("svg").first()).toHaveClass(/lucide-git-branch/);
  await environment.press("Enter");
  await expect(
    page.getByRole("option", { name: "All environments" }),
  ).toBeFocused();
  await capture(page, "environment-menu");
  await page.keyboard.press("End");
  await expect(page.getByRole("option", { name: "staging" })).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(environment).toHaveText("staging");
  await expect(environment).toBeFocused();
  const staging = population(12840).filter((row) => row.env === "staging");
  await ready(page, staging.length);
  expect((await canvas.boundingBox())!.y).toBe(map!.y);
  await release.press("Enter");
  await expect(page.getByRole("listbox")).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(release).toBeFocused();
  await chooseOption(page, "Release", "v2.7.1");
  await ready(page, staging.filter((row) => row.release === "v2.7.1").length);
  await page.getByRole("button", { name: "Filters" }).click();
  await chooseOption(page, "Result", "Flagged");
  await ready(
    page,
    staging.filter(
      (row) => row.release === "v2.7.1" && row.quality === "flagged",
    ).length,
  );
  expect((await canvas.boundingBox())!.y).toBe(map!.y);
  const reset = page
    .locator(".mn-filter-actions")
    .getByRole("button", { name: "Reset", exact: true });
  await expect(reset).toHaveCSS("color", "rgb(239, 180, 38)");
  await reset.scrollIntoViewIfNeeded();
  await capture(page, "result-menu");
  await reset.click();
  await page.getByRole("button", { name: "Done" }).click();
  await ready(page);
  await expect(environment).toHaveText("All environments");
  await expect(release).toHaveText("All releases");
});

test("A slow filter keeps one frame until the map, counts and inbox are ready", async ({
  page,
}) => {
  const calls = await visit(page);
  const canvas = await ready(page);
  const original = await canvas.elementHandle();
  const workspace = page.locator(".mn-workspace");
  const inbox = page.locator(".mn-issue-row");
  await expect(inbox.first()).toBeVisible();
  const before = await canvas.boundingBox();
  const issues = await inbox.allTextContents();
  const summary = page.locator(".mn-figure").first();
  const start = calls.length;
  let releaseOverview!: () => void;
  let releaseTile!: () => void;
  const overview = new Promise<void>((resolve) => (releaseOverview = resolve));
  const tile = new Promise<void>((resolve) => (releaseTile = resolve));
  await page.route("**/miner/overview?*", async (route) => {
    await overview;
    await route.fallback();
  });
  await page.route("**/miner/map/0/0/0?*", async (route) => {
    await tile;
    await route.fallback();
  });
  const received = page.waitForResponse(
    (res) => new URL(res.url()).pathname === "/miner/issues",
  );
  const checkPending = async () => {
    await expect(workspace).toHaveAttribute("aria-busy", "true");
    await expect(workspace).toHaveAttribute("inert", "");
    await expect(page.locator(".mn-spin")).toHaveCount(0);
    await expect(summary).toContainText("12.8K");
    expect(await inbox.allTextContents()).toEqual(issues);
    expect(await canvas.boundingBox()).toEqual(before);
    await expect(canvas).toHaveAttribute("data-records", "12840");
  };
  await chooseOption(page, "Environment", "staging");
  await checkPending();
  releaseOverview();
  await received;
  await checkPending();
  await capture(page, "filter-pending");
  releaseTile();
  const count = population(12840).filter((row) => row.env === "staging").length;
  await ready(page, count);
  await expect(workspace).toHaveAttribute("aria-busy", "false");
  await expect(workspace).not.toHaveAttribute("inert", "");
  await expect(summary).toContainText(count.toLocaleString("en-US"));
  expect(await inbox.allTextContents()).not.toEqual(issues);
  expect(await original!.evaluate((element) => element.isConnected)).toBe(true);
  expect(
    calls.slice(start).filter((call) => call.includes("/map/")),
  ).toHaveLength(1);
});

test("Table focuses the active row, restores it after inspection and stops at the last page", async ({
  page,
}) => {
  const pages: URLSearchParams[] = [];
  page.on("request", (request) => {
    const url = new URL(request.url());
    if (url.pathname === "/miner/nodes") pages.push(url.searchParams);
  });
  await visit(page, { total: 237 });
  await ready(page, 237);
  await page.getByRole("button", { name: "Table", exact: true }).click();
  const grid = page.getByRole("grid");
  const count = page.locator(".mn-table-footer > span");
  const more = page.getByRole("button", { name: "Load more", exact: true });
  await expect(grid).toBeFocused();
  await expect(count).toHaveText("100 / 237 loaded");
  await expect(more).toHaveCSS("color", "rgb(66, 136, 198)");
  await expect(grid.getByRole("row", { selected: true })).toHaveCSS(
    "box-shadow",
    /rgb\(66, 136, 198\)/,
  );
  await page.keyboard.press("Enter");
  const dialog = page.getByRole("dialog");
  await expect(dialog).toHaveAccessibleName("Trace #1");
  await expect(dialog).toHaveCSS("width", "500px");
  await expect(
    dialog.getByRole("link", { name: /Open trace waterfall/ }),
  ).toHaveCSS("color", "rgb(66, 136, 198)");
  await page.keyboard.press("Escape");
  await expect(grid).toBeFocused();
  await page.keyboard.press("ArrowDown");
  await page.keyboard.press("Enter");
  await expect(dialog).toHaveAccessibleName("Trace #2");
  await dialog.getByRole("button", { name: "Close inspection" }).click();
  await expect(grid).toBeFocused();
  await page.keyboard.press("End");
  await expect(count).toHaveText("200 / 237 loaded");
  await more.click();
  await expect(count).toHaveText("237 / 237 loaded");
  await expect(more).toHaveCount(0);
  await grid.press("End");
  await expect(grid.getByRole("row", { selected: true })).toHaveAttribute(
    "aria-rowindex",
    "238",
  );
  expect(await grid.locator(".mn-table-row").count()).toBeLessThan(50);
  expect(pages.map((params) => params.get("after"))).toEqual([
    null,
    "100",
    "200",
  ]);
  expect(pages.every((params) => params.get("limit") === "100")).toBe(true);
  expect(pages[0].get("snapshot")).toBeTruthy();
  expect(new Set(pages.map((params) => params.get("snapshot"))).size).toBe(1);
});

test("Filtering a table waits for the new rows without loading a map", async ({
  page,
}) => {
  const calls = await visit(page);
  await ready(page);
  await page.getByRole("button", { name: "Table", exact: true }).click();
  const grid = page.locator(".mn-workspace [role=grid]");
  await expect(grid).toHaveAttribute("aria-rowcount", "12841");
  const start = calls.length;
  let release!: () => void;
  const pending = new Promise<void>((resolve) => (release = resolve));
  const requested = page.waitForRequest(
    (req) => new URL(req.url()).pathname === "/miner/nodes",
  );
  await page.route("**/miner/nodes?*", async (route) => {
    await pending;
    await route.fallback();
  });
  await chooseOption(page, "Environment", "staging");
  await requested;
  await expect(grid).toHaveAttribute("aria-rowcount", "12841");
  await expect(page.locator(".mn-workspace")).toHaveAttribute("inert", "");
  await expect(page.locator(".mn-spin")).toHaveCount(0);
  release();
  const count = population(12840).filter((row) => row.env === "staging").length;
  await expect(grid).toHaveAttribute("aria-rowcount", String(count + 1));
  expect(
    calls.slice(start).filter((call) => call.includes("/map/")),
  ).toHaveLength(0);
});

test("A superseded filter cannot replace the latest results", async ({
  page,
}) => {
  await page.emulateMedia({ reducedMotion: "reduce" });
  await visit(page);
  const canvas = await ready(page);
  let release!: () => void;
  const pending = new Promise<void>((resolve) => (release = resolve));
  await page.route(
    (url) =>
      url.pathname === "/miner/overview" &&
      url.searchParams.get("environment") === "staging",
    async (route) => {
      await pending;
      await route.fallback();
    },
  );
  await chooseOption(page, "Environment", "staging");
  const workspace = page.locator(".mn-workspace");
  await expect(workspace).toHaveAttribute("aria-busy", "true");
  expect(
    await workspace.evaluate(
      (el) => getComputedStyle(el, "::after").animationName,
    ),
  ).toBe("none");
  await page.getByRole("button", { name: "Sessions", exact: true }).click();
  await ready(page, 3210);
  release();
  await expect(page.getByRole("switch")).toHaveCount(0);
  await expect(workspace).toHaveAttribute("aria-busy", "false");
  await expect(canvas).toHaveAttribute("data-records", "3210");
  await expect(page.locator(".mn-visual-head")).toContainText("Session map");
});

test("A failed filter clears the previous frame and can be retried", async ({
  page,
}) => {
  await visit(page);
  await ready(page);
  await page.route(
    (url) =>
      url.pathname === "/miner/overview" && url.searchParams.has("environment"),
    (route) =>
      route.fulfill({
        status: 503,
        json: { detail: "Overview unavailable" },
        headers: { "Access-Control-Allow-Origin": "*" },
      }),
    { times: 1 },
  );
  await chooseOption(page, "Environment", "staging");
  const error = page.locator(".mn-warning");
  await expect(error).toBeVisible();
  await expect(page.locator(".mn-workspace, .mn-ribbon")).toHaveCount(0);
  await error.getByRole("button", { name: "Refresh" }).click();
  await ready(
    page,
    population(12840).filter((row) => row.env === "staging").length,
  );
  await expect(error).toHaveCount(0);
});

test("Miner waits for eligible activity before showing a map", async ({
  page,
}) => {
  await visit(page, { total: 0 });
  await expect(
    page.getByRole("heading", { name: "Waiting for eligible activity" }),
  ).toBeVisible();
  await expect(page.locator(".mn-map canvas")).toHaveCount(0);
  await capture(page, "empty-explorer");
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
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(page.getByRole("dialog")).toHaveCSS("width", "351px");
});

test("Default shows the six core checks and Custom saves all seventeen", async ({
  page,
}) => {
  await visit(page, { active: false });
  await page.getByText("Default checks", { exact: true }).click();
  await expect(page.locator(".mn-check-info")).toHaveCount(6);
  await capture(page, "checks");
  await expect(
    page.locator(".mn-check-info").filter({ hasText: "Plan Quality" }),
  ).toHaveCount(0);
  await page.getByRole("button", { name: /Custom/ }).click();
  await expect(page.locator(".mn-option > summary").first()).toHaveText(
    "Traffic and timing",
  );
  const picker = page.locator(".mn-check-list");
  const scope = page.getByRole("group", { name: "Check scope" });
  await expect(picker.getByRole("checkbox")).toHaveCount(14);
  await expect(picker.locator("input:checked")).toHaveCount(5);
  await expect(scope).toContainText("5/14");
  await expect(scope).toContainText("1/3");
  await expect(page.getByLabel("Confidence threshold")).toBeDisabled();
  await picker.getByRole("button", { name: "Select all" }).click();
  await page.getByLabel("Plan Adherence threshold").fill("0.67");
  await expect(scope).toContainText("14/14");
  await expect(picker.getByText(/Redacted replies are skipped/)).toBeVisible();
  await expect(picker.getByText("miner.plan")).toBeVisible();
  await page.getByText("Evidence and privacy").click();
  await page.getByLabel("Retrieved passages").uncheck();
  await expect(
    picker.getByLabel("Contextual Relevancy", { exact: true }),
  ).toBeDisabled();
  await expect(scope).toContainText("12/14");
  await page.getByLabel("Retrieved passages").check();
  await expect(scope).toContainText("14/14");
  await scope.scrollIntoViewIfNeeded();
  await expect(
    page.getByRole("checkbox", { name: /I approve sharing/ }),
  ).toBeEnabled();
  await capture(page, "custom-traces");
  await checkAccessibility(page);
  await scope.getByRole("button", { name: /Sessions/ }).click();
  await expect(picker.getByRole("checkbox")).toHaveCount(3);
  await expect(picker.locator("input:checked")).toHaveCount(1);
  await picker.getByRole("button", { name: "Select all" }).click();
  await page.getByLabel("Knowledge Retention threshold").fill("0.88");
  await expect(scope).toContainText("3/3");
  await scope.scrollIntoViewIfNeeded();
  await expect(
    page.getByRole("checkbox", { name: /I approve sharing/ }),
  ).toBeEnabled();
  await capture(page, "custom-sessions");
  await checkAccessibility(page);
  await page.getByRole("button", { name: /^Default/ }).click();
  await expect(picker).toHaveCount(0);
  await page.getByRole("button", { name: /Custom/ }).click();
  await expect(page.getByLabel("Plan Adherence threshold")).toHaveValue("0.67");
  await page.getByRole("checkbox", { name: /I approve sharing/ }).check();
  const start = page.waitForRequest((r) => r.url().endsWith("/miner/start"));
  await page.getByRole("button", { name: "Activate Miner" }).click();
  const { policy } = (await start).postDataJSON();
  expect(policy.metrics.sort()).toEqual(Object.keys(metricBits).sort());
  expect(policy.thresholds).toEqual({
    plan_adherence: 0.67,
    knowledge_retention: 0.88,
  });
  expect(policy.trace_enabled && policy.session_enabled).toBe(true);
});

test("Custom sessions can be enabled alone and cleared without approving an empty scope", async ({
  page,
}) => {
  await visit(page, { active: false });
  await page.getByRole("button", { name: /Custom/ }).click();
  const picker = page.locator(".mn-check-list");
  await picker.getByRole("button", { name: "Clear", exact: true }).click();
  await picker.getByRole("button", { name: /Sessions/ }).click();
  await picker.getByRole("button", { name: "Clear", exact: true }).click();
  await expect(picker.getByRole("alert")).toHaveText(
    "Select at least one available check.",
  );
  const activate = page.getByRole("button", { name: "Activate Miner" });
  await expect(activate).toBeDisabled();
  await picker.getByRole("checkbox", { name: "Turn Relevancy" }).check();
  await page.setViewportSize({ width: 390, height: 844 });
  await picker.scrollIntoViewIfNeeded();
  await capture(page, "custom-mobile");
  for (const panel of [picker, page.getByRole("main")]) {
    expect(
      await panel.evaluate((el) => el.scrollWidth - el.clientWidth),
    ).toBeLessThan(2);
  }
  await page.getByRole("checkbox", { name: /I approve sharing/ }).check();
  const start = page.waitForRequest((r) => r.url().endsWith("/miner/start"));
  await activate.click();
  expect((await start).postDataJSON().policy).toMatchObject({
    trace_enabled: false,
    session_enabled: true,
    metrics: ["turn_relevancy"],
  });
});

test("Custom map preserves choice labels, high session bits, filters and accessible rows", async ({
  page,
}) => {
  await visit(page, { custom: true, total: 50000 });
  await ready(page, 50000);
  await expect(page.locator(".mn-titlebar")).not.toContainText(
    /Default|Custom/,
  );
  await expect(
    page.locator(".mn-issue-row").filter({ hasText: "Plan Adherence" }).first(),
  ).toBeVisible();
  await capture(page, "custom-map-50k");
  await page
    .locator(".mn-issue-row")
    .filter({ hasText: "Plan Adherence" })
    .first()
    .click();
  await page
    .locator(".mn-issue-detail")
    .getByRole("button", { name: /Representative/ })
    .click();
  const dialog = page.getByRole("dialog");
  await dialog.locator(".mn-probability").nth(1).scrollIntoViewIfNeeded();
  await expect(dialog.locator(".mn-probability").nth(1)).toContainText(
    "No, a step was missing",
  );
  await expect(dialog.locator(".mn-probability").nth(1)).toContainText("82.0%");
  await capture(page, "custom-question");
  await page.keyboard.press("Escape");
  await page.getByRole("button", { name: "Reset", exact: true }).click();
  await ready(page, 50000);
  await page.getByRole("button", { name: "Sessions", exact: true }).click();
  await ready(page, 12500);
  await capture(page, "custom-session-map");
  await page.getByRole("button", { name: "Filters" }).click();
  await expect(page.getByRole("checkbox", { name: "Confidence" })).toHaveCount(
    0,
  );
  await page.getByRole("checkbox", { name: "Turn Relevancy" }).check();
  await page.getByRole("button", { name: "Done" }).click();
  const count = population(12500, true, false, true).filter(
    (r) => !!(r.mask & metricBits.turn_relevancy),
  ).length;
  await ready(page, count);
  await expect(page.locator(".mn-issue-row").first()).toContainText(
    "Turn Relevancy",
  );
  await page.getByRole("button", { name: "Table", exact: true }).click();
  await expect(page.getByRole("grid")).toHaveAttribute(
    "aria-rowcount",
    String(count + 1),
  );
  await expect(page.getByRole("grid")).toContainText("Turn Relevancy");
  await page.getByRole("combobox", { name: "Review sample" }).click();
  await expect(
    page.getByRole("option", { name: "Passed checks" }),
  ).toBeVisible();
  await expect(
    page.getByRole("option", { name: "Conflicting outcomes" }),
  ).toHaveCount(0);
  await page.keyboard.press("Escape");
});

test("Recommended settings need only approval and activate for new traffic", async ({
  page,
}) => {
  const calls = await visit(page, { active: false });
  const approval = page.getByRole("checkbox", { name: /I approve sharing/ });
  await expect(approval).toBeEnabled();
  await expect(page.locator(".mn-option[open]")).toHaveCount(0);
  await expect(page.locator(".mn-option > summary")).toHaveText([
    "Default checks",
    "Evidence and privacy",
    "Project event cap",
    "Usage estimate",
  ]);
  await expect(page.locator(".mn-setup").getByText(/Gemini/)).toHaveCount(1);
  await expect(page.locator(".mn-titlebar")).toHaveText("Miner");
  await expect(page.locator(".mn-setup > form:first-child")).toBeVisible();
  await expect(
    page.getByRole("heading", { name: "Check mode", level: 2 }),
  ).toBeVisible();
  await expect(page.locator(".mn-titlebar h1")).toHaveCSS("font-size", "18px");
  await expect(page.locator(".mn-titlebar h1")).toHaveCSS(
    "font-family",
    /Mono/i,
  );
  await checkAccessibility(page);
  await approval.focus();
  await page.keyboard.press("Space");
  await page.keyboard.press("Tab");
  const button = page.getByRole("button", { name: "Activate Miner" });
  await expect(button).toBeFocused();
  await expect(button).toHaveCSS("font-size", "12px");
  await capture(page, "approved");
  const start = page.waitForRequest((r) => r.url().endsWith("/miner/start"));
  await page.keyboard.press("Enter");
  expect((await start).postDataJSON()).toMatchObject({
    policy: {
      mode: "automatic",
      cap: 25000,
      uncapped: false,
      session_enabled: true,
      trace_enabled: true,
      metrics: [],
    },
    consent: { allow_egress: true, accept_overage: true },
    estimate_id: "c".repeat(64),
  });
  await expect(page.locator(".mn-state")).toHaveText("Running");
  await expect(page.locator(".mn-titlebar")).not.toContainText(
    /Default|Custom/,
  );
  expect(calls).not.toContain("POST /miner/backfills");
});

test("Opening setup options keeps the panel anchored below the Miner heading", async ({
  page,
}) => {
  await visit(page, { active: false });
  const options = page.locator(".mn-options");
  const heading = page.locator(".mn-titlebar h1");
  const approval = page.locator(".mn-approval");
  await expect(approval.getByRole("checkbox")).toBeEnabled();
  for (const [width, height] of [
    [1440, 746],
    [1280, 640],
    [390, 667],
  ]) {
    await page.setViewportSize({ width, height });
    const title = (await heading.boundingBox())!;
    const panel = (await options.boundingBox())!;
    expect(panel.y - title.y - title.height).toBe(24);
    await capture(page, "setup-closed-" + width);
    const summaries = await options.locator(".mn-option > summary").all();
    for (const [index, summary] of summaries.entries()) {
      await summary.click();
      await expect(options.locator(".mn-option[open]")).toHaveCount(1);
      await expect(approval).toBeInViewport({ ratio: 1 });
      if (index === 0) await capture(page, "setup-open-" + width);
      const expanded = (await options.boundingBox())!;
      expect(expanded.y).toBe(panel.y);
      expect(expanded.height).toBeGreaterThan(panel.height);
      await summary.click();
    }
  }
});

test("Setup scrolls as one page with approval attached below the options", async ({
  page,
}) => {
  await page.setViewportSize({ width: 1280, height: 640 });
  await visit(page, { active: false });
  const main = page.getByRole("main");
  const options = page.locator(".mn-options");
  const approval = page.locator(".mn-approval");
  const heading = page.locator(".mn-titlebar h1");
  const consent = approval.getByRole("checkbox");
  await expect(consent).toBeEnabled();
  await expect(approval).toBeInViewport({ ratio: 1 });
  const initial = await heading.boundingBox();
  const panel = (await options.boundingBox())!;
  expect(await approval.boundingBox()).toMatchObject({
    x: panel.x,
    y: panel.y + panel.height,
    width: panel.width,
  });
  await capture(page, "setup-laptop");
  await page.getByRole("button", { name: /Custom/ }).click();
  await expect(consent).toBeEnabled();
  await expect(approval).toBeInViewport({ ratio: 1 });
  const pinned = (await approval.boundingBox())!;
  await page.mouse.wheel(0, 360);
  await expect
    .poll(() => main.evaluate((el) => el.scrollTop))
    .toBeGreaterThan(0);
  expect(
    await options.evaluate((el) => el.scrollHeight - el.clientHeight),
  ).toBeLessThan(2);
  await expect(approval).toBeInViewport({ ratio: 1 });
  expect((await approval.boundingBox())!.y).toBeCloseTo(pinned.y, 0);
  await capture(page, "setup-mid-scroll");
  await page.getByText("Project event cap", { exact: true }).click();
  const cap = page.getByLabel("Events per billing period");
  await page.keyboard.press("Tab");
  await expect(cap).toBeFocused();
  await expect(cap).toBeInViewport({ ratio: 1 });
  expect(await options.evaluate((el) => el.scrollTop)).toBe(0);
  expect(await heading.boundingBox()).toEqual(initial);
  expect((await approval.boundingBox())!.y).toBeCloseTo(pinned.y, 0);
  await expect(approval).toBeInViewport({ ratio: 1 });
  await capture(page, "setup-scrolled");
  await page.getByText("Usage estimate").click();
  const overage = page.getByText("Estimated additional overage");
  await main.evaluate((el) => (el.scrollTop = el.scrollHeight));
  await expect(overage).toBeInViewport({ ratio: 1 });
  const amount = (await overage.boundingBox())!;
  expect(amount.y + amount.height).toBeLessThanOrEqual(pinned.y);
  expect((await approval.boundingBox())!.y).toBeCloseTo(pinned.y, 0);
  await capture(page, "setup-bottom");
  await page.getByText("Usage estimate").click();
  await page.getByRole("button", { name: /^Default/ }).click();
  await page.getByText("Project event cap", { exact: true }).click();
  for (const width of [1100, 820, 390, 320]) {
    await page.setViewportSize({ width, height: 844 });
    await main.evaluate((el) => (el.scrollTop = 0));
    if (width >= 820) {
      const modes = page.locator(".mn-mode-picker strong");
      expect((await modes.first().boundingBox())?.height).toEqual(
        (await modes.last().boundingBox())?.height,
      );
    }
    await expect(
      page.getByRole("button", { name: "Activate Miner" }),
    ).toBeInViewport({ ratio: 1 });
    await page.mouse.move(0, 0);
    await capture(page, "setup-" + width);
    const top = await heading.boundingBox();
    await page.getByText("Usage estimate").click();
    await expect(approval).toBeInViewport({ ratio: 1 });
    await main.evaluate((el) => (el.scrollTop = el.scrollHeight));
    await expect(overage).toBeInViewport({ ratio: 1 });
    const row = (await overage.boundingBox())!;
    expect(row.y + row.height).toBeLessThanOrEqual(
      (await approval.boundingBox())!.y,
    );
    await expect(heading).toBeInViewport();
    expect((await heading.boundingBox())?.y).toBe(top?.y);
    expect(
      await main.evaluate((el) => el.scrollWidth - el.clientWidth),
    ).toBeLessThan(2);
    await page.getByText("Usage estimate").click();
  }
});

test("Mobile approval stays available as keyboard focus moves through Custom checks", async ({
  page,
}) => {
  await page.setViewportSize({ width: 390, height: 667 });
  await visit(page, { active: false });
  const approval = page.locator(".mn-approval");
  const activate = page.getByRole("button", { name: "Activate Miner" });
  await page.getByRole("button", { name: /Custom/ }).click();
  await expect(approval.getByRole("checkbox")).toBeEnabled();
  await expect(approval).toBeInViewport({ ratio: 1 });
  await capture(page, "mobile-custom");
  const checks = page.locator(".mn-check-list");
  await checks.getByRole("checkbox").first().focus();
  for (let i = 0; i < 8; i++) {
    await page.keyboard.press("Tab");
    const focus = checks.locator(":focus");
    await expect(focus).toBeInViewport({ ratio: 1 });
    const field = (await focus.boundingBox())!;
    expect(field.y + field.height).toBeLessThanOrEqual(
      (await approval.boundingBox())!.y,
    );
    await expect(activate).toBeInViewport({ ratio: 1 });
  }
  await capture(page, "mobile-scrolled");
  await approval.getByRole("checkbox").check();
  await expect(activate).toBeEnabled();
  await checkAccessibility(page);
});

test("Estimates block approval during loading and recover from a failed update", async ({
  page,
}) => {
  const calls = await mockMiner(page, { active: false });
  let release!: () => void;
  const pending = new Promise<void>((resolve) => {
    release = resolve;
  });
  await page.route(
    "**/miner/estimate",
    async (route) => {
      await pending;
      await route.fallback();
    },
    { times: 1 },
  );
  await page.goto(url, { waitUntil: "domcontentloaded" });
  await expect(page.getByText("Checking local activity…")).toBeVisible();
  await capture(page, "setup-loading");
  release();
  const approve = page.getByRole("checkbox", { name: /I approve sharing/ });
  await approve.check();
  await page.route(
    "**/miner/estimate",
    (route) =>
      route.fulfill({
        status: 503,
        json: { detail: "Estimate unavailable" },
        headers: { "Access-Control-Allow-Origin": "*" },
      }),
    { times: 1 },
  );
  await page.getByText("Default checks", { exact: true }).click();
  await page.getByLabel(/Check settled sessions/).uncheck();
  await expect(approve).not.toBeChecked();
  const failure = page.locator(".mn-options").getByRole("alert");
  await expect(failure).toBeVisible();
  await failure.scrollIntoViewIfNeeded();
  await expect(approve).toBeDisabled();
  await capture(page, "setup-retry");
  await page.getByRole("button", { name: "Refresh", exact: true }).click();
  await expect(approve).toBeEnabled();
  await expect(
    page.getByRole("button", { name: "Activate Miner" }),
  ).toBeDisabled();
  expect(calls).not.toContain("POST /miner/start");
});

test("Development approval fits on one line on desktop with or without a project cap", async ({
  page,
}) => {
  await visit(page, { active: false, plan: "DEVELOPMENT", example: true });
  const note = page.getByText(/^I approve sharing selected data with Gemini/);
  const lines = () =>
    note.evaluate((el) =>
      Math.round(el.clientHeight / parseFloat(getComputedStyle(el).lineHeight)),
    );
  await expect(note).toContainText("charges on my provider account.");
  await page.evaluate(() => document.fonts.ready);
  expect(await lines()).toBe(1);
  await page.getByText("Project event cap", { exact: true }).click();
  await page.getByLabel("No project cap").check();
  await expect(note).toContainText("accept uncapped provider charges.");
  expect(await lines()).toBe(1);
  await capture(page, "development-uncapped");
});

test("Enterprise approval reflects contract pricing when the project cap is removed", async ({
  page,
}) => {
  await visit(page, { active: false, plan: "ENTERPRISE" });
  await page.getByText("Usage estimate").click();
  await expect(page.getByText(/contract terms apply/)).toBeVisible();
  await page.getByText("Project event cap", { exact: true }).click();
  await page.getByLabel(/No project cap/).check();
  const approval = page.getByRole("checkbox", {
    name: /I approve sharing.*contract charges without a project cap/,
  });
  await expect(approval).toBeEnabled();
  await expect(approval).not.toBeChecked();
});

test("An expired billing period never looks like a zero-cost forecast", async ({
  page,
}) => {
  const calls = await visit(page, {
    active: false,
    example: true,
    plan: "DEVELOPMENT",
    expired: true,
  });
  await expect(
    page.getByText(/The local Development period ended on/),
  ).toBeVisible();
  await expect(
    page.getByRole("checkbox", { name: /I approve sharing/ }),
  ).toBeDisabled();
  await expect(
    page.getByRole("button", { name: "Activate Miner" }),
  ).toBeDisabled();
  await expect(page.getByText("$0.00")).toHaveCount(0);
  await capture(page, "period-ended");
  expect(calls).not.toContain("POST /miner/start");
});

test("Activation presents an explicit project authorization", async ({
  page,
}) => {
  await visit(page, { active: false });
  await expect(
    page.getByRole("checkbox", { name: /I approve sharing/ }),
  ).toBeEnabled();
  const activate = page.getByRole("button", { name: "Activate Miner" });
  await expect(activate).toBeDisabled();
  await capture(page, "onboard");
  await expect(page.getByText("Estimated additional overage")).toBeHidden();
  await page.getByText("Usage estimate").click();
  await expect(page.getByText("Estimated additional overage")).toBeVisible();
  await expect(page.getByText("$18.10", { exact: true }).first()).toBeVisible();
  await capture(page, "usage-estimate");
  await expect(page.getByText("How we estimated usage")).toHaveCount(0);
  await expect(page.getByText("13,821", { exact: true })).toBeVisible();
  await expect(page.getByText("1,771", { exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: /^Default/ })).toHaveAttribute(
    "aria-pressed",
    "true",
  );
  await page.getByRole("button", { name: /Custom/ }).click();
  await page.getByLabel("Task Completion threshold").fill("0.74");
  await page.getByText("Evidence and privacy").click();
  await page.getByText("Example of shared evidence").scrollIntoViewIfNeeded();
  await capture(page, "evidence-options");
  await page.getByLabel("Tool calls and results").uncheck();
  await page.getByText("Traffic and timing").click();
  const explicitClose = page.getByRole("checkbox", {
    name: /Trust explicit session closure/,
  });
  await expect(explicitClose).not.toBeChecked();
  await explicitClose.check();
  await expect(
    page.getByLabel("Argument Correctness threshold"),
  ).toBeDisabled();
  await page.getByText("Project event cap", { exact: true }).click();
  await page.getByLabel("Events per billing period").fill("3500");
  await expect(
    page.getByRole("checkbox", {
      name: /I approve sharing.*3,500-event project cap/,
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
    req.url().endsWith("/miner/start"),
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
  await expect(
    page.getByRole("heading", { name: "Miner settings", level: 1 }),
  ).toBeVisible();
  await expect(page.locator(".mn-titlebar .mn-actions button")).toHaveText([
    "Stop Miner",
  ]);
  await expect(
    page.getByText(/Scope changes cancel queued scans/),
  ).toBeVisible();
  await expect(page.getByLabel("Task Completion threshold")).toHaveValue(
    "0.74",
  );
  await page.getByRole("button", { name: "Stop Miner" }).click();
  await page
    .getByRole("dialog")
    .getByRole("button", { name: "Stop Miner" })
    .click();
  await expect(page.getByText(/Miner is stopped/)).toBeVisible();
  await page.getByRole("button", { name: "Miner settings" }).click();
  await expect(
    page.getByRole("button", { name: "Save settings" }),
  ).toBeVisible();
  await expect(page.getByRole("button", { name: "Stop Miner" })).toHaveCount(0);
});

test("Settings keeps Stop Miner and Save settings in reach without losing a draft on cancel", async ({
  page,
}) => {
  await page.setViewportSize({ width: 1280, height: 640 });
  const calls = await visit(page, { total: 100 });
  await page.getByRole("button", { name: "Miner settings" }).click();
  const main = page.getByRole("main");
  const header = page.locator(".mn-titlebar");
  const stop = header.getByRole("button", { name: "Stop Miner" });
  const approval = page.locator(".mn-approval");
  const save = approval.getByRole("button", { name: "Save settings" });
  const note = approval.getByText(/Scope changes cancel queued scans/);
  await expect(
    approval.getByRole("checkbox", {
      name: /I approve sharing data with Gemini and accept overages up to the 25,000-event project cap/,
    }),
  ).toBeEnabled();
  await expect(save).toBeDisabled();
  const options = (await page.locator(".mn-options").boundingBox())!;
  expect(await approval.boundingBox()).toMatchObject({
    x: options.x,
    y: options.y + options.height,
    width: options.width,
  });
  await checkAccessibility(page);
  await capture(page, "settings");
  await page.getByText("Default checks", { exact: true }).click();
  await expect(note).toBeInViewport({ ratio: 1 });
  await expect(note).not.toContainText("thresholds");
  await page.getByRole("button", { name: /Custom/ }).click();
  await expect(note).toContainText(
    "New thresholds apply to saved results for free.",
  );
  const threshold = page.getByLabel("Task Completion threshold");
  await threshold.fill("0.74");
  await expect(approval.getByRole("checkbox")).toBeEnabled();
  for (const width of [1280, 390, 320]) {
    await page.setViewportSize({ width, height: 640 });
    await main.evaluate((el) => (el.scrollTop = 0));
    await expect(stop).toBeInViewport({ ratio: 1 });
    await expect(note).toBeInViewport({ ratio: 1 });
    const top = (await stop.boundingBox())!.y;
    await main.evaluate((el) => (el.scrollTop = el.scrollHeight));
    await expect(stop).toBeInViewport({ ratio: 1 });
    await expect(save).toBeInViewport({ ratio: 1 });
    expect((await stop.boundingBox())!.y).toBe(top);
    expect(
      await main.evaluate((el) => el.scrollWidth - el.clientWidth),
    ).toBeLessThan(2);
    await capture(page, "settings-scrolled-" + width);
  }
  await stop.click();
  const dialog = page.getByRole("dialog");
  await expect(dialog).toContainText("new activity only");
  await dialog.getByRole("button", { name: "Cancel" }).click();
  await expect(dialog).toBeHidden();
  await expect(stop).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(dialog).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(dialog).toBeVisible();
  await dialog.getByRole("button", { name: "Close" }).click();
  await expect(stop).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(stop).toBeFocused();
  await expect(threshold).toHaveValue("0.74");
  expect(calls).not.toContain("POST /miner/stop");
  expect(calls).not.toContain("PATCH /miner");
});

test("Settings keeps keyboard focus between the header and pending scan notice", async ({
  page,
}) => {
  await page.setViewportSize({ width: 390, height: 667 });
  await visit(page, { total: 100, pending: 2, plan: "DEVELOPMENT" });
  await page.getByRole("button", { name: "Miner settings" }).click();
  await page.getByRole("button", { name: /Custom/ }).click();
  const approval = page.locator(".mn-approval");
  await approval
    .getByRole("checkbox", {
      name: "I approve sharing selected data with Gemini and accept charges on my provider account.",
      exact: true,
    })
    .check();
  await expect(
    approval.getByRole("button", { name: "Save settings" }),
  ).toBeDisabled();
  await expect(approval.getByRole("button", { name: "Pause" })).toBeVisible();
  const checks = page.locator(".mn-check-list");
  const header = (await page.locator(".mn-titlebar").boundingBox())!;
  await checks.getByRole("checkbox").first().focus();
  for (const key of ["Tab", "Shift+Tab"]) {
    for (let i = 0; i < 10; i++) {
      await page.keyboard.press(key);
      const field = (await checks.locator(":focus").boundingBox())!;
      expect(field.y).toBeGreaterThanOrEqual(header.y + header.height);
      expect(field.y + field.height).toBeLessThanOrEqual(
        (await approval.boundingBox())!.y,
      );
    }
  }
});

test("Projects with no recent matches show only a note and can still activate", async ({
  page,
}) => {
  const estimates: unknown[] = [];
  page.on("request", (request) => {
    if (request.url().endsWith("/miner/estimate"))
      estimates.push(request.postDataJSON());
  });
  const calls = await visit(page, { active: false, example: true });
  await page.getByText("Usage estimate").click();
  const estimate = page.locator(".mn-option[open] .mn-option-body");
  await expect(estimate).toHaveText(
    "No estimate yet. No activity matched your settings in the last 7 days.",
  );
  await expect(estimate.locator("input, dl, details")).toHaveCount(0);
  await checkAccessibility(page);
  await capture(page, "no-activity");
  await page.setViewportSize({ width: 390, height: 844 });
  await capture(page, "no-activity-mobile");
  await page.setViewportSize({ width: 1440, height: 950 });
  const approval = page.getByRole("checkbox", { name: /I approve sharing/ });
  await approval.check();
  await page.getByText("Project event cap", { exact: true }).click();
  const cap = page.getByLabel("Events per billing period");
  await expect(cap).toHaveValue("10000");
  await expect(
    page.getByText(/per event above the shared allowance/),
  ).toBeVisible();
  await cap.fill("3500");
  await expect(approval).not.toBeChecked();
  await expect(approval).toBeEnabled();
  await expect(page.getByText(/Use recommended cap/)).toHaveCount(0);
  await page.getByText("Default checks", { exact: true }).click();
  const sessions = page.getByLabel(/Check settled sessions/);
  await sessions.uncheck();
  await expect(
    page.getByRole("button", { name: "Use default cap of 9,000" }),
  ).toBeVisible();
  await expect(cap).toHaveValue("3500");
  await sessions.check();
  await page.getByText("Default checks", { exact: true }).click();
  await page.getByRole("button", { name: "Use default cap of 10,000" }).click();
  await expect(cap).toHaveValue("10000");
  await expect(page.getByText(/No estimate yet/)).toBeVisible();
  await capture(page, "default-cap");
  expect(estimates.length).toBeGreaterThan(0);
  for (const request of estimates)
    expect(request).toEqual({ policy: expect.any(Object) });
  await approval.check();
  const start = page.waitForRequest((req) =>
    req.url().endsWith("/miner/start"),
  );
  await page.getByRole("button", { name: "Activate Miner" }).click();
  expect((await start).postDataJSON()).toMatchObject({
    policy: { cap: 10000, uncapped: false },
    estimate_id: "c".repeat(64),
    consent: { allow_egress: true, accept_overage: true },
  });
  await expect(page.locator(".mn-state")).toHaveText("Running");
  expect(calls).not.toContain("POST /miner/backfills");
});

test("Usage keeps the chart stable across origins and exposes backfills", async ({
  page,
}) => {
  const calls = await visit(page, { total: 100 });
  const pause = page.getByRole("button", { name: "Pause", exact: true });
  await expect(pause).toBeVisible();
  const height = (await pause.boundingBox())!.height;
  await page.getByRole("button", { name: "Miner usage" }).click();
  const heading = page.getByRole("heading", {
    name: "Usage and backfills",
    level: 1,
  });
  await expect(heading).toHaveCSS("font-size", "18px");
  await expect(
    page.getByText("Usage and backfills", { exact: true }),
  ).toHaveCount(1);
  await expect(page.locator(".mn-titlebar .mn-btn")).toHaveCount(0);
  await expect(
    page.locator(".mn-preview").getByRole("button", { name: "Pause" }),
  ).toBeVisible();
  expect((await pause.boundingBox())!.height).toBe(height);
  await expect(
    page.getByRole("button", { name: "Start backfill" }),
  ).toBeDisabled();
  const bars = page.locator(".mn-bars");
  const count = page.locator(".mn-daily-head [aria-hidden=true]");
  await page.evaluate(() => document.fonts.ready);
  const position = await bars.boundingBox();
  for (const origin of ["Live", "Backfill", "Catch-up", "All"]) {
    await page
      .getByRole("group", { name: "Usage origin" })
      .getByRole("button", { name: origin })
      .click();
    await expect(count).toHaveText(
      ["All", "Live"].includes(origin) ? "14.5K events" : "0 events",
    );
    await expect(bars).toBeVisible();
    expect(await bars.boundingBox()).toEqual(position);
  }
  await checkAccessibility(page);
  await capture(page, "usage-backfills");
  await pause.click();
  await expect(page.locator(".mn-state")).toHaveText("Paused");
  await expect(page.getByText(/Estimated 1,000 events/)).toBeVisible();
  await expect(
    page.getByRole("button", { name: "Start backfill" }),
  ).toHaveCount(0);
  await page.getByRole("button", { name: "Resume", exact: true }).click();
  await expect(page.locator(".mn-state")).toHaveText("Running");
  await expect(
    page.getByRole("button", { name: "Start backfill" }),
  ).toBeDisabled();
  await page.setViewportSize({ width: 320, height: 710 });
  for (const selector of [".mn-daily-head", ".mn-history-form"]) {
    await expect
      .poll(() =>
        page
          .locator(selector)
          .evaluate((el) => el.scrollWidth - el.clientWidth),
      )
      .toBe(0);
  }
  expect(calls).not.toContain("POST /miner/backfills");
});

test("Usage matches the explorer width and pins historical scans beside the forecast", async ({
  page,
}) => {
  await visit(page, { total: 100 });
  const workspace = page.locator(".mn-workspace");
  await expect(workspace).toBeVisible();
  const bounds = (await workspace.boundingBox())!;
  await page.getByRole("button", { name: "Miner usage" }).click();
  const back = page.getByRole("button", { name: "Back to Miner" });
  const usage = page.locator(".mn-usage .mn-options");
  const forecast = page.locator(".mn-preview");
  const history = page.locator(".mn-history");
  await expect(
    page.getByRole("checkbox", { name: /Approve up to/ }),
  ).toBeEnabled();
  const left = (await usage.boundingBox())!;
  const right = (await history.boundingBox())!;
  const below = (await forecast.boundingBox())!;
  const button = (await back.boundingBox())!;
  await expect(back).toHaveCSS("border-radius", "1px");
  await expect(back).toHaveCSS("border-color", "rgba(0, 0, 0, 0)");
  await back.hover();
  await expect(back).toHaveCSS("border-color", "rgb(75, 75, 75)");
  expect(await back.boundingBox()).toEqual(button);
  expect(left.x).toBe(bounds.x);
  expect(left.x).toBe(button.x);
  // Fractional grid tracks can round by a fraction of a CSS pixel.
  expect(right.x + right.width).toBeCloseTo(bounds.x + bounds.width, 1);
  expect(right.y).toBe(left.y);
  expect(below).toMatchObject({ x: left.x, width: left.width });
  expect(below.y).toBeGreaterThan(left.y + left.height);
  const main = page.getByRole("main");
  await main.evaluate((el) => (el.scrollTop = el.scrollHeight));
  await expect(forecast).toBeInViewport({ ratio: 1 });
  expect(await history.boundingBox()).toEqual(right);
  await capture(page, "usage-forecast");
  await page.setViewportSize({ width: 1280, height: 500 });
  const start = page.getByRole("button", { name: "Start backfill" });
  await start.scrollIntoViewIfNeeded();
  await expect(start).toBeInViewport({ ratio: 1 });
  expect((await history.boundingBox())!.y).toBe(right.y);
  await page.setViewportSize({ width: 390, height: 740 });
  await expect(history).toHaveCSS("position", "static");
  await expect
    .poll(() => history.evaluate((el) => el.scrollHeight - el.clientHeight))
    .toBe(0);
  await back.click();
  await expect(
    page.getByRole("heading", { name: "Miner", exact: true, level: 1 }),
  ).toBeVisible();
});

test("An empty live sample keeps actual usage and independent historical estimates", async ({
  page,
}) => {
  const calls = await visit(page, { example: true, total: 100 });
  const meter = page.getByRole("button", { name: "Miner usage" });
  await expect(meter).toContainText("14,518");
  await expect(meter).not.toContainText("$");
  await meter.click();
  await expect(page.locator(".mn-period strong")).toHaveText("14,518");
  const forecast = page.locator(".mn-preview");
  await expect(forecast).toContainText("No estimate yet");
  await expect(forecast.locator("details, dl, .mn-price")).toHaveCount(0);
  await capture(page, "no-activity-usage");
  await page.getByRole("button", { name: "Start UTC" }).click();
  const grid = page.getByRole("grid");
  const selected = grid.getByRole("gridcell", { selected: true });
  const day = await selected.getAttribute("data-day");
  const earlier = new Date(Date.parse(day!) - 86400000)
    .toISOString()
    .slice(0, 10);
  const estimate = page.waitForRequest(
    (r) =>
      r.url().endsWith("/miner/estimate") &&
      r.postDataJSON()?.start === earlier + "T00:00:00Z",
  );
  await selected.getByRole("button").press("ArrowLeft");
  await page.keyboard.press("Enter");
  await expect(grid).toHaveCount(0);
  expect((await estimate).postDataJSON()).toMatchObject({
    fresh: false,
    origin: "backfill",
    kind: "trace",
  });
  await expect(page.getByText(/Estimated 1,000 events/)).toBeVisible();
  await expect(
    page.getByRole("button", { name: "Start backfill" }),
  ).toBeDisabled();
  expect(calls).not.toContain("POST /miner/backfills");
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
  await expect(dialog.getByText("gemini/gemini-decision-2")).toBeVisible();
  await expect(dialog.getByText("Provider revision")).toHaveCount(0);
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
  const toggle = page.getByRole("switch", { name: "Show session paths" });
  await expect(toggle).toHaveText("Session paths");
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
  await drawer.getByRole("button", { name: "Hide adjacent turns" }).click();
  await expect(drawer.getByRole("button", { name: "Next" })).toHaveCount(0);
  await drawer.getByRole("button", { name: "Show adjacent turns" }).click();
  const next = drawer.getByRole("button", { name: "Next" });
  const forward = await next.isEnabled();
  await (
    forward ? next : drawer.getByRole("button", { name: "Previous" })
  ).click();
  await expect(drawer).toHaveAccessibleName(
    "Trace #" + (Number(id) + (forward ? 1 : -1)),
  );
  await page.keyboard.press("Escape");
  await expect(toggle).toBeChecked();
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

test("Evaluate with reasoning offers the evaluation catalog for the inspected target", async ({
  page,
}) => {
  await visit(page);
  await ready(page);
  await page.getByRole("button", { name: "Table", exact: true }).click();
  for (const [kind, count, metric, extra] of [
    ["Trace", 15, "task_completion", "coherence"],
    ["Session", 5, "conversation_completeness", "agent_reliability"],
  ] as const) {
    if (kind === "Session")
      await page.getByRole("button", { name: "Sessions", exact: true }).click();
    await expect(
      page.getByRole("heading", { name: kind + " table" }),
    ).toBeVisible();
    await page.locator(".mn-table-row").first().click();
    const drawer = page.getByRole("dialog", { name: kind + " #1" });
    await drawer
      .getByRole("button", { name: "Evaluate with reasoning" })
      .click();
    const picker = page.getByRole("group", { name: "Metrics (required)" });
    await expect(picker.getByRole("checkbox")).toHaveCount(count);
    await expect(picker.getByRole("checkbox", { name: extra })).toBeEnabled();
    const submit = page.getByRole("button", { name: "Submit", exact: true });
    await expect(submit).toBeDisabled();
    await picker.getByRole("checkbox", { name: metric }).check();
    await expect(picker.getByText(`1/${count} selected`)).toBeVisible();
    await expect(
      page.getByText("Estimated evaluation usage · 1 event", { exact: true }),
    ).toBeVisible();
    await expect(submit).toBeEnabled();
    await page.getByRole("button", { name: "Cancel", exact: true }).click();
    await drawer.getByRole("button", { name: "Close inspection" }).click();
  }
});

test("A related issue marks the inspected execution and keeps a way back to its evidence", async ({
  page,
}) => {
  await page.emulateMedia({ reducedMotion: "reduce" });
  await visit(page);
  await ready(page);
  await page.getByRole("button", { name: "Table", exact: true }).click();
  await page.locator(".mn-table-row").first().click();
  const drawer = page.getByRole("dialog", { name: "Trace #1" });
  const title = drawer.getByRole("heading", { name: "Trace #1" });
  await expect(title).toHaveCSS("font-size", "12px");
  await expect(title).toHaveCSS("font-family", /Geist Mono/);
  await expect(title.locator("..")).toHaveCSS("height", "48px");
  await expect(
    drawer.getByText("One additional event per selected metric."),
  ).toBeVisible();
  await drawer.getByRole("button", { name: /Inventory rejected/ }).click();
  await expect(drawer).toHaveCount(0);
  await expect(page.locator(".mn-map-caption")).toContainText("4.4×");
  const marker = page.locator(".mn-source-marker");
  await expect(marker).toBeInViewport();
  await expect(marker).toHaveCSS("pointer-events", "none");
  const back = page.getByRole("button", { name: "Reopen trace #1" });
  await capture(page, "related-trace");
  await back.click();
  await expect(drawer.getByText("Decision checks")).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(back).toBeFocused();
  await page.getByRole("button", { name: "All issues", exact: true }).click();
  await expect(marker).toHaveCount(0);
  await expect(back).toHaveCount(0);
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
  await drawer.getByRole("button", { name: "Hide adjacent turns" }).click();
  await expect(drawer.getByRole("button", { name: "Previous" })).toHaveCount(0);
  const show = drawer.getByRole("button", { name: "Show adjacent turns" });
  await expect(show).toHaveAttribute("aria-expanded", "false");
  await show.press("Enter");
  await expect(drawer.getByText("Turn 2", { exact: true })).toBeVisible();
  await drawer.getByRole("button", { name: "Next" }).click();
  await expect(drawer).toHaveAccessibleName("Trace #3");
  await page.keyboard.press("Escape");
  await expect(
    page.getByRole("switch", { name: "Show session paths" }),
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

test("Lasso counts abbreviate thousands and preserve exact values", async ({
  page,
}) => {
  await visit(page);
  await ready(page);
  await page.route(
    (url) => url.pathname === "/miner/selections",
    (route) =>
      route.fulfill({
        json: { total: 1234, counts: { flagged: 1000 }, expires_in: 120 },
      }),
  );
  await drawArea(page);
  const count = page.locator(".mn-area-actions strong");
  await expect(count.locator('[aria-hidden="true"]')).toHaveText(
    "1.2K selected · 1K flagged",
  );
  const exact = "1,234 selected · 1,000 flagged";
  await expect(count).toHaveAttribute("title", exact);
  await expect(count.locator(".sr-only")).toHaveText(exact);
});

test("A lasso can be cleared without resetting other filters or the camera", async ({
  page,
}) => {
  await page.emulateMedia({ reducedMotion: "reduce" });
  await visit(page);
  await ready(page);
  await chooseOption(page, "Environment", "staging");
  const count = population(12840).filter((row) => row.env === "staging").length;
  await ready(page, count);
  const lasso = page.getByRole("button", { name: "Lasso selection" });
  const outline = page.locator(".mn-outline");
  const clear = page.getByRole("button", { name: "Clear selection" });
  const caption = page.locator(".mn-map-caption");
  await page.getByRole("button", { name: "Zoom in" }).click();
  await lasso.click();
  await page.keyboard.press("Escape");
  await expect(lasso).toHaveAttribute("aria-pressed", "false");
  await expect(caption).toContainText("1.7×");

  const before = await page.locator(".mn-map").boundingBox();
  await drawArea(page);
  await expect(outline).toBeVisible();
  const head = page.locator(".mn-visual-head");
  await expect(head).toContainText("selected");
  for (const name of ["Isolate selection", "Clear selection"]) {
    const action = head.getByRole("button", { name });
    await expect(action).toHaveCSS("color", "rgb(239, 180, 38)");
    await expect(action).toBeInViewport({ ratio: 1 });
  }
  expect(await page.locator(".mn-map").boundingBox()).toEqual(before);
  await capture(page, "lasso-clear");
  await page.getByRole("button", { name: "Table", exact: true }).click();
  await expect(head).toContainText("Trace table");
  await expect(
    head.getByRole("button", { name: "Clear selection" }),
  ).toBeVisible();
  await page.getByRole("button", { name: "Map", exact: true }).click();
  await ready(page, count);
  await clear.click();
  await expect(outline).toHaveCount(0);
  await expect(caption).toContainText("1.7×");
  await drawArea(page);
  await expect(outline).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(outline).toHaveCount(0);
  await expect(clear).toHaveCount(0);
  await expect(caption).toContainText("1.7×");

  await page.getByRole("button", { name: "Fit population" }).click();
  await drawArea(page);
  await page.getByRole("button", { name: "Isolate selection" }).click();
  await expect(page.getByText(/Selected area ·/)).toBeVisible();
  await expect(page.locator(".mn-map")).toBeFocused();
  await page.keyboard.press("Escape");
  await ready(page, count);
  await expect(outline).toHaveCount(0);
  await expect(page.getByRole("combobox", { name: "Environment" })).toHaveText(
    "staging",
  );
});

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
  await expect(page.getByText(/Live area ·/)).toBeVisible();
  const clear = page.getByRole("button", { name: "Clear selection" });
  await expect(clear).toBeVisible();
  // The renderer can briefly have an empty index while changing snapshots.
  // Wait for the selected population the server actually returned.
  const response = await request.response();
  expect(response?.ok()).toBe(true);
  const { total: n } = await response!.json();
  expect(n).toBeGreaterThan(50);
  expect(n).toBeLessThan(12840);
  await ready(page, n);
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
  expect(calls.filter((c) => c === "POST /miner/selections")).toHaveLength(2);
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
  await page.getByRole("button", { name: "Reset", exact: true }).click();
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
  await page.getByRole("button", { name: "Reset", exact: true }).click();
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
  const menu = page.getByRole("combobox", { name: "Compare by" });
  const view = page.getByRole("group", { name: "View", exact: true });
  const menuBox = (await menu.boundingBox())!;
  const viewBox = (await view.boundingBox())!;
  expect(viewBox.x - (menuBox.x + menuBox.width)).toBeCloseTo(8);
  const label = page.locator(".mn-cohort-summary").first();
  const counts = label.locator('[aria-hidden="true"]');
  await expect(counts).toHaveText(
    "197 flagged · 2.5K assessed / 2.6K eligible",
  );
  await expect(label.locator("b")).toHaveCSS(
    "font-size",
    await counts.evaluate((el) => getComputedStyle(el).fontSize),
  );
  await capture(page, "compare");
  await label.locator("[tabindex]").focus();
  await expect(page.getByRole("tooltip")).toHaveText(
    "197 flagged · 2,510 assessed / 2,568 eligible",
  );
  await page.keyboard.press("Escape");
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

test("Limited usage shows the cap once and blocks historical scans", async ({
  page,
}) => {
  const calls = await visit(page, { limited: true });
  await expect(page.getByText(/Project cap reached/)).toBeVisible();
  await page.getByRole("button", { name: "Miner usage" }).click();
  await expect(page.locator(".mn-period")).toHaveText("25,000 / 25,000 events");
  await expect(page.locator(".mn-usage .miner-subtotal")).toHaveCount(0);
  await expect(
    page.getByText(/Each completed scan counts as one event/),
  ).toHaveCount(0);
  await capture(page, "usage");
  await expect(
    page.getByRole("button", { name: "Start backfill" }),
  ).toHaveCount(0);
  await expect(
    page.getByText(/Resume Miner before authorizing history/),
  ).toBeVisible();
  expect(calls).not.toContain("POST /miner/backfills");
  await page.getByRole("button", { name: "Change cap" }).last().click();
  await expect(page.getByLabel("Events per billing period")).toBeVisible();
});

test("Hobby blocks Miner and prevents requests for project data", async ({
  page,
}) => {
  const calls = await visit(page, { plan: "HOBBY" });
  await expect(page.getByText("Unlock Miner")).toBeVisible();
  await expect(page.getByRole("link", { name: "View plans" })).toHaveAttribute(
    "href",
    /settings\/plans$/,
  );
  expect(calls.every((c) => c === "GET /miner")).toBeTruthy();
  await expect(page.locator("canvas")).toHaveCount(0);
});

test("Accessibility with no flags and narrow layouts", async ({ page }) => {
  await visit(page, { passing: true, total: 400 });
  await ready(page, 400);
  await expect(page.getByText("No flags in this view")).toBeVisible();
  await checkAccessibility(page);
  for (const [width, height] of [
    [1194, 834],
    [820, 980],
    [390, 844],
    [320, 670],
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
  await page.getByRole("switch", { name: "Show session paths" }).click();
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
      await page.getByRole("switch", { name: "Show session paths" }).click();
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

test("Project switcher keeps focus without a mouse outline and shows keyboard focus", async ({
  page,
}) => {
  await visit(page, { active: false });
  const trigger = page
    .locator("aside")
    .getByRole("button", { name: "travel-assistant" });
  const menu = page.getByRole("menu");
  const home = page.locator("aside").getByRole("link", { name: "Home" });

  await trigger.click();
  await expect(menu).toBeVisible();
  // The modal menu intercepts clicks outside it, including at the trigger.
  await page.mouse.down();
  await page.mouse.up();
  await expect(menu).toBeHidden();
  await expect(trigger).toBeFocused();
  await expect(trigger).toHaveCSS("outline-style", "none");

  await page.keyboard.press("Tab");
  await expect(home).toBeFocused();
  await page.keyboard.press("Shift+Tab");
  await expect(trigger).toBeFocused();
  await expect(trigger).not.toHaveCSS("outline-style", "none");
  await page.keyboard.press("Enter");
  await expect(menu).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(trigger).toBeFocused();
  await expect(trigger).not.toHaveCSS("outline-style", "none");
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
  await expect(
    page.locator("aside").getByRole("button", { name: "inventory-agent" }),
  ).toBeVisible();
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
  await page.route((url) => url.pathname === "/miner", blocked);
  await page.route((url) => url.pathname === "/miner/session-links", blocked);
  await page.getByRole("switch", { name: "Show session paths" }).click();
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
  await page.setViewportSize({ width: 1100, height: 720 });
  const calls = await visit(page);
  await page.getByRole("button", { name: "Miner usage" }).click();
  await expect(page.locator(".mn-history").getByRole("checkbox")).toHaveCount(
    1,
  );
  const confirm = page.getByRole("checkbox", { name: /Approve up to/ });
  await confirm.check();
  const start = page.getByRole("button", { name: "Start backfill" });
  await expect(start).toBeEnabled();
  await page.getByRole("button", { name: "Include rescans" }).click();
  await expect(confirm).not.toBeChecked();
  await expect(confirm).toHaveAccessibleName(
    "Approve up to 1,000 events. Rescans count.",
  );
  const note = page.locator(".mn-history .mn-check span");
  await page.evaluate(() => document.fonts.ready);
  expect(
    await note.evaluate(
      (el) => el.clientHeight / parseFloat(getComputedStyle(el).lineHeight),
    ),
  ).toBe(1);
  await expect(start).toBeDisabled();
  await confirm.check();
  await chooseOption(page, "Scope", "Sessions");
  await expect(confirm).not.toBeChecked();
  await confirm.check();
  await page.getByLabel("Event limit").fill("0");
  await expect(confirm).toBeDisabled();
  await expect(start).toBeDisabled();
  await page.getByLabel("Event limit").fill("120");
  await expect(
    page.getByText(/Estimated 120 events · \$0.00 additional overage/),
  ).toBeVisible();
  await expect(confirm).not.toBeChecked();
  await confirm.check();
  expect(calls).not.toContain("POST /miner/backfills");
  const req = page.waitForRequest(
    (r) => r.method() === "POST" && r.url().endsWith("/backfills"),
  );
  await start.click();
  expect((await req).postDataJSON()).toMatchObject({
    origin: "backfill",
    fresh: true,
    kind: "session",
    accepted: true,
    estimate_id: "c".repeat(64),
    event_limit: 120,
  });
  await expect(page.getByText(/backfill · session · queued/)).toBeVisible();
  await expect(confirm).not.toBeChecked();
  await page.getByRole("button", { name: "Cancel", exact: true }).click();
  await expect(page.getByText(/backfill · session · cancelled/)).toBeVisible();
});

test("History keeps last gap approval separate from a custom window", async ({
  page,
}) => {
  const calls = await visit(page, { gap: true, total: 100 });
  await page.getByRole("button", { name: "Miner usage" }).click();
  const confirm = page.getByRole("checkbox", { name: /Approve up to/ });
  await confirm.check();
  await expect(
    page.getByRole("button", { name: "Start catch-up" }),
  ).toBeEnabled();
  await page.getByRole("button", { name: "Custom window" }).click();
  await expect(confirm).not.toBeChecked();
  await expect(
    page.getByRole("button", { name: "Start backfill" }),
  ).toBeDisabled();
  await page.getByRole("button", { name: "Last gap" }).click();
  await expect(confirm).not.toBeChecked();
  expect(calls).not.toContain("POST /miner/backfills");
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
  expect(calls.filter((c) => c === "POST /miner/viewport")).toHaveLength(1);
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
  await chooseOption(page, "Scoring version", /^Policy 2 /);
  const model = page
    .locator(".mn-filters")
    .getByText("gemini/gemini-decision-2 · visible-4");
  await model.scrollIntoViewIfNeeded();
  await expect(model).toBeInViewport();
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
    const failed = trackMinerErrors(page);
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
    await expect(page.locator(".mn-period strong")).toHaveText("22");
    await page
      .locator("aside")
      .getByRole("button", { name: "travel-assistant" })
      .click();
    await page.getByText("inventory-agent", { exact: true }).click();
    await expect(
      page.locator("aside").getByRole("button", { name: "inventory-agent" }),
    ).toBeVisible();
    const activate = page.getByRole("button", { name: "Activate Miner" });
    await expect(activate.or(page.locator(".mn-state"))).toBeVisible();
    if (await activate.isVisible()) {
      await page.getByText("Usage estimate").click();
      await expect(
        page.getByText(/No activity matched your settings in the last 7 days/),
      ).toBeVisible();
      await page.getByText("Project event cap", { exact: true }).click();
      await page.getByLabel("Events per billing period").fill("3500");
      await expect(
        page.getByRole("checkbox", {
          name: /I approve sharing.*3,500-event project cap/,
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
      await expect(page.locator(".mn-period strong")).toHaveText("1", {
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
  const inbox = page.getByRole("region", { name: "Issue inbox" });
  await expect(inbox.locator(".mn-footnote")).toHaveCount(0);
  const row = inbox.locator(".mn-issue-row").first();
  await expect(row).toHaveAccessibleDescription(
    /A trace can appear in multiple issues/,
  );
  await expect(row.getByTitle(/Affected \/ eligible/)).toBeVisible();
  await chooseOption(page, "Issue inbox filter", "High severity");
  await expect(page.locator(".mn-issue-row")).toHaveCount(1);
  await chooseOption(page, "Issue inbox filter", "Rare severe");
  await expect(page.getByText("No matching issues")).toBeVisible();
  await expect(inbox.locator(".mn-footnote")).toContainText(
    "one affected target",
  );
  await expect(page.getByText("No flags in this view")).toHaveCount(0);
  await page.getByRole("button", { name: "Show all issues" }).click();
  await expect(page.locator(".mn-issue-row").nth(1)).toBeVisible();
  await ready(page, 3200);
});

test("Worker availability and shared contract limits are explicit", async ({
  page,
}) => {
  await visit(page, { active: false, rate: 720, dispatch: "worker_offline" });
  await expect(page.getByText(/No Miner worker has reported/)).toBeVisible();
  await page.getByRole("button", { name: /Custom/ }).click();
  await page.getByText("Traffic and timing").click();
  const rpm = page.getByLabel("Requests per minute");
  await expect(rpm).toHaveValue("720");
  await page
    .getByRole("checkbox", { name: /Trust explicit session closure/ })
    .scrollIntoViewIfNeeded();
  await capture(page, "timing");
  await expect(rpm).toHaveAttribute("max", "720");
  await expect(page.getByText(/Projects share up to 720/)).toContainText(
    "1,000,000 input tokens",
  );
  await rpm.fill("721");
  await expect(
    page.getByRole("button", { name: "Activate Miner" }),
  ).toBeDisabled();
  await rpm.fill("425");
  await expect(
    page.getByRole("checkbox", { name: /I approve sharing/ }),
  ).toBeEnabled();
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
  await expect(dialog.getByRole("navigation")).toHaveCount(0);
  for (const name of ["Decision checks", "Provenance", "Evidence"]) {
    const section = dialog.getByRole("heading", { name, exact: true });
    await section.scrollIntoViewIfNeeded();
    await expect(section).toBeInViewport();
    await expect(
      dialog.getByRole("button", { name: "Close inspection" }),
    ).toBeInViewport();
  }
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
    const failed = trackMinerErrors(page);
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
        name: "Show session paths",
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
    const rows = page.locator(".mn-issue-row");
    await chooseOption(page, "Issue inbox filter", "Rare severe");
    await expect(rows.filter({ hasText: "Access denied" })).toHaveCount(1);
    await chooseOption(page, "Issue inbox filter", "By impact");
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
    await expect(page.locator(".mn-period strong")).toBeVisible();
    await expect(page.getByLabel("Traces per period")).toHaveCount(0);
    await capture(page, "journeys-usage");
    expect(failed).toEqual([]);
    expect(
      calls.filter(
        (c) =>
          !c.startsWith("GET") &&
          !c.endsWith("/viewport") &&
          c !== "POST /miner/estimate",
      ),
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
  await expect(page.locator(".mn-audit")).not.toContainText("no charge");
  await review.press("Enter");
  await expect(
    page.getByRole("option", { name: "All executions" }),
  ).toBeFocused();
  await capture(page, "review-menu");
  await page.getByRole("option", { name: "Passed checks" }).click();
  await expect(review).toBeFocused();
  const grid = page.getByRole("grid");
  await expect(grid).toHaveAttribute("aria-rowcount", "26");
  const summary = page.locator(".mn-audit [aria-live]");
  await expect(summary).toContainText("25 of");
  const sample = await summary.getAttribute("title");
  await page.getByRole("button", { name: "Resample" }).click();
  await expect(summary).toHaveAttribute("title", /seed /);
  await expect(summary).not.toHaveAttribute("title", sample!);
  await chooseOption(page, "Review sample", "Conflicting outcomes");
  await expect(page.locator(".mn-audit")).toContainText("miner.outcome");
  await expect(grid).toHaveAttribute("aria-rowcount", "26");
  await grid.press("ArrowDown");
  await capture(page, "audit");
  await checkAccessibility(page);
  await grid.press("Enter");
  await expect(page.getByRole("dialog")).toHaveAccessibleName(/Trace #/);
  await page.keyboard.press("Escape");
  await chooseOption(page, "Review sample", "Local signals");
  await expect(page.getByText(/No matches in this view/)).toBeVisible();
  await chooseOption(page, "Review sample", "All executions");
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
  expect(calls.filter((c) => c.startsWith("PATCH "))).toEqual(["PATCH /miner"]);
  expect(calls).not.toContain("POST /miner/resume");
  await resume.click();
  await expect(
    page.getByRole("button", { name: "Pause", exact: true }),
  ).toBeVisible();
  expect(calls).toContain("POST /miner/resume");
});

test("Compare equal UTC periods, keep exact workflow filters and drill into an earlier issue", async ({
  page,
}) => {
  const requests: URL[] = [];
  page.on("request", (r) => {
    const u = new URL(r.url());
    if (u.pathname.includes("/miner/overview")) requests.push(u);
  });
  await page.emulateMedia({ reducedMotion: "reduce" });
  await visit(page);
  await ready(page);
  const range = page.getByRole("button", { name: /Time range/ });
  await range.click();
  await page.getByRole("button", { name: "Last 24 hours" }).click();
  await page.getByRole("button", { name: "Compare", exact: true }).click();
  await expect(
    page.getByRole("combobox", { name: "Release", exact: true }),
  ).toHaveCount(0);
  await chooseOption(page, "Compare by", "Previous period");
  await expect(
    page.getByRole("combobox", { name: "Release", exact: true }),
  ).toBeVisible();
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
  expect(calls).not.toContain("POST /miner/viewport");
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
    const failed = trackMinerErrors(page);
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
      name: "Show session paths",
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
    await expect(canvas).toHaveAttribute("data-segments", "0");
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
