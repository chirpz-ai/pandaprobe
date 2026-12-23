import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { TextDecoder } from "node:util";
import {
  MinerSubtotal,
  MINER_USAGE_NOTE,
} from "@/components/features/miner/MinerSubtotal";
import { nearest, type Scene } from "@/components/features/miner/canvas";
import { contours } from "@/components/features/miner/contours";
import {
  decodeTile,
  fitArea,
  footprint,
  groupScale,
  densityLayer,
  hit,
  indexPoints,
  issuePoints,
  project,
  zoomAt,
  tilesFor,
  HOME,
  WORLD,
  inside,
} from "@/components/features/miner/geometry";
import {
  backgroundPaths,
  pathFor,
  segments,
} from "@/components/features/miner/paths";
import { MapLabels } from "@/components/features/miner/MapLabels";
import {
  scorerFilter,
  Timeline,
} from "@/components/features/miner/ExploreControls";
import type { Issue, Point, Scorer } from "@/lib/api/miner";
import { metricBits } from "@/lib/constants/minerMetrics";

// Core Python tile_bytes v1, including a handle greater than UINT32_MAX.
const encoded =
  "XgEAAHsiYWdncmVnYXRlIjpmYWxzZSwiYm91bmRzIjpbMCwwLDY1NTM2LDY1NTM2XSwiZm9ybWF0IjoxLCJncm91cHMiOlsiaG90ZWwiXSwibGF5b3V0IjoxLCJtZXRyaWNzIjp7ImFuc3dlcl9yZWxldmFuY3kiOjEsImFyZ3VtZW50X2NvcnJlY3RuZXNzIjo0LCJjb252ZXJzYXRpb25fY29tcGxldGVuZXNzIjozMiwiZmFpdGhmdWxuZXNzIjo4LCJ0YXNrX2NvbXBsZXRpb24iOjIsInRvb2xfY29ycmVjdG5lc3MiOjE2fSwicmVjb3JkcyI6Mywic25hcHNob3QiOiJhbHBoYSIsInN0YXR1cyI6WyJ3YWl0aW5nIiwicGFzc2VkIiwiZmxhZ2dlZCIsInVuY2VydGFpbiIsInVuYXZhaWxhYmxlIiwic3RhbGUiXSwidG90YWwiOjN90gToBAEAAAABAAAAYigBAIYB4wAfAAAAAAAAAAAAAAB2AbEDAgAAAAAAAAABAAAA";
const bytes = () => Uint8Array.from(Buffer.from(encoded, "base64")).buffer;
function decode(data = bytes(), snapshot = "alpha", tile = "0/0/0") {
  return decodeTile(data, snapshot, tile);
}
beforeAll(() => {
  Object.assign(globalThis, { TextDecoder });
});

// Emitted by Python tile_bytes v2, both high session bits and a severe flag.
const wide = () =>
  Uint8Array.from(
    Buffer.from(
      "dgIAAHsiYWdncmVnYXRlIjpmYWxzZSwiYm91bmRzIjpbMCwwLDY1NTM2LDY1NTM2XSwiZm9ybWF0IjoyLCJncm91cHMiOlsibGVhcm5lciIsIm1lbW9yeSJdLCJsYXlvdXQiOjEsIm1ldHJpY3MiOnsiYW5zd2VyX3JlbGV2YW5jeSI6MSwiYXJndW1lbnRfY29ycmVjdG5lc3MiOjQsImJpYXMiOjEwMjQsImNvbmZpZGVuY2UiOjE2Mzg0LCJjb250ZXh0dWFsX3JlbGV2YW5jeSI6MTI4LCJjb252ZXJzYXRpb25fY29tcGxldGVuZXNzIjozMiwiZmFpdGhmdWxuZXNzIjo4LCJrbm93bGVkZ2VfcmV0ZW50aW9uIjozMjc2OCwicGlpX2xlYWthZ2UiOjQwOTYsInBsYW5fYWRoZXJlbmNlIjo1MTIsInBsYW5fcXVhbGl0eSI6MjU2LCJzdGVwX2VmZmljaWVuY3kiOjY0LCJzdW1tYXJpemF0aW9uIjo4MTkyLCJ0YXNrX2NvbXBsZXRpb24iOjIsInRvb2xfY29ycmVjdG5lc3MiOjE2LCJ0b3hpY2l0eSI6MjA0OCwidHVybl9yZWxldmFuY3kiOjY1NTM2fSwicmVjb3JkcyI6Miwic2Vjb25kYXJ5Ijp7fSwic2Vjb25kYXJ5X3RydW5jYXRlZCI6ZmFsc2UsInNuYXBzaG90IjoiYWxwaGEiLCJzdGF0dXMiOlsid2FpdGluZyIsInBhc3NlZCIsImZsYWdnZWQiLCJ1bmNlcnRhaW4iLCJ1bmF2YWlsYWJsZSIsInN0YWxlIl0sInRvdGFsIjoyfQoACwB7AAAAAAAAAAIAGDEBABQAFQDqAAAAAAAAAAIACBACAA==",
      "base64",
    ),
  ).buffer;

