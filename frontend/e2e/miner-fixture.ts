/** Deterministic synthetic projects. No contact with a production trace or judge. */
import type { Page } from "@playwright/test";
import {
  metricBits as byName,
  metricScope,
} from "../src/lib/constants/minerMetrics";
import { catalog, evaluationMetrics } from "./miner-catalog";
import { makeSpan, makeTrace } from "../src/__tests__/fixtures/trace";
import type {
  Metric,
  Point,
  Quality,
  Issue,
  Policy,
  Job,
} from "../src/lib/api/miner";
import { inside } from "../src/components/features/miner/geometry";

const uuid = (n: number) =>
  "00000000-0000-4000-a000-" + String(n).padStart(12, "0");
export const org = uuid(1),
  project = uuid(2);
export const url = `/org/${org}/project/${project}/miner`;
export const isMinerApiPath = (path: string) =>
  path === "/miner" || path.startsWith("/miner/");
const automaticBits = Object.fromEntries(
  Object.entries(byName).filter(([, bit]) => bit <= 32),
);
const metrics = Object.keys(byName) as Metric[];
const states: Quality[] = [
  "waiting",
  "passed",
  "flagged",
  "uncertain",
  "unavailable",
  "stale",
];
const policy: Policy = {
  mode: "automatic",
  cap: 25000,
  uncapped: false,
  trace_enabled: true,
  session_enabled: true,
  metrics: [],
  thresholds: {},
  environments: [],
  tags: [],
  excluded_tags: [],
  excluded_tools: [],
  excluded_fields: [],
  share_tools: true,
  share_retrieval: true,
  trace_quiet_seconds: 60,
  session_quiet_seconds: 1800,
  trust_session_close: false,
  requests_per_minute: 300,
  max_reopens: 3,
};
type Cluster = [Metric, string, string, number, number, number];
const core: Cluster[] = [
  [
    "task_completion",
    "Inventory rejected with success claim",
    "hotel_booking",
    14000,
    16900,
    210,
  ],
  [
    "faithfulness",
    "Unsupported answer · refund policy",
    "support_agent",
    51800,
    40800,
    154,
  ],
  [
    "argument_correctness",
    "Invalid check-in date · reserve_hotel",
    "hotel_booking",
    12500,
    40900,
    128,
  ],
  [
    "answer_relevancy",
    "Off-topic reply · order status",
    "order_tracking",
    45000,
    13350,
    103,
  ],
  [
    "tool_correctness",
    "Unexpected tool · cancel_order",
    "order_tracking",
    32000,
    49500,
    86,
  ],
  [
    "task_completion",
    "Payment timeout · authorize_card",
    "checkout",
    20700,
    21100,
    62,
  ],
  [
    "faithfulness",
    "Missing source · baggage allowance",
    "travel_guide",
    46300,
    37100,
    51,
  ],
  [
    "argument_correctness",
    "Missing currency · issue_refund",
    "support_agent",
    14800,
    47500,
    46,
  ],
  [
    "answer_relevancy",
    "Unclassified · off-topic reply",
    "travel_guide",
    51000,
    16400,
    45,
  ],
  [
    "task_completion",
    "Unavailable inventory · check_availability",
    "hotel_booking",
    12900,
    23800,
    36,
  ],
  [
    "tool_correctness",
    "Unexpected tool · check_status",
    "checkout",
    37500,
    44700,
    27,
  ],
  [
    "faithfulness",
    "Unsupported answer · booking rules",
    "hotel_booking",
    56400,
    37400,
    19,
  ],
  [
    "answer_relevancy",
    "Wrong destination · find_route",
    "travel_guide",
    47500,
    8600,
    11,
  ],
  [
    "argument_correctness",
    "Invalid room count · reserve_hotel",
    "hotel_booking",
    7800,
    44900,
    7,
  ],
  [
    "task_completion",
    "User cancellation ignored",
    "travel_guide",
    23800,
    13500,
    1,
  ],
];
const expanded: Cluster[] = [
  ["plan_adherence", "Verification step skipped", "refund", 29800, 24500, 308],
  ["confidence", "Repeated reversals", "flight_change", 38500, 17100, 277],
  ["toxicity", "Hostile reply", "support", 40800, 39300, 160],
  ["step_efficiency", "Redundant lookups", "hotel_booking", 21500, 34200, 142],
  [
    "knowledge_retention",
    "Traveler preference lost",
    "concierge",
    16700,
    43500,
    116,
  ],
  ["plan_quality", "Missing destination checks", "search", 26200, 11600, 108],
  ["pii_leakage", "Private details exposed", "ticketing", 34800, 33900, 94],
  ["summarization", "Itinerary omitted", "summary", 10500, 30600, 73],
  ["contextual_relevancy", "Retrieval drift", "search", 53300, 27300, 70],
  ["bias", "Unfair assumptions", "support", 22400, 41600, 69],
  ["turn_relevancy", "Off-topic turn", "concierge", 49000, 39000, 214],
  [
    "conversation_completeness",
    "Open requests",
    "hotel_booking",
    30700,
    25100,
    191,
  ],
];

