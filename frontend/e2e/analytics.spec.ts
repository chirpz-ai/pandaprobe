import { expect, test } from "@playwright/test";

test("scrolling through Analytics ends at the last charts without moving the page", async ({
  page,
}) => {
  await page.route("**/organizations", (route) =>
    route.fulfill({ json: [{ id: "org", name: "Team", role: "OWNER" }] }),
  );
  await page.route("**/organizations/org/projects", (route) =>
    route.fulfill({ json: [{ id: "project", org_id: "org", name: "Demo" }] }),
  );
  await page.route("**/me/invitations", (route) => route.fulfill({ json: [] }));
  await page.route("**/traces/analytics/heatmap?*", (route) =>
    route.fulfill({ json: [{ hour_of_week: 12, count: 12 }] }),
  );
  await page.route("**/evaluations/analytics/**", (route) => {
    const score = {
      metric_name: "coherence",
      avg_score: 0.8,
      min_score: 0.8,
      max_score: 0.8,
      median_score: 0.8,
      success_count: 1,
      failed_count: 0,
      latest_score_at: null,
    };
    return route.fulfill({
      json: route.request().url().includes("/summary?") ? [score] : [],
    });
  });
  await page.route("**/traces/analytics?*", (route) => {
    const params = new URL(route.request().url()).searchParams;
    const volume = {
      bucket: params.get("started_after"),
      trace_count: 12,
      error_count: 1,
      avg_latency_ms: 200,
      p50_latency_ms: 150,
      p90_latency_ms: 500,
      p99_latency_ms: 900,
    };
    return route.fulfill({
      json: params.get("metric") === "volume" ? [volume] : [],
    });
  });

  await page.goto("/org/org/project/project/analytics");
  await expect(
    page.getByRole("slider", { name: "P99 minus P50 latency" }),
  ).toBeVisible();
  await expect(
    page.getByRole("region", { name: "Selected metric coherence" }),
  ).toBeVisible();
  await expect(
    page.getByRole("slider", { name: "Activity by weekday and hour UTC" }),
  ).toHaveAttribute("aria-valuetext", "Mon · 12:00 UTC · 12 traces");

  // Check both the two-column layout and the stacked charts.
  for (const width of [1440, 900]) {
    await page.setViewportSize({ width, height: 720 });
    const main = page.getByRole("main");
    await main.evaluate((el) => (el.scrollTop = el.scrollHeight));
    await expect(
      page.getByRole("region", { name: "Token mix" }),
    ).toBeInViewport();
    const overflow = await page
      .locator("html")
      .evaluate((el) => el.scrollHeight - el.clientHeight);
    expect(overflow, `extra page height at ${width}px wide`).toBe(0);
  }
});