describe("Miner scoring versions", () => {
  const scorer: Scorer = {
    model: "gemini/gemini-decision-2",
    provider_revision: null,
    policy_version: 1,
    spec: "a".repeat(64),
    extractor: "visible-10",
    metrics: ["answer_relevancy"],
    assessed: 1,
  };

  it("distinguishes an unreported revision from all revisions", () => {
    expect(scorerFilter(scorer)).toStrictEqual({
      spec: scorer.spec,
      policy_version: 1,
      provider_revision: "",
    });
    expect(scorerFilter().provider_revision).toBeUndefined();
    expect(
      scorerFilter({ ...scorer, provider_revision: "reported" })
        .provider_revision,
    ).toBe("reported");
  });

  it("marks model and provider changes independently of the applicable questions", () => {
    const scorers = [
      scorer,
      { ...scorer, spec: "b".repeat(64) },
      { ...scorer, provider_revision: "reported" },
      { ...scorer, provider_revision: "reported", model: "another-model" },
    ];
    render(
      <Timeline
        scorers={scorers}
        steps={scorers.map((_, i) => ({
          date: `2026-12-0${i + 1}`,
          versions: [i],
          flagged: 0,
          total: 1,
          assessed: 1,
        }))}
        step={null}
        play={false}
        seek={jest.fn()}
        toggle={jest.fn()}
      />,
    );
    expect(
      screen.getAllByRole("button", { name: /Scoring changed/ }),
    ).toHaveLength(2);
  });
});