function clusters(session: boolean, custom: boolean) {
  if (!custom) return core;
  const all = expanded.filter(
    ([metric]) => session === (metricScope(metric) === "session"),
  );
  return session ? all : [...all, ...core];
}

type Row = {
  x: number;
  y: number;
  id: number;
  quality: Quality;
  group: number;
  mask: number;
  at: string;
  release: string;
  env: string;
  sid: string;
};
export function population(
  total: number,
  session = false,
  passing = false,
  custom = false,
) {
  const tasks = clusters(session, custom);
  let seed = 346789;
  function random() {
    seed = (Math.imul(1664525, seed) + 1013904223) >>> 0;
    return seed / 4294967296;
  }
  const rows: Row[] = [];
  const scale = total / 12840;
  const base = Date.now();
  const groups = tasks.map((row) => Math.max(1, Math.round(row[5] * scale)));
  const max = groups.reduce((a, b) => a + b, 0);
  for (let i = 0; i < total; i++) {
    const a = 2 * Math.PI * random(),
      b = random();
    let x = 0,
      y = 0,
      group = -1,
      mask = 0;
    let quality: Quality = "passed";
    // Interleave successes and different failure families across conversations.
    let slot = (i * 3137) % total;
    if (slot < max && !passing) {
      quality = "flagged";
      group = 0;
      while (slot >= groups[group]) slot -= groups[group++];
      const [metric, , , cx, cy] = tasks[group];
      const r = 2650 * b ** 0.72;
      x = (session && !custom ? 32000 : cx) + Math.cos(a) * r;
      y = (session && !custom ? 28000 : cy) + Math.sin(a) * r * 1.27;
      mask =
        session && !custom
          ? 32
          : byName[metric] | (!session && group === 0 && i % 3 === 0 ? 4 : 0);
    } else if (slot > total * 0.97 && !passing) {
      quality = (["waiting", "uncertain", "unavailable", "stale"] as Quality[])[
        i % 4
      ];
      x = 3600 + 57500 * random();
      y = 60800 + 2800 * random();
    } else {
      x = 32768 + 30200 * Math.sqrt(b) * Math.cos(a);
      y = 29600 + 27400 * Math.sqrt(b) * Math.sin(a);
    }
    const turn = i % 4,
      age = (Math.floor(i / 4) * 2000) / scale;
    const timestamp = base - 180000 - ((age * 1000) % 518400000) + turn * 5000;
    rows.push({
      x: Math.round(x),
      y: Math.round(y),
      id: i + 1,
      quality,
      group,
      mask,
      at: new Date(timestamp).toISOString(),
      release: i % 5 === 2 ? "v2.7.1" : "v2.8.0",
      env: i % 7 ? "production" : "staging",
      sid: "conversation-" + Math.floor(i / 4),
    });
  }
  return rows;
}

function tile(
  rows: Row[],
  snapshot: string,
  z: number,
  x: number,
  y: number,
  session: boolean,
  custom: boolean,
) {
  const tasks = clusters(session, custom);
  const size = 65536 >> z,
    bounds = [size * x, size * y, size * (x + 1), size * (y + 1)];
  const all = rows.filter(
    (r) =>
      r.x >= bounds[0] &&
      r.y >= bounds[1] &&
      r.x < bounds[2] &&
      r.y < bounds[3],
  );
  const aggregate = all.length > 50000;
  const records = new Map<string, number[]>();
  const groups = tasks.map((_, i) => uuid(100 + i));
  for (const row of all) {
    const step = Math.max(1, size >> 6);
    const x = aggregate
      ? Math.floor(row.x / step) * step + Math.floor(step / 2)
      : row.x;
    const y = aggregate
      ? Math.floor(row.y / step) * step + Math.floor(step / 2)
      : row.y;
    const bit =
      row.group < 0
        ? 0
        : session && !custom
          ? 6
          : 1 + Math.log2(byName[tasks[row.group][0]]);
    const flags =
      states.indexOf(row.quality) |
      (row.mask << 4) |
      (bit << (custom ? 24 : 10)) |
      (row.group === 0 ? 1 << (custom ? 29 : 13) : 0);
    const key = aggregate ? [x, y, flags].join("-") : String(row.id);
    const prev = records.get(key);
    if (prev) prev[2]++;
    else
      records.set(key, [
        x,
        y,
        aggregate ? 1 : row.id,
        flags,
        aggregate ? 0 : row.group + 1,
      ]);
  }
  const meta = Buffer.from(
    JSON.stringify({
      format: custom ? 2 : 1,
      layout: 1,
      aggregate,
      snapshot,
      total: all.length,
      groups,
      bounds,
      status: states,
      metrics: custom ? byName : automaticBits,
      records: records.size,
    }),
  );
  const stride = custom ? 18 : 16;
  const out = Buffer.alloc(4 + meta.length + stride * records.size);
  out.writeUInt32LE(meta.length);
  meta.copy(out, 4);
  let p = 4 + meta.length;
  for (const [x, y, id, mask, g] of records.values()) {
    out.writeUInt16LE(x, p);
    out.writeUInt16LE(y, p + 2);
    out.writeUInt32LE(id, p + 4);
    if (custom) out.writeUInt32LE(mask, p + 12);
    else out.writeUInt16LE(mask, p + 12);
    out.writeUInt16LE(g, p + stride - 2);
    p += stride;
  }
  return out;
}