describe("Miner visual projection", () => {
  it("retains wide failure masks and the primary family independently of severity", () => {
    const tile = decode(wide());
    expect(tile.header.metrics).toEqual(metricBits);
    expect(hit(tile, 0)).toMatchObject({
      mask: 98304,
      metric: "turn_relevancy",
      quality: "flagged",
      severe: true,
      value: 123,
      issue: "learner",
    });
    expect(hit(tile, 1)).toMatchObject({
      mask: 32768,
      metric: "knowledge_retention",
      severe: false,
      value: 234,
    });
    expect(
      contours([tile])
        .map((c) => c.metric)
        .sort(),
    ).toEqual(["knowledge_retention", "turn_relevancy"]);
  });
  it("rejects reserved bits, unknown status or metric bits, and mismatched record strides", () => {
    for (const flags of [0xc0000000, 1 << 23, 0xf, 31 << 24]) {
      const data = wide();
      const buf = new DataView(data);
      const offset = 4 + buf.getUint32(0, true) + 12;
      buf.setUint32(offset, flags, true);
      expect(() => decode(data)).toThrow("Invalid or stale Miner tile");
    }
    expect(() => decode(wide().slice(0, -4))).toThrow(
      "Invalid or stale Miner tile",
    );
  });
  it("centers an isolated area with room for its boundary on wide and narrow maps", () => {
    const path: Point[] = [
      [1234, 1000],
      [9600, 1000],
      [9600, 6800],
      [1234, 6800],
    ];
    const camera = fitArea(path);
    expect(camera.zoom).toBeGreaterThan(2);
    for (const size of [
      { width: 900, height: 480 },
      { width: 350, height: 540 },
    ]) {
      const { pixel } = project(camera, size);
      expect(pixel([5417, 3900])).toEqual([size.width / 2, size.height / 2]);
      for (const point of path) {
        const [x, y] = pixel(point);
        expect(Math.min(x, size.width - x)).toBeGreaterThanOrEqual(
          size.width * 0.1,
        );
        expect(Math.min(y, size.height - y)).toBeGreaterThanOrEqual(
          size.height * 0.1,
        );
      }
    }
    expect(
      fitArea([
        [0, 0],
        [0, 0],
        [0, 0],
      ]).zoom,
    ).toBe(10);
    expect(fitArea([])).toEqual(HOME);
  });
  it("keeps 40k isolated flags distinct while fitting the whole issue and restores full marks when zoomed", () => {
    const group = new Map<number, Point>();
    for (let i = 0; i < 40000; i++)
      group.set(i, [6500 + (i % 200) * 15, 11000 + Math.floor(i / 200) * 15]);
    const { camera, spacing } = footprint(group.values());
    expect(camera.zoom).toBeGreaterThan(4);
    const size = { width: 830, height: 400 };
    const p = project(camera, size);
    const scale = groupScale(2, spacing, p.xScale, p.yScale);
    expect(scale * 2.26).toBeLessThan(1.3);
    expect(scale * 2.26).toBeGreaterThan(0.75);
    expect(groupScale(2, spacing, p.xScale * 8, p.yScale * 8)).toBe(2);
    expect(groupScale(2, footprint([[1, 3]]).spacing, p.xScale, p.yScale)).toBe(
      2,
    );
    expect(groupScale(2, 0, p.xScale, p.yScale)).toBeGreaterThan(0);
  });
  it("gives the selected issue the only label over a shared trace", async () => {
    const onIssue = jest.fn();
    const active = {
      id: "B",
      label: "Incorrect parameters",
      status: "recurring",
      family: "argument_correctness",
      affected: 22,
      anchor: [1000, 1000],
      focus_position: [HOME.x, HOME.y],
    } as Issue;
    const common = {
      issues: [
        {
          ...active,
          id: "A",
          label: "Inventory rejected",
          family: "task_completion" as const,
        },
        active,
        {
          ...active,
          id: "C",
          label: "Wrong argument",
          focus_position: [HOME.x + 10, HOME.y + 20] as Point,
        },
      ],
      onIssue,
      onFamily: jest.fn(),
      showLabels: true,
      tiles: [],
      size: { width: 720, height: 480 },
    };
    const { rerender } = render(
      <MapLabels {...common} camera={{ ...HOME, zoom: 2.15 }} hover="B" />,
    );
    expect(screen.getAllByRole("button")).toHaveLength(1);
    const target = screen.getByRole("button", {
      name: /Incorrect parameters.*22 affected/,
    });
    expect(Number.parseFloat(target.style.top)).toBeLessThanOrEqual(
      480 / 2 - 24,
    );
    await userEvent.setup().click(target);
    expect(onIssue).toHaveBeenCalledWith(active);
    rerender(<MapLabels {...common} camera={{ ...HOME, zoom: 8 }} hover="A" />);
    const switched = screen.getByRole("button", { name: /Inventory rejected/ });
    expect(Number.parseFloat(switched.style.top)).toBeGreaterThanOrEqual(
      480 / 2 - 124,
    );
  });
  it("highlights sparse secondary issues without adding or duplicating a trace", () => {
    const id = "00000000-0000-0000-0000-000000000001";
    function secondary(indices: number[]) {
      const raw = Buffer.from(bytes());
      const offset = raw.readUInt32LE(0) + 4;
      const body = Buffer.from(
        JSON.stringify({
          ...JSON.parse(raw.subarray(4, offset).toString()),
          secondary: { [id]: indices },
        }),
      );
      const length = Buffer.alloc(4);
      length.writeUInt32LE(body.length);
      return decode(
        Uint8Array.from(Buffer.concat([length, body, raw.subarray(offset)]))
          .buffer,
      );
    }
    const tile = secondary([0]);
    expect(issuePoints([tile], id)).toEqual([[1234, 1256]]);
    expect(issuePoints([tile], "hotel")).toEqual([[1234, 1256]]);
    expect(indexPoints([tile]).size).toBe(3);
    for (const indices of [[0, 0], [-1], [3], [1, 0], [0.5]])
      expect(() => secondary(indices)).toThrow();
  });
  it("reads compact data without confusing pending work with a pass", () => {
    const tile = decode();
    expect(hit(tile, 0)).toMatchObject({
      x: 1234,
      y: 1256,
      value: 4294967297,
      quality: "flagged",
      severe: true,
      mask: 6,
      metric: "task_completion",
      issue: "hotel",
    });
    expect(hit(tile, 1).quality).toBe("waiting");
    expect(hit(tile, 2).quality).toBe("passed");
    expect(contours([tile])).toMatchObject([
      { metric: "task_completion", count: 1, paths: [] },
    ]);
    expect(indexPoints([tile]).size).toBe(3);
  });
  it("picks the nearest projected mark ahead of a connector, within a screen-pixel tolerance", () => {
    const tile = decode();
    tile.positions.set([10000, 18000, 35000, 18000, 35500, 18000]);
    const edge = {
      a: [10000, 18000],
      b: [35000, 18000],
      edge: [1, 2, 1, 500, false],
    } as const;
    const scene: Scene = {
      focus: false,
      dim: false,
      rings: [],
      paths: [{ a: [...edge.a], b: [...edge.b], edge: [...edge.edge] }],
      points: [
        {
          tile,
          radiusScale: 1.5,
          data: {
            length: 3,
            attributes: {
              getPosition: { value: tile.positions, size: 2 },
              getRadius: { value: new Float32Array([1, 1, 1]), size: 1 },
              getFillColor: {
                value: new Uint8Array(12),
                size: 4,
                normalized: true,
              },
              getLineColor: {
                value: new Uint8Array(12),
                size: 4,
                normalized: true,
              },
              getLineWidth: { value: new Float32Array(3), size: 1 },
            },
          },
        },
      ],
    };
    for (const zoom of [0, 1.4, 2.7]) {
      const p = project({ ...HOME, zoom }, { width: 700, height: 450 });
      expect(nearest(scene, p, p.pixel([35001, 18000]))).toMatchObject({
        index: 1,
      });
      expect(nearest(scene, p, p.pixel([35499, 18000]))).toMatchObject({
        index: 2,
      });
      const [x, y] = p.pixel([20000, 18000]);
      expect(nearest(scene, p, [x, y + 3])).toEqual({ edge });
      expect(nearest(scene, p, [x, y + 5])).toBeUndefined();
      expect(nearest(scene, p, p.pixel([99000, 18000]))).toBeUndefined();
    }
  });
  it("rejects torn, stale and misplaced tiles and unsafe handles", () => {
    const source = bytes();
    expect(() => decode(source, "beta")).toThrow();
    expect(() => decode(source, "alpha", "1/0/0")).toThrow();
    expect(() => decode(source.slice(0, -1))).toThrow();
    const p = source.byteLength - 48;
    const buf = new DataView(source);
    buf.setUint32(p + 8, 1 << 22, true);
    expect(() => decode(source)).toThrow();
    buf.setUint32(p + 8, 0, true);
    buf.setUint16(p + 12, 15, true);
    expect(() => decode(source)).toThrow();
    buf.setUint16(p + 12, 1, true);
    buf.setUint16(p + 14, 2, true);
    expect(() => decode(source)).toThrow();
  });
  it("weights density by execution count, never treats counts as handles", () => {
    const t = decode();
    t.header.aggregate = true;
    t.values[0] = 94013;
    const [region] = contours([t]);
    expect(region.count).toBe(94013);
    expect(region.paths[0]).toMatch(/^M/);
    expect(region.paths.join("")).not.toContain("NaN");
    expect(indexPoints([t]).size).toBe(0);
  });
  it("preserves a severe singleton sharing a cell with common passes", () => {
    const t = decode();
    t.header.aggregate = true;
    t.positions.set([420, 600, 420, 600, 420, 600]);
    t.values.set([1, 400, 900]);
    const bins = densityLayer(t);
    expect(bins.header.records).toBe(1);
    expect(hit(bins, 0)).toMatchObject({
      severe: true,
      quality: "flagged",
      bin: { total: 1301, counts: { flagged: 1, waiting: 400, passed: 900 } },
    });
  });
  it("keeps zoom centered on the pointer and every tile inside the world", () => {
    const size = { width: 901, height: 472 };
    const a: Point = [26954, 41184];
    const p = project(HOME, size);
    const zoom = project(zoomAt(HOME, a, 2), size);
    for (const i of [0, 1]) {
      expect(p.world(p.pixel(a))[i]).toBeCloseTo(a[i]);
      expect(zoom.pixel(a)[i]).toBeCloseTo(p.pixel(a)[i]);
    }
    expect(tilesFor(50000, 2, zoom.bounds)).toEqual(["0/0/0"]);
    const keys = tilesFor(1000000, 2, zoom.bounds);
    expect(keys.length).toBeLessThanOrEqual(9);
    expect(keys.every((k) => /^2\/[0-3]\/[0-3]$/.test(k))).toBe(true);
    expect(tilesFor(50001, 1, [0, 0, WORLD, WORLD])).toHaveLength(4);
    expect(
      inside(a, [
        [0, 0],
        [50000, 0],
        [50000, 60000],
        [0, 60000],
      ]),
    ).toBe(true);
  });
  it("highlights the entire connected path, breaks it at hidden members and caps only background clutter", () => {
    const index = new Map<number, Point>([
      [1, [10, 10]],
      [2, [20, 20]],
      [3, [30, 5]],
      [4, [30, 100]],
    ]);
    const edges = segments(
      [
        [2, 3, 2, 500, true],
        [1, 2, 1, 500, false],
        [3, 4, 3, 200, false],
      ],
      index,
    );
    expect(pathFor(2, edges).map((l) => l.edge[0])).toEqual([1, 2, 3]);
    expect(backgroundPaths(edges, 500, 380, 1, 1)).toHaveLength(3);
    expect(backgroundPaths(edges, 500, 380, 5000, 5000)).toHaveLength(1);
    index.delete(2);
    const visible = segments(
      edges.map((e) => e.edge),
      index,
    );
    expect(visible).toHaveLength(1);
    expect(pathFor(1, visible)).toEqual([]);
    expect(pathFor(4, visible)[0].edge[0]).toBe(3);
  });
});