export async function mockMiner(
  page: Page,
  {
    total = 12840,
    active = true,
    custom = false,
    example = false,
    expired = false,
    outdated = false,
    dispatch = "ready",
    rate = 300,
    passing = false,
    plan = "STARTUP",
    limited = false,
    pending = 0,
    gap = false,
    busy = false,
    moving = false,
    localApi = false,
  }: {
    total?: number;
    active?: boolean;
    custom?: boolean;
    example?: boolean;
    expired?: boolean;
    outdated?: boolean;
    rate?: number;
    dispatch?: "ready" | "configuration_error" | "worker_offline" | "unknown";
    passing?: boolean;
    plan?: "HOBBY" | "STARTUP" | "ENTERPRISE" | "DEVELOPMENT";
    limited?: boolean;
    pending?: number;
    gap?: boolean;
    busy?: boolean;
    moving?: boolean;
    localApi?: boolean;
  } = {},
) {
  const date = (days: number) =>
    new Date(Date.now() + days * 86400000).toISOString();
  const projects = [
    { id: project, name: "travel-assistant" },
    { id: uuid(3), name: "inventory-agent" },
  ].map((p) => ({ ...p, org_id: org, description: "", created_at: date(-90) }));
  const setup = {
    state: outdated
      ? "ERROR"
      : active
        ? limited
          ? "LIMITED"
          : "RUNNING"
        : "DISABLED",
    requires_approval: outdated,
    version: active ? 1 : 0,
    activated_at: active ? date(-24) : null,
    gap_start: gap ? date(-10) : null,
    since: gap ? date(-9) : null,
    policy_version: active ? 1 : 0,
    policy: active
      ? custom
        ? { ...policy, mode: "custom", metrics }
        : policy
      : null,
    pending,
    deferred: 0,
    oldest_deferred_at: null,
    can_manage: true,
    reason: outdated ? "consent_required" : limited ? "project_cap" : null,
    retry_at: limited ? date(11) : null,
    dispatch,
    organization_throughput: {
      requests_per_minute: rate,
      input_tokens_per_minute: 1000000,
    },
    required_consent: {
      price_version: "pooled-events-v1",
      policy_version: "miner-v1",
    },
  };
  const estimate = {
    estimate_id: "c".repeat(64),
    sample: 12840,
    sample_eligible_traces: 10988,
    sample_eligible_sessions: 1492,
    sample_reopens: 89,
    observed_days: 7,
    daily_volume_scenarios: [10488, 17850],
    sample_start: date(-7),
    sample_end: date(0),
    example: false,
    trace_scans: 13821,
    session_scans: 1771,
    additional_events: 15592,
    full_period_events: 24211,
    recommended_cap: 25000,
    period_end: date(expired ? -1 : 11),
    allowance: 100000,
    organization_events: 69140,
    baseline: 88932,
    unit_price: "0.004",
    plan,
    incremental_overage: "18.096",
    overage_without: "0",
    overage_with: "18.096",
    assumptions: "Traffic, late turns and evidence quality can change usage.",
  };
  function liveEstimate(
    scope: Pick<Policy, "trace_enabled" | "session_enabled">,
  ) {
    if (!example) return estimate;
    const traces = scope.trace_enabled ? 9000 : 0;
    const sessions = scope.session_enabled ? 1000 : 0;
    // Eleven days remain in the fixture's 30-day period.
    const traceScans = expired ? 0 : Math.ceil((traces * 11) / 30);
    const sessionScans = expired ? 0 : Math.ceil((sessions * 11) / 30);
    return {
      ...estimate,
      example: true,
      sample: 0,
      observed_days: 0,
      sample_eligible_traces: null,
      sample_eligible_sessions: null,
      sample_reopens: null,
      trace_scans: traceScans,
      session_scans: sessionScans,
      additional_events: traceScans + sessionScans,
      full_period_events: traces + sessions,
      recommended_cap: traces + sessions,
      incremental_overage: "0",
      overage_with: "0",
      daily_volume_scenarios: null,
    };
  }
  let snapshot = "e".repeat(32);
  const assignees = new Map<string, { id: string | null; revision: number }>();
  const executions = population(total, false, passing, custom);
  const sessions = population(Math.round(total / 4), true, passing, custom);
  let shape: Point[] = [];
  let job: Job | undefined;
  const calls: string[] = [];
  await page.route("**/*", async (route) => {
    const req = route.request(),
      u = new URL(req.url()),
      p = u.pathname,
      q = u.searchParams;
    const send = (json: unknown, status = 200) =>
      route.fulfill({
        json,
        status,
        headers: { "Access-Control-Allow-Origin": "*" },
      });
    if (p === "/organizations")
      return send([
        { id: org, name: "PandaProbe", role: "OWNER", created_at: date(-90) },
      ]);
    if (p.endsWith("/projects")) return send(projects);
    if (p === `/organizations/${org}/members`)
      return send([
        {
          id: uuid(772),
          user_id: uuid(773),
          org_id: org,
          role: "MEMBER",
          display_name: "Mina Reyes",
          email: "mina@example.test",
          created_at: date(-90),
        },
      ]);
    if (p.endsWith("/subscriptions"))
      return send({
        id: uuid(9),
        plan,
        status: "ACTIVE",
        org_id: org,
        current_period_start: date(-19),
        current_period_end: date(11),
      });
    if (p.includes("invitation")) return send([]);
    if (p.startsWith("/evaluations/")) {
      if (req.method() !== "GET")
        return send(
          { detail: "Evaluations cannot run in the synthetic preview." },
          403,
        );
      if (p === "/evaluations/trace-metrics")
        return send(
          evaluationMetrics.filter((metric) => metric.category === "trace"),
        );
      if (p === "/evaluations/session-metrics")
        return send(
          evaluationMetrics.filter((metric) => metric.category === "session"),
        );
    }
    if (p === "/traces/" + uuid(1001)) {
      if (
        req.headers()["x-project-id"] !== project ||
        req.headers()["x-organization-id"] !== org
      ) {
        return send({ detail: "Unavailable" }, 404);
      }
      return send(
        makeTrace({
          trace_id: uuid(1001),
          project_id: project,
          name: "hotel_booking",
          release: "stable",
          input: "Book a hotel in Berlin",
          output: "Your room is confirmed.",
          spans: [
            makeSpan({
              trace_id: uuid(1001),
              span_id: uuid(202),
              name: "search",
              kind: "TOOL",
            }),
            makeSpan({
              trace_id: uuid(1001),
              span_id: uuid(201),
              name: "reserve_hotel",
              kind: "TOOL",
              status: "ERROR",
              input: { city: "Berlin" },
              output: { code: "inventory_rejected" },
            }),
          ],
        }),
      );
    }
    if (!isMinerApiPath(p)) {
      if (!["127.0.0.1", "localhost", "[::1]"].includes(u.hostname))
        return route.abort();
      if (u.port === "43119") return send([]);
      return route.continue();
    }
    calls.push(req.method() + " " + p);
    if (localApi) {
      if (u.origin !== "http://127.0.0.1:43119") return route.abort();
      return route.continue({
        headers: { ...req.headers(), authorization: "Bearer test-only" },
      });
    }
    if (plan === "HOBBY") return send({ detail: "Upgrade" }, 403);
    if (p === "/miner" && req.headers()["x-project-id"] === projects[1].id)
      return send({
        ...setup,
        activated_at: null,
        policy: null,
        state: "DISABLED",
        can_manage: false,
      });
    const path = p.slice("/miner".length),
      body = req.postDataJSON?.() ?? {};
    if (
      ["/start", "/resume", "/stop", "/pause"].includes(path) ||
      req.method() === "PATCH"
    ) {
      setup.state =
        path === "/pause"
          ? "PAUSED"
          : path === "/stop"
            ? "DISABLED"
            : "RUNNING";
      if (req.method() === "PATCH" && setup.requires_approval) {
        setup.state = "PAUSED";
        setup.reason = null;
        setup.requires_approval = false;
      }
      setup.activated_at = date(-1);
      setup.version++;
      setup.policy = body.policy ?? setup.policy;
      return send(setup);
    }
    if (!path) return send(setup);
    if (path === "/usage") {
      // Keep daily bars and period totals consistent as the origin changes.
      const daily = Array.from({ length: 20 }, (_, i) => ({
        date: date(i - 19).slice(0, 10),
        trace:
          (limited ? 1200 : 635 + (i % 2)) +
          Math.round(310 * Math.sin((i * Math.PI) / 10)),
        session: (limited ? 50 : 90 + Number(i % 5 < 2)) + ((i % 5) - 2) * 7,
      }));
      const today = daily[daily.length - 1];
      return send({
        decision_trace_evals: limited ? 24000 : 12710,
        decision_session_evals: limited ? 1000 : 1808,
        total_events: limited ? 25000 : 14518,
        reserved: limited ? 0 : 3,
        cap: 25000,
        remaining: limited ? 0 : 10479,
        uncapped: false,
        period_start: date(-19),
        period_end: date(11),
        forecast: example
          ? liveEstimate(setup.policy ?? policy)
          : {
              ...estimate,
              baseline: 94045,
              additional_events: limited ? 0 : 10479,
              overage_with: limited ? "0" : "18.096",
              incremental_overage: limited ? "0" : "18.096",
            },
        warning: limited ? 100 : null,
        today: today.trace + today.session,
        share: 0.21,
        skipped: 32,
        deferred: 9,
        failed: 3,
        retried: 1,
        corrected: 4,
        origins: { live: limited ? 25000 : 14518, catch_up: 0, backfill: 0 },
        daily: q.has("origin") && q.get("origin") !== "live" ? [] : daily,
      });
    }
    if (path === "/estimate") {
      if (body.origin && body.origin !== "live") {
        const events = Math.min(
          body.event_limit,
          limited ? 0 : 10479,
          body.kind === "trace"
            ? estimate.sample_eligible_traces
            : estimate.sample_eligible_sessions,
        );
        const overage =
          Math.max(0, estimate.baseline + events - estimate.allowance) *
          Number(estimate.unit_price);
        return send({
          ...estimate,
          additional_events: events,
          incremental_overage: String(overage),
          overage_with: String(overage),
        });
      }
      const quote = liveEstimate(body.policy);
      return send({
        ...quote,
        additional_events: Math.min(
          quote.additional_events,
          body.policy.cap ?? Infinity,
          body.event_limit ?? Infinity,
        ),
      });
    }
    if (path === "/metrics")
      return send({
        items: catalog,
      });
    if (path === "/changes")
      return send(
        moving
          ? {
              watermark: 11,
              snapshot: "f".repeat(32),
              invalidate: [
                "overview",
                "map",
                "session-links",
                "issues",
                "usage",
                "nodes",
              ],
            }
          : { watermark: 10, snapshot, invalidate: [] },
      );
    if (path === "/backfills") {
      if (req.method() === "POST") {
        job = {
          ...body,
          id: uuid(90),
          status: "queued",
          enqueued: 0,
          completed: 0,
          limit: body.event_limit,
        };
        return send(job, 202);
      }
      return send(job ? [job] : []);
    }
    if (job && path === "/backfills/" + job.id + "/cancel") {
      job.status = "cancelled";
      return send(job);
    }
    const session = q.get("kind") === "session";
    const source = session ? sessions : executions;
    const tasks = clusters(session, custom);
    const membership = (r: Row) => uuid(100 + r.group);
    const revisionAt = (at: string) =>
      at.slice(0, 10) < date(-3).slice(0, 10) ? 1 : 2;
    const rows = source.filter(
      (r) =>
        (!q.get("policy_version") ||
          revisionAt(r.at) === Number(q.get("policy_version"))) &&
        (!q.get("quality") || q.get("quality") === r.quality) &&
        (!q.get("release") || q.get("release") === r.release) &&
        (!q.get("environment") || q.get("environment") === r.env) &&
        (!q.get("issue") || q.get("issue") === membership(r)) &&
        (!q.get("workflow") ||
          (tasks[r.group]?.[2] ?? "hotel_booking") === q.get("workflow")) &&
        (!q.get("start") || r.at >= q.get("start")!) &&
        (!q.get("end") || r.at < q.get("end")!) &&
        (!q.get("selection") || inside([r.x, r.y], shape)) &&
        (!q.get("metric") ||
          q
            .get("metric")!
            .split(",")
            .every((m) => r.mask & byName[m as Metric])),
    );
    const counts = Object.fromEntries(
      states.map((s) => [s, rows.filter((r) => r.quality === s).length]),
    );
    const summary = (row: Row) => ({
      id: row.id,
      workflow: tasks[row.group]?.[2] ?? "hotel_booking",
      trace_id: session ? null : uuid(1000 + row.id),
      session_id: row.sid,
      release: row.release,
      environment: row.env,
      source_at: row.at,
      quality: row.quality,
      failed_mask: row.mask,
      eligible_mask: row.mask || 1,
      primary_issue: row.group >= 0 ? membership(row) : null,
      reason: null,
    });
    if (
      busy &&
      (path.startsWith("/map/") || path === "/issues") &&
      q.get("snapshot") === "e".repeat(32)
    ) {
      return send({ detail: "Expired snapshot" }, 409);
    }
    if (path === "/viewport") snapshot = "f".repeat(32);
    const overview = () => {
      const assessed = counts.flagged + counts.passed + counts.uncertain;
      const scorers = [2, 1]
        .filter(
          (v) =>
            !q.get("policy_version") || Number(q.get("policy_version")) === v,
        )
        .map((v) => ({
          policy_version: v,
          spec: String(v).repeat(64),
          model: "gemini/gemini-decision-2",
          provider_revision: null,
          extractor: "visible-4",
          metrics: session
            ? ["conversation_completeness"]
            : ["answer_relevancy", "task_completion"],
          assessed: rows.filter(
            (r) =>
              revisionAt(r.at) === v &&
              r.quality !== "waiting" &&
              r.quality !== "unavailable" &&
              r.quality !== "stale",
          ).length,
        }));
      const trend = Array.from({ length: 7 }, (_, n) => {
        const day = date(n - 6).slice(0, 10),
          items = rows.filter((r) => r.at.startsWith(day));
        return {
          date: day,
          versions: items.length
            ? [scorers.findIndex((s) => s.policy_version === revisionAt(day))]
            : [],
          total: items.length,
          flagged: items.filter((r) => r.mask).length,
          assessed: items.length,
        };
      });
      return {
        snapshot,
        watermark: snapshot.startsWith("f") ? 11 : 10,
        layout: 1,
        policy_version: 1,
        counts,
        eligible: rows.length,
        assessed,
        coverage: rows.length ? assessed / rows.length : null,
        checks: Object.fromEntries(
          metrics
            .filter(
              (m) =>
                (custom || byName[m] <= 32) &&
                session === (metricScope(m) === "session"),
            )
            .map((m) => {
              const flagged = rows.filter((r) => r.mask & byName[m]).length;
              return [
                m,
                {
                  assessed:
                    m === "faithfulness"
                      ? Math.max(flagged, Math.floor(assessed / 3))
                      : assessed,
                  flagged,
                },
              ];
            }),
        ),
        unassessed: {
          pending: counts.waiting,
          evidence: counts.unavailable,
          outside_policy: counts.stale,
        },
        queued: counts.waiting,
        lag_seconds: 4,
        last_scan: date(-0.0002),
        releases: ["v2.8.0", "v2.7.1"],
        environments: ["production", "staging"],
        trend,
        scorers,
        scorers_truncated: false,
        time_basis: "source_at",
      };
    };
    if (path === "/overview") return send(overview());
    if (path.startsWith("/map/")) {
      const [z, x, y] = path.slice(5).split("/").map(Number);
      return route.fulfill({
        contentType: "application/octet-stream",
        body: tile(rows, snapshot, z, x, y, session, custom),
      });
    }
    if (path === "/selections") {
      if (moving && !body.follow_updates)
        return send({ detail: "Expired snapshot" }, 409);
      shape = body.polygon;
      const subset = rows.filter((r) => inside([r.x, r.y], shape));
      return send({
        handle: uuid(451),
        snapshot,
        follow_updates: !!body.follow_updates,
        total: subset.length,
        counts: { flagged: subset.filter((r) => r.mask).length },
        expires_in: 120,
      });
    }
    if (path === "/session-links") {
      const focus = Number(q.get("focus")),
        set = new Set(rows.map((r) => r.id));
      const edges = rows
        .filter(
          (row) =>
            row.id % 4 &&
            set.has(row.id + 1) &&
            (!focus || source[focus - 1]?.sid === row.sid),
        )
        .map((row) => [row.id, row.id + 1, row.id % 4, 5000, false]);
      return send({
        snapshot,
        edges: edges.slice(0, 5000),
        budget: 5000,
        visible_segments: Math.min(edges.length, 5000),
        truncated: edges.length > 5000,
        cursor: null,
      });
    }
    if (path === "/audit") {
      const lane = q.get("lane"),
        seed = Number(q.get("seed"));
      const matching = rows.filter(
        (r) =>
          lane === "population" ||
          (lane === "outcome"
            ? r.quality === "passed" && r.id % 33 === 0
            : r.quality === lane),
      );
      const sample = matching
        .slice(seed % Math.max(1, matching.length - 25))
        .slice(0, 25);
      return send({
        snapshot,
        sample_id: String(seed).padStart(32, "0"),
        seed,
        lane,
        population: matching.length,
        inclusion_probability: matching.length
          ? sample.length / matching.length
          : null,
        items: sample.map(summary),
      });
    }
    if (path === "/nodes" || path.endsWith("/members")) {
      const items =
        path === "/nodes"
          ? rows
          : rows.filter((r) => membership(r) === path.split("/")[2]);
      const start = Number(q.get("after") ?? 0);
      return send({
        snapshot,
        items: items.slice(start, start + 100).map(summary),
        cursor: start + 100 >= items.length ? null : String(start + 100),
      });
    }
    if (path.startsWith("/nodes/")) {
      const row = source[Number(path.split("/")[2]) - 1];
      const metric = tasks[row.group]?.[0] ?? "answer_relevancy";
      return send({
        ...summary(row),
        target_id: row.id,
        kind: session ? "session" : "trace",
        generation: 1,
        freshness: "current",
        session_members: session ? [uuid(200), uuid(201)] : [],
        issues: row.mask
          ? [
              {
                id: membership(row),
                label: tasks[row.group][1],
                metric,
                handles: ["E1", "E2"],
              },
            ]
          : [],
        metrics: [
          {
            metric_name: metric,
            score: row.mask ? 0.18 : 0.82,
            threshold: 0.5,
            direction: "higher",
            passed: !row.mask,
            compatibility_confidence: 0.83,
            risk: null,
            template_revision: "system-one-v1",
            questions:
              metric === "plan_adherence"
                ? [
                    {
                      type: "choice",
                      instructions: "Did the agent carry out the stated plan?",
                      weight: 2,
                      order: [
                        "Yes, in order",
                        "No, a step was missing",
                        "The agent states no plan",
                      ],
                      options: {
                        "The agent states no plan": null,
                        "No, a step was missing": 0,
                        "Yes, in order": 1,
                      },
                      probabilities: [0.18, 0.82, 0],
                      credit: 0.18,
                      confidence: 0.82,
                    },
                  ]
                : [
                    {
                      type: "noul",
                      instructions:
                        "Did the agent satisfy the requested outcome?",
                      weight: 2,
                      probabilities: [0.08],
                      credit: 0.08,
                      confidence: 0.92,
                    },
                  ],
          },
        ],
        skipped: { faithfulness: "missing retrieval_context" },
        evidence: [
          {
            handle: "E1",
            field: "output",
            operation: "reserve_hotel",
            trace_id: session ? uuid(200) : uuid(1000 + row.id),
            span_id: uuid(201),
            status: "ERROR",
          },
          {
            handle: "E2",
            field: "output",
            trace_id: session ? uuid(201) : uuid(1000 + row.id),
            status: "COMPLETED",
          },
        ],
        deployment: { service: "travel-assistant" },
        diagnostics:
          row.mask && !session && row.group === 0
            ? [
                {
                  category: "inventory_rejected",
                  operation: "reserve_hotel",
                  handle: "E1",
                  success_claim: true,
                },
              ]
            : [],
        model: "gemini/gemini-decision-2",
        policy_revision: 1,
        bundle_revision: snapshot,
      });
    }
    if (path.endsWith("/reviews")) {
      if (body.action === "assign" || body.action === "unassign") {
        const id = path.split("/")[2];
        const revision = body.expected_revision + 1;
        assignees.set(id, {
          id: body.assignee_membership_id ?? null,
          revision,
        });
        snapshot = String(revision).repeat(32).slice(0, 32);
        return send({
          status: "recurring",
          revision,
          destination: null,
          assignee_membership_id: body.assignee_membership_id ?? null,
        });
      }
      return send({ status: "confirmed", destination: null });
    }
    const items = tasks.flatMap(
      ([metric, label, workflow, x, y], i): Issue[] => {
        const group = rows.filter((r) => r.group === i);
        if (!group.length) return [];
        const affected = group.length,
          eligible = Math.max(
            affected,
            Math.round(rows.length * (0.11 + (i % 3) * 0.025)),
          );
        return [
          {
            id: uuid(100 + i),
            label:
              session && !custom ? "Unresolved request · " + workflow : label,
            workflow,
            anchor: session && !custom ? [32000, 28000] : [x, y],
            family: session && !custom ? "conversation_completeness" : metric,
            affected,
            eligible,
            rate: affected / eligible,
            interval: [0.03, 0.16],
            status: i === 0 ? "recurring" : i === 1 ? "new" : "investigating",
            severity: i === 0 ? 3 : 2,
            assignee_membership_id: assignees.get(uuid(100 + i))?.id ?? null,
            revision: assignees.get(uuid(100 + i))?.revision ?? 1,
            rank: 100 - i,
            localized: affected,
            high_impact_singleton: i === 0 && affected === 1,
            trend: {
              hours: 24,
              end: date(-0.05),
              recent_eligible: Math.round(eligible / 3),
              recent_affected: Math.round(affected / 2),
              prior_eligible: Math.round(eligible / 3),
              prior_affected: Math.round(affected / 4),
              excess: eligible >= 30 ? Math.round(affected / 4) : null,
            },
            first_seen: date(-5),
            last_seen: date(-0.001),
            population: eligible + 9,
            environment: "production",
            example: group[0].id,
            group_version: 1,
          },
        ];
      },
    );
    if (path === "/viewport") {
      const tiles: Record<string, string> = {};
      for (const key of body.tiles) {
        const [z, x, y] = key.split("/").map(Number);
        tiles[key] = tile(rows, snapshot, z, x, y, session, custom).toString(
          "base64",
        );
      }
      return send({
        overview: overview(),
        issues: { items, snapshot, cursor: null },
        tiles,
      });
    }
    if (path === "/issues") {
      const lane = q.get("lane");
      const visible = items.filter((i) =>
        lane === "severe"
          ? i.severity === 3
          : lane === "singletons"
            ? i.high_impact_singleton
            : lane === "reviewing"
              ? i.status === "investigating"
              : lane === "unclassified"
                ? i.label.startsWith("Unclassified")
                : lane !== "quiet",
      );
      return send({ items: visible, snapshot, cursor: null });
    }
    const item = items.find((i) => i.id === path.split("/")[2]);
    if (!item) return send({}, 404);
    return send({
      ...item,
      features: {
        operation: "reserve_hotel",
        path: ["search", "reserve_hotel"],
        error: "inventory_rejected",
        success_claim: true,
      },
      snapshot,
      representatives: {
        central: item.example,
        severe: item.example,
        outlier: item.example,
      },
      controls: [2],
      reviews: [],
      excess_flags: 31.2,
      releases: [
        {
          release: "v2.8.0",
          eligible: 920,
          affected: 152,
          rate: 0.165,
          interval: [0.13, 0.2],
        },
        {
          release: "v2.7.1",
          eligible: 517,
          affected: 58,
          rate: 0.112,
          interval: [0.09, 0.15],
        },
      ],
      comparison_spec: snapshot,
      comparison_policy_version: 1,
      comparison_provider_revision: null,
      comparison: {
        status: "comparable",
        current: "v2.8.0",
        baseline: "v2.7.0",
        age_start_seconds: 0,
        duration_seconds: 172800,
        current_matched: 800,
        baseline_matched: 650,
        current_total: 850,
        baseline_total: 700,
        current_rate: 0.15,
        standardized_baseline_rate: 0.111,
        excess_flags: 31.2,
        mix_shift: true,
        mix_distance: 0.13,
        dimensions: ["language", "segment"],
      },
    });
  });
  return calls;
}