describe("Miner usage", () => {
  it("counts each kind once and shows the product explanation while collapsed", async () => {
    const user = userEvent.setup();
    const { container } = render(<MinerSubtotal traces={3} sessions={1} />);
    expect(screen.getByText("4 events")).toBeVisible();
    expect(screen.getByText(MINER_USAGE_NOTE)).toBeVisible();
    expect(screen.getByText("Decision trace evaluations")).not.toBeVisible();
    await user.click(container.querySelector("summary")!);
    expect(screen.getByText("Decision trace evaluations")).toBeVisible();
    expect(screen.getByText("3")).toBeVisible();
    expect(screen.getByText("1")).toBeVisible();
  });
  it("keeps decision usage from other sources out of the Miner breakdown", async () => {
    const user = userEvent.setup();
    const { container } = render(
      <MinerSubtotal
        traces={12}
        sessions={6}
        total={15}
        pooledTotal={34}
        projects={[
          {
            project_id: "private",
            name: "Bookings",
            traces: 11,
            trace_evals: 2,
            session_evals: 3,
            decision_trace_evals: 10,
            decision_session_evals: 5,
            miner_events: 15,
          },
        ]}
      />,
    );
    await user.click(container.querySelector("summary")!);
    expect(screen.getByText("15 events")).toBeVisible();
    expect(screen.getByText("10")).toBeVisible();
    expect(screen.getByText("5")).toBeVisible();
    expect(screen.getByText("Other decision evaluations · 3")).toBeVisible();
    expect(screen.queryByText(/earlier events/)).toBeNull();
  });

  it("uses the source subtotal on Home without exposing the project list", async () => {
    const user = userEvent.setup();
    const { container } = render(
      <MinerSubtotal
        traces={11}
        sessions={4}
        total={9}
        source={{ traces: 8, sessions: 1 }}
      />,
    );
    await user.click(container.querySelector("summary")!);
    expect(screen.getByText("9 events")).toBeVisible();
    expect(screen.getByText("8")).toBeVisible();
    expect(screen.getByText("1")).toBeVisible();
    expect(screen.getByText("Other decision evaluations · 6")).toBeVisible();
    expect(screen.queryByText("11")).toBeNull();
  });

  it("supports historical periods without either decision count", () => {
    render(<MinerSubtotal />);
    expect(screen.getByText("0 events")).toBeVisible();
  });
});
